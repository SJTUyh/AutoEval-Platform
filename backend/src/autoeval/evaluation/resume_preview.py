"""Compute a follow-up scope from frozen inputs and reconciled job evidence."""

import asyncio
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, datetime

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select

from autoeval.billing.models import BudgetRequest
from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.models import (
    CapacityLease,
    DatasetExecution,
    DatasetExecutionEnvironment,
    ExecutionRound,
    ExecutionShard,
    ExecutionShardEnvironment,
)
from autoeval.evaluation.resource_allocation import resource_for_task
from autoeval.evaluation.resume_budget import (
    follow_up_budget_blocker,
    follow_up_target_blocker,
    round_budget_snapshot,
)
from autoeval.evaluation.resume_evidence import (
    classify_sample,
    observe_archived_attempt,
    terminal_attempt_group,
)
from autoeval.evaluation.resume_selection import remaining_payloads
from autoeval.evaluation.resume_submission import ConfirmedScope
from autoeval.evaluation.workspace_archive import load_index
from autoeval.infrastructure.models import RunSnapshot
from autoeval.planning.debug_storage import STORAGE_ERRORS
from autoeval.planning.planning_transport import execution_template, isolated_transport, transport
from autoeval.reporting.models import CaseExecutionRecord


async def preview_scope(session, settings, run, operation, target):
    if run is None or run.trigger_scope != "local-operator:orchestration":
        raise HTTPException(404, "Evaluation task not found")
    snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == run.id))
    if snapshot is None or snapshot.sha256 != digest(snapshot.canonical_body):
        raise HTTPException(409, "Frozen snapshot unavailable")
    if snapshot.canonical_body.get("task_type") == "performance" and operation != "job_retry":
        raise HTTPException(409, "性能任务按整次负载执行，不支持样本补测")
    rounds = list(
        await session.scalars(
            select(ExecutionRound)
            .where(ExecutionRound.run_id == run.id)
            .order_by(ExecutionRound.number)
        )
    )
    jobs = list(
        await session.scalars(select(DatasetExecution).where(DatasetExecution.run_id == run.id))
    )
    if rounds:
        jobs.extend(
            await session.scalars(
                select(ExecutionShard)
                .join(ExecutionRound, ExecutionRound.id == ExecutionShard.round_id)
                .where(ExecutionRound.run_id == run.id)
                .order_by(ExecutionRound.number, ExecutionShard.position)
            )
        )
    leases = {
        lease.owner_id: lease.released
        for lease in await session.scalars(
            select(CapacityLease).where(CapacityLease.owner_id.in_([job.id for job in jobs]))
        )
    }
    latest_jobs = {}
    for job in jobs:
        for sample in job.payload.get("samples") or []:
            if isinstance(sample, dict) and sample.get("sample_id") and job.payload.get("dataset"):
                latest_jobs[(job.payload["dataset"], sample["sample_id"])] = (job, sample)

    attempts = defaultdict(list)
    for record in await session.scalars(
        select(CaseExecutionRecord)
        .where(CaseExecutionRecord.run_id == run.id)
        .order_by(CaseExecutionRecord.attempt_no)
    ):
        attempts[(record.dataset_key, record.sample_id)].append(record)

    blockers = []
    if run.state not in {"completed", "failed", "cancelled"}:
        blockers.append("source_active")
    if operation == "resume" and run.state != "cancelled":
        blockers.append("source_not_cancelled")
    owners = [job.id for job in jobs]
    environments_pending = False
    for model, owner_column in (
        (DatasetExecutionEnvironment, DatasetExecutionEnvironment.dataset_execution_id),
        (ExecutionShardEnvironment, ExecutionShardEnvironment.shard_id),
    ):
        if await session.scalar(
            select(owner_column).where(owner_column.in_(owners), model.state != "cleaned").limit(1)
        ):
            environments_pending = True
            break
    if environments_pending or any(not released for released in leases.values()):
        blockers.append("cleanup_pending")
    manual_retry = operation == "case_retry" and bool(target)
    replay = None
    source_info = {}
    if operation == "job_retry":
        replay = next((j for j in jobs if str(j.id) == target["job_id"]), None)
        if replay is None:
            raise HTTPException(404, "Job not found in task")
        task = replay.payload
        if await session.scalar(
            select(BudgetRequest.id)
            .where(
                BudgetRequest.run_id == run.id,
                BudgetRequest.section == "evaluation",
                BudgetRequest.dataset == task.get("dataset"),
                BudgetRequest.state.in_(("reserved", "unresolved")),
            )
            .limit(1)
        ):
            blockers.append("samples_unresolved")
        source_info = {
            "job_round": next(
                (r.number for r in rounds if r.id == getattr(replay, "round_id", None)), 1
            ),
            "dataset": task.get("dataset", ""),
            "tool_revision": (task.get("tool") or {}).get("revision", ""),
            "payload_sha256": digest(task),
            "metered": bool((snapshot.canonical_body.get("model_budget") or {}).get("budget_id")),
        }
        if replay.workspace_sha256:
            try:
                archive = await asyncio.to_thread(load_index, settings, run.id, replay)
                if archive["payload"] != task:
                    blockers.append("frozen_inputs_missing")
            except (BotoCoreError, ClientError, OSError, KeyError, ValueError):
                blockers.append("input_archive_unavailable")
        if replay.launch_sha256 and replay.launch_sha256 != digest(task):
            blockers.append("frozen_inputs_missing")
        if replay.state not in {"failed", "cancelled", "succeeded", "skipped"}:
            blockers.append("source_active")
        if (
            not all(task.get(k) for k in ("compilation", "dataset", "task_id"))
            or not source_info["tool_revision"]
            or not isinstance(task.get("samples"), list)
            or not task.get("attempts")
        ):
            blockers.append("frozen_inputs_missing")
    cases = [] if replay else target.get("cases", [target]) if target else []
    requested = {(case["dataset_key"], case["sample_id"]) for case in cases}
    requested_datasets = {dataset for dataset, _ in requested}
    template_hashes = {}
    warnings = []
    shards = []
    rows = []
    tasks = snapshot.canonical_body["inputs"]["tasks"]
    if replay:
        original = next((t for t in tasks if t["task_id"] == replay.task_id), {})
        source_samples = replay.payload.get("samples") or []
        frozen = {s["sample_id"]: s for s in original.get("samples", [])}
        if (
            not original
            or any(
                not isinstance(s, dict)
                or not s.get("sha256")
                or frozen.get(s.get("sample_id")) != s
                for s in source_samples
            )
            or not isinstance(replay, ExecutionShard)
            and original != replay.payload
        ):
            blockers.append("frozen_inputs_missing")
        if not source_samples and snapshot.canonical_body.get("task_type") != "performance":
            blockers.append("frozen_inputs_missing")
        tasks = [] if "frozen_inputs_missing" in blockers else [replay.payload]
    for task in tasks:
        selected = set()
        for sample in task["samples"]:
            identity = (task["dataset"], sample["sample_id"])
            if requested and identity not in requested:
                continue
            job, job_sample = latest_jobs.get(identity, (None, {}))
            if (
                replay
                and job is not replay
                and replay.state in {"cancelled", "failed"}
                and replay.started_at is not None
            ):
                source_key = (
                    f"round-shard:{replay.id}" if isinstance(replay, ExecutionShard) else None
                )
                source_records = [
                    r
                    for r in attempts[identity]
                    if (r.tool_metadata or {}).get("execution_collection_key") == source_key
                ]
                summary = replay.summary or {}
                if (
                    not summary.get("dispatch_reconciled")
                    and identity[1] not in summary.get("confirmed_not_dispatched", ())
                    and not terminal_attempt_group(source_records, task["attempts"])
                    and "samples_unresolved" not in blockers
                ):
                    blockers.append("samples_unresolved")
            same_sample = job_sample.get("sha256") == sample["sha256"]
            history = attempts[identity]
            reconciled = job is not None and (
                job.state == "succeeded"
                or (job.summary or {}).get("dispatch_reconciled") is True
                or identity[1] in (job.summary or {}).get("confirmed_not_dispatched", ())
                or (job.state == "cancelled" and job.started_at is None and job.id not in leases)
            )
            collection_key = f"round-shard:{job.id}" if isinstance(job, ExecutionShard) else None
            records = [
                record
                for record in history
                if (record.tool_metadata or {}).get("execution_collection_key") == collection_key
            ]
            if job is not None and job.state in {"cancelled", "failed"}:
                reconciled = reconciled or terminal_attempt_group(records, task["attempts"])
            observations = (
                [await observe_archived_attempt(settings, record) for record in records]
                if reconciled and same_sample
                else []
            )
            decision = classify_sample(
                observations,
                expected_attempts=task["attempts"],
                dispatch_reconciled=reconciled
                and same_sample
                and not any(record.state == "started" for record in history),
            )
            rows.append(
                {
                    "dataset_key": identity[0],
                    "sample_id": identity[1],
                    "sample_sha256": sample["sha256"],
                    "has_attempts": bool(history),
                    "evidence_sha256": [record.sha256 for record in records],
                    **asdict(decision),
                }
            )
            if decision.category == "unknown":
                if (
                    manual_retry
                    and decision.reason == "dispatch_unresolved"
                    and job is not None
                    and same_sample
                    and job.state in {"failed", "cancelled"}
                    and not any(record.state == "started" for record in records)
                ):
                    selected.add(identity[1])
                    warnings.append("previous_dispatch_unknown")
                elif "samples_unresolved" not in blockers:
                    blockers.append("samples_unresolved")
            elif replay or manual_retry or decision.category != "reusable":
                selected.add(identity[1])
        if task.get("execution_template") and (
            replay or selected or task["dataset"] in requested_datasets
        ):
            try:
                current = execution_template(settings, task["assigned_resource_id"], task)
            except (KeyError, ValueError, OSError):
                current = None
            if replay and current == task["execution_template"]:
                try:
                    adapter = await isolated_transport(
                        session, settings, task["assigned_resource_id"], replay.id, current
                    )
                    image = await asyncio.to_thread(
                        adapter.command,
                        ["image", "inspect", "--format", "{{.Id}}", current["image_id"]],
                    )
                    if image.decode().strip() != current["image_id"]:
                        blockers.append("image_unavailable")
                except STORAGE_ERRORS:
                    blockers.append("image_unavailable")
            if current != task["execution_template"]:
                if manual_retry and current and selected:
                    task = {**task, "execution_template": current}
                    template_hashes[task.get("task_id", task["dataset"])] = digest(current)
                    warnings.append("using_current_template")
                elif "resource_changed" not in blockers:
                    blockers.append("resource_changed")
        if replay and not task.get("execution_template"):
            inputs = snapshot.canonical_body["inputs"]
            resource = resource_for_task(snapshot.canonical_body["resource"], task["task_id"])
            try:
                adapter = await transport(
                    session,
                    settings,
                    {
                        **inputs,
                        "resource_id": task.get("assigned_resource_id")
                        or inputs.get("resource_id"),
                        "resource_kind": task.get("assigned_resource_kind")
                        or inputs.get("resource_kind"),
                    },
                )
                if not getattr(adapter, "image_id", None) or resource.get("planning_container") != [adapter.container_id, adapter.image_id]:
                    blockers.append("resource_changed")
                else:
                    await adapter.validate({"kind": "framework_smoke", "duration_seconds": 0})
            except STORAGE_ERRORS:
                blockers.append("image_unavailable")
        if replay:
            shards.append(task)
        else:
            shards.extend(remaining_payloads(task, selected))
    if requested and {(row["dataset_key"], row["sample_id"]) for row in rows} != requested:
        raise HTTPException(404, "Sample not in frozen selection")
    if shards and not blockers:
        target_blocker = await follow_up_target_blocker(session, settings, snapshot.canonical_body)
        if target_blocker:
            blockers.append(target_blocker)
        budget_blocker = await follow_up_budget_blocker(
            session,
            settings,
            run.id,
            round_budget_snapshot(snapshot.canonical_body, operation, datetime.now(UTC)),
        )
        if budget_blocker:
            blockers.append(budget_blocker)
    selection = {
        "source_round": rounds[-1].number if rounds else 1,
        "operation": operation,
        "target": target,
        **({"job": source_info} if replay else {}),
        "samples": rows,
        "blockers": list(dict.fromkeys(blockers)),
        "sample_count": sum(len(shard["samples"]) for shard in shards),
    }
    if warnings:
        selection["warnings"] = list(dict.fromkeys(warnings))
    if template_hashes:
        if "cases" in target:
            selection["execution_template_hashes"] = template_hashes
        else:
            selection["execution_template_sha256"] = next(iter(template_hashes.values()))
    return ConfirmedScope(
        snapshot.sha256, digest({"snapshot": snapshot.sha256, **selection}), selection, shards
    )
