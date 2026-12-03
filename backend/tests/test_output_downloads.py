import base64
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from autoeval.evaluation import output_downloads
from autoeval.evaluation.archived_executor_files import archived_files
from autoeval.evaluation.models import DatasetExecution
from autoeval.planning.planning_observations import OutputArchiveError, archive_output_previews
from autoeval_runtime.debug_files import LIMIT


def test_full_file_redacts_structured_values_across_blocks_and_preserves_tail():
    offset = output_downloads.BLOCK
    raw = (
        b"x" * (offset - 3)
        + b'\n{"api\\u005fkey": {"nested": ["hidden"]}, "ok": "fine"}'
        + b"\npassword: |\n  hidden\n  on another line\nmessage: ok\nBearer hidden\n"
        + "中文末尾".encode()
    )
    file = output_downloads.inline_file(raw, False)
    with file["stream"] as stream:
        safe = stream.read()
    assert b"hidden" not in safe and b"another line" not in safe
    assert b'"ok": "fine"' in safe and b"message: ok" in safe
    assert safe.startswith(b"x" * (offset - 3)) and safe.endswith("中文末尾".encode())
    assert len(safe) == file["size"]
    ansi = output_downloads.inline_file(b"\x1b[31mpass\x1b[0mword=quiet\nend", False)
    with ansi["stream"] as stream:
        assert stream.read() == b"password=[REDACTED]\nend"
    assert (
        output_downloads.inline_file(b"x" * LIMIT + b"-----BEGIN PRIVATE KEY-----", True)["state"]
        == "protected"
    )
    assert output_downloads.inline_file(b"text" * LIMIT + b"\x00", False)["state"] == "binary"


