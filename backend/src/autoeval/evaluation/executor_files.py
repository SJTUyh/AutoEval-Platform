"""Read-only job outputs and development-only execution directory diagnostics."""

import asyncio
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select

from autoeval.evaluation.archived_executor_files import archived_files, archived_job_log
from autoeval.evaluation.evaluation_tasks import READ_SCOPES
from autoeval.evaluation.models import (
    DatasetExecution,
    DatasetExecutionEnvironment,
    ExecutionRound,
    ExecutionShard,
    ExecutionShardEnvironment,
)
from autoeval.evaluation.output_downloads import attachment, collect_file
from autoeval.evaluation.resource_allocation import resource_for_task
from autoeval.evaluation.workspace_archive import read_workspace
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.infrastructure.responses import Envelope, envelope
from autoeval.planning.debug_storage import STORAGE_ERRORS, browse_store, read_store
from autoeval.planning.planning_transport import isolated_transport, transport
from autoeval.resources.models import ResourceBinding
from autoeval_runtime.debug_files import OUTPUT_ROOTS


class ExecutorAttempt(BaseModel):
    id: uuid.UUID
    dataset: str
    round: int


class JobAttempt(ExecutorAttempt):
    state: str | None = None


class ExecutorEntry(BaseModel):
    metadata_only: bool = False
    name: str
    directory: bool
    size: int
    mtime: float


class ExecutorDirectory(BaseModel):
    state: Literal["directory"]
    partial: bool = False
    archived: bool | None = None
    entries: list[ExecutorEntry]
    more: bool


class ExecutorPreview(BaseModel):
    state: Literal["text"]
    format: Literal["hex"] | None = None
    archived: bool | None = None
    content: str
    start: int
    end: int
    size: int
    download_available: bool | None = None


class OutputPreview(ExecutorPreview):
    archived: bool = False


class JobLogPreview(ExecutorPreview):
    source: Literal["tool.log", "output.log", "archive"]
    sha256: str | None = None
    archived_at: str | None = None
    truncated: bool = False


class ExecutorFileStatus(BaseModel):
    state: Literal[
        "binary",
        "pending",
        "removed",
        "partial",
        "missing_file",
        "unverified",
        "unavailable",
        "wrong_storage",
        "protected",
    ]
    size: int | None = None


