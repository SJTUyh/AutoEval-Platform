import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from autoeval.evaluation.archived_executor_files import archive_directory, archived_files
from autoeval.evaluation.models import DatasetExecution, ExecutionShard


@pytest.mark.parametrize("model", [DatasetExecution, ExecutionShard])
async def test_browse_only_verified_native_outputs_for_the_selected_job(monkeypatch, model):
    run = uuid4()
    job = model(
        id=uuid4(),
        task_id="deepswe",
        payload={"compilation": {"config": {"subcommand": "harbor_agent"}}},
    )
    collection = SimpleNamespace(created_at=datetime.now(UTC))
    session = AsyncMock()
    session.scalar.return_value = collection
    session.scalars.return_value = []
    files = {
        "agent/trajectory.json": '{"api_key": "private-test"}',
        "result.json": "{}",
        "../../config.json": "private-test",
    }
    payload = {"cases": [{"harbor_artifact": {"trial_name": "trial1", "files": files}}]}

    def read(settings, reference):
        assert reference is collection
        return payload

    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.read_manifest", read)
    listing = await archived_files(session, None, run, job, "", 0)
    assert listing["archived"]
    assert [e["name"] for e in listing["entries"]] == [
        "trial1/agent/trajectory.json",
        "trial1/result.json",
    ]
    query = session.scalar.await_args.args[0].compile().params.values()
    assert run in query
    assert (job.task_id if model is DatasetExecution else f"round-shard:{job.id}") in query
    root = await archived_files(session, None, run, job, "", 0, directory=True)
    assert [(e["name"], e["directory"]) for e in root["entries"]] == [("trial1", True)]
    children = await archived_files(session, None, run, job, "trial1", 0, directory=True)
    assert [(e["name"], e["directory"]) for e in children["entries"]] == [
        ("agent", True),
        ("result.json", False),
    ]
    preview = await archived_files(session, None, run, job, "trial1/agent/trajectory.json", 0)
    assert preview["state"] == "text" and "private-test" not in preview["content"]
    missing = await archived_files(session, None, run, job, "../../config.json", 0)
    assert missing["state"] == "missing_file"
    assert await archived_files(session, None, run, job, "", 100) == {
        "state": "directory",
        "archived": True,
        "entries": [],
        "more": False,
    }

    def damaged(settings, reference):
        raise ValueError("Manifest integrity mismatch")

    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.read_manifest", damaged)
    assert await archived_files(session, None, run, job, "", 0) == {"state": "unavailable"}


def test_archive_directory_paginates_immediate_children():
    files = {f"trial/agent/{i:03}.json": ("测", 10) for i in range(101)}
    files["trial-other/agent/extra.json"] = ("{}", 11)
    first = archive_directory(files, "trial/agent", 0)
    assert len(first["entries"]) == 100 and first["more"]
    last = archive_directory(files, "trial/agent", 100)
    assert not last["more"]
    assert last["entries"] == [{"name": "100.json", "size": 3, "directory": False, "mtime": 10}]
    assert archive_directory(files, "trial/../trial-other", 0) == {"state": "missing_file"}


async def test_harbor_details_include_protected_metadata_and_nested_text(monkeypatch):
    run = uuid4()
    job = DatasetExecution(id=uuid4(), task_id="harbor", payload={})
    row = SimpleNamespace(collection_key=f"harbor-details:{job.id}", created_at=datetime.now(UTC))
    session = AsyncMock()
    session.scalar.return_value = None
    session.scalars.return_value = [row]
    bundle = {
        "run_id": str(run),
        "child_id": str(job.id),
        "files": [
            {"path": "details/config.js", "size": 9, "content": "workers=2"},
            {"path": "details/config.json", "size": 23},
            {"path": "details/trial/log.txt", "size": 2, "content": "ok"},
        ],
    }
    monkeypatch.setattr(
        "autoeval.evaluation.archived_executor_files.read_manifest", lambda *_: bundle
    )
    listing = await archived_files(session, None, run, job, "", 0)
    assert [item["name"] for item in listing["entries"]] == [
        "details/config.js",
        "details/config.json",
        "details/trial/log.txt",
    ]
    assert not any(entry["metadata_only"] for entry in listing["entries"])
    assert (await archived_files(session, None, run, job, "details/config.js", 0))[
        "content"
    ] == "workers=2"
    assert await archived_files(session, None, run, job, "details/config.json", 0) == {
        "state": "not_archived",
        "live_path": "output/details/config.json",
    }
    assert (await archived_files(session, None, run, job, "details/trial/log.txt", 0))[
        "content"
    ] == "ok"


@pytest.mark.skipif(not hasattr(os, "fwalk"), reason="POSIX executor filesystem")
def test_collect_job_outputs(tmp_path):
    from autoeval_runtime.planning_runtime import job_outputs

    details = tmp_path / "output" / "nested" / "details"
    trial = details / "trial"
    trial.mkdir(parents=True)
    (details / "config.js").write_text("private-test")
    (trial / "agent.txt").write_text("private-test")
    (trial / "binary").write_bytes(bytes([0]))
    (trial / "link").symlink_to(details / "config.js")
    (tmp_path / "outside.txt").write_text("outside")
    (tmp_path / "outputs").mkdir()
    (tmp_path / "outputs" / "config.json").write_text('{"workers": 2, "password": "hidden"}')
    (tmp_path / "outputs" / "large.txt").write_bytes(b"x" * 65533 + b"private-test")
    (trial / ".env").write_text("very-sensitive")
    rows = {r["path"]: r for r in job_outputs(tmp_path, "private-test")}
    assert "outside.txt" not in rows
    assert rows["output/nested/details/config.js"]["content"] == "[REDACTED]"
    assert rows["output/nested/details/trial/binary"]["state"] == "binary"
    assert rows["output/nested/details/trial/link"]["state"] == "protected"
    assert rows["output/nested/details/trial/.env"]["state"] == "protected"
    assert rows["outputs/config.json"]["content"] == '{"workers": 2, "password": "[REDACTED]"}'
    assert rows["outputs/large.txt"]["content"].endswith("[REDACTED]")
    assert rows["outputs/large.txt"]["end"] == 65536


