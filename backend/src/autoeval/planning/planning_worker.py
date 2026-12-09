"""Durable planning worker: python -m autoeval.planning.planning_worker."""

import asyncio
import logging
import os
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from functools import partial

from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert

from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import RunSnapshot
from autoeval.infrastructure.platform_config import load_config_overlay
from autoeval.infrastructure.secrets import FileSecretStore
from autoeval.planning.artifacts import artifact, current_preflight
from autoeval.planning.models import (
    PlanningArtifact,
    PlanningJob,
    PreflightSlot,
    PreflightWorkerHeartbeat,
)
from autoeval.planning.planning_transport import (
    HarborDaemonUnavailable,
    NodeEnvironmentUnavailable,
    execution_template,
    isolated_transport,
    transport,
)
from autoeval.planning.preflight_cache import cached_isolated_check, evidence_expires_at
from autoeval.planning.preflight_slots import (
    PreflightCancelled,
    PreflightDeferred,
    discard_waiters,
    reconcile_cancelled,
)
from autoeval.reporting.case_history import CaseExecutionRecord
from autoeval.resources.models import TargetBinding
from autoeval.resources.target_versions import frozen_version_id, snapshot_pin
from autoeval.resources.targets import execution_url
from autoeval_runtime.native_predictions import supports_online_badcase
from autoeval_runtime.planning_runtime import blocking_detail


class ProbePreflightBlocked(ValueError):
    """No generating submission has been attempted by this pending probe."""


def without_blocking_details(value):
    """Drop read-only blocking details before a payload becomes a frozen artifact."""
    if isinstance(value, dict):
        return {
            key: without_blocking_details(item)
            for key, item in value.items()
            if key != "blocking_details"
        }
    if isinstance(value, list):
        return [without_blocking_details(item) for item in value]
    return value


async def set_job(sessions, identifier, **values):
    async with sessions() as session, session.begin():
        row = await session.get(PlanningJob, identifier, with_for_update=True)
        if values.get("state") == "completed" and row.cancel_requested:
            values["state"] = "cancelled"
        if row.kind == "preflight":
            state = values.get("state")
            if state == "running" and row.state in {"completed", "failed", "cancelled"}:
                # Publishing the last progress event may follow an atomic failure and
                # slot release. Keep the terminal state if the worker exits here.
                values.pop("state")
            elif state == "running" and row.started_at is None:
                row.started_at = func.now()
            if state in {"completed", "failed", "cancelled"}:
                await discard_waiters(session, identifier)
            if state in {"running", "completed", "failed", "cancelled"}:
                values["result"] = {**(values.get("result") or {}), "preflight_wait": None}
        for key, value in values.items():
            if key == "result" and isinstance(value, dict):
                value = {**(row.result or {}), **value}
            setattr(row, key, value)
        row.updated_at = func.now() if row.kind == "preflight" else datetime.now(UTC)


def blocked_dataset(item, reason):
    compilation = item.get("compilation", {})
    config = compilation.get("config", {})
    template = item.get("execution_template") or {}
    context = {
        "dataset": item.get("dataset"),
        "data_path": config.get("params", {}).get("path")
        or compilation.get("runtime_config", {}).get("datasets_dir"),
        "tool_root": config.get("params", {}).get("ais_bench_root"),
        "image_id": template.get("image_id"),
        "resource_id": item.get("assigned_resource_id"),
        "expected_tool_revision": item.get("tool", {}).get("revision"),
    }
    detail = blocking_detail(reason, context)
    return {
        "execution_ready": False,
        "planner_ready": False,
        "supported_datasets": [],
        "blocking_reasons": [reason],
        "blocking_details": [detail],
        "dataset_checks": [{
            "task_id": item["task_id"],
            "dataset": item["dataset"],
            "assigned_resource_id": item["assigned_resource_id"],
            "data_path": config.get("params", {}).get("path")
            or compilation.get("runtime_config", {}).get("datasets_dir"),
            "execution_mode": config.get("subcommand"),
            "image_id": template.get("image_id"),
            "readonly_mounts": template.get("readonly_mounts", []),
            "tool_revision": None,
            "expected_tool_revision": item["tool"]["revision"],
            "blocking_reasons": [reason],
            "blocking_details": [dict(detail)],
        }],
    }


