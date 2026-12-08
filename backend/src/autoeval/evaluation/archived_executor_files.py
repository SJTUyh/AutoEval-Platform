"""Read native file attachments from checksum-verified, job-scoped archives."""

import asyncio
import codecs
import hashlib
import re
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select

from autoeval.catalog.datasets import read_manifest, storage
from autoeval.evaluation.models import ExecutionShard
from autoeval.evaluation.output_downloads import (
    inline_file,
    sanitized_file,
    stored_file,
    verified_file,
)
from autoeval.reporting.harbor_trace import FILES
from autoeval.reporting.models import UnifiedArtifact, UnifiedCollection
from autoeval_runtime.debug_files import (
    LIMIT,
    OUTPUT_ROOTS,
    binary_preview,
    clean_log,
    permitted,
    text_preview,
)


def trial_files(trials):
    for trial in trials:
        if not trial or not permitted(trial.get("trial_name", "")):
            continue
        for path, content in trial.get("files", {}).items():
            if path in FILES:
                yield f"{trial['trial_name']}/{path}", content


def archive_directory(files, path, offset, metadata=None):
    prefix = path + "/" if path else ""
    entries = {}
    for filename, info in (
        metadata or {k: {"size": len(v.encode()), "mtime": t} for k, (v, t) in files.items()}
    ).items():
        timestamp = info["mtime"]
        if not filename.startswith(prefix):
            continue
        name, separator, _ = filename[len(prefix) :].partition("/")
        if separator and name in entries:
            entries[name]["mtime"] = max(entries[name]["mtime"], timestamp)
            continue
        entries[name] = {
            "name": name,
            "directory": bool(separator),
            "size": 0 if separator else info["size"],
            "mtime": timestamp,
            **({"metadata_only": True} if not separator and info.get("metadata_only") else {}),
        }
    if path and not entries:
        return {"state": "missing_file"}
    children = sorted(entries.values(), key=lambda entry: (not entry["directory"], entry["name"]))
    return {
        "state": "directory",
        "archived": True,
        "entries": children[offset : offset + 100],
        "more": offset + 100 < len(children),
    }


def performance_preview(settings, ref):
    client = storage(settings)
    try:
        stream = client.get_object(Bucket=settings.s3_bucket, Key=ref["object_key"])["Body"]
        try:
            first = stream.read(LIMIT)
            checksum = hashlib.sha256(first)
            size = len(first)
            for chunk in stream.iter_chunks(chunk_size=1024 * 1024):
                checksum.update(chunk)
                size += len(chunk)
        finally:
            stream.close()
    finally:
        client.close()
    if size != ref["size"] or checksum.hexdigest() != ref["sha256"]:
        return {"state": "unavailable"}
    if not any(byte < 32 and byte not in b"\n\r\t" for byte in first):
        try:
            text = codecs.getincrementaldecoder("utf-8")().decode(first, final=size == len(first))
        except UnicodeError:
            pass
        else:
            return {**text_preview(text, 0, len(text.encode()), size), "archived": True}
    enabled = getattr(settings, "environment", None) in {"development", "test"}
    return {**binary_preview(first, 0, len(first), size, enabled), "archived": True}


