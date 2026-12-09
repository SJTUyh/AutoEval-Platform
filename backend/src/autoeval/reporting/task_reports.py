"""Append-only dataset recovery and one immutable report per evaluation task.

No function here submits tools, changes task state, or rewrites case attempts.
"""

import asyncio
import copy
import hashlib
import json
import math
import uuid
from collections import Counter
from types import SimpleNamespace

from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.evaluation.models import (
    DatasetExecution,
    EvaluationReport,
    ExecutionRound,
    ResultArchiveRevision,
)
from autoeval.evaluation.sample_progress import report_summary, with_terminal_progress
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.models import UnifiedCollection
from autoeval.reporting.result_identity import normalize_result_identities
from autoeval.reporting.unified_outputs import parse_output


def checksum(value):
    return hashlib.sha256(canonical_manifest(value)).hexdigest()


def dataset_context(frozen, task):
    """Dataset-specific view; the original run snapshot is never changed."""
    value = copy.deepcopy(frozen)
    params = task["compilation"]["config"]["params"]
    generation = params.get("generation_kwargs", params.get("sampling_args", {}))
    value.update(
        dataset_key=task["dataset"],
        samples=task["samples"],
        manifest_id=task["manifest_id"],
        manifest_sha256=task["manifest_sha256"],
        config_version_id=task["compilation_id"],
        tool=task["tool"],
        parameters={
            "scope": task["subset_scope"],
            "concurrency": task["concurrency"],
            "output": params.get("max_out_len", generation.get("max_tokens")),
            "temperature": generation.get("temperature"),
            "top_p": generation.get("top_p"),
        },
    )
    value["inputs"] = {**value["inputs"], "tasks": [copy.deepcopy(task)]}
    return value


def _number_in_range(value, minimum, maximum):
    return type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum


def _valid_native_cases(cases, *, binary):
    for case in cases:
        score = case["score"]
        if case["status"] == "success":
            if not _number_in_range(score, 0, 1) or (binary and score not in (0, 1)):
                return False
        elif score is not None:
            return False
    return True


def native_summary_accuracy(body, task, cases, summary):
    """Return a native score only when it covers the exact frozen manifest."""
    expected = summary.get("expected_cases")
    if (
        summary.get("validity") != "partial"
        or summary.get("score_source") != "ais_bench_results_json"
        or body.get("tool") != "ais_bench"
        or body.get("subcommand") != task.get("compilation", {}).get("config", {}).get("subcommand")
        or type(expected) is not int
        or expected <= 0
        or summary.get("observed_cases") != expected
        or summary.get("missing_cases") != 0
    ):
        return None
    native = body.get("summary")
    if not isinstance(native, dict):
        return None
    command = body["subcommand"]
    attempts = task.get("attempts", 1) if command == "harbor_agent" else 1
    counts = Counter(case["sample_id"] for case in cases)
    if len(counts) != expected or any(count != attempts for count in counts.values()):
        return None
    if any(case["attempt_no"] > attempts for case in cases):
        return None
    if command == "llm_accuracy":
        datasets = native.get("datasets")
        if not isinstance(datasets, list) or len(datasets) != 1:
            return None
        dataset = datasets[0]
        if (
            not isinstance(dataset, dict)
            or any(
                type(dataset.get(key)) is not int or dataset[key] != expected
                for key in ("total_count", "case_count")
            )
            or type(dataset.get("failed_count")) is not int
            or dataset["failed_count"] != summary["failed_cases"]
            or not _valid_native_cases(cases, binary=True)
        ):
            return None
        accuracy = dataset.get("raw_accuracy")
        if not _number_in_range(accuracy, 0, 100):
            return None
        correct = sum(case["score"] for case in cases if case["status"] == "success")
        if not math.isclose(accuracy, 100 * correct / expected, rel_tol=0, abs_tol=1e-8):
            return None
        return accuracy
    if command != "harbor_agent" or not _valid_native_cases(cases, binary=False):
        return None
    total = body.get("total_score")
    trials = native.get("n_total_trials")
    errors = native.get("n_errors")
    distribution = native.get("reward_distribution")
    if (
        not _number_in_range(total, 0, 1)
        or type(trials) is not int
        or trials != expected * attempts
        or type(errors) is not int
        or errors != sum(case["status"] != "success" for case in cases)
        or (
            native.get("total_count") is not None
            and (type(native.get("total_count")) is not int or native["total_count"] != trials)
        )
        or not isinstance(distribution, list)
    ):
        return None
    rewards = {}
    for item in distribution:
        if not isinstance(item, dict):
            return None
        score, count = item.get("score"), item.get("count")
        if (
            not _number_in_range(score, 0, 1)
            or type(count) is not int
            or count <= 0
            or score in rewards
        ):
            return None
        rewards[score] = count
    observed = Counter(case["score"] for case in cases if case["status"] == "success")
    if dict(observed) != rewards or sum(rewards.values()) + errors != trials:
        return None
    reward_sum = sum(score * count for score, count in rewards.items())
    if not math.isclose(total, round(reward_sum / trials, 4), rel_tol=0, abs_tol=1e-9):
        return None
    return total * 100