async def preflight_isolated_task(
    sessions, settings, job_id, item, check, report, *, checkpoint=None
):
    resource_id = item["assigned_resource_id"]
    frozen = item["execution_template"]
    if execution_template(settings, resource_id, item) != frozen:
        return blocked_dataset(item, "ssh_execution_template_changed")

    async with sessions() as session:
        adapter = await isolated_transport(
            session, settings, resource_id, uuid.uuid5(job_id, item["task_id"]), frozen
        )
    from autoeval.planning.output_mount import probe_output_path

    adapter.host_output_path = probe_output_path(uuid.uuid5(job_id, item["task_id"]))
    adapter.output_probe = True
    container_id = None
    try:
        try:
            await report("preparing", item)
            container_id = await adapter.ensure()
            await report("checking", item, container_id=container_id)
            result = await adapter.preflight([check])
            evidence = {
                "container_id": container_id,
                "source_job_id": str(job_id),
                "checked_at": datetime.now(UTC).isoformat(),
            }
            result["preflight_evidence"] = evidence
            for dataset_check in result["dataset_checks"]:
                dataset_check["assigned_resource_id"] = resource_id
                dataset_check["preflight_evidence"] = evidence
                if "shared_image" in frozen:
                    dataset_check["execution_mode"] = item["compilation"]["config"]["subcommand"]
                    dataset_check["image_id"] = frozen["image_id"]
                    dataset_check["readonly_mounts"] = frozen["readonly_mounts"]
        except NodeEnvironmentUnavailable as exc:
            result = blocked_dataset(item, str(exc))
        except HarborDaemonUnavailable as exc:
            container_id = exc.container_id
            result = blocked_dataset(item, "harbor_private_daemon_unavailable")
        except Exception:
            if checkpoint is not None:
                await checkpoint(None)
            raise
        if checkpoint is not None:
            await checkpoint(result)
        return result
    finally:
        try:
            await report("cleaning", item, container_id=container_id)
        finally:
            try:
                removed = await adapter.remove()
            except Exception as exc:
                raise PreflightDeferred("cleanup_pending", resource_id) from exc
            if not removed:
                raise PreflightDeferred("cleanup_pending", resource_id)


