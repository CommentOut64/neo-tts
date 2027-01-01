"""Compute exact per-layer content diff between two portable builds and
generate a minimal immutable online update snapshot.

Read-only with respect to both baseline and target portable directories.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import zipfile


APPLICATION_PACKAGE_ORDER = (
    "bootstrap",
    "update-agent",
    "shell",
    "app-core",
    "models",
    "pretrained-models",
)
ALL_PACKAGE_ORDER = (
    "bootstrap",
    "update-agent",
    "shell",
    "app-core",
    "runtime",
    "models",
    "pretrained-models",
)
DIFF_EXCLUDES = (
    ".neotts-package.json",
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".DS_Store",
    "Thumbs.db",
)
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
RUNTIME_VER_RE = re.compile(r"^py(\d+)-(cu118|cu128)-v(\d+)$")


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_excluded(rel_posix: str, name: str) -> bool:
    parts = rel_posix.split("/")
    for pattern in DIFF_EXCLUDES:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_posix, pattern):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


LARGE_IMMUTABLE_LAYERS = ("runtime", "models", "pretrained-models")


def scan_layer_tree(root: Path, hash_contents: bool = True) -> dict[str, tuple[int, str]]:
    """Return mapping of relative POSIX path -> (size_bytes, sha256 or 'size-only')."""
    if not root.exists():
        return {}
    resolved = root.resolve()
    candidates: list[tuple[str, Path, int]] = []
    for dirpath, dirnames, filenames in os.walk(resolved):
        rel_dir = Path(dirpath).relative_to(resolved).as_posix()
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _is_excluded(d if rel_dir == "." else f"{rel_dir}/{d}", d)
        ]
        for filename in sorted(filenames):
            rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if _is_excluded(rel, filename):
                continue
            full_path = Path(dirpath) / filename
            candidates.append((rel, full_path, full_path.stat().st_size))

    if not hash_contents:
        return {rel: (size, f"size:{size}") for rel, _, size in candidates}

    def _hash_one(item: tuple[str, Path, int]) -> tuple[str, int, str]:
        rel, full_path, size = item
        return rel, size, file_sha256(full_path)

    workers = min(8, max(2, os.cpu_count() or 4))
    files: dict[str, tuple[int, str]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for rel, size, digest in pool.map(_hash_one, candidates):
            files[rel] = (size, digest)
    return files


def tree_fingerprint(files: dict[str, tuple[int, str]]) -> str:
    lines = [f"{rel}|{size}|{digest}" for rel, (size, digest) in sorted(files.items())]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def parse_semver_key(value: str) -> tuple[int, int, int]:
    match = SEMVER_RE.match(value.strip())
    if not match:
        raise ValueError(f"Expected v<major>.<minor>.<patch> releaseId, got: {value!r}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def runtime_variant_pair(version: str) -> list[str]:
    match = RUNTIME_VER_RE.match(version)
    if not match:
        raise ValueError(f"Unsupported runtime version format: {version!r}")
    variant = match.group(2)
    other = "cu118" if variant == "cu128" else "cu128"
    return [version, version.replace(f"-{variant}-", f"-{other}-")]


def load_current_state(portable_root: Path) -> dict:
    current_path = portable_root / "state" / "current.json"
    if not current_path.exists():
        raise FileNotFoundError(f"Missing state/current.json in {portable_root}")
    return json.loads(current_path.read_text(encoding="utf-8"))


def resolve_layer_dir(portable_root: Path, current: dict, package_id: str) -> tuple[str, Path]:
    packages = current.get("packages") or {}
    pkg = packages.get(package_id)
    if not isinstance(pkg, dict) or not pkg.get("version"):
        raise ValueError(f"Package '{package_id}' missing in {portable_root}/state/current.json")
    version = str(pkg["version"])
    return version, portable_root / "packages" / package_id / version


def discover_portable_roots(release_base: Path) -> list[tuple[tuple[int, int, int], str, Path]]:
    found: list[tuple[tuple[int, int, int], str, Path]] = []
    if not release_base.exists():
        return found
    for version_dir in sorted(release_base.iterdir()):
        if not version_dir.is_dir():
            continue
        for candidate_name in ("NeoTTS-Portable-cu128", "NeoTTS-Portable-cu118", "NeoTTS-Portable"):
            candidate = version_dir / candidate_name
            current_path = candidate / "state" / "current.json"
            if current_path.exists():
                state = json.loads(current_path.read_text(encoding="utf-8"))
                release_id = str(state.get("releaseId") or "")
                if SEMVER_RE.match(release_id):
                    found.append((parse_semver_key(release_id), release_id, candidate))
                    break
    found.sort(key=lambda item: item[0])
    return found


def pack_layer_zip(source_dir: Path, zip_path: Path, compression: int = zipfile.ZIP_DEFLATED) -> tuple[str, int]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    resolved = source_dir.resolve()
    with zipfile.ZipFile(zip_path, "w", compression=compression, compresslevel=1) as archive:
        for dirpath, dirnames, filenames in os.walk(resolved):
            rel_dir = Path(dirpath).relative_to(resolved).as_posix()
            dirnames[:] = [
                d for d in sorted(dirnames)
                if not _is_excluded(d if rel_dir == "." else f"{rel_dir}/{d}", d)
            ]
            for filename in sorted(filenames):
                rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
                if _is_excluded(rel, filename):
                    continue
                full_path = Path(dirpath) / filename
                archive.write(full_path, arcname=rel)
    return file_sha256(zip_path), zip_path.stat().st_size


def write_json_utf8(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def compute_diff_report(
    baseline_portable: Path,
    target_portable: Path,
    force_include: set[str],
    full: bool,
    strict_hash_all: bool = False,
) -> dict:
    baseline_state = load_current_state(baseline_portable)
    target_state = load_current_state(target_portable)

    baseline_release_id = str(baseline_state.get("releaseId") or "")
    target_release_id = str(target_state.get("releaseId") or "")
    if parse_semver_key(target_release_id) <= parse_semver_key(baseline_release_id):
        raise ValueError(
            f"Target release ({target_release_id}) must be strictly newer than baseline ({baseline_release_id})"
        )

    layers: dict[str, dict] = {}
    for pkg_id in ALL_PACKAGE_ORDER:
        t0 = time.monotonic()
        base_ver, base_dir = resolve_layer_dir(baseline_portable, baseline_state, pkg_id)
        targ_ver, targ_dir = resolve_layer_dir(target_portable, target_state, pkg_id)
        # 对同版本号的数 GB 不可变大层先做全量文件列表+精确字节大小比对，避免重复读取 15GB 权重/CUDA DLL
        use_fast_meta = (not strict_hash_all) and pkg_id in LARGE_IMMUTABLE_LAYERS and base_ver == targ_ver
        base_files = scan_layer_tree(base_dir, hash_contents=not use_fast_meta)
        targ_files = scan_layer_tree(targ_dir, hash_contents=not use_fast_meta)
        print(
            f"[diff] scanned {pkg_id:<18} ({len(base_files)} -> {len(targ_files)} files, {time.monotonic() - t0:.1f}s)",
            flush=True,
        )
        base_fp = tree_fingerprint(base_files)
        targ_fp = tree_fingerprint(targ_files)

        added = sorted(set(targ_files) - set(base_files))
        deleted = sorted(set(base_files) - set(targ_files))
        modified = sorted(
            rel for rel in (set(base_files) & set(targ_files))
            if base_files[rel] != targ_files[rel]
        )
        content_changed = base_fp != targ_fp
        changed_bytes = sum(targ_files[rel][0] for rel in added + modified)
        total_bytes = sum(size for size, _ in targ_files.values())

        if pkg_id == "runtime":
            if content_changed:
                raise ValueError(
                    f"Runtime layer content changed between {baseline_release_id} ({base_ver}) and "
                    f"{target_release_id} ({targ_ver}). Online updates cannot replace runtime; "
                    f"publish an independent offline runtime update first."
                )
            action = "require-runtime"
        elif full or pkg_id in force_include or content_changed:
            action = "package"
        else:
            action = "skip-unchanged"

        layers[pkg_id] = {
            "packageId": pkg_id,
            "baselineVersion": base_ver,
            "targetVersion": targ_ver,
            "baselineFingerprint": base_fp,
            "targetFingerprint": targ_fp,
            "contentChanged": content_changed,
            "action": action,
            "addedCount": len(added),
            "modifiedCount": len(modified),
            "deletedCount": len(deleted),
            "sampleChanges": (added + modified + deleted)[:20],
            "changedBytes": changed_bytes,
            "totalBytes": total_bytes,
            "targetDir": str(targ_dir.resolve()),
        }

    return {
        "schemaVersion": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "baselineReleaseId": baseline_release_id,
        "targetReleaseId": target_release_id,
        "baselinePortableRoot": str(baseline_portable.resolve()),
        "targetPortableRoot": str(target_portable.resolve()),
        "fullMode": full,
        "forceInclude": sorted(force_include),
        "layers": layers,
    }


def build_online_snapshot(
    report: dict,
    output_root: Path,
    min_bootstrap_version: str,
    channel: str = "stable",
    notes_url: str = "",
    notes_file: Path | None = None,
    allow_overwrite: bool = False,
) -> Path:
    if channel != "stable":
        raise ValueError("Online updates currently support only the 'stable' channel.")
    release_id = report["targetReleaseId"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release_id):
        raise ValueError(f"Invalid target releaseId: {release_id}")

    output_root = output_root.resolve()
    if output_root.exists():
        if not allow_overwrite:
            raise FileExistsError(f"Refusing to overwrite existing online snapshot: {output_root}")
        shutil.rmtree(output_root)

    output_root.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".online-minimal-", dir=output_root.parent))
    try:
        packages: dict[str, dict] = {}
        requirements: dict[str, list[str]] = {}

        for pkg_id in ALL_PACKAGE_ORDER:
            info = report["layers"][pkg_id]
            action = info["action"]
            if action == "require-runtime":
                # 同时兼容 cu118 和 cu128 两种同修订号 runtime
                requirements["runtime"] = list(dict.fromkeys(
                    runtime_variant_pair(info["baselineVersion"]) + runtime_variant_pair(info["targetVersion"])
                ))
            elif action == "skip-unchanged":
                # 未变化的层不打包，允许用户本地为基线版本或目标版本
                requirements[pkg_id] = list(dict.fromkeys([info["baselineVersion"], info["targetVersion"]]))
            elif action == "package":
                version = info["targetVersion"]
                rel_url = f"releases/{release_id}/packages/{pkg_id}/{version}.zip"
                zip_dest = temp_dir / rel_url
                digest, size_bytes = pack_layer_zip(Path(info["targetDir"]), zip_dest)
                packages[pkg_id] = {
                    "version": version,
                    "url": rel_url,
                    "sha256": digest,
                    "sizeBytes": size_bytes,
                }
                info["archiveSha256"] = digest
                info["archiveSizeBytes"] = size_bytes

        if not packages:
            raise ValueError("No changed application layers detected; nothing to publish.")

        manifest: dict = {
            "schemaVersion": 1,
            "updateKind": "application",
            "releaseId": release_id,
            "channel": channel,
            "releaseKind": "stable",
            "requirements": requirements,
            "packages": packages,
        }
        if notes_file is not None:
            notes_rel = f"releases/{release_id}/release-notes/{release_id}.md"
            notes_dest = temp_dir / notes_rel
            notes_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(notes_file, notes_dest)
            manifest["notesUrl"] = notes_rel
        elif notes_url:
            manifest["notesUrl"] = notes_url

        manifest_rel = f"releases/{release_id}/manifest.json"
        manifest_path = temp_dir / manifest_rel
        write_json_utf8(manifest_path, manifest)

        latest = {
            "schemaVersion": 1,
            "channel": channel,
            "enableDevRelease": False,
            "updateKind": "application",
            "releaseId": release_id,
            "releaseKind": "stable",
            "manifestUrl": manifest_rel,
            "manifestSha256": file_sha256(manifest_path),
            "minBootstrapVersion": min_bootstrap_version,
            "publishedAt": datetime.now(timezone.utc).isoformat(),
        }
        write_json_utf8(temp_dir / f"channels/{channel}/latest.json", latest)
        write_json_utf8(temp_dir / "diff-report.json", report)

        # Windows 刚写完大型 ZIP 后 Defender 可能短暂占用目录句柄，重试 rename 避免偶发 WinError 5
        for attempt in range(8):
            try:
                os.rename(temp_dir, output_root)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.5)
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir)

    return output_root


def _print_summary(report: dict) -> None:
    print(f"Diff summary: {report['baselineReleaseId']} -> {report['targetReleaseId']}")
    print(f"{'Layer':<18} {'Action':<16} {'Base Ver':<16} {'Target Ver':<16} {'+/-/M':<12} {'Size':>10}")
    print("-" * 92)
    total_packaged = 0
    total_skipped = 0
    for pkg_id in ALL_PACKAGE_ORDER:
        info = report["layers"][pkg_id]
        counts = f"+{info['addedCount']}/-{info['deletedCount']}/~{info['modifiedCount']}"
        size_mb = info.get("archiveSizeBytes", info["totalBytes"]) / (1024 * 1024)
        if info["action"] == "package":
            total_packaged += info.get("archiveSizeBytes", info["totalBytes"])
        elif info["action"] == "skip-unchanged":
            total_skipped += info["totalBytes"]
        print(
            f"{pkg_id:<18} {info['action']:<16} {info['baselineVersion']:<16} "
            f"{info['targetVersion']:<16} {counts:<12} {size_mb:>8.1f}MB"
        )
    print("-" * 92)
    print(
        f"Packaged total: {total_packaged / (1024 * 1024):.1f} MB | "
        f"Skipped unchanged app layers: {total_skipped / (1024 * 1024):.1f} MB"
    )


def main(argv: list[str] | None = None) -> int:
    desktop_root = Path(__file__).resolve().parent.parent
    release_base = desktop_root / "release"

    parser = argparse.ArgumentParser(description="Diff two portable builds and prepare minimal online update snapshot")
    parser.add_argument("--baseline-portable", type=Path, default=None)
    parser.add_argument("--target-portable", type=Path, default=None)
    parser.add_argument("--output-root", type=Path, default=None)
    parser.add_argument("--min-bootstrap-version", default=None)
    parser.add_argument("--notes-url", default="")
    parser.add_argument("--notes-file", type=Path, default=None, help="Local Markdown release notes file to embed into snapshot")
    parser.add_argument("--force-include", action="append", default=[])
    parser.add_argument("--full", action="store_true", help="Include all 6 application layers regardless of diff")
    parser.add_argument("--dry-run", action="store_true", help="Only print diff analysis without creating snapshot")
    parser.add_argument("--strict-hash-all", action="store_true", help="Hash every file in runtime/models/pretrained-models even when version matches")
    parser.add_argument("--allow-overwrite", action="store_true")
    args = parser.parse_args(argv)

    discovered = discover_portable_roots(release_base)
    target_portable = args.target_portable
    if target_portable is None:
        if not discovered:
            raise FileNotFoundError(f"No portable builds found under {release_base}")
        target_portable = discovered[-1][2]

    baseline_portable = args.baseline_portable
    if baseline_portable is None:
        target_release_id = str(load_current_state(target_portable)["releaseId"])
        target_key = parse_semver_key(target_release_id)
        older = [item for item in discovered if item[0] < target_key]
        if not older:
            raise FileNotFoundError(f"No baseline portable build older than {target_release_id} found under {release_base}")
        baseline_portable = older[-1][2]

    force_include = set()
    for item in args.force_include:
        for token in item.split(","):
            token = token.strip()
            if token:
                if token not in APPLICATION_PACKAGE_ORDER:
                    raise ValueError(f"Unsupported --force-include layer: {token}")
                force_include.add(token)

    report = compute_diff_report(
        baseline_portable=baseline_portable,
        target_portable=target_portable,
        force_include=force_include,
        full=args.full,
        strict_hash_all=args.strict_hash_all,
    )

    if args.dry_run:
        _print_summary(report)
        return 0

    min_bootstrap = args.min_bootstrap_version
    if not min_bootstrap:
        # 默认允许当前基线的 bootstrap 版本拉取本次更新，避免阻止旧版用户升级
        min_bootstrap = report["layers"]["bootstrap"]["baselineVersion"]

    output_root = args.output_root
    if output_root is None:
        output_root = target_portable.parent / "online"

    snapshot_dir = build_online_snapshot(
        report=report,
        output_root=output_root,
        min_bootstrap_version=min_bootstrap,
        notes_url=args.notes_url,
        notes_file=args.notes_file,
        allow_overwrite=args.allow_overwrite,
    )
    _print_summary(report)
    print(f"[prepare-minimal-online-update] Snapshot ready: {snapshot_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
