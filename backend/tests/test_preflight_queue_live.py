"""Two real planning consumers, isolated PostgreSQL, and controlled DeepSWE checks."""

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database
from autoeval.planning import planning_worker, preflight_cache
from autoeval.planning.models import PlanningJob, PreflightWorkerHeartbeat
from autoeval.planning.preflight_slots import register_preflight_waiter
from autoeval.planning.preflight_status import preflight_status
from autoeval.resources.models import ResourceProvider, SSHResourceBinding


@pytest.fixture
async def queue_database(isolated_database_url):
    # serve() consumes all eligible work, so give this test an empty dedicated database.
    source = make_url(isolated_database_url)
    database = "ae_queue_test_" + uuid.uuid4().hex
    url = source.set(database=database).render_as_string(hide_password=False)
    admin = await asyncpg.connect(
        host=source.host,
        port=source.port,
        database=source.database,
        user=source.username,
        password=source.password,
    )
    try:
        await admin.execute(f'CREATE DATABASE "{database}"')
        try:
            await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                env={**os.environ, "AE_DATABASE_URL": url},
                check=True,
            )
            yield get_settings().model_copy(
                update={"database_url": SecretStr(url), "preflight_host_concurrency": 2}
            )
        finally:
            await admin.execute(f'DROP DATABASE "{database}" WITH (FORCE)')
    finally:
        await admin.close()


async def test_preflight_status_handles_worker_timeout_and_existing_jobs(queue_database):
    engine, sessions = create_database(queue_database)
    original = datetime.now(UTC) - timedelta(days=1)
    try:
        async with sessions.begin() as session:
            legacy = PlanningJob(
                kind="preflight",
                state="completed",
                payload={},
                result={
                    "preflight_progress": {
                        "events": [{"stage": "started", "at": original.isoformat()}]
                    }
                },
            )
            pending = PlanningJob(kind="preflight", state="pending", payload={})
            worker = PreflightWorkerHeartbeat(worker_id="fixture", last_seen_at=func.now())
            session.add_all([legacy, pending, worker])
            await session.flush()
            assert await preflight_status(session, legacy, queue_database) == {
                "started_at": original,
                "queue": None,
            }
            assert (await preflight_status(session, pending, queue_database))["queue"][
                "reason"
            ] == "awaiting_worker"
            worker.last_seen_at = func.now() - timedelta(seconds=16)
            await session.flush()
            assert (await preflight_status(session, pending, queue_database))["queue"][
                "reason"
            ] == "worker_offline"
            pending.result = {"preflight_wait": {"reason": "cleanup_pending"}}
            queue = (await preflight_status(session, pending, queue_database))["queue"]
            assert queue["reason"] == "cleanup_pending"
            assert queue["worker_online"] is False
            pending.state = "failed"
        # A late progress record must not make an already released failed check runnable again.
        progress = {"events": [{"stage": "failed"}]}
        await planning_worker.set_job(
            sessions, pending.id, state="running", result={"preflight_progress": progress}
        )
        async with sessions() as session:
            saved = await session.get_one(PlanningJob, pending.id)
            assert saved.state == "failed"
            assert saved.result["preflight_progress"] == progress
    finally:
        await engine.dispose()