async def execute_job(sessions, settings, identifier, *, lock_connection=None):
    async with sessions() as session:
        row = await session.get(PlanningJob, identifier)
        inputs, previous, kind, cancelled = row.payload, row.state, row.kind, row.cancel_requested
        if previous not in {"pending", "running"} and not (previous == "unresolved" and cancelled):
            return
        if kind == "preflight" and cancelled:
            await reconcile_cancelled(sessions, settings, identifier, inputs["tasks"])
            await set_job(sessions, identifier, state="cancelled")
            return
        if cancelled and previous == "pending":
            await set_job(sessions, identifier, state="cancelled")
            return
        isolated_preflight = (
            kind == "preflight"
            and bool(inputs["tasks"])
            and all(
                t.get("execution_template") or t.get("resolution_error") for t in inputs["tasks"]
            )
        )
        prior_progress = (
            (row.result or {}).get("preflight_progress") if isolated_preflight else None
        )
        prior_resources = (
            (row.result or {}).get("task_resources", {}) if isolated_preflight else None
        )
        if kind == "preflight" and not isolated_preflight and lock_connection is not None:
            acquired = await lock_connection.scalar(
                text("SELECT pg_try_advisory_lock(hashtext('planning:legacy-preflight'))")
            )
            await lock_connection.commit()
            if not acquired:
                raise PreflightDeferred("awaiting_worker", inputs.get("resource_id"))
        adapter = None if isolated_preflight else await transport(session, settings, inputs)
    if not isolated_preflight and (kind == "preflight" or previous != "pending"):
        await set_job(sessions, identifier, state="running")
    if kind == "preflight":
        checks = [
            {key: item[key] for key in ("task_id", "dataset", "compilation", "tool")}
            for item in inputs["tasks"]
        ]
        if isolated_preflight:
            progress = {
                "assignments": {t["dataset"]: t["assigned_resource_id"] for t in inputs["tasks"]},
                "events": list((prior_progress or {}).get("events", [])),
            }

            task_resources = dict(prior_resources)

            async def report(stage, item=None, **details):
                now = datetime.now(UTC).isoformat()
                if not progress["events"]:
                    progress["events"].append({"at": now, "stage": "started", "dataset": None})
                progress["events"].append(
                    {
                        "at": now,
                        "stage": stage,
                        "dataset": item["dataset"] if item else None,
                        **details,
                    }
                )
                await set_job(
                    sessions,
                    identifier,
                    state="running",
                    result={"preflight_progress": progress, "task_resources": task_resources},
                )

            for item, check in zip(inputs["tasks"], checks, strict=True):
                if item["task_id"] in task_resources:
                    continue
                async with sessions() as session:
                    should_cancel = await session.scalar(
                        select(PlanningJob.cancel_requested).where(PlanningJob.id == identifier)
                    )
                if should_cancel:
                    await reconcile_cancelled(sessions, settings, identifier, inputs["tasks"])
                    await set_job(sessions, identifier, state="cancelled")
                    return
                if item.get("resolution_error"):
                    task_resources[item["task_id"]] = blocked_dataset(
                        item, item["resolution_error"]
                    )
                    await report("blocked", item)
                    continue
                try:
                    checked, reused = await cached_isolated_check(
                        sessions, settings, identifier, item, check, report, preflight_isolated_task
                    )
                except PreflightDeferred as exc:
                    exc.task_id = item["task_id"]
                    raise
                except PreflightCancelled:
                    await reconcile_cancelled(sessions, settings, identifier, inputs["tasks"])
                    await set_job(sessions, identifier, state="cancelled")
                    return
                except Exception:
                    await report("failed", item)
                    raise
                task_resources[item["task_id"]] = checked
                if reused and checked["execution_ready"]:
                    await report("reused", item, **checked["preflight_evidence"])
                else:
                    await report("passed" if checked["execution_ready"] else "blocked", item)
            snapshot = {
                **next(iter(task_resources.values())),
                "task_resources": task_resources,
                "execution_templates": {
                    t["task_id"]: t.get("execution_template") for t in inputs["tasks"]
                },
                "dataset_checks": [c for r in task_resources.values() for c in r["dataset_checks"]],
                "supported_datasets": sorted(
                    {d for r in task_resources.values() for d in r["supported_datasets"]}
                ),
                "execution_ready": all(r["execution_ready"] for r in task_resources.values()),
                "blocking_reasons": sorted(
                    {b for r in task_resources.values() for b in r["blocking_reasons"]}
                ),
                "blocking_details": [
                    d for r in task_resources.values() for d in r.get("blocking_details", [])
                ],
            }
            if snapshot["execution_ready"]:
                snapshot["preflight_valid_until"] = min(
                    evidence_expires_at(r["preflight_evidence"]) for r in task_resources.values()
                ).isoformat()
        elif inputs.get("resource_ids"):
            task_resources = {}
            for item in inputs["tasks"]:
                async with sessions() as session:
                    assigned = {**inputs, "resource_id": item["assigned_resource_id"], "resource_kind": item["assigned_resource_kind"]}
                    selected_adapter = await transport(session, settings, assigned)
                task_resources[item["task_id"]] = await selected_adapter.preflight([next(c for c in checks if c["task_id"] == item["task_id"])])
            first = next(iter(task_resources.values()))
            snapshot = {
                **first,
                "task_resources": task_resources,
                "dataset_checks": [c for r in task_resources.values() for c in r["dataset_checks"]],
                "supported_datasets": sorted({d for r in task_resources.values() for d in r["supported_datasets"]}),
                "execution_ready": all(r["execution_ready"] for r in task_resources.values()),
                "blocking_reasons": sorted({b for r in task_resources.values() for b in r["blocking_reasons"]}),
                "blocking_details": [
                    d for r in task_resources.values() for d in r.get("blocking_details", [])
                ],
            }
        else:
            snapshot = await adapter.preflight(checks)
        tasks_by_id = {item["task_id"]: item for item in inputs["tasks"]}
        for check in snapshot.get("dataset_checks", []):
            item = tasks_by_id.get(check.get("task_id"))
            check["online_badcase_supported"] = bool(
                item
                and not check["blocking_reasons"]
                and check.get("tool_revision") == item["tool"]["revision"]
                and supports_online_badcase(item["tool"], item["compilation"]["config"])
            )
        payload = {**inputs, **snapshot}
        async with sessions() as session, session.begin():
            saved = await artifact(
                session, settings, "resource", without_blocking_details(payload)
            )
            result = {"resource_snapshot_id": str(saved.id), **payload}
        await set_job(sessions, identifier, state="completed", result=result)
        return
    if kind == "plan":
        async with sessions() as session:
            curve = await session.get(PlanningArtifact, inputs["throughput_profile_id"])
            snapshot = await current_preflight(session, inputs)
            if previous == "pending" and (not snapshot or not snapshot.payload.get("planner_ready")):
                await set_job(
                    sessions,
                    identifier,
                    state="failed",
                    result={
                        "error_code": "plan_preflight_required",
                        "reason": "当前配置缺少有效的规划预检，请重新检查环境后估算。",
                    },
                )
                return
            observations = (
                await session.execute(
                    select(CaseExecutionRecord, RunSnapshot)
                    .join(
                        RunSnapshot,
                        RunSnapshot.run_id == CaseExecutionRecord.run_id,
                    )
                    .where(
                        CaseExecutionRecord.dataset_key.in_(
                            [t["dataset"] for t in inputs["tasks"]]
                        ),
                        CaseExecutionRecord.finished_at.is_not(None),
                        CaseExecutionRecord.state != "started",
                    )
                )
            ).all()
            history = [
                {
                    "run_id": str(c.run_id),
                    "dataset": c.dataset_key,
                    "sample_id": c.sample_id,
                    "attempt": c.attempt_no,
                    "state": c.state,
                    "metadata": c.tool_metadata or {},
                    "finished_at": c.finished_at.isoformat(),
                }
                for c, s in observations
                if s.canonical_body.get("execution_origin") == "real"
            ]
            resource = snapshot.payload if snapshot else None
            resource_sha = snapshot.sha256 if snapshot else None
            profile = curve.payload["curve"]
        if not snapshot or not snapshot.payload.get("planner_ready"):
            raise ValueError("Fresh pinned container preflight required")
        key = str(identifier)
        if previous == "pending":
            await set_job(sessions, identifier, state="running")
            job = await adapter.submit(
                {
                    "kind": "planner_plan",
                    "credential": "",
                    "inputs": inputs,
                    "curve": profile,
                    "resource": resource,
                    "history": history,
                },
                key,
            )
        else:
            from autoeval.infrastructure.contracts import JobRef

            job = JobRef(external_job_id=key, submission_key=key)
        while True:
            async with sessions() as session:
                cancelled = (await session.get(PlanningJob, identifier)).cancel_requested
            observed = (
                await adapter.cancel(job, "cancel:" + key)
                if cancelled
                else await adapter.status(job)
            )
            if observed.state in {"unknown", "cleaned"}:
                await set_job(
                    sessions,
                    identifier,
                    state="unresolved",
                    result={"reason": "remote_plan_unknown"},
                )
                return
            if observed.state in {"succeeded", "failed", "cancelled"}:
                break
            await asyncio.sleep(2)
        if observed.state != "succeeded" or cancelled:
            await set_job(
                sessions,
                identifier,
                state="cancelled" if cancelled else "failed",
                result={"reason": observed.reason or "remote_plan_failed"},
            )
            await adapter.cleanup(job)
            return
        collected = await adapter.collect(job)
        report = collected["result"]["report"]
        async with sessions() as session, session.begin():
            saved = await artifact(session, settings, "plan", {"inputs": inputs, "report": report})
        await set_job(
            sessions,
            identifier,
            state="completed",
            result={
                "artifact_id": str(saved.id),
                "report": report,
                "resource_sha256": resource_sha,
            },
        )
        await adapter.cleanup(job)
        return
    # Remote probe submission is never automatically repeated after an uncertain response.
    async with sessions() as session:
        snapshot = await current_preflight(
            session, inputs, probe_container=[getattr(adapter, "container_id", None), getattr(adapter, "image_id", None)]
        )
        if previous == "pending":
            # Selection preflight may expire while users review budgets. Refresh read-only
            # environment evidence here; never let a stale check imply a model was called.
            resource = snapshot.payload if snapshot else None
            if not resource or not resource.get("planner_ready"):
                try:
                    resource = await adapter.preflight()
                except Exception as exc:
                    frames = traceback.extract_tb(exc.__traceback__)
                    logging.getLogger(__name__).warning(
                        "Probe preflight blocked job=%s type=%s stages=%s",
                        identifier, type(exc).__name__, [frame.name for frame in frames],
                    )
                    raise ProbePreflightBlocked(
                        "探测前环境检查失败，未提交模型请求，请检查执行资源后重试"
                    ) from exc
            if not resource.get("planner_ready"):
                raise ProbePreflightBlocked("探测组件版本未就绪，未提交模型请求")
            maximum = resource.get("max_probe_concurrency")
            if not isinstance(maximum, int) or max(inputs["concurrency"]) > maximum:
                raise ProbePreflightBlocked("探测并发超过资源允许范围，未提交模型请求")
        target = await session.get(TargetBinding, frozen_version_id(inputs))
        execution_url(target, settings.allowed_model_hosts)
        spec = {
            "kind": "planner_probe",
            "credential": FileSecretStore(settings.secret_store_path).model_key(target.credential_ref),
            "options": {
                "base_url": target.base_url,
                "model": target.remote_model,
                "concurrency_levels": inputs["concurrency"],
                **{k: inputs[k] for k in ("requests_per_level", "prompt_tokens", "max_tokens")},
            },
        }
    key = str(identifier)
    if previous == "pending":
        async with sessions() as session:
            cancelled = (await session.get(PlanningJob, identifier)).cancel_requested
        if cancelled:
            await set_job(sessions, identifier, state="cancelled")
            return
        await set_job(sessions, identifier, state="running")
        job = await adapter.submit(spec, key)
    else:
        from autoeval.infrastructure.contracts import JobRef

        job = JobRef(external_job_id=key, submission_key=key)
    while True:
        async with sessions() as session:
            cancelled = (await session.get(PlanningJob, identifier)).cancel_requested
        observation = (
            await adapter.cancel(job, "cancel:" + key) if cancelled else await adapter.status(job)
        )
        try:
            progress = await adapter.progress(job)
            if progress:
                await set_job(sessions, identifier, result={"progress": progress})
        except Exception:  # noqa: BLE001, S110 -- monitoring failure must not restart model requests
            pass
        if observation.state in {"succeeded", "failed", "cancelled"}:
            break
        if observation.state in {"unknown", "cleaned"}:
            await set_job(
                sessions,
                identifier,
                state="unresolved",
                result={
                    "reason": "Remote submission uncertain; no generation request was repeated"
                },
            )
            return
        await asyncio.sleep(2)
    if observation.state == "succeeded" and not cancelled:
        result = await adapter.collect(job)
        async with sessions() as session, session.begin():
            saved = await artifact(
                session,
                settings,
                "throughput",
                {
                    **{k: inputs[k] for k in ("target_id", "resource_id", "resource_kind")},
                    **snapshot_pin(inputs),
                    "curve": result["result"]["curve"],
                    "source": "probe",
                    "measured_at": datetime.now(UTC).isoformat(),
                },
            )
        await set_job(
            sessions,
            identifier,
            state="completed",
            result={
                "throughput_profile_id": str(saved.id),
                "progress": result["result"].get("progress"),
            },
        )
    else:
        await set_job(
            sessions,
            identifier,
            state="cancelled" if cancelled else "failed",
            result={
                "reason": "probe_cancelled"
                if cancelled
                else observation.reason or "remote_probe_failed"
            },
        )
    await adapter.cleanup(job)