async def archived_files(
    session, settings, run_id, job, path, offset, *, directory=False, download=False
):
    collection_key = f"round-shard:{job.id}" if isinstance(job, ExecutionShard) else job.task_id
    collection = await session.scalar(
        select(UnifiedCollection).where(
            UnifiedCollection.run_id == run_id, UnifiedCollection.collection_key == collection_key
        )
    )
    keys = {
        f"{kind}:{job.id}"
        for kind in ("planning-harbor", "planning-native", "harbor-details", "job-outputs")
    }
    bundles = await session.scalars(
        select(UnifiedArtifact).where(
            UnifiedArtifact.run_id == run_id, UnifiedArtifact.collection_key.in_(keys)
        )
    )
    files = {}
    metadata = {}
    previews = {}
    detail_aliases = {}
    binary_allowed = getattr(settings, "environment", None) in {"development", "test"}

    def add(entries, archived_at):
        for name, content in entries:
            if not isinstance(content, str) or not all(permitted(part) for part in name.split("/")):
                continue
            if name in files and files[name][0] != content:
                raise ValueError("Conflicting native file contents")
            files[name] = content, archived_at.timestamp()

    try:
        performance = (job.summary or {}).get("performance") or {}
        for ref in performance.get("files", []):
            if ref["object_key"] != f"performance/{run_id}/{job.id}/{ref['sha256']}":
                raise ValueError("Performance archive belongs to another job")
            parts = ref["path"].split("/")
            if any(part in {"", ".", ".."} or chr(92) in part for part in parts):
                continue
            name = "output/" + ref["path"]
            protected = not all(permitted(part) for part in parts)
            metadata[name] = {
                "size": ref["size"],
                "mtime": (job.finished_at or job.created_at).timestamp(),
                "metadata_only": protected,
            }
            if not directory and path == name and not protected:
                if download:
                    stream = await asyncio.to_thread(
                        verified_file, settings, ref["object_key"], ref["sha256"], ref["size"]
                    )
                    return await asyncio.to_thread(sanitized_file, stream, binary_allowed)
                preview = await asyncio.to_thread(performance_preview, settings, ref)
                if preview["state"] == "text":
                    preview["download_available"] = True
                return preview
        for row in bundles:
            bundle = await asyncio.to_thread(read_manifest, settings, row)
            if bundle["child_id"] != str(job.id) or bundle["run_id"] != str(run_id):
                raise ValueError("Native archive belongs to another job")
            legacy_details = row.collection_key == f"harbor-details:{job.id}"
            if legacy_details or row.collection_key == f"job-outputs:{job.id}":
                for item in bundle["files"]:
                    name = item["path"]
                    parts = name.split("/")
                    if any(p in {"", ".", ".."} or chr(92) in p for p in parts):
                        continue
                    if legacy_details and "details" not in parts[:-1]:
                        continue
                    if not legacy_details and (parts[0] not in OUTPUT_ROOTS or len(parts) < 2):
                        continue
                    allowed = all(permitted(p) for p in parts)
                    state = item.get("state")
                    if legacy_details and allowed:
                        alias = "/".join(parts[parts.index("details") + 1 :])
                        detail_aliases.setdefault(alias, set()).add(name)
                    metadata[name] = {
                        "size": item["size"],
                        "mtime": row.created_at.timestamp(),
                        "metadata_only": not allowed or state == "protected",
                    }
                    if path == name and allowed and not directory:
                        if state == "protected":
                            return {"state": "protected", "size": item["size"]}
                        if state == "stored":
                            if download and "file_sha256" in item:
                                return await asyncio.to_thread(
                                    stored_file, settings, run_id, job.id, item
                                )
                            sha = item["preview_sha256"]
                            if not re.fullmatch("[0-9a-f]{64}", sha):
                                raise ValueError("Invalid preview digest")
                            if item.get("format") == "hex" and getattr(
                                settings, "environment", None
                            ) not in {"development", "test"}:
                                return {"state": "binary", "size": item["size"]}
                            ref = SimpleNamespace(
                                object_key=f"job-outputs/{run_id}/{job.id}/previews/{sha}.json",
                                sha256=sha,
                            )
                            preview = await asyncio.to_thread(read_manifest, settings, ref)
                            if (
                                preview.get("format") != item.get("format")
                                or preview["state"] != "text"
                            ):
                                raise ValueError("Invalid preview format")
                            complete = preview["start"] == 0 and preview["end"] == item["size"]
                            if download and not complete:
                                return {"state": "not_archived", "live_path": name}
                            if download:
                                raw = (
                                    bytes.fromhex(preview["content"])
                                    if item.get("format") == "hex"
                                    else preview["content"].encode()
                                )
                                return await asyncio.to_thread(inline_file, raw, binary_allowed)
                            return {
                                **preview,
                                "archived": True,
                                "download_available": "file_sha256" in item or complete,
                            }
                        if isinstance(item.get("content"), str):
                            complete = item.get("end", item["size"]) == item["size"]
                            if download and not complete:
                                return {"state": "not_archived", "live_path": name}
                            if download:
                                return await asyncio.to_thread(
                                    inline_file, item["content"].encode(), binary_allowed
                                )
                            end = min(item.get("end", item["size"]), LIMIT)
                            body = item["content"].encode()[:LIMIT].decode("utf-8", errors="ignore")
                            return {
                                **text_preview(body, 0, end, item["size"]),
                                "archived": True,
                                "download_available": complete,
                            }
                        previews[name] = (
                            {"state": state, "size": item["size"]}
                            if state in {"binary", "protected"}
                            else {
                                "state": "not_archived",
                                "live_path": f"output/{name}" if legacy_details else name,
                            }
                        )
            elif row.collection_key == f"planning-native:{job.id}":
                add(((f["path"], f["content"]) for f in bundle["files"]), row.created_at)
            else:
                add(trial_files(bundle["trials"]), row.created_at)
        if collection and job.payload["compilation"]["config"]["subcommand"] == "harbor_agent":
            result = await asyncio.to_thread(read_manifest, settings, collection)
            add(
                trial_files(c.get("harbor_artifact") for c in result["cases"]),
                collection.created_at,
            )
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError, OSError):
        return {"state": "unavailable"}
    metadata = {
        **{k: {"size": len(v.encode()), "mtime": t} for k, (v, t) in files.items()},
        **metadata,
    }
    if directory:
        return archive_directory(files, path, offset, metadata) if metadata else None
    if path:
        if metadata.get(path, {}).get("metadata_only"):
            return {"state": "protected", "size": metadata[path]["size"]}
        if path not in files and path in previews:
            canonical = previews[path].get("live_path")
            if canonical and canonical != path and canonical in metadata:
                return await archived_files(
                    session, settings, run_id, job, canonical, 0, download=download
                )
            for alias, names in detail_aliases.items():
                if (
                    names == {path}
                    and alias in files
                    and len(files[alias][0].encode()) == metadata[path]["size"]
                ):
                    files[path] = files[alias]
                    break
        if path not in files:
            return previews.get(path, {"state": "missing_file"})
        raw = files[path][0].encode()
        if download:
            return await asyncio.to_thread(inline_file, raw, binary_allowed)
        content = raw[:LIMIT].decode("utf-8", errors="ignore")
        return {
            **text_preview(content, 0, len(content.encode()), len(raw)),
            "archived": True,
            "download_available": True,
        }
    if not metadata:
        return None
    names = sorted(metadata)
    return {
        "state": "directory",
        "archived": True,
        "entries": [
            {
                "name": name,
                "directory": False,
                **metadata[name],
            }
            for name in names[offset : offset + 100]
        ],
        "more": offset + 100 < len(names),
    }


