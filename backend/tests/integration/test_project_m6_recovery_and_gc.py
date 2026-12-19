from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import time
import wave

import pytest

from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.edit_session_maintenance_service import EditSessionMaintenanceService
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore


def _wav_bytes(sample_rate: int = 24000, samples: int = 120) -> bytes:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * samples)
    return buf.getvalue()


def _sample_payload(project_id: str, segment_asset_id: str) -> dict:
    wav = _wav_bytes()
    digest = hashlib.sha256(wav).hexdigest()
    return {
        "project": {
            "project_id": project_id,
            "workspace_id": None,
            "head_snapshot_id": f"{project_id}-head",
            "baseline_snapshot_id": None,
            "timeline_manifest_id": None,
            "draft_payload": {},
            "model_identity": {"model_id": "m1", "model_revision": "r1"},
            "model_resolution_status": "exact",
        },
        "snapshots": [
            {
                "snapshot_id": f"{project_id}-head",
                "kind": "head",
                "revision": 1,
                "config": {"render_profiles": [], "voice_bindings": [], "groups": []},
                "segments": [
                    {
                        "segment_id": "seg-1",
                        "position": 0,
                        "group_id": None,
                        "text": {"stem": "你好", "terminal_raw": "。", "terminal_closer_suffix": "", "terminal_source": "original", "text_language": "zh"},
                        "binding": {},
                        "parameters": {},
                        "status": {"render_status": "ready", "render_version": 1, "segment_revision": 1},
                        "formal_asset_id": segment_asset_id,
                    }
                ],
                "edges": [],
                "groups": [],
            }
        ],
        "assets": [
            {
                "asset_id": segment_asset_id,
                "kind": "formal",
                "role": "segment",
                "blob_sha256": digest,
                "media_type": "audio/wav",
                "codec": "pcm_s16le",
                "byte_count": len(wav),
                "sample_rate": 24000,
                "channels": 1,
                "duration_ms": 5,
                "ready": 1,
                "metadata": {},
            }
        ],
        "references": [],
        "asset_refs": [
            {"owner_type": "segment", "owner_id": "seg-1", "asset_id": segment_asset_id, "purpose": "formal"}
        ],
        "blobs": [{"sha256": digest, "data": wav}],
    }


def _build_repo_and_store(tmp_path: Path) -> tuple[EditSessionRepository, EditAssetStore, EditSessionRuntime]:
    repo = EditSessionRepository(project_root=tmp_path, db_file=tmp_path / "session.db")
    repo.initialize_schema()
    store = EditAssetStore(
        project_root=tmp_path,
        assets_dir=tmp_path / "assets",
        export_root=tmp_path / "exports",
        staging_ttl_seconds=60,
    )
    runtime = EditSessionRuntime()
    return repo, store, runtime


def test_crash_recovery_selects_readable_copy(tmp_path: Path):
    repo, store, runtime = _build_repo_and_store(tmp_path)
    target = tmp_path / "demo.neo"
    svc = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=repo, asset_store=store)
    svc.create_workspace(project_id="proj-m6")
    payload = _sample_payload("proj-m6", "seg-asset-1")
    rev1 = svc.save(payload, target=target)
    assert rev1 == 1

    # Subcase A: valid target + corrupt leftover .partial -> target preserved, partial removed, next save works.
    partial = target.with_name(target.name + ".partial")
    partial.write_bytes(b"not a sqlite database")

    maintenance = EditSessionMaintenanceService(
        repository=repo, asset_store=store, runtime=runtime, project_session=svc
    )
    asyncio.run(maintenance.reconcile_on_startup())

    assert target.is_file()
    assert not partial.exists()
    assert ProjectStore(target).read_save_revision() == 1
    rev2 = svc.save(_sample_payload("proj-m6", "seg-asset-1"))
    assert rev2 == 2

    # Subcase B: corrupt target + valid complete .partial -> .partial promoted safely.
    partial_store = ProjectStore(partial)
    payload_v3 = _sample_payload("proj-m6", "seg-asset-1")
    partial_store.save(payload_v3, base_save_revision=2)
    target.write_bytes(b"corrupted-target")

    asyncio.run(maintenance.reconcile_on_startup())

    assert not partial.exists()
    assert ProjectStore(target).read_save_revision() == 3


def test_gc_respects_cross_process_pin(tmp_path: Path):
    _, store, _ = _build_repo_and_store(tmp_path)
    seg_dir = store.segment_asset_path("asset-pinned")
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_audio = seg_dir / "audio.wav"
    seg_audio.write_bytes(_wav_bytes())

    orphan_dir = store.segment_asset_path("asset-orphan")
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_audio = orphan_dir / "audio.wav"
    orphan_audio.write_bytes(_wav_bytes())

    svc_a = ProjectSessionService(user_data_root=tmp_path, asset_store=store)
    svc_b = ProjectSessionService(user_data_root=tmp_path, asset_store=store)

    # Expired or dead-PID lease file must be pruned and not block GC.
    dead_lease = svc_a.pins_dir / "9999999-dead.pin.json"
    dead_lease.write_text(
        json.dumps(
            {
                "pid": 9999999,
                "asset_ids": ["asset-orphan"],
                "created_at": "2020-01-01T00:00:00Z",
                "expires_at": time.time() - 10,
            }
        ),
        encoding="utf-8",
    )

    with svc_a.pin_assets(["asset-pinned"]):
        report = svc_b.collect_unreferenced_formal_assets(set(), asset_store=store)

    assert seg_audio.exists()
    assert not orphan_audio.exists()
    assert not dead_lease.exists()
    assert any(path.name == "asset-pinned" or "asset-pinned" in str(path) for path in report.kept_asset_paths)

    # Once pin is released, subsequent GC collects asset-pinned cleanly.
    svc_b.collect_unreferenced_formal_assets(set(), asset_store=store)
    assert not seg_audio.exists()


def test_staging_write_fsync_and_path_traversal_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, store, _ = _build_repo_and_store(tmp_path)
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)

    data = b"staging-audio-payload"
    digest = hashlib.sha256(data).hexdigest()
    written = store.write_staging_bytes("job-1", "segments/seg-1/audio.wav", data, expected_sha256=digest)

    assert written.read_bytes() == data
    assert len(fsync_calls) == 1
    assert not any(p.name.endswith(".tmp") for p in written.parent.iterdir())

    # Wrong expected_sha256 rejected without creating target.
    with pytest.raises(ValueError, match="digest"):
        store.write_staging_bytes("job-1", "segments/seg-1/bad.wav", data, expected_sha256="0" * 64)
    assert not (written.parent / "bad.wav").exists()

    # Path traversal and absolute path rejected.
    with pytest.raises(ValueError):
        store.write_staging_bytes("job-1", "../escape.bin", data)
    with pytest.raises(ValueError):
        store.write_staging_bytes("job-1", str(tmp_path / "abs.bin"), data)

    # Symlink component inside staging rejected when symlink creation is allowed by OS.
    symlink_dir = store._staging_root / "job-1" / "symdir"
    symlink_dir.parent.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(exist_ok=True)
    try:
        symlink_dir.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        pytest.skip("os symlink privilege unavailable")
    with pytest.raises(ValueError, match="symlink"):
        store.write_staging_bytes("job-1", "symdir/escape.bin", data)
