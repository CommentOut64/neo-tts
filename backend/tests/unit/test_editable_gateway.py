from types import SimpleNamespace
import hashlib

import numpy as np
import torch

from backend.app.inference.editable_gateway import (
    EditableInferenceGateway,
    LazyEditableInferenceGateway,
    RoutingEditableInferenceGateway,
)
from backend.app.inference.editable_types import ReferenceContext, ResolvedRenderContext, ResolvedVoiceBinding
from backend.app.inference.gsv_runtime_adapter import GSVRuntimeEngineAdapter
from runtime.gsv import GSVRuntime, ModelSpec, RuntimeConfig
from runtime.gsv import native
from backend.app.schemas.edit_session import EditableEdge, EditableSegment


class _FakeT2SModel:
    def __init__(self, semantic_tokens: list[int]) -> None:
        self._semantic_tokens = semantic_tokens
        self.model = self

    def infer_panel(self, all_phoneme_ids, all_phoneme_len, prompt, bert, **kwargs):
        del all_phoneme_ids, all_phoneme_len, bert, kwargs
        prompt_length = prompt.shape[1]
        full = torch.tensor(
            [list(range(prompt_length)) + self._semantic_tokens],
            dtype=torch.long,
        )
        return full, len(self._semantic_tokens)


class _FakeVQModel:
    def __init__(self, *, decoder_frame_count: int, audio: np.ndarray, boundary_audio: np.ndarray) -> None:
        self.decoder_frame_count = decoder_frame_count
        self.audio = torch.tensor(audio, dtype=torch.float32).reshape(1, 1, -1)
        self.boundary_audio = torch.tensor(boundary_audio, dtype=torch.float32).reshape(1, 1, -1)
        self.decode_boundary_prefix_calls: list[dict] = []

    def decode_with_trace(self, codes, text, refer, noise_scale=0.5, speed=1, sv_emb=None):
        del text, refer, noise_scale, speed, sv_emb
        encoder_frames = torch.arange(self.decoder_frame_count, dtype=torch.float32).reshape(1, 1, -1)
        trace = {
            "encoder_frame_count": self.decoder_frame_count,
            "semantic_shape": list(codes.shape),
        }
        return self.audio.clone(), trace, encoder_frames

    def decode_boundary_prefix(
        self,
        codes,
        text,
        refer,
        *,
        left_overlap_frames,
        boundary_overlap_frame_count,
        boundary_padding_frame_count,
        boundary_result_frame_count,
        noise_scale=0.5,
        speed=1,
        sv_emb=None,
    ):
        del text, refer, noise_scale, speed, sv_emb
        self.decode_boundary_prefix_calls.append(
            {
                "codes": codes.clone(),
                "left_overlap_frames": left_overlap_frames.clone(),
                "boundary_overlap_frame_count": boundary_overlap_frame_count,
                "boundary_padding_frame_count": boundary_padding_frame_count,
                "boundary_result_frame_count": boundary_result_frame_count,
            }
        )
        trace = {
            "semantic_shape": list(codes.shape),
            "overlap_shape": list(left_overlap_frames.shape),
        }
        return self.boundary_audio.clone(), boundary_result_frame_count, trace


