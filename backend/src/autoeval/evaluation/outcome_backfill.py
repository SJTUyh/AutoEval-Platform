"""Reconstruct historical execution conclusions from the same job's archived evidence."""

import argparse
import asyncio
import hashlib
import json
import re
import uuid
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select

from autoeval.catalog.datasets import read_manifest
from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.execution_outcomes import (
    archive_receipt,
    archived_records,
    execution_projection,
)
from autoeval.evaluation.models import (
    DatasetExecution,
    EvaluationReport,
    ExecutionRound,
    ExecutionShard,
)
from autoeval.evaluation.task_monitor import MonitorBinding, MonitorSnapshot
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import EvaluationRun, RunSnapshot
from autoeval.reporting.models import UnifiedArtifact, UnifiedCollection


async def successful_receipt(session, settings, run_id, job):
    binding = await session.scalar(
        select(MonitorBinding).where(
            MonitorBinding.run_id == run_id,
            MonitorBinding.identity["child_id"].astext == str(job.id),
        )
    )
    if binding:
        snapshots = await session.scalars(
            select(MonitorSnapshot)
            .where(MonitorSnapshot.binding_id == binding.id, MonitorSnapshot.kind == "final")
            .order_by(MonitorSnapshot.created_at.desc())
        )
        for snapshot in snapshots:
            body = await asyncio.to_thread(read_manifest, settings, snapshot)
            projection = body.get("projection", {})
            observed = body.get("raw", {})
            state = observed.get("status")
            if (
                observed.get("task_name") == projection.get("task_name") == str(job.id)
                and state == projection.get("tool_status")
                and state in {"succeeded", "failed", "cancelled"}
            ):
                return state == "succeeded"
    log = await session.scalar(
        select(UnifiedArtifact).where(
            UnifiedArtifact.run_id == run_id,
            UnifiedArtifact.collection_key == f"planning-log:{job.id}",
        )
    )
    if log:
        bundle = await asyncio.to_thread(read_manifest, settings, log)
        if bundle.get("child_id") == str(job.id) and bundle.get("run_id") == str(run_id):
            for file in bundle.get("files", []):
                content = file.get("content", "")
                if file.get("path") != "job.log" or hashlib.sha256(
                    content.encode()
                ).hexdigest() != file.get("sha256"):
                    continue
                tail = content.rstrip().splitlines()[-1:] or [""]
                if (
                    re.fullmatch(r"\[adaptor\] status=success exit_code=0 result=\S+", tail[0])
                    and str(job.id) in tail[0]
                ):
                    return True
    return False


async def historical_job(session, settings, run_id, job, number):
    summary = job.summary or {}
    if (
        job.state != "failed"
        or summary.get("execution_receipt")
        or summary.get("archive_pending")
        or summary.get("reason")
        or summary.get("tool_exit_code") not in (None, 0)
    ):
        return job
    key = job.task_id if number == 1 else f"round-shard:{job.id}"
    collection = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id, UnifiedCollection.collection_key == key
        )
    )
    diagnostic = "缺少与冻结清单匹配的统一归档"
    if collection:
        raw = await asyncio.to_thread(read_manifest, settings, collection)
        expected = {job.payload["dataset"]: [s["sample_id"] for s in job.payload["samples"]]}
        if (
            collection.payload.get("expected") == expected
            and archive_receipt(job.payload, raw["cases"], None, None)["archive_complete"]
        ):
            diagnostic = "缺少同一作业的成功终态或适配器成功回执"
            if await successful_receipt(session, settings, run_id, job):
                return SimpleNamespace(
                    id=job.id, payload=job.payload, state="succeeded", summary=summary
                )
    return SimpleNamespace(
        id=job.id,
        payload=job.payload,
        state=job.state,
        summary={**summary, "diagnostic": diagnostic},
    )


