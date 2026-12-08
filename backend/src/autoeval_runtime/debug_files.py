"""Standalone POSIX reader for a single executor mount. Inputs arrive on stdin."""

import base64
import codecs
import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path

ROOT = "/var/lib/autoeval/artifacts"
MARKER = ".autoeval-storage-id"
OUTPUT_ROOTS = ("output", "outputs")
LIMIT = 64 * 1024
PROTECTED = re.compile(
    r"credential|private[-_]?(?:config|key)|secret|password|\.(?:pem|key|p12|pfx|jks)$"
    r"|^\.(?:env(?:\.|$)|git$|ssh$|aws$|docker$|kube$|npmrc$|netrc$|pypirc$|redaction\.json$)"
    r"|^id_(?:rsa|dsa|ecdsa|ed25519)$",
    re.IGNORECASE,
)
AUTH = re.compile(
    r"""(?i)(["']?(?:api[-_]?key|access[-_]?token|password|authorization|secret|token)["']?[ \t]*[:=][ \t]*)(?:(?:Bearer|Basic)\s+)?"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^,'"\s&}\]]+)"""
)


def storage_id(root, initialize):
    path = Path(root)
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Unsafe mount")
    if initialize:
        # Linking a fully written candidate is atomic across competing preflights.
        with tempfile.NamedTemporaryFile(dir=root) as f:
            f.write(str(uuid.uuid4()).encode())
            f.flush()
            try:
                os.link(f.name, path / MARKER)
            except FileExistsError:
                pass
    fd = os.open(path / MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Invalid mount marker")
        return str(uuid.UUID(f.read(37).decode()))


def permitted(name):
    return (
        name
        and name not in {".", ".."}
        and not PROTECTED.search(name)
        and not any(ord(c) < 32 or c in "/\\" for c in name)
    )


ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def clean_log(content):
    return ANSI.sub("", content)


def text_preview(content, start, end, size):
    if "PRIVATE KEY-----" in content:
        return {"state": "protected"}
    content = redact_fields(content)
    content = re.sub(r"(?i)\b(Bearer|Basic)\s+[-A-Za-z0-9._~+/=]+", r"\1 [REDACTED]", content)
    return {"state": "text", "content": content, "start": start, "end": end, "size": size}


def binary_preview(visible, start, end, size, enabled):
    if not enabled:
        return {"state": "binary", "size": size}
    # Mask the byte-preserving representation before formatting a development preview.
    safe = text_preview(visible.decode("latin1"), start, end, size)
    if safe["state"] != "text":
        return safe
    safe_bytes = safe["content"].encode("latin1")
    safe["content"] = "\n".join(
        safe_bytes[i : i + 16].hex(" ") for i in range(0, len(safe_bytes), 16)
    )
    safe["format"] = "hex"
    return safe


SENSITIVE_FIELD = re.compile(
    r"api[_-]?keys?$|(?:access|refresh|auth|bearer|session|id)[_-]?tokens?$"
    r"|(?:^|[_.-])token$|password|passwd|secret|credential|authorization|private[_-]?key",
    re.IGNORECASE,
)
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
BLOCK_FIELD = re.compile(
    r"(?m)^([ \t]*)([\w.-]+)[ \t]*:[ \t]*(?:[>|][\d+-]*)?[ \t]*(?:#[^\n]*)?\r?$"
)


def redact_fields(content):
    """Keep JSON syntax and mask compound, escaped or truncated credential values."""
    decoder = json.JSONDecoder()
    pieces = []
    cursor = 0
    for token in JSON_STRING.finditer(content):
        if token.start() < cursor:
            continue
        pos = token.end()
        while pos < len(content) and content[pos].isspace():
            pos += 1
        if pos == len(content) or content[pos] != ":":
            continue
        try:
            key = json.loads(token.group())
        except ValueError:
            continue
        if not SENSITIVE_FIELD.search(key):
            continue
        pos += 1
        while pos < len(content) and content[pos].isspace():
            pos += 1
        try:
            _, value_end = decoder.raw_decode(content, pos)
        except (ValueError, RecursionError):
            value_end = len(content)
        pieces.extend((content[cursor:pos], '"[REDACTED]"'))
        cursor = value_end
    pieces.append(content[cursor:])
    value = "".join(pieces)
    # YAML block scalars and nested mappings can put a credential on later lines.
    cursor = 0
    pieces = []
    for field in BLOCK_FIELD.finditer(value):
        if field.start() < cursor or not SENSITIVE_FIELD.search(field[2]):
            continue
        stop = field.end()
        while stop < len(value) and value[stop] == "\n":
            line_end = value.find("\n", stop + 1)
            if line_end < 0:
                line_end = len(value)
            line = value[stop + 1 : line_end]
            if line.strip() and len(line) - len(line.lstrip()) <= len(field[1]):
                break
            stop = line_end
        pieces.extend((value[cursor : field.start()], field[1] + field[2] + ': "[REDACTED]"'))
        cursor = stop
    pieces.append(value[cursor:])
    # Also cover unquoted assignments in logs and tool configuration formats.
    return AUTH.sub(
        lambda match: match[0] if match[0].endswith('"[REDACTED]"') else match[1] + "[REDACTED]",
        "".join(pieces),
    )


def masked_slice(raw, start, end, fingerprint, *, continuation=False):
    """Mask literal credentials even across a preview boundary or after key rotation."""
    length = fingerprint["length"]
    if length == 0:
        return raw[start:end]
    visible = []
    cursor = start
    prefix = min(length, 32)
    for pos in range(max(0, start - length + 1), min(end, len(raw) - length + 1)):
        if pos + length <= cursor:
            continue
        if hashlib.sha256(raw[pos : pos + prefix]).hexdigest() != fingerprint["prefix"]:
            continue
        if hashlib.sha256(raw[pos : pos + length]).hexdigest() == fingerprint["digest"]:
            visible.append(raw[cursor : max(pos, cursor)])
            if pos >= start or not continuation:
                visible.append(b"[REDACTED]")
            cursor = min(end, pos + length)
    visible.append(raw[cursor:end])
    return b"".join(visible)


def output_files(job, offset, fingerprint, output_mount=None):
    """List leaf entries under the tool work directories without following links."""
    entries = []
    seen = 0

    def scan_error(error):
        if error.errno not in {errno.ENOENT, errno.ENOTDIR}:
            raise error

    def walk_output(root):
        try:
            path = output_mount if root == "output" and output_mount else root
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=job)
        except (FileNotFoundError, NotADirectoryError):
            return
        try:
            yield from os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=scan_error)
        finally:
            os.close(fd)

    for root in OUTPUT_ROOTS:
        for directory, dirs, files, parent in walk_output(root):
            dirs.sort()
            # fwalk also categorizes links to directories as directories. List the
            # link itself, without descending into the target.
            for name in sorted(files + dirs):
                try:
                    meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(meta.st_mode):
                    continue
                if seen < offset:
                    seen += 1
                    continue
                if len(entries) == 100:
                    return {"state": "directory", "entries": entries, "more": True}
                path = os.path.normpath(os.path.join(root, directory, name))
                raw = os.fsencode(path)
                safe = masked_slice(raw, 0, len(raw), fingerprint)
                display = safe.decode("utf-8", errors="backslashreplace")
                display = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in display)
                display = AUTH.sub(r"\1[REDACTED]", display)
                entries.append(
                    {
                        "name": display,
                        "directory": False,
                        "size": meta.st_size,
                        "mtime": meta.st_mtime,
                        "metadata_only": (
                            safe != raw
                            or display != path
                            or len(path) > 2048
                            or not stat.S_ISREG(meta.st_mode)
                            or meta.st_nlink != 1
                            or not all(permitted(part) for part in path.split("/"))
                        ),
                    }
                )
    return {"state": "directory", "entries": entries, "more": False}


