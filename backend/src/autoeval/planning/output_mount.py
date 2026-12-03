"""Manage the host side of a bind mount over SSH using only the Python standard library."""

import os
import stat
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

ROOT = "/data/autoeval/outputs"


def job_output_path(run_id, owner):
    return f"{ROOT}/{uuid.UUID(str(run_id))}/{uuid.UUID(str(owner))}"


def workspace_root(path):
    return str(PurePosixPath(path).parent / ".jobs")


def probe_output_path(owner):
    owner = uuid.UUID(str(owner))
    return f"{ROOT}/.preflight-{owner}/{owner}"


def host_command(path, action):
    group, owner = PurePosixPath(path).relative_to(ROOT).parts
    probe = path == probe_output_path(owner)
    if action not in {"prepare", "verify", "remove-probe"} or (action == "remove-probe" and not probe):
        raise ValueError("Unexpected host output operation")
    if not probe and path != job_output_path(group, owner):
        raise ValueError("Unexpected host output path")
    return [
        "/usr/bin/python3",
        "-c",
        Path(__file__).read_text(encoding="utf8"),
        group,
        owner,
        action,
    ]


def matches_mount(row, path):
    mounts = row.get("Mounts", [])
    if "AE_JOB_OUTPUT_DIR=" + path not in (row["Config"].get("Env") or []):
        return False
    return any(
        m["Destination"] == path and m["Type"] == "bind" and m["Source"] == path and m["RW"]
        for m in mounts
    ) and not any(m["Destination"].startswith(path + "/") for m in mounts)


def manage_directory(root, group, owner, action):
    import fcntl

    creating = action == "prepare"
    probe = group == f".preflight-{uuid.UUID(owner)}"
    if str(uuid.UUID(owner)) != owner or (not probe and str(uuid.UUID(group)) != group):
        raise ValueError("Invalid job identity")
    verifying = action == "verify"
    if not creating and not verifying and (action != "remove-probe" or not probe):
        raise ValueError("Only preflight directories may be removed")
    if root.resolve(strict=True) != root or root.stat().st_mode & stat.S_IWOTH:
        raise ValueError("Unsafe output root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        root_fd = os.open(root, flags)
        stack.callback(os.close, root_fd)

        def private_directory(parent, name):
            if creating:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Output directory ownership differs")
            return fd

        group_fd = private_directory(root_fd, group)
        fcntl.flock(group_fd, fcntl.LOCK_EX)
        # The receipt is outside the container mount. A recovered worker may reuse
        # an owned tree, but cannot adopt an unrelated pre-existing directory.
        receipt = "." + owner + ".owner"
        identity = f"{group}/{owner}".encode()
        try:
            fd = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=group_fd)
        except FileNotFoundError:
            if verifying:
                raise ValueError("Missing ownership receipt")
            if not creating:
                return
            if os.path.lexists(root / group / owner) or os.path.lexists(root / group / ".jobs" / owner):
                raise ValueError("Unclaimed output directory")
            with tempfile.NamedTemporaryFile(dir=root / group, delete=False) as marker:
                marker.write(identity)
                marker.flush()
                os.fsync(marker.fileno())
            os.rename(marker.name, receipt, dst_dir_fd=group_fd)
            os.fsync(group_fd)
        else:
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or os.read(fd, 256) != identity
            ):
                raise ValueError("Output ownership receipt differs")
        if creating or verifying:
            private_directory(group_fd, owner)
            if creating and not probe:
                private_directory(private_directory(group_fd, ".jobs"), owner)
            os.fsync(group_fd)
            return
        try:
            private_directory(group_fd, owner)
            os.rmdir(owner, dir_fd=group_fd)
        except FileNotFoundError:
            pass
        os.unlink(receipt, dir_fd=group_fd)
        os.rmdir(group, dir_fd=root_fd)


if __name__ == "__main__":
    group, owner, action = sys.argv[1:]
    try:
        manage_directory(Path(ROOT), group, owner, action)
        if action == "prepare":
            print(f"{os.getuid()}:{os.getgid()}")
    except FileNotFoundError:
        if action == "verify":
            print("missing")
        if action == "prepare":
            print("output_root_missing")
    except (PermissionError, ValueError, NotADirectoryError) as exc:
        if action == "verify":
            print("unverified")
            sys.exit(0)
        if action != "prepare":
            raise
        print(
            "output_directory_not_writable"
            if isinstance(exc, PermissionError)
            else "output_directory_ownership_conflict"
        )
