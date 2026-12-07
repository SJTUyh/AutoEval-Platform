import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from autoeval.catalog.datasets import canonical_manifest
from autoeval.reporting import task_reports as tr
from autoeval.reporting.report_integrity import report_evidence_status


def inputs():
    task = {
        "task_id": "AutomationBench",
        "dataset": "AutomationBench",
        "samples": [{"sample_id": "a", "tool_case_id": "a"}],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 12,
        "dataset_samples": 1,
    }
    case = {
        "case_id": "automationbench/a",
        "attempt": 1,
        "trial_name": "t",
        "trial_dir": "t",
        "status": "success",
        "score": None,
        "finished_at": "2026-11-18T00:00:00Z",
        "input_tokens": 0,
        "output_tokens": 0,
    }
    original = {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "harbor_agent",
        "case_count": 1,
        "cases": [case],
    }
    native = {
        "t": {
            "result.json": json.dumps(
                {
                    "task_name": "automationbench/a",
                    "trial_name": "t",
                    "finished_at": case["finished_at"],
                    "verifier_result": {"rewards": {"accuracy": 1}},
                    "exception_info": None,
                }
            ),
            "verifier/reward.json": '{"accuracy":1}',
        }
    }
    return task, original, native


def deep_swe():
    body = json.loads(
        (Path(__file__).parent / "fixtures/unified_outputs/deepswe.json").read_bytes()
    )
    task = {
        "task_id": "DeepSWE",
        "dataset": "DeepSWE",
        "samples": [{"sample_id": case["case_id"]} for case in body["cases"]],
        "compilation": {"config": {"subcommand": "harbor_agent", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "full",
        "concurrency": 12,
        "dataset_samples": 113,
        "attempts": 1,
    }
    return body, task


def llm_partial(dataset="GPQA"):
    body = json.loads((Path(__file__).parent / "fixtures/unified_outputs/gpqa.json").read_bytes())
    body["cases"] = body["cases"][:3]
    for index, case in enumerate(body["cases"]):
        case.update(
            case_id=str(index),
            dataset=dataset,
            status="failed" if index == 2 else "success",
            score=None if index == 2 else float(1 - index),
        )
    body.update(case_count=3, total_score=0.3333)
    body["summary"]["datasets"] = [
        {
            "dataset": dataset,
            "raw_accuracy": 100 / 3,
            "total_count": 3,
            "case_count": 3,
            "failed_count": 1,
        }
    ]
    task = {
        "task_id": dataset,
        "dataset": dataset,
        "samples": [{"sample_id": str(index)} for index in range(3)],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
        "manifest_id": "m",
        "manifest_sha256": "a" * 64,
        "compilation_id": "c",
        "tool": {"revision": "pinned"},
        "subset_scope": "lite",
        "concurrency": 1,
        "dataset_samples": 198,
        "attempts": 1,
    }
    return body, task


def test_follow_up_requires_all_frozen_attempts():
    task, original, native = inputs()
    task["attempts"] = 2
    recovered, _ = tr.restore_native_scores(original, task, native)
    partial = tr.scored_summary(canonical_manifest(recovered), task, require_attempt_group=True)
    assert partial["validity"] == "partial"
    assert partial["incomplete_attempt_groups"] == 1
    assert partial["accuracy"] is None
    recovered["cases"].append({**recovered["cases"][0], "attempt": 2, "score": 0})
    recovered["case_count"] = 2
    complete = tr.scored_summary(canonical_manifest(recovered), task, require_attempt_group=True)
    assert complete["validity"] == "complete"
    assert complete["accuracy"] == 50
    assert complete["metric_conversion"] == "verified_harbor_trial_accuracy"


def test_native_recovery_preserves_history_and_unknown_tokens():
    task, original, native = inputs()
    saved = copy.deepcopy(original)
    recovered, hashes = tr.restore_native_scores(original, task, native)
    assert original == saved and len(hashes) == 2
    assert recovered["cases"][0]["score"] == 1 and recovered["cases"][0]["input_tokens"] is None
    assert tr.scored_summary(canonical_manifest(recovered), task)["accuracy"] == 100
    frozen = {"remote_model": "model", "inputs": {"tasks": [task, {"dataset": "GPQA"}]}}
    saved = copy.deepcopy(frozen)
    context = tr.dataset_context(frozen, task)
    assert len(context["inputs"]["tasks"]) == 1 and frozen == saved


@pytest.mark.parametrize(
    "problem", ["missing", "extra", "task", "trial", "time", "reward", "exception"]
)
def test_native_recovery_rejects_invalid_sources(problem):
    task, original, native = inputs()
    if problem == "missing":
        native.clear()
    elif problem == "extra":
        native["extra"] = native["t"]
    elif problem == "reward":
        native["t"]["verifier/reward.json"] = '{"accuracy":0}'
    else:
        r = json.loads(native["t"]["result.json"])
        r[
            {
                "task": "task_name",
                "trial": "trial_name",
                "time": "finished_at",
                "exception": "exception_info",
            }[problem]
        ] = "invalid"
        native["t"]["result.json"] = json.dumps(r)
    with pytest.raises(ValueError):
        tr.restore_native_scores(original, task, native)


async def test_one_report_multiple_datasets_idempotent_and_integrity(monkeypatch):
    task, original, native = inputs()
    abody, _ = tr.restore_native_scores(original, task, native)
    gpqa = {
        **task,
        "task_id": "GPQA",
        "dataset": "GPQA",
        "samples": [{"sample_id": "gpqa_diamond:0", "tool_case_id": "0"}],
        "compilation": {"config": {"subcommand": "llm_accuracy", "params": {}}},
    }
    gbody = copy.deepcopy(abody)
    gbody["subcommand"] = "llm_accuracy"
    gbody["cases"][0].update(dataset="GPQA", case_id="gpqa_diamond:0", score=0)
    run = SimpleNamespace(id=uuid.uuid4(), state="failed")
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [task, gpqa]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    a = SimpleNamespace(id=uuid.uuid4(), object_key="a", sha256=tr.checksum(abody))
    g = SimpleNamespace(id=uuid.uuid4(), object_key="g", sha256=tr.checksum(gbody))
    objects = {"a": abody, "g": gbody}
    added = []
    reader = lambda settings, row: objects[row.object_key]
    monkeypatch.setattr(tr, "read_manifest", reader)
    monkeypatch.setattr(
        tr, "write_manifest", lambda settings, key, raw: objects.__setitem__(key, json.loads(raw))
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, None, a, g]),
        add=added.append,
        flush=AsyncMock(),
    )
    report = await tr.publish_task_report(session, None, run.id)
    body = objects[report.object_key]
    assert len(added) == 1 and body["summary"]["accuracy"] is None
    assert [d["summary"]["accuracy"] for d in body["datasets"]] == [100, 0]
    assert run.state == "failed"
    session.scalar = AsyncMock(side_effect=[snap, report, a, g])
    assert await tr.publish_task_report(session, None, run.id) is report
    monkeypatch.setattr("autoeval.reporting.report_integrity.read_manifest", reader)
    assert await report_evidence_status(None, report, run, snap) == "verified"
    objects["a"]["cases"][0]["score"] = 0
    assert await report_evidence_status(None, report, run, snap) == "invalid"


