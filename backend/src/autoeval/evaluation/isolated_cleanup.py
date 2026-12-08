"""Retry removal only after the child has committed its terminal result."""

import asyncio
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import select

from autoeval.billing.transport import budget_ignored, execution_route
from autoeval.evaluation.models import (
    DatasetExecution,
    DatasetExecutionEnvironment,
    ExecutionRound,
    ExecutionShard,
    ExecutionShardEnvironment,
)
from autoeval.evaluation.resource_allocation import release
from autoeval.evaluation.workspace_archive import preserve_workspace
from autoeval.infrastructure.models import RunSnapshot
from autoeval.infrastructure.secrets import FileSecretStore
from autoeval.planning.planning_transport import IsolatedPlanningContainer, isolated_transport
from autoeval.resources.models import TargetBinding
from autoeval.resources.target_versions import frozen_version_id

log = logging.getLogger(__name__)


async def reclaim_pending(sessions, settings):
    for model, owner_column in (
        (DatasetExecutionEnvironment, DatasetExecutionEnvironment.dataset_execution_id),
        (ExecutionShardEnvironment, ExecutionShardEnvironment.shard_id),
    ):
        async with sessions() as session:
            owners = list(
                await session.scalars(
                    select(owner_column)
                    .where(model.state == "cleanup_pending")
                    .order_by(model.cleanup_attempted_at.asc().nulls_first(), owner_column)
                    .limit(100)
                )
            )
        for owner in owners:
            await reclaim_child(sessions, settings, owner, model=model)


async def preserve_before_removal(sessions, session, settings, adapter, owner, model):
    child_type = DatasetExecution if model is DatasetExecutionEnvironment else ExecutionShard
    child = await session.get_one(child_type, owner)
    if child.workspace_sha256:
        return
    container = await asyncio.to_thread(adapter._inspect_owned)
    if container is None:
        return
    await adapter.validate({"kind": "framework_smoke"})
    root = await adapter.job_root(str(owner))
    folder = f"{root}/{owner}"
    # Creation can fail before any job is submitted. Check both retained mounts
    # before classifying an empty workspace as never launched.
    script = (
        "import json,pathlib,sys; "
        "print(json.dumps(any(p.is_dir() and any(p.iterdir()) for p in "
        "[pathlib.Path(s) for s in sys.argv[1:] if s])))"
    )
    content = await asyncio.to_thread(
        adapter.command,
        [
            "exec",
            adapter.container_id,
            "python3",
            "-I",
            "-c",
            script,
            folder,
            adapter.host_output_path or "",
        ],
    )
    if not json.loads(content):
        return
    observation = await adapter.lookup(str(owner))
    if observation.state not in {"succeeded", "failed", "cancelled", "cleaned"}:
        raise RuntimeError("Job termination has not been verified")
    run_id = (
        child.run_id
        if child_type is DatasetExecution
        else (await session.get_one(ExecutionRound, child.round_id)).run_id
    )
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    inputs = snapshot.canonical_body["inputs"]
    target_id = inputs["target_id"]
    target = await session.get_one(TargetBinding, frozen_version_id(inputs))
    key = FileSecretStore(settings.secret_store_path).model_key(target.credential_ref)
    route = execution_route(
        settings,
        run_id,
        target_id,
        child.payload["dataset"],
        ignore_budget=budget_ignored(snapshot.canonical_body),
    )
    await preserve_workspace(
        sessions, settings, run_id, child, adapter, (key, route["api_key"] if route else key)
    )


async def reclaim_child(sessions, settings, owner, *, model=DatasetExecutionEnvironment):
    try:
        async with sessions() as session, session.begin():
            row = await session.get(model, owner, with_for_update=True)
            if row is None or row.state != "cleanup_pending":
                return
            row.cleanup_attempted_at = datetime.now(UTC)
            try:
                adapter = await isolated_transport(
                    session,
                    settings,
                    row.resource_id,
                    owner,
                    row.template,
                    container_id=row.container_id,
                )
                adapter.host_output_path = row.host_output_path
                if isinstance(adapter, IsolatedPlanningContainer):
                    await preserve_before_removal(
                        sessions, session, settings, adapter, owner, model
                    )
                removed = await adapter.remove()
            except (OSError, RuntimeError, ValueError):
                log.warning("Isolated cleanup deferred for child %s", owner)
                return
            if removed:
                await release(session, owner)
                row.state = "cleaned"
    except Exception:  # noqa: BLE001 -- isolate failures and retain capacity for retry
        log.warning("Isolated cleanup deferred for child %s", owner)