async def record_deferral(sessions, identifier, exc):
    waiting = {
        "reason": exc.reason,
        "resource_id": str(exc.resource_id) if exc.resource_id else None,
        "task_id": getattr(exc, "task_id", None),
    }
    async with sessions() as session, session.begin():
        job = await session.get_one(PlanningJob, identifier, with_for_update=True)
        result = job.result or {}
        if job.state in {"pending", "running"} and result.get("preflight_wait") != waiting:
            job.result = {**result, "preflight_wait": waiting}
            job.updated_at = func.now()


async def run_candidate(lock_engine, sessions, settings, identifier):
    # Dedicated lock connections never consume connections used to persist job progress.
    async with lock_engine.connect() as connection:
        try:
            owned = await connection.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"),
                {"key": "planning:" + str(identifier)},
            )
            await connection.commit()
            if not owned:
                return False
            try:
                await execute_job(sessions, settings, identifier, lock_connection=connection)
            except PreflightDeferred as exc:
                await record_deferral(sessions, identifier, exc)
                return False
            except Exception as exc:  # noqa: BLE001 -- isolate a single job failure
                # Trace locations are diagnostic; third party exception messages can contain secrets.
                logging.getLogger(__name__).error(
                    "Planning job failed job=%s exception_type=%s frames=%s",
                    identifier,
                    type(exc).__name__,
                    [
                        (f.filename.rsplit("/", 1)[-1], f.lineno, f.name)
                        for f in traceback.extract_tb(exc.__traceback__)
                    ],
                )
                async with sessions() as session:
                    failed = await session.get_one(PlanningJob, identifier)
                    if failed.kind == "preflight":
                        owned_task = await session.scalar(
                            select(PreflightSlot.task_id)
                            .where(PreflightSlot.job_id == identifier, PreflightSlot.occupied)
                            .limit(1)
                        )
                        if owned_task is not None:
                            item = next(
                                t for t in failed.payload["tasks"] if t["task_id"] == owned_task
                            )
                            retry = PreflightDeferred(
                                "cleanup_pending", item["assigned_resource_id"]
                            )
                            retry.task_id = owned_task
                            await record_deferral(sessions, identifier, retry)
                            return False
                    uncertain = (
                        failed.kind in {"probe", "plan"}
                        and failed.state == "running"
                        and not isinstance(exc, ProbePreflightBlocked)
                    )
                await set_job(
                    sessions,
                    identifier,
                    state="unresolved" if uncertain else "failed",
                    result={
                        "reason": str(exc)
                        if isinstance(exc, ProbePreflightBlocked)
                        else "操作失败，请检查执行资源与工具版本；未确认提交结果前不会自动重试",
                        "error_code": "probe_preflight_blocked"
                        if isinstance(exc, ProbePreflightBlocked)
                        else "planning_operation_failed",
                        "exception_type": type(exc).__name__,
                    },
                )
            return True
        finally:
            # Releases both this job lock and the legacy serial-preflight lock, when held.
            try:
                await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                await connection.commit()
            except BaseException:
                await connection.invalidate()
                raise