@pytest.mark.parametrize("storage_mode", ["shared", "isolated", "host"])
async def test_large_output_persists_after_cleanup_and_rejects_damaged_object(monkeypatch, storage_mode):
    run, child = uuid4(), uuid4()
    path = "output/trial/mini-swe-agent.txt"
    raw = (
        b"A" * (output_downloads.BLOCK - 4)
        + b"authorization: fixture-secret\n"
        + b"trace\n" * 20000
        + b"END"
    )
    expected = raw.replace(b"fixture-secret", b"[REDACTED]")
    settings = SimpleNamespace(environment="test", s3_bucket="fixture")
    objects = {}
    client = MagicMock()
    client.upload_fileobj.side_effect = lambda stream, bucket, key: objects.update(
        {key: stream.read()}
    )
    client.download_fileobj.side_effect = lambda bucket, key, stream: stream.write(objects[key])
    monkeypatch.setattr(output_downloads, "storage", lambda _: client)

    def read(adapter, binding, query):
        assert query["job"] == str(child) and query["path"] == path
        start = query["offset"]
        piece = raw[start : start + output_downloads.BLOCK]
        return {
            "state": "part",
            "version": [1],
            "size": len(raw),
            "end": start + len(piece),
            "data": base64.b64encode(piece),
        }

    monkeypatch.setattr("autoeval.planning.debug_storage.browse_store", read)
    monkeypatch.setattr(
        "autoeval.planning.planning_observations.write_manifest",
        lambda _, key, body: objects.update({key: body}),
    )
    mount = f"/data/autoeval/outputs/{run}/{child}"
    adapter = SimpleNamespace(debug_storage={"store": 1})
    if storage_mode != "shared":
        adapter = SimpleNamespace(job_root=AsyncMock(return_value="/jobs"))
        if storage_mode == "host":
            adapter.host_output_path = mount

        def isolated_read(adapter, query, *, owned_root):
            assert owned_root == "/jobs"
            assert query.get("output_mount") == (mount if storage_mode == "host" else None)
            return read(adapter, None, query)

        monkeypatch.setattr("autoeval.planning.debug_storage.read_store", isolated_read)

    items = await archive_output_previews(
        settings,
        adapter,
        run,
        child,
        [{"path": path, "content": "old preview", "size": len(raw)}],
        (),
    )
    sha = hashlib.sha256(expected).hexdigest()
    key = f"job-outputs/{run}/{child}/files/{sha}"
    assert objects[key] == expected and "content" not in items[0]
    job = DatasetExecution(id=child, task_id="fixed", payload={})
    row = SimpleNamespace(collection_key=f"job-outputs:{child}", created_at=datetime.now(UTC))
    session = AsyncMock()
    session.scalar.return_value = None
    session.scalars.return_value = [row]

    def manifest(_, ref):
        if ref is row:
            return {"child_id": str(child), "run_id": str(run), "files": items}
        return json.loads(objects[ref.object_key])

    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.read_manifest", manifest)
    preview = await archived_files(session, settings, run, job, path, 0)
    assert preview["download_available"] and len(preview["content"]) == LIMIT
    file = await archived_files(session, settings, run, job, path, 0, download=True)
    with file["stream"] as stream:
        assert stream.read() == expected
    objects[key] = b"!" + expected[1:]
    assert (await archived_files(session, settings, run, job, path, 0, download=True))[
        "state"
    ] == "unavailable"
    items[0].pop("file_sha256")
    assert not (await archived_files(session, settings, run, job, path, 0))["download_available"]
    assert (await archived_files(session, settings, run, job, path, 0, download=True))[
        "state"
    ] == "not_archived"


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_old_details_bind_only_unique_trial_and_exact_size(monkeypatch, ambiguous):
    run = uuid4()
    job = DatasetExecution(
        id=uuid4(),
        task_id="fixed",
        payload={"compilation": {"config": {"subcommand": "harbor_agent"}}},
    )
    path = "nested/details/trial/agent/trajectory.json"
    raw = "轨迹" * 80000
    size = len(raw.encode())
    row = SimpleNamespace(collection_key=f"harbor-details:{job.id}", created_at=datetime.now(UTC))
    session = AsyncMock()
    session.scalars.return_value = [row]
    session.scalar.return_value = SimpleNamespace(created_at=datetime.now(UTC))

    def manifest(_, ref):
        if ref is row:
            names = [path, "other/" + path] if ambiguous else [path]
            return {
                "child_id": str(job.id),
                "run_id": str(run),
                "files": [{"path": p, "size": size} for p in names],
            }
        return {
            "cases": [
                {
                    "harbor_artifact": {
                        "trial_name": "trial",
                        "files": {"agent/trajectory.json": raw},
                    }
                }
            ]
        }

    monkeypatch.setattr("autoeval.evaluation.archived_executor_files.read_manifest", manifest)
    file = await archived_files(session, None, run, job, path, 0, download=True)
    if ambiguous:
        assert file["state"] == "not_archived"
    else:
        with file["stream"] as stream:
            assert stream.read().decode() == raw


async def test_unavailable_oversized_preview_does_not_abort_archive(monkeypatch):
    async def unavailable(*_args, **_kwargs):
        return {"state": "too_large", "size": 47_000_000, "binary": False}

    monkeypatch.setattr("autoeval.planning.planning_observations.collect_file", unavailable)
    run, child = uuid4(), uuid4()
    settings = SimpleNamespace(environment="development")
    adapter = SimpleNamespace(debug_storage={"store": "fixture"})
    items = [{"path": "output/verifier/run.log", "size": 47_000_000, "state": "separate"}]

    saved = await archive_output_previews(settings, adapter, run, child, items, ())

    assert saved[0]["state"] == "unavailable"
    assert saved[0]["preview_error"] == "too_large"


@pytest.mark.parametrize("size", [LIMIT, LIMIT + 1])
async def test_wrong_storage_aborts_preview_archive(monkeypatch, size):
    monkeypatch.setattr(
        "autoeval.planning.debug_storage.browse_store",
        lambda *_: {"state": "wrong_storage"},
    )
    with pytest.raises(OutputArchiveError, match="无法验证输出预览的来源"):
        await archive_output_previews(
            SimpleNamespace(environment="test"), SimpleNamespace(debug_storage={"store": "fixture"}),
            uuid4(), uuid4(), [{"path": "output/test.log", "size": size, "state": "separate"}], (),
        )