def browse(root, request):
    try:
        actual = storage_id(root, False)
    except (FileNotFoundError, ValueError):
        return {"state": "wrong_storage"}
    if actual != request["store"]:
        return {"state": "wrong_storage"}
    return browse_job(root, request)


def historical_outputs(request):
    """Expose file inventory when the original redaction fingerprint is missing."""
    path = Path(request["output_mount"])
    if path.name != request["job"] or path.parent.parent != Path("/data/autoeval/outputs") or path.resolve() != path:
        return {"state": "wrong_storage"}
    if request["view"] != "outputs":
        return {"state": "partial"}
    entries = []
    offset = request.get("offset", 0)
    seen = 0
    def fail(error):
        raise error
    for _, dirs, files, parent in os.fwalk(path, follow_symlinks=False, onerror=fail):
        dirs.sort()
        for name in sorted(files):
            meta = os.stat(name, dir_fd=parent, follow_symlinks=False)
            seen += 1
            if seen <= offset:
                continue
            if len(entries) == 100:
                return {"state": "directory", "entries": entries, "more": True, "partial": True}
            entries.append({"name": f"历史输出文件 {seen}", "directory": False, "metadata_only": True,
                            "size": meta.st_size, "mtime": meta.st_mtime})
    return {"state": "directory", "entries": entries, "more": False, "partial": True}