def scored_summary(
    raw,
    task,
    *,
    require_attempt_group=False,
    legacy_deepswe_scores=False,
    allow_partial_native=True,
    legacy_latest_attempt=False,
):
    cases, summary = parse_output(
        raw,
        {task["dataset"]: [s["sample_id"] for s in task["samples"]]},
        task["dataset"],
        legacy_deepswe_scores=legacy_deepswe_scores,
    )
    latest = {}
    for case in cases:
        if (
            case["sample_id"] not in latest
            or case["attempt_no"] > latest[case["sample_id"]]["attempt_no"]
        ):
            latest[case["sample_id"]] = case
    scores = [c["score"] for c in latest.values()]
    metric_conversion = "verified_case_accuracy"
    harbor = task.get("compilation", {}).get("config", {}).get("subcommand") == "harbor_agent"
    required = task.get("attempts", 1)
    multi_trial = (
        harbor
        and not legacy_latest_attempt
        and (required > 1 or any(case["attempt_no"] > 1 for case in latest.values()))
    )
    if require_attempt_group or multi_trial:
        successful_attempts = Counter(
            case["sample_id"]
            for case in cases
            if case["status"] == "success" and case["score"] is not None
        )
        observed_attempts = Counter(case["sample_id"] for case in cases)
        incomplete_groups = sum(
            observed_attempts[sample_id] != required
            or successful_attempts[sample_id] != required
            or (not require_attempt_group and last["attempt_no"] > required)
            for sample_id, last in latest.items()
        )
        summary["incomplete_attempt_groups"] = incomplete_groups
        if incomplete_groups and (require_attempt_group or successful_attempts):
            summary["validity"] = "partial"
        if harbor:
            # The pinned adaptor averages trial scores. A fixed number of trials
            # per sample gives every sample the same weight across shards.
            scores = [case["score"] for case in cases]
            metric_conversion = "verified_harbor_trial_accuracy"
    verified = summary["validity"] == "complete" and all(
        type(v) in (int, float) and v in (0, 1) for v in scores
    )
    native_accuracy = (
        native_summary_accuracy(json.loads(raw), task, cases, summary)
        if allow_partial_native and not require_attempt_group and not verified
        else None
    )
    scored = verified or native_accuracy is not None
    return {
        **summary,
        "accuracy": sum(scores) / len(scores) * 100 if verified else native_accuracy,
        "scoring_status": "succeeded" if scored else "failed",
        "subset_scope": task["subset_scope"],
        "dataset_samples": task.get("dataset_samples"),
        "expected_samples": summary["expected_cases"],
        "executed_attempts": summary["attempt_count"],
        "successful_samples": summary["observed_cases"] - summary["failed_cases"],
        "failed_samples": summary["failed_cases"],
        "missing_samples": summary["missing_cases"],
        "metric_scope": "selected_manifest",
        "metric_conversion": metric_conversion
        if verified
        else "verified_native_summary"
        if scored
        else "not_verified",
    }


