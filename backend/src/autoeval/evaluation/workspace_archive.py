"""Job-owned, content-addressed workspace archives and bounded read-only previews."""

import asyncio
import codecs
import hashlib
import json
import re
import shlex
import subprocess
import tarfile
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from autoeval.catalog.datasets import canonical_manifest, storage
from autoeval.evaluation.output_downloads import sanitized_file, verified_file
from autoeval.planning.debug_storage import ROOT, verify_store
from autoeval.planning.planning_transport import (
    PlanningDocker,
    PlanningRemoteContainer,
    PlanningSSH,
)
from autoeval_runtime import workspace_export
from autoeval_runtime.debug_files import (
    LIMIT,
    OUTPUT_ROOTS,
    binary_preview,
    permitted,
    text_preview,
)

CHUNK = 1024 * 1024
EXPORT = Path(workspace_export.__file__).read_text(encoding="utf8")


@contextmanager
def job_stream(adapter, folder, secrets):
    args = [
        "python3",
        "-I",
        "-c",
        EXPORT,
        folder,
        getattr(adapter, "host_output_path", "") or "",
        json.dumps([hashlib.sha256(s.encode()).hexdigest() for s in secrets if s is not None]),
    ]
    if isinstance(adapter, PlanningDocker):
        with subprocess.Popen(
            [adapter.executable, "exec", adapter.container_id, *args], stdout=subprocess.PIPE
        ) as process:
            yield process.stdout
            if process.wait():
                raise OSError("Workspace export failed")
    else:
        control = adapter
        if isinstance(adapter, PlanningRemoteContainer):
            control = adapter.control
            args = ["docker", "exec", adapter.container_id, *args]
        with control.connect() as ssh:
            stdin, stdout, _ = ssh.exec_command(shlex.join(args))
            stdin.channel.shutdown_write()
            yield stdout
            if stdout.channel.recv_exit_status():
                raise OSError("Remote workspace export failed")


def redact_stream(source, target, secrets):
    pattern = re.compile(b"|".join(re.escape(s) for s in secrets)) if secrets else None
    overlap = max(map(len, secrets), default=1) - 1
    tail = b""
    checksum = hashlib.sha256()
    while True:
        chunk = source.read(CHUNK)
        data = tail + chunk
        limit = max(0, len(data) - overlap) if chunk else len(data)
        start = 0
        if pattern:
            for match in pattern.finditer(data):
                if match.start() >= limit:
                    break
                part = data[start : match.start()] + b"[REDACTED]"
                target.write(part)
                checksum.update(part)
                start = match.end()
        end = max(start, limit)
        target.write(data[start:end])
        checksum.update(data[start:end])
        tail = data[end:]
        if not chunk:
            return checksum.hexdigest()


