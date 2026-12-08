from __future__ import annotations

import io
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
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.services.render_config_resolver import RenderConfigResolver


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
        self.load_counts: dict[tuple[str, str], int] = {}
        self.handles: dict[tuple[str, str], object] = {}
        self.reference_contexts: list[ResolvedRenderContext] = []

    def acquire_model_handle(self, *, gpt_path: str, sovits_path: str, **_kwargs):
        key = (gpt_path, sovits_path)
        if key not in self.handles:
            self.load_counts[key] = self.load_counts.get(key, 0) + 1
            outer = self

            class _Backend:
                def build_reference_context(self, resolved_context: ResolvedRenderContext, **_kw) -> ReferenceContext:
                    outer.reference_contexts.append(resolved_context)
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
                    audio = np.asarray([0.1 * segment.order_key, 0.2 * segment.order_key], dtype=np.float32)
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

            self.handles[key] = SimpleNamespace(cache_key=key, engine=_Backend())
        return self.handles[key]

    def release_model_handle(self, cache_key) -> None:
        del cache_key


def _wait_for_session_idle(client: TestClient, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = client.get("/v1/edit-session/snapshot").json()
        job = snap.get("active_job")
        if job is None or job.get("status") in {"completed", "failed", "paused", "cancelled_partial"}:
            return snap
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for render job completion.")


def test_encapsulated_preset_binding_decoupled_from_voices_json(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ("sovits_v2",)))
    config = tmp_path / "config" / "voices.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{}", encoding="utf-8")
    settings = AppSettings(
        project_root=tmp_path,
        voices_config_path=config,
        user_data_root=tmp_path / "user_data",
        managed_voices_dir=tmp_path / "storage" / "managed_voices",
    )

    app = create_app(settings=settings)
    fake_cache = _FakeModelCache()
    with TestClient(app) as client:
        app.state.model_cache = fake_cache

        # 创建两个未注册到 voices.json 的全新模型及其预设
        for mid in ("brand-new-model", "other-model"):
            assert client.post(
                "/v1/models/import-managed",
                data={"model_id": mid},
                files={
                    "gpt_file": (f"{mid}.ckpt", f"gpt-{mid}".encode()),
                    "sovits_file": (f"{mid}.pth", f"sovits-{mid}".encode()),
                },
            ).status_code == 201

        p_default = client.post(
            "/v1/models/brand-new-model/presets",
            data={
                "preset_id": "brand-new-model:default",
                "name": "默认",
                "speaker_reference_text": "第一组参考文本。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("p1.wav", _wav_bytes(amplitude=1), "audio/wav")},
        ).json()
        p_happy = client.post(
            "/v1/models/brand-new-model/presets",
            data={
                "preset_id": "happy",
                "name": "开心",
                "emotion_label": "happy",
                "speaker_reference_text": "开心参考文本。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("p2.wav", _wav_bytes(amplitude=5), "audio/wav")},
        ).json()
        client.post(
            "/v1/models/other-model/presets",
            data={
                "preset_id": "other-only",
                "name": "其它",
                "speaker_reference_text": "其它模型参考。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("p3.wav", _wav_bytes(amplitude=9), "audio/wav")},
        )

        # 1. 仅传 (model_id, preset_id) 初始化（不传 voice_id，也不在 voices.json 中）
        init_resp = client.post(
            "/v1/edit-session/initialize",
            json={
                "raw_text": "第一句。第二句。第三句。",
                "text_language": "zh",
                "model_id": "brand-new-model",
                "preset_id": "brand-new-model:default",
                "speed": 1.35,
                "top_k": 11,
            },
        )
        assert init_resp.status_code == 202, init_resp.text
        snap = _wait_for_session_idle(client)
        assert snap["session_status"] == "ready"
        assert len(snap["segments"]) == 3
        bindings = client.get("/v1/edit-session/voice-bindings").json()["items"]
        assert bindings[0]["model_id"] == "brand-new-model"
        assert bindings[0]["preset_id"] == "brand-new-model:default"
        assert bindings[0]["preset_revision"] == p_default["preset_revision"]
        assert snap["preset_resolution_map"][bindings[0]["voice_binding_id"]]["status"] == "matched"

        # 2. 跨模型传错 preset_id 被拒绝，且不污染原 snapshot
        seg2_id = snap["segments"][1]["segment_id"]
        bad_patch = client.patch(
            f"/v1/edit-session/segments/{seg2_id}/voice-binding/config",
            json={"model_id": "brand-new-model", "preset_id": "other-only"},
        )
        assert bad_patch.status_code == 400
        assert client.get("/v1/edit-session/snapshot").json()["document_version"] == snap["document_version"]

        # 3. 修改第二段采样参数后，再为第二段绑定同模型另一预设 happy
        prof_patch = client.patch(
            f"/v1/edit-session/segments/{seg2_id}/render-profile/config",
            json={"speed": 0.85, "top_k": 7},
        )
        assert prof_patch.status_code == 200, prof_patch.text

        bind_patch = client.patch(
            f"/v1/edit-session/segments/{seg2_id}/voice-binding",
            json={"model_id": "brand-new-model", "preset_id": "happy"},
        )
        assert bind_patch.status_code == 202, bind_patch.text
        after_snap = _wait_for_session_idle(client)

        # 验证采样参数未被切换预设覆盖
        profiles = client.get("/v1/edit-session/render-profiles").json()["items"]
        seg2_after = next(s for s in after_snap["segments"] if s["segment_id"] == seg2_id)
        seg2_profile = next(p for p in profiles if p["render_profile_id"] == seg2_after["render_profile_id"])
        assert seg2_profile["speed"] == 0.85
        assert seg2_profile["top_k"] == 7

        # 验证同模型仅加载 1 次（0 次模型重载）
        assert sum(fake_cache.load_counts.values()) == 1

        # 验证相邻不同预设回退到 crossfade_only
        head_doc = app.state.edit_session_repository.get_snapshot(after_snap["document_id"] and app.state.edit_session_repository.get_active_session().head_snapshot_id)
        resolver = RenderConfigResolver(model_catalog=app.state.model_catalog)
        resolved_edge = resolver.resolve_edge(snapshot=head_doc, edge_id=head_doc.edges[0].edge_id)
        assert resolved_edge.effective_boundary_strategy == "crossfade_only"

        # 4. 组级与批量绑定同样支持 (model_id, preset_id) 封装入参
        seg3_id = after_snap["segments"][2]["segment_id"]
        batch_resp = client.patch(
            "/v1/edit-session/segments/voice-binding-batch/config",
            json={
                "segment_ids": [seg3_id],
                "patch": {"model_id": "other-model", "preset_id": "other-only"},
            },
        )
        assert batch_resp.status_code == 200, batch_resp.text
        latest_bindings = client.get("/v1/edit-session/voice-bindings").json()["items"]
        assert any(b["model_id"] == "other-model" and b["preset_id"] == "other-only" for b in latest_bindings)

        # 5. POST /v1/audio/speech 走同一套预设解析链路
        class _FakeSpeechEngine:
            def __init__(self) -> None:
                self.last_request = None

            def synthesize_stream(self, prepared_request, **_kwargs):
                self.last_request = prepared_request
                return 16000, iter([np.zeros(800, dtype=np.float32)])

        fake_speech_engine = _FakeSpeechEngine()
        app.state.inference_engine = fake_speech_engine
        speech_ok = client.post(
            "/v1/audio/speech",
            json={
                "input": "测试直接合成。",
                "model_id": "brand-new-model",
                "preset_id": "happy",
            },
        )
        assert speech_ok.status_code == 200, speech_ok.text
        assert fake_speech_engine.last_request.preset_id == "happy"
        assert fake_speech_engine.last_request.preset_revision == p_happy["preset_revision"]
        assert fake_speech_engine.last_request.ref_text == "开心参考文本。"

        speech_bad = client.post(
            "/v1/audio/speech",
            json={
                "input": "跨模型错误。",
                "model_id": "brand-new-model",
                "preset_id": "other-only",
            },
        )
        assert speech_bad.status_code == 400


def test_delete_rendered_preset_and_import_new_preset_apply_changes_succeeds(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ("sovits_v2",)))
    config = tmp_path / "config" / "voices.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{}", encoding="utf-8")
    settings = AppSettings(
        project_root=tmp_path,
        voices_config_path=config,
        user_data_root=tmp_path / "user_data",
        managed_voices_dir=tmp_path / "storage" / "managed_voices",
    )

    app = create_app(settings=settings)
    fake_cache = _FakeModelCache()
    with TestClient(app) as client:
        app.state.model_cache = fake_cache
        assert client.post(
            "/v1/models/import-managed",
            data={"model_id": "m1"},
            files={
                "gpt_file": ("m1.ckpt", b"gpt-m1"),
                "sovits_file": ("m1.pth", b"sovits-m1"),
            },
        ).status_code == 201

        assert client.post(
            "/v1/models/m1/presets",
            data={
                "preset_id": "m1:default",
                "name": "默认",
                "speaker_reference_text": "默认参考文本。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("def.wav", _wav_bytes(amplitude=1), "audio/wav")},
        ).status_code == 201
        assert client.post(
            "/v1/models/m1/presets",
            data={
                "preset_id": "old-preset",
                "name": "旧预设",
                "speaker_reference_text": "旧预设参考文本。",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("old.wav", _wav_bytes(amplitude=3), "audio/wav")},
        ).status_code == 201

        # 1. 使用 old-preset 完成初始化推理（旧预设已推理）
        init_resp = client.post(
            "/v1/edit-session/initialize",
            json={
                "raw_text": "第一句。第二句。第三句。",
                "text_language": "zh",
                "model_id": "m1",
                "preset_id": "old-preset",
            },
        )
        assert init_resp.status_code == 202, init_resp.text
        snap = _wait_for_session_idle(client)
        assert snap["session_status"] == "ready"
        seg1_id, seg2_id, seg3_id = [s["segment_id"] for s in snap["segments"]]
        seg1_asset_before = snap["segments"][0]["render_asset_id"]
        seg3_asset_before = snap["segments"][2]["render_asset_id"]

        # 2. 直接删除 old-preset 并导入新预设 new-preset
        assert client.delete("/v1/models/m1/presets/old-preset").status_code == 200
        p_new = client.post(
            "/v1/models/m1/presets",
            data={
                "preset_id": "new-preset",
                "name": "新预设",
                "speaker_reference_text": "新预设参考文本！",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("new.wav", _wav_bytes(amplitude=7), "audio/wav")},
        ).json()

        # 3. 仅将第 2 段切换为 new-preset 并同时调整速度（第 1、3 段仍保留已就绪旧预设），apply-changes 必须成功
        partial_apply = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "document_id": snap["document_id"],
                "base_document_version": snap["document_version"],
                "segment_ops": [
                    {
                        "op": "update",
                        "segment_id": seg2_id,
                        "binding": {
                            "model_id": "m1",
                            "model_revision": p_new["model_revision"],
                            "preset_id": "new-preset",
                            "preset_revision": p_new["preset_revision"],
                        },
                        "render_profile": {"speed": 1.15},
                    }
                ],
                "trigger_render": True,
            },
        )
        assert partial_apply.status_code == 200, partial_apply.text
        snap2 = _wait_for_session_idle(client)
        assert snap2["session_status"] == "ready"
        assert snap2["segments"][0]["render_asset_id"] == seg1_asset_before
        assert snap2["segments"][2]["render_asset_id"] == seg3_asset_before
        assert snap2["segments"][1]["render_asset_id"] != snap["segments"][1]["render_asset_id"]
        assert any(
            ctx.preset_id == "new-preset" and ctx.reference_text == "新预设参考文本！"
            for ctx in fake_cache.reference_contexts
        )

        # 4. 仍指向已删旧预设的第 1 段直接请求单段重推理应被明确拒绝（不静默用错预设）
        bad_rerender = client.post(f"/v1/edit-session/segments/{seg1_id}/rerender")
        assert bad_rerender.status_code == 404

        # 5. 将全局默认切换为 new-preset 并应用到全部段，apply-changes 同样成功
        global_apply = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "document_id": snap2["document_id"],
                "base_document_version": snap2["document_version"],
                "default_config_patch": {
                    "voice_binding": {
                        "model_id": "m1",
                        "model_revision": p_new["model_revision"],
                        "preset_id": "new-preset",
                        "preset_revision": p_new["preset_revision"],
                    }
                },
                "apply_default_to_all": True,
                "trigger_render": True,
            },
        )
        assert global_apply.status_code == 200, global_apply.text
        snap3 = _wait_for_session_idle(client)
        assert snap3["session_status"] == "ready"
        assert snap3["segments"][0]["render_asset_id"] != seg1_asset_before
        assert snap3["segments"][2]["render_asset_id"] != seg3_asset_before