@pytest.mark.parametrize("legacy", [False, True])
async def test_deepswe_report_verification_replays_published_scoring(monkeypatch, legacy):
    task, result, _ = inputs()
    task.update(dataset="DeepSWE", task_id="DeepSWE")
    result["cases"][0].update(
        case_id="a",
        score=0,
        harbor_artifact={"files": {"verifier/reward.json": '{"reward":0,"apply_failed":1}'}},
    )
    run = SimpleNamespace(id=uuid.uuid4(), state="completed")
    frozen = {"execution_origin": "real", "inputs": {"tasks": [task]}}
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    archive = SimpleNamespace(id=uuid.uuid4(), object_key="dataset", sha256=tr.checksum(result))
    summary = tr.scored_summary(canonical_manifest(result), task, legacy_deepswe_scores=legacy)
    assert summary["accuracy"] == (0 if legacy else None)
    body = {
        "schema_version": "task-report.v2",
        "run_id": str(run.id),
        "snapshot_sha256": snap.sha256,
        "execution_origin": "real",
        "summary": {"accuracy": None},
        "validity": "complete" if legacy else "partial",
        "datasets": [
            {
                "dataset_key": "DeepSWE",
                "validity": summary["validity"],
                "summary": summary,
                "context": tr.dataset_context(frozen, task),
                "archive": {"object_key": archive.object_key, "sha256": archive.sha256},
            }
        ],
    }
    report = SimpleNamespace(
        object_key="report",
        version=1,
        validity=body["validity"],
        execution_origin="real",
        summary=body["summary"],
        snapshot_sha256=snap.sha256,
    )
    monkeypatch.setattr(
        "autoeval.reporting.report_integrity.read_manifest",
        lambda settings, row: {"report": body, "dataset": result}[row.object_key],
    )
    assert await report_evidence_status(None, report, run, snap) == "verified"


