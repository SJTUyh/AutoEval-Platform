"""Versioned configuration use cases; no in-memory persistence fallback."""

import hashlib
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import aliased

from autoeval.catalog.models import (
    ConfigDatasetBinding,
    DatasetManifest,
    EvaluationProfile,
    TestConfigItem,
    TestConfigVersion,
)
from autoeval.identity.guards import (
    Principal,
    actor_label,
    owner_condition,
    owner_login,
    require_user,
)
from autoeval.infrastructure.responses import Envelope, PageEnvelope


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    output: int = Field(ge=1, le=1048576)
    concurrency: int = Field(ge=1, le=100000)
    temperature: float = Field(ge=0, le=2)
    top_p: float = Field(gt=0, le=1)
    scope: str = Field(pattern="^(全量|Lite)$")
    adapter_input: dict | None = None

    @field_validator("adapter_input")
    @classmethod
    def validate_adapter_input(cls, value):
        if value is not None:
            from autoeval.catalog.standard_inputs import validate_config

            validate_config(value)
        return value

    @model_serializer(mode="wrap")
    def serialize_parameters(self, handler):
        result = handler(self)
        if self.adapter_input is None:
            result.pop("adapter_input", None)
        return result


class CreateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_key: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    display_name: str = Field(min_length=1, max_length=256)
    version_label: str = Field(min_length=1, max_length=128)
    items: dict[str, Parameters] = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=0)
    profile_bindings: dict[str, uuid.UUID] = Field(default_factory=dict, max_length=100)


class ConfigSpecItem(BaseModel):
    dataset_name: str
    parameters: dict
    profile_id: str
    profile_sha256: str
    tool: dict
    manifest_id: str
    manifest_sha256: str
    sample_count: int
    scope: str


class FrozenConfigSpec(BaseModel):
    schema_version: str
    config_version_id: str
    config_sha256: str
    items: list[ConfigSpecItem]


class ExecutionSpecData(BaseModel):
    spec: FrozenConfigSpec
    sha256: str
    bindings_complete: bool
    missing_profiles: list[str]
    execution_enabled: bool
    blocking_reasons: list[str]
    gate_status: str


class ConfigListItem(BaseModel):
    latest_version: int = Field(description="该配置所有版本中的最新版本号，用于保存时的并发校验")
    id: str
    config_key: str
    display_name: str
    version: int
    version_label: str
    kind: str
    content_hash: str
    created_by: str
    created_by_name: str
    created_at: str
    updated_at: str
    source_url: str | None
    source_revision: str | None
    source_sha256: str | None
    approved_by: str | None
    approval_status: str
    items: dict[str, dict]
    profile_bindings: dict[str, str]


class CreatedConfig(BaseModel):
    id: str
    config_key: str
    version: int
    content_hash: str
    created_by: str
    created_by_name: str
    created_at: str
    updated_at: str


router = APIRouter(prefix="/api/autoeval/v1/test-configs", tags=["configuration"])

# 列表与创建都需要当前登录身份：用于“只看我”过滤与记录创建人
USER_GUARD = Depends(require_user)


def _timestamp(value) -> str:
    # 服务端默认值未回读时（如内存对象）没有时间，返回空串而不是报错。
    return value.isoformat() if value else ""


