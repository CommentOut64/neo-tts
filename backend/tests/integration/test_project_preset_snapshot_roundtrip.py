from __future__ import annotations

import io
import json
import sqlite3
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import torch
from fastapi.testclient import TestClient

from backend.app.core.settings import AppSettings
from backend.app.inference.editable_types import (
    BoundaryAssetPayload,
    ReferenceContext,
    ResolvedRenderContext,
    SegmentRenderAssetPayload,
    build_boundary_asset_id,
)
from backend.app.main import create_app
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    DocumentSnapshot,
    EditableSegment,
    ReferenceBindingOverride,
    RenderProfile,
    VoiceBinding,
)
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore, sha256_bytes
from backend.app.services.render_config_resolver import RenderConfigResolver, load_workspace_preset_snapshot
from backend.app.services.session_reference_asset_service import SessionReferenceAssetService


def _wav_bytes(*, duration_ms: int = 400, sample_rate: int = 16000, amplitude: int = 1) -> bytes:
    frames = int(sample_rate * duration_ms / 1000)
    sample = int(amplitude & 0x7F).to_bytes(2, "little", signed=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(sample * frames)
    return buf.getvalue()


class _FakeModelCache:
    def __init__(self) -> None:
        self.contexts: list[ResolvedRenderContext] = []

    def acquire_model_handle(self, *, gpt_path: str, sovits_path: str, **_kwargs):
        outer = self

        class _Backend:
            def build_reference_context(self, resolved_context: ResolvedRenderContext, **_kw) -> ReferenceContext:
                outer.contexts.append(resolved_context)
                return ReferenceContext(
                    reference_context_id=f"ctx-{resolved_context.preset_id}",
                    voice_id=resolved_context.voice_id,
                    model_id=resolved_context.model_key,
                    reference_audio_path=resolved_context.reference_audio_path or "",
                    reference_text=resolved_context.reference_text or "",
                    reference_language=resolved_context.reference_language or "zh",
                    reference_semantic_tokens=np.asarray([1, 2, 3], dtype=np.int64),
                    reference_spectrogram=torch.ones((1, 3, 3), dtype=torch.float32),
                    reference_speaker_embedding=torch.ones((1, 4), dtype=torch.float32),
                    inference_config_fingerprint="fp",
                    inference_config={"margin_frame_count": 0, "speed": resolved_context.speed},
                )

            def render_segment_base(self, segment, context, **_kw) -> SegmentRenderAssetPayload:
                audio = np.asarray([0.1, 0.2], dtype=np.float32)
                return SegmentRenderAssetPayload(
                    render_asset_id=f"render-{segment.segment_id}-{segment.render_version + 1}",
                    segment_id=segment.segment_id,
                    render_version=segment.render_version + 1,
                    semantic_tokens=[1, 2],
                    phone_ids=[11, 12],
                    decoder_frame_count=1,
                    audio_sample_count=len(audio),
                    left_margin_sample_count=0,
                    core_sample_count=len(audio),
                    right_margin_sample_count=0,
                    left_margin_audio=np.zeros(0, dtype=np.float32),
                    core_audio=audio,
                    right_margin_audio=np.zeros(0, dtype=np.float32),
                    trace=None,
                )

            def render_boundary_asset(self, left_asset, right_asset, edge, context, **_kw) -> BoundaryAssetPayload:
                audio = np.asarray([0.05], dtype=np.float32)
                return BoundaryAssetPayload(
                    boundary_asset_id=build_boundary_asset_id(
                        left_segment_id=edge.left_segment_id,
                        left_render_version=left_asset.render_version,
                        right_segment_id=edge.right_segment_id,
                        right_render_version=right_asset.render_version,
                        edge_version=edge.edge_version + 1,
                        boundary_strategy=edge.boundary_strategy,
                    ),
                    left_segment_id=edge.left_segment_id,
                    left_render_version=left_asset.render_version,
                    right_segment_id=edge.right_segment_id,
                    right_render_version=right_asset.render_version,
                    edge_version=edge.edge_version + 1,
                    boundary_strategy=edge.boundary_strategy,
                    boundary_sample_count=len(audio),
                    boundary_audio=audio,
                    trace=None,
                )

        return SimpleNamespace(cache_key=(gpt_path, sovits_path), engine=_Backend())

    def release_model_handle(self, cache_key) -> None:
        del cache_key


def _make_settings(root: Path, *, user_data_root: Path | None = None) -> AppSettings:
    config = root / "config" / "voices.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{}", encoding="utf-8")
    return AppSettings(
        project_root=root,
        voices_config_path=config,
        user_data_root=user_data_root or (root / "user_data"),
        managed_voices_dir=root / "storage" / "managed_voices",
        edit_session_db_file=root / "storage" / "edit_session" / "session.db",
        edit_session_assets_dir=root / "storage" / "edit_session" / "assets",
        edit_session_exports_dir=root / "storage" / "edit_session" / "exports",
    )