def test_deepswe_partial_uses_verified_native_total_and_preserves_legacy_summary():
    body, task = deep_swe()
    raw = canonical_manifest(body)
    summary = tr.scored_summary(raw, task)
    assert summary["accuracy"] == pytest.approx(69.91)
    assert summary["validity"] == "partial"
    assert summary["scoring_status"] == "succeeded"
    assert summary["metric_scope"] == "selected_manifest"
    assert summary["metric_conversion"] == "verified_native_summary"
    assert summary["failed_samples"] == 1 and summary["missing_samples"] == 0
    assert next(case for case in body["cases"] if case["status"] == "failed")["score"] is None
    assert tr.scored_summary(raw, task, allow_partial_native=False)["accuracy"] is None

    screenshot = copy.deepcopy(body)
    changed = next(case for case in screenshot["cases"] if case["score"] == 1)
    changed["score"] = 0.0
    screenshot["total_score"] = 0.6903
    screenshot["summary"]["reward_distribution"] = [
        {"score": 1.0, "count": 78},
        {"score": 0.0, "count": 34},
    ]
    assert tr.scored_summary(canonical_manifest(screenshot), task)["accuracy"] == pytest.approx(
        69.03
    )

    zero = copy.deepcopy(body)
    for case in zero["cases"]:
        if case["status"] == "success":
            case["score"] = 0.0
    zero["total_score"] = 0.0
    zero["summary"]["reward_distribution"] = [{"score": 0.0, "count": 112}]
    assert tr.scored_summary(canonical_manifest(zero), task)["accuracy"] == 0

    mismatch = copy.deepcopy(body)
    mismatch["summary"]["n_errors"] = 0
    assert tr.scored_summary(canonical_manifest(mismatch), task)["accuracy"] is None


def test_harbor_native_summary_requires_every_frozen_trial():
    body, task = deep_swe()
    task["attempts"] = 2
    assert tr.scored_summary(canonical_manifest(body), task)["accuracy"] is None

    # The second trial succeeds even for the sample whose first trial failed.
    second = [{**case, "attempt": 2, "status": "success", "score": 1} for case in body["cases"]]
    body["cases"].extend(second)
    body["case_count"] = 226
    body["summary"].update(total_count=226, n_total_trials=226)
    body["summary"]["reward_distribution"][0]["count"] += 113
    body["total_score"] = round(192 / 226, 4)
    summary = tr.scored_summary(canonical_manifest(body), task)
    assert summary["metric_conversion"] == "verified_native_summary"
    assert summary["accuracy"] == pytest.approx(body["total_score"] * 100)
    assert summary["validity"] == "partial"

    # The aggregate still balances when one sample gets its neighbour's trial.
    second[0].update(case_id=second[1]["case_id"], attempt=3)
    assert tr.scored_summary(canonical_manifest(body), task)["accuracy"] is None


