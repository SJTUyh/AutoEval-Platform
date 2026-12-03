"""Durable admission and recovery of per-dataset SSH preflight containers."""

import uuid

from sqlalchemy import delete, func, select, text, update

from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.inputs import preflight_task_identity
from autoeval.planning.models import PlanningJob, PreflightSlot
from autoeval.planning.output_mount import probe_output_path
from autoeval.planning.planning_transport import isolated_transport
from autoeval.resources.models import SSHResourceBinding
from autoeval.resources.ssh_resources import resource_data


class PreflightDeferred(Exception):
    """Release the job lock and let the scheduler visit other work."""

    def __init__(self, reason, resource_id):
        super().__init__(reason)
        self.reason = reason
        self.resource_id = str(resource_id)


class PreflightCancelled(Exception):
    pass


async def ticket_for(session, job_id, item):
    owner = uuid.uuid5(job_id, item["task_id"])
    slot = await session.get(PreflightSlot, owner)
    if slot is not None:
        return slot
    binding = await session.get_one(SSHResourceBinding, item["assigned_resource_id"])
    # Keep the cache identity compatible with dataset_preflight artifacts from earlier releases.
    key = digest(
        {
            "format": 3,
            "ssh": {**resource_data(binding), "credential_ref": binding.credential_ref},
            "task": preflight_task_identity(item),
            "samples": item.get("samples"),
        }
    )
    slot = PreflightSlot(
        owner_id=owner,
        job_id=job_id,
        task_id=item["task_id"],
        host_fingerprint=binding.fingerprint,
        cache_key=key,
        occupied=False,
    )
    session.add(slot)
    await session.flush()
    return slot


async def register_preflight_waiter(session, job):
    """Publish the first eligible dataset ticket in the same commit as the request."""
    tasks = job.payload.get("tasks") or []
    if not all(t.get("execution_template") or t.get("resolution_error") for t in tasks):
        return
    for item in tasks:
        if not item.get("resolution_error"):
            await ticket_for(session, job.id, item)
            return


async def lock_host(session, fingerprint):
    # Held only while deciding admission; remote I/O never runs under this lock.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:host, 0))"),
        {"host": "ssh-preflight:" + fingerprint},
    )


async def active_checks(session, fingerprint):
    return set(
        await session.scalars(
            select(PreflightSlot.cache_key).where(
                PreflightSlot.host_fingerprint == fingerprint, PreflightSlot.occupied
            )
        )
    )


async def may_enter(session, slot, active, limit):
    free = limit - len(active)
    if free <= 0:
        return False
    waiting = await session.execute(
        select(PreflightSlot.owner_id, PreflightSlot.cache_key)
        .join(PlanningJob, PlanningJob.id == PreflightSlot.job_id)
        .where(
            PreflightSlot.host_fingerprint == slot.host_fingerprint,
            ~PreflightSlot.occupied,
            PreflightSlot.outcome.is_(None),
            PlanningJob.state.in_(("pending", "running")),
            ~PlanningJob.cancel_requested,
        )
        .order_by(PlanningJob.created_at, PlanningJob.id)
    )
    # Count the first waiter for each distinct check. Duplicates share its evidence
    # and should not prevent an unrelated dataset from using the other slot.
    scheduled = set(active)
    for owner, key in waiting:
        if key in scheduled:
            continue
        if owner == slot.owner_id:
            return True
        scheduled.add(key)
        free -= 1
        if free == 0:
            break
    return False


def mark_started(job):
    if job.started_at is None:
        job.started_at = func.now()
    job.state = "running"
    wait = (job.result or {}).get("preflight_wait") or {}
    if wait.get("reason") in {"matching_check", "host_capacity"}:
        job.result = {**job.result, "preflight_wait": None}


async def discard_waiters(session, job_id):
    await session.execute(
        delete(PreflightSlot).where(PreflightSlot.job_id == job_id, ~PreflightSlot.occupied)
    )


async def checkpoint_outcome(sessions, job_id, item, result):
    owner = uuid.uuid5(job_id, item["task_id"])
    async with sessions() as session, session.begin():
        slot = await session.get_one(PreflightSlot, owner, with_for_update=True)
        slot.outcome = {"result": result} if result is not None else {"failed": True}


async def remove_owned(sessions, settings, job_id, item):
    """Confirm removal by deterministic owner, including leftovers from worker loss."""
    owner = uuid.uuid5(job_id, item["task_id"])
    resource_id = item["assigned_resource_id"]
    try:
        async with sessions() as session:
            adapter = await isolated_transport(
                session, settings, resource_id, owner, item["execution_template"]
            )
        adapter.host_output_path = probe_output_path(owner)
        adapter.output_probe = True
        if await adapter.remove():
            return
    except Exception as exc:
        raise PreflightDeferred("cleanup_pending", resource_id) from exc
    raise PreflightDeferred("cleanup_pending", resource_id)


async def release_slot(session, owner):
    await session.execute(delete(PreflightSlot).where(PreflightSlot.owner_id == owner))


async def finish_slot(session, owner, negative=None):
    # Positive evidence is shared through the normal TTL cache. A blocked or
    # failed check delivers its verdict only to requests already queued for it.
    if negative is not None:
        slot = await session.get_one(PreflightSlot, owner)
        await lock_host(session, slot.host_fingerprint)
        await session.execute(
            update(PreflightSlot)
            .where(
                PreflightSlot.cache_key == slot.cache_key,
                ~PreflightSlot.occupied,
                PreflightSlot.outcome.is_(None),
            )
            .values(outcome=negative)
        )
    await release_slot(session, owner)


async def reconcile_cancelled(sessions, settings, job_id, items):
    async with sessions() as session, session.begin():
        await discard_waiters(session, job_id)
        reserved = dict(
            (
                await session.execute(
                    select(PreflightSlot.task_id, PreflightSlot.owner_id).where(
                        PreflightSlot.job_id == job_id, PreflightSlot.occupied
                    )
                )
            ).all()
        )
    for item in items:
        if item["task_id"] in reserved:
            await remove_owned(sessions, settings, job_id, item)
            async with sessions() as session, session.begin():
                await release_slot(session, reserved[item["task_id"]])