def _wait_idle(client: TestClient, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = client.get("/v1/edit-session/snapshot").json()
        job = snap.get("active_job")
        if job is None or job.get("status") in {"completed", "failed", "paused", "cancelled_partial"}:
            return snap
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for render job completion.")


def test_multimodel_preset_snapshot_roundtrip_and_global_mutation_survival(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ("sovits_v2",)))
    shared_user_data = tmp_path / "shared_user_data"
    src_root = tmp_path / "src_app"
    src_settings = _make_settings(src_root, user_data_root=shared_user_data)

    neo_target = tmp_path / "multi_preset_project.neo"
    shared_audio_bytes = _wav_bytes(duration_ms=420, amplitude=3)
    sad_audio_bytes = _wav_bytes(duration_ms=520, amplitude=7)

    app1 = create_app(settings=src_settings)
    with TestClient(app1) as client1:
        app1.state.model_cache = _FakeModelCache()
        for mid in ("m1", "m2"):
            assert client1.post(
                "/v1/models/import-managed",
                data={"model_id": mid},
                files={
                    "gpt_file": (f"{mid}.ckpt", f"gpt-{mid}".encode()),
                    "sovits_file": (f"{mid}.pth", f"sovits-{mid}".encode()),
                },
            ).status_code == 201

        p1_default = client1.post(
            "/v1/models/m1/presets",
            data={
                "preset_id": "m1:default",
                "name": "默认",
                "speaker_reference_text": "模型一默认参考。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("m1_def.wav", shared_audio_bytes, "audio/wav")},
        ).json()
        # happy 与 m1:default 共用同一音频字节，检验 blobs 去重
        p1_happy = client1.post(
            "/v1/models/m1/presets",
            data={
                "preset_id": "happy",
                "name": "开心",
                "emotion_label": "happy",
                "speaker_reference_text": "模型一开心参考原文！",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("m1_happy.wav", shared_audio_bytes, "audio/wav")},
        ).json()
        client1.post(
            "/v1/models/m2/presets",
            data={
                "preset_id": "m2:default",
                "name": "M2默认",
                "speaker_reference_text": "模型二默认。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("m2_def.wav", _wav_bytes(amplitude=2), "audio/wav")},
        )
        p2_sad = client1.post(
            "/v1/models/m2/presets",
            data={
                "preset_id": "sad",
                "name": "悲伤",
                "emotion_label": "sad",
                "speaker_reference_text": "模型二悲伤参考原文。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("m2_sad.wav", sad_audio_bytes, "audio/wav")},
        ).json()

        assert client1.post(
            "/v1/edit-session/initialize",
            json={
                "raw_text": "第一句。第二句。第三句。",
                "text_language": "zh",
                "model_id": "m1",
                "preset_id": "m1:default",
            },
        ).status_code == 202
        snap1 = _wait_idle(client1)
        seg1_id, seg2_id, seg3_id = [s["segment_id"] for s in snap1["segments"]]

        assert client1.patch(
            f"/v1/edit-session/segments/{seg2_id}/voice-binding",
            json={"model_id": "m1", "preset_id": "happy"},
        ).status_code == 202
        _wait_idle(client1)

        assert client1.patch(
            f"/v1/edit-session/segments/{seg3_id}/voice-binding",
            json={"model_id": "m2", "preset_id": "sad"},
        ).status_code == 202
        snap_after = _wait_idle(client1)
        doc_id = snap_after["document_id"]
        save_payload = {
            "project": {"project_id": doc_id},
            "snapshots": [],
            "assets": [],
            "asset_refs": [],
            "blobs": [],
        }
        save_resp = client1.post(
            "/v1/projects/save-as",
            json={"payload": save_payload, "target": str(neo_target)},
        )
        assert save_resp.status_code == 200, save_resp.text
        assert neo_target.is_file()

    # 检查 .neo SQLite 表：不升 schema_version，blobs 去重，reference_entries/assets/asset_refs/used_models/used_presets 完整
    with sqlite3.connect(neo_target) as conn:
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        assert user_ver == 1
        table_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "presets" not in table_names

        identity_raw = conn.execute("SELECT model_identity_json FROM project LIMIT 1").fetchone()[0]
        identity = json.loads(identity_raw)
        assert identity["model_id"] == "m1"
        assert {m["model_id"] for m in identity["used_models"]} == {"m1", "m2"}
        assert {p["preset_id"] for p in identity["used_presets"]} == {"m1:default", "happy", "sad"}

        ref_rows = conn.execute(
            "SELECT reference_id, audio_asset_id, text_hash, language, source, status, metadata_json FROM reference_entries"
        ).fetchall()
        assert len(ref_rows) == 3
        ref_by_preset = {}
        for ref_id, audio_asset_id, text_hash, lang, source, status, meta_json in ref_rows:
            assert ref_id.startswith("preset-speaker-")
            assert status == "present"
            assert source == "preset_managed"
            meta = json.loads(meta_json)
            assert meta["reference_text"]
            assert meta["text_asset_id"].startswith("preset-ref-text-")
            ref_by_preset[meta["preset_id"]] = (audio_asset_id, meta["text_asset_id"], meta)

        # m1:default 与 happy 共用同一 audio_asset_id 与 1 份音频 blob
        assert ref_by_preset["m1:default"][0] == ref_by_preset["happy"][0]
        shared_audio_sha = sha256_bytes(shared_audio_bytes)
        blob_count = conn.execute("SELECT COUNT(*) FROM blobs WHERE sha256=?", (shared_audio_sha,)).fetchone()[0]
        assert blob_count == 1

        text_assets = conn.execute(
            "SELECT asset_id, media_type, ready FROM assets WHERE kind='reference_text'"
        ).fetchall()
        assert len(text_assets) == 3
        assert all(row[1] == "text/plain; charset=utf-8" and row[2] == 1 for row in text_assets)

        ref_closure = conn.execute(
            "SELECT owner_type, purpose FROM asset_refs WHERE owner_type IN ('reference', 'project')"
        ).fetchall()
        assert ("reference", "reference_text") in ref_closure
        assert ("project", "preset_speaker_reference") in ref_closure

    # 篡改全局库：修改 m1/happy 内容、删除 m2/sad 预设
    with TestClient(create_app(settings=src_settings)) as admin_client:
        patched = admin_client.patch(
            "/v1/models/m1/presets/happy",
            data={"speaker_reference_text": "被全局修改后的新开心文本"},
            files={"audio_file": ("new_happy.wav", _wav_bytes(amplitude=15), "audio/wav")},
        )
        assert patched.status_code == 200
        deleted = admin_client.delete("/v1/models/m2/presets/sad")
        assert deleted.status_code == 200

    # 在全新工作目录重开 .neo
    reopen_root = tmp_path / "reopen_app"
    reopen_settings = _make_settings(reopen_root, user_data_root=shared_user_data)
    app2 = create_app(settings=reopen_settings)
    fake_cache2 = _FakeModelCache()
    with TestClient(app2) as client2:
        app2.state.model_cache = fake_cache2
        open_resp = client2.post("/v1/projects/open", json={"path": str(neo_target)})
        assert open_resp.status_code == 200, open_resp.text
        opened = open_resp.json()
        # 即使全局预设被改/被删，项目不降级只读！
        assert opened["model_resolution_status"] == "exact"
        assert opened["capability"]["edit"] is True
        assert opened["capability"]["render"] is True

        snap2 = client2.get("/v1/edit-session/snapshot").json()
        res_map = snap2["preset_resolution_map"]
        status_by_preset = {v["preset_id"]: v["status"] for v in res_map.values()}
        assert status_by_preset["m1:default"] == "matched"
        assert status_by_preset["happy"] == "preset_modified_using_snapshot"
        assert status_by_preset["sad"] == "preset_missing_using_snapshot"

        # 确认使用内嵌冻结快照局部重渲染成功，且传入的是原始冻结参考音频与原文
        rerender_happy = client2.post(f"/v1/edit-session/segments/{seg2_id}/rerender")
        assert rerender_happy.status_code == 202, rerender_happy.text
        _wait_idle(client2)

        rerender_sad = client2.post(f"/v1/edit-session/segments/{seg3_id}/rerender")
        assert rerender_sad.status_code == 202, rerender_sad.text
        _wait_idle(client2)

        texts_used = [ctx.reference_text for ctx in fake_cache2.contexts]
        paths_used = [ctx.reference_audio_path for ctx in fake_cache2.contexts]
        assert "模型一开心参考原文！" in texts_used
        assert "模型二悲伤参考原文。" in texts_used
        assert all("presets" in str(p) for p in paths_used)

        # 再次保存并在第三个工作区打开，冻结快照不丢失
        resaved_neo = tmp_path / "resaved.neo"
        resave_payload = {
            "project": {"project_id": snap2["document_id"]},
            "snapshots": [],
            "assets": [],
            "asset_refs": [],
            "blobs": [],
        }
        assert client2.post(
            "/v1/projects/save-as",
            json={"payload": resave_payload, "target": str(resaved_neo)},
        ).status_code == 200

    reopen3_settings = _make_settings(tmp_path / "reopen_app_3", user_data_root=shared_user_data)
    app3 = create_app(settings=reopen3_settings)
    with TestClient(app3) as client3:
        open3 = client3.post("/v1/projects/open", json={"path": str(resaved_neo)})
        assert open3.status_code == 200
        assert open3.json()["model_resolution_status"] == "exact"
        snap3 = client3.get("/v1/edit-session/snapshot").json()
        assert {v["preset_id"]: v["status"] for v in snap3["preset_resolution_map"].values()}["sad"] == "preset_missing_using_snapshot"

    # 删除非默认模型 m2 -> 重开应识别模型缺失并降级只读
    with TestClient(create_app(settings=src_settings)) as admin_client:
        assert admin_client.delete("/v1/models/m2").status_code == 200

    app4 = create_app(settings=_make_settings(tmp_path / "reopen_app_4", user_data_root=shared_user_data))
    with TestClient(app4) as client4:
        open4 = client4.post("/v1/projects/open", json={"path": str(resaved_neo)})
        assert open4.status_code == 200
        assert open4.json()["model_resolution_status"] == "read_only_degraded"
        assert open4.json()["capability"]["edit"] is False


def test_legacy_session_override_neo_remains_compatible(tmp_path: Path):
    src_store = EditAssetStore(
        project_root=tmp_path / "src",
        assets_dir=tmp_path / "src" / "assets",
        export_root=tmp_path / "src" / "exports",
        staging_ttl_seconds=60,
    )
    src_repo = EditSessionRepository(
        project_root=tmp_path / "src",
        db_file=tmp_path / "src" / "edit.db",
    )
    src_repo.initialize_schema()

    wav_bytes = _wav_bytes()
    ref_service = SessionReferenceAssetService(assets_root=src_store.assets_root)
    ref_asset = ref_service.create_asset(
        session_id="legacy-doc",
        filename="custom.wav",
        payload=wav_bytes,
        binding_key="v1:m1",
        reference_text="历史自定义参考",
        reference_language="zh",
    )
    seg_dir = src_store.segment_asset_path("seg-a1")
    seg_dir.mkdir(parents=True, exist_ok=True)
    (seg_dir / "audio.wav").write_bytes(wav_bytes)

    tl_dir = src_store.timeline_manifest_path("tl-1")
    tl_dir.mkdir(parents=True, exist_ok=True)
    (tl_dir / "manifest.json").write_text(json.dumps({"timeline_manifest_id": "tl-1", "block_entries": []}), encoding="utf-8")

    binding = VoiceBinding(voice_binding_id="vb1", scope="session", voice_id="v1", model_key="m1")
    profile = RenderProfile(
        render_profile_id="rp1",
        scope="session",
        reference_overrides_by_binding={
            "v1:m1": ReferenceBindingOverride(
                session_reference_asset_id=ref_asset.reference_asset_id,
                reference_identity=f"legacy-doc:{ref_asset.reference_asset_id}",
                reference_audio_fingerprint=ref_asset.audio_fingerprint,
                reference_audio_path=ref_asset.audio_path,
                reference_text="历史自定义参考",
                reference_text_fingerprint=ref_asset.reference_text_fingerprint,
                reference_language="zh",
            )
        },
    )
    seg = EditableSegment(
        segment_id="seg-1",
        document_id="legacy-doc",
        order_key=1,
        stem="你好",
        text_language="zh",
        render_asset_id="seg-a1",
        render_version=1,
        voice_binding_id="vb1",
        render_profile_id="rp1",
    )
    snap = DocumentSnapshot(
        snapshot_id="head-1",
        document_id="legacy-doc",
        snapshot_kind="head",
        document_version=1,
        default_render_profile_id="rp1",
        default_voice_binding_id="vb1",
        render_profiles=[profile],
        voice_bindings=[binding],
        segments=[seg],
        timeline_manifest_id="tl-1",
    )
    src_repo.save_snapshot(snap)
    src_repo.upsert_active_session(
        ActiveDocumentState(document_id="legacy-doc", session_status="ready", head_snapshot_id="head-1")
    )

    src_project = ProjectSessionService(
        user_data_root=tmp_path / "src_proj",
        asset_store=src_store,
        edit_session_repository=src_repo,
    )
    src_ws = src_project.create_workspace(project_id="legacy-doc")
    neo_file = src_ws / "legacy-doc.neo"
    capture_payload = {
        "project": {
            "project_id": "legacy-doc",
            "head_snapshot_id": "head-1",
            "baseline_snapshot_id": None,
            "timeline_manifest_id": "tl-1",
            "draft_payload": {},
            "model_identity": {"model_id": "m1"},
            "model_resolution_status": "exact",
        },
        "snapshots": [],
        "assets": [{"asset_id": "tl-1", "kind": "timeline", "role": "timeline", "ready": 0}],
        "asset_refs": [],
        "blobs": [],
    }
    src_project.save(capture_payload, target=neo_file)

    dst_store = EditAssetStore(
        project_root=tmp_path / "dst",
        assets_dir=tmp_path / "dst" / "assets",
        export_root=tmp_path / "dst" / "exports",
        staging_ttl_seconds=60,
    )
    dst_repo = EditSessionRepository(
        project_root=tmp_path / "dst",
        db_file=tmp_path / "dst" / "edit.db",
    )
    dst_repo.initialize_schema()
    dst_project = ProjectSessionService(
        user_data_root=tmp_path / "dst_proj",
        asset_store=dst_store,
        edit_session_repository=dst_repo,
    )
    dst_project.open_project(neo_file)

    restored_head = dst_repo.get_snapshot("head-1")
    resolved = RenderConfigResolver().resolve_segment(snapshot=restored_head, segment_id="seg-1")
    assert resolved.resolved_reference is not None
    assert resolved.resolved_reference.source == "custom"
    assert resolved.resolved_reference.reference_text == "历史自定义参考"
    assert Path(resolved.resolved_reference.reference_audio_path).is_file()
