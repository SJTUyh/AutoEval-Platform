"""Stream a stopped Linux job's regular files without traversing links."""

import json
import os
import stat
import sys
import tarfile
from pathlib import Path


def export(root, output, stream):
    def fail(error):
        raise error

    def tree(path, prefix, archive):
        if path.resolve(strict=True) != path:
            raise ValueError("Unexpected job path")
        for base, directories, names, fd in os.fwalk(path, onerror=fail):
            rel = Path(base).relative_to(path)
            if rel == Path(".") and not prefix and output and "output" in directories:
                directories.remove("output")
            for name in sorted(directories + names):
                if name in {"credential.json", "private-config.json"}:
                    continue
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                item = tarfile.TarInfo(str(Path(prefix) / rel / name))
                item.mtime = info.st_mtime
                if stat.S_ISDIR(info.st_mode):
                    item.type = tarfile.DIRTYPE
                    archive.addfile(item)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    descriptor = os.open(
                        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                    )
                    with os.fdopen(descriptor, "rb") as source:
                        actual = os.fstat(descriptor)
                        if not os.path.samestat(info, actual) or actual.st_nlink != 1:
                            raise ValueError("Job file changed")
                        item.size = actual.st_size
                        archive.addfile(item, source)
                        if os.fstat(descriptor).st_mtime_ns != actual.st_mtime_ns:
                            raise ValueError("Job file changed during archive")
                else:
                    item.pax_headers["autoeval.metadata_only"] = "1"
                    archive.addfile(item)

    with tarfile.open(fileobj=stream, mode="w|") as archive:
        tree(root, "", archive)
        if output:
            tree(output, "output", archive)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    marker = root / ".redaction.json"
    if marker.exists() or (root / "spec.json").exists():
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(marker, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("Invalid job redaction record")
            fingerprint = json.loads(source.read(1024))
        if fingerprint["digest"] not in json.loads(sys.argv[3]):
            raise ValueError("Original job credential fingerprint could not be verified")
    export(root, Path(sys.argv[2]) if sys.argv[2] else None, sys.stdout.buffer)