@pytest.mark.parametrize("dataset", ["GPQA", "MMMU-Pro"])
def test_llm_partial_uses_native_full_manifest_denominator(dataset):
    body, task = llm_partial(dataset)
    raw = canonical_manifest(body)
    summary = tr.scored_summary(raw, task)
    assert summary["accuracy"] == pytest.approx(100 / 3)
    assert summary["metric_conversion"] == "verified_native_summary"
    assert summary["failed_samples"] == 1
    assert tr.scored_summary(raw, task, allow_partial_native=False)["accuracy"] is None

    zero = copy.deepcopy(body)
    zero["cases"][0]["score"] = 0
    zero["cases"][1]["score"] = 0
    zero["total_score"] = 0
    zero["summary"]["datasets"][0]["raw_accuracy"] = 0
    assert tr.scored_summary(canonical_manifest(zero), task)["accuracy"] == 0


@pytest.mark.parametrize(
    "problem",
    [
        "raw",
        "count",
        "source",
        "missing",
        "failed_score",
        "success_without_score",
        "total_score_only",
        "all_failed",
    ],
)
def test_native_summary_rejects_unverified_partial_results(problem):
    body, task = llm_partial()
    if problem == "raw":
        body["summary"]["datasets"][0]["raw_accuracy"] = 100
    elif problem == "count":
        body["summary"]["datasets"][0]["total_count"] = 2
    elif problem == "source":
        body["score_source"] = "aisbench_native_prediction_scoring"
    elif problem == "missing":
        body["cases"].pop()
        body["case_count"] = 2
    elif problem == "failed_score":
        body["cases"][2]["score"] = 0
    elif problem == "success_without_score":
        body["cases"][0]["score"] = None
    elif problem == "total_score_only":
        body["summary"] = {}
    elif problem == "all_failed":
        for case in body["cases"]:
            case.update(status="failed", score=None)
        body["summary"]["datasets"][0].update(raw_accuracy=0, failed_count=3)
        body["total_score"] = 0
    summary = tr.scored_summary(canonical_manifest(body), task)
    assert summary["accuracy"] is None
    assert summary["scoring_status"] == "failed"


