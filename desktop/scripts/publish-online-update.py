"""Install a prepared snapshot into a local static web root, latest last.

Run on the server manually after uploading the snapshot. This tool performs no
network requests and does not modify nginx, certificates or firewall rules.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def _ensure_traversable_dir(path: Path, *, existing_root: Path) -> None:
    missing: list[Path] = []
    current = path
    while current != existing_root:
        if not current.exists():
            missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        os.chmod(directory, 0o755)


def publish(snapshot: Path, web_root: Path) -> None:
    snapshot = snapshot.resolve()
    web_root = web_root.resolve()
    if snapshot == web_root or snapshot in web_root.parents or web_root in snapshot.parents:
        raise ValueError("Snapshot and web root must be disjoint")
    latest_path = snapshot / "channels/stable/latest.json"
    latest_bytes = latest_path.read_bytes()
    latest = json.loads(latest_bytes)
    release_id = latest["releaseId"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release_id):
        raise ValueError("Invalid application release ID")
    manifest_relative = f"releases/{release_id}/manifest.json"
    if latest.get("manifestUrl") != manifest_relative or latest.get("channel") != "stable":
        raise ValueError("Snapshot entry point does not match release")
    manifest_path = snapshot / manifest_relative
    if digest(manifest_path) != latest["manifestSha256"]:
        raise ValueError("Manifest SHA-256 mismatch")
    manifest = json.loads(manifest_path.read_bytes())
    if manifest.get("releaseId") != release_id or manifest.get("updateKind") != "application":
        raise ValueError("Only application snapshots can be published online")
    packages = manifest.get("packages", {})
    if not packages or "runtime" in packages:
        raise ValueError("Snapshot must carry application packages only")
    for package_id, package in packages.items():
        if package_id not in {"bootstrap", "update-agent", "shell", "app-core", "models", "pretrained-models"}:
            raise ValueError("Unknown component")
        version = package["version"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version) or version.endswith("."):
            raise ValueError("Unsafe component version")
        relative = f"releases/{release_id}/packages/{package_id}/{version}.zip"
        if package["url"] != relative or digest(snapshot / relative) != package["sha256"]:
            raise ValueError(f"Component path or checksum mismatch: {package_id}")
    source = snapshot / "releases" / release_id
    # Reject links before copying so publication never follows an uploaded link.
    for path in (source, *source.rglob("*")):
        if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError(f"Links are not allowed: {path}")
    release_root = web_root / "releases"
    _ensure_traversable_dir(release_root, existing_root=web_root)
    target = release_root / release_id
    if target.exists():
        raise FileExistsError(f"Immutable release already exists: {target}")
    temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=release_root))
    try:
        shutil.copytree(source, temporary, dirs_exist_ok=True)
        # mkdtemp uses 0700; nginx workers must be able to traverse the final
        # release even when the publisher runs as root with a restrictive umask.
        os.chmod(temporary, 0o755)
        for path in temporary.rglob("*"):
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        source_files = {p.relative_to(source): digest(p) for p in source.rglob("*") if p.is_file()}
        copied_files = {p.relative_to(temporary): digest(p) for p in temporary.rglob("*") if p.is_file()}
        if source_files != copied_files or digest(temporary / "manifest.json") != latest["manifestSha256"]:
            raise ValueError("Copied snapshot verification failed")
        # A process-wide publish lock prevents concurrent publishers racing the
        # immutable release directory or latest pointer.
        lock = web_root / ".publish.lock"
        lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            if target.exists():
                raise FileExistsError(f"Immutable release already exists: {target}")
            os.rename(temporary, target)
            channel = web_root / "channels/stable"
            _ensure_traversable_dir(channel, existing_root=web_root)
            fd, pointer_name = tempfile.mkstemp(prefix=".latest-", dir=channel)
            pointer = Path(pointer_name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(latest_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(pointer, 0o644)
                os.replace(pointer, channel / "latest.json")
            finally:
                pointer.unlink(missing_ok=True)
        finally:
            os.close(lock_fd)
            lock.unlink()
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--web-root", type=Path, required=True)
    args = parser.parse_args()
    publish(args.snapshot, args.web_root)
    print("Published verified application snapshot; latest pointer replaced atomically.")