async def rebuild_through(session, settings, snapshot, report, records, *, body=None):
    frozen = snapshot.canonical_body
    if digest(frozen) != snapshot.sha256 or report.snapshot_sha256 != snapshot.sha256:
        raise ValueError("冻结清单校验失败")
    jobs = list(
        await session.scalars(
            select(DatasetExecution).where(DatasetExecution.run_id == snapshot.run_id)
        )
    )
    if body is None:
        body = await asyncio.to_thread(read_manifest, settings, report)
    if body.get("run_id") != str(snapshot.run_id) or body.get("snapshot_sha256") != snapshot.sha256:
        raise ValueError("归档报告与任务或冻结清单不匹配")
    rounds = list(
        await session.scalars(
            select(ExecutionRound)
            .where(
                ExecutionRound.run_id == snapshot.run_id,
                ExecutionRound.number <= report.execution_round,
            )
            .order_by(ExecutionRound.number)
        )
    )
    first_state = (
        rounds[0].selection.get("source_state") if rounds else body.get("historical_task_state")
    )
    if not first_state:
        run = await session.get_one(EvaluationRun, snapshot.run_id)
        first_state = run.state
    tasks = frozen["inputs"]["tasks"]
    manifests = {
        task["dataset"]: {s["sample_id"]: s for s in task["samples"]} for task in tasks
    }

    async def checked_jobs(jobs, number):
        result = []
        for job in jobs:
            samples = job.payload["samples"]
            expected = manifests[job.payload["dataset"]]
            ids = {s["sample_id"] for s in samples}
            if (
                len(ids) != len(samples)
                or (number == 1 and ids != expected.keys())
                or any(expected.get(s["sample_id"]) != s for s in samples)
            ):
                raise ValueError("作业样本与任务冻结清单不匹配")
            result.append(await historical_job(session, settings, snapshot.run_id, job, number))
        return result

    projection = execution_projection(
        tasks,
        await checked_jobs(jobs, 1),
        records,
        cancelled=first_state == "cancelled",
    )
    for row in rounds:
        shards = await session.scalars(
            select(ExecutionShard).where(ExecutionShard.round_id == row.id)
        )
        children = await checked_jobs(shards, row.number)
        projection = execution_projection(
            tasks,
            children,
            records,
            round_number=row.number,
            previous=projection if row.operation != "resume" else None,
            reusable=[
                s
                for s in row.selection["samples"]
                if s["category"] == "reusable" and row.operation == "resume"
            ],
            cancelled=row.state == "cancelled",
            source_cancelled=row.operation != "resume"
            and row.selection.get("source_state") == "cancelled",
        )
    return projection


async def backfill(run_id, apply):
    settings = get_settings()
    engine, sessions = create_database(settings)
    try:
        async with sessions() as session:
            query = (
                select(EvaluationReport.id)
                .join(EvaluationRun)
                .join(RunSnapshot, RunSnapshot.run_id == EvaluationRun.id)
                .where(
                    EvaluationRun.trigger_scope == "local-operator:orchestration",
                    RunSnapshot.canonical_body["task_type"].astext.is_distinct_from("performance"),
                )
            )
            if run_id:
                query = query.where(EvaluationReport.run_id == run_id)
            ids = list(await session.scalars(query.order_by(EvaluationReport.version)))
        if run_id and not ids:
            raise ValueError("找不到该任务的已归档测评报告")
        for identifier in ids:
            async with sessions() as session, session.begin():
                report = await session.get_one(EvaluationReport, identifier, with_for_update=apply)
                outcome = report.execution_outcome
                if not outcome or (outcome.get("backfilled") and outcome["task"]["state"] != "completed"):
                    snapshot = await session.scalar(
                        select(RunSnapshot).where(RunSnapshot.run_id == report.run_id)
                    )
                    try:
                        body = await asyncio.to_thread(read_manifest, settings, report)
                        outcome = await rebuild_through(
                            session,
                            settings,
                            snapshot,
                            report,
                            await archived_records(session, report.run_id),
                            body=body,
                        )
                    except (BotoCoreError, ClientError, OSError, ValueError, KeyError) as exc:
                        print(
                            json.dumps(
                                {
                                    "run_id": str(report.run_id),
                                    "report_id": str(identifier),
                                    "diagnostic": f"无法核验冻结清单或归档证据（{type(exc).__name__}）",
                                },
                                ensure_ascii=False,
                            )
                        )
                        continue
                    outcome["backfilled"] = True
                    confirmed = outcome["task"]["state"] == "completed"
                    if not confirmed and any(
                        d["state"] == "succeeded" for d in outcome["datasets"].values()
                    ):
                        # Keep the historical task verdict while publishing the independently
                        # verified datasets of a mixed failed or cancelled run.
                        confirmed = outcome["task"]["state"] == body.get("historical_task_state")
                    if apply and confirmed and outcome != report.execution_outcome:
                        report.execution_outcome = outcome
                print(
                    json.dumps(
                        {
                            "run_id": str(report.run_id),
                            "report_id": str(identifier),
                            **outcome["task"],
                            "diagnostics": [
                                d["diagnostic"]
                                for d in outcome["datasets"].values()
                                if d["diagnostic"]
                            ],
                        },
                        ensure_ascii=False,
                    )
                )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=uuid.UUID)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    asyncio.run(backfill(args.run_id, args.apply))
