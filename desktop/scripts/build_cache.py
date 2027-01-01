"""Content-addressed build cache helper for packaging scripts.

Computes deterministic SHA-256 fingerprints over file contents (never mtime)
and validates both input and output fingerprints so unchanged steps always hit
cache while any source or artifact drift triggers a clean rebuild.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Iterable


DEFAULT_EXCLUDES = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".neotts-package.json",
)


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_excluded(rel_posix: str, name: str, patterns: tuple[str, ...]) -> bool:
    parts = rel_posix.split("/")
    for pattern in patterns:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_posix, pattern):
            return True
        if any(fnmatch.fnmatch(part, pattern) for part in parts):
            return True
    return False


def compute_path_fingerprint(path: Path, excludes: tuple[str, ...]) -> str:
    if not path.exists():
        return "missing"
    if path.is_file():
        digest = _file_sha256(path)
        size = path.stat().st_size
        return hashlib.sha256(f"file|{path.name}|{size}|{digest}".encode("utf-8")).hexdigest()

    root = path.resolve()
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        # 原地剪枝排除目录，避免遍历巨大的缓存或测试目录
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            child_rel = dirname if rel_dir == "." else f"{rel_dir}/{dirname}"
            if not _is_excluded(child_rel, dirname, excludes):
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            file_rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            if _is_excluded(file_rel, filename, excludes):
                continue
            full_path = Path(dirpath) / filename
            size = full_path.stat().st_size
            digest = _file_sha256(full_path)
            entries.append(f"{file_rel}|{size}|{digest}")

    entries.sort()
    payload = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_bundle_fingerprint(
    paths: Iterable[Path],
    base_root: Path | None,
    excludes: tuple[str, ...],
    extra_keys: Iterable[str] = (),
) -> str:
    lines: list[str] = []
    resolved_base = base_root.resolve() if base_root is not None else None
    for raw_path in paths:
        resolved = raw_path.resolve()
        if resolved_base is not None:
            try:
                label = resolved.relative_to(resolved_base).as_posix()
            except ValueError:
                label = str(resolved).replace("\\", "/")
        else:
            label = str(resolved).replace("\\", "/")
        fp = compute_path_fingerprint(resolved, excludes)
        lines.append(f"path|{label}|{fp}")

    for key in sorted(extra_keys):
        lines.append(f"extra|{key}")

    lines.sort()
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _metadata_path(metadata_root: Path, step: str) -> Path:
    return metadata_root / f"{step}.json"


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def check_step(
    metadata_root: Path,
    step: str,
    input_paths: list[Path],
    output_paths: list[Path],
    base_root: Path | None,
    excludes: tuple[str, ...],
    extra_keys: list[str],
) -> tuple[bool, dict]:
    input_fp = compute_bundle_fingerprint(input_paths, base_root, excludes, extra_keys)
    meta_file = _metadata_path(metadata_root, step)
    if not meta_file.exists():
        return False, {"reusable": False, "reason": "missing-metadata", "inputFingerprint": input_fp}

    try:
        metadata = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        return False, {"reusable": False, "reason": "corrupt-metadata", "inputFingerprint": input_fp}

    if metadata.get("schemaVersion") != 2 or metadata.get("inputFingerprint") != input_fp:
        return False, {
            "reusable": False,
            "reason": "input-changed",
            "inputFingerprint": input_fp,
            "previousInputFingerprint": metadata.get("inputFingerprint"),
        }

    for out_path in output_paths:
        if not out_path.exists():
            return False, {
                "reusable": False,
                "reason": "output-missing",
                "missingPath": str(out_path),
                "inputFingerprint": input_fp,
            }

    output_fp = compute_bundle_fingerprint(output_paths, base_root, excludes)
    if metadata.get("outputFingerprint") != output_fp:
        return False, {
            "reusable": False,
            "reason": "output-drifted",
            "inputFingerprint": input_fp,
            "outputFingerprint": output_fp,
            "previousOutputFingerprint": metadata.get("outputFingerprint"),
        }

    return True, {
        "reusable": True,
        "reason": "hit",
        "inputFingerprint": input_fp,
        "outputFingerprint": output_fp,
    }


def record_step(
    metadata_root: Path,
    step: str,
    input_paths: list[Path],
    output_paths: list[Path],
    base_root: Path | None,
    excludes: tuple[str, ...],
    extra_keys: list[str],
) -> dict:
    for out_path in output_paths:
        if not out_path.exists():
            raise FileNotFoundError(f"Cannot record build cache for '{step}': missing output {out_path}")

    input_fp = compute_bundle_fingerprint(input_paths, base_root, excludes, extra_keys)
    output_fp = compute_bundle_fingerprint(output_paths, base_root, excludes)
    record = {
        "schemaVersion": 2,
        "step": step,
        "inputFingerprint": input_fp,
        "outputFingerprint": output_fp,
        "outputPaths": [str(p.resolve()) for p in output_paths],
    }
    _write_json_atomic(_metadata_path(metadata_root, step), record)
    return record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Content-addressed packaging build cache")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fp_parser = subparsers.add_parser("fingerprint", help="Compute content fingerprint for paths")
    fp_parser.add_argument("--base-root", type=Path, default=None)
    fp_parser.add_argument("--path", dest="paths", action="append", type=Path, required=True)
    fp_parser.add_argument("--extra", dest="extras", action="append", default=[])
    fp_parser.add_argument("--exclude", dest="excludes", action="append", default=[])

    for cmd in ("check", "record"):
        sub = subparsers.add_parser(cmd, help=f"{cmd} step cache")
        sub.add_argument("--metadata-root", type=Path, required=True)
        sub.add_argument("--step", required=True)
        sub.add_argument("--base-root", type=Path, default=None)
        sub.add_argument("--input", dest="inputs", action="append", type=Path, required=True)
        sub.add_argument("--output", dest="outputs", action="append", type=Path, required=True)
        sub.add_argument("--extra", dest="extras", action="append", default=[])
        sub.add_argument("--exclude", dest="excludes", action="append", default=[])

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    excludes = DEFAULT_EXCLUDES + tuple(args.excludes)

    if args.command == "fingerprint":
        digest = compute_bundle_fingerprint(args.paths, args.base_root, excludes, args.extras)
        print(digest)
        return 0

    if args.command == "check":
        reusable, payload = check_step(
            metadata_root=args.metadata_root,
            step=args.step,
            input_paths=args.inputs,
            output_paths=args.outputs,
            base_root=args.base_root,
            excludes=excludes,
            extra_keys=args.extras,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if reusable else 1

    if args.command == "record":
        record = record_step(
            metadata_root=args.metadata_root,
            step=args.step,
            input_paths=args.inputs,
            output_paths=args.outputs,
            base_root=args.base_root,
            excludes=excludes,
            extra_keys=args.extras,
        )
        print(json.dumps(record, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
