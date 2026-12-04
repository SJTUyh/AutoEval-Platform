"""Unified task contracts and isolated real PostgreSQL acceptance; never calls models."""

import asyncio
import copy
import os
import subprocess
import sys
import uuid
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from autoeval.catalog.registry import Asset, AssetVersion
from autoeval.entrypoints.api import create_app
from autoeval.evaluation.evaluation_tasks import SubmitTask
from autoeval.evaluation.models import DatasetExecution, DatasetExecutionEnvironment
from autoeval.evaluation.sample_progress import planned_sample_count
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.models import Base, EvaluationRun, Outbox, RunSnapshot
from autoeval.planning import PlanInput, PlanningJob
from autoeval.planning.planning_transport import PlanningRemoteContainer
from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding


def submission(datasets=("GPQA", "MMMU-Pro")):
    return {
        "target_id": str(uuid.uuid4()),
        "resource_id": str(uuid.uuid4()),
        "resource_kind": "customer_ssh",
        "dataset_concurrency": 2,
        "tasks": [
            {
                "task_id": d.replace("-", "_"),
                "dataset": d,
                "compilation_id": str(uuid.uuid4()),
                "manifest_id": str(uuid.uuid4()),
                "concurrency": 2,
            }
            for d in datasets
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("isolated", [True, False])
async def test_workflow_dispatch_preserves_dataset_isolation_queue(monkeypatch, isolated):
    from unittest.mock import AsyncMock

    from autoeval.entrypoints.worker import role_options
    from autoeval.evaluation import workflows

    queue = workflows.ISOLATED_DATASET_QUEUE
    workflow_queue = queue if isolated else "demo.workflow.v1"
    activity = AsyncMock()
    monkeypatch.setattr(workflows.workflow, "info", lambda: SimpleNamespace(task_queue=workflow_queue))
    monkeypatch.setattr(workflows.workflow, "execute_activity", activity)
    await workflows.PlannedEvaluationWorkflow().run("run-id")
    role = role_options(get_settings())["isolated-execution" if isolated else "planning-execution"]
    assert activity.await_args.kwargs["task_queue"] == role["task_queue"]
    assert role["activities"][0].__name__ == activity.await_args.args[0]


@pytest.mark.parametrize("request_model", [PlanInput, SubmitTask])
def test_four_dataset_concurrency(request_model):
    body = submission(("GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"))
    body["dataset_concurrency"] = len(body["tasks"])
    assert request_model(**body).dataset_concurrency == 4
    with pytest.raises(ValidationError):
        request_model(**{**body, "dataset_concurrency": 0})


@pytest.mark.parametrize(("snapshot", "expected"), [
    ({"samples": ["a", "b"]}, 2),
    ({"samples": []}, 0),
    ({"inputs": {"tasks": [{"samples": ["a"]}, {"samples": ["a", "b"]}]}}, 3),
    ({"inputs": {"tasks": [{"samples": ["a"]}, {}]}}, None),
    ({"task_type": "performance", "inputs": {"tasks": [{"samples": []}]}}, None),
    ({"fixture_environment": {"expected_cases": {"dataset": ["0", "1"]}}}, 2),
    ({}, None),
])
def test_frozen_sample_count(snapshot, expected):
    assert planned_sample_count(snapshot) == expected


@pytest.mark.parametrize("validity", ["partial", "complete"])
async def test_initial_detail_projects_current_native_dataset_summary(validity):
    from unittest.mock import AsyncMock

    from autoeval.evaluation.evaluation_tasks import project_follow_up_detail

    report = SimpleNamespace(
        execution_round=1,
        summary={
            "dataset_results": [
                {
                    "dataset_key": "DeepSWE",
                    "summary": {
                        "accuracy": 69.03,
                        "validity": validity,
                        "observed_cases": 1,
                        "expected_cases": 1,
                    },
                }
            ]
        },
    )
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[None, report]))
    data = {
        "state": "failed",
        "datasets": [
            {
                "task_id": "deep",
                "dataset": "DeepSWE",
                "state": "failed",
                "summary": {"accuracy": None, "diagnostic": "keep failure detail"},
            }
        ],
    }
    tasks = [{"task_id": "deep", "dataset": "DeepSWE", "samples": [{"sample_id": "a"}]}]
    await project_follow_up_detail(session, uuid.uuid4(), data, tasks)
    summary = data["datasets"][0]["summary"]
    assert summary["accuracy"] == 69.03
    assert summary["diagnostic"] == "keep failure detail"
    assert summary["progress"]["finish_count"] == 1
    assert data["datasets"][0]["state"] == "failed"


@pytest.mark.parametrize("observed,total", [(5, 5), (111, 113), (0, 5)])
def test_terminal_progress_uses_archived_samples(observed, total):
    from autoeval.evaluation.sample_progress import with_terminal_progress

    summary = {"observed_cases": observed, "attempt_count": 120, "upstream_total_score": 0}
    live = {"finish_count": 0, "total_count": total, "snapshot_kind": "live"}
    actual = with_terminal_progress(summary, total, live)
    assert actual == {
        **summary,
        "progress": {
            "source": "archived_case_executions", "snapshot_kind": "final",
            "finish_count": observed, "total_count": total,
        },
    }
    assert with_terminal_progress({}, total, live)["progress"]["snapshot_kind"] == "last_observed"
    assert with_terminal_progress(summary, 0, live) == summary
    assert with_terminal_progress({"observed_cases": total + 1}, total) == {"observed_cases": total + 1}


def test_submit_contract_has_only_final_parameters():
    body = submission()
    assert len(SubmitTask(**body).tasks) == 2
    for field in ("execution_plan_id", "throughput_profile_id", "recommend"):
        with pytest.raises(ValidationError):
            SubmitTask(**body, **{field: str(uuid.uuid4())})
    with pytest.raises(ValidationError, match="Duplicate"):
        SubmitTask(**{**body, "tasks": [body["tasks"][0]] * 2})
    legacy = copy.deepcopy(body)
    for task in legacy["tasks"]:
        task.pop("concurrency")
    assert SubmitTask(**legacy).model_dump(mode="json") == legacy