async def test_native_summary_republish_preserves_history_rounds_and_integrity(monkeypatch):
    from unittest.mock import MagicMock

    from autoeval.evaluation import resume_finish
    from autoeval.reporting import follow_up_reports

    body, task = deep_swe()
    frozen = {
        "remote_model": "model",
        "execution_origin": "real",
        "inputs": {"tasks": [task]},
    }
    snap = SimpleNamespace(canonical_body=frozen, sha256=tr.checksum(frozen))
    archive = {
        "id": str(uuid.uuid4()),
        "object_key": "deep",
        "sha256": tr.checksum(body),
        "kind": "original",
    }

    def report_body(summary):
        section = {
            "dataset_key": task["dataset"],
            "summary": summary,
            "validity": summary["validity"],
            "context": tr.dataset_context(frozen, task),
            "archive": archive,
            "provenance": None,
        }
        aggregate = {
            "accuracy": None,
            "dataset_count": 1,
            "scoring_status": "partial",
            "dataset_results": [{"dataset_key": task["dataset"], "summary": summary}],
        }
        for key in (
            "expected_samples",
            "executed_attempts",
            "successful_samples",
            "failed_samples",
            "missing_samples",
        ):
            aggregate[key] = summary[key]
        return {
            "schema_version": "task-report.v2",
            "run_id": str(run.id),
            "snapshot_sha256": snap.sha256,
            "execution_origin": "real",
            "validity": "partial",
            "summary": aggregate,
            "datasets": [section],
            "historical_task_state": "failed",
        }

    run = SimpleNamespace(id=uuid.uuid4(), state="failed")
    old_body = report_body(
        tr.scored_summary(canonical_manifest(body), task, allow_partial_native=False)
    )
    source = SimpleNamespace(
        id=uuid.uuid4(),
        version=1,
        execution_round=1,
        is_current=True,
        validity="partial",
        snapshot_sha256=snap.sha256,
        summary=old_body["summary"],
        object_key="legacy",
        execution_outcome=None,
        sha256=tr.checksum(old_body),
        execution_origin="real",
    )
    objects = {"legacy": old_body, "deep": body}
    reports = [source]
    session = SimpleNamespace(
        get=AsyncMock(return_value=run),
        get_one=AsyncMock(return_value=run),
        scalar=AsyncMock(side_effect=[snap, None]),
        scalars=AsyncMock(side_effect=[reports, reports]),
        add=reports.append,
        flush=AsyncMock(),
    )
    monkeypatch.setattr(tr, "read_manifest", lambda settings, row: objects[row.object_key])
    monkeypatch.setattr(
        tr,
        "write_manifest",
        lambda settings, key, raw: objects.__setitem__(key, json.loads(raw)),
    )
    previous, report = await tr.republish_native_summary(
        session,
        None,
        run.id,
        expected_report_sha256=source.sha256,
        reason="Read the pinned AISBench native summary",
    )
    assert previous is source and not source.is_current and report.is_current
    assert report.version == 2 and report.execution_round == 1
    assert report.summary["accuracy"] is None
    assert report.summary["dataset_results"][0]["summary"]["accuracy"] == pytest.approx(69.91)
    assert report.summary["failed_samples"] == 1 and run.state == "failed"
    assert len(body["cases"]) == body["case_count"] == 113
    assert next(case for case in body["cases"] if case["status"] == "failed")["score"] is None

    monkeypatch.setattr(
        "autoeval.reporting.report_integrity.read_manifest",
        lambda settings, row: objects[row.object_key],
    )
    assert await report_evidence_status(None, source, run, snap) == "verified"
    assert await report_evidence_status(None, report, run, snap) == "verified"

    session.scalar = AsyncMock(side_effect=[snap, None])
    session.scalars = AsyncMock(return_value=reports)
    previous_again, again = await tr.republish_native_summary(
        session,
        None,
        run.id,
        expected_report_sha256=source.sha256,
        reason="Read the pinned AISBench native summary",
    )
    assert previous_again is source and again is report and len(reports) == 2

    # Run the ordinary case-retry finalizer against the republished first round.
    shard_id = uuid.uuid4()
    records = []

    def add_record(case, attempt, collection=None):
        key = f"case/{case['case_id']}/{attempt}"
        evidence = {
            "schema_version": "unified-case.v1",
            "dataset_key": task["dataset"],
            "sample_id": case["case_id"],
            "attempt_no": attempt,
            "raw": case,
        }
        objects[key] = evidence
        records.append(
            SimpleNamespace(
                id=uuid.uuid4(),
                dataset_key=task["dataset"],
                sample_id=case["case_id"],
                attempt_no=attempt,
                state="succeeded" if case["status"] == "success" else "failed",
                object_key=key,
                sha256=tr.checksum(evidence),
                tool_metadata={"execution_collection_key": collection, "native_attempt_no": 1},
            )
        )

    for case in body["cases"]:
        add_record(case, 1)
    failed = next(case for case in body["cases"] if case["status"] == "failed")
    add_record({**failed, "status": "success", "score": 1}, 2, f"round-shard:{shard_id}")
    child = SimpleNamespace(
        id=shard_id,
        state="succeeded",
        summary={"validity": "complete"},
        payload={"dataset": task["dataset"], "samples": [{"sample_id": failed["case_id"]}]},
    )
    retry = SimpleNamespace(id=uuid.uuid4(), number=2, operation="case_retry", state="running",
                            selection={"source_state": "failed"})
    snap.run_id = run.id
    original_job = SimpleNamespace(id=uuid.uuid4(), state="succeeded", payload=task, summary={})
    run.cancel_requested_at = None
    db = MagicMock()
    db.__aenter__.return_value = db
    db.get_one = AsyncMock(return_value=run)
    db.scalar = AsyncMock(side_effect=[retry, snap, report])
    db.scalars = AsyncMock(side_effect=[records, [original_job], [], reports])
    db.flush = AsyncMock()
    db.add.side_effect = reports.append
    monkeypatch.setattr(follow_up_reports, "read_manifest", tr.read_manifest)
    monkeypatch.setattr("autoeval.evaluation.outcome_backfill.read_manifest", tr.read_manifest)
    monkeypatch.setattr(follow_up_reports, "write_manifest", tr.write_manifest)
    monkeypatch.setattr(resume_finish, "advance_run", AsyncMock())
    await resume_finish.finish_round(lambda: db, None, run.id, retry.id, frozen, [child], False)
    later = reports[-1]
    assert retry.state == "completed"
    assert later.version == 3 and later.execution_round == 2
    assert later.is_current and not report.is_current
    index = objects[later.object_key]["datasets"][0]["case_index"]
    inherited = {entry["sample_id"]: entry["attempts"][0]["id"] for entry in index}
    assert inherited == {record.sample_id: str(record.id) for record in records}
    assert all(len(entry["attempts"]) == 1 for entry in index)
    assert await report_evidence_status(None, later, run, snap) == "verified"


