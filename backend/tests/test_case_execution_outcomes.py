"""A fixed Harbor result, the actual dispatcher selection and versioned task reads."""

import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, storage
from autoeval.catalog.registry import Asset, AssetVersion
from autoeval.catalog.standard_inputs import digest
from autoeval.entrypoints.api import create_app
from autoeval.evaluation import orchestration, outcome_backfill
from autoeval.evaluation.execution_outcomes import (
    archive_receipt,
    execution_projection,
)
from autoeval.evaluation.models import DatasetExecution, EvaluationReport, ExecutionRound
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.task_reports import scored_summary
from autoeval.reporting.unified_outputs import parse_output
from autoeval.resources.models import TargetBinding


def screenshot_result():
    raw = json.loads((Path(__file__).parent / "fixtures/unified_outputs/deepswe.json").read_bytes())
    for case in raw["cases"]:
        case["case_id"] = case["case_id"].removeprefix("datacurve/")
    target = "koota-composite-trait-aspects"
    original_error = next(c["case_id"] for c in raw["cases"] if c["status"] == "failed")
    corrected = 0
    for case in raw["cases"]:
        if case["score"] == 1 and corrected < 3:
            case["score"] = 0
            corrected += 1
        if case["case_id"] == target:
            case["case_id"] = original_error
        elif case["case_id"] == original_error:
            case["case_id"] = target
    raw["total_score"] = 0.6726
    raw["summary"]["reward_distribution"] = [{"score": 1, "count": 76}, {"score": 0, "count": 36}]
    task = {
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "attempts": 1,
        "concurrency": 1,
        "samples": [
            {
                "sample_id": c["case_id"],
                "tool_case_id": c["case_id"],
                "sha256": digest(c["case_id"]),
            }
            for c in raw["cases"]
        ],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "tool": {"revision": "fixed"},
        "manifest_id": str(uuid.uuid4()),
        "manifest_sha256": "a" * 64,
        "compilation_id": str(uuid.uuid4()),
        "subset_scope": "full",
        "dataset_samples": 113,
    }
    return raw, task


def test_fixed_result_and_frozen_attempt_groups():
    raw, task = screenshot_result()
    summary = scored_summary(canonical_manifest(raw), task)
    assert summary["accuracy"] == pytest.approx(67.26)
    assert (
        summary["validity"],
        summary["successful_samples"],
        summary["failed_samples"],
        summary["missing_samples"],
    ) == ("partial", 112, 1, 0)
    assert archive_receipt(task, raw["cases"], "succeeded", 0)["archive_complete"]
    assert not archive_receipt(task, raw["cases"][1:], "succeeded", 0)["archive_complete"]
    task["attempts"] = 2
    wrong = [*raw["cases"], *[{**case, "attempt": 3} for case in raw["cases"]]]
    assert not archive_receipt(task, wrong, "succeeded", 0)["archive_complete"]


@pytest.mark.parametrize(
    ("scores", "exit_code", "expected_state", "error_count"),
    [
        ([None, None], 0, "succeeded", 2),
        ([0, 0], 0, "succeeded", 0),
        ([0, None], 23, "failed", 1),
        ([0], 0, "failed", 0),
    ],
)
async def test_archive_state_is_independent_of_scores(
    monkeypatch, scores, exit_code, expected_state, error_count
):
    raw, task = screenshot_result()
    task["samples"] = task["samples"][:2]
    raw["cases"] = raw["cases"][: len(scores)]
    raw["case_count"] = len(scores)
    for case, score in zip(raw["cases"], scores, strict=True):
        case.update(score=score, status="failed" if score is None else "success")
    child = SimpleNamespace(id=uuid.uuid4(), task_id="DeepSWE", payload=task)
    adapter = SimpleNamespace(
        collect=AsyncMock(
            return_value={"result": {"unified_result": raw, "tool_exit_code": exit_code}}
        )
    )
    summary = parse_output(
        canonical_manifest(raw), {"DeepSWE": [s["sample_id"] for s in task["samples"]]}, "DeepSWE"
    )[1]
    monkeypatch.setattr(orchestration, "archive_output", AsyncMock(return_value=summary))
    monkeypatch.setattr(orchestration, "artifact", AsyncMock())
    session = MagicMock()
    session.__aenter__.return_value = session
    state, summary = await orchestration.archive_terminal_child(
        lambda: session,
        None,
        uuid.uuid4(),
        child,
        adapter,
        None,
        "succeeded",
        None,
        None,
        lambda: None,
    )
    assert state == expected_state
    assert summary["execution_receipt"]["case_error_count"] == error_count
    child.state, child.summary = state, summary
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            dataset_key="DeepSWE",
            sample_id=c["case_id"],
            attempt_no=1,
            tool_metadata={},
            state="succeeded" if c["status"] == "success" else "failed",
        )
        for c in raw["cases"]
    ]
    outcome = execution_projection([task], [child], rows)["task"]
    assert outcome == {
        "state": "completed" if state == "succeeded" else "failed",
        "expected_cases": 2,
        "case_error_count": error_count,
    }