def checked_blob(client, bucket, key, sha, stream):
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        stream.seek(0)
        client.upload_fileobj(stream, bucket, key)
    with closing(client.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        check = hashlib.sha256()
        for block in body.iter_chunks(CHUNK):
            check.update(block)
    if check.hexdigest() != sha:
        # Repair the owned content-addressed object after an interrupted or corrupt write.
        stream.seek(0)
        client.upload_fileobj(stream, bucket, key)
        raise ValueError("Workspace checksum mismatch")


def save_launch(settings, run_id, job):
    raw = canonical_manifest(job.payload)
    sha = hashlib.sha256(raw).hexdigest()
    prefix = f"workspaces/{run_id}/{job.id}/"
    with tempfile.TemporaryFile() as temp, closing(storage(settings)) as client:
        temp.write(raw)
        checked_blob(client, settings.s3_bucket, prefix + sha, sha, temp)
    return {
        "sha256": sha,
        "size": len(raw),
        "directory": False,
        "mtime": job.created_at.timestamp(),
    }


def save_archive(settings, adapter, folder, run_id, job, secrets):
    prefix = f"workspaces/{run_id}/{job.id}/"
    files = {}
    encoded = sorted({s.encode() for s in secrets if s}, key=len, reverse=True)
    # A keyless job still has a verifiable fingerprint. Only nonempty keys need text redaction.
    with closing(storage(settings)) as client, job_stream(adapter, folder, secrets) as source:
        with tarfile.open(fileobj=source, mode="r|") as archive:
            for member in archive:
                path = member.name
                parts = path.split("/")
                if any(p in {"", ".", ".."} for p in parts) or path in files:
                    raise ValueError("Invalid workspace member")
                if any(secret and secret in path for secret in secrets):
                    continue
                info = {"directory": member.isdir(), "mtime": member.mtime, "size": member.size}
                files[path] = info
                if member.isdir():
                    continue
                if not member.isfile() or member.pax_headers.get("autoeval.metadata_only"):
                    info["metadata_only"] = True
                    continue
                with tempfile.TemporaryFile() as temp:
                    sha = redact_stream(archive.extractfile(member), temp, encoded)
                    info.update(size=temp.tell(), sha256=sha)
                    checked_blob(client, settings.s3_bucket, prefix + sha, sha, temp)
        # Consume the tar padding before waiting on the remote process.
        while source.read(CHUNK):
            pass
    if getattr(adapter, "host_output_path", None):
        files.setdefault("output", {"directory": True, "mtime": 0, "size": 0})
    files.setdefault("launch.json", save_launch(settings, run_id, job))
    manifest = {
        "run_id": str(run_id),
        "job_id": str(job.id),
        "payload": job.payload,
        "files": files,
    }
    raw = canonical_manifest(manifest)
    sha = hashlib.sha256(raw).hexdigest()
    with tempfile.TemporaryFile() as temp, closing(storage(settings)) as client:
        temp.write(raw)
        checked_blob(client, settings.s3_bucket, prefix + sha + ".json", sha, temp)
    return sha


async def preserve_workspace(sessions, settings, run_id, child, adapter, secrets):
    if child.workspace_sha256 or not isinstance(
        adapter, (PlanningRemoteContainer, PlanningDocker, PlanningSSH)
    ):
        return
    if getattr(adapter, "debug_storage", None):
        await asyncio.to_thread(verify_store, adapter, adapter.debug_storage)
    if isinstance(adapter, PlanningRemoteContainer):
        await adapter.validate({"kind": "framework_smoke"})
        root = await adapter.job_root(str(child.id))
    elif isinstance(adapter, PlanningDocker):
        root = ROOT if adapter.debug_storage else "/work/autoeval-jobs"
    else:
        root = adapter.root + "/jobs"
    sha = await asyncio.to_thread(
        save_archive, settings, adapter, f"{root}/{child.id}", run_id, child, secrets
    )
    async with sessions() as session, session.begin():
        row = await session.get_one(type(child), child.id, with_for_update=True)
        row.workspace_sha256 = sha
    child.workspace_sha256 = sha


def load_index(settings, run_id, job):
    key = f"workspaces/{run_id}/{job.id}/{job.workspace_sha256}.json"
    with (
        closing(storage(settings)) as client,
        closing(client.get_object(Bucket=settings.s3_bucket, Key=key)["Body"]) as body,
    ):
        raw = body.read()
    if hashlib.sha256(raw).hexdigest() != job.workspace_sha256:
        raise ValueError("Workspace index checksum mismatch")
    index = json.loads(raw)
    if index["job_id"] != str(job.id) or index["run_id"] != str(run_id):
        raise ValueError("Workspace identity differs")
    return index


def read_workspace(settings, run_id, job, view, path, offset, *, download=False):
    prefix = f"workspaces/{run_id}/{job.id}/"
    try:
        index = load_index(settings, run_id, job)
        files = index["files"]
        if view == "log":
            path = "tool.log" if "tool.log" in files else "output.log"
        parts = path.split("/") if path else []
        if not all(permitted(part) for part in parts):
            return {"state": "forbidden"}
        directory = not path or files.get(path, {}).get("directory")
        if view == "outputs" or directory and view in {"directory", "archive-directory"}:
            entries = []
            base = path + "/" if path else ""
            for name, info in files.items():
                names = name.split("/")
                if not all(permitted(part) for part in names):
                    continue
                if view == "outputs":
                    if len(names) < 2 or names[0] not in OUTPUT_ROOTS or info["directory"]:
                        continue
                    label = name
                else:
                    if not name.startswith(base) or "/" in name[len(base) :]:
                        continue
                    label = name[len(base) :]
                entries.append({"name": label, **{k: v for k, v in info.items() if k != "sha256"}})
            entries.sort(key=lambda entry: (not entry["directory"], entry["name"]))
            return {
                "state": "directory",
                "archived": True,
                "entries": entries[offset : offset + 100],
                "more": offset + 100 < len(entries),
            }
        file = files.get(path)
        if not file:
            return {"state": "missing_file"}
        if "sha256" not in file:
            return {"state": "protected"}
        binary_allowed = (
            getattr(settings, "environment", None) in {"development", "test"} and view != "log"
        )
        stream = verified_file(settings, prefix + file["sha256"], file["sha256"], file["size"])
        safe = sanitized_file(stream, binary_allowed)
        if download or safe["state"] != "file":
            return safe
        size = safe["size"]
        tail = path.lower().endswith(".log")
        start = max(0, size - LIMIT) if tail else 0
        with safe["stream"] as stream:
            stream.seek(start)
            preview = stream.read(LIMIT)
        if safe["binary"]:
            result = binary_preview(preview, start, start + len(preview), size, binary_allowed)
        else:
            while start and preview and preview[0] & 0xC0 == 0x80:
                start += 1
                preview = preview[1:]
            content = codecs.getincrementaldecoder("utf8")().decode(
                preview, final=tail or size <= LIMIT
            )
            result = text_preview(content, start, start + len(content.encode()), size)
        return {
            **result,
            "archived": True,
            "source": "archive",
            "sha256": file["sha256"],
            "download_available": True,
        }
    except (BotoCoreError, ClientError, OSError, ValueError, KeyError):
        return {"state": "unavailable"}