def candidates(kinds, probe_ids, cutoff):
    eligible = PlanningJob.state.in_(["pending", "running"]) | (
        (PlanningJob.state == "unresolved") & PlanningJob.cancel_requested.is_(True)
    )
    query = select(PlanningJob.created_at, PlanningJob.id).where(
        PlanningJob.kind.in_(kinds), eligible
    )
    if probe_ids or cutoff:
        query = query.where(
            (PlanningJob.kind != "probe")
            | PlanningJob.id.in_(probe_ids)
            | (PlanningJob.created_at >= cutoff if cutoff else False)
        )
    return query.order_by(PlanningJob.created_at, PlanningJob.id)


async def consume(sessions, query, run, limit, idle_seconds, *, refill=True):
    active = {}
    cursor = None
    next_scan = 0
    clock = asyncio.get_running_loop().time
    try:
        while True:
            capacity = limit - len(active)
            if capacity and clock() >= next_scan:
                page = query
                if cursor:
                    page = page.where(tuple_(PlanningJob.created_at, PlanningJob.id) > cursor)
                if active:
                    page = page.where(PlanningJob.id.not_in(active.values()))
                async with sessions() as session:
                    rows = (await session.execute(page.limit(capacity))).all()
                for created_at, identifier in rows:
                    cursor = (created_at, identifier)
                    active[asyncio.create_task(run(identifier))] = identifier
                if len(rows) < capacity:
                    cursor = None
                    next_scan = clock() + idle_seconds
            if not active:
                await asyncio.sleep(max(0, next_scan - clock()))
                continue
            done, _ = await asyncio.wait(
                active, timeout=idle_seconds, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                del active[task]
                if task.result() and refill:
                    # Completion can release a slot needed by a job already visited this pass.
                    next_scan = 0
    finally:
        # Graceful shutdown stops claiming before letting owned remote operations finish.
        if active:
            await asyncio.gather(*active, return_exceptions=True)


async def heartbeat(sessions, worker_id):
    while True:
        async with sessions() as session, session.begin():
            now = func.now()
            await session.execute(
                delete(PreflightWorkerHeartbeat).where(
                    PreflightWorkerHeartbeat.last_seen_at < now - timedelta(days=1)
                )
            )
            stmt = insert(PreflightWorkerHeartbeat).values(worker_id=worker_id, last_seen_at=now)
            await session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[PreflightWorkerHeartbeat.worker_id], set_={"last_seen_at": now}
                )
            )
        await asyncio.sleep(5)