def browse_job(root, request):
    # The caller has verified either the storage marker or the isolated container identity.
    if Path(root).resolve() != Path(root):
        return {"state": "wrong_storage"}
    parts = request["path"].split("/") if request["path"] else []
    if any(not permitted(p) for p in parts):
        return {"state": "forbidden"}
    key = str(uuid.UUID(request["job"]))
    with ExitStack() as stack:

        def opened(path, parent=None, directory=False):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        if request.get("retained_host") and not Path(root).is_dir():
            return historical_outputs(request)
        parent = opened(root, directory=True)
        try:
            job = opened(key, parent, directory=True)
        except FileNotFoundError:
            if request.get("retained_host"):
                return historical_outputs(request)
            return {
                "state": "removed" if (Path(root) / (".submitted-" + key)).is_file() else "pending"
            }
        try:
            fingerprint = json.loads(os.read(opened(".redaction.json", job), 1024))
            length = fingerprint["length"]
            if type(length) is not int or not 0 <= length <= 4 * 65536:
                return {"state": "protected"}
            if length == 0 and (
                fingerprint.get("prefix") != hashlib.sha256(b"").hexdigest()
                or fingerprint.get("digest") != fingerprint["prefix"]
            ):
                return {"state": "protected"}
        except FileNotFoundError:
            if request.get("retained_host"):
                return historical_outputs(request)
            return {"state": "pending" if "store" in request else "unverified"}
        output_mount = request.get("output_mount")
        if output_mount and ("store" in request or Path(output_mount).name != key
                             or Path(output_mount).parent.parent != Path("/data/autoeval/outputs")):
            return {"state": "unverified"}
        if request.get("view") == "outputs":
            return output_files(job, request.get("offset", 0), fingerprint, output_mount)
        if request.get("view") == "log":
            try:
                fd = opened("tool.log", job)
                parts = ["tool.log"]
            except FileNotFoundError:
                fd = opened("output.log", job)
                parts = ["output.log"]
        else:
            fd = job
            for i, name in enumerate(parts):
                path = output_mount if i == 0 and name == "output" and output_mount else name
                fd = opened(path, fd, directory=i < len(parts) - 1)
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            if request.get("view") in {"preview", "log", "download-part"}:
                return {"state": "forbidden"}
            entries = []
            with os.scandir(fd) as items:
                for item in items:
                    if not permitted(item.name):
                        continue
                    try:
                        meta = item.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    directory = stat.S_ISDIR(meta.st_mode)
                    if not directory and not (stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1):
                        continue
                    filename = os.fsencode(item.name)
                    if masked_slice(filename, 0, len(filename), fingerprint) != filename:
                        continue
                    entries.append(
                        {
                            "name": item.name,
                            "directory": directory,
                            "size": meta.st_size,
                            "mtime": meta.st_mtime,
                        }
                    )
            if not parts and output_mount and not any(e["name"] == "output" for e in entries):
                entries.append({"name": "output", "directory": True, "size": 0,
                                "mtime": os.fstat(opened(output_mount, directory=True)).st_mtime})
            entries.sort(key=lambda e: (not e["directory"], e["name"]))
            start = request.get("offset", 0)
            return {
                "state": "directory",
                "entries": entries[start : start + 100],
                "more": len(entries) > start + 100,
            }
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return {"state": "forbidden"}
        if request.get("view") == "download-part":
            def version(st):
                return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]

            identity = version(info)
            start = request.get("offset", 0)
            if not 0 <= start <= info.st_size or request.get("version", identity) != identity:
                return {"state": "changed"}
            end = min(start + 256 * 1024, info.st_size)
            overlap = max(0, length - 1)
            begin = max(0, start - overlap)
            raw = os.pread(fd, min(info.st_size, end + overlap) - begin, begin)
            if len(raw) < end - begin or version(os.fstat(fd)) != identity:
                return {"state": "changed"}
            visible = masked_slice(raw, start - begin, end - begin, fingerprint, continuation=True)
            return {
                "state": "part", "size": info.st_size, "version": identity, "end": end,
                "data": base64.b64encode(visible).decode("ascii"),
            }
        tail = parts[-1].lower().endswith(".log")
        start = max(0, info.st_size - LIMIT) if tail else 0
        end = min(start + LIMIT, info.st_size)
        overlap = max(0, length - 1)
        read_from = max(0, start - overlap)
        os.lseek(fd, read_from, os.SEEK_SET)
        raw = os.read(fd, end - read_from + overlap)
        end = min(end, read_from + len(raw))
        if end < start:
            return {"state": "missing_file"}
        # For logs, start at a complete line when one fits in the preview.
        if start:
            newline = raw.find(b"\n", start - read_from, end - read_from)
            if newline != -1 and newline + 1 < end - read_from:
                start = read_from + newline + 1
        visible = masked_slice(raw, start - read_from, end - read_from, fingerprint)
        if tail:
            # Strip terminal escapes before classifying binary data. Keep byte offsets
            # relative to the original file.
            visible = clean_log(visible.decode("latin1")).encode("latin1")
        if any(byte < 32 and byte not in b"\t\r\n" for byte in visible):
            return binary_preview(visible, start, end, info.st_size, request.get("binary_preview"))
        # An arbitrarily named native output can be plain text. Decode only the
        # preview, allowing an incomplete UTF-8 character at a truncated boundary.
        if start:
            for _ in range(3):
                if not visible or not 0x80 <= visible[0] <= 0xBF:
                    break
                visible = visible[1:]
                start += 1
        try:
            decoder = codecs.getincrementaldecoder("utf-8")()
            content = decoder.decode(visible, final=not tail and end == info.st_size)
            end -= len(decoder.getstate()[0])
        except UnicodeError:
            return binary_preview(visible, start, end, info.st_size, request.get("binary_preview"))
        result = text_preview(content, start, end, info.st_size)
        if request.get("view") == "log":
            result["source"] = parts[-1]
        return result


if __name__ == "__main__":
    request = json.load(sys.stdin)
    try:
        if request.get("initialize") or request.get("verify"):
            result = {"store": storage_id(ROOT, bool(request.get("initialize")))}
        elif len(sys.argv) == 2:
            result = browse_job(sys.argv[1], request)
        else:
            result = browse(ROOT, request)
    except FileNotFoundError:
        result = {"state": "missing_file"}
    except OSError as exc:
        state = (
            "forbidden"
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES)
            else "unavailable"
        )
        result = {"state": state}
    except (ValueError, KeyError, TypeError):
        result = {"state": "unavailable"}
    print(json.dumps(result))
