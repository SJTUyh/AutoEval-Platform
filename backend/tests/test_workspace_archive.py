"""Retained workspace round trip through loopback SSH, Linux Docker and local S3."""

import asyncio
import hashlib
import io
import os
import subprocess
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from debug_ssh_fixture import docker_ssh_fixture

from autoeval.catalog.datasets import storage
from autoeval.evaluation import workspace_archive as workspace
from autoeval.infrastructure.config import get_settings
from autoeval.planning.planning_transport import PlanningRemoteContainer


def test_workspace_redaction_across_chunk(monkeypatch):
    monkeypatch.setattr(workspace, "CHUNK", 4)
    raw = io.BytesIO(b"abc-secret-123-end")
    output = io.BytesIO()
    sha = workspace.redact_stream(raw, output, [b"secret-123"])
    assert output.getvalue() == b"abc-[REDACTED]-end"
    assert sha == hashlib.sha256(output.getvalue()).hexdigest()


@pytest.mark.skipif(
    not os.getenv("AE_WORKSPACE_TEST_IMAGE"), reason="Requires local Docker and durable S3"
)
@pytest.mark.parametrize("job_key", ["fixture-key", ""], ids=["keyed", "keyless"])
def test_archived_workspace_survives_removal(monkeypatch, job_key):
    image = os.environ["AE_WORKSPACE_TEST_IMAGE"]
    run = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(), payload={"samples": ["case-1"]}, created_at=datetime.now(UTC)
    )
    settings = get_settings().model_copy(update={"s3_bucket": "workspace-test-" + run.hex})
    s3 = storage(settings)
    folder = "/tmp/" + str(job.id)
    container = None
    s3.create_bucket(Bucket=settings.s3_bucket)
    try:
        container = subprocess.check_output(
            ["docker", "run", "-d", "--network", "none", "--entrypoint", "sleep", image, "600"],
            text=True,
        ).strip()
        subprocess.run(
            [
                "docker",
                "exec",
                container,
                "python3",
                "-c",
                (
                    "from pathlib import Path; import sys; p=Path(sys.argv[1]); p.mkdir(); "
                    "(p/'output').mkdir(); (p/'output'/'empty').mkdir(); "
                    "(p/'output'/'bytes.bin').write_bytes(bytes(range(256))); "
                    "(p/'output'/'link').symlink_to('/etc/passwd'); "
                    "import json; (p/'.redaction.json').write_text(json.dumps({'digest':sys.argv[2]})); "
                    "(p/'tool.log').write_text('sensitive is fixture-key'); "
                    "(p/'spec.json').write_text('{}'); (p/'credential.json').write_text('fixture-key')"
                ),
                folder,
                hashlib.sha256(job_key.encode()).hexdigest(),
            ],
            check=True,
        )
        with docker_ssh_fixture({container}) as connection:
            adapter = PlanningRemoteContainer(connection, container, image)
            check = workspace.checked_blob

            def interrupt(client, bucket, key, sha, stream):
                check(client, bucket, key, sha, stream)
                raise OSError("injected archival interruption")

            with monkeypatch.context() as fault:
                fault.setattr(workspace, "checked_blob", interrupt)
                with pytest.raises(OSError, match="interruption"):
                    workspace.save_archive(settings, adapter, folder, run, job, [job_key, "fixture-key"])
            job.workspace_sha256 = workspace.save_archive(
                settings, adapter, folder, run, job, [job_key, "fixture-key"]
            )
        subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)
        container = None
        index = workspace.load_index(settings, run, job)
        assert "credential.json" not in index["files"]
        assert (
            index["files"]["output/bytes.bin"]["sha256"]
            == hashlib.sha256(bytes(range(256))).hexdigest()
        )

        def read(view, path=""):
            return workspace.read_workspace(settings, run, job, view, path, 0)

        assert read("archive-directory", "output/empty")["entries"] == []
        assert read("archive", "output/link")["state"] == "protected"
        binary = read("archive", "output/bytes.bin")
        assert (
            binary.get("format") == "hex"
            if settings.environment in {"test", "development"}
            else binary["state"] == "binary"
        )
        download = workspace.read_workspace(
            settings, run, job, "archive", "tool.log", 0, download=True
        )
        with download["stream"] as data:
            assert data.read() == b"sensitive is [REDACTED]"

        assert read("log")["content"] == "sensitive is [REDACTED]"
        assert read("archive", "launch.json")["content"] == '{"samples":["case-1"]}'
        assert {e["name"] for e in read("outputs")["entries"]} == {
            "output/link",
            "output/bytes.bin",
        }
        s3.put_object(
            Bucket=settings.s3_bucket,
            Key=f"workspaces/{run}/{job.id}/" + index["files"]["spec.json"]["sha256"],
            Body=b"corrupt",
        )
        assert read("archive", "spec.json")["state"] == "unavailable"
    finally:
        if container:
            subprocess.run(["docker", "rm", "-f", container], check=True, capture_output=True)
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=settings.s3_bucket):
            for row in page.get("Contents", []):
                s3.delete_object(Bucket=settings.s3_bucket, Key=row["Key"])
        s3.delete_bucket(Bucket=settings.s3_bucket)
        s3.close()