def test_execution_transport_does_not_require_planner(monkeypatch):
    monkeypatch.setattr("autoeval_runtime.planning_runtime.installed_revision", lambda _: None)
    transport = PlanningRemoteContainer(
        SimpleNamespace(workdir="/test", owner_id="test"), "c" * 64, "sha256:" + "d" * 64
    )
    assert "planning_runtime.py" in transport.files
    assert not any(name.startswith("deps/") for name in transport.files)


def test_remote_runtime_can_share_absolute_host_mount(monkeypatch):
    monkeypatch.setattr("autoeval_runtime.planning_runtime.installed_revision", lambda _: None)
    connection = SimpleNamespace(workdir="/test", owner_id="test")
    adapter = PlanningRemoteContainer(
        connection, "c" * 64, "sha256:" + "d" * 64, runtime_root="/acceptance/shared-runtime"
    )
    assert adapter.remote_dir.startswith("/acceptance/shared-runtime/")
    for invalid in ("relative", "/", "/acceptance/../outside"):
        with pytest.raises(ValueError, match="absolute directory"):
            PlanningRemoteContainer(
                connection, "c" * 64, "sha256:" + "d" * 64, runtime_root=invalid
            )


def test_api_starts_without_planner_package():
    script = """
import importlib.abc, sys
class NoPlanner(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith('autoeval_planner'):
            raise ModuleNotFoundError('Planner intentionally unavailable', name=fullname)
sys.meta_path.insert(0, NoPlanner())
from autoeval.entrypoints.api import create_app
assert '/api/autoeval/v1/evaluation-tasks' in create_app().openapi()['paths']
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


async def test_final_form_concurrency_cannot_override_scoring_lock(monkeypatch):
    from fastapi import HTTPException

    from autoeval.planning import PlanInput, resolve_inputs

    body = PlanInput(**submission(("GPQA",)))
    compiled = {
        "input_ready": True,
        "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
        "credential_binding": {"target_id": str(body.target_id)},
        "config": {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {"datasets": ["gpqa"], "batch_size": 1},
        },
        "locked_fields": {"params.batch_size": 1, "params.max_out_len": 100},
    }

    class Session:
        async def get(self, model, key):
            return {
                "StandardInputCompilation": SimpleNamespace(
                    payload=compiled, input_id=uuid.uuid4()
                ),
                "DatasetManifest": SimpleNamespace(id=key, dataset_version_id=uuid.uuid4()),
                "AssetVersion": SimpleNamespace(asset_id=uuid.uuid4()),
                "Asset": SimpleNamespace(asset_key="GPQA"),
                "StandardInputVersion": SimpleNamespace(benchmark="GPQA_Diamond"),
            }[model.__name__]

        async def scalar(self, query):
            return SimpleNamespace()

    async def target(*args):
        return {"model": "TEST", "base_url": "https://fixture.invalid"}

    monkeypatch.setattr("autoeval.evaluation.inputs.target_data", target)
    with pytest.raises(HTTPException, match="Standard lock conflicts") as exc:
        await resolve_inputs(Session(), get_settings(), body)
    assert exc.value.status_code == 422
    assert compiled["config"]["params"]["batch_size"] == 1


def _adaptor_body():
    payload = submission(("GPQA",))
    for task in payload["tasks"]:
        task.pop("concurrency")
    return PlanInput(**payload)


def _adaptor_compiled(target_id, **overrides):
    compiled = {
        "input_ready": True,
        "adaptor_revision": "955089ab32ef696c231d628f5ad0d9da28f430c4",
        "credential_binding": {"target_id": str(target_id)},
        "config": {
            "tool": "ais_bench",
            "subcommand": "llm_accuracy",
            "params": {"datasets": ["gpqa"]},
        },
        "locked_fields": {},
    }
    compiled.update(overrides)
    return compiled


def _adaptor_session(compiled, *, profile=True, manifest=True):
    class Session:
        async def get(self, model, key):
            return {
                "StandardInputCompilation": SimpleNamespace(
                    payload=compiled, input_id=uuid.uuid4()
                ),
                "DatasetManifest": SimpleNamespace(id=key, dataset_version_id=uuid.uuid4())
                if manifest
                else None,
                "AssetVersion": SimpleNamespace(asset_id=uuid.uuid4()),
                "Asset": SimpleNamespace(asset_key="GPQA"),
                "StandardInputVersion": SimpleNamespace(benchmark="GPQA_Diamond"),
            }[model.__name__]

        async def scalar(self, query):
            if not profile:
                return None
            return SimpleNamespace(contract={"family": "aisbench"}, sha256="c" * 64)

    return Session()


def _patch_adaptor_resolution(monkeypatch):
    from autoeval.evaluation.inputs import resolve_inputs

    async def target(*args):
        return {"model": "TEST", "base_url": "https://fixture.invalid"}

    monkeypatch.setattr("autoeval.evaluation.inputs.target_data", target)
    monkeypatch.setattr(
        "autoeval.planning.planning_transport.select_execution_template",
        lambda *args: (
            "resource",
            {"family": "aisbench", "image_id": "sha256:" + "a" * 64, "readonly_mounts": []},
        ),
    )
    return resolve_inputs


async def test_unknown_adaptor_revision_does_not_block_submission(monkeypatch):
    body = _adaptor_body()
    compiled = _adaptor_compiled(body.target_id, adaptor_revision="0" * 40)
    resolve_inputs = _patch_adaptor_resolution(monkeypatch)
    result = await resolve_inputs(
        _adaptor_session(compiled), get_settings(), body, preview=True
    )
    assert len(result["tasks"]) == 1


async def test_missing_adaptor_revision_still_blocks_submission(monkeypatch):
    from fastapi import HTTPException

    body = _adaptor_body()
    compiled = _adaptor_compiled(body.target_id)
    compiled.pop("adaptor_revision")
    resolve_inputs = _patch_adaptor_resolution(monkeypatch)
    with pytest.raises(HTTPException, match="adaptor revision") as exc:
        await resolve_inputs(_adaptor_session(compiled), get_settings(), body, preview=True)
    assert exc.value.status_code == 422


async def test_missing_profile_error_is_actionable(monkeypatch):
    from fastapi import HTTPException

    body = _adaptor_body()
    compiled = _adaptor_compiled(body.target_id)
    resolve_inputs = _patch_adaptor_resolution(monkeypatch)
    with pytest.raises(HTTPException, match="登记评分规则") as exc:
        await resolve_inputs(
            _adaptor_session(compiled, profile=False), get_settings(), body, preview=True
        )
    assert exc.value.status_code == 422


async def test_missing_manifest_error_is_actionable(monkeypatch):
    from fastapi import HTTPException

    body = _adaptor_body()
    compiled = _adaptor_compiled(body.target_id)
    resolve_inputs = _patch_adaptor_resolution(monkeypatch)
    with pytest.raises(HTTPException, match="登记样本清单") as exc:
        await resolve_inputs(
            _adaptor_session(compiled, manifest=False), get_settings(), body, preview=True
        )
    assert exc.value.status_code == 404


async def check_unresolved_recovery(sessions, settings, client, run_id, remote, container_id, *, cancelled):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock, Mock

    from autoeval.evaluation import orchestration
    from autoeval.evaluation.models import CapacityLease
    from autoeval.evaluation.resource_allocation import acquire
    from autoeval.planning.planning_transport import IsolatedPlanningContainer

    remote.ensure.side_effect = None
    remote.submit.reset_mock()
    remote.submit.side_effect = OSError("lost submit reply")
    polls = 0

    def stop_after_submit():
        nonlocal polls
        polls += 1
        if polls == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await orchestration.execute(sessions, settings, run_id, stop_after_submit)
    next_owner = uuid.uuid4()
    async with sessions() as session:
        child = await session.scalar(select(DatasetExecution).where(DatasetExecution.run_id == run_id))
        lease_query = select(CapacityLease).where(CapacityLease.owner_id == child.id)
        lease = await session.scalar(lease_query)
        assert child.state == "unresolved" and not lease.released
        # The waiting request needs all the network slots on the same node.
        frozen = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
        resource = frozen.canonical_body["resource"]
        demand = {**lease.demand, "networks": resource["network_available"]}
        assert not await acquire(session, next_owner, resource, demand)

    if cancelled:
        response = await client.post(f"/api/autoeval/v1/evaluation-tasks/{run_id}/cancel")
        assert response.status_code == 202
        absent = object.__new__(IsolatedPlanningContainer)
        absent.name = "autoeval-task-" + str(child.id)
        absent.expected_container_id = container_id
        absent.control = SimpleNamespace(
            connect=nullcontext, command=Mock(side_effect=[OSError("SSH offline"), b"", b""])
        )
        remote.cancel = absent.cancel
    else:
        remote.status = AsyncMock(
            side_effect=[SimpleNamespace(state="unknown"), SimpleNamespace(state="cleaned")]
        )
    remote.remove.reset_mock()
    async with asyncio.timeout(8):
        await orchestration.execute(sessions, settings, run_id)
    remote.submit.assert_awaited_once()
    remote.remove.assert_awaited_once()
    expected_state = "cancelled" if cancelled else "failed"
    async with sessions() as session:
        assert (await session.get(EvaluationRun, run_id)).state == expected_state
        terminal = await session.get(DatasetExecution, child.id)
        assert terminal.state == expected_state
        assert terminal.summary["reason"] == (
            "recorded_container_missing" if cancelled else "remote_job_already_cleaned"
        )
        assert (await session.scalar(lease_query)).released
        assert await acquire(session, next_owner, resource, demand)


@pytest.mark.skipif(
    not os.getenv("AE_INFRA_TEST"), reason="Explicit PostgreSQL acceptance required"
)
async def test_unified_tasks_isolated_postgres(monkeypatch):
    # Dedicated temporary DB: the running development dispatcher cannot see these intents.
    source = make_url(get_settings().database_url.get_secret_value())
    database = "autoeval_tasks_test_" + uuid.uuid4().hex
    admin = await asyncpg.connect(
        host=source.host,
        port=source.port or 5432,
        user=source.username,
        password=source.password,
        database=source.database,
    )
    await admin.execute(f'CREATE DATABASE "{database}"')
    settings = get_settings().model_copy(
        update={
            "database_url": SecretStr(
                source.set(database=database).render_as_string(hide_password=False)
            ),
            "evaluation_origin": "real",
            "allowed_model_hosts": ["fixture.invalid"],
        }
    )
    app = create_app(settings)
    try:
        setup_engine = create_async_engine(settings.database_url.get_secret_value())
        try:
            async with setup_engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await setup_engine.dispose()
        async with app.router.lifespan_context(app):
            async with app.state.sessions() as session, session.begin():
                asset = Asset(asset_key="test-model", kind="model", name="Test model")
                session.add(asset)
                await session.flush()
                version = AssetVersion(asset_id=asset.id, version="test", metadata_json={})
                session.add(version)
                await session.flush()
                target = TargetBinding(
                    model_version_id=version.id,
                    base_url="https://fixture.invalid",
                    remote_model="acceptance-model",
                    credential_ref="0" * 32,
                )
                session.add(target)
                await session.flush()
                target_id = str(target.id)
                provider = ResourceProvider(name="R13 PostgreSQL fixture", kind="customer_ssh")
                session.add(provider)
                await session.flush()
                resource = SSHResourceBinding(
                    provider_id=provider.id,
                    binding_key="r13-fixture",
                    version=1,
                    host="fixture.invalid",
                    port=22,
                    username="tester",
                    fingerprint="SHA256:" + "a" * 43,
                    workdir="/work",
                    auth_kind="private_key",
                    credential_ref="0" * 32,
                )
                session.add(resource)
                await session.flush()
                resource_id = str(resource.id)

            template = {"family": "aisbench", "revision": "test", "image_id": "sha256:" + "a" * 64}

            async def resolve(session, settings, body):
                inputs = body.model_dump(mode="json")
                for t in inputs["tasks"]:
                    t.update(
                        concurrency=t.get("concurrency") or 1,
                        assigned_resource_id=inputs["resource_id"],
                        assigned_resource_kind=inputs["resource_kind"],
                        execution_template={
                            **template,
                            "family": "harbor"
                            if t["dataset"] in {"DeepSWE", "AutomationBench"}
                            else "aisbench",
                        },
                        samples=[{"sample_id": "0", "tool_case_id": "0"}],
                        manifest_sha256="a" * 64,
                        tool={},
                        subset_scope="lite",
                        compilation={
                            "config": {"params": {"abbr": "fixture", "batch_size": t.get("concurrency") or 1}}
                        },
                    )
                return inputs

            async def preflight(session, inputs, **kwargs):
                return SimpleNamespace(
                    sha256="b" * 64,
                    payload={
                        "execution_ready": True,
                        "execution_templates": {
                            task["task_id"]: task["execution_template"] for task in inputs["tasks"]
                        },
                        "planner_ready": False,
                        "supported_datasets": [task["dataset"] for task in inputs["tasks"]],
                        "node_id": "postgres-fixture-node",
                        "network_available": 16,
                        "cpu_cores": 16,
                        "mem_mb": 65536,
                        "disk_gb": 100,
                    },
                )

            monkeypatch.setattr("autoeval.evaluation.submission.resolve_inputs", resolve)
            monkeypatch.setattr("autoeval.evaluation.submission.current_preflight", preflight)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as c:
                body = submission()
                body.update(target_id=target_id, resource_id=resource_id)
                body["dataset_concurrency"] = 2

                async def send(key, value):
                    return await c.post(
                        "/api/autoeval/v1/evaluation-tasks",
                        json=value,
                        headers={"Idempotency-Key": key},
                    )

                a, b = await asyncio.gather(send("same-intent", body), send("same-intent", body))
                assert a.status_code == b.status_code == 202, (a.text, b.text)
                rid = a.json()["data"]["run_id"]
                assert b.json()["data"]["run_id"] == rid
                changed = copy.deepcopy(body)
                changed["tasks"][0]["concurrency"] = 3
                assert (await send("same-intent", changed)).status_code == 409
                new_request = await send("new-identical-task", body)
                assert new_request.status_code == 202
                second_run = new_request.json()["data"]["run_id"]
                assert second_run != rid
                async with app.state.sessions() as session:
                    assert (
                        await session.scalar(select(func.count()).select_from(EvaluationRun)) == 2
                    )
                    outbox = list(await session.scalars(select(Outbox)))
                    assert len(outbox) == 2
                    from autoeval.evaluation.workflows import ISOLATED_DATASET_QUEUE

                    assert all(row.payload["workflow_queue"] == ISOLATED_DATASET_QUEUE for row in outbox)
                    assert await session.scalar(select(func.count()).select_from(PlanningJob)) == 0
                    frozen = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == uuid.UUID(rid))
                    )
                    assert frozen.canonical_body["inputs"]["tasks"][0]["concurrency"] == 2
                    assert frozen.canonical_body["estimate"] is None
                detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{rid}")).json()["data"]
                assert len(detail["datasets"]) == 2
                second_detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{second_run}")).json()["data"]
                assert {d["id"] for d in detail["datasets"]}.isdisjoint(
                    d["id"] for d in second_detail["datasets"]
                )
                for child in detail["datasets"] + second_detail["datasets"]:
                    env = child["execution_environment"]
                    assert env["state"] == "waiting_capacity" and env["container_id"] is None
                    assert env["host_output_path"] is None
                    assert env["host"] == "fixture.invalid" and child["selected_cases"] == 1
                legacy_body = {
                    "config_version_id": str(uuid.uuid4()), "target_id": target_id,
                    "resource_id": resource_id, "run_mode": "exploration", "max_model_requests": 1,
                }
                for endpoint, kind in (("runs", "customer_ssh"), ("aisbench-monitored/runs", "aisbench_monitor")):
                    blocked = await c.post(
                        f"/api/autoeval/v1/{endpoint}", json={**legacy_body, "resource_kind": kind},
                        headers={"Idempotency-Key": "new-legacy"},
                    )
                    assert blocked.status_code == 422 and "evaluation-tasks" in blocked.text
                files = f"/api/autoeval/v1/evaluation-tasks/{rid}/executor-files"
                jobs = (await c.get(files)).json()["data"]
                assert {job["id"] for job in jobs} == {row["id"] for row in detail["datasets"]}
                other_files = f"/api/autoeval/v1/evaluation-tasks/{second_run}/executor-files"
                assert (await c.get(f"{other_files}/{jobs[0]['id']}")).status_code == 404
                public = f"/api/autoeval/v1/evaluation-tasks/{rid}/jobs"
                job_id = jobs[0]["id"]
                assert {j["id"] for j in (await c.get(public)).json()["data"]} == {j["id"] for j in jobs}
                for endpoint in ("log", "outputs", "preview?path=output/result.json"):
                    foreign = f"/api/autoeval/v1/evaluation-tasks/{second_run}/jobs/{job_id}/{endpoint}"
                    assert (await c.get(foreign)).status_code == 404
                    reply = await c.get(f"{public}/{job_id}/{endpoint}")
                    assert reply.json()["data"]["state"] == "pending"
                    assert reply.headers["Cache-Control"] == "no-store"
                for path in ("tool.log", "output/../result", "outputs/private.key", "output"):
                    assert (await c.get(f"{public}/{job_id}/preview", params={"path": path})).status_code == 403
                assert detail["snapshot"]["dataset_concurrency"] == 2
                first = (await c.get("/api/autoeval/v1/evaluation-tasks?limit=1")).json()
                assert first["statistics"]["total"] == 2 and first["next_offset"] == 1
                second = (await c.get("/api/autoeval/v1/evaluation-tasks?limit=1&offset=1")).json()
                assert first["data"][0]["id"] != second["data"][0]["id"]
                assert first["data"][0]["sample_count"] == second["data"][0]["sample_count"] == 2
                assert detail["snapshot"]["sample_count"] == 2
                assert (await c.get("/api/autoeval/v1/evaluation-tasks?state=completed")).json()[
                    "statistics"
                ]["total"] == 0
                async with app.state.sessions() as session, session.begin():
                    children = (
                        await session.scalars(
                            select(DatasetExecution).where(
                                DatasetExecution.run_id == uuid.UUID(rid)
                            )
                        )
                    ).all()
                    for index, child in enumerate(children):
                        session.add(
                            DatasetExecutionEnvironment(
                                dataset_execution_id=child.id,
                                resource_id=uuid.UUID(resource_id),
                                template=template,
                                container_id=str(index + 1) * 64,
                                state="cleanup_pending",
                            )
                        )
                    children[0].state = "succeeded"
                    children[1].state = "failed"
                    children[1].summary = {"reason": "TEST-partial-failure"}
                assert (
                    await c.post(f"/api/autoeval/v1/evaluation-tasks/{rid}/cancel")
                ).status_code == 202
                async with app.state.sessions() as session:
                    assert (await session.get(EvaluationRun, uuid.UUID(rid))).cancel_requested_at
                detail = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{rid}")).json()["data"]
                environments = [row["execution_environment"] for row in detail["datasets"]]
                assert {row["resource_id"] for row in environments} == {resource_id}
                assert {row["container_id"] for row in environments} == {"1" * 12, "2" * 12}
                assert {row["state"] for row in environments} == {"cleanup_pending"}
                # Historical tasks normalize to one dataset without rewriting snapshots.
                async with app.state.sessions() as session, session.begin():
                    legacy = EvaluationRun(
                        trigger_scope="local-operator:evaluation",
                        idempotency_key="old",
                        request_hash="c" * 64,
                        run_mode="exploration",
                        created_by="operator",
                    )
                    session.add(legacy)
                    await session.flush()
                    legacy_id = legacy.id
                    session.add(
                        RunSnapshot(
                            run_id=legacy.id,
                            schema_version="legacy.v1",
                            sha256="c" * 64,
                            canonical_body={
                                "execution_origin": "real",
                                "remote_model": "TEST-hidden",
                            },
                        )
                    )
                assert (await c.get("/api/autoeval/v1/evaluation-tasks")).json()["statistics"][
                    "total"
                ] == 2
                assert (await c.get("/api/autoeval/v1/evaluation-tasks?include_test=true")).json()[
                    "statistics"
                ]["total"] == 3
                old = (await c.get(f"/api/autoeval/v1/evaluation-tasks/{legacy_id}")).json()["data"]
                assert len(old["datasets"]) == 1

                # Separate paid-probe scope: different submission keys must still not duplicate
                # the same active or unresolved model/resource operation.
                async def ready(*args):
                    return True

                async def no_object_write(*args, **kwargs):
                    return None

                monkeypatch.setattr("autoeval.planning.probe_dispatch.consumer_ready", ready)
                monkeypatch.setattr("autoeval.planning.routes.artifact", no_object_write)
                probe_body = {
                    "target_id": target_id,
                    "resource_id": body["resource_id"],
                    "resource_kind": "customer_ssh",
                    "concurrency": [1],
                }

                async def probe(key):
                    return await c.post(
                        "/api/autoeval/v1/planning/probes",
                        json=probe_body,
                        headers={"Idempotency-Key": key},
                    )

                responses = await asyncio.gather(probe("probe-a"), probe("probe-b"))
                assert sorted(r.status_code for r in responses) == [202, 409]
                saved = next(r for r in responses if r.status_code == 202).json()["data"]
                async with app.state.sessions() as session, session.begin():
                    original_probe = await session.get(PlanningJob, uuid.UUID(saved["id"]))
                    original_probe.state = "unresolved"
                active = (
                    await c.get(
                        "/api/autoeval/v1/planning/active-probe",
                        params={
                            "target_id": target_id,
                            "resource_id": body["resource_id"],
                            "resource_kind": "customer_ssh",
                        },
                    )
                ).json()["data"]
                assert active["id"] == saved["id"] and active["state"] == "unresolved"
                assert (await probe("probe-c")).status_code == 409
                async with app.state.sessions() as session:
                    assert await session.scalar(select(func.count()).select_from(PlanningJob)) == 1
                probe_body["resource_id"] = str(uuid.uuid4())
                queued = (await probe("probe-other-resource")).json()["data"]
                assert (
                    await c.post(f"/api/autoeval/v1/planning/probes/{queued['id']}/cancel")
                ).status_code == 202
                assert (await c.get(f"/api/autoeval/v1/planning/probes/{queued['id']}")).json()[
                    "data"
                ]["state"] == "cancelled"
                # Expired preflight is refreshed without issuing a generating request.
                from autoeval.planning.planning_worker import ProbePreflightBlocked, execute_job

                class ProbeAdapter:
                    checks = 0
                    submits = 0

                    async def preflight(self):
                        self.checks += 1
                        return {"planner_ready": False}

                    async def submit(self, *args):
                        self.submits += 1
                        raise AssertionError("No model calls during validation")

                adapter = ProbeAdapter()

                async def transport(*args):
                    return adapter

                async def expired(*args, **kwargs):
                    return None

                monkeypatch.setattr("autoeval.planning.planning_worker.transport", transport)
                monkeypatch.setattr("autoeval.planning.planning_worker.current_preflight", expired)
                async with app.state.sessions() as session, session.begin():
                    candidate = PlanningJob(
                        kind="probe",
                        state="pending",
                        payload={
                            **probe_body,
                            "requests_per_level": 2,
                            "prompt_tokens": 512,
                            "max_tokens": 512,
                        },
                    )
                    session.add(candidate)
                    await session.flush()
                    probe_id = candidate.id
                with pytest.raises(ProbePreflightBlocked, match="未提交模型请求"):
                    await execute_job(app.state.sessions, settings, probe_id)
                assert adapter.checks == 1 and adapter.submits == 0

                # Read-only remote reconciliation and explicit audited closure.
                async def status(job):
                    return SimpleNamespace(state="unknown")

                adapter.status = status
                monkeypatch.setattr("autoeval.planning.planning_transport.transport", transport)
                path = "/api/autoeval/v1/planning/probes/" + saved["id"]
                close = {
                    "reason": "TEST historical evidence unavailable",
                    "acknowledge_unknown": True,
                }
                assert (await c.post(path + "/close", json=close)).status_code == 409
                checked = await c.post(path + "/reconcile")
                assert checked.status_code == 200, checked.text
                assert checked.json()["data"]["state"] == "unresolved"
                closed = await c.post(path + "/close", json=close)
                assert closed.status_code == 200, closed.text
                assert closed.json()["data"]["result"]["closure"]["execution_outcome"] == "unknown"
                from autoeval.infrastructure.audit import AuditEvent

                async with app.state.sessions() as session:
                    event = await session.scalar(
                        select(AuditEvent).where(AuditEvent.resource_id == saved["id"])
                    )
                    assert event.details["previous_result"]["remote_check"]["state"] == "unknown"
                assert adapter.submits == 0

                from unittest.mock import AsyncMock

                from autoeval.evaluation import isolated_cleanup, orchestration
                from autoeval.evaluation.models import CapacityLease
                from autoeval.planning.planning_transport import HarborDaemonUnavailable

                harbor = submission(("DeepSWE",))
                harbor.update(target_id=target_id, resource_id=resource_id)
                accepted = await send("r13-harbor-start-failure", harbor)
                assert accepted.status_code == 202, accepted.text
                harbor_id = uuid.UUID(accepted.json()["data"]["run_id"])
                container_id = "d" * 64
                remote = SimpleNamespace(
                    ensure=AsyncMock(side_effect=HarborDaemonUnavailable(container_id)),
                    submit=AsyncMock(),
                    remove=AsyncMock(return_value=True),
                )
                execution_transport = AsyncMock(return_value=remote)
                cleanup_transport = AsyncMock(return_value=remote)
                monkeypatch.setattr(orchestration, "isolated_transport", execution_transport)
                monkeypatch.setattr(isolated_cleanup, "isolated_transport", cleanup_transport)
                monkeypatch.setattr(
                    orchestration, "execution_template", lambda settings, resource, task: task["execution_template"]
                )
                monkeypatch.setattr(orchestration.FileSecretStore, "get", lambda *a: "test-only")
                monkeypatch.setattr(
                    "autoeval.billing.transport.execution_route", lambda *a, **kw: None
                )
                monkeypatch.setattr(orchestration, "write_manifest", lambda *a: None)
                monkeypatch.setattr(
                    "autoeval.reporting.task_reports.publish_task_report", AsyncMock()
                )
                async with asyncio.timeout(10):
                    await orchestration.execute(app.state.sessions, settings, harbor_id)
                remote.ensure.assert_awaited_once()
                remote.submit.assert_not_awaited()
                remote.remove.assert_awaited_once()
                assert cleanup_transport.await_args.kwargs["container_id"] == container_id

                async with app.state.sessions() as session:
                    run = await session.get(EvaluationRun, harbor_id)
                    child = await session.scalar(
                        select(DatasetExecution).where(DatasetExecution.run_id == harbor_id)
                    )
                    environment = await session.get(DatasetExecutionEnvironment, child.id)
                    lease = await session.scalar(
                        select(CapacityLease).where(CapacityLease.owner_id == child.id)
                    )
                    assert run.state == child.state == "failed"
                    assert environment.state == "cleaned" and lease.released

                import json
                from pathlib import Path

                from autoeval.reporting.models import CaseExecutionRecord, UnifiedCollection

                accepted = await send("r13-harbor-archive-retry", harbor)
                assert accepted.status_code == 202
                retry_id = uuid.UUID(accepted.json()["data"]["run_id"])
                fixture_path = Path(__file__).parent / "fixtures/unified_outputs/deepswe.json"
                unified = json.loads(fixture_path.read_bytes())
                case = next(case for case in unified["cases"] if case["status"] == "success")
                unified["cases"] = [{**case, "case_id": "0", "dataset": "DeepSWE"}]
                unified["case_count"] = 1
                remote.ensure.reset_mock(side_effect=True, return_value=True)
                remote.ensure.return_value = container_id
                remote.status = AsyncMock(return_value=SimpleNamespace(state="succeeded"))
                remote.progress = AsyncMock(side_effect=OSError("Progress temporarily unavailable"))
                remote.collect = AsyncMock(
                    return_value={"result": {"unified_result": unified, "tool_exit_code": 0}}
                )
                remote.remove.reset_mock()

                objects = {}
                failed_writes = []

                def put_object(settings, key, raw):
                    if key.startswith("unified-results/") and not failed_writes:
                        failed_writes.append(key)
                        raise OSError("Injected object store outage")
                    objects[key] = raw

                async def report_terminal_lease(*args):
                    async with app.state.sessions() as session:
                        child = await session.scalar(
                            select(DatasetExecution).where(DatasetExecution.run_id == retry_id)
                        )
                        lease = await session.scalar(
                            select(CapacityLease).where(CapacityLease.owner_id == child.id)
                        )
                        if failed_writes and remote.collect.await_count == 2:
                            assert child.summary["archive_pending"] is True
                            assert child.summary["archive_error_type"] == "OSError"
                            assert not lease.released
                            remote.remove.assert_not_awaited()
                    return {"result": {
                        "unified_result": unified,
                        "tool_exit_code": 0,
                        "job_outputs": [{"path": "output/verifier/run.log", "size": 90_000}],
                    }}

                remote.job_root = AsyncMock(return_value="/jobs")
                monkeypatch.setattr(
                    "autoeval.planning.planning_observations.collect_file",
                    AsyncMock(return_value={"state": "missing_file"}),
                )
                remote.collect.side_effect = report_terminal_lease
                for module in (
                    "autoeval.planning.artifacts",
                    "autoeval.reporting.unified_outputs",
                    "autoeval.reporting.langfuse_integration",
                ):
                    monkeypatch.setattr(module + ".write_manifest", put_object)
                # Simulate Worker loss after the daemon accepted the first submission.
                remote.submit.side_effect = asyncio.CancelledError
                with pytest.raises(asyncio.CancelledError):
                    await orchestration.execute(app.state.sessions, settings, retry_id)
                async with app.state.sessions() as session:
                    saved_child = await session.scalar(
                        select(DatasetExecution).where(DatasetExecution.run_id == retry_id)
                    )
                    saved_environment = await session.get(
                        DatasetExecutionEnvironment, saved_child.id
                    )
                    assert saved_child.state == saved_environment.state == "submitting"
                    assert saved_environment.container_id == container_id
                remote.remove.assert_not_awaited()
                remote.submit.side_effect = None

                # A broken archive must stop fetching the same result and retain the
                # original job. A replacement activity can resume after the repair.
                class StopPolling(Exception):
                    pass

                ticks = iter(range(8))

                def heartbeat():
                    if next(ticks, None) is None:
                        raise StopPolling

                with monkeypatch.context() as m:
                    from itertools import count

                    m.setattr(orchestration, "time", SimpleNamespace(monotonic=count(0, 40).__next__))
                    failure = ValueError("private detail")
                    errors = [failure, OSError(), OSError(), failure, failure, failure]
                    m.setattr(remote, "collect", AsyncMock(side_effect=errors))
                    with pytest.raises(StopPolling):
                        await orchestration.execute(app.state.sessions, settings, retry_id, heartbeat)
                    assert remote.collect.await_count == len(errors)
                    remote.remove.assert_not_awaited()
                    async with app.state.sessions() as session:
                        paused = await session.get(DatasetExecution, saved_child.id)
                        assert paused.summary["archive_pending"]
                        assert "自动归档已暂停" in paused.summary["diagnostic"]
                        assert "private detail" not in str(paused.summary)

                async with asyncio.timeout(15):
                    await orchestration.execute(app.state.sessions, settings, retry_id)

                remote.submit.assert_awaited_once()
                remote.ensure.assert_awaited_once()
                assert execution_transport.await_args.kwargs["container_id"] == container_id
                assert all(
                    call.args[0].submission_key == str(saved_child.id)
                    for call in remote.status.await_args_list
                )
                remote.remove.assert_awaited_once()
                assert remote.collect.await_count == 2 and len(failed_writes) == 1
                async with app.state.sessions() as session:
                    run = await session.get(EvaluationRun, retry_id)
                    evidence = await session.scalar(
                        select(CaseExecutionRecord).where(CaseExecutionRecord.run_id == retry_id)
                    )
                    collection = await session.scalar(
                        select(UnifiedCollection).where(UnifiedCollection.run_id == retry_id)
                    )
                    assert run.state == "completed"
                    assert evidence.sample_id == "0" and evidence.object_key in objects
                    assert collection.object_key in objects
                    from autoeval.catalog.datasets import read_manifest
                    from autoeval.reporting.models import UnifiedArtifact

                    outputs = await session.scalar(select(UnifiedArtifact).where(
                        UnifiedArtifact.run_id == retry_id,
                        UnifiedArtifact.collection_key == f"job-outputs:{saved_child.id}",
                    ))
                    bundle = await asyncio.to_thread(read_manifest, settings, outputs)
                    assert bundle["files"][0]["preview_error"] == "missing_file"

                response = await c.get(f"/api/autoeval/v1/evaluation-tasks/{retry_id}")
                assert response.status_code == 200, response.text
                summary = response.json()["data"]["datasets"][0]["summary"]
                assert summary["progress"] == {
                    "finish_count": 1, "total_count": 1,
                    "source": "archived_case_executions", "snapshot_kind": "final",
                }

                accepted = await send("r13-cancel-paused-archive", harbor)
                assert accepted.status_code == 202
                paused_id = uuid.UUID(accepted.json()["data"]["run_id"])
                with monkeypatch.context() as m:
                    collect = AsyncMock(side_effect=ValueError("private detail"))
                    m.setattr(remote, "collect", collect)
                    m.setattr(orchestration, "time", SimpleNamespace(monotonic=count(0, 40).__next__))

                    async def status_then_cancel(job):
                        if collect.await_count == 3:
                            async with app.state.sessions() as session:
                                child = await session.get(DatasetExecution, uuid.UUID(job.submission_key))
                                assert "自动归档已暂停" in child.summary["diagnostic"]
                            response = await c.post(f"/api/autoeval/v1/evaluation-tasks/{paused_id}/cancel")
                            assert response.status_code == 202
                        return SimpleNamespace(state="succeeded")

                    m.setattr(remote, "status", status_then_cancel)
                    cancel = AsyncMock(return_value=SimpleNamespace(state="succeeded"))
                    m.setattr(remote, "cancel", cancel, raising=False)
                    async with asyncio.timeout(30):
                        await orchestration.execute(app.state.sessions, settings, paused_id)
                    cancel.assert_awaited_once()
                    assert collect.await_count == 4
                    async with app.state.sessions() as session:
                        run = await session.get(EvaluationRun, paused_id)
                        child = await session.scalar(select(DatasetExecution).where(
                            DatasetExecution.run_id == paused_id
                        ))
                        assert run.state == child.state == "cancelled"
                        assert child.summary["archive_pending"]
                        assert child.summary["validity"] == "partial"

                accepted = await send("r13-cancel-during-container-start", harbor)
                assert accepted.status_code == 202
                cancelled_id = uuid.UUID(accepted.json()["data"]["run_id"])
                remote.submit.reset_mock()
                remote.status.reset_mock()
                remote.remove.reset_mock()

                async def cancel_during_start():
                    response = await c.post(
                        f"/api/autoeval/v1/evaluation-tasks/{cancelled_id}/cancel"
                    )
                    assert response.status_code == 202
                    assert response.json()["data"]["accepted"] is True
                    return container_id

                remote.ensure.side_effect = cancel_during_start
                async with asyncio.timeout(10):
                    await orchestration.execute(app.state.sessions, settings, cancelled_id)
                remote.submit.assert_not_awaited()
                remote.status.assert_not_awaited()
                remote.remove.assert_awaited_once()

                async with app.state.sessions() as session:
                    run = await session.get(EvaluationRun, cancelled_id)
                    child = await session.scalar(
                        select(DatasetExecution).where(DatasetExecution.run_id == cancelled_id)
                    )
                    environment = await session.get(DatasetExecutionEnvironment, child.id)
                    lease = await session.scalar(
                        select(CapacityLease).where(CapacityLease.owner_id == child.id)
                    )
                    assert run.state == child.state == "cancelled"
                    assert environment.container_id == container_id
                    assert environment.state == "cleaned" and lease.released

                for cancelled in (True, False):
                    accepted = await send(f"r13-unresolved-recovery-{cancelled}", harbor)
                    assert accepted.status_code == 202
                    await check_unresolved_recovery(
                        app.state.sessions, settings, c, uuid.UUID(accepted.json()["data"]["run_id"]),
                        remote, container_id, cancelled=cancelled,
                    )

                mixed = submission(("AutomationBench", "DeepSWE"))
                mixed.update(target_id=target_id, resource_id=resource_id)
                accepted = await send("r13-shared-node-isolation", mixed)
                assert accepted.status_code == 202
                mixed_id = uuid.UUID(accepted.json()["data"]["run_id"])
                async with app.state.sessions() as session:
                    children = await session.scalars(
                        select(DatasetExecution).where(DatasetExecution.run_id == mixed_id)
                    )
                    owners = {child.payload["dataset"]: child.id for child in children}

                async def remove_failed_child():
                    async with app.state.sessions() as session:
                        survivor = await session.get(DatasetExecutionEnvironment, owners["DeepSWE"])
                        reserved = await session.scalar(
                            select(CapacityLease).where(CapacityLease.owner_id == owners["DeepSWE"])
                        )
                        assert survivor.container_id == "2" * 64
                        assert not reserved.released
                    return True

                failed_adapter = SimpleNamespace(
                    ensure=AsyncMock(return_value="1" * 64),
                    submit=AsyncMock(),
                    status=AsyncMock(
                        return_value=SimpleNamespace(
                            state="failed", reason="native_unified_result_missing_or_ambiguous"
                        )
                    ),
                    collect=AsyncMock(return_value={"result": {}}),
                    remove=AsyncMock(side_effect=remove_failed_child),
                )
                successful_adapter = SimpleNamespace(
                    ensure=AsyncMock(return_value="2" * 64),
                    submit=AsyncMock(),
                    status=AsyncMock(return_value=SimpleNamespace(state="succeeded")),
                    collect=AsyncMock(
                        return_value={"result": {"unified_result": unified, "tool_exit_code": 0}}
                    ),
                    remove=AsyncMock(return_value=True),
                )

                async def choose_adapter(session, settings, resource, owner, template, **kwargs):
                    assert resource == resource_id or resource == uuid.UUID(resource_id)
                    return (
                        failed_adapter if owner == owners["AutomationBench"] else successful_adapter
                    )

                monkeypatch.setattr(orchestration, "isolated_transport", choose_adapter)
                monkeypatch.setattr(isolated_cleanup, "isolated_transport", choose_adapter)
                async with asyncio.timeout(10):
                    await orchestration.execute(app.state.sessions, settings, mixed_id)
                failed_adapter.submit.assert_awaited_once()
                successful_adapter.submit.assert_awaited_once()
                failed_adapter.remove.assert_awaited_once()
                successful_adapter.remove.assert_awaited_once()
                async with app.state.sessions() as session:
                    evidence = await session.scalar(
                        select(CaseExecutionRecord).where(CaseExecutionRecord.run_id == mixed_id)
                    )
                    assert evidence.dataset_key == "DeepSWE"
                    assert (
                        await session.get(DatasetExecution, owners["AutomationBench"])
                    ).state == "failed"
                    assert (
                        await session.get(DatasetExecution, owners["DeepSWE"])
                    ).state == "succeeded"
                    failed_child = await session.get(DatasetExecution, owners["AutomationBench"])
                    assert (
                        failed_child.summary["reason"]
                        == "native_unified_result_missing_or_ambiguous"
                    )
                    for owner in owners.values():
                        environment = await session.get(DatasetExecutionEnvironment, owner)
                        lease = await session.scalar(
                            select(CapacityLease).where(CapacityLease.owner_id == owner)
                        )
                        assert environment.state == "cleaned" and lease.released
                        assert environment.host_output_path == f"/data/autoeval/outputs/{mixed_id}/{owner}"
                endpoint = f"/api/autoeval/v1/evaluation-tasks/{mixed_id}"
                saved = (await c.get(endpoint)).json()["data"]["job_environments"]
                rounds = (await c.get(endpoint + "/rounds")).json()["data"]["rounds"]
                assert saved == rounds[0]["job_environments"]
                assert {entry["job_id"] for entry in saved} == {str(owner) for owner in owners.values()}

                # The second dataset would fit while the first waits. Serial order still wins.
                serial = submission(("DeepSWE", "AutomationBench"))
                serial.update(target_id=target_id, resource_id=resource_id, dataset_concurrency=1)
                serial["tasks"][1]["concurrency"] = 1
                serial_run = uuid.UUID((await send("serial-capacity", serial)).json()["data"]["run_id"])
                holder = uuid.uuid4()
                async with app.state.sessions() as session, session.begin():
                    session.add(CapacityLease(
                        owner_id=holder, node_id="postgres-fixture-node",
                        demand={"cpu": 10, "mem": 0, "disk": 0, "networks": 0},
                    ))
                    ordered = {
                        child.task_id: child.id for child in await session.scalars(
                            select(DatasetExecution).where(DatasetExecution.run_id == serial_run)
                        )
                    }
                visits = []
                def owned_adapter(session, settings, resource, owner, template, **kwargs):
                    async def ensure():
                        visits.append(("create", owner))
                        return owner.hex * 2

                    async def remove():
                        visits.append(("remove", owner))
                        return True

                    return SimpleNamespace(ensure=ensure, remove=remove, submit=AsyncMock(),
                                           collect=AsyncMock(return_value={"result": {}}),
                                           status=AsyncMock(return_value=SimpleNamespace(state="failed")))

                monkeypatch.setattr(orchestration, "isolated_transport", AsyncMock(side_effect=owned_adapter))
                monkeypatch.setattr(isolated_cleanup, "isolated_transport", AsyncMock(side_effect=owned_adapter))
                class PauseAfterPoll(Exception):
                    pass

                heartbeat = iter((None,))
                def pause():
                    if next(heartbeat, False) is False:
                        raise PauseAfterPoll()

                with pytest.raises(PauseAfterPoll):
                    await orchestration.execute(app.state.sessions, settings, serial_run, pause)
                assert visits == []
                async with app.state.sessions() as session, session.begin():
                    assert not await session.scalar(select(DatasetExecutionEnvironment).where(
                        DatasetExecutionEnvironment.dataset_execution_id.in_(ordered.values())
                    ))
                    from autoeval.evaluation.resource_allocation import release
                    await release(session, holder)
                async with asyncio.timeout(20):
                    await orchestration.execute(app.state.sessions, settings, serial_run)
                assert visits == [
                    ("create", ordered["DeepSWE"]), ("remove", ordered["DeepSWE"]),
                    ("create", ordered["AutomationBench"]), ("remove", ordered["AutomationBench"]),
                ]

                visits.clear()
                four = submission(("GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"))
                four.update(target_id=target_id, resource_id=resource_id, dataset_concurrency=4)
                accepted = await send("four-parallel", four)
                assert accepted.status_code == 202
                async with asyncio.timeout(20):
                    await orchestration.execute(
                        app.state.sessions, settings, uuid.UUID(accepted.json()["data"]["run_id"])
                    )
                assert [action for action, _ in visits] == ["create"] * 4 + ["remove"] * 4
                assert len({owner for _, owner in visits[:4]}) == 4
    finally:
        await admin.execute(f'DROP DATABASE "{database}"')
        await admin.close()