def restore_native_scores(original, task, native):
    """Require exact trial identity and matching native score files, not positional joins."""
    result = copy.deepcopy(original)
    seen = set()
    hashes = []
    for case in result["cases"]:
        name = case.get("trial_name") or case.get("trial_dir")
        if not name or name in seen or name not in native:
            raise ValueError("Missing or duplicate native trial identity")
        seen.add(name)
        files = native[name]
        r = json.loads(files["result.json"])
        if r.get("trial_name") != name or r.get("task_name") != case["case_id"]:
            raise ValueError("Native task/trial identity mismatch")
        if r.get("finished_at") != case.get("finished_at"):
            raise ValueError("Native attempt time mismatch")
        if r.get("exception_info"):
            raise ValueError("Native trial has execution exception")
        for path in ("result.json", "verifier/reward.json"):
            hashes.append(
                {
                    "trial": name,
                    "path": path,
                    "sha256": hashlib.sha256(files[path].encode()).hexdigest(),
                }
            )
        case["harbor_artifact"] = {
            "trial_name": name,
            "files": {k: files[k] for k in ("result.json", "verifier/reward.json")},
        }
        # Original adapter token zeros are not measurements when Harbor reports null.
        agent = r.get("agent_result") or {}
        case["input_tokens"] = agent.get("n_input_tokens")
        case["output_tokens"] = agent.get("n_output_tokens")
    if seen != set(native):
        raise ValueError("Unexpected native trials")
    result = normalize_result_identities(
        result, task["dataset"], task["compilation"]["config"], task["samples"]
    )
    return result, hashes


async def archive_revision(session, settings, run_id, dataset, raw, *, reason, source_hashes):
    """Caller supplies a transaction; serialization makes repeated import idempotent."""
    if not reason.strip() or not source_hashes:
        raise ValueError("Recovery reason and source hashes required")
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    if not run or run.state not in {"completed", "failed", "cancelled"}:
        raise ValueError("Only terminal tasks can be recovered")
    snap = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if checksum(snap.canonical_body) != snap.sha256:
        raise ValueError("Run snapshot hash mismatch")
    tasks = [t for t in snap.canonical_body["inputs"]["tasks"] if t["dataset"] == dataset]
    if len(tasks) != 1:
        raise ValueError("Ambiguous dataset")
    parent = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id,
            UnifiedCollection.collection_key == tasks[0]["task_id"],
        )
    )
    if not parent:
        raise ValueError("Original collection required")
    original = await asyncio.to_thread(read_manifest, settings, parent)
    recovered = json.loads(raw)
    before = {(c["case_id"], c["attempt"]): c for c in original["cases"]}
    after = {(c["case_id"], c["attempt"]): c for c in recovered["cases"]}
    if len(after) != len(recovered["cases"]) or before.keys() != after.keys():
        raise ValueError("Recovery must preserve original attempts exactly")
    allowed = {
        "harbor_artifact",
        "score",
        "score_name",
        "score_source",
        "input_tokens",
        "output_tokens",
    }
    actual_hashes = []
    for identity, case in after.items():
        if {k: v for k, v in before[identity].items() if k not in allowed} != {
            k: v for k, v in case.items() if k not in allowed
        }:
            raise ValueError("Recovery changed original execution facts")
        files = case.get("harbor_artifact", {}).get("files", {})
        native = json.loads(files["result.json"])
        name = case.get("trial_name") or case.get("trial_dir")
        expected_name = case["case_id"]
        if (
            native.get("trial_name") != name
            or native.get("task_name") not in {expected_name, "automationbench/" + expected_name}
            or native.get("finished_at") != case.get("finished_at")
        ):
            raise ValueError("Native recovery identity mismatch")
        check = copy.deepcopy(case)
        check["score"] = None
        from autoeval.reporting.result_identity import apply_automationbench_accuracy

        apply_automationbench_accuracy(check)
        if check.get("score") != case.get("score"):
            raise ValueError("Recovered score differs from native evidence")
        for path in ("result.json", "verifier/reward.json"):
            actual_hashes.append(
                {
                    "trial": name,
                    "path": path,
                    "sha256": hashlib.sha256(files[path].encode()).hexdigest(),
                }
            )
    if sorted(source_hashes, key=lambda x: (x["trial"], x["path"])) != sorted(
        actual_hashes, key=lambda x: (x["trial"], x["path"])
    ):
        raise ValueError("Recovery source hash manifest mismatch")
    summary = scored_summary(raw, tasks[0])
    digest = hashlib.sha256(raw).hexdigest()
    provenance = {
        "reason": reason,
        "method": "native-score-recovery.v1",
        "actor": "local-operator",
        "parent_collection_id": str(parent.id),
        "parent_sha256": parent.sha256,
        "snapshot_sha256": snap.sha256,
        "source_files": source_hashes,
    }
    existing = await session.scalar(
        select(ResultArchiveRevision).where(
            ResultArchiveRevision.run_id == run_id,
            ResultArchiveRevision.dataset_key == dataset,
            ResultArchiveRevision.sha256 == digest,
        )
    )
    if existing:
        await asyncio.to_thread(read_manifest, settings, existing)
        return existing
    key = f"result-revisions/{run_id}/{dataset}/{digest}.json"
    await asyncio.to_thread(write_manifest, settings, key, raw)
    row = ResultArchiveRevision(
        run_id=run_id,
        dataset_key=dataset,
        parent_collection_id=parent.id,
        object_key=key,
        sha256=digest,
        provenance=provenance,
        summary=summary,
    )
    session.add(row)
    await session.flush()
    return row


