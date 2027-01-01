"""Unit tests for content-hash build cache, minimal diff online updater, and GitHub push gate."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import pytest


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_cache = _load_module("build_cache", "build_cache.py")
minimal_update = _load_module("prepare_minimal_online_update", "prepare-minimal-online-update.py")
push_github = _load_module("push_online_update_github", "push-online-update-github.py")


def _make_fake_portable(root: Path, release_id: str, versions: dict[str, str], app_core_content: str) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    current = {
        "schemaVersion": 1,
        "distributionKind": "portable",
        "channel": "stable",
        "releaseId": release_id,
        "packages": {pkg: {"version": ver} for pkg, ver in versions.items()},
        "paths": {"userDataRoot": "./data", "exportsRoot": "./exports"},
    }
    (root / "state" / "current.json").write_text(json.dumps(current), encoding="utf-8")

    files_by_pkg = {
        "bootstrap": {"NeoTTS.exe": "boot-bin"},
        "update-agent": {"NeoTTSUpdateAgent.exe": "agent-bin"},
        "shell": {"NeoTTSApp.exe": "shell-bin"},
        "app-core": {"backend/main.py": app_core_content, "frontend-dist/index.html": "<html></html>"},
        "runtime": {"runtime/python/python.exe": "py-bin"},
        "models": {"models/model.bin": "m-bin"},
        "pretrained-models": {"pretrained_models/pm.bin": "pm-bin"},
    }
    for pkg, rel_map in files_by_pkg.items():
        pkg_dir = root / "packages" / pkg / versions[pkg]
        for rel, text in rel_map.items():
            target = pkg_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")


def test_build_cache_ignores_mtime_and_detects_content_and_output_drift(tmp_path: Path):
    src_dir = tmp_path / "src"
    out_dir = tmp_path / "dist"
    meta_dir = tmp_path / "meta"
    src_dir.mkdir()
    out_dir.mkdir()
    src_file = src_dir / "app.ts"
    out_file = out_dir / "app.js"
    src_file.write_text("console.log(1)", encoding="utf-8")
    out_file.write_text("compiled-1", encoding="utf-8")

    build_cache.record_step(meta_dir, "desktop", [src_dir], [out_dir], tmp_path, build_cache.DEFAULT_EXCLUDES, [])

    # 仅修改 mtime 不改内容，应命中缓存
    os.utime(src_file, (src_file.stat().st_atime, src_file.stat().st_mtime + 3600))
    ok, info = build_cache.check_step(meta_dir, "desktop", [src_dir], [out_dir], tmp_path, build_cache.DEFAULT_EXCLUDES, [])
    assert ok and info["reason"] == "hit"

    # 输出文件被篡改，应触发 output-drifted
    out_file.write_text("tampered", encoding="utf-8")
    ok, info = build_cache.check_step(meta_dir, "desktop", [src_dir], [out_dir], tmp_path, build_cache.DEFAULT_EXCLUDES, [])
    assert not ok and info["reason"] == "output-drifted"

    # 恢复输出并修改源码，应触发 input-changed
    out_file.write_text("compiled-1", encoding="utf-8")
    src_file.write_text("console.log(2)", encoding="utf-8")
    ok, info = build_cache.check_step(meta_dir, "desktop", [src_dir], [out_dir], tmp_path, build_cache.DEFAULT_EXCLUDES, [])
    assert not ok and info["reason"] == "input-changed"


def test_minimal_online_update_packages_only_changed_layers_and_enforces_gate(tmp_path: Path):
    base_root = tmp_path / "base"
    target_root = tmp_path / "target"
    _make_fake_portable(
        base_root,
        "v0.2.4",
        {
            "bootstrap": "0.2.4",
            "update-agent": "0.2.4",
            "shell": "v0.2.4",
            "app-core": "v0.2.4",
            "runtime": "py311-cu128-v2",
            "models": "builtin-v1",
            "pretrained-models": "support-v2",
        },
        app_core_content="v1",
    )
    _make_fake_portable(
        target_root,
        "v0.2.5",
        {
            "bootstrap": "0.2.5",
            "update-agent": "0.2.5",
            "shell": "v0.2.5",
            "app-core": "v0.2.5",
            "runtime": "py311-cu128-v2",
            "models": "builtin-v1",
            "pretrained-models": "support-v2",
        },
        app_core_content="v2-changed",
    )

    report = minimal_update.compute_diff_report(base_root, target_root, force_include=set(), full=False)
    assert report["layers"]["app-core"]["action"] == "package"
    assert report["layers"]["shell"]["action"] == "skip-unchanged"
    assert report["layers"]["bootstrap"]["action"] == "skip-unchanged"
    assert report["layers"]["runtime"]["action"] == "require-runtime"

    snapshot = minimal_update.build_online_snapshot(report, tmp_path / "online", min_bootstrap_version="0.2.4")
    manifest = json.loads((snapshot / "releases" / "v0.2.5" / "manifest.json").read_text(encoding="utf-8"))
    assert list(manifest["packages"].keys()) == ["app-core"]
    assert "py311-cu128-v2" in manifest["requirements"]["runtime"]
    assert "py311-cu118-v2" in manifest["requirements"]["runtime"]
    assert "v0.2.4" in manifest["requirements"]["shell"]

    # 未写入 .acceptance-passed.json 前必须拒绝推送
    with pytest.raises(RuntimeError, match="acceptance gate missing"):
        push_github.validate_snapshot_and_gate(snapshot, skip_acceptance_check=False)

    # 写入有效门禁后应通过校验并产出扁平资产
    gate = {
        "schemaVersion": 1,
        "status": "passed",
        "targetReleaseId": "v0.2.5",
        "snapshotSha256": push_github.compute_snapshot_digest(snapshot),
    }
    (snapshot / ".acceptance-passed.json").write_text(json.dumps(gate), encoding="utf-8")
    latest, validated_manifest = push_github.validate_snapshot_and_gate(snapshot, skip_acceptance_check=False)
    flat_dir = tmp_path / "flat"
    flat_dir.mkdir()
    assets = push_github.prepare_flat_assets(snapshot, latest, validated_manifest, flat_dir)
    names = {p.name for p in assets}
    assert {"latest.json", "manifest.json", "pkg__app-core__v0.2.5.zip", "SHA256SUMS.txt"}.issubset(names)