async def test_postgres_append_only_recovery(monkeypatch):
    import os

    if not os.environ.get("AE_REPORT_RECOVERY_PG"):
        pytest.skip("Set AE_REPORT_RECOVERY_PG for a disposable PostgreSQL transaction")
    from sqlalchemy import func, select

    from autoeval.evaluation.models import EvaluationReport, ResultArchiveRevision
    from autoeval.infrastructure.config import get_settings
    from autoeval.infrastructure.db import create_database
    from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
    from autoeval.reporting.models import UnifiedCollection

    task, original, native = inputs()
    # The frozen original collection already uses platform sample identities.
    parent_body = copy.deepcopy(original)
    parent_body["cases"][0].update(case_id="a", dataset="AutomationBench")
    recovered, hashes = tr.restore_native_scores(original, task, native)
    objects = {"parent": parent_body}
    monkeypatch.setattr(tr, "read_manifest", lambda settings, row: objects[row.object_key])
    monkeypatch.setattr(
        tr, "write_manifest", lambda settings, key, raw: objects.__setitem__(key, json.loads(raw))
    )
    engine, sessions = create_database(get_settings())
    try:
        async with sessions() as db:
            await db.begin()
            try:
                run = EvaluationRun(
                    trigger_scope="local-operator:unified-fixture",
                    idempotency_key=str(uuid.uuid4()),
                    request_hash="a" * 64,
                    run_mode="exploration",
                    created_by="test",
                    state="failed",
                )
                db.add(run)
                await db.flush()
                frozen = {
                    "remote_model": "TEST-no-model",
                    "execution_origin": "simulation",
                    "inputs": {"tasks": [task]},
                }
                db.add(
                    RunSnapshot(
                        run_id=run.id,
                        schema_version="planned-run.v1",
                        canonical_body=frozen,
                        sha256=tr.checksum(frozen),
                    )
                )
                parent = UnifiedCollection(
                    run_id=run.id,
                    collection_key="AutomationBench",
                    object_key="parent",
                    sha256=tr.checksum(parent_body),
                    payload={
                        "expected": {"AutomationBench": ["a"]},
                        "summary": {"validity": "partial"},
                    },
                )
                db.add(parent)
                await db.flush()
                parent_payload = copy.deepcopy(parent.payload)
                row = await tr.archive_revision(
                    db,
                    None,
                    run.id,
                    "AutomationBench",
                    canonical_manifest(recovered),
                    reason="test recovery",
                    source_hashes=hashes,
                )
                again = await tr.archive_revision(
                    db,
                    None,
                    run.id,
                    "AutomationBench",
                    canonical_manifest(recovered),
                    reason="test recovery",
                    source_hashes=hashes,
                )
                assert row.id == again.id
                report = await tr.publish_task_report(db, None, run.id, revision_ids=[row.id])
                assert (
                    await tr.publish_task_report(db, None, run.id, revision_ids=[row.id])
                ).id == report.id
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(ResultArchiveRevision)
                        .where(ResultArchiveRevision.run_id == run.id)
                    )
                    == 1
                )
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(EvaluationReport)
                        .where(EvaluationReport.run_id == run.id)
                    )
                    == 1
                )
                assert run.state == "failed" and parent.payload == parent_payload
                from autoeval.evaluation.models import DatasetExecution
                from autoeval.infrastructure.models import RunEvent

                child = DatasetExecution(
                    run_id=run.id,
                    task_id="AutomationBench",
                    payload=task,
                    state="failed",
                    summary={"validity": "partial"},
                )
                db.add(child)
                await db.flush()
                monkeypatch.setattr(
                    "autoeval.reporting.report_integrity.read_manifest",
                    lambda settings, row: objects[row.object_key],
                )
                await tr.apply_recovered_state(db, None, report)
                await db.flush()
                assert run.state == "completed" and child.state == "succeeded"
                await tr.apply_recovered_state(db, None, report)
                assert (
                    await db.scalar(
                        select(func.count())
                        .select_from(RunEvent)
                        .where(RunEvent.run_id == run.id, RunEvent.type == "results_recovered")
                    )
                    == 1
                )
                assert parent.payload == parent_payload
                assert (
                    await tr.publish_task_report(db, None, run.id, revision_ids=[row.id])
                ).id == report.id

                # A second interpretation must not overwrite a published task report.
                with pytest.raises(ValueError, match="immutable report"):
                    await tr.publish_task_report(db, None, run.id)
            finally:
                await db.rollback()
    finally:
        await engine.dispose()


