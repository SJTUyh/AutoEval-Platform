"""Recover an original DeepSWE collection from the registered read-only host output tree."""

import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from autoeval.billing.transport import budget_ignored, execution_route
from autoeval.catalog.datasets import canonical_manifest
from autoeval.evaluation.models import DatasetExecution, DatasetExecutionEnvironment
from autoeval.infrastructure.secrets import FileSecretStore
from autoeval.planning.output_mount import job_output_path
from autoeval.reporting.models import UnifiedCollection
from autoeval.reporting.result_identity import normalize_result_identities
from autoeval.reporting.unified_outputs import archive_output
from autoeval.resources.models import TargetBinding
from autoeval.resources.target_versions import frozen_version_id
from autoeval_runtime.planning_runtime import attach_harbor_evidence, read_unified_result


def read_owned_result(path, run_id, child_id, secrets):
    root = Path(path)
    receipt = root.parent / f".{child_id}.owner"
    if (
        path != job_output_path(run_id, child_id)
        or root.resolve(strict=True) != root
        or receipt.is_symlink()
        or not receipt.is_file()
        or receipt.stat().st_size != len(f"{run_id}/{child_id}")
        or receipt.read_bytes() != f"{run_id}/{child_id}".encode()
    ):
        raise ValueError("Persisted output ownership mismatch")
    result, size = read_unified_result(root, secrets[0])
    if result.get("subcommand") != "harbor_agent":
        raise ValueError("Expected original Harbor result")
    attach_harbor_evidence(
        root, result, max(0, 12 * 1024 * 1024 - size), secrets[0], include_trajectories=False
    )
    if any(key and key in json.dumps(result, ensure_ascii=False) for key in secrets):
        raise ValueError("Protected value in original result")
    return result


async def collect_mounted_result(session, settings, run_id, frozen, task):
    from autoeval.reporting.task_reports import scored_summary

    child = await session.scalar(
        select(DatasetExecution).where(
            DatasetExecution.run_id == run_id, DatasetExecution.task_id == task["task_id"]
        )
    )
    if (
        task["dataset"] != "DeepSWE"
        or child is None
        or child.state != "cancelled"
        or (child.summary or {}).get("reason") != "recorded_container_missing"
    ):
        raise ValueError("Expected cancelled DeepSWE child with a missing recorded container")
    env = await session.get(DatasetExecutionEnvironment, child.id)
    if not env or env.host_output_path != job_output_path(run_id, child.id):
        raise ValueError("No matching persisted output path registered")
    inputs = frozen["inputs"]
    target_id = inputs["target_id"]
    target = await session.get_one(TargetBinding, frozen_version_id(inputs))
    model_key = FileSecretStore(settings.secret_store_path).model_key(target.credential_ref)
    route = execution_route(
        settings, run_id, target_id, task["dataset"], ignore_budget=budget_ignored(frozen)
    )
    result = await asyncio.to_thread(
        read_owned_result,
        env.host_output_path,
        run_id,
        child.id,
        [model_key, route["api_key"] if route else None],
    )
    raw = canonical_manifest(
        normalize_result_identities(
            result, task["dataset"], task["compilation"]["config"], task["samples"]
        )
    )
    summary = scored_summary(raw, task)
    if summary["accuracy"] is None or summary["missing_samples"] or summary["validity"] == "failed":
        raise ValueError("Unable to verify score against the frozen manifest")
    await archive_output(
        None,
        settings,
        run_id,
        task["task_id"],
        raw,
        {task["dataset"]: [sample["sample_id"] for sample in task["samples"]]},
        task["dataset"],
        existing_session=session,
        adaptor_revision=task["compilation"]["adaptor_revision"],
    )
    await session.flush()
    row = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id, UnifiedCollection.collection_key == task["task_id"]
        )
    )
    return child, {
        "kind": "original",
        "id": str(row.id),
        "object_key": row.object_key,
        "sha256": row.sha256,
    }
