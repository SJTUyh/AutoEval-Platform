"""Explicit, bounded model-list probes; never sends generation requests."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
import paramiko
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from autoeval.catalog.models import Asset, AssetVersion, ModelConfigBinding
from autoeval.infrastructure.responses import PageEnvelope
from autoeval.infrastructure.secrets import FileSecretStore
from autoeval.resources.models import ConnectionProbe, SSHResourceBinding, TargetBinding
from autoeval.resources.ssh_executor import SSHExecutor
from autoeval.resources.ssh_resources import connection_for
from autoeval.resources.target_versions import current_target, service_id


class CredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: SecretStr = Field(min_length=1, max_length=65536)


ServiceKind = Literal["local", "official"]


def service_kind(target):
    kind = getattr(target, "service_kind", None)
    if kind:
        return kind
    if urlsplit(target.base_url).hostname == "api.deepseek.com":
        return "official"
    return None


class TargetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_version_id: uuid.UUID
    service_kind: ServiceKind | None = None
    base_url: str = Field(max_length=2048)
    remote_model: str = Field(min_length=1, max_length=128)
    credential_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


def validate_url(url: str, allowed_hosts: list[str], *, local: bool = False) -> str:
    url = local_registration_url(url)
    if local:
        return url
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in allowed_hosts
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError("Only explicitly allowed HTTPS model endpoints are accepted")
    return url.rstrip("/")


def target_allowed_hosts(target, allowed_hosts: list[str]) -> list[str]:
    """The registered target host is always part of its own effective allowlist."""
    hosts = list(allowed_hosts)
    host = urlsplit(target.base_url).hostname
    if host and host not in hosts:
        hosts.append(host)
    return hosts


def execution_url(target, allowed_hosts: list[str]) -> str:
    if service_kind(target) == "local":
        return local_registration_url(target.base_url)
    return validate_url(target.base_url, target_allowed_hosts(target, allowed_hosts))


def validate_target_url(target, settings) -> str:
    return execution_url(target, settings.allowed_model_hosts)


def local_registration_url(url: str) -> str:
    url = url.strip()
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.port == 0
        or any(char.isspace() for char in url)
    ):
        raise ValueError("Invalid local model URL")
    return url.rstrip("/")


async def probe_model_list(
    base_url: str, remote_model: str, key: str, client: httpx.AsyncClient
) -> tuple[str, dict]:
    # No redirects: an upstream must never redirect Authorization to another host.
    async with client.stream(
        "GET", base_url + "/models", headers={"Authorization": f"Bearer {key}"} if key else {}
    ) as response:
        if response.status_code != 200:
            return "upstream_error", {"http_status": response.status_code}
        raw = bytearray()
        async for part in response.aiter_bytes():
            raw.extend(part)
            if len(raw) > 1048576:
                return "invalid_response", {"reason": "response_too_large"}
    try:
        body = json.loads(raw)
        models = [m["id"] for m in body["data"] if isinstance(m.get("id"), str)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return "invalid_response", {"reason": "invalid_model_list"}
    return ("matched" if remote_model in models else "model_not_found"), {"models": models}


router = APIRouter(prefix="/api/autoeval/v1", tags=["model services"])


@router.post("/credentials", status_code=201)
async def put_credential(body: CredentialInput, request: Request):
    store = FileSecretStore(request.app.state.settings.secret_store_path)
    try:
        reference = store.put(body.value.get_secret_value())
    except ValueError as exc:
        raise HTTPException(422, "Invalid credential") from exc
    return {"data": {"credential_ref": reference}, "request_id": request.state.request_id}


@router.post("/target-bindings", status_code=201)
async def create_target(body: TargetInput, request: Request):
    settings = request.app.state.settings
    try:
        if body.service_kind == "local":
            base_url = local_registration_url(body.base_url)
        else:
            base_url = validate_url(body.base_url, settings.allowed_model_hosts)
    except ValueError as exc:
        if body.service_kind == "local":
            raise HTTPException(422, "请填写本地模型服务的 HTTP 或 HTTPS 基础地址") from exc
        raise HTTPException(422, "模型服务地址须使用允许列表中的 HTTPS 主机和默认 HTTPS 端口") from exc
    try:
        if body.credential_ref:
            FileSecretStore(settings.secret_store_path).get(body.credential_ref)
        elif body.service_kind != "local":
            raise HTTPException(422, "请登记模型服务的访问密钥")
    except (ValueError, OSError) as exc:
        raise HTTPException(422, "平台无法读取该服务的凭据引用，请重新登记密钥") from exc
    try:
        async with request.app.state.sessions() as session, session.begin():
            if await session.get(AssetVersion, body.model_version_id) is None:
                raise HTTPException(404, "Model version not found")
            target = TargetBinding(
                model_version_id=body.model_version_id,
                base_url=base_url,
                service_kind=body.service_kind,
                remote_model=body.remote_model,
                credential_ref=body.credential_ref or "",
            )
            session.add(target)
            await session.flush()
            result = {"id": str(target.id), "connection_state": "untested"}
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Target database unavailable") from exc
    return {"data": result, "request_id": request.state.request_id}


class ModelConnectionTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ssh_resource_id: uuid.UUID | None = None


def probe_from_ssh(connection, url, model, key):
    executor = SSHExecutor(connection)
    script = Path(__file__).with_name("model_list_probe.py").read_text(encoding="utf8")
    with executor.connect() as client:
        raw = executor.command(
            client, ["/usr/bin/python3", "-I", "-c", script],
            json.dumps([url, model, key]), timeout=15,
        )
    # Treat remote output as untrusted. Only return the documented statuses and HTTP code.
    result = json.loads(raw)
    if not isinstance(result, list) or len(result) != 2:
        raise ValueError("Invalid SSH probe response")
    outcome, details = result
    if outcome not in ("matched", "model_not_found", "connection_error", "invalid_response", "upstream_error"):
        raise ValueError("Invalid SSH probe response")
    status = details.get("http_status") if isinstance(details, dict) else None
    return outcome, {"http_status": status} if type(status) is int and 100 <= status <= 599 else {}


@router.post("/targets/{target_id}/connection-tests")
async def check_connection(target_id: uuid.UUID, request: Request, body: ModelConnectionTestInput | None = None):
    settings = request.app.state.settings
    try:
        async with request.app.state.sessions() as session:
            target = await current_target(session, target_id)
            if target is None:
                raise HTTPException(404, "Target not found")
            resource_id = body.ssh_resource_id if body else None
            if service_kind(target) == "local" and resource_id is None:
                raise HTTPException(409, "本地模型服务由测评执行环境访问，平台不发起连接检测")
            try:
                execution_url(target, settings.allowed_model_hosts)
            except ValueError as exc:
                raise HTTPException(422, "模型服务地址不在执行允许范围内") from exc
            try:
                key = FileSecretStore(settings.secret_store_path).model_key(target.credential_ref)
                if resource_id is not None:
                    resource = await session.get(SSHResourceBinding, resource_id)
                    if resource is None:
                        raise HTTPException(404, "SSH 资源不存在")
                    connection = connection_for(resource, settings)
                    try:
                        outcome, details = await asyncio.to_thread(
                            probe_from_ssh, connection, target.base_url, target.remote_model, key
                        )
                    except (paramiko.SSHException, OSError, RuntimeError, ValueError, EOFError):
                        outcome, details = "ssh_error", {}
                else:
                    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                        outcome, details = await probe_model_list(
                            target.base_url, target.remote_model, key, client
                        )
            except (OSError, ValueError):
                outcome, details = "credential_unavailable", {}
            except httpx.HTTPError:
                outcome, details = "connection_error", {}
            if resource_id is not None:
                details["ssh_resource_id"] = str(resource_id)
            record = ConnectionProbe(
                target_id=target.id, checked_at=datetime.now(UTC), outcome=outcome, details=details
            )
            session.add(record)
            await session.commit()
            result = {
                "probe_id": str(record.id),
                "outcome": outcome,
                "details": details,
                "generation_tested": False,
            }
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Target database unavailable") from exc
    return {"data": result, "request_id": request.state.request_id}


class ServiceView(BaseModel):
    id: str
    model_id: str
    model_key: str
    model_name: str
    model_version_id: str
    model_version: str
    default_config_version_id: str | None
    base_url: str
    remote_model: str
    service_kind: ServiceKind | None
    service_name: str
    archived: bool
    credential_configured: bool


@router.get("/target-bindings", response_model=PageEnvelope[ServiceView])
async def list_targets(
    request: Request,
    offset: int = 0,
    limit: int = 200,
    target_id: uuid.UUID | None = None,
    include_test: bool = False,
    include_archived: bool = False,
):
    if offset < 0 or not 1 <= limit <= 200:
        raise HTTPException(422, "Invalid pagination")
    try:
        async with request.app.state.sessions() as session:
            rows = (
                await session.execute(
                    select(TargetBinding, Asset, AssetVersion, ModelConfigBinding)
                    .join(AssetVersion, AssetVersion.id == TargetBinding.model_version_id)
                    .join(Asset, Asset.id == AssetVersion.asset_id)
                    .outerjoin(ModelConfigBinding, ModelConfigBinding.model_asset_id == Asset.id)
                    .where(TargetBinding.superseded.is_(False))
                    .where(func.coalesce(TargetBinding.service_id, TargetBinding.id) == target_id if target_id else True)
                    .where(
                        True if include_archived or target_id else TargetBinding.archived.is_(False)
                    )
                    .where(
                        True
                        if include_test or target_id
                        else ~Asset.asset_key.op("~")(
                            r"^(navigation-[a-f0-9]{32}|model-browser-[a-f0-9]{10})$"
                        )
                    )
                    .order_by(TargetBinding.created_at.desc(), TargetBinding.id.desc())
                    .offset(offset)
                    .limit(limit + 1)
                )
            ).all()
            data = [
                {
                    "id": str(service_id(t)),
                    "model_id": str(model.id),
                    "model_key": model.asset_key,
                    "model_name": model.name,
                    "model_version_id": str(version.id),
                    "model_version": version.version,
                    "default_config_version_id": str(binding.default_config_version_id)
                    if binding
                    else None,
                    "base_url": t.base_url,
                    "remote_model": t.remote_model,
                    "service_kind": service_kind(t),
                    "credential_configured": bool(t.credential_ref),
                    "service_name": t.service_name or t.remote_model,
                    "archived": t.archived,
                }
                for t, model, version, binding in rows[:limit]
            ]
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Target database unavailable") from exc
    return {
        "data": data,
        "next_offset": offset + limit if len(rows) > limit else None,
        "request_id": request.state.request_id,
    }


class ServiceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str | None = Field(default=None, max_length=2048)
    remote_model: str | None = Field(default=None, min_length=1, max_length=128)
    credential_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    service_kind: ServiceKind | None = None
    service_name: str = Field(min_length=1, max_length=128)
    archived: bool = False


@router.patch("/target-bindings/{target_id}")
async def update_service(target_id: uuid.UUID, body: ServiceUpdate, request: Request):
    async with request.app.state.sessions() as session, session.begin():
        target = await current_target(session, target_id, lock=True)
        if target is None:
            raise HTTPException(404, "Target not found")
        name = body.service_name.strip()
        model = (body.remote_model if body.remote_model is not None else target.remote_model).strip()
        if not name or not model:
            raise HTTPException(422, "服务名称和远程模型名不能为空")
        kind = body.service_kind or target.service_kind
        url = target.base_url
        ref = target.credential_ref
        if body.base_url is not None or body.service_kind is not None:
            try:
                candidate = body.base_url if body.base_url is not None else url
                url = (
                    local_registration_url(candidate)
                    if kind == "local"
                    else validate_url(candidate, request.app.state.settings.allowed_model_hosts)
                )
            except ValueError as exc:
                raise HTTPException(422, "模型服务地址与来源或允许列表不匹配") from exc
        if "credential_ref" in body.model_fields_set:
            ref = body.credential_ref or ""
            if ref:
                try:
                    FileSecretStore(request.app.state.settings.secret_store_path).model_key(ref)
                except (ValueError, OSError) as exc:
                    raise HTTPException(422, "平台无法读取该服务的凭据引用") from exc
        elif ref and urlsplit(url)[:2] != urlsplit(target.base_url)[:2]:
            raise HTTPException(422, "服务地址的协议或主机已改变，请为新地址重新填写密钥")
        if kind == "official" and not ref:
            raise HTTPException(422, "官方 API 需要访问密钥")
        old_config = (target.base_url, target.remote_model, target.credential_ref, target.service_kind)
        if (url, model, ref, kind) != old_config:
            # Workers resolve credentials by binding version, including during recovery.
            # Keep the previous binding and its probes available to frozen runs.
            if target.archived:
                raise HTTPException(409, "该服务版本已归档，请刷新列表")
            target.archived = True
            target.superseded = True
            await session.flush()
            target = TargetBinding(
                service_id=target_id,
                model_version_id=target.model_version_id,
                base_url=url,
                remote_model=model,
                credential_ref=ref,
            )
            session.add(target)
        target.service_name = name
        target.service_kind = kind
        target.archived = body.archived
        await session.flush()
    return {"data": {"id": str(target_id)}, "request_id": request.state.request_id}


@router.post("/target-bindings/deduplicate")
async def deduplicate_services(request: Request):
    # Preserve immutable targets used by historical workflows; archive redundant choices.
    async with request.app.state.sessions() as session, session.begin():
        await session.execute(text("SELECT pg_advisory_xact_lock(738921)"))
        rows = list(
            (
                await session.scalars(
                    select(TargetBinding)
                    .where(TargetBinding.archived.is_(False))
                    .order_by(TargetBinding.created_at, TargetBinding.id)
                    .with_for_update()
                )
            ).all()
        )
        store = FileSecretStore(request.app.state.settings.secret_store_path)
        groups = {}
        removed = []
        skipped = 0
        import hashlib

        for target in rows:
            try:
                digest = hashlib.sha256(store.model_key(target.credential_ref).encode()).digest()
            except (OSError, ValueError):
                skipped += 1
                continue
            key = (
                target.model_version_id,
                target.base_url.rstrip("/"),
                service_kind(target),
                target.remote_model,
                digest,
            )
            if key in groups:
                target.archived = True
                removed.append(str(service_id(target)))
            else:
                groups[key] = target.id
    return {
        "data": {"archived_ids": removed, "skipped_unavailable_credentials": skipped},
        "request_id": request.state.request_id,
    }