def require_development(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if request.app.state.settings.environment not in {"development", "test"}:
        raise HTTPException(403, "Executor diagnostics are development-only")


router = APIRouter(
    prefix="/api/autoeval/v1/evaluation-tasks",
    tags=["executor files"],
)


async def require_task(run_id: uuid.UUID, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.sessions() as session:
        run = await session.get(EvaluationRun, run_id)
        if run is None or run.trigger_scope not in READ_SCOPES:
            raise HTTPException(404, "Evaluation task not found")
        request.state.task_terminal = run.state in {"completed", "failed", "cancelled"}


@router.get(
    "/{run_id}/jobs",
    response_model=Envelope[list[JobAttempt]],
    dependencies=[Depends(require_task)],
)
@router.get(
    "/{run_id}/executor-files",
    response_model=Envelope[list[ExecutorAttempt]],
    dependencies=[Depends(require_development)],
)
async def attempts(run_id: uuid.UUID, request: Request):
    async with request.app.state.sessions() as session:
        if await session.get(EvaluationRun, run_id) is None:
            raise HTTPException(404, "Task not found")
        snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        if snapshot and snapshot.schema_version == "fixture.v1":
            source = snapshot.canonical_body.get("fixture_source_job")
            data = [{"id": source, "dataset": "validation-dataset", "round": 1}] if source else []
            return envelope(data, request)
        initial = await session.scalars(
            select(DatasetExecution)
            .where(DatasetExecution.run_id == run_id)
            .order_by(DatasetExecution.task_id)
        )
        data = [
            {"id": str(row.id), "dataset": row.payload["dataset"], "round": 1, "state": row.state}
            for row in initial
        ]
        later = await session.execute(
            select(ExecutionRound.number, ExecutionShard)
            .join(ExecutionShard, ExecutionShard.round_id == ExecutionRound.id)
            .where(ExecutionRound.run_id == run_id)
            .order_by(ExecutionRound.number, ExecutionShard.position)
        )
        data.extend(
            {
                "id": str(row.id),
                "dataset": row.payload["dataset"],
                "round": number,
                "state": row.state,
            }
            for number, row in later
        )
    return envelope(data, request)


@router.get(
    "/{run_id}/executor-files/{job_id}",
    dependencies=[Depends(require_development)],
    response_model=Envelope[ExecutorDirectory | ExecutorPreview | ExecutorFileStatus],
    response_model_exclude_none=True,
)
async def files(
    run_id: uuid.UUID,
    job_id: uuid.UUID,
    request: Request,
    view: Literal["directory", "outputs", "archive", "archive-directory"] = "directory",
    path: str = Query("", max_length=2048),
    offset: int = Query(0, ge=0),
):
    return await read_files(run_id, job_id, request, view, path, offset)


@router.get(
    "/{run_id}/jobs/{job_id}/log",
    response_model=Envelope[JobLogPreview | ExecutorFileStatus],
    dependencies=[Depends(require_task)],
    response_model_exclude_none=True,
)
async def job_log(run_id: uuid.UUID, job_id: uuid.UUID, request: Request):
    return await read_files(run_id, job_id, request, "log", "", 0, public=True)


@router.get(
    "/{run_id}/jobs/{job_id}/outputs",
    response_model=Envelope[ExecutorDirectory | ExecutorFileStatus],
    dependencies=[Depends(require_task)],
    response_model_exclude_none=True,
)
async def job_outputs(
    run_id: uuid.UUID, job_id: uuid.UUID, request: Request, offset: int = Query(0, ge=0)
):
    return await read_files(run_id, job_id, request, "outputs", "", offset, public=True)


@router.get(
    "/{run_id}/jobs/{job_id}/preview",
    response_model=Envelope[OutputPreview | ExecutorFileStatus],
    dependencies=[Depends(require_task)],
    response_model_exclude_none=True,
)
async def job_preview(
    run_id: uuid.UUID,
    job_id: uuid.UUID,
    request: Request,
    path: str = Query(min_length=1, max_length=2048),
    archived: bool = False,
):
    from autoeval_runtime.debug_files import permitted

    parts = path.split("/")
    if not all(permitted(p) for p in parts) or (
        not archived and (len(parts) < 2 or parts[0] not in OUTPUT_ROOTS)
    ):
        raise HTTPException(403, "Protected path")
    return await read_files(
        run_id, job_id, request, "archive" if archived else "preview", path, 0, public=True
    )


@router.get(
    "/{run_id}/jobs/{job_id}/download",
    response_class=Response,
    responses={
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        }
    },
    dependencies=[Depends(require_task)],
)
async def job_download(
    run_id: uuid.UUID,
    job_id: uuid.UUID,
    request: Request,
    path: str = Query(min_length=1, max_length=2048),
    archived: bool = False,
    directory: bool = False,
):
    from autoeval_runtime.debug_files import OUTPUT_ROOTS, permitted

    if directory and request.app.state.settings.environment not in {"development", "test"}:
        raise HTTPException(403, "Executor diagnostics are development-only")
    parts = path.split("/")
    if not all(permitted(p) for p in parts) or (
        not archived and not directory and (len(parts) < 2 or parts[0] not in OUTPUT_ROOTS)
    ):
        raise HTTPException(403, "Protected path")
    return await read_files(
        run_id,
        job_id,
        request,
        "archive" if archived else "preview",
        path,
        0,
        public=not directory,
        download=True,
    )


async def read_isolated(session, settings, job, query, run_id=None):
    model = (
        ExecutionShardEnvironment
        if isinstance(job, ExecutionShard)
        else DatasetExecutionEnvironment
    )
    env = await session.get(model, job.id)
    if env and env.state == "cleaned":
        from autoeval.planning.output_mount import job_output_path

        if not run_id or str(env.resource_id) != str(job.payload["assigned_resource_id"]):
            return {"state": "wrong_storage"}
        path = job_output_path(run_id, job.id)
        if env.host_output_path and env.host_output_path != path:
            return {"state": "wrong_storage"}
        adapter = await isolated_transport(session, settings, env.resource_id, job.id, env.template)
        if query["view"] == "download":

            async def host_part(part):
                return await asyncio.to_thread(read_host_workspace, adapter, path, {**query, **part})

            return await collect_file(host_part, query["binary_preview"])
        return await asyncio.to_thread(read_host_workspace, adapter, path, query)
    if not env or not env.container_id:
        return {"state": "pending"}
    if (
        str(env.resource_id) != str(job.payload["assigned_resource_id"])
        or env.template != job.payload["execution_template"]
    ):
        return {"state": "unverified"}
    adapter = await isolated_transport(
        session, settings, env.resource_id, job.id, env.template, container_id=env.container_id
    )
    adapter.host_output_path = env.host_output_path
    if env.host_output_path:
        query = {**query, "output_mount": env.host_output_path}
    await adapter.validate({"kind": "framework_smoke"})
    root = await adapter.job_root(str(job.id))
    if query["view"] == "download":

        async def read(part):
            return await asyncio.to_thread(read_store, adapter, {**query, **part}, owned_root=root)

        return await collect_file(read, query["binary_preview"])
    return await asyncio.to_thread(read_store, adapter, query, owned_root=root)


def read_host_workspace(adapter, path, query):
    import json

    from autoeval.planning.debug_storage import READER
    from autoeval.planning.output_mount import host_command, workspace_root

    with adapter.control.connect() as client:
        receipt = adapter.control.command(client, host_command(path, "verify")).strip()
        if receipt == b"missing":
            return {"state": "missing_file"}
        if receipt == b"unverified":
            return {"state": "unverified"}
        if receipt:
            return {"state": "unavailable"}
        return json.loads(
            adapter.control.command(
                client,
                ["/usr/bin/python3", "-I", "-c", READER, workspace_root(path)],
                json.dumps({**query, "output_mount": path, "retained_host": True}).encode(),
            )
        )


async def read_files(run_id, job_id, request, view, path, offset, *, public=False, download=False):
    settings = request.app.state.settings
    workspace_status = None
    metadata_fallback = False
    partial = None
    filename = path

    def respond(result):
        return attachment(result, filename) if download else envelope(result, request)

    async with request.app.state.sessions() as session:
        job = await session.scalar(
            select(DatasetExecution).where(
                DatasetExecution.run_id == run_id, DatasetExecution.id == job_id
            )
        )
        if job is None:
            job = await session.scalar(
                select(ExecutionShard)
                .join(ExecutionRound)
                .where(ExecutionRound.run_id == run_id, ExecutionShard.id == job_id)
            )
        snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        frozen = snapshot.canonical_body if snapshot else {}
        if job is None:
            if (
                not snapshot
                or snapshot.schema_version != "fixture.v1"
                or frozen.get("fixture_source_job") != str(job_id)
            ):
                raise HTTPException(404, "Job not found in task")
            resource = frozen
            if view in {"archive", "archive-directory"}:
                return respond({"state": "missing_file"})
            binding = frozen["resource"]["debug_storage"]
        else:
            if (
                not public
                and path == "launch.json"
                and getattr(job, "launch_sha256", None)
                and not getattr(job, "workspace_sha256", None)
            ):
                from autoeval.catalog.datasets import canonical_manifest
                from autoeval.catalog.standard_inputs import digest
                from autoeval_runtime.debug_files import LIMIT, text_preview

                if digest(job.payload) != job.launch_sha256:
                    return respond({"state": "unverified"})
                raw = canonical_manifest(job.payload)
                if download:
                    from autoeval.evaluation.output_downloads import inline_file

                    return respond(inline_file(raw, False))
                preview = raw[:LIMIT].decode("utf8", errors="ignore")
                return respond(text_preview(preview, 0, len(preview.encode()), len(raw)))
            if getattr(job, "workspace_sha256", None) and (
                not public or view != "archive" or path.split("/")[0] in OUTPUT_ROOTS
            ):
                result = await asyncio.to_thread(
                    read_workspace, settings, run_id, job, view, path, offset, download=download
                )
                if result["state"] == "forbidden":
                    raise HTTPException(403, "Protected path")
                if result["state"] not in {"unavailable", "missing_file"}:
                    return respond(result)
                workspace_status = result
            if view in {"archive", "archive-directory"}:
                archived = await archived_files(
                    session,
                    settings,
                    run_id,
                    job,
                    path,
                    offset,
                    directory=view == "archive-directory",
                    download=download,
                )
                if archived and archived.get("download_available") is False:
                    partial, view, metadata_fallback = archived, "preview", True
                elif archived and archived["state"] == "not_archived":
                    path, view, metadata_fallback = archived["live_path"], "preview", True
                else:
                    return respond(
                        archived
                        if archived and archived["state"] != "missing_file"
                        else workspace_status or {"state": "missing_file"}
                    )
            binding = resource_for_task(frozen.get("resource", {}), job.task_id).get(
                "debug_storage"
            )
            inputs = frozen.get("inputs", {})
            task = next(
                (t for t in inputs.get("tasks", []) if t["task_id"] == job.task_id), job.payload
            )
            resource = {
                "resource_id": task.get("assigned_resource_id") or inputs.get("resource_id"),
                "resource_kind": task.get("assigned_resource_kind") or inputs.get("resource_kind"),
            }

        async def archive():
            if job is None:
                return None
            if view == "log":
                return await archived_job_log(session, settings, run_id, job)
            return await archived_files(
                session,
                settings,
                run_id,
                job,
                path,
                offset,
                directory=view == "directory",
                download=download,
            )

        terminal = job is not None and job.state in {
            "succeeded",
            "completed",
            "failed",
            "cancelled",
            "skipped",
        }
        if public:
            terminal = terminal or request.state.task_terminal
        prefer_native = (
            public
            and terminal
            and not (
                job is not None
                and job.payload.get("execution_template")
                and view in {"outputs", "preview"}
            )
        )
        if prefer_native and not metadata_fallback:
            archived = await archive()
            if archived and archived["state"] == "not_archived":
                path, metadata_fallback = archived["live_path"], True
            elif archived and archived.get("download_available") is False:
                partial, view, metadata_fallback = archived, "preview", True
            elif archived and archived["state"] != "missing_file":
                if archived.get("archived") and archived["state"] == "directory":
                    archived["partial"] = True
                return respond(archived)
        query = {
            "job": str(job_id),
            "path": path,
            "offset": offset,
            "view": view,
            "binary_preview": settings.environment in {"development", "test"} and view != "log",
        }

        try:
            if download:
                query["view"] = "download"
            if job is not None and job.payload.get("execution_template"):
                result = await read_isolated(session, settings, job, query, run_id)
            elif binding:
                result = await read_bound(session, settings, resource, binding, query)
            else:
                result = {"state": "unverified" if terminal else "pending"}
        except STORAGE_ERRORS:
            result = {"state": "unavailable"}
        if partial:
            result = {**partial, "download_available": result["state"] == "text"}
        elif metadata_fallback and result["state"] in {
            "removed",
            "missing_file",
            "unverified",
            "pending",
        }:
            result = {"state": "not_archived"}
        elif (
            not metadata_fallback
            and not prefer_native
            and (
                result.get("partial")
                or result["state"]
                in {
                    "partial",
                    "removed",
                    "pending",
                    "unverified",
                    "unavailable",
                    "wrong_storage",
                    "missing_file",
                }
                or (
                    view == "outputs"
                    and result["state"] == "directory"
                    and not result["entries"]
                    and not offset
                )
            )
        ):
            archived = await archive()
            if (
                archived
                and archived["state"] != "missing_file"
                and (archived["state"] != "unavailable" or result["state"] != "directory")
            ):
                result = archived
    if (
        workspace_status
        and workspace_status["state"] == "unavailable"
        and result["state"] in {"removed", "pending", "unverified", "missing_file"}
    ):
        result = workspace_status
    if (
        not public
        and terminal
        and view == "directory"
        and not path
        and not offset
        and job is not None
        and getattr(job, "launch_sha256", None)
        and result["state"] not in {"directory", "forbidden"}
    ):
        from autoeval.catalog.datasets import canonical_manifest

        result = {
            "state": "directory",
            "archived": True,
            "partial": True,
            "more": False,
            "entries": [
                {
                    "name": "launch.json",
                    "directory": False,
                    "size": len(canonical_manifest(job.payload)),
                    "mtime": job.created_at.timestamp(),
                }
            ],
        }
    if (
        job is not None
        and not getattr(job, "workspace_sha256", None)
        and result.get("archived")
        and result["state"] == "directory"
    ):
        result["partial"] = True
    if result["state"] == "forbidden":
        raise HTTPException(403, "Protected path")
    return respond(result)


async def read_bound(session, settings, resource, binding, query):
    if query["view"] == "download":

        async def read(part):
            return await read_bound(session, settings, resource, binding, {**query, **part})

        return await collect_file(read, query["binary_preview"])
    adapter = await transport(session, settings, resource)
    result = await asyncio.to_thread(browse_store, adapter, binding, query)
    if (
        result["state"] in {"unavailable", "wrong_storage"}
        and resource["resource_kind"] == "docker_local"
    ):
        registered = list(
            await session.scalars(
                select(ResourceBinding.container_id).order_by(ResourceBinding.created_at.desc())
            )
        )
        alternatives = [value for value in registered if value != adapter.container_id]
        if alternatives:
            result = await asyncio.to_thread(browse_store, adapter, binding, query, alternatives)
    return result
