"""Bind native observations and evidence to the frozen dataset execution."""

import asyncio
import hashlib
import re

from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, read_manifest, write_manifest
from autoeval.catalog.standard_inputs import digest
from autoeval.evaluation.output_downloads import collect_file, save_file
from autoeval.evaluation.task_monitor import MonitorBinding, save_observation
from autoeval.reporting.models import UnifiedArtifact
from autoeval_runtime.debug_files import LIMIT, OUTPUT_ROOTS, binary_preview, permitted
from autoeval_runtime.native_predictions import selected


def case_contract(task):
    aliases = {"GPQA": "GPQA_diamond", "MMMU-Pro": "mmmu_pro"}
    if task["dataset"] not in aliases:
        return None
    params = task["compilation"]["config"]["params"]
    abbr = params["abbr"]
    dataset = params.get("dataset_abbr") or aliases[task["dataset"]]
    if any(
        not isinstance(x, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", x)
        for x in (abbr, dataset)
    ):
        raise ValueError("Invalid native dataset/model abbreviation")
    cases = {str(s["tool_case_id"]): s["sample_id"] for s in task["samples"]}
    if len(cases) != len(task["samples"]):
        raise ValueError("Duplicate frozen tool sample identity")
    return {
        "model_abbr": abbr,
        "dataset_abbr": dataset,
        "case_ids": list(cases),
        "sample_ids": cases,
        "dataset": task["dataset"],
        **(
            {"slice_index_to_tool_id": {str(i): tool_id for i, tool_id in enumerate(cases)}}
            if params.get("dataset_test_range") and next(iter(cases), "0") != "0"
            else {}
        ),
    }


def harbor_dispatch_contract(task):
    if task["dataset"] not in {"DeepSWE", "AutomationBench"}:
        return None
    namespace = {"DeepSWE": "datacurve/", "AutomationBench": "automationbench/"}[task["dataset"]]
    cases = {sample["tool_case_id"]: sample["sample_id"] for sample in task["samples"]}
    names = {**{tool_id: tool_id for tool_id in cases}}
    for tool_id in cases:
        if not tool_id.startswith(namespace):
            names.setdefault(namespace + tool_id, tool_id)
    return {
        "dataset": task["dataset"],
        "case_ids": list(cases),
        "sample_ids": cases,
        "aliases": names,
    }


async def publish(sessions, settings, run_id, child, progress):
    if not progress or progress.get("source") not in {
        "aisbench_native_predictions",
        "harbor_result_files",
        "aisbench_performance",
    }:
        return progress
    child_id = child.id
    if progress.get("job_id") != str(child_id):
        raise ValueError("Progress belongs to another dataset execution")
    async with sessions() as session:
        binding = await session.scalar(
            select(MonitorBinding).where(
                MonitorBinding.run_id == run_id,
                MonitorBinding.identity["child_id"].astext == str(child_id),
            )
        )
    if binding is None:
        raise ValueError("Dataset monitor binding missing")
    if (
        binding.latest
        and binding.latest.get("source") == "aisbench_native_predictions"
        and isinstance(progress.get("finish_count"), int)
        and progress["finish_count"] < (binding.latest.get("finish_count") or 0)
    ):
        raise ValueError("Native prediction count regressed; retain last observation")
    final = progress.get("snapshot_kind") == "final"
    source = progress["source"]
    if source == "aisbench_performance":
        description = {
            "collecting": "原生性能工具已退出，正在回收产物",
            "native_summary": "AISBench 已写出原生性能摘要",
            "replay_plan_ready": "AgentX 已写出轨迹回放计划",
        }.get(progress.get("stage"), "原生性能工具运行中")
    elif source == "harbor_result_files":
        # Older remote specs may lack the Harbor dispatch contract.
        if progress.get("total_count") is None:
            progress = {**progress, "total_count": len(child.payload["samples"])}
        description = "Harbor 已写出终态 trial；评分结果独立归档"
    else:
        description = "已完成原生预测记录；评分结果独立归档"
    task = {
        "task_name": str(child_id),
        "status": ("failed" if progress.get("tool_exit_code") else "completed")
        if final
        else "running",
        "process_id": progress.get("process_id"),
        "start_time": progress.get("start_time"),
        "finish_count": progress.get("finish_count"),
        "total_count": progress.get("total_count")
        if progress.get("total_count") is not None
        else (binding.latest or {}).get("total_count"),
        "progress_description": description,
        "online_badcase": progress.get("online_badcase"),
    }
    if source == "harbor_result_files" and isinstance(progress.get("finished_case_ids"), list):
        contract = harbor_dispatch_contract(child.payload)
        aliases = contract["aliases"] if contract else {}
        finished = {
            aliases.get(item, item)
            for item in progress["finished_case_ids"]
            if isinstance(item, str)
        }
        task["finished_sample_ids"] = [
            sample["sample_id"]
            for sample in child.payload["samples"]
            if sample.get("tool_case_id") in finished
        ]
    accepted = await save_observation(
        sessions,
        settings,
        binding.id,
        task,
        source,
        progress["observed_at"],
        kind="final" if final else "live",
    )
    if source == "harbor_result_files":
        # The binding may have retained a newer scan or a terminal snapshot.
        return {"job_id": str(child_id), **accepted}
    return progress


def terminal_prediction_failures(task, result):
    contract = case_contract(task)
    if task["attempts"] != 1 or contract is None or result.get("case_contract") != contract:
        return None
    cases = [
        {
            "case_id": contract["sample_ids"][tool_id],
            "attempt": 1,
            "status": "failed",
            "score": None,
            "native_prediction_sha256": file["sha256"],
        }
        for tool_id, (row, file) in selected(result["native_files"], contract).items()
        if row["success"] is False and isinstance(row.get("uuid"), str) and row["uuid"]
    ]
    if not cases:
        return None
    return {
        "schema_version": 1,
        "tool": "ais_bench",
        "subcommand": "llm_accuracy",
        "case_count": len(cases),
        "cases": cases,
        "score_source": "aisbench_native_prediction_failure",
    }


class OutputArchiveError(ValueError):
    """A safe diagnostic for terminal output collection."""


async def archive_output_previews(settings, adapter, run_id, child_id, entries, secrets):
    """Store overflow previews individually so the executor result stays bounded."""
    from autoeval.planning.debug_storage import browse_store, read_store

    binary = settings.environment in {"development", "test"}
    root = None
    saved = []
    for item in entries:
        if any(secret and secret in item["path"] for secret in secrets):
            continue
        entry = dict(item)
        if "content" in entry:
            for secret in secrets:
                if secret:
                    entry["content"] = entry["content"].replace(secret, "[REDACTED]")
        saved.append(entry)
        full = entry["size"] > LIMIT and entry.get("state") != "protected"
        if not full and entry.get("state") != "separate" and not (binary and entry.get("state") == "binary"):
            continue
        parts = entry["path"].split("/")
        if len(parts) < 2 or parts[0] not in OUTPUT_ROOTS or not all(permitted(p) for p in parts):
            entry["state"] = "protected"
            continue
        query = {
            "job": str(child_id), "path": entry["path"], "view": "preview", "binary_preview": binary
        }
        binding = getattr(adapter, "debug_storage", None)
        if not binding and root is None:
            root = await adapter.job_root(str(child_id))

        async def read(extra, query=query, binding=binding, root=root):
            payload = {**query, **extra}
            if binding:
                return await asyncio.to_thread(browse_store, adapter, binding, payload)
            if mount := getattr(adapter, "host_output_path", None):
                payload["output_mount"] = mount
            return await asyncio.to_thread(read_store, adapter, payload, owned_root=root)

        if full:
            file = await collect_file(read, binary, secrets)
            entry.pop("content", None)
            entry.pop("end", None)
            if file["state"] in {"binary", "protected", "forbidden"}:
                entry["state"] = "protected" if file["state"] == "forbidden" else file["state"]
                continue
            if file["state"] == "wrong_storage":
                raise OutputArchiveError("无法验证输出预览的来源")
            if file["state"] != "file":
                entry["state"] = "unavailable"
                entry["preview_error"] = str(file["state"])
                continue
            with file["stream"] as stream:
                head = stream.read(LIMIT)
                if file["binary"]:
                    preview = binary_preview(head, 0, len(head), file["size"], binary)
                else:
                    text = head.decode("utf8", errors="ignore")
                    preview = {
                        "state": "text", "content": text, "start": 0,
                        "end": len(text.encode()), "size": file["size"],
                    }
                stream.seek(0)
                entry.update(await asyncio.to_thread(save_file, settings, run_id, child_id, file))
        else:
            preview = await read({})
        if preview["state"] == "wrong_storage":
            raise OutputArchiveError("无法验证输出预览的来源")
        if preview["state"] in {"unavailable", "unverified"}:
            entry["state"] = "unavailable"
            entry["preview_error"] = preview["state"]
            continue
        if preview["state"] != "text":
            entry["state"] = "protected" if preview["state"] == "forbidden" else preview["state"]
            continue
        if preview.get("format") == "hex":
            decoded = bytes.fromhex(preview["content"])
            if any(secret and secret.encode() in decoded for secret in secrets):
                entry["state"] = "protected"
                continue
        else:
            for secret in secrets:
                if secret:
                    preview["content"] = preview["content"].replace(secret, "[REDACTED]")
        raw = canonical_manifest(preview)
        sha = hashlib.sha256(raw).hexdigest()
        key = f"job-outputs/{run_id}/{child_id}/previews/{sha}.json"
        await asyncio.to_thread(write_manifest, settings, key, raw)
        entry.update(state="stored", preview_sha256=sha, format=preview.get("format"))
    return saved


async def archive_native(
    sessions, settings, run_id, child, result, secret, *, adapter=None, model_secret=None
):
    if outputs := result.get("job_outputs"):
        outputs = await archive_output_previews(
            settings, adapter, run_id, child.id, outputs, (secret, model_secret)
        )
        await archive_native_bundle(
            sessions, settings, run_id, child.id, "job-outputs", {"files": outputs}, secret
        )
    if details := result.get("harbor_details"):
        if child.payload["compilation"]["config"]["subcommand"] != "harbor_agent":
            raise ValueError("Unexpected Harbor details")
        await archive_native_bundle(
            sessions, settings, run_id, child.id, "harbor-details", {"files": details}, secret
        )
    trials = result.get("harbor_native_trials")
    if trials:
        if child.payload["compilation"]["config"]["subcommand"] != "harbor_agent":
            raise ValueError("Harbor trial evidence belongs to a different tool")
        await archive_native_bundle(
            sessions, settings, run_id, child.id, "planning-harbor", {"trials": trials}, secret
        )
    contract = case_contract(child.payload)
    files = result.get("native_files")
    if not files:
        return  # Old runtimes have no native attachment; never fabricate content.
    if result.get("case_contract") != contract:
        raise ValueError("Native evidence contract differs from frozen selection")
    selected(files, contract)  # Verify hashes and reject conflicting records.
    await archive_native_bundle(
        sessions,
        settings,
        run_id,
        child.id,
        "planning-native",
        {"contract": contract, "files": files},
        secret,
    )


async def archive_native_bundle(sessions, settings, run_id, child_id, kind, payload, secret):
    bundle = {
        "run_id": str(run_id),
        "child_id": str(child_id),
        **payload,
    }
    raw = canonical_manifest(bundle)
    if secret and secret.encode() in raw:
        raise ValueError("Credential found in native evidence")
    sha = digest(bundle)
    prefix = {
        "job-outputs": "job-outputs",
        "harbor-details": "harbor-details",
        "planning-native": "native-predictions",
        "planning-harbor": "native-harbor-trials",
        "planning-dispatch": "sample-dispatch",
    }[kind]
    key = f"{prefix}/{run_id}/{child_id}/{sha}.json"
    async with sessions() as session, session.begin():
        collection = f"{kind}:{child_id}"
        old = await session.scalar(
            select(UnifiedArtifact).where(
                UnifiedArtifact.run_id == run_id, UnifiedArtifact.collection_key == collection
            )
        )
        if old:
            if old.sha256 != sha:
                raise ValueError("Native archive conflicts with existing evidence")
            await asyncio.to_thread(read_manifest, settings, old)
            return
        await asyncio.to_thread(write_manifest, settings, key, raw)
        row = UnifiedArtifact(
            run_id=run_id,
            collection_key=collection,
            object_key=key,
            sha256=sha,
            manifest={"contract": payload.get("contract"), "child_id": str(child_id)},
        )
        await asyncio.to_thread(read_manifest, settings, row)
        session.add(row)


async def archive_dispatch(sessions, settings, run_id, child, dispatch):
    contract = case_contract(child.payload) or harbor_dispatch_contract(child.payload)
    if contract is None or dispatch.get("case_contract") != contract:
        raise ValueError("Dispatch journal differs from frozen selection")
    dispatched = dispatch["dispatched"]
    if (
        not isinstance(dispatched, list)
        or any(not isinstance(value, str) for value in dispatched)
        or len(dispatched) != len(set(dispatched))
        or not set(dispatched) <= set(contract["case_ids"])
    ):
        raise ValueError("Invalid dispatch journal sample IDs")
    await archive_native_bundle(
        sessions, settings, run_id, child.id, "planning-dispatch", dispatch, None
    )
    return [
        contract["sample_ids"][tool_id]
        for tool_id in contract["case_ids"]
        if tool_id not in dispatched
    ]


async def publish_lifecycle(sessions, settings, run_id, child, state, *, final=False):
    """Always observe the owned remote job; never invent native sample progress or PID."""
    from datetime import UTC, datetime

    async with sessions() as session:
        binding = await session.scalar(
            select(MonitorBinding).where(
                MonitorBinding.run_id == run_id,
                MonitorBinding.identity["child_id"].astext == str(child.id),
            )
        )
    if binding is None:
        return  # Historical runs are not assigned fabricated monitor bindings.
    if not final and binding.latest and binding.latest.get("source") != "executor_lifecycle":
        return  # Keep a more precise native observation instead of replacing it.
    latest = binding.latest or {}
    native = latest.get("source") in {"aisbench_native_predictions", "harbor_result_files", "aisbench_performance"}
    task = {
        "task_name": str(child.id),
        "status": state,
        "total_count": None if child.payload.get("dataset") in {"Synthetic", "AgentX"} else len(child.payload["samples"]),
        "finish_count": latest.get("finish_count") if native else None,
        "process_id": latest.get("process_id") if native else None,
        "start_time": latest.get("tool_start_time") if native else None,
        "progress_description": "远程作业状态；原生样本计数未返回"
        if not native
        else latest.get("progress_description"),
    }
    await save_observation(
        sessions,
        settings,
        binding.id,
        task,
        latest["source"] if native else "executor_lifecycle",
        datetime.now(UTC).isoformat(),
        kind="final" if final else "live",
    )
    # Return the native observation with its own timestamp and snapshot kind.
    # The lifecycle event above can repeat a count collected before the job stopped.
    done = latest.get("finish_count")
    if final and native and type(done) is int and 0 <= done <= len(child.payload["samples"]):
        return {
            key: latest.get(key)
            for key in ("source", "observed_at", "snapshot_kind", "finish_count", "total_count")
        }
