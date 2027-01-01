"""Post-packaging parity audit between development sources and assembled product.

Verifies:
1. Binary freshness: packaged NeoTTS.exe, NeoTTSUpdateAgent.exe, NeoTTSApp.exe,
   and frontend-dist/index.html match the freshly compiled artifacts by SHA-256.
2. Manifest & voice asset completeness: all entries declared in base.v1.json and
   config/voices.json exist and are non-empty in the packaged root.
3. Source-to-package parity: managed code directories in the repo have no
   unaccounted missing files in packages/app-core/<version>.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import sys


DEFAULT_IGNORED_SOURCE_PATTERNS = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "tests",
    "*.test.py",
    "test_*.py",
    ".DS_Store",
    "Thumbs.db",
)


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_ignored(rel_posix: str, name: str, patterns: tuple[str, ...]) -> bool:
    parts = rel_posix.split("/")
    for pattern in patterns:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_posix, pattern):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def _collect_relative_files(root: Path, ignores: tuple[str, ...]) -> set[str]:
    result: set[str] = set()
    resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(resolved):
        rel_dir = Path(dirpath).relative_to(resolved).as_posix()
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _is_ignored(d if rel_dir == "." else f"{rel_dir}/{d}", d, ignores)
        ]
        for filename in sorted(filenames):
            rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if _is_ignored(rel, filename, ignores):
                continue
            result.add(rel)
    return result


def _resolve_package_root(portable_root: Path, current: dict, package_id: str) -> Path:
    packages = current.get("packages") or {}
    pkg = packages.get(package_id)
    if not isinstance(pkg, dict) or not pkg.get("version"):
        raise ValueError(f"Package '{package_id}' is missing from state/current.json")
    return portable_root / "packages" / package_id / str(pkg["version"])


def verify_package_parity(
    project_root: Path,
    portable_root: Path,
    manifest_path: Path,
    launcher_dist: Path | None = None,
    win_unpacked: Path | None = None,
    frontend_dist: Path | None = None,
) -> list[str]:
    errors: list[str] = []
    current_path = portable_root / "state" / "current.json"
    if not current_path.exists():
        return [f"Missing state/current.json in {portable_root}"]

    current = json.loads(current_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    try:
        bootstrap_pkg_root = _resolve_package_root(portable_root, current, "bootstrap")
        agent_pkg_root = _resolve_package_root(portable_root, current, "update-agent")
        shell_pkg_root = _resolve_package_root(portable_root, current, "shell")
        app_core_root = _resolve_package_root(portable_root, current, "app-core")
        models_root = _resolve_package_root(portable_root, current, "models")
        pretrained_root = _resolve_package_root(portable_root, current, "pretrained-models")
    except ValueError as exc:
        return [str(exc)]

    # 1. 二进制与前端构建产物新鲜度比对
    freshness_checks: list[tuple[str, Path, Path]] = []
    if launcher_dist is not None:
        freshness_checks.extend([
            ("root NeoTTS.exe", launcher_dist / "NeoTTS.exe", portable_root / "NeoTTS.exe"),
            ("package bootstrap NeoTTS.exe", launcher_dist / "NeoTTS.exe", bootstrap_pkg_root / "NeoTTS.exe"),
            ("root NeoTTSUpdateAgent.exe", launcher_dist / "NeoTTSUpdateAgent.exe", portable_root / "NeoTTSUpdateAgent.exe"),
            ("package update-agent NeoTTSUpdateAgent.exe", launcher_dist / "NeoTTSUpdateAgent.exe", agent_pkg_root / "NeoTTSUpdateAgent.exe"),
        ])
    if win_unpacked is not None:
        freshness_checks.append(
            ("shell NeoTTSApp.exe", win_unpacked / "NeoTTSApp.exe", shell_pkg_root / "NeoTTSApp.exe")
        )
        source_asar = win_unpacked / "resources" / "app.asar"
        if source_asar.exists():
            freshness_checks.append(
                ("shell resources/app.asar", source_asar, shell_pkg_root / "resources" / "app.asar")
            )
    if frontend_dist is not None:
        freshness_checks.append(
            ("app-core frontend-dist/index.html", frontend_dist / "index.html", app_core_root / "frontend-dist" / "index.html")
        )

    for label, src_path, dst_path in freshness_checks:
        if not src_path.exists():
            errors.append(f"[freshness] Missing source artifact for {label}: {src_path}")
            continue
        if not dst_path.exists():
            errors.append(f"[freshness] Missing packaged artifact for {label}: {dst_path}")
            continue
        if file_sha256(src_path) != file_sha256(dst_path):
            errors.append(f"[freshness] Stale binary/artifact detected for {label}: {dst_path} != {src_path}")

    # 2. Manifest 声明完整性与源码目录对账
    layer_root_map = {
        "app-core": app_core_root,
        "models": models_root,
        "pretrained-models": pretrained_root,
    }
    for entry in manifest.get("entries", []):
        layer = entry.get("layerPackage")
        source_rel = entry.get("source")
        dest_rel = entry.get("destination")
        required = bool(entry.get("required", True))
        if layer not in layer_root_map or not source_rel or not dest_rel:
            continue

        src_path = project_root / source_rel
        dst_path = layer_root_map[layer] / dest_rel
        if not src_path.exists():
            if required:
                errors.append(f"[manifest] Missing source path: {src_path}")
            continue
        if not dst_path.exists():
            errors.append(f"[manifest] Missing packaged destination for '{source_rel}': {dst_path}")
            continue

        # 对 app-core 下的源码目录做文件级漏打核对
        if layer == "app-core" and src_path.is_dir():
            extra_ignores = tuple(entry.get("excludePatterns") or ())
            ignores = DEFAULT_IGNORED_SOURCE_PATTERNS + extra_ignores
            src_files = _collect_relative_files(src_path, ignores)
            dst_files = _collect_relative_files(dst_path, ignores)
            missing = sorted(src_files - dst_files)
            if missing:
                preview = ", ".join(missing[:10])
                suffix = f" ... (+{len(missing) - 10} more)" if len(missing) > 10 else ""
                errors.append(
                    f"[parity] '{source_rel}' is missing {len(missing)} file(s) in {dst_path}: {preview}{suffix}"
                )

    # 3. 检查 config/voices.json 引用的内置音色资产
    voices_path = app_core_root / "config" / "voices.json"
    if not voices_path.exists():
        errors.append(f"[voices] Missing config/voices.json in {app_core_root}")
    else:
        voices = json.loads(voices_path.read_text(encoding="utf-8"))
        for voice_id, voice in voices.items():
            for field in ("gpt_path", "sovits_path", "ref_audio"):
                raw_ref = voice.get(field)
                if not isinstance(raw_ref, str) or not raw_ref.strip():
                    continue
                normalized = raw_ref.replace("\\", "/")
                if Path(raw_ref).is_absolute():
                    target = Path(raw_ref)
                elif normalized == "models" or normalized.startswith("models/"):
                    target = models_root / raw_ref
                elif normalized == "pretrained_models" or normalized.startswith("pretrained_models/"):
                    target = pretrained_root / raw_ref
                else:
                    target = app_core_root / raw_ref
                if not target.exists():
                    errors.append(f"[voices] Voice '{voice_id}' missing {field}: {target}")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify packaged portable parity against dev artifacts")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--portable-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--launcher-dist", type=Path, default=None)
    parser.add_argument("--win-unpacked", type=Path, default=None)
    parser.add_argument("--frontend-dist", type=Path, default=None)
    args = parser.parse_args(argv)

    errors = verify_package_parity(
        project_root=args.project_root,
        portable_root=args.portable_root,
        manifest_path=args.manifest,
        launcher_dist=args.launcher_dist,
        win_unpacked=args.win_unpacked,
        frontend_dist=args.frontend_dist,
    )
    if errors:
        for err in errors:
            print(f"[verify-package-parity] ERROR: {err}", file=sys.stderr)
        return 1

    print(f"[verify-package-parity] OK: {args.portable_root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