async def serve_queues(engine, sessions, settings, kinds, probe_ids, cutoff):
    # Up to four active preflights plus the ordinary serial plan/probe consumer.
    # Each job holds a PostgreSQL session lock independently of its work transactions.
    lock_engine, _ = create_database(settings)
    run = partial(run_candidate, lock_engine, sessions, settings)
    consumer = None
    if "probe" in kinds:
        from autoeval.planning.probe_dispatch import consumer_key

        consumer = await engine.connect()
        for key in (
            [consumer_key(v) for v in probe_ids] if probe_ids and not cutoff else [consumer_key()]
        ):
            await consumer.execute(
                text("SELECT pg_advisory_lock_shared(hashtext(:key))"), {"key": key}
            )
        if cutoff:
            await consumer.execute(
                text("SELECT pg_advisory_lock_shared(1095062608, :cutoff)"),
                {"cutoff": int(cutoff.timestamp())},
            )
        await consumer.commit()
    try:
        async with asyncio.TaskGroup() as group:
            if "preflight" in kinds:
                group.create_task(heartbeat(sessions, str(uuid.uuid4())))
                group.create_task(consume(sessions, candidates(["preflight"], [], None), run, 4, 1))
            ordinary = [kind for kind in kinds if kind != "preflight"]
            if ordinary:
                group.create_task(
                    consume(
                        sessions,
                        candidates(ordinary, probe_ids, cutoff),
                        run,
                        1,
                        settings.poll_seconds,
                        refill=False,
                    )
                )
    finally:
        if consumer is not None:
            await consumer.close()
        await lock_engine.dispose()


async def serve():
    settings = get_settings()
    engine, sessions = create_database(settings)
    # 与 API 一致：启动时叠加管理员保存的平台配置（预算开关、Langfuse 链接等）
    await load_config_overlay(sessions, settings)
    probe_ids = [
        uuid.UUID(v.strip())
        for v in os.environ.get("AE_PLANNING_PROBE_JOB_IDS", "").split(",")
        if v.strip()
    ]
    kinds = os.environ.get("AE_PLANNING_JOB_KINDS", "preflight,plan").split(",")
    cutoff_value = os.environ.get("AE_PLANNING_PROBE_ACCEPT_AFTER")
    cutoff = datetime.fromisoformat(cutoff_value) if cutoff_value else None
    if cutoff is not None and cutoff.tzinfo is None:
        raise ValueError("Probe cutoff must include timezone")
    try:
        await serve_queues(engine, sessions, settings, kinds, probe_ids, cutoff)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(serve())