async def publish_task_report(session, settings, run_id, *, revision_ids=()):
    """Explicit revisions; never choose a recovery implicitly by latest timestamp."""
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    if not run or run.state not in {"completed", "failed", "cancelled"}:
        raise ValueError("Task must be terminal")
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    frozen = snapshot.canonical_body
    if checksum(frozen) != snapshot.sha256:
        raise ValueError("Run snapshot hash mismatch")
    revisions = {}
    for identifier in revision_ids:
        r = await session.get(ResultArchiveRevision, uuid.UUID(str(identifier)))
        if not r or r.run_id != run_id or r.dataset_key in revisions:
            raise ValueError("Invalid recovery revision selection")
        revisions[r.dataset_key] = r
    old = await session.scalar(
        select(EvaluationReport).where(
            EvaluationReport.run_id == run_id, EvaluationReport.is_current
        )
    )
    previous = await asyncio.to_thread(read_manifest, settings, old) if old else None
    prior_summaries = {d["dataset_key"]: d["summary"] for d in (previous or {}).get("datasets", [])}
    datasets = []
    for task in frozen["inputs"]["tasks"]:
        row = revisions.get(task["dataset"])
        recovered = row is not None
        if row is None:
            row = await session.scalar(
                select(UnifiedCollection).where(
                    UnifiedCollection.run_id == run_id,
                    UnifiedCollection.collection_key == task["task_id"],
                )
            )
        if row is None:
            child = await session.scalar(
                select(DatasetExecution).where(
                    DatasetExecution.run_id == run_id, DatasetExecution.task_id == task["task_id"]
                )
            )
            summary = prior_summaries.get(task["dataset"]) or {
                "validity": "failed",
                "accuracy": None,
                "scoring_status": "failed",
                "expected_samples": len(task["samples"]),
                "missing_samples": len(task["samples"]),
                **(report_summary(child.summary if child else None) or {}),
            }
            ref = None
        else:
            body = await asyncio.to_thread(read_manifest, settings, row)
            prior = prior_summaries.get(task["dataset"])
            summary = scored_summary(
                canonical_manifest(body),
                task,
                legacy_latest_attempt=prior is not None
                and "incomplete_attempt_groups" not in prior,
                legacy_deepswe_scores=(
                    prior is not None and "verifier_apply_failed_attempts" not in prior
                ),
            )
            ref = {
                "id": str(row.id),
                "object_key": row.object_key,
                "sha256": row.sha256,
                "kind": "recovery" if recovered else "original",
            }
        datasets.append(
            {
                "dataset_key": task["dataset"],
                "summary": summary,
                "validity": summary["validity"],
                "context": dataset_context(frozen, task),
                "archive": ref,
                "provenance": row.provenance if recovered else None,
            }
        )
    complete = all(d["validity"] == "complete" for d in datasets)
    summary = {
        "accuracy": None,
        "dataset_count": len(datasets),
        "scoring_status": "succeeded" if complete else "partial",
        **{
            k: sum(d["summary"].get(k, 0) or 0 for d in datasets)
            for k in (
                "expected_samples",
                "executed_attempts",
                "successful_samples",
                "failed_samples",
                "missing_samples",
            )
        },
    }
    body = {
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": frozen["execution_origin"],
        "validity": "complete" if complete else "partial",
        "summary": summary,
        "datasets": datasets,
        "historical_task_state": previous.get("historical_task_state", run.state)
        if previous
        else run.state,
    }
    summary["dataset_results"] = [
        {"dataset_key": d["dataset_key"], "summary": d["summary"]} for d in datasets
    ]
    digest = checksum(body)
    if old:
        if old.sha256 != digest:
            raise ValueError(
                "Task already has an immutable report; publication would overwrite history"
            )
        await asyncio.to_thread(read_manifest, settings, old)
        return old
    key = f"reports/{run_id}/{digest}.json"
    await asyncio.to_thread(write_manifest, settings, key, canonical_manifest(body))
    row = EvaluationReport(
        run_id=run_id,
        validity=body["validity"],
        execution_round=1,
        snapshot_sha256=snapshot.sha256,
        summary=summary,
        object_key=key,
        sha256=digest,
        execution_origin=frozen["execution_origin"],
    )
    session.add(row)
    await session.flush()
    return row