@pytest.mark.skipif(not os.getenv("AE_WORKSPACE_TEST_IMAGE"), reason="Requires local Linux Docker")
async def test_cleaned_job_reads_verified_host_directory(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from autoeval.evaluation import executor_files
    from autoeval.planning.output_mount import ROOT, host_command, job_output_path, workspace_root

    run, owner, resource = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    path = job_output_path(run, owner)
    volume = "ae-workspace-" + owner.hex
    image = os.environ["AE_WORKSPACE_TEST_IMAGE"]
    await asyncio.to_thread(
        subprocess.run, ["docker", "volume", "create", volume], check=True, capture_output=True
    )

    def host(_, args, payload=None):
        # Each command gets a fresh container on the same host volume.
        return subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "-v",
                volume + ":" + ROOT,
                "--entrypoint",
                "python3",
                image,
                *args[1:],
            ],
            input=payload,
        )

    try:
        host(None, host_command(path, "prepare"))
        host(
            None,
            [
                "python3",
                "-c",
                (
                    "from pathlib import Path; import sys,json,hashlib; "
                    "root,out=map(Path,sys.argv[1:]); (out/'partial.txt').write_text('hello fixture-token'); "
                    "key=b'fixture-token'; sha=hashlib.sha256(key).hexdigest(); "
                    "(root/'.redaction.json').write_text(json.dumps({'length':len(key),'prefix':sha,'digest':sha})); "
                    "(root/'spec.json').write_text('{}')"
                ),
                workspace_root(path) + "/" + str(owner),
                path,
            ],
        )
        job = SimpleNamespace(
            id=owner, payload={"assigned_resource_id": str(resource), "execution_template": {}}
        )
        env = SimpleNamespace(
            state="cleaned", host_output_path=path, template={}, resource_id=resource
        )
        adapter = SimpleNamespace(control=SimpleNamespace(connect=nullcontext, command=host))
        monkeypatch.setattr(executor_files, "isolated_transport", AsyncMock(return_value=adapter))

        async def read(view, name="", run_id=run):
            return await executor_files.read_isolated(
                SimpleNamespace(get=AsyncMock(return_value=env)),
                None,
                job,
                {"view": view, "path": name, "job": str(owner), "offset": 0},
                run_id,
            )

        assert (await read("outputs"))["entries"][0]["name"] == "output/partial.txt"
        assert (await read("preview", "output/partial.txt"))["content"] == "hello [REDACTED]"
        assert (await read("directory", "spec.json"))["content"] == "{}"
        env.host_output_path = None
        assert (await read("preview", "output/partial.txt"))["content"] == "hello [REDACTED]"
        env.host_output_path = path
        assert (await read("directory", run_id=uuid.uuid4()))["state"] == "wrong_storage"
        host(
            None,
            [
                "python3",
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).unlink()",
                workspace_root(path) + "/" + str(owner) + "/.redaction.json",
            ],
        )
        legacy = await read("outputs")
        assert legacy["partial"] and legacy["entries"][0]["metadata_only"]
        assert "partial.txt" not in legacy["entries"][0]["name"]
    finally:
        await asyncio.to_thread(
            subprocess.run, ["docker", "volume", "rm", volume], check=True, capture_output=True
        )