def _build_inference(tmp_path, monkeypatch, *, decoder_frame_count: int = 14) -> GSVRuntimeEngineAdapter:
    hps = SimpleNamespace(
        data=SimpleNamespace(sampling_rate=32000, hop_length=640),
        model=SimpleNamespace(version="v2Pro"),
    )
    backend = native.NativeInferenceBackend(
        t2s_model=_FakeT2SModel([101, 102, 103, 104]),
        vq_model=_FakeVQModel(
            decoder_frame_count=decoder_frame_count,
            audio=np.arange(decoder_frame_count * 640, dtype=np.float32),
            boundary_audio=np.arange(6 * 640, dtype=np.float32),
        ),
        hps=hps, device="cpu", dtype=torch.float32, resources_root=str(tmp_path),
    )
    backend._frontends_ready = True
    backend.tokenizer = None
    backend.bert_model = None

    def text_features(text, language, **kwargs):
        from runtime.gsv.language import LanguageResolution, LanguageSpan
        from runtime.gsv.text import TextFrontendOutput

        phones = (11, 12, 13) if text == "参考文本。" else (21, 22)
        resolution = kwargs.get("resolution") or LanguageResolution(language, (LanguageSpan(text, language),))
        return TextFrontendOutput(
            phones=phones,
            bert=torch.zeros((1024, len(phones)), dtype=torch.float32),
            norm_text=text,
            resolution=resolution,
        )

    def semantic_run(**kwargs):
        from runtime.gsv.semantic import SemanticOutput

        return SemanticOutput(tokens=(101, 102, 103, 104), stop_reason="eos", mode="fake")

    monkeypatch.setattr(native, "run_text_frontend", text_features)
    monkeypatch.setattr(backend._semantic_runner, "run", semantic_run)

    def prepare_reference(request, control, observer):
        out = native.run_text_frontend(
            request.text, request.language, version="v2Pro", tokenizer=None, bert_model=None,
            device="cpu", dtype=torch.float32, resolution=request.language_resolution,
        )
        return {
            "semantic": np.asarray([7, 8, 9], dtype=np.int64),
            "spectrogram": torch.ones((1, 704, 12), dtype=torch.float32),
            "speaker": torch.ones((1, 2048), dtype=torch.float32),
            "phones": list(out.phones), "bert": out.bert, "text": out.norm_text,
        }

    backend.prepare_reference = prepare_reference
    backend.prepare_speaker_reference = None
    backend.prepare_reference_text = None
    backend.compose_reference = None
    gpt, sovits = tmp_path / "gpt.ckpt", tmp_path / "sovits.pth"
    gpt.write_bytes(b"fixture-gpt")
    sovits.write_bytes(b"fixture-sovits")
    (tmp_path / "ref.wav").write_bytes(b"fixture-reference")
    inference = GSVRuntimeEngineAdapter.__new__(GSVRuntimeEngineAdapter)
    inference._spec = ModelSpec(str(gpt), str(sovits))
    inference._runtime = GSVRuntime(RuntimeConfig(str(tmp_path)), backend_factory=lambda *args: backend)
    inference._lease = inference._runtime.load_model(inference._spec)
    inference.hps = hps
    inference._target_device = "cpu"
    inference._target_dtype = "float32"
    inference._reference_path_resolver = lambda path: str((tmp_path / path).resolve())
    return inference


def test_build_reference_context_uses_resolved_render_context_fields(tmp_path, monkeypatch):
    inference = _build_inference(tmp_path, monkeypatch)
    resolved_context = ResolvedRenderContext(
        voice_id="voice-demo",
        model_key="gpt-sovits-v2",
        reference_audio_path="ref.wav",
        reference_text="参考文本",
        reference_language="zh",
        reference_scope="session_override",
        reference_identity="voice-demo:model-demo:asset-1",
        reference_audio_fingerprint="audio-fp",
        reference_text_fingerprint="text-fp",
        speed=1.1,
        top_k=20,
        top_p=0.9,
        temperature=0.7,
        noise_scale=0.4,
        resolved_voice_binding=ResolvedVoiceBinding(
            voice_binding_id="binding-1",
            voice_id="voice-demo",
            model_key="gpt-sovits-v2",
        ),
        render_profile_id="profile-1",
        render_profile_fingerprint="profile-fp",
    )

    context = inference.build_reference_context(resolved_context)

    assert isinstance(context, ReferenceContext)
    assert context.voice_id == "voice-demo"
    assert context.model_id == "gpt-sovits-v2"
    assert context.reference_text == "参考文本。"
    assert context.reference_language == "zh"
    assert context.reference_semantic_tokens.tolist() == [7, 8, 9]
    assert context.inference_config["top_k"] == 20
    assert context.inference_config["noise_scale"] == 0.4
    assert context.reference_scope == "session_override"
    assert context.reference_identity == "voice-demo:model-demo:asset-1"
    assert context.reference_audio_fingerprint == hashlib.sha256(b"fixture-reference").hexdigest()
    assert context.reference_text_fingerprint == "text-fp"