@router.get("/{config_id}/execution-spec", response_model=Envelope[ExecutionSpecData])
async def execution_spec(config_id: uuid.UUID, request: Request):
    try:
        async with request.app.state.sessions() as session:
            config = await session.get(TestConfigVersion, config_id)
            if config is None:
                raise HTTPException(404, "Configuration not found")
            items = (
                await session.scalars(
                    select(TestConfigItem)
                    .where(TestConfigItem.config_version_id == config_id)
                    .order_by(TestConfigItem.dataset_key)
                )
            ).all()
            evidence = []
            missing = []
            for item in items:
                binding = await session.scalar(
                    select(ConfigDatasetBinding).where(
                        ConfigDatasetBinding.config_item_id == item.id
                    )
                )
                if binding is None:
                    missing.append(item.dataset_key)
                    continue
                profile = await session.get(EvaluationProfile, binding.profile_id)
                manifest = await session.get(DatasetManifest, binding.manifest_id)
                evidence.append(
                    {
                        "dataset_name": item.dataset_key,
                        "parameters": item.parameter_values,
                        "profile_id": str(profile.id),
                        "profile_sha256": profile.sha256,
                        "tool": profile.contract,
                        "manifest_id": str(manifest.id),
                        "manifest_sha256": manifest.sha256,
                        "sample_count": manifest.sample_count,
                        "scope": manifest.scope,
                    }
                )
            frozen = {
                "schema_version": "config-spec.v1",
                "config_version_id": str(config.id),
                "config_sha256": config.content_hash,
                "items": evidence,
            }
            return {
                "data": {
                    "spec": frozen,
                    "sha256": hashlib.sha256(
                        json.dumps(
                            frozen, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                        ).encode()
                    ).hexdigest(),
                    "bindings_complete": not missing,
                    "missing_profiles": missing,
                    "execution_enabled": False,
                    "blocking_reasons": (["missing_profile_bindings"] if missing else [])
                    + ["tool_adapter_not_verified"],
                    "gate_status": "not_applicable",
                },
                "request_id": request.state.request_id,
            }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Configuration database unavailable") from exc


