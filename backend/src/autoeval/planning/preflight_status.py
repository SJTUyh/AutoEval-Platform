"""Read-only dispatch information for the preflight selected by the caller."""

from datetime import datetime, timedelta

from sqlalchemy import func, select

from autoeval.planning.models import PreflightSlot, PreflightWorkerHeartbeat


def first_start(job):
    if job.started_at:
        return job.started_at
    progress = (job.result or {}).get("preflight_progress") or {}
    for event in progress.get("events", []):
        if event.get("stage") == "started" and isinstance(event.get("at"), str):
            try:
                return datetime.fromisoformat(event["at"])
            except ValueError:
                continue
    return None


async def preflight_status(session, job, settings):
    status = {"started_at": first_start(job), "queue": None}
    if job.state not in {"pending", "running"}:
        return status

    wait = (job.result or {}).get("preflight_wait") or {}
    reason = wait.get("reason")
    fresh = await session.scalar(
        select(PreflightWorkerHeartbeat.worker_id)
        .where(PreflightWorkerHeartbeat.last_seen_at > func.now() - timedelta(seconds=15))
        .limit(1)
    )
    if not fresh and reason != "cleanup_pending":
        reason = "worker_offline"
    if not reason and job.state == "running":
        return status

    slot = await session.scalar(select(PreflightSlot).where(PreflightSlot.job_id == job.id))
    count = limit = None
    if slot:
        active = set(
            await session.scalars(
                select(PreflightSlot.cache_key).where(
                    PreflightSlot.host_fingerprint == slot.host_fingerprint,
                    PreflightSlot.occupied.is_(True),
                )
            )
        )
        count, limit = len(active), settings.preflight_host_concurrency
        if reason not in {"worker_offline", "cleanup_pending"} and not slot.occupied:
            if slot.cache_key in active:
                reason = "matching_check"
            elif count >= limit:
                reason = "host_capacity"
            else:
                reason = "awaiting_worker"
    status["queue"] = {
        "reason": reason or "awaiting_worker",
        "worker_online": bool(fresh),
        "host_in_use": count,
        "host_limit": limit,
    }
    return status