@pytest.fixture
def outcome_settings(isolated_database_url):
    settings = get_settings().model_copy(
        update={
            "database_url": SecretStr(isolated_database_url),
            "allowed_model_hosts": ["fixture.invalid"],
            "evaluation_follow_up_enabled": True,
            "billing_execution_config": None,
            "s3_bucket": f"autoeval-outcome-{uuid.uuid4().hex}",
        }
    )
    assert urlsplit(settings.s3_endpoint).hostname in {"localhost", "127.0.0.1", "::1"}
    s3 = storage(settings)
    s3.create_bucket(Bucket=settings.s3_bucket)
    try:
        yield settings
    finally:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=settings.s3_bucket):
            if items := page.get("Contents"):
                s3.delete_objects(
                    Bucket=settings.s3_bucket,
                    Delete={"Objects": [{"Key": i["Key"]} for i in items]},
                )
        s3.delete_bucket(Bucket=settings.s3_bucket)
        s3.close()


async def test_execute_and_retry_archived_case(outcome_settings, monkeypatch):
    settings = outcome_settings
    raw, task = screenshot_result()
    target = {"dataset_key": "DeepSWE", "sample_id": "koota-composite-trait-aspects"}
    run_id, target_id = uuid.uuid4(), uuid.uuid4()
    name = f"case-outcome-{run_id.hex[:12]}"
    frozen = {
        # The operator report endpoint reads real-origin planned reports; the transport is fixed.
        "execution_origin": "real",
        "remote_model": name,
        "inputs": {
            "target_id": str(target_id),
            "target": {"model": name, "base_url": "https://fixture.invalid"},
            "dataset_concurrency": 1,
            "tasks": [task],
        },
        "resource": {
            "node_id": name,
            "cpu_cores": 16,
            "mem_mb": 32768,
            "disk_gb": 100,
            "network_available": 2,
        },
    }
    submitted = {}
    retry_succeeds = False

    class Executor:
        async def submit(self, spec, key):
            submitted[key] = spec["harbor_dispatch_contract"]["case_ids"]

        async def status(self, job):
            return SimpleNamespace(state="succeeded")

        async def collect_log(self, job):
            return {
                "content": f"[adaptor] status=success exit_code=0 result=/jobs/{job.submission_key}/adaptor_result.json",
                "truncated": False,
            }

        async def collect(self, job):
            result = copy.deepcopy(raw)
            ids = submitted[job.submission_key]
            if len(ids) == 1:
                result["cases"] = [c for c in result["cases"] if c["case_id"] in ids]
                result["case_count"] = len(result["cases"])
                if retry_succeeds:
                    result["cases"][0].update(status="success", score=0)
            return {"result": {"tool_exit_code": 0, "unified_result": result}}

        async def cleanup(self, job):
            return {"cleaned": True}

    monkeypatch.setattr(orchestration, "transport", AsyncMock(return_value=Executor()))
    monkeypatch.setattr(orchestration.FileSecretStore, "get", lambda *_: "fixture")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with app.state.sessions() as session, session.begin():
            asset = Asset(asset_key=name, kind="model", name=name)
            session.add(asset)
            await session.flush()
            version = AssetVersion(asset_id=asset.id, version="fixed", metadata_json={})
            session.add(version)
            await session.flush()
            session.add(
                TargetBinding(
                    id=target_id,
                    model_version_id=version.id,
                    remote_model=name,
                    base_url="https://fixture.invalid",
                    credential_ref="fixture",
                )
            )
            session.add(
                EvaluationRun(
                    id=run_id,
                    trigger_scope="local-operator:orchestration",
                    idempotency_key=name,
                    request_hash=name,
                    state="queued",
                    run_mode="exploration",
                    created_by="fixture",
                )
            )
            await session.flush()
            session.add(
                RunSnapshot(
                    run_id=run_id,
                    schema_version="planned-run.v1",
                    canonical_body=frozen,
                    sha256=digest(frozen),
                )
            )
            session.add(DatasetExecution(run_id=run_id, task_id="DeepSWE", payload=task))
        await orchestration.execute(app.state.sessions, settings, run_id)
        base = f"/api/autoeval/v1/evaluation-tasks/{run_id}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def get(path, **params):
                response = await client.get(path, params=params)
                assert response.status_code == 200, response.text
                return response.json()

            detail = (await get(base))["data"]
            assert detail["state"] == "completed" and detail["single_error_case"] == target
            assert detail["report"]["validity"] == "partial"
            assert detail["datasets"][0]["summary"]["accuracy"] == pytest.approx(67.26)
            original_id = detail["report"]["id"]
            verified = (await get(f"/api/autoeval/v1/reports/{original_id}"))["data"]
            assert verified["evidence_status"] == "verified"
            assert verified["dataset_results"][0]["summary"]["accuracy"] == pytest.approx(67.26)
            # Exercise a v1.0.1 failure, including an operator preview and repeated application.
            async with app.state.sessions() as session, session.begin():
                report = await session.get_one(EvaluationReport, uuid.UUID(original_id))
                child = await session.scalar(
                    select(DatasetExecution).where(DatasetExecution.run_id == run_id)
                )
                original_outcome = report.execution_outcome
                report.execution_outcome = None
                child.state = "failed"
                child.summary = {k: v for k, v in child.summary.items() if k != "execution_receipt"}
                (await session.get_one(EvaluationRun, run_id)).state = "failed"
            monkeypatch.setattr(outcome_backfill, "get_settings", lambda: settings)
            with monkeypatch.context() as m:
                m.setattr(outcome_backfill, "successful_receipt", AsyncMock(return_value=False))
                await outcome_backfill.backfill(run_id, apply=True)
                assert (await get(base))["data"]["state"] == "failed"
            await outcome_backfill.backfill(run_id, apply=False)
            assert (await get(base))["data"]["state"] == "failed"
            for _ in range(2):
                await outcome_backfill.backfill(run_id, apply=True)
                async with app.state.sessions() as session:
                    saved = await session.get_one(EvaluationReport, uuid.UUID(original_id))
                    assert saved.execution_outcome == {**original_outcome, "backfilled": True}
            filters = {
                "query": name,
                "include_test": True,
                "state": "completed_with_errors",
                "limit": 1,
            }
            page = await get("/api/autoeval/v1/evaluation-tasks", **filters)
            assert page["statistics"] == {
                "total": 1,
                "active": 0,
                "completed": 1,
                "failed_cancelled": 0,
            }
            assert page["data"][0]["state"] == "completed"
            assert not (await get("/api/autoeval/v1/evaluation-tasks", offset=1, **filters))["data"]
            for retry_succeeds in (False, True):
                preview = (await get(base + "/case-retry-preview", **target))["data"]
                assert not preview["blockers"] and preview["sample_count"] == 1
                confirmation = {k: preview[k] for k in ("source_round", "scope_sha256")}
                accepted = await client.post(
                    base + "/case-retry",
                    json={**target, **confirmation},
                    headers={"Idempotency-Key": str(uuid.uuid4())},
                )
                assert accepted.status_code == 202, accepted.text
                async with app.state.sessions() as session:
                    rid = await session.scalar(
                        select(ExecutionRound.id).where(
                            ExecutionRound.run_id == run_id,
                            ExecutionRound.number == preview["source_round"] + 1,
                        )
                    )
                await orchestration.execute(app.state.sessions, settings, run_id, round_id=rid)
                assert list(submitted.values())[-1] == [target["sample_id"]]
                latest = (await get(base))["data"]
                assert latest["state"] == "completed" and latest["outcome"][
                    "case_error_count"
                ] == int(not retry_succeeds)
                errors = (
                    await get(
                        f"/api/autoeval/v1/runs/{run_id}/case-executions", state="current_errors"
                    )
                )["data"]
                assert [row["sample_id"] for row in errors] == (
                    [] if retry_succeeds else [target["sample_id"]]
                )
            assert list(map(len, submitted.values())) == [113, 1, 1]
            rounds = (await get(base + "/rounds"))["data"]["rounds"]
            assert rounds[0]["report_id"] == original_id
            assert [row["outcome"]["case_error_count"] for row in rounds] == [1, 1, 0]
            assert not (await get("/api/autoeval/v1/evaluation-tasks", **filters))["data"]
