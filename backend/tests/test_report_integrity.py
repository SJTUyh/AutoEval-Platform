import hashlib
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from autoeval.reporting import leaderboards, report_integrity, reports


async def test_catalog_shares_one_client_and_reads_each_current_object(monkeypatch):
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run.id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "real",
        "validity": "complete",
        "summary": {"accuracy": 0},
    }
    raw = json.dumps(body).encode()
    objects = {"good": raw, "damaged": b"{}"}
    rows = [
        (SimpleNamespace(**body, object_key=key, sha256=hashlib.sha256(raw).hexdigest()), run, snapshot)
        for key in objects
    ]
    client = Mock()
    client.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(objects[Key])}
    factory = Mock(return_value=client)
    monkeypatch.setattr(reports, "storage", factory)
    settings = SimpleNamespace(s3_bucket="fixture")
    assert await reports.catalog_evidence(settings, []) == []
    factory.assert_not_called()
    assert await reports.catalog_evidence(settings, rows) == [("verified", body), ("invalid", None)]
    factory.assert_called_once_with(settings)
    assert client.get_object.call_count == len(rows)
    client.close.assert_called_once_with()


@pytest.mark.parametrize(
    "problem,expected",
    [
        (None, "verified"),
        ("missing", "missing"),
        ("network", "unavailable"),
        ("checksum", "invalid"),
        ("identity", "invalid"),
        ("summary", "invalid"),
    ],
)
async def test_report_integrity_fails_closed_without_rewriting_history(
    monkeypatch, problem, expected
):
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(sha256="a" * 64)
    report = SimpleNamespace(
        snapshot_sha256=snapshot.sha256,
        execution_origin="simulation",
        summary={"accuracy": 37},
        validity="complete",
    )
    body = {
        "schema_version": "gpqa-report.v1",
        "run_id": str(run.id),
        "snapshot_sha256": snapshot.sha256,
        "execution_origin": "simulation",
        "summary": report.summary.copy(),
        "validity": "complete",
    }

    def read(*args):
        if problem == "missing":
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        if problem == "network":
            raise EndpointConnectionError(endpoint_url="http://fixture")
        if problem == "checksum":
            raise ValueError("checksum mismatch")
        if problem == "identity":
            body["run_id"] = str(uuid.uuid4())
        if problem == "summary":
            body["summary"] = {"accuracy": 100}
        return body

    monkeypatch.setattr(report_integrity, "read_manifest", read)
    assert await report_integrity.report_evidence_status(None, report, run, snapshot) == expected
    assert report.validity == "complete" and report.summary == {"accuracy": 37}


@pytest.mark.parametrize("status", ["missing", "invalid", "unavailable"])
async def test_leaderboard_excludes_unverified_objects_even_with_complete_database_row(
    monkeypatch, status
):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [(object(), object(), object())])

    checker = AsyncMock(return_value=(status, None))
    rank = Mock(return_value=[])
    monkeypatch.setattr(leaderboards, "verified_report_body", checker)
    monkeypatch.setattr(leaderboards, "rank_leaderboard", rank)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=Session, settings=None)),
        state=SimpleNamespace(request_id="fixture"),
    )
    result = await leaderboards.leaderboard(request, dataset_key="GPQA", metric_name="accuracy")
    assert result["data"] == [] and result["excluded_unverified_reports"] == 1
    assert rank.call_args.args[0] == []


@pytest.mark.parametrize("dataset", ["MMMU-Pro", "AutomationBench"])
async def test_other_benchmark_never_relabels_gpqa_scores(dataset, monkeypatch):
    from unittest.mock import MagicMock

    report = SimpleNamespace(
        id=uuid.uuid4(),
        validity="complete",
        summary={"accuracy": 80},
        created_at=__import__("datetime").datetime.now(),
    )
    run = SimpleNamespace(id=uuid.uuid4())
    snapshot = SimpleNamespace(canonical_body={"samples": [{"sample_id": "gpqa_diamond:0"}]})
    session = AsyncMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(report, run, snapshot)]))
    manager = MagicMock()
    manager.__aenter__.return_value = session
    sessions = Mock(return_value=manager)
    monkeypatch.setattr(
        leaderboards,
        "verified_report_body",
        AsyncMock(return_value=("verified", {"schema_version": "gpqa-report.v1"})),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(sessions=sessions, settings=None)),
        state=SimpleNamespace(request_id="fixture"),
    )
    result = await leaderboards.leaderboard(request, dataset_key=dataset, metric_name="accuracy")
    assert result["data"] == []


def test_archived_dataset_labels_prefer_summary_and_support_old_snapshots():
    frozen = {"inputs": {"tasks": [{"dataset": "A"}, {"dataset": "B"}]}}
    summary = {"dataset_results": [{"dataset_key": "C"}, {"dataset_key": "D"}]}
    assert reports.archived_dataset_label(summary, frozen, "") == "C, D"
    assert reports.archived_dataset_label({}, frozen, "") == "A, B"
    assert reports.archived_dataset_label({}, {"dataset_key": "old"}, "") == "old"
    assert reports.archived_dataset_label({}, {}, "GPQA") == "GPQA"
    legacy = {"parameters": {}, "dataset_key": "GPQA", "inputs": {"tasks": [{"dataset": "GPQA"}]}}
    assert reports.archived_dataset_label({}, legacy, "GPQA-Diamond") == "GPQA-Diamond"
