"""Offline native-evidence recovery. No executor or paid client is invoked.

Run in the API environment with a protected JSON mapping trial -> native file text:
python -m autoeval.reporting.recover_results RUN_UUID NATIVE_JSON --reason TEXT

Republish an existing AISBench native summary without new execution or model calls:
python -m autoeval.reporting.recover_results RUN_UUID --republish-native-summary --expected-report-sha256 SHA256 --reason TEXT
"""

import argparse
import asyncio
import json
import uuid
from pathlib import Path

from sqlalchemy import select

from autoeval.catalog.datasets import canonical_manifest, read_manifest
from autoeval.infrastructure.config import get_settings
from autoeval.infrastructure.db import create_database
from autoeval.infrastructure.models import RunSnapshot
from autoeval.planning.models import PlanningArtifact
from autoeval.reporting.task_reports import (
    archive_revision,
    publish_task_report,
    republish_native_summary,
    restore_native_scores,
)


async def recover(args):
    settings = get_settings()
    engine, sessions = create_database(settings)
    try:
        async with sessions() as session, session.begin():
            rid = uuid.UUID(args.run_id)
            snapshot = await session.scalar(select(RunSnapshot).where(RunSnapshot.run_id == rid))
            task = next(
                t
                for t in snapshot.canonical_body["inputs"]["tasks"]
                if t["dataset"] == "AutomationBench"
            )
            artifacts = (
                await session.scalars(
                    select(PlanningArtifact).where(
                        PlanningArtifact.kind == "raw_result",
                        PlanningArtifact.payload["run_id"].astext == str(rid),
                        PlanningArtifact.payload["task_id"].astext == task["task_id"],
                    )
                )
            ).all()
            if not artifacts or len({a.sha256 for a in artifacts}) != 1:
                raise ValueError("Exactly one distinct original raw result hash required")
            original = await asyncio.to_thread(read_manifest, settings, artifacts[0])
            result, hashes = restore_native_scores(
                original["result"],
                task,
                json.loads(Path(args.native_json).read_text(encoding="utf-8")),
            )
            revision = await archive_revision(
                session,
                settings,
                rid,
                "AutomationBench",
                canonical_manifest(result),
                reason=args.reason,
                source_hashes=hashes,
            )
            revision.provenance = {
                **revision.provenance,
                "original_raw_result_sha256": artifacts[0].sha256,
                "original_artifact_ids": sorted(str(a.id) for a in artifacts),
            }
            report = await publish_task_report(session, settings, rid, revision_ids=[revision.id])
            print(
                json.dumps(
                    {
                        "revision_id": str(revision.id),
                        "report_id": str(report.id),
                        "report_sha256": report.sha256,
                        "summary": revision.summary,
                    }
                )
            )
    finally:
        await engine.dispose()


async def republish(args):
    settings = get_settings()
    engine, sessions = create_database(settings)
    try:
        async with sessions() as session, session.begin():
            previous, report = await republish_native_summary(
                session,
                settings,
                uuid.UUID(args.run_id),
                expected_report_sha256=args.expected_report_sha256,
                recover_mounted=args.recover_mounted_output,
                reason=args.reason,
            )
            print(
                json.dumps(
                    {
                        "previous_report_id": str(previous.id),
                        "previous_report_sha256": previous.sha256,
                        "report_id": str(report.id),
                        "report_sha256": report.sha256,
                        "report_version": report.version,
                        "execution_round": report.execution_round,
                        "summary": report.summary["dataset_results"][0]["summary"],
                    }
                )
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("native_json", nargs="?")
    parser.add_argument("--reason", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--republish-native-summary", action="store_true")
    mode.add_argument("--recover-mounted-output", action="store_true")
    parser.add_argument("--expected-report-sha256")
    args = parser.parse_args()
    if args.republish_native_summary or args.recover_mounted_output:
        if args.native_json is not None or not args.expected_report_sha256:
            parser.error("Native-summary republish requires only RUN_UUID and the old report SHA")
        asyncio.run(republish(args))
    else:
        if args.native_json is None or args.expected_report_sha256:
            parser.error(
                "Native evidence recovery requires NATIVE_JSON without report republish flags"
            )
        asyncio.run(recover(args))