def test_after_execution_reference_is_pinned_and_never_a_release_verdict():
    import hashlib

    from autoeval.catalog.benchmarks import compare_baseline

    task, _, _ = inputs()
    frozen = {"remote_model": "model", "inputs": {"tasks": [task]}}
    context = tr.dataset_context(frozen, task)
    raw = json.dumps(
        {"metric": "pass_rate", "median": 60.5, "unit": "percent", "range": [59.5, 61.5]}
    )
    source = {
        "benchmark": "AutomationBench",
        "revision": "fixed-version",
        "repository": "SJTUyh/AutoEval-Standard",
        "source_model": "model",
        "file": {
            "path": "model/AutomationBench/baseline.json",
            "raw": raw,
            "sha256": hashlib.sha256(raw.encode()).hexdigest(),
        },
    }
    row = SimpleNamespace(
        id=uuid.uuid4(),
        value=60.5,
        dataset_key="AutomationBench",
        metric_name="accuracy",
        conditions={
            "reference_only": True,
            "context_sha256": tr.checksum(context),
            "standard_baseline_source": source,
        },
    )
    summary = {
        "accuracy": 58.1667,
        "validity": "complete",
        "scoring_status": "succeeded",
        "subset_scope": "full",
    }
    comparison = compare_baseline(summary, context, [row])
    assert comparison["status"] == "matched" and comparison["verdict"] is None
    assert comparison["attached_after_execution"] is True
    assert comparison["comparison_kind"] == "standard_reference"
    assert comparison["difference"] == pytest.approx(-2.3333)
    source["file"]["raw"] = "tampered"
    with pytest.raises(ValueError, match="hash mismatch"):
        compare_baseline(summary, context, [row])


