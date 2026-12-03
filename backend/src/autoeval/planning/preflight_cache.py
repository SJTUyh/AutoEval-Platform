"""Reuse fresh evidence and coordinate its production on the assigned SSH host."""

from datetime import UTC, datetime
from functools import partial

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import func, select

from autoeval.planning.artifacts import PREFLIGHT_TTL, artifact
from autoeval.planning.models import PlanningArtifact, PlanningJob
from autoeval.planning.planning_transport import execution_template
from autoeval.planning.preflight_slots import (
    PreflightCancelled,
    PreflightDeferred,
    active_checks,
    checkpoint_outcome,
    finish_slot,
    lock_host,
    mark_started,
    may_enter,
    release_slot,
    remove_owned,
    ticket_for,
)


def evidence_expires_at(evidence):
    return datetime.fromisoformat(evidence["checked_at"]) + PREFLIGHT_TTL


async def fresh_result(session, settings, item, key):
    if (
        execution_template(settings, item["assigned_resource_id"], item)
        != item["execution_template"]
    ):
        return None
    now = datetime.now(UTC)
    prior = await session.scalar(
        select(PlanningArtifact.payload)
        .where(
            PlanningArtifact.kind == "dataset_preflight",
            PlanningArtifact.created_at > now - PREFLIGHT_TTL,
            PlanningArtifact.payload["cache_key"].astext == key,
        )
        .order_by(PlanningArtifact.created_at.desc())
        .limit(1)
    )
    if prior and evidence_expires_at(prior["result"]["preflight_evidence"]) > now:
        return prior["result"]
    return None


def remember_result(job, item, result):
    current = job.result or {}
    job.result = {
        **current,
        "preflight_wait": None,
        "task_resources": {**current.get("task_resources", {}), item["task_id"]: result},
    }


def fail_preflight(job, error_type):
    job.state = "failed"
    job.updated_at = func.now()
    job.result = {
        **(job.result or {}),
        "preflight_wait": None,
        "exception_type": error_type,
        "error_code": "planning_operation_failed",
        "reason": "操作失败，请检查执行资源与工具版本；未确认提交结果前不会自动重试",
    }


async def admit(sessions, settings, job_id, item):
    """A successful reservation commits before any remote action; waiters release all DB locks."""
    resource = item["assigned_resource_id"]
    reason = None
    async with sessions() as session, session.begin():
        job = await session.get_one(PlanningJob, job_id, with_for_update=True)
        if job.cancel_requested:
            raise PreflightCancelled()
        slot = await ticket_for(session, job_id, item)
        await lock_host(session, slot.host_fingerprint)
        await session.refresh(slot)
        owner, key = slot.owner_id, slot.cache_key
        if slot.occupied:
            return owner, key, None, True, slot.outcome
        if slot.outcome:
            mark_started(job)
            await release_slot(session, owner)
            if slot.outcome.get("failed"):
                fail_preflight(job, "RuntimeError")
                return owner, key, None, False, slot.outcome
            prior = slot.outcome["result"]
            remember_result(job, item, prior)
            return owner, key, prior, False, None
        active = await active_checks(session, slot.host_fingerprint)
        if key in active:
            reason = "matching_check"
        else:
            prior = await fresh_result(session, settings, item, key)
            if prior is not None:
                mark_started(job)
                remember_result(job, item, prior)
                await release_slot(session, owner)
                return owner, key, prior, False, None
            if await may_enter(session, slot, active, settings.preflight_host_concurrency):
                slot.occupied = True
                mark_started(job)
                return owner, key, None, False, None
            reason = "host_capacity"
    # The waiting ticket must commit to preserve FIFO on the next pass.
    raise PreflightDeferred(reason, resource)


async def cached_isolated_check(sessions, settings, job_id, item, check, report, run):
    owner, key, prior, recover, outcome = await admit(sessions, settings, job_id, item)
    if outcome and not recover:
        raise RuntimeError("Concurrent preflight check failed")
    if prior is not None:
        return prior, True
    # A recorded outcome means checking finished; a lost cleanup acknowledgement
    # must not create a second container. Before this point ensure() adopts only
    # the matching container for uuid5(job, task).
    if recover:
        try:
            unchanged = (
                execution_template(settings, item["assigned_resource_id"], item)
                == item["execution_template"]
            )
        except (OSError, ValueError, KeyError):
            unchanged = False
        if outcome or not unchanged:
            await remove_owned(sessions, settings, job_id, item)
        if not unchanged:
            # The old evidence no longer authorizes this template. The worker
            # rechecks the current template before creating any container.
            outcome = None
    try:
        if outcome:
            if outcome.get("failed"):
                raise RuntimeError("Recovered failed preflight after confirmed cleanup")
            result = outcome["result"]
        else:
            result = await run(
                sessions,
                settings,
                job_id,
                item,
                check,
                report,
                checkpoint=partial(checkpoint_outcome, sessions, job_id, item),
            )
    except PreflightDeferred:
        raise
    except Exception as exc:
        if recover and not outcome:
            await remove_owned(sessions, settings, job_id, item)
        async with sessions() as session, session.begin():
            job = await session.get_one(PlanningJob, job_id, with_for_update=True)
            fail_preflight(job, type(exc).__name__)
            await finish_slot(session, owner, {"failed": True})
        raise
    try:
        async with sessions() as session, session.begin():
            if result["execution_ready"] and result.get("preflight_evidence"):
                await artifact(
                    session, settings, "dataset_preflight", {"cache_key": key, "result": result}
                )
            job = await session.get_one(PlanningJob, job_id, with_for_update=True)
            remember_result(job, item, result)
            await finish_slot(
                session, owner, None if result["execution_ready"] else {"result": result}
            )
    except (BotoCoreError, ClientError, OSError):
        # The reusable S3 cache is optional. Preserve the checked outcome for
        # this request and its waiting peers before the job publishes its own snapshot.
        async with sessions() as session, session.begin():
            job = await session.get_one(PlanningJob, job_id, with_for_update=True)
            remember_result(job, item, result)
            await finish_slot(session, owner, {"result": result})
    return result, False