def test_render_segment_base_shrinks_margin_when_segment_is_too_short(tmp_path, monkeypatch):
    inference = _build_inference(tmp_path, monkeypatch, decoder_frame_count=14)
    context = inference.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="gpt-sovits-v2",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
        )
    )
    segment = EditableSegment(
        segment_id="seg-1",
        document_id="doc-1",
        order_key=1,
        stem="你好",
        text_language="zh",
        render_version=2,
    )

    asset = inference.render_segment_base(segment, context)

    assert asset.render_version == 2
    assert asset.semantic_tokens == [101, 102, 103, 104]
    assert asset.decoder_frame_count == 14
    assert asset.left_margin_sample_count == 2 * 640
    assert asset.right_margin_sample_count == 2 * 640
    assert asset.core_sample_count == 10 * 640
    assert asset.trace is not None
    assert asset.trace["right_margin_frames"] == [[12.0, 13.0]]


def test_render_segment_base_prefers_detected_language_for_auto_segment(tmp_path, monkeypatch):
    inference = _build_inference(tmp_path, monkeypatch, decoder_frame_count=14)
    context = inference.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="gpt-sovits-v2",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
        )
    )
    calls: list[tuple[str, str]] = []

    def fake_run_text_frontend(text, language, **kwargs):
        from runtime.gsv.language import LanguageResolution, LanguageSpan
        from runtime.gsv.text import TextFrontendOutput

        calls.append((text, language))
        width = 3 if len(calls) == 1 else 2
        res = kwargs.get("resolution") or LanguageResolution(language, (LanguageSpan(text, language),))
        return TextFrontendOutput(
            phones=(11,) * width,
            bert=torch.zeros((1024, width), dtype=torch.float32),
            norm_text=text,
            resolution=res,
        )

    monkeypatch.setattr(native, "run_text_frontend", fake_run_text_frontend)
    # 避免无 lid.176.bin 时真实调用 fast_langdetect
    from runtime.gsv.language import LanguageResolution, LanguageSpan
    monkeypatch.setattr(
        inference._runtime._language,
        "resolve_or_reuse",
        lambda decl, txt, res=None, **kw: LanguageResolution("en", (LanguageSpan(txt, "en"),), source_text=txt, declared_language=decl),
    )
    segment = EditableSegment(
        segment_id="seg-auto-en",
        document_id="doc-1",
        order_key=1,
        stem="Hello world",
        text_language="auto",
        terminal_raw="!",
        terminal_closer_suffix="",
        terminal_source="original",
        detected_language="en",
        render_version=2,
    )

    asset = inference.render_segment_base(segment, context)

    assert calls == [("Hello world!", "en")]
    assert asset.render_version == 2


def test_render_boundary_asset_uses_left_right_versions_as_cache_key(tmp_path, monkeypatch):
    inference = _build_inference(tmp_path, monkeypatch)
    context = inference.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="gpt-sovits-v2",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
        )
    )
    left_asset = inference.render_segment_base(
        EditableSegment(
            segment_id="seg-left",
            document_id="doc-1",
            order_key=1,
            stem="左段",
            text_language="zh",
            render_version=3,
        ),
        context,
    )
    right_asset = inference.render_segment_base(
        EditableSegment(
            segment_id="seg-right",
            document_id="doc-1",
            order_key=2,
            stem="右段",
            text_language="zh",
            render_version=5,
        ),
        context,
    )
    edge = EditableEdge(
        edge_id="edge-1",
        document_id="doc-1",
        left_segment_id="seg-left",
        right_segment_id="seg-right",
        edge_version=7,
    )

    boundary_asset = inference.render_boundary_asset(left_asset, right_asset, edge, context)

    assert boundary_asset.left_render_version == 3
    assert boundary_asset.right_render_version == 5
    assert boundary_asset.edge_version == 7
    assert "seg-left" in boundary_asset.boundary_asset_id
    assert "3" in boundary_asset.boundary_asset_id
    assert "5" in boundary_asset.boundary_asset_id
    assert inference._lease.backend.vq_model.decode_boundary_prefix_calls[0]["boundary_result_frame_count"] == 6