@router.get("", response_model=PageEnvelope[ConfigListItem])
async def list_configs(
    request: Request,
    offset: int = 0,
    limit: int = 100,
    config_id: uuid.UUID | None = None,
    include_test: bool = False,
    mine: bool = False,
    principal: Principal = USER_GUARD,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            sibling = aliased(TestConfigVersion)
            latest_version = (
                select(sibling.version)
                .where(sibling.config_key == TestConfigVersion.config_key)
                .order_by(sibling.version.desc())
                .limit(1)
                .scalar_subquery()
            )
            rows = (
                await session.execute(
                    select(TestConfigVersion, latest_version)
                    .where(
                        True
                        if include_test or config_id
                        else ~TestConfigVersion.config_key.op("~")(
                            "^(fixture-|browser-|model-browser-|navigation-|pipeline-|TEST-)"
                        )
                    )
                    .where(TestConfigVersion.id == config_id if config_id else True)
                    .where(
                        owner_condition(TestConfigVersion.created_by, principal) if mine else True
                    )
                    .order_by(TestConfigVersion.created_at.desc(), TestConfigVersion.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            versions = rows[:limit]
            ids = [v.id for v, _ in versions]
            items = (
                (
                    await session.scalars(
                        select(TestConfigItem).where(TestConfigItem.config_version_id.in_(ids))
                    )
                ).all()
                if ids
                else []
            )
            data = [
                {
                    "id": str(v.id),
                    "config_key": v.config_key,
                    "display_name": v.display_name,
                    "version": v.version,
                    "latest_version": latest,
                    "version_label": v.version_label,
                    "kind": v.kind,
                    "content_hash": v.content_hash,
                    "created_by": v.created_by,
                    "created_by_name": owner_login(v.created_by),
                    "created_at": _timestamp(v.created_at),
                    # 配置版本行不可变，更新时间等同创建时间。
                    "updated_at": _timestamp(v.created_at),
                    "source_url": v.source_url,
                    "source_revision": v.source_revision,
                    "source_sha256": v.source_sha256,
                    "approved_by": v.approved_by,
                    "approval_status": "not_required",
                    "items": {
                        i.dataset_key: i.parameter_values
                        for i in items
                        if i.config_version_id == v.id
                    },
                }
                for v, latest in versions
            ]
            item_lookup = {item.id: item for item in items}
            binding_rows = (
                (
                    await session.scalars(
                        select(ConfigDatasetBinding).where(
                            ConfigDatasetBinding.config_item_id.in_(list(item_lookup))
                        )
                    )
                ).all()
                if item_lookup
                else []
            )
            by_version = {}
            for binding in binding_rows:
                item = item_lookup[binding.config_item_id]
                by_version.setdefault(str(item.config_version_id), {})[item.dataset_key] = str(
                    binding.profile_id
                )
            for entry in data:
                entry["profile_bindings"] = by_version.get(entry["id"], {})
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, "Configuration database unavailable or migration required"
        ) from exc
    return {
        "data": data,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


@router.post("", status_code=201, response_model=Envelope[CreatedConfig])
async def create_version(body: CreateConfig, request: Request, principal: Principal = USER_GUARD):
    # The first configuration API writes custom revisions only. Standard source
    # import will be a separate privileged command; never trust client kind.
    values = {k: v.model_dump() for k, v in body.items.items()}
    if any(
        k not in {"GPQA", "GPQA_Diamond", "MMMU-Pro", "DeepSWE", "AutomationBench"} for k in values
    ):
        raise HTTPException(422, "Unknown dataset")
    if body.profile_bindings and body.profile_bindings.keys() != values.keys():
        raise HTTPException(422, "Profile bindings must cover every configured dataset")
    digest = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    try:
        async with request.app.state.sessions() as session, session.begin():
            bindings = {}
            for dataset, profile_id in body.profile_bindings.items():
                profile = await session.get(EvaluationProfile, profile_id)
                if profile is None or profile.dataset_name != dataset:
                    raise HTTPException(422, "Profile dataset mismatch or missing profile")
                manifest_id = (
                    profile.lite_manifest_id
                    if values[dataset]["scope"] == "Lite"
                    else profile.full_manifest_id
                )
                if manifest_id is None:
                    raise HTTPException(422, "Lite manifest is not configured")
                manifest = await session.get(DatasetManifest, manifest_id)
                bindings[dataset] = {
                    "profile_id": str(profile.id),
                    "profile_sha256": profile.sha256,
                    "manifest_id": str(manifest.id),
                    "manifest_sha256": manifest.sha256,
                }
            if bindings:
                digest = hashlib.sha256(
                    json.dumps(
                        {"parameters": values, "bindings": bindings},
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode()
                ).hexdigest()
            latest = await session.scalar(
                select(TestConfigVersion)
                .where(TestConfigVersion.config_key == body.config_key)
                .order_by(TestConfigVersion.version.desc())
                .limit(1)
                .with_for_update()
            )
            if latest and latest.kind == "standard":
                raise HTTPException(403, "Standard configurations are read-only")
            if latest and not body.profile_bindings:
                has_binding = await session.scalar(
                    select(ConfigDatasetBinding.id)
                    .join(TestConfigItem, TestConfigItem.id == ConfigDatasetBinding.config_item_id)
                    .where(TestConfigItem.config_version_id == latest.id)
                    .limit(1)
                )
                if has_binding:
                    raise HTTPException(
                        409,
                        "This configuration has execution bindings; explicitly preserve or replace all profiles",
                    )
            if (latest.version if latest else 0) != body.expected_version:
                raise HTTPException(409, "Configuration version changed; refresh before saving")
            version = TestConfigVersion(
                config_key=body.config_key,
                display_name=body.display_name,
                version=body.expected_version + 1,
                version_label=body.version_label,
                kind="custom",
                content_hash=digest,
                created_by=actor_label(principal),
            )
            session.add(version)
            await session.flush()
            for dataset, params in values.items():
                item = TestConfigItem(
                    config_version_id=version.id, dataset_key=dataset, parameter_values=params
                )
                session.add(item)
                await session.flush()
                if dataset in bindings:
                    session.add(
                        ConfigDatasetBinding(
                            config_item_id=item.id,
                            profile_id=uuid.UUID(bindings[dataset]["profile_id"]),
                            manifest_id=uuid.UUID(bindings[dataset]["manifest_id"]),
                        )
                    )
            result = {
                "id": str(version.id),
                "config_key": version.config_key,
                "version": version.version,
                "content_hash": digest,
                "created_by": version.created_by,
                "created_by_name": owner_login(version.created_by),
                "created_at": _timestamp(version.created_at),
                "updated_at": _timestamp(version.created_at),
            }
    except IntegrityError as exc:
        raise HTTPException(
            409, "Version or label already exists; existing version was preserved"
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            503, "Configuration database unavailable or migration required"
        ) from exc
    return {"data": result, "request_id": request.state.request_id}
