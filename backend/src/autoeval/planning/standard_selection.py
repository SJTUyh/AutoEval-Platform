"""Create console configurations from already imported, versioned standards."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import select

from autoeval.catalog.registry import Asset, AssetVersion
from autoeval.catalog.standard_compilation import BENCHMARKS, compile_config, repository_body
from autoeval.catalog.standard_inputs import (
    STANDARD_REPO,
    CompilationDisplayName,
    CompileInput,
    StandardInputVersion,
    Strict,
    cached_repository_tags,
    directory_model_expression,
    registered_resources,
    resolve_environment,
    save_compilation,
    version_name,
)
from autoeval.infrastructure.responses import Envelope, envelope
from autoeval.resources.models import TargetBinding

router = APIRouter()


DatasetName = Literal["GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"]


class ConfigureSelection(Strict):
    target_id: uuid.UUID
    datasets: list[DatasetName] = Field(min_length=1, max_length=4)
    resource_ids: list[uuid.UUID] = Field(default_factory=list, max_length=16)
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    input_ids: dict[DatasetName, uuid.UUID] | None = None


class ConfiguredDataset(Strict):
    dataset: DatasetName
    compilation_id: uuid.UUID | None = None
    display_name: str | None = None
    blocking_reasons: list[str] = Field(default_factory=list)


class StandardConfigOption(Strict):
    input_id: uuid.UUID
    revision: str
    version_name: str
    source_model: str
    benchmark: str
    dataset: str | None
    has_standard_config: bool
    created_at: datetime


def matching_inputs(rows, model, target):
    aliases = {"deepseek-flash": "deepseek-v4.1-flash-1017"}
    for identity in (model.asset_key, model.name, target.remote_model):
        name = identity.strip().casefold()
        tail = name.rsplit("/", 1)[-1]
        names = {name, tail, aliases.get(tail, tail)}
        matches = [row for row in rows if row[1].casefold() in names]
        if matches:
            return [row[0] for row in matches]
    return []


@router.get("/standard-configs", response_model=Envelope[list[StandardConfigOption]])
async def standard_configs(
    request: Request,
    target_id: uuid.UUID,
    dataset: Annotated[list[DatasetName] | None, Query()] = None,
):
    tags = await cached_repository_tags(request.app.state)
    async with request.app.state.sessions() as session:
        target = await session.get(TargetBinding, target_id)
        model = (
            await session.scalar(
                select(Asset)
                .join(AssetVersion)
                .where(Asset.kind == "model", AssetVersion.id == target.model_version_id)
            )
            if target
            else None
        )
        if not model or target.archived:
            raise HTTPException(422, "请选择已登记且可用的模型服务")
        rows = (
            await session.execute(
                select(StandardInputVersion, directory_model_expression())
                .where(
                    StandardInputVersion.repository == STANDARD_REPO,
                    ~StandardInputVersion.source_model.startswith("TEST-"),
                )
                .order_by(StandardInputVersion.created_at.desc(), StandardInputVersion.id.desc())
            )
        ).all()
        selected = set(dataset) if dataset else None
        result = []
        for row in matching_inputs(rows, model, target):
            mapped = BENCHMARKS.get(row.benchmark, (None,))[0]
            if selected is not None and mapped not in selected:
                continue
            result.append(
                StandardConfigOption(
                    input_id=row.id,
                    revision=row.revision,
                    version_name=version_name(tags, row.revision),
                    source_model=row.source_model,
                    benchmark=row.benchmark,
                    dataset=mapped,
                    has_standard_config=bool(
                        (row.payload.get("files") or {}).get("standard_config.json")
                    ),
                    created_at=row.created_at,
                )
            )
        return envelope(result, request)


@router.post("/batch-configure", response_model=Envelope[list[ConfiguredDataset]])
async def configure_selection(body: ConfigureSelection, request: Request):
    tags = await cached_repository_tags(request.app.state)
    async with request.app.state.sessions() as session, session.begin():
        target = await session.get(TargetBinding, body.target_id)
        model = (
            await session.scalar(
                select(Asset)
                .join(AssetVersion)
                .where(Asset.kind == "model", AssetVersion.id == target.model_version_id)
            )
            if target
            else None
        )
        if not model or target.archived:
            raise HTTPException(422, "请选择已登记且可用的模型服务")
        registered = await registered_resources(session, body.resource_ids)
        query = select(StandardInputVersion, directory_model_expression()).where(
            StandardInputVersion.repository == STANDARD_REPO,
            ~StandardInputVersion.source_model.startswith("TEST-"),
        )
        revision = body.revision or await session.scalar(
            query.with_only_columns(StandardInputVersion.revision)
            .order_by(StandardInputVersion.created_at.desc(), StandardInputVersion.id.desc())
            .limit(1)
        )
        rows = (await session.execute(query.where(StandardInputVersion.revision == revision))).all()
        matches = matching_inputs(rows, model, target)
        selections = {}
        # All requests acquire per-input compilation locks in the same order.
        for dataset in sorted(set(body.datasets)):
            item = ConfiguredDataset(dataset=dataset)
            selections[dataset] = item
            selected_input = (body.input_ids or {}).get(dataset)
            if selected_input is not None:
                row = await session.get(StandardInputVersion, selected_input)
                mapped = BENCHMARKS.get(row.benchmark, (None,))[0] if row else None
                if (
                    row is None
                    or row.repository != STANDARD_REPO
                    or row.source_model.startswith("TEST-")
                    or mapped != dataset
                ):
                    item.blocking_reasons = ["所选标准输入不适用于该数据集"]
                    continue
            else:
                inputs = [
                    match
                    for match in matches
                    if BENCHMARKS.get(match.benchmark, (None,))[0] == dataset
                ]
                if len(inputs) != 1:
                    item.blocking_reasons = [
                        "所选标准版本没有该模型的数据集配置"
                        if not inputs
                        else "所选标准版本有多个匹配项，请在配置标准中选择"
                    ]
                    continue
                row = inputs[0]
            if not (row.payload.get("files") or {}).get("standard_config.json"):
                item.blocking_reasons = ["此记录缺少标准参数原文，请同步标准版本"]
                continue
            try:
                candidate = repository_body(
                    row.payload,
                    CompileInput(
                        model_id=model.id,
                        target_id=target.id,
                        resource_ids=body.resource_ids,
                    ),
                )
                candidate = await resolve_environment(
                    session, row, candidate, request, registered, automatic=True
                )
                result = compile_config(row.payload, candidate, target)
            except ValueError as exc:
                item.blocking_reasons = [str(exc)]
                continue
            if result["blocking_reasons"]:
                item.blocking_reasons = result["blocking_reasons"]
                continue
            try:
                saved = await save_compilation(session, row, candidate, result, tags)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                item.blocking_reasons = ["已有同名启动模板的内容不同，请在配置详情核对版本"]
                continue
            if saved.id in request.app.state.settings.archived_compilation_ids:
                item.blocking_reasons = ["此执行配置已归档，请在配置详情选择其他运行环境"]
                continue
            item.compilation_id = saved.id
            custom = await session.get(CompilationDisplayName, saved.id)
            item.display_name = (
                custom.name
                if custom
                else (
                    saved.payload.get("standard_version_name") or version_name(tags, row.revision)
                )
            )
        return envelope([selections[d] for d in dict.fromkeys(body.datasets)], request)