async def test_archived_log_verifies_job_checksum_and_strips_terminal_codes(monkeypatch):
    import hashlib

    from autoeval.evaluation.archived_executor_files import archived_job_log

    session = AsyncMock()
    job = DatasetExecution(id=uuid4())
    run = uuid4()
    content = "start" * 16000 + chr(27) + "[31m结束" + chr(27) + "[0m"
    file = {
        "path": "job.log",
        "content": content,
        "sha256": hashlib.sha256(content.encode()).hexdigest(),
    }
    bundle = {"run_id": str(run), "child_id": str(job.id), "files": [file]}
    monkeypatch.setattr(
        "autoeval.evaluation.archived_executor_files.read_manifest", lambda *_: bundle
    )
    stamp = datetime.now(UTC)
    session.scalar.return_value = SimpleNamespace(created_at=stamp)
    result = await archived_job_log(session, None, run, job)
    assert result["archived_at"] == stamp.isoformat()
    assert result["source"] == "archive" and result["start"] > 0
    assert result["content"].endswith("结束") and chr(27) not in result["content"]
    bundle["child_id"] = str(uuid4())
    assert (await archived_job_log(session, None, run, job))["state"] == "unavailable"


async def test_separate_output_previews_are_job_scoped_and_binary_is_development_only(monkeypatch):
    import hashlib
    import json
    from unittest.mock import Mock

    from autoeval.planning.planning_observations import archive_output_previews

    run = uuid4()
    job = DatasetExecution(id=uuid4(), task_id="sample", payload={})
    settings = SimpleNamespace(environment="development")
    adapter = SimpleNamespace(debug_storage={"store": "fixture"})
    items = [
        {"path": "outputs/config.json", "size": 2, "state": "separate"},
        {"path": "output/data.bin", "size": 1, "state": "binary"},
    ]
    source = Mock(
        side_effect=[
            {"state": "text", "content": "{}", "start": 0, "end": 2, "size": 2},
            {"state": "text", "content": "ff", "format": "hex", "start": 0, "end": 1, "size": 1},
        ]
    )
    monkeypatch.setattr("autoeval.planning.debug_storage.browse_store", source)
    stored = {}
    monkeypatch.setattr(
        "autoeval.planning.planning_observations.write_manifest",
        lambda _, key, raw: stored.update({key: raw}),
    )
    saved = await archive_output_previews(settings, adapter, run, job.id, items, ())
    assert len(stored) == 2
    row = SimpleNamespace(collection_key=f"job-outputs:{job.id}", created_at=datetime.now(UTC))
    session = AsyncMock()
    session.scalar.return_value = None
    session.scalars.return_value = [row]

    def read(_, ref):
        if ref is row:
            return {"run_id": str(run), "child_id": str(job.id), "files": saved}
        assert ref.object_key.startswith(f"job-outputs/{run}/{job.id}/previews/")
        raw = stored[ref.object_key]
        assert hashlib.sha256(raw).hexdigest() == ref.sha256
        return json.loads(raw)

    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.read_manifest", read)
    for item, content in zip(items, ["{}", "ff"], strict=True):
        result = await archived_files(session, settings, run, job, item["path"], 0)
        assert result["archived"] and result["content"] == content
    settings.environment = "production"
    result = await archived_files(session, settings, run, job, "output/data.bin", 0)
    assert result == {"state": "binary", "size": 1}


async def test_performance_preview_reads_only_selected_verified_job(monkeypatch):
    import hashlib
    import io
    from unittest.mock import MagicMock

    from botocore.response import StreamingBody

    run = uuid4()
    job = DatasetExecution(id=uuid4(), task_id="perf", payload={}, finished_at=datetime.now(UTC))
    raw = b"speed,token\n1,secret=fixture\n"
    sha = hashlib.sha256(raw).hexdigest()
    ref = {
        "object_key": f"performance/{run}/{job.id}/{sha}",
        "sha256": sha,
        "path": "performances/synthetic.csv",
        "size": len(raw),
    }
    job.summary = {"performance": {"files": [ref]}}
    session = AsyncMock()
    session.scalar.return_value = None
    session.scalars.return_value = []
    client = MagicMock()
    client.get_object.side_effect = lambda **_: {"Body": StreamingBody(io.BytesIO(raw), len(raw))}
    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.storage", lambda *_: client)
    settings = SimpleNamespace(s3_bucket="fixture")
    listing = await archived_files(session, settings, run, job, "", 0)
    path = listing["entries"][0]["name"]
    preview = await archived_files(session, settings, run, job, path, 0)
    assert "fixture" not in preview["content"] and "[REDACTED]" in preview["content"]
    ref["size"] += 1
    assert (await archived_files(session, settings, run, job, path, 0))["state"] == "unavailable"
