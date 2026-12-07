"""Execution conclusions for a frozen manifest, independent of the scoring report."""

from collections import defaultdict

from sqlalchemy import select

from autoeval.evaluation.resume_evidence import terminal_attempt_group
from autoeval.reporting.models import CaseExecutionRecord
from autoeval.reporting.result_identity import deepswe_apply_failed


def archive_receipt(task, cases, remote_state, exit_code):
    """The unified parser already validated unique (dataset, sample, native attempt) keys."""
    required = task.get("attempts", 1)
    expected = {sample["sample_id"] for sample in task["samples"]}
    groups = defaultdict(set)
    errors = set()
    for case in cases:
        groups[case["case_id"]].add(case["attempt"])
        if case["status"] != "success" or (
            task["dataset"] == "DeepSWE" and deepswe_apply_failed(case)
        ):
            errors.add(case["case_id"])
    attempts = set(range(1, required + 1))
    return {
        "remote_state": remote_state,
        "tool_exit_code": exit_code,
        "case_error_count": len(errors),
        "archive_complete": bool(expected)
        and groups.keys() == expected
        and all(numbers == attempts for numbers in groups.values()),
    }


async def archived_records(session, run_id):
    return list(
        await session.scalars(
            select(CaseExecutionRecord).where(
                CaseExecutionRecord.run_id == run_id,
                CaseExecutionRecord.operation_key.startswith("unified:"),
            )
        )
    )


def conclusion(state, total, error_count):
    return {"state": state, "expected_cases": total, "case_error_count": error_count}


def execution_projection(
    tasks,
    children,
    records,
    *,
    round_number=1,
    previous=None,
    reusable=(),
    cancelled=False,
    source_cancelled=False,
):
    """Overlay each dispatched group on its source, keeping only selected failed attempt IDs."""
    groups = defaultdict(list)
    for row in records:
        key = (row.tool_metadata or {}).get("execution_collection_key")
        groups[row.dataset_key, key, row.sample_id].append(row)

    reused = {(row["dataset_key"], row["sample_id"]) for row in reusable}
    datasets = {}
    round_total = round_errors = 0
    round_failed = False
    for task in tasks:
        dataset = task["dataset"]
        expected = {row["sample_id"] for row in task["samples"]}
        prior = (previous or {}).get("datasets", {}).get(dataset)
        blocked = set(prior["blocked"]) if prior else set(expected)
        errors = dict(prior["errors"]) if prior else {}
        blocked.difference_update(sample for name, sample in reused if name == dataset)
        reason = prior.get("diagnostic") if prior else None
        for child in children:
            if child.payload["dataset"] != dataset:
                continue
            key = f"round-shard:{child.id}" if round_number > 1 else None
            summary = child.summary or {}
            for sample in child.payload["samples"]:
                sample_id = sample["sample_id"]
                rows = groups[dataset, key, sample_id]
                round_total += 1
                errors.pop(sample_id, None)
                failed = max(
                    (r for r in rows if r.state == "failed"),
                    key=lambda r: r.attempt_no,
                    default=None,
                )
                if failed:
                    errors[sample_id] = str(failed.id)
                    round_errors += 1
                if child.state == "succeeded" and terminal_attempt_group(
                    rows, task.get("attempts", 1)
                ):
                    blocked.discard(sample_id)
                else:
                    blocked.add(sample_id)
                    round_failed = True
                    reason = (
                        summary.get("diagnostic")
                        or summary.get("reason")
                        or "缺少作业成功或完整尝试组的归档记录"
                    )
                    if stage := summary.get("failure_stage"):
                        reason = f"{stage} · {reason}"
        state = "failed" if blocked else "succeeded"
        if cancelled and blocked:
            state = "cancelled"
        datasets[dataset] = {
            **conclusion(state, len(expected), len(errors)),
            "errors": errors,
            "blocked": sorted(blocked),
            "diagnostic": (reason or "缺少计划样本对应的作业或归档记录") if blocked else None,
        }
    incomplete = any(d["blocked"] for d in datasets.values())
    task_state = (
        "cancelled"
        if cancelled or (source_cancelled and incomplete)
        else ("failed" if incomplete else "completed")
    )
    if round_number == 1 and incomplete:
        round_failed = True
    return {
        "task": conclusion(
            task_state,
            sum(d["expected_cases"] for d in datasets.values()),
            sum(d["case_error_count"] for d in datasets.values()),
        ),
        "round": conclusion(
            "cancelled" if cancelled else "failed" if round_failed else "completed",
            round_total,
            round_errors,
        ),
        "datasets": datasets,
    }


def public_outcome(value):
    return {key: value[key] for key in ("state", "expected_cases", "case_error_count")}