async def test_cancelled_mounted_output_restores_113_cases_once(monkeypatch, tmp_path):
    import os

    if not os.environ.get("AE_REPORT_RECOVERY_PG"):
        pytest.skip("Requires a disposable PostgreSQL with migrations applied")

    from sqlalchemy import func, select

    from autoeval.catalog.models import Asset, AssetVersion
    from autoeval.evaluation.models import DatasetExecution, DatasetExecutionEnvironment
    from autoeval.infrastructure.config import get_settings
    from autoeval.infrastructure.db import create_database
    from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
    from autoeval.reporting import mounted_results
    from autoeval.reporting.models import CaseExecutionRecord
    from autoeval.resources.models import ResourceProvider, SSHResourceBinding, TargetBinding

    settings = get_settings()
    engine, sessions = create_database(settings)
    objects = {}
    for module in ("task_reports", "unified_outputs", "langfuse_integration", "report_integrity"):
        name = "autoeval.reporting." + module
        monkeypatch.setattr(
            name + ".read_manifest", lambda _, row: objects[row.object_key], raising=False
        )
        monkeypatch.setattr(
            name + ".write_manifest",
            lambda _, key, raw: objects.update({key: json.loads(raw)}),
            raising=False,
        )

    body, task = deep_swe()
    for case in [c for c in body["cases"] if c["score"] == 1][:2]:
        case["score"] = 0
    body["total_score"] = 0.6814
    body["summary"]["reward_distribution"] = [{"score": 1, "count": 77}, {"score": 0, "count": 35}]
    for sample in task["samples"]:
        sample["tool_case_id"] = sample["sample_id"]
    task["compilation"]["adaptor_revision"] = "fixture"
    try:
        async with sessions() as db:
            asset = Asset(kind="model", asset_key=str(uuid.uuid4()), name="fixture")
            provider = ResourceProvider(name=str(uuid.uuid4()), kind="ssh")
            run = EvaluationRun(
                trigger_scope="fixture",
                idempotency_key=str(uuid.uuid4()),
                request_hash="a" * 64,
                run_mode="exploration",
                created_by="test",
                state="cancelled",
            )
            db.add_all([run, asset, provider])
            await db.flush()
            version = AssetVersion(asset_id=asset.id, version="1", metadata_json={})
            ssh = SSHResourceBinding(
                provider_id=provider.id,
                binding_key=str(uuid.uuid4()),
                version=1,
                host="localhost",
                port=22,
                username="test",
                fingerprint="a" * 64,
                workdir="/jobs",
                auth_kind="password",
                credential_ref="a" * 32,
            )
            child = DatasetExecution(
                run_id=run.id,
                task_id=task["task_id"],
                state="cancelled",
                payload=task,
                summary={"reason": "recorded_container_missing"},
            )
            db.add_all([version, ssh, child])
            await db.flush()
            target = TargetBinding(
                model_version_id=version.id,
                base_url="http://localhost",
                remote_model="fixture",
                credential_ref="",
            )
            db.add(target)
            await db.flush()
            frozen = {
                "execution_origin": "simulation",
                "inputs": {"target_id": str(target.id), "tasks": [task]},
            }
            snapshot = RunSnapshot(
                run_id=run.id,
                schema_version="planned-run.v1",
                canonical_body=frozen,
                sha256=tr.checksum(frozen),
            )
            root = tmp_path / str(run.id) / str(child.id)
            root.mkdir(parents=True)
            receipt = root.parent / f".{child.id}.owner"
            receipt.write_text("wrong", encoding="utf8")
            (root / "unified_result.json").write_bytes(canonical_manifest(body))
            monkeypatch.setattr(
                mounted_results,
                "job_output_path",
                lambda run, child: str(tmp_path / str(run) / str(child)),
            )
            env = DatasetExecutionEnvironment(
                dataset_execution_id=child.id,
                resource_id=ssh.id,
                host_output_path=str(root),
                template={},
                state="cleaned",
            )
            db.add_all([env, snapshot])
            await db.flush()
            original = await tr.publish_task_report(db, settings, run.id)
            args = {
                "expected_report_sha256": original.sha256,
                "reason": "fixture recovery",
                "recover_mounted": True,
            }
            with pytest.raises(ValueError, match="ownership mismatch"):
                await tr.republish_native_summary(db, settings, run.id, **args)
            receipt.write_text(f"{run.id}/{child.id}", encoding="utf8")
            old, current = await tr.republish_native_summary(db, settings, run.id, **args)
            receipt.unlink()  # A committed recovery can be retried after unmounting the source.
            assert (await tr.republish_native_summary(db, settings, run.id, **args))[
                1
            ].id == current.id
            assert old.id == original.id and current.version == 2 and current.execution_round == 1
            assert current.validity == "partial" and child.state == run.state == "cancelled"
            assert current.summary["dataset_results"][0]["summary"]["accuracy"] == pytest.approx(
                68.14
            )
            assert (
                current.summary["successful_samples"] == 112
                and current.summary["failed_samples"] == 1
            )
            assert await report_evidence_status(settings, current, run, snapshot) == "verified"
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(CaseExecutionRecord)
                    .where(CaseExecutionRecord.run_id == run.id)
                )
                == 113
            )
            await db.rollback()
    finally:
        await engine.dispose()
