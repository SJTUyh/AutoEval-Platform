"""Check a platform upgrade ZIP and its OBS downloader together, without extracting them."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile


def digest(stream):
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        value.update(block)
    return value.hexdigest()


def verify_controls(archive, required, payloads=()):
    members = [m.filename for m in archive.infolist() if not m.is_dir()]
    if len(members) != len(set(members)) or not required.issubset(members):
        raise ValueError("missing or duplicate kit files")
    controls = set(members) - {"KIT-SHA256SUMS"} - set(payloads)
    for line in archive.read("KIT-SHA256SUMS").decode().splitlines():
        expected, name = line.split("  ", 1)
        if name not in controls:
            raise ValueError(f"unexpected checksum entry: {name}")
        with archive.open(name) as stream:
            if digest(stream) != expected:
                raise ValueError(f"checksum mismatch: {name}")
        controls.remove(name)
    if controls:
        raise ValueError(f"missing checksums: {sorted(controls)}")


def verify(revision, full, light):
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("expected a full Git commit ID")
    with ZipFile(light) as downloader:
        verify_controls(downloader, {"download_offline.py", "offline-bundle.json"})
        bundle = json.loads(downloader.read("offline-bundle.json"))
    uri = urlsplit(bundle["uri"])
    if uri.scheme != "obs" or not uri.netloc or PurePosixPath(uri.path).name != full.name:
        raise ValueError("unexpected complete ZIP location in downloader")
    with full.open("rb") as stream:
        if full.stat().st_size != bundle["bytes"] or digest(stream) != bundle["sha256"]:
            raise ValueError("complete ZIP differs from downloader manifest")

    with ZipFile(full) as archive:
        release = json.loads(archive.read("release.json"))
        if release["source"] != revision:
            raise ValueError(f"expected {revision}, found {release['source']}")
        images = release["images"]
        for role, arch in (("amd64", "amd64"), ("arm64", "arm64"), ("local-x86", "amd64")):
            if images[role]["platform"] != f"linux/{arch}":
                raise ValueError(f"incorrect platform for {role}")
            if not re.fullmatch("sha256:[0-9a-f]{64}", images[role]["image_id"]):
                raise ValueError(f"invalid Docker image ID for {role}")
        artifacts = {**images, "frontend": release["frontend"]}
        payloads = {f"payload/{item['sha256']}.tar.gz" for item in artifacts.values()}
        controls = {"release.json", "prepare.py", "upgrade.sh", "update-platform.sh"}
        verify_controls(archive, controls, payloads)
        for role, item in artifacts.items():
            location = urlsplit(item["uri"])
            if location.scheme != "obs" or not location.netloc or not location.path.strip("/"):
                raise ValueError(f"invalid OBS archive location for {role}")
            expected = item["sha256"]
            if not re.fullmatch("[0-9a-f]{64}", expected):
                raise ValueError(f"invalid archive hash for {role}")
            member = archive.getinfo(f"payload/{expected}.tar.gz")
            with archive.open(member) as stream:
                if member.file_size != item["bytes"] or digest(stream) != expected:
                    raise ValueError(f"invalid payload for {role}")
    print(f"OK {revision}  frontend={release['frontend_version']}  head={release['migration_head']}")
    print(f"{bundle['sha256']}  {full.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("full_zip", type=Path)
    parser.add_argument("downloader_zip", type=Path)
    args = parser.parse_args()
    try:
        verify(args.revision, args.full_zip, args.downloader_zip)
    except (BadZipFile, KeyError, OSError, TypeError, ValueError) as error:
        sys.exit(f"Release verification failed: {error}")