def test_render_boundary_asset_uses_crossfade_only_without_latent_overlap(tmp_path, monkeypatch):
    inference = _build_inference(tmp_path, monkeypatch)
    context = inference.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="gpt-sovits-v2",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
        )
    )
    left_asset = inference.render_segment_base(
        EditableSegment(
            segment_id="seg-left",
            document_id="doc-1",
            order_key=1,
            stem="左段",
            text_language="zh",
            render_version=3,
        ),
        context,
    )
    right_asset = inference.render_segment_base(
        EditableSegment(
            segment_id="seg-right",
            document_id="doc-1",
            order_key=2,
            stem="右段",
            text_language="zh",
            render_version=5,
        ),
        context,
    )
    edge = EditableEdge(
        edge_id="edge-1",
        document_id="doc-1",
        left_segment_id="seg-left",
        right_segment_id="seg-right",
        boundary_strategy="latent_overlap_then_equal_power_crossfade",
        effective_boundary_strategy="crossfade_only",
        edge_version=7,
    )

    boundary_asset = inference.render_boundary_asset(left_asset, right_asset, edge, context)

    assert boundary_asset.boundary_strategy == "crossfade_only"
    assert boundary_asset.trace["boundary_kind"] == "crossfade_only"
    assert inference._lease.backend.vq_model.decode_boundary_prefix_calls == []


def test_editable_gateway_delegates_to_backend():
    backend = SimpleNamespace(
        build_reference_context=lambda resolved_context, *, progress_callback=None, should_cancel=None: ("context", resolved_context.voice_id),
        render_segment_base=lambda segment, context, *, progress_callback=None, should_cancel=None: ("segment", segment.segment_id, context),
        render_boundary_asset=lambda left_asset, right_asset, edge, context, *, should_cancel=None: (
            "boundary",
            left_asset,
            right_asset,
            edge.edge_id,
            context,
        ),
    )
    gateway = EditableInferenceGateway(backend)
    segment = EditableSegment(
        segment_id="seg-1",
        document_id="doc-1",
        order_key=1,
        stem="你好",
        text_language="zh",
    )
    edge = EditableEdge(
        edge_id="edge-1",
        document_id="doc-1",
        left_segment_id="seg-1",
        right_segment_id="seg-2",
    )

    context = gateway.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="model-demo",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
            resolved_voice_binding=ResolvedVoiceBinding(
                voice_binding_id="binding-1",
                voice_id="voice-demo",
                model_key="model-demo",
            ),
            render_profile_id="profile-1",
            render_profile_fingerprint="fp-1",
        )
    )

    assert context == ("context", "voice-demo")
    assert gateway.render_segment_base(segment, context) == ("segment", "seg-1", context)
    assert gateway.render_boundary_asset("left", "right", edge, context) == (
        "boundary",
        "left",
        "right",
        "edge-1",
        context,
    )


def test_editable_gateway_forwards_reference_context_progress_callback():
    captured_events: list[dict] = []

    def _build_reference_context(resolved_context, *, progress_callback=None, should_cancel=None):
        if callable(progress_callback):
            progress_callback(
                {
                    "status": "preparing",
                    "progress": 0.5,
                    "message": "参考上下文准备中",
                }
            )
        return ("context", resolved_context.voice_id)

    backend = SimpleNamespace(
        build_reference_context=_build_reference_context,
        render_segment_base=lambda segment, context, *, progress_callback=None, should_cancel=None: ("segment", segment.segment_id, context),
        render_boundary_asset=lambda left_asset, right_asset, edge, context, *, should_cancel=None: (
            "boundary",
            left_asset,
            right_asset,
            edge.edge_id,
            context,
        ),
    )
    gateway = EditableInferenceGateway(backend)

    context = gateway.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-demo",
            model_key="model-demo",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
            resolved_voice_binding=ResolvedVoiceBinding(
                voice_binding_id="binding-1",
                voice_id="voice-demo",
                model_key="model-demo",
            ),
            render_profile_id="profile-1",
            render_profile_fingerprint="fp-1",
        ),
        progress_callback=captured_events.append,
    )

    assert context == ("context", "voice-demo")
    assert captured_events == [
        {
            "status": "preparing",
            "progress": 0.5,
            "message": "参考上下文准备中",
        }
    ]


