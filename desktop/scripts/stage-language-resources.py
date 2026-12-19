"""Validate bundled language data and stage the pinned Open JTalk dictionary."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import tempfile

RESOURCE_ROOT = Path(__file__).resolve().parents[1] / "packaging" / "resources"
G2PW_FILES = (
    "g2pW.safetensors", "config.py", "POLYPHONIC_CHARS.txt", "MONOPHONIC_CHARS.txt",
    "bopomofo_to_pinyin_wo_tune_dict.json", "char_bopomofo_dict.json",
)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_dictionary(directory: Path, metadata: dict) -> None:
    expected = {entry["path"] for entry in metadata["files"]}
    actual = {str(p.relative_to(directory)).replace("\\", "/") for p in directory.rglob("*") if p.is_file()}
    if actual != expected:
        raise ValueError(f"Open JTalk dictionary file set differs: {directory}")
    for entry in metadata["files"]:
        item = directory / entry["path"]
        if item.stat().st_size != entry["size"] or sha256(item) != entry["sha256"]:
            raise ValueError(f"Open JTalk dictionary checksum mismatch: {item}")


def stage_dictionary(python_root: Path, *, verify_only: bool = False) -> Path:
    metadata = json.loads((RESOURCE_ROOT / "open-jtalk-dictionary.json").read_text(encoding="utf-8"))
    archive = RESOURCE_ROOT / metadata["archive"]
    if sha256(archive) != metadata["sha256"]:
        raise ValueError(f"Open JTalk source archive checksum mismatch: {archive}")
    target = python_root / "Lib" / "site-packages" / "pyopenjtalk" / metadata["directory"]
    try:
        verify_dictionary(target, metadata)
        return target
    except (OSError, ValueError):
        if verify_only:
            raise
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".open-jtalk-", dir=target.parent) as temporary:
        unpacked = Path(temporary) / metadata["directory"]
        unpacked.mkdir()
        with tarfile.open(archive, "r:gz") as bundle:
            members = {m.name: m for m in bundle.getmembers() if m.isfile()}
            for entry in metadata["files"]:
                name = metadata["directory"] + "/" + entry["path"]
                member = members.get(name)
                if member is None:
                    raise ValueError(f"Missing Open JTalk archive member: {name}")
                with bundle.extractfile(member) as source, (unpacked / entry["path"]).open("wb") as output:
                    shutil.copyfileobj(source, output)
        verify_dictionary(unpacked, metadata)
        if target.exists():
            shutil.rmtree(target)
        unpacked.replace(target)
    return target


def verify_g2pw(app_root: Path) -> None:
    for name in G2PW_FILES:
        item = app_root / "pretrained_models" / "g2pw" / "G2PWModel" / name
        if not item.is_file() or item.stat().st_size == 0:
            raise FileNotFoundError(f"Required G2PW resource missing: {item}")
    if (app_root / "GPT_SoVITS" / "text" / "G2PWModel").exists():
        raise ValueError("G2PW resources must not be present in app-core/GPT_SoVITS/text/G2PWModel")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-root", type=Path)
    parser.add_argument("--app-root", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    if not args.python_root and not args.app_root:
        parser.error("--python-root or --app-root is required")
    if args.app_root:
        verify_g2pw(args.app_root)
    if args.python_root:
        print(stage_dictionary(args.python_root, verify_only=args.verify_only))


if __name__ == "__main__":
    main()
