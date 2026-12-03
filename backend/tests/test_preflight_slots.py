"""Cross-session admission and recovery against an isolated migrated PostgreSQL."""

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from autoeval.infrastructure.config import Settings
from autoeval.infrastructure.db import create_database
from autoeval.planning import preflight_cache, preflight_slots
from autoeval.planning.models import PlanningArtifact, PlanningJob, PreflightSlot
from autoeval.planning.preflight_slots import PreflightDeferred, register_preflight_waiter
from autoeval.resources.models import ResourceProvider, SSHResourceBinding


@pytest.mark.asyncio
async def test_cross_worker_preflight_admission_and_recovery(isolated_database_url, monkeypatch):
    settings = Settings(database_url=isolated_database_url, preflight_host_concurrency=2)
    engine, sessions = create_database(settings)
    host = "SHA256:" + uuid.uuid4().hex
    rid = [uuid.uuid4() for _ in range(3)]
    provider = uuid.uuid4()
    jobs, artifacts = [], []
    monkeypatch.setattr(
        preflight_cache,
        "execution_template",
        lambda settings, resource, item: item["execution_template"],
    )

    async def enqueue(node, sample):
        item = {
            "task_id": "DeepSWE",
            "assigned_resource_id": str(node),
            "samples": [sample],
            "execution_template": {"image_id": "fixed"},
        }
        async with sessions() as session, session.begin():
            job = PlanningJob(kind="preflight", payload={"tasks": [item]})
            session.add(job)
            await session.flush()
            await register_preflight_waiter(session, job)
        jobs.append(job.id)
        return job.id, item

    async def run_check(job, run):
        return await preflight_cache.cached_isolated_check(
            sessions, settings, *job, {}, AsyncMock(), run
        )

    async def save(session, settings, kind, payload):
        row = PlanningArtifact(
            kind=kind, payload=payload, sha256="a" * 64, object_key=str(uuid.uuid4())
        )
        session.add(row)
        await session.flush()
        artifacts.append(row.id)
        return row

    monkeypatch.setattr(preflight_cache, "artifact", save)

    async def queued(job, reason):
        run = AsyncMock()
        with pytest.raises(PreflightDeferred, match=reason):
            await run_check(job, run)
        run.assert_not_called()

    async def occupied():
        async with sessions() as session:
            return set(
                await session.scalars(
                    select(PreflightSlot.job_id).where(
                        PreflightSlot.host_fingerprint == host, PreflightSlot.occupied
                    )
                )
            )

    async def pause(sessions, settings, job_id, item, check, report, *, checkpoint):
        started[job_id].set()
        await release[job_id].wait()
        return {
            "execution_ready": True,
            "preflight_evidence": {
                "source_job_id": str(job_id),
                "checked_at": datetime.now(UTC).isoformat(),
            },
        }

    running = []
    try:
        async with sessions() as session, session.begin():
            session.add(ResourceProvider(id=provider, kind="customer_ssh", name=str(provider)))
            await session.flush()
            for i, node in enumerate(rid):
                session.add(
                    SSHResourceBinding(
                        id=node,
                        provider_id=provider,
                        binding_key=str(node),
                        version=1,
                        host="test.invalid",
                        port=22,
                        username="test",
                        fingerprint=host if i < 2 else "SHA256:" + uuid.uuid4().hex,
                        workdir="/tmp",
                        auth_kind="private_key",
                        credential_ref="ref",
                    )
                )
        full = await enqueue(rid[0], "full")
        duplicate = await enqueue(rid[0], "full")
        lite = await enqueue(rid[1], "lite")  # Different binding, same physical host.
        third = await enqueue(rid[0], "third")
        other = await enqueue(rid[2], "other")
        await queued(third, "host_capacity")  # May not overtake older eligible work.
        started = {job: asyncio.Event() for job in jobs}
        release = {job: asyncio.Event() for job in jobs}
        running = [asyncio.create_task(run_check(job, pause)) for job in [full, lite, other]]
        await asyncio.wait_for(
            asyncio.gather(*(started[job[0]].wait() for job in [full, lite, other])), 3
        )
        assert await occupied() == {full[0], lite[0]}
        await queued(third, "host_capacity")
        await queued(duplicate, "matching_check")

        # Lowering the limit does not evict the two active checks.
        settings.preflight_host_concurrency = 1
        release[full[0]].set()
        await running[0]
        await queued(third, "host_capacity")
        cached, reused = await run_check(
            duplicate, AsyncMock(side_effect=AssertionError("duplicated SSH"))
        )
        assert reused and cached["preflight_evidence"]["source_job_id"] == str(full[0])
        release[lite[0]].set()
        release[other[0]].set()
        await asyncio.gather(*running)

        # Simulate worker loss after durable admission but before a cleanup confirmation.
        with pytest.raises(PreflightDeferred, match="cleanup_pending"):
            await run_check(
                third, AsyncMock(side_effect=PreflightDeferred("cleanup_pending", rid[0]))
            )
        assert await occupied() == {third[0]}
        adapter = AsyncMock()
        adapter.remove.side_effect = [OSError("ssh offline"), True]
        lookup = AsyncMock(return_value=adapter)
        monkeypatch.setattr(preflight_slots, "isolated_transport", lookup)
        async with sessions() as session, session.begin():
            (await session.get_one(PlanningJob, third[0])).cancel_requested = True
        with pytest.raises(PreflightDeferred, match="cleanup_pending"):
            await preflight_slots.reconcile_cancelled(sessions, settings, third[0], [third[1]])
        assert await occupied() == {third[0]}
        await preflight_slots.reconcile_cancelled(sessions, settings, third[0], [third[1]])
        assert not await occupied()
        assert all(
            call.args[3] == uuid.uuid5(third[0], "DeepSWE") for call in lookup.await_args_list
        )
        # If the check already finished, recover only its cleanup acknowledgement.
        next_job = await enqueue(rid[0], "checkpointed")
        outcome = {
            "execution_ready": True,
            "preflight_evidence": {
                "source_job_id": str(next_job[0]),
                "checked_at": datetime.now(UTC).isoformat(),
            },
        }

        async def lost_reply(*args, checkpoint):
            await checkpoint(outcome)
            raise PreflightDeferred("cleanup_pending", rid[0])

        with pytest.raises(PreflightDeferred, match="cleanup_pending"):
            await run_check(next_job, lost_reply)
        adapter.remove.side_effect = [OSError("offline"), True]
        replay = AsyncMock(side_effect=AssertionError("completed container was restarted"))
        with pytest.raises(PreflightDeferred, match="cleanup_pending"):
            await run_check(next_job, replay)
        result, reused = await run_check(next_job, replay)
        assert not reused and result == outcome
        assert not await occupied()
        async with sessions() as session:
            job = await session.get_one(PlanningJob, next_job[0])
            assert job.result["task_resources"]["DeepSWE"] == outcome
        replay.assert_not_called()
        # Share negative outcomes with existing contenders; later requests recheck.
        blocked = {"execution_ready": False, "blocking_reasons": ["fixture_blocked"]}
        for failed in (False, True):
            sample = "failure" if failed else "blocked"
            original = await enqueue(rid[0], sample)
            follower = await enqueue(rid[0], sample)
            if failed:
                with pytest.raises(RuntimeError, match="fixture error"):
                    await run_check(original, AsyncMock(side_effect=RuntimeError("fixture error")))
                with pytest.raises(RuntimeError, match="Concurrent preflight check failed"):
                    await run_check(follower, replay)
                async with sessions() as session:
                    for identifier, _ in (original, follower):
                        failed_job = await session.get_one(PlanningJob, identifier)
                        assert failed_job.state == "failed"
                        assert failed_job.result["error_code"] == "planning_operation_failed"

            else:
                assert await run_check(original, AsyncMock(return_value=blocked)) == (
                    blocked,
                    False,
                )
                assert await run_check(follower, replay) == (blocked, True)
            later = await enqueue(rid[0], sample)
            assert await run_check(later, AsyncMock(return_value=blocked)) == (blocked, False)
        replay.assert_not_called()
        no_cache = await enqueue(rid[0], "storage_offline")
        waiting = await enqueue(rid[0], "storage_offline")
        monkeypatch.setattr(
            preflight_cache, "artifact", AsyncMock(side_effect=OSError("S3 unavailable"))
        )
        assert await run_check(no_cache, AsyncMock(return_value=outcome)) == (outcome, False)
        assert await run_check(waiting, replay) == (outcome, True)
        replay.assert_not_called()
    finally:
        for task in running:
            if not task.done():
                task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        async with sessions() as session, session.begin():
            await session.execute(delete(PreflightSlot).where(PreflightSlot.job_id.in_(jobs)))
            await session.execute(
                delete(PlanningArtifact).where(PlanningArtifact.id.in_(artifacts))
            )
            await session.execute(delete(PlanningJob).where(PlanningJob.id.in_(jobs)))
            await session.execute(delete(SSHResourceBinding).where(SSHResourceBinding.id.in_(rid)))
            await session.execute(delete(ResourceProvider).where(ResourceProvider.id == provider))
        await engine.dispose()
