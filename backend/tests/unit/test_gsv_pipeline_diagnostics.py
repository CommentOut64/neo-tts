"""S4-A1 / A2 / A4 / A5 合同测试：阶段异常透传、checkpoint 耗时、低噪双轨日志、轮转上限与跨预设边界。"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from backend.app.core.logging import _should_skip_std_logging_record
from backend.app.inference.gsv_runtime_adapter import _RuntimeObserver
from backend.app.schemas.edit_session import VoiceBinding
from backend.app.services.render_config_resolver import RenderConfigResolver
from runtime.gsv import (
    BoundaryRequest,
    Control,
    GSVRuntime,
    ModelSpec,
    ReferenceRequest,
    RenderConfig,
    RuntimeConfig,
    RuntimeDiagnosticCollector,
    RuntimeFailure,
    SegmentRequest,
    SegmentResult,
)
from runtime.gsv.acoustic import AcousticRunner
from runtime.gsv.diagnostics import configure_exception_logging, _write_exception
from runtime.gsv.errors import RuntimeDiagnostic, RuntimePhase, error_info, runtime_checkpoint
from runtime.gsv.language import LanguageResolutionService


def _write_dummy_weights(tmp_path: Path) -> ModelSpec:
    gpt = tmp_path / "dummy.ckpt"
    sovits = tmp_path / "dummy.pth"
    gpt.write_bytes(b"gpt-weights")
    sovits.write_bytes(b"sovits-weights")
    return ModelSpec(str(gpt), str(sovits))


def test_render_segment_preserves_stage_runtime_failure_without_rewriting_to_acoustic_failed(tmp_path):
    """断点 A 回归：子阶段抛出的 TEXT_FRONTEND_FAILED / SEMANTIC_FAILED 不得被改写为 ACOUSTIC_FAILED。"""
    spec = _write_dummy_weights(tmp_path)
    ref_wav = tmp_path / "ref.wav"
    ref_wav.write_bytes(b"RIFF")

    class FailingBackend:
        device = "cpu"
        dtype = "float32"
        sample_rate = 32000

        def prepare_reference(self, request, control=None, observer=None):
            return {"semantic": [1, 2], "phones": [3, 4], "spectrogram": None, "speaker": None, "bert": None, "text": "hi"}

        def render_segment(self, request, features, config, control=None, observer=None):
            if request.segment_id == "seg-text":
                raise RuntimeFailure(error_info("TEXT_FRONTEND_FAILED", checkpoint="text.g2p", message="G2P failed.", control=control))
            if request.segment_id == "seg-sem":
                raise RuntimeFailure(error_info("SEMANTIC_FAILED", checkpoint="semantic.decode", message="GPT failed.", control=control))
            raise ZeroDivisionError("unexpected bug")

        def close(self):
            pass

    rt = GSVRuntime(RuntimeConfig(str(tmp_path)), backend_factory=lambda s, c: FailingBackend())
    lease = rt.load_model(spec)
    features = rt.prepare_reference(lease, ReferenceRequest(str(ref_wav), "hello", "en"))

    with pytest.raises(RuntimeFailure) as exc_text:
        rt.render_segment(lease, SegmentRequest("seg-text", "hello", "en"), features, RenderConfig())
    assert exc_text.value.info.error_code == "TEXT_FRONTEND_FAILED"
    assert exc_text.value.info.phase == RuntimePhase.TEXT_FRONTEND
    assert exc_text.value.info.checkpoint == "text.g2p"

    with pytest.raises(RuntimeFailure) as exc_sem:
        rt.render_segment(lease, SegmentRequest("seg-sem", "hello", "en"), features, RenderConfig())
    assert exc_sem.value.info.error_code == "SEMANTIC_FAILED"
    assert exc_sem.value.info.phase == RuntimePhase.SEMANTIC

    with pytest.raises(RuntimeFailure) as exc_unknown:
        rt.render_segment(lease, SegmentRequest("seg-unknown", "hello", "en"), features, RenderConfig())
    assert exc_unknown.value.info.error_code == "UNEXPECTED_RUNTIME_ERROR"
    assert exc_unknown.value.info.error_code != "ACOUSTIC_FAILED"
    rt.close()


def test_runtime_checkpoint_records_elapsed_ms_on_both_success_and_failure():
    collector = RuntimeDiagnosticCollector()
    with runtime_checkpoint(collector, RuntimePhase.TEXT_FRONTEND, "text.g2p", "TEXT_FRONTEND_FAILED"):
        pass
    events = collector.events()
    assert events[-1].event == "success"
    assert "elapsed_ms" in events[-1].details

    collector2 = RuntimeDiagnosticCollector()
    with pytest.raises(RuntimeFailure):
        with runtime_checkpoint(collector2, RuntimePhase.SEMANTIC, "semantic.decode", "SEMANTIC_FAILED"):
            raise RuntimeError("boom")
    events2 = collector2.events()
    assert events2[-1].event == "failure"
    assert "elapsed_ms" in events2[-1].details


def test_crossfade_only_boundary_records_checkpoint_diagnostics():
    collector = RuntimeDiagnosticCollector()
    runner = AcousticRunner(vq_model=None, hps=SimpleNamespace(data=SimpleNamespace(hop_length=640)))
    left = SegmentResult(
        "s1", 1, 32000, np.ones(16, np.float32),
        right_margin_audio=np.linspace(0.0, 1.0, 16, dtype=np.float32),
    )
    right = SegmentResult(
        "s2", 1, 32000, np.ones(16, np.float32),
        left_margin_audio=np.linspace(1.0, 0.0, 16, dtype=np.float32),
    )
    req = BoundaryRequest("e1", "s1", "s2", effective_strategy="crossfade_only")
    out = runner.render_boundary(
        request=req, left=left, right=right, spec=None, sv_emb=None,
        config=RenderConfig(), device="cpu", dtype=None, control=Control(edge_id="e1"), observer=collector,
    )
    assert out.boundary_strategy == "crossfade_only"
    assert out.boundary_audio.size == 16
    checkpoints = [(e.event, e.checkpoint) for e in collector.events()]
    assert ("start", "boundary.crossfade") in checkpoints
    assert ("success", "boundary.crossfade") in checkpoints


def test_runtime_observer_suppresses_substage_info_and_logs_single_line_summary(monkeypatch):
    logged: list[tuple[str, str]] = []

    class FakeLogger:
        def info(self, msg):
            logged.append(("INFO", msg))

        def debug(self, msg):
            logged.append(("DEBUG", msg))

        def warning(self, msg):
            logged.append(("WARNING", msg))

        def log(self, level, msg):
            logged.append((str(level), msg))

    import backend.app.inference.gsv_runtime_adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "runtime_logger", FakeLogger())
    observer = _RuntimeObserver()

    # 普通子阶段 start/success 不得写 INFO
    observer.on_diagnostic(RuntimeDiagnostic("start", RuntimePhase.TEXT_FRONTEND, "text.g2p"))
    observer.on_diagnostic(RuntimeDiagnostic("success", RuntimePhase.TEXT_FRONTEND, "text.g2p", {"elapsed_ms": "4.2"}))
    # 段完成汇总写 1 行 INFO key=value
    observer.on_diagnostic(
        RuntimeDiagnostic(
            "segment.done", RuntimePhase.OUTPUT, "segment.done",
            {"device": "cpu", "dtype": "float32", "tokens": "42", "total_ms": "120.5"},
            job_id="j_01", segment_id="seg_01",
        )
    )
    # 语言 fallback 写 WARNING
    observer.on_diagnostic(
        RuntimeDiagnostic("language_fallback", RuntimePhase.TEXT_FRONTEND, "language.resolve", {"language_fallback": "auto"})
    )

    info_lines = [msg for lvl, msg in logged if lvl == "INFO"]
    debug_lines = [msg for lvl, msg in logged if lvl == "DEBUG"]
    warn_lines = [msg for lvl, msg in logged if lvl == "WARNING"]
    assert len(info_lines) == 1
    assert "event=segment.done" in info_lines[0]
    assert "job_id=j_01" in info_lines[0]
    assert "segment_id=seg_01" in info_lines[0]
    assert len(debug_lines) == 2
    assert len(warn_lines) == 1


def test_access_log_filter_mutes_health_polling_and_range_but_keeps_errors():
    def _rec(msg: str, level: int = logging.INFO) -> logging.LogRecord:
        return logging.LogRecord("uvicorn.access", level, "", 0, msg, (), None)

    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /health HTTP/1.1" 200')) is True
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /health HTTP/1.1" 500')) is False
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /v1/edit-session/render-jobs/j1 HTTP/1.1" 200')) is True
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /v1/edit-session/snapshot HTTP/1.1" 200')) is True
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /v1/edit-session/assets/b1.wav HTTP/1.1" 206')) is True
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "GET /v1/edit-session/render-jobs/j1 HTTP/1.1" 500')) is False
    assert _should_skip_std_logging_record(_rec('127.0.0.1 - "POST /v1/tts HTTP/1.1" 200')) is False


def test_exception_jsonl_rotation_respects_size_and_file_count_limits(tmp_path, monkeypatch):
    import runtime.gsv.diagnostics as diag_mod

    configure_exception_logging(tmp_path)
    monkeypatch.setattr(diag_mod, "_MAX_EXCEPTION_FILE_BYTES", 256)
    monkeypatch.setattr(diag_mod, "_MAX_EXCEPTION_FILES", 3)

    for idx in range(8):
        _write_exception({"idx": idx, "padding": "x" * 180})

    files = list((tmp_path / "runtime-exceptions").glob("runtime-*.jsonl"))
    # 严格 <= _MAX_EXCEPTION_FILES（含当前活跃文件），绝不超出 N
    assert 1 <= len(files) <= 3
    # 超大单条记录（含超大 error.message）严格截断至 <= 阈值
    _write_exception({"idx": 99, "error": {"error_code": "ERR", "message": "M" * 4000}, "traceback": "T" * 2000})
    active = tmp_path / "runtime-exceptions" / f"runtime-{__import__('os').getpid()}.jsonl"
    assert active.stat().st_size <= 256


def test_resolve_boundary_strategy_checks_preset_and_latent_capability():
    base = VoiceBinding(
        voice_binding_id="vb-1",
        scope="segment",
        voice_id="v1",
        model_key="m1",
        model_id="m1",
        model_revision="rev1",
        preset_id="p1",
        preset_revision="pr1",
    )
    same = base.model_copy()
    diff_preset = base.model_copy(update={"preset_id": "p2"})
    diff_preset_rev = base.model_copy(update={"preset_revision": "pr2"})

    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base, right_binding=same, requested_strategy="latent_overlap_then_equal_power_crossfade"
    ) == "latent_overlap_then_equal_power_crossfade"
    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base, right_binding=diff_preset, requested_strategy="latent_overlap_then_equal_power_crossfade"
    ) == "crossfade_only"
    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base, right_binding=diff_preset_rev, requested_strategy="latent_overlap_then_equal_power_crossfade"
    ) == "crossfade_only"
    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base,
        right_binding=same,
        requested_strategy="latent_overlap_then_equal_power_crossfade",
        left_supports_latent_boundary=False,
    ) == "crossfade_only"
    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base,
        right_binding=same,
        requested_strategy="latent_overlap_then_equal_power_crossfade",
        left_speed=1.0,
        right_speed=1.5,
    ) == "crossfade_only"
    assert RenderConfigResolver.resolve_boundary_strategy(
        left_binding=base,
        right_binding=same,
        requested_strategy="latent_overlap_then_equal_power_crossfade",
        left_noise_scale=0.35,
        right_noise_scale=0.5,
    ) == "crossfade_only"


def test_language_resolution_zh_with_kana_falls_back_to_auto_and_converges_trilingual():
    service = LanguageResolutionService()
    collector = RuntimeDiagnosticCollector()

    res_zh_kana = service.resolve("zh", "你好，こんにちは", observer=collector)
    assert res_zh_kana.fallback == "auto"
    assert res_zh_kana.declared_language == "zh"
    assert {s.language for s in res_zh_kana.spans} == {"zh", "ja"}

    # 纯繁体归 zh（不再是 x）
    res_tw = service.resolve("auto", "這是一個繁體中文測試句子")
    assert all(s.language == "zh" for s in res_tw.spans)

    # 孤立短汉字 + 日语参考偏置
    res_hint = service.resolve("auto", "東京", primary_hint="ja")
    assert all(s.language == "ja" for s in res_hint.spans)

    # 纯韩文输出 unsupported_language 诊断而不崩溃
    collector_ko = RuntimeDiagnosticCollector()
    res_ko = service.resolve("auto", "안녕하세요", observer=collector_ko)
    assert res_ko.mode == "unknown"
    assert "ko" in res_ko.unsupported_languages
    assert any(e.event == "unsupported_language" for e in collector_ko.events())


def test_is_g2pw_false_bypasses_g2pw_factory_in_production_text_frontend(monkeypatch):
    import sys
    import torch
    from runtime.gsv.text import run_text_frontend

    repo_root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(repo_root / "GPT_SoVITS"))
    monkeypatch.setenv("is_g2pw", "false")

    called = {"count": 0}

    def failing_factory():
        called["count"] += 1
        raise RuntimeError("g2pw should not be called when is_g2pw=false")

    class FakeTokenizer:
        def __call__(self, text, return_tensors="pt"):
            return {"input_ids": torch.zeros((1, len(text) + 2), dtype=torch.long)}

    class FakeBert:
        def __call__(self, **inputs):
            seq_len = inputs["input_ids"].shape[1]
            return {"hidden_states": [torch.zeros((1, seq_len, 1024)), torch.zeros((1, seq_len, 1024))]}

    out = run_text_frontend(
        "你好世界。",
        "zh",
        version="v2",
        tokenizer=FakeTokenizer(),
        bert_model=FakeBert(),
        device="cpu",
        dtype=torch.float32,
        g2pw_factory=failing_factory,
    )
    assert called["count"] == 0
    assert len(out.phones) > 0


def test_resolve_edge_uses_resolved_reference_identity_end_to_end(tmp_path):
    """不 mock resolve_segment：直接走真实 resolve_segment + resolve_edge 验证同绑定不同自定义参考回退 crossfade_only。"""
    from backend.app.schemas.edit_session import (
        DocumentSnapshot,
        EditableEdge,
        EditableSegment,
        ReferenceBindingOverride,
        RenderProfile,
    )

    wav_a = tmp_path / "ref_a.wav"
    wav_b = tmp_path / "ref_b.wav"
    wav_a.write_bytes(b"RIFF-A")
    wav_b.write_bytes(b"RIFF-B")

    binding = VoiceBinding(voice_binding_id="vb-1", scope="segment", voice_id="v1", model_key="m1", model_id="m1")
    profile_a = RenderProfile(
        render_profile_id="rp-a",
        scope="segment",
        reference_overrides_by_binding={
            "v1:m1": ReferenceBindingOverride(
                reference_audio_path=str(wav_a),
                reference_text="参考甲",
                reference_language="zh",
            )
        },
    )
    profile_b = RenderProfile(
        render_profile_id="rp-b",
        scope="segment",
        reference_overrides_by_binding={
            "v1:m1": ReferenceBindingOverride(
                reference_audio_path=str(wav_b),
                reference_text="参考乙",
                reference_language="zh",
            )
        },
    )
    seg_left = EditableSegment(segment_id="s1", document_id="d1", order_key=1, stem="a", text_language="zh", render_profile_id="rp-a")
    seg_right = EditableSegment(segment_id="s2", document_id="d1", order_key=2, stem="b", text_language="zh", render_profile_id="rp-b")
    edge = EditableEdge(
        edge_id="e1", document_id="d1", left_segment_id="s1", right_segment_id="s2",
        boundary_strategy="latent_overlap_then_equal_power_crossfade",
    )
    snapshot = DocumentSnapshot(
        snapshot_id="snap-1", snapshot_kind="head", document_id="d1", document_version=1, raw_text="ab",
        segments=[seg_left, seg_right], edges=[edge], render_profiles=[profile_a, profile_b], voice_bindings=[binding],
        default_render_profile_id="rp-a", default_voice_binding_id="vb-1",
    )

    resolver = RenderConfigResolver(voice_service=None)
    resolved_edge = resolver.resolve_edge(snapshot=snapshot, edge_id="e1")
    assert resolved_edge.effective_boundary_strategy == "crossfade_only"


def test_edit_context_persists_through_edit_asset_store_disk_roundtrip(tmp_path):
    from backend.app.inference.audio_processing import build_wav_bytes, float_audio_chunk_to_pcm16_bytes
    from backend.app.services.edit_asset_store import EditAssetStore

    store = EditAssetStore(
        project_root=tmp_path,
        assets_dir=tmp_path / "assets",
        export_root=tmp_path / "exports",
        staging_ttl_seconds=60,
    )
    audio = np.zeros(16, dtype=np.float32)
    wav_bytes = build_wav_bytes(32000, float_audio_chunk_to_pcm16_bytes(audio))
    store.write_formal_bytes_atomic("segments/asset-1/audio.wav", wav_bytes)
    store.write_formal_json_atomic(
        "segments/asset-1/metadata.json",
        {
            "render_asset_id": "asset-1",
            "segment_id": "seg-1",
            "render_version": 1,
            "semantic_tokens": [1, 2],
            "phone_ids": [3, 4],
            "decoder_frame_count": 4,
            "audio_sample_count": 16,
            "left_margin_sample_count": 4,
            "core_sample_count": 8,
            "right_margin_sample_count": 4,
            "trace": {"ok": True},
            "edit_context": {"boundary_mode": "latent_overlap", "right_margin_frames": [[1.0, 2.0]]},
        },
    )
    loaded = store.load_segment_asset("asset-1")
    assert loaded.edit_context == {"boundary_mode": "latent_overlap", "right_margin_frames": [[1.0, 2.0]]}


def test_mixed_ja_reference_preserves_ja_primary_hint():
    from runtime.gsv.runtime import _derive_reference_language_hint
    from runtime.gsv.language import LanguageResolution, LanguageSpan

    mixed_res = LanguageResolution(
        "mixed",
        (LanguageSpan("こんにちは ", "ja"), LanguageSpan("Hello", "en")),
        source_text="こんにちは Hello",
        declared_language="ja",
    )
    assert _derive_reference_language_hint("ja", mixed_res) == "ja"
    assert _derive_reference_language_hint("auto", mixed_res) == "ja"