async def test_full_lite_preflights_share_two_slots_across_workers(queue_database, monkeypatch):
    settings = queue_database
    engine, sessions = create_database(settings)
    template = {"family": "harbor", "image_id": "sha256:" + "1" * 64}
    tasks = {}
    began, finished = {}, {}
    release_lite = asyncio.Event()
    active = {}
    max_active = {}
    clock = asyncio.get_running_loop().time
    consumers = []

    monkeypatch.setenv("AE_PLANNING_JOB_KINDS", "preflight")
    monkeypatch.setattr(planning_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(preflight_cache, "execution_template", lambda *_: template)
    monkeypatch.setattr(planning_worker, "execution_template", lambda *_: template)
    monkeypatch.setattr("autoeval.planning.artifacts.write_manifest", lambda *_: None)

    async def fixed_adapter(_session, _settings, node, owner, _template):
        label = tasks[owner]

        class Adapter:
            async def ensure(self):
                assert label not in began
                began[label] = clock()
                active[node] = active.get(node, 0) + 1
                max_active[node] = max(max_active.get(node, 0), active[node])
                return owner.hex * 2

            async def preflight(self, checks):
                if label == "full":
                    await asyncio.sleep(40)
                if label == "lite":
                    await release_lite.wait()
                return {
                    "execution_ready": True,
                    "blocking_reasons": [],
                    "dataset_checks": [],
                    "supported_datasets": ["DeepSWE"],
                }

            async def remove(self):
                active[node] -= 1
                finished[label] = clock()
                return True

        return Adapter()

    monkeypatch.setattr(planning_worker, "isolated_transport", fixed_adapter)

    async def submit(label, node, selection=None):
        selection = selection or label
        job = PlanningJob(
            id=uuid.uuid4(),
            kind="preflight",
            payload={
                "tasks": [
                    {
                        "task_id": "DeepSWE",
                        "dataset": "DeepSWE",
                        "compilation": {"config": {}},
                        "manifest_id": selection,
                        "tool": {"revision": "fixture"},
                        "execution_template": template,
                        "assigned_resource_id": str(node),
                        "samples": list(range(113)) if label == "full" else [1],
                    }
                ]
            },
        )
        tasks[uuid.uuid5(job.id, "DeepSWE")] = label
        async with sessions.begin() as session:
            session.add(job)
            await session.flush()
            await register_preflight_waiter(session, job)
        return job.id

    async def status(identifier):
        async with sessions() as session:
            row = await session.get(PlanningJob, identifier)
            return row, await preflight_status(session, row, settings)

    async def wait_for(predicate, seconds):
        async with asyncio.timeout(seconds):
            while not predicate():
                for task in consumers:
                    if task.done():
                        task.result()
                await asyncio.sleep(0.025)

    try:
        nodes = [uuid.uuid4(), uuid.uuid4()]
        async with sessions.begin() as session:
            provider = ResourceProvider(name="fixture-ssh", kind="customer_ssh")
            session.add(provider)
            await session.flush()
            for i, node in enumerate(nodes):
                session.add(
                    SSHResourceBinding(
                        id=node,
                        provider_id=provider.id,
                        binding_key=f"node-{i}",
                        version=1,
                        host="localhost",
                        port=2222 + i,
                        username="fixture",
                        auth_kind="password",
                        fingerprint="SHA256:" + str(i) * 43,
                        workdir="/work",
                        credential_ref="test-ref",
                    )
                )

        full = await submit("full", nodes[0])
        assert (await status(full))[1]["queue"]["reason"] == "worker_offline"
        consumers.extend(asyncio.create_task(planning_worker.serve()) for _ in range(2))
        await wait_for(lambda: "full" in began, 10)
        await asyncio.sleep(4)
        submitted = clock()
        lite = await submit("lite", nodes[0])
        await wait_for(lambda: "lite" in began, 3)
        assert began["lite"] - submitted < 3
        duplicate = await submit("duplicate", nodes[0], selection="lite")
        third = await submit("third", nodes[0])
        other = await submit("other", nodes[1])
        await wait_for(lambda: "other" in began, 3)
        third_status = (await status(third))[1]
        assert third_status["started_at"] is None
        assert third_status["queue"] == {
            "reason": "host_capacity",
            "host_in_use": 2,
            "worker_online": True,
            "host_limit": 2,
        }
        assert "full" not in finished
        release_lite.set()
        await wait_for(lambda: "third" in began, 3)
        assert began["third"] - finished["lite"] < 3

        async with asyncio.timeout(50):
            while True:
                async with sessions() as session:
                    states = (
                        await session.scalars(
                            select(PlanningJob.state).where(
                                PlanningJob.id.in_([full, lite, duplicate, third, other])
                            )
                        )
                    ).all()
                if all(state == "completed" for state in states):
                    break
                assert not {"failed", "unresolved"}.intersection(states)
                await asyncio.sleep(0.1)
        assert max_active[str(nodes[0])] == 2
        assert "duplicate" not in began
        full_row, full_status = await status(full)
        lite_row, lite_status = await status(lite)
        key = "preflight_evidence"
        assert full_row.result[key]["container_id"] != lite_row.result[key]["container_id"]
        assert lite_status["started_at"] < full_row.updated_at and full_status["queue"] is None
        assert (await status(duplicate))[0].result[key]["source_job_id"] == str(lite)
    finally:
        release_lite.set()
        for task in consumers:
            task.cancel()
        await asyncio.gather(*consumers, return_exceptions=True)
        await engine.dispose()
