from __future__ import annotations

import io
import json
import logging
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import wave

from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.schemas.edit_session import RenderJobResponse
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore, sha256_bytes


def _wav_bytes(sample_rate: int = 24000, frames: int = 1200) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(b"\x02\x00" * frames)
    return buf.getvalue()


def _timeline_manifest_bytes(project_id: str = "p-m7") -> bytes:
    return json.dumps(
        {
            "timeline_manifest_id": "tl-m7-1",
            "document_id": project_id,
            "document_version": 1,
            "timeline_version": 1,
            "sample_rate": 24000,
            "playable_sample_span": [0, 1200],
            "block_entries": [
                {
                    "block_asset_id": "block-m7-1",
                    "segment_ids": ["seg-1", "seg-2"],
                    "start_sample": 0,
                    "end_sample": 1200,
                    "audio_sample_count": 1200,
                    "audio_url": "/v1/edit-session/assets/blocks/block-m7-1/audio",
                }
            ],
            "segment_entries": [],
            "edge_entries": [],
            "markers": [],
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _seed_store_assets(store: EditAssetStore, wav: bytes, project_id: str = "p-m7") -> None:
    for path in (
        store.segment_asset_path("seg-audio-1"),
        store.segment_asset_path("seg-audio-2"),
        store.block_asset_path("block-m7-1"),
    ):
        path.mkdir(parents=True, exist_ok=True)
        (path / "audio.wav").write_bytes(wav)
    tl_dir = store.timeline_manifest_path("tl-m7-1")
    tl_dir.mkdir(parents=True, exist_ok=True)
    (tl_dir / "manifest.json").write_bytes(_timeline_manifest_bytes(project_id))


def _rich_payload(project_id: str = "p-m7", *, include_blobs: bool = False) -> tuple[dict, bytes]:
    wav = _wav_bytes()
    wav_digest = sha256_bytes(wav)
    tl_bytes = _timeline_manifest_bytes(project_id)
    tl_digest = sha256_bytes(tl_bytes)
    draft_payload = {
        "schemaVersion": 1,
        "documentId": project_id,
        "baseSnapshotId": f"{project_id}-head-1",
        "inputRevision": 2,
        "parameterPatch": {"renderProfile": {"speed": 1.15}, "voiceBinding": {}, "edge": {}},
        "stagedOrder": ["seg-2", "seg-1"],
        "segmentTextDrafts": {
            "seg-1": {
                "segmentId": "seg-1",
                "stem": "局部文本草稿",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
                "terminal_source": "original",
            }
        },
        "inputDraft": {
            "text": "第一句。第二句。",
            "draftRevision": 2,
            "source": "manual",
            "referenceDraft": {"voice_id": "v1", "ref_source": "preset"},
        },
        "updatedAt": "2026-11-21T00:00:00Z",
    }
    blobs = [{"sha256": wav_digest, "data": wav}, {"sha256": tl_digest, "data": tl_bytes}] if include_blobs else []
    payload = {
        "project": {
            "project_id": project_id,
            "workspace_id": None,
            "head_snapshot_id": f"{project_id}-head-1",
            "baseline_snapshot_id": None,
            "timeline_manifest_id": "tl-m7-1",
            "draft_payload": draft_payload,
            "model_identity": {"model_id": "m-gsv", "model_revision": "r1", "preset_id": "m-gsv:default", "preset_revision": "pr1"},
            "model_resolution_status": "exact",
        },
        "snapshots": [
            {
                "snapshot_id": f"{project_id}-head-1",
                "kind": "head",
                "revision": 1,
                "config": {
                    "default_render_profile_id": "rp-1",
                    "default_voice_binding_id": "vb-1",
                    "timeline_manifest_id": "tl-m7-1",
                    "block_ids": ["block-m7-1"],
                    "render_profiles": [{"render_profile_id": "rp-1", "scope": "session", "name": "default"}],
                    "voice_bindings": [{"voice_binding_id": "vb-1", "scope": "session", "voice_id": "v1", "model_key": "m-gsv", "model_id": "m-gsv", "model_revision": "r1", "preset_id": "m-gsv:default", "preset_revision": "pr1"}],
                    "groups": [{"group_id": "g-1", "name": "default", "render_profile_id": "rp-1", "voice_binding_id": "vb-1"}],
                },
                "segments": [
                    {
                        "segment_id": "seg-1",
                        "position": 0,
                        "group_id": "g-1",
                        "text": {"stem": "第一句", "terminal_raw": "。", "terminal_closer_suffix": "", "terminal_source": "original", "text_language": "zh"},
                        "binding": {"render_profile_id": "rp-1", "voice_binding_id": "vb-1", "model_id": "m-gsv", "model_revision": "r1", "preset_id": "m-gsv:default", "preset_revision": "pr1"},
                        "parameters": {},
                        "status": {"render_status": "ready", "render_version": 1, "segment_revision": 1},
                        "formal_asset_id": "seg-audio-1",
                    },
                    {
                        "segment_id": "seg-2",
                        "position": 1,
                        "group_id": "g-1",
                        "text": {"stem": "第二句", "terminal_raw": "。", "terminal_closer_suffix": "", "terminal_source": "original", "text_language": "zh"},
                        "binding": {"render_profile_id": "rp-1", "voice_binding_id": "vb-1", "model_id": "m-gsv", "model_revision": "r1", "preset_id": "m-gsv:default", "preset_revision": "pr1"},
                        "parameters": {},
                        "status": {"render_status": "ready", "render_version": 1, "segment_revision": 1},
                        "formal_asset_id": "seg-audio-2",
                    },
                ],
                "edges": [
                    {
                        "edge_id": "edge-1",
                        "position": 0,
                        "from_segment_id": "seg-1",
                        "to_segment_id": "seg-2",
                        "policy": {
                            "pause_duration_seconds": 0.3,
                            "boundary_strategy": "latent_overlap_then_equal_power_crossfade",
                            "effective_boundary_strategy": "latent_overlap_then_equal_power_crossfade",
                        },
                        "status": {"edge_status": "ready", "edge_version": 1},
                    }
                ],
                "groups": [{"group_id": "g-1", "position": 0, "binding": {"voice_binding_id": "vb-1"}, "parameters": {"render_profile_id": "rp-1"}}],
            }
        ],
        "assets": [
            {"asset_id": "seg-audio-1", "kind": "formal", "role": "segment", "blob_sha256": wav_digest if include_blobs else None, "media_type": "audio/wav", "codec": "pcm_s16le", "byte_count": len(wav) if include_blobs else 0, "ready": int(include_blobs), "metadata": {}},
            {"asset_id": "seg-audio-2", "kind": "formal", "role": "segment", "blob_sha256": wav_digest if include_blobs else None, "media_type": "audio/wav", "codec": "pcm_s16le", "byte_count": len(wav) if include_blobs else 0, "ready": int(include_blobs), "metadata": {}},
            {"asset_id": "block-m7-1", "kind": "formal", "role": "block", "blob_sha256": wav_digest if include_blobs else None, "media_type": "audio/wav", "codec": "pcm_s16le", "byte_count": len(wav) if include_blobs else 0, "ready": int(include_blobs), "metadata": {}},
            {"asset_id": "tl-m7-1", "kind": "timeline", "role": "timeline", "blob_sha256": tl_digest if include_blobs else None, "media_type": "application/json", "codec": "json", "byte_count": len(tl_bytes) if include_blobs else 0, "ready": int(include_blobs), "metadata": {}},
        ],
        "references": [],
        "asset_refs": [
            {"owner_type": "segment", "owner_id": "seg-1", "asset_id": "seg-audio-1", "purpose": "formal"},
            {"owner_type": "segment", "owner_id": "seg-2", "asset_id": "seg-audio-2", "purpose": "formal"},
            {"owner_type": "snapshot", "owner_id": f"{project_id}-head-1", "asset_id": "block-m7-1", "purpose": "block"},
            {"owner_type": "project", "owner_id": project_id, "asset_id": "tl-m7-1", "purpose": "timeline"},
        ],
        "blobs": blobs,
    }
    return payload, wav


def test_m7_full_lifecycle_e2e_cross_dir_gc_and_resave(test_app_settings, tmp_path):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    neo_a = dir_a / "demo.neo"
    neo_b = dir_b / "moved.neo"
    payload, wav = _rich_payload("p-m7", include_blobs=False)

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        class AvailableCatalog:
            def resolve(self, **kwargs):
                assert kwargs["model_id"] == "m-gsv"
                return SimpleNamespace(model_id="m-gsv", model_revision="r1"), SimpleNamespace(preset_id="m-gsv:default", preset_revision="pr1")
        application.state.model_catalog = AvailableCatalog()
        created = client.post("/v1/projects/new", json={"project_id": "p-m7"})
        assert created.status_code == 201
        _seed_store_assets(application.state.edit_asset_store, wav, "p-model-m7")

        saved = client.post("/v1/projects/save", json={"payload": payload, "target": str(neo_a)})
        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 1
        assert saved.json()["target_path"] == str(neo_a.resolve())

        closed = client.post("/v1/projects/close")
        assert closed.status_code == 200
        assert closed.json()["workspace_id"] is None
        assert closed.json()["capability"]["edit"] is True
        assert closed.json()["model_resolution_status"] == "exact"

        # Wipe active store/session before moving to verify clean cross-dir open restores assets.
        application.state.edit_session_repository.clear()
        application.state.edit_asset_store.clear_all()
        neo_b.write_bytes(neo_a.read_bytes())
        neo_a.unlink()

        opened = client.post("/v1/projects/open", json={"path": str(neo_b)})
        assert opened.status_code == 200
        assert opened.json()["target_path"] == str(neo_b.resolve())
        restored_draft = opened.json()["project"]["draft_payload"]
        assert restored_draft["parameterPatch"]["renderProfile"]["speed"] == 1.15
        assert restored_draft["stagedOrder"] == ["seg-2", "seg-1"]
        assert "seg-1" in restored_draft["segmentTextDrafts"]
        assert restored_draft["inputDraft"]["text"] == "第一句。第二句。"

        snap_res = client.get("/v1/edit-session/snapshot")
        assert snap_res.status_code == 200
        assert snap_res.json()["document_id"] == "p-m7"
        assert len(snap_res.json()["segments"]) == 2

        # Run formal GC and confirm block audio survives and serves over HTTP.
        referenced = application.state.edit_session_repository.collect_referenced_asset_ids().as_relative_asset_paths()
        gc_report = application.state.project_session_service.collect_unreferenced_formal_assets(
            referenced, asset_store=application.state.edit_asset_store
        )
        assert not any("block-m7-1" in str(p) for p in gc_report.deleted_asset_paths)

        block_audio = client.get("/v1/edit-session/assets/blocks/block-m7-1/audio")
        assert block_audio.status_code == 200
        assert block_audio.content == wav

        resaved = client.post("/v1/projects/save", json={"payload": payload})
        assert resaved.status_code == 200
        assert resaved.json()["save_revision"] == 2
        assert ProjectStore(neo_b).read_save_revision() == 2


def test_m7_model_resolution_degraded_relocated_and_incompatible(test_app_settings, tmp_path):
    gpt_file = tmp_path / "weights" / "model.ckpt"
    sovits_file = tmp_path / "weights" / "model.pth"
    gpt_file.parent.mkdir(parents=True)
    gpt_file.write_bytes(b"gpt-weights-m7")
    sovits_file.write_bytes(b"sovits-weights-m7")
    gpt_hash = sha256_bytes(b"gpt-weights-m7")
    sovits_hash = sha256_bytes(b"sovits-weights-m7")

    model_neo = tmp_path / "model-check.neo"
    copy_neo = tmp_path / "model-copy.neo"
    disk_payload, wav = _rich_payload("p-model-m7", include_blobs=True)
    disk_payload["project"]["model_identity"] = {
        "model_id": "m-gsv",
        "model_revision": f"{gpt_hash}:{sovits_hash}",
        "preset_id": "m-gsv:default",
        "preset_revision": "pr1",
        "gpt_content_sha256": gpt_hash,
        "sovits_content_sha256": sovits_hash,
    }
    disk_payload["snapshots"][0]["config"]["voice_bindings"][0].update(disk_payload["project"]["model_identity"])
    ProjectStore(model_neo).save(disk_payload)
    http_payload, _ = _rich_payload("p-model-m7", include_blobs=False)

    class MissingCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("missing model")

    class RelocatedCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("moved model")

        def list_tree(self):
            return [
                SimpleNamespace(
                    model=SimpleNamespace(
                        model_id="m-moved",
                        model_revision=f"{gpt_hash}:{sovits_hash}",
                        version_status="active",
                        gpt_content_sha256=gpt_hash,
                        sovits_content_sha256=sovits_hash,
                        gpt_path_hint=str(gpt_file),
                        sovits_path_hint=str(sovits_file),
                        capabilities=("cpu",),
                    ),
                    presets=[SimpleNamespace(preset_id="m-gsv:default", preset_revision="pr1", model_revision=f"{gpt_hash}:{sovits_hash}")],
                )
            ]

    class IncompatibleCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise ValueError("incompatible model family")

        def get_model(self, model_id: str):
            return SimpleNamespace(model_id=model_id, version_status="incompatible")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        _seed_store_assets(application.state.edit_asset_store, wav, "p-model-m7")
        application.state.model_catalog = MissingCatalog()
        opened_ro = client.post("/v1/projects/open", json={"path": str(model_neo)})
        assert opened_ro.status_code == 200
        assert opened_ro.json()["model_resolution_status"] == "read_only_degraded"
        assert opened_ro.json()["capability"] == {
            "play": True, "export": True, "edit": False, "render": False, "boundary": False
        }
        blocked_save = client.post("/v1/projects/save", json={"payload": http_payload})
        assert blocked_save.status_code == 423
        assert blocked_save.json()["error"]["code"] == "READ_ONLY_DEGRADED"

        saved_as = client.post("/v1/projects/save-as", json={"payload": http_payload, "target": str(copy_neo)})
        assert saved_as.status_code == 200
        assert copy_neo.is_file()

        application.state.model_catalog = RelocatedCatalog()
        opened_reloc = client.post("/v1/projects/open", json={"path": str(model_neo)})
        assert opened_reloc.status_code == 200
        assert opened_reloc.json()["model_resolution_status"] == "exact"
        assert opened_reloc.json()["capability"]["edit"] is True
        assert opened_reloc.json()["project"]["diagnostics_json"]["code"] == "MODEL_RELOCATED"

        application.state.model_catalog = IncompatibleCatalog()
        opened_incompat = client.post("/v1/projects/open", json={"path": str(model_neo)})
        assert opened_incompat.status_code == 200
        assert opened_incompat.json()["model_resolution_status"] == "incompatible"
        assert opened_incompat.json()["capability"]["edit"] is False
        blocked_incompat_save = client.post("/v1/projects/save", json={"payload": http_payload})
        assert blocked_incompat_save.status_code == 423
        assert blocked_incompat_save.json()["error"]["code"] == "READ_ONLY_DEGRADED"


def test_m7_fault_matrix_and_structured_error_logs(test_app_settings, tmp_path, monkeypatch):
    demo_neo = tmp_path / "fault-demo.neo"
    corrupt_neo = tmp_path / "corrupt.neo"
    payload, wav = _rich_payload("p-fault", include_blobs=False)

    captured_messages: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_messages.append(record.getMessage())

    project_logger = logging.getLogger("backend.app.api.routers.projects")
    list_handler = _ListHandler(level=logging.WARNING)
    project_logger.addHandler(list_handler)
    application = create_app(settings=test_app_settings)

    try:
        with TestClient(application) as client:
            _seed_store_assets(application.state.edit_asset_store, wav, "p-model-m7")
            saved = client.post("/v1/projects/save", json={"payload": payload, "target": str(demo_neo)})
            assert saved.status_code == 200
            assert saved.json()["save_revision"] == 1
            wid = saved.json()["workspace_id"]

            # 1. Missing .neo path returns stable validation error envelope
            r_missing = client.post("/v1/projects/open", json={"path": str(tmp_path / "nope.neo")})
            assert r_missing.status_code == 400
            assert r_missing.json()["error"]["code"] == "PROJECT_INVALID_REQUEST"

            # 2. PROJECT_INVALID_REQUEST (invalid payload + directory traversal id)
            r_invalid = client.post("/v1/projects/save", json={"payload": {}})
            assert r_invalid.status_code == 400
            assert r_invalid.json()["error"]["code"] == "PROJECT_INVALID_REQUEST"
            bad_id_payload, _ = _rich_payload("../escape", include_blobs=False)
            r_traversal = client.post("/v1/projects/save", json={"payload": bad_id_payload, "target": str(demo_neo)})
            assert r_traversal.status_code == 400
            assert r_traversal.json()["error"]["code"] == "PROJECT_INVALID_REQUEST"

            # 3. NEO_TARGET_BUSY (.neo.partial present) + crash recovery clears it
            partial = demo_neo.with_name(demo_neo.name + ".partial")
            partial.write_bytes(b"leftover partial")
            r_partial = client.post("/v1/projects/save", json={"payload": payload})
            assert r_partial.status_code == 409
            assert r_partial.json()["error"]["code"] == "NEO_TARGET_BUSY"
            recovery = application.state.project_session_service.recover_workspace_on_startup()
            assert recovery["status"] == "partial_cleaned"
            r_recovered_save = client.post("/v1/projects/save", json={"payload": payload})
            assert r_recovered_save.status_code == 200
            assert r_recovered_save.json()["save_revision"] == 2

            # 4. NEO_WRITE_BUSY (writer lock held by another service instance)
            peer = ProjectSessionService(user_data_root=test_app_settings.user_data_root, workspace_id=wid)
            with peer._workspace_write_lock():
                r_busy = client.post("/v1/projects/save", json={"payload": payload})
                assert r_busy.status_code == 409
                assert r_busy.json()["error"]["code"] == "NEO_WRITE_BUSY"

            # 5. ACTIVE_JOB_CONFLICT (active job running blocks open and close)
            runtime = application.state.edit_session_runtime
            runtime.start_job(RenderJobResponse(job_id="job-m7", document_id="p-fault", status="rendering"))
            r_job_open = client.post("/v1/projects/open", json={"path": str(demo_neo)})
            assert r_job_open.status_code == 409
            assert r_job_open.json()["error"]["code"] == "ACTIVE_JOB_CONFLICT"
            r_job_close = client.post("/v1/projects/close")
            assert r_job_close.status_code == 409
            assert r_job_close.json()["error"]["code"] == "ACTIVE_JOB_CONFLICT"
            runtime.update_job("job-m7", status="completed")

            # 6. NEO_HASH_MISMATCH (corrupted BLOB byte preserving byte_count inside .neo)
            corrupt_neo.write_bytes(demo_neo.read_bytes())
            conn = sqlite3.connect(corrupt_neo)
            try:
                row = conn.execute("SELECT sha256, data FROM blobs WHERE length(data) > 0 LIMIT 1").fetchone()
                assert row is not None
                orig = bytes(row[1])
                tampered = bytes([orig[0] ^ 0xFF]) + orig[1:]
                conn.execute("UPDATE blobs SET data = ? WHERE sha256 = ?", (tampered, row[0]))
                conn.commit()
            finally:
                conn.close()
            r_hash = client.post("/v1/projects/open", json={"path": str(corrupt_neo)})
            assert r_hash.status_code == 422
            assert r_hash.json()["error"]["code"] == "NEO_HASH_MISMATCH"

            # 7. NEO_STORAGE_ERROR (disk write failure keeps prior valid demo.neo intact)
            def fail_save(self_store, *args, **kwargs):
                del self_store, args, kwargs
                raise OSError("disk full simulated")

            monkeypatch.setattr(ProjectStore, "save", fail_save)
            r_disk = client.post("/v1/projects/save", json={"payload": payload})
            assert r_disk.status_code == 500
            assert r_disk.json()["error"]["code"] == "NEO_STORAGE_ERROR"
            monkeypatch.undo()

            # Prior valid .neo remains intact at revision 2.
            assert ProjectStore(demo_neo).read_save_revision() == 2
    finally:
        project_logger.removeHandler(list_handler)

    # Assert S3 §10 required log fields on every emitted fault record.
    project_logs = [msg for msg in captured_messages if "project_action_failed" in msg]
    assert len(project_logs) >= 9
    for msg in project_logs:
        for required_key in ("request_id=", "project_id=", "save_revision=", "phase=", "error_code="):
            assert required_key in msg