def test_lazy_editable_gateway_clear_backend_forces_rebuild():
    created = []

    def build_backend():
        index = len(created) + 1
        backend = SimpleNamespace(
            build_reference_context=lambda resolved_context, *, progress_callback=None, should_cancel=None, current=index: ("context", current, resolved_context.voice_id),
            render_segment_base=lambda segment, context: ("segment", segment.segment_id, context),
            render_boundary_asset=lambda left_asset, right_asset, edge, context, *, should_cancel=None: (
                "boundary",
                left_asset,
                right_asset,
                edge.edge_id,
                context,
            ),
        )
        created.append(backend)
        return backend

    gateway = LazyEditableInferenceGateway(build_backend)
    context = ResolvedRenderContext(
        voice_id="voice-demo",
        model_key="model-demo",
        reference_audio_path="ref.wav",
        reference_text="参考文本",
        reference_language="zh",
        resolved_voice_binding=ResolvedVoiceBinding(
            voice_binding_id="binding-1",
            voice_id="voice-demo",
            model_key="model-demo",
        ),
        render_profile_id="profile-1",
        render_profile_fingerprint="fp-1",
    )

    first = gateway.build_reference_context(context)
    gateway.clear_backend()
    second = gateway.build_reference_context(context)

    assert first == ("context", 1, "voice-demo")
    assert second == ("context", 2, "voice-demo")
    assert len(created) == 2


def test_routing_editable_gateway_dispatches_by_binding_paths():
    created: list[tuple[str, str]] = []

    def build_backend(tag: str):
        return SimpleNamespace(
            build_reference_context=lambda resolved_context, *, progress_callback=None, should_cancel=None, current=tag: ReferenceContext(
                reference_context_id=f"{current}:{resolved_context.voice_id}",
                voice_id=resolved_context.voice_id,
                model_id=resolved_context.model_key,
                reference_audio_path=resolved_context.reference_audio_path,
                reference_text=resolved_context.reference_text,
                reference_language=resolved_context.reference_language,
                reference_semantic_tokens=np.array([1], dtype=np.int64),
                reference_spectrogram=torch.zeros((1, 1, 1), dtype=torch.float32),
                reference_speaker_embedding=torch.zeros((1, 1), dtype=torch.float32),
                inference_config_fingerprint=current,
            ),
            render_segment_base=lambda segment, context, *, progress_callback=None, should_cancel=None, current=tag: (
                current,
                segment.segment_id,
                context.backend_cache_key,
            ),
            render_boundary_asset=lambda left_asset, right_asset, edge, context, *, should_cancel=None, current=tag: (
                current,
                edge.edge_id,
                context.backend_cache_key,
            ),
        )

    def build_default_backend():
        return build_backend("default")

    def build_backend_for_paths(gpt_path: str, sovits_path: str):
        created.append((gpt_path, sovits_path))
        return build_backend(f"{gpt_path}|{sovits_path}")

    gateway = RoutingEditableInferenceGateway(
        default_gateway=build_default_backend(),
        gateway_cache={},
        gateway_factory=build_backend_for_paths,
    )
    segment = EditableSegment(
        segment_id="seg-1",
        document_id="doc-1",
        order_key=1,
        stem="你好",
        text_language="zh",
    )
    routed_context = gateway.build_reference_context(
        ResolvedRenderContext(
            voice_id="voice-b",
            model_key="model-b",
            reference_audio_path="ref.wav",
            reference_text="参考文本",
            reference_language="zh",
            resolved_voice_binding=ResolvedVoiceBinding(
                voice_binding_id="binding-b",
                voice_id="voice-b",
                model_key="model-b",
                gpt_path="voices/b.ckpt",
                sovits_path="voices/b.pth",
            ),
            render_profile_id="profile-b",
            render_profile_fingerprint="fp-b",
        )
    )

    assert routed_context.backend_cache_key == ("voices/b.ckpt", "voices/b.pth")
    assert gateway.render_segment_base(segment, routed_context) == (
        "voices/b.ckpt|voices/b.pth",
        "seg-1",
        ("voices/b.ckpt", "voices/b.pth"),
    )
    assert created == [("voices/b.ckpt", "voices/b.pth")]