async def archived_job_log(session, settings, run_id, job):
    artifact = await session.scalar(
        select(UnifiedArtifact).where(
            UnifiedArtifact.run_id == run_id,
            UnifiedArtifact.collection_key == f"planning-log:{job.id}",
        )
    )
    if artifact is None:
        return None
    try:
        bundle = await asyncio.to_thread(read_manifest, settings, artifact)
        if bundle["child_id"] != str(job.id) or bundle["run_id"] != str(run_id):
            raise ValueError("Job log identity mismatch")
        [log] = [item for item in bundle["files"] if item["path"] == "job.log"]
        raw = log["content"].encode()
        if hashlib.sha256(raw).hexdigest() != log["sha256"]:
            raise ValueError("Job log checksum mismatch")
        # Redact the full archived text before taking a byte-limited tail.
        safe = text_preview(clean_log(log["content"]), 0, len(raw), len(raw))
        if safe["state"] != "text":
            return safe
        raw = safe["content"].encode()
        tail = raw[-LIMIT:].decode("utf-8", errors="ignore")
        return {
            "state": "text",
            "content": tail,
            "size": len(raw),
            "end": len(raw),
            "start": len(raw) - len(tail.encode()),
            "source": "archive",
            "archived_at": artifact.created_at.isoformat(),
            "sha256": log["sha256"],
            "truncated": log.get("truncated", False),
        }
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError, OSError):
        return {"state": "unavailable"}