async def publish_follow_up_report(
    session, settings, run_id, round_number, snapshot, body, *, allow_same_round=False
):
    """Append a report version while retaining its actual execution round."""
    await session.get_one(EvaluationRun, run_id, with_for_update=True)
    body = {
        **body,
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": snapshot.canonical_body["execution_origin"],
        "round": round_number,
    }
    report_digest = checksum(body)
    reports = list(
        await session.scalars(select(EvaluationReport).where(EvaluationReport.run_id == run_id))
    )
    current = next((row for row in reports if row.is_current), None)
    existing = None
    if not allow_same_round:
        existing = next((row for row in reports if row.execution_round == round_number), None)
    if existing is not None:
        if existing.sha256 != report_digest:
            raise ValueError("Follow-up report conflicts with the existing round version")
        await asyncio.to_thread(read_manifest, settings, existing)
        return existing
    if current is not None and (
        current.execution_round > round_number
        or (current.execution_round == round_number and not allow_same_round)
    ):
        raise ValueError("A later report version is already current")
    report = EvaluationReport(
        run_id=run_id,
        version=max(round_number, max((row.version for row in reports), default=0) + 1),
        execution_outcome=current.execution_outcome if allow_same_round and current else None,
        execution_round=round_number,
        is_current=True,
        validity=body["validity"],
        snapshot_sha256=snapshot.sha256,
        summary=body["summary"],
        object_key=f"reports/{run_id}/{report_digest}.json",
        sha256=report_digest,
        execution_origin=body["execution_origin"],
    )
    await asyncio.to_thread(write_manifest, settings, report.object_key, canonical_manifest(body))
    await asyncio.to_thread(read_manifest, settings, report)
    if current is not None:
        current.is_current = False
        await session.flush()
    session.add(report)
    await session.flush()
    return report


async def republish_native_summary(
    session, settings, run_id, *, expected_report_sha256, reason, recover_mounted=False
):
    """Append a native-score interpretation without changing execution evidence."""
    if not reason.strip() or not expected_report_sha256:
        raise ValueError("Recovery reason and expected report SHA-256 required")
    run = await session.get(EvaluationRun, run_id, with_for_update=True)
    expected_state = "cancelled" if recover_mounted else "failed"
    if run is None or run.state != expected_state:
        raise ValueError(f"Expected a {expected_state} terminal task")
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run_id))
    if snapshot is None or checksum(snapshot.canonical_body) != snapshot.sha256:
        raise ValueError("Run snapshot hash mismatch")
    later_round = await session.scalar(
        select(ExecutionRound.id)
        .where(ExecutionRound.run_id == run_id, ExecutionRound.number > 1)
        .limit(1)
    )
    if later_round is not None:
        raise ValueError("Cannot republish an original score after later execution rounds")
    reports = list(
        await session.scalars(
            select(EvaluationReport)
            .where(EvaluationReport.run_id == run_id)
            .order_by(EvaluationReport.version)
        )
    )
    source = next((row for row in reports if row.sha256 == expected_report_sha256), None)
    current = next((row for row in reports if row.is_current), None)
    if source is None or current is None or source.version != 1 or source.execution_round != 1:
        raise ValueError("Expected original report is not available")
    original = await asyncio.to_thread(read_manifest, settings, source)
    tasks = snapshot.canonical_body["inputs"]["tasks"]
    datasets = original.get("datasets", [])
    if (
        original.get("schema_version") != "task-report.v2"
        or original.get("run_id") != str(run_id)
        or original.get("snapshot_sha256") != snapshot.sha256
        or source.summary != original.get("summary")
        or len(tasks) != 1
        or len(datasets) != 1
        or datasets[0]["dataset_key"] != tasks[0]["dataset"]
        or datasets[0]["summary"].get("accuracy") is not None
        or datasets[0]["context"] != dataset_context(snapshot.canonical_body, tasks[0])
    ):
        raise ValueError("Original report does not match the frozen task")
    archive = datasets[0].get("archive") or {}
    child = None
    if recover_mounted:
        if archive:
            raise ValueError("Expected original report without a result collection")
        if current.id != source.id:
            from autoeval.reporting.report_integrity import verified_report_body

            status, body = await verified_report_body(settings, current, run, snapshot)
            revision = (body or {}).get("report_revision", {})
            if (
                status == "verified"
                and current.execution_round == 1
                and revision.get("method") == "mounted-output-recovery.v1"
                and revision.get("previous_report_sha256") == source.sha256
                and revision.get("previous_report_id") == str(source.id)
                and revision.get("reason") == reason
            ):
                return source, current
            raise ValueError("A different or unverifiable report is already current")
        from autoeval.reporting.mounted_results import collect_mounted_result

        child, archive = await collect_mounted_result(
            session, settings, run_id, snapshot.canonical_body, tasks[0]
        )
    if archive.get("kind") != "original":
        raise ValueError("Native-summary republish requires the original result archive")
    raw = await asyncio.to_thread(read_manifest, settings, SimpleNamespace(**archive))
    summary = scored_summary(
        canonical_manifest(raw),
        tasks[0],
        legacy_deepswe_scores=not recover_mounted
        and "verifier_apply_failed_attempts" not in datasets[0]["summary"],
    )
    if summary["accuracy"] is None or (
        not recover_mounted and summary["metric_conversion"] != "verified_native_summary"
    ):
        raise ValueError("No verified AISBench native summary is available")
    section = {
        **datasets[0],
        "summary": summary,
        "validity": summary["validity"],
        "archive": archive,
    }
    aggregate = {
        "accuracy": None,
        "dataset_count": 1,
        "scoring_status": "succeeded" if summary["validity"] == "complete" else "partial",
        "dataset_results": [{"dataset_key": section["dataset_key"], "summary": summary}],
    }
    for key in (
        "expected_samples",
        "executed_attempts",
        "successful_samples",
        "failed_samples",
        "missing_samples",
    ):
        aggregate[key] = summary[key]
    body = {
        "schema_version": "task-report.v2",
        "run_id": str(run_id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": snapshot.canonical_body["execution_origin"],
        "validity": "complete"
        if not recover_mounted and summary["validity"] == "complete"
        else "partial",
        "summary": aggregate,
        "datasets": [section],
        "historical_task_state": original.get("historical_task_state", run.state),
        "round": 1,
        "report_revision": {
            "method": "mounted-output-recovery.v1"
            if recover_mounted
            else "native-summary-republish.v1",
            "reason": reason,
            "previous_report_id": str(source.id),
            "previous_report_sha256": source.sha256,
            "source_result_sha256": archive["sha256"],
        },
    }
    if current.id != source.id:
        existing = await asyncio.to_thread(read_manifest, settings, current)
        if current.execution_round != 1 or existing != body:
            raise ValueError("A different current report is already published")
        return source, current
    report = await publish_follow_up_report(
        session,
        settings,
        run_id,
        1,
        snapshot,
        body,
        allow_same_round=True,
    )
    if child is not None:
        child.summary = {**child.summary, **summary, "recovery_report_id": str(report.id)}
    return source, report


async def apply_recovered_state(session, settings, report):
    """Append recovery event, then update current projections; never erase failure history."""
    from datetime import UTC, datetime

    from autoeval.evaluation.task_monitor import MonitorBinding, MonitorSnapshot
    from autoeval.infrastructure.models import RunEvent
    from autoeval.reporting.report_integrity import report_evidence_status

    run = await session.get(EvaluationRun, report.run_id, with_for_update=True)
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run.id))
    if (
        report.validity != "complete"
        or await report_evidence_status(settings, report, run, snapshot) != "verified"
    ):
        raise ValueError("Verified complete report required for recovery completion")
    events = list(
        await session.scalars(
            select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq)
        )
    )
    if any(
        e.type == "results_recovered" and e.body.get("report_sha256") == report.sha256
        for e in events
    ):
        return
    if run.state not in {"failed", "completed"}:
        raise ValueError("Only terminal failed/completed tasks can be repaired")
    body = await asyncio.to_thread(read_manifest, settings, report)
    if body.get("schema_version") != "task-report.v2":
        raise ValueError("Dataset report required")
    prior = []
    for section in body["datasets"]:
        child = await session.scalar(
            select(DatasetExecution).where(
                DatasetExecution.run_id == run.id,
                DatasetExecution.payload["dataset"].astext == section["dataset_key"],
            )
        )
        if child is None:
            raise ValueError("Dataset child missing")
        prior.append(
            {
                "child_id": str(child.id),
                "dataset": section["dataset_key"],
                "state": child.state,
                "summary": child.summary,
            }
        )
        child.state = "succeeded"
        child.summary = {
            **with_terminal_progress(section["summary"], section["summary"]["expected_cases"]),
            "recovery_report_id": str(report.id),
            "recovery_report_sha256": report.sha256,
        }
        bindings = list(
            await session.scalars(select(MonitorBinding).where(MonitorBinding.run_id == run.id))
        )
        for binding in bindings:
            if binding.identity.get("dataset") != section["dataset_key"]:
                continue
            projection = {
                **(binding.latest or {}),
                "collection_status": "archived_cases",
                "source": "archived_case_executions",
                "snapshot_kind": "final",
                "stale": False,
                "tool_status": "succeeded",
                "finish_count": section["summary"]["observed_cases"],
                "total_count": section["summary"]["expected_cases"],
                "observed_at": datetime.now(UTC).isoformat(),
                "diagnostics": ["恢复归档核验完成；此为同次执行的归档结果，不是新增实时采集。"],
                "recovery_report_id": str(report.id),
                "recovery_report_sha256": report.sha256,
            }
            raw = canonical_manifest(
                {
                    "projection": projection,
                    "recovery_report_id": str(report.id),
                    "report_sha256": report.sha256,
                }
            )
            digest = hashlib.sha256(raw).hexdigest()
            key = f"monitor/{run.id}/{binding.id}/{digest}.json"
            await asyncio.to_thread(write_manifest, settings, key, raw)
            binding.latest = projection
            session.add(
                MonitorSnapshot(binding_id=binding.id, object_key=key, sha256=digest, kind="final")
            )
    old_state = run.state
    run.state = "completed"
    if getattr(report, "execution_outcome", None):
        from autoeval.evaluation.execution_outcomes import conclusion

        datasets = {
            section["dataset_key"]: {
                **conclusion("succeeded", section["summary"]["expected_cases"], 0),
                "errors": {}, "blocked": [], "diagnostic": None,
            }
            for section in body["datasets"]
        }
        report.execution_outcome = {
            **report.execution_outcome,
            "task": conclusion("completed", sum(d["expected_cases"] for d in datasets.values()), 0),
            "datasets": datasets,
        }
    run.projection_version = (
        max(run.projection_version or 0, max((e.seq for e in events), default=0)) + 1
    )
    session.add(
        RunEvent(
            run_id=run.id,
            seq=run.projection_version,
            type="results_recovered",
            body={
                "previous_state": old_state,
                "previous_datasets": prior,
                "report_id": str(report.id),
                "report_sha256": report.sha256,
                "reason": "Recovered original native scoring evidence; no new execution or model calls",
            },
        )
    )
