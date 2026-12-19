from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from backend.app.core.logging import get_logger
from backend.app.core.path_resolution import resolve_runtime_path
from backend.app.inference.asset_fingerprint import content_sha256
from backend.app.inference.editable_types import (
    BoundaryAssetPayload,
    ReferenceContext,
    SegmentRenderAssetPayload,
    TextFrontendArtifact,
    build_boundary_asset_id,
    build_render_asset_id,
    fingerprint_inference_config,
)
from backend.app.inference.progress_policy import build_segment_progress
from backend.app.inference.types import InferenceCancelledError
from backend.app.text.text_pipeline import prepare_render_text, split_text
from runtime.gsv import (
    BoundaryRequest,
    Control,
    GSVRuntime,
    ModelSpec,
    ReferenceBundle,
    ReferenceRequest,
    RenderConfig,
    RuntimeConfig,
    SegmentRequest,
    SpeakerFeatures,
)
from runtime.gsv.errors import RuntimeFailure, check_cancelled

runtime_logger = get_logger("gsv_runtime")

_SUMMARY_EVENTS = frozenset({"reference.ready", "segment.done", "boundary.done"})
_WARNING_EVENTS = frozenset({"language_fallback", "unsupported_language"})


def _format_kv_line(event) -> str:
    parts = [f"event={event.event}"]
    if event.job_id:
        parts.append(f"job_id={event.job_id}")
    if event.segment_id:
        parts.append(f"segment_id={event.segment_id}")
    if event.edge_id:
        parts.append(f"edge_id={event.edge_id}")
    for key, value in event.details.items():
        parts.append(f"{key}={value}")
    return " ".join(parts)


class _RuntimeObserver:
    def __init__(self, callback=None, *, status="inferencing", reference_progress=False):
        self.callback = callback
        self.status = status
        self.reference_progress = reference_progress

    def on_diagnostic(self, event):
        if event.event in _SUMMARY_EVENTS:
            runtime_logger.info(_format_kv_line(event))
        elif event.event in _WARNING_EVENTS:
            runtime_logger.warning(_format_kv_line(event))
        elif event.checkpoint == "model.load" and event.event in {"start", "success"}:
            runtime_logger.info(
                f"event=model.load.{event.event} "
                + " ".join(f"{k}={v}" for k, v in event.details.items())
            )
        else:
            # S4-A4 禁噪红线：普通子阶段明细仅写 DEBUG，不在 INFO 刷双倍 start/success
            runtime_logger.debug(
                f"event={event.event} phase={event.phase.value} checkpoint={event.checkpoint} "
                + " ".join(f"{k}={v}" for k, v in event.details.items())
            )

        if callable(self.callback) and event.phase.value != "lifecycle":
            messages = {
                "resource": "正在准备推理资源。", "reference": "参考准备中...",
                "text_frontend": "语言处理中...", "semantic": "正在推理...",
                "acoustic": "正在推理...", "boundary": "正在合成音频...",
            }
            update = {
                "status": self.status,
                "phase": event.phase.value,
                "checkpoint": event.checkpoint,
                "event": event.event,
                "message": messages.get(event.phase.value, "正在准备推理。"),
            }
            if self.reference_progress and event.checkpoint == "reference.prepare" and event.event == "success":
                update["progress"] = 1.0
            self.callback(update)

    def on_error(self, info):
        # S4-A4 禁噪红线：Runtime 边界 diagnostics._flush_failures 已记录单行 stage.failed，
        # 此处不再重复刷第二条 ERROR，避免跨层重复告警。
        runtime_logger.debug(
            f"event=stage.failed.observed code={info.error_code} phase={info.phase.value} "
            f"checkpoint={info.checkpoint} request_id={info.request_id} job_id={info.job_id} "
            f"segment_id={info.segment_id} edge_id={info.edge_id}"
        )


class GSVRuntimeEngineAdapter:
    """Application DTO adapter; computation and ownership stay in ``runtime.gsv``."""

    def __init__(self, gpt_path: str, sovits_path: str, resources_root: str, *, device="auto", dtype="auto", allow_tf32: bool = False, cnhubert_path=None, bert_path=None, frontend_pool=None, reference_path_resolver=None) -> None:
        self._reference_path_resolver = reference_path_resolver or (
            lambda path: str(resolve_runtime_path(path, project_root=Path(resources_root)))
        )
        self._spec = ModelSpec(gpt_path, sovits_path)
        self._runtime = GSVRuntime(RuntimeConfig(resources_root, device=device, dtype=dtype, allow_tf32=allow_tf32, cnhubert_path=cnhubert_path, bert_path=bert_path, frontend_pool=frontend_pool))
        self._lease = self._runtime.load_model(self._spec, observer=_RuntimeObserver())
        self.hps = SimpleNamespace(data=SimpleNamespace(sampling_rate=self._lease.identity.sample_rate))
        self._target_device = self._lease.identity.device
        self._target_dtype = self._lease.identity.dtype

    @property
    def resident_device(self):
        return self._lease.backend.device

    def build_reference_context(self, resolved_context, *, progress_callback=None, should_cancel=None) -> ReferenceContext:
        bundle = self._build_reference_bundle(resolved_context)
        features = self._runtime_call(
            self._runtime.prepare_reference, self._lease, bundle, Control(should_cancel=should_cancel),
            observer=_RuntimeObserver(progress_callback, status="preparing", reference_progress=True),
        )
        payload = features.payload
        extra_overrides = dict(getattr(resolved_context, "extra_overrides", None) or {})
        config = {
            **extra_overrides,
            "speed": resolved_context.speed,
            "top_k": resolved_context.top_k,
            "top_p": resolved_context.top_p,
            "temperature": resolved_context.temperature,
            "noise_scale": resolved_context.noise_scale,
            "margin_frame_count": 6,
            "boundary_overlap_frame_count": 6,
            "boundary_padding_frame_count": 4,
            "boundary_result_frame_count": 6,
        }
        return ReferenceContext(
            reference_context_id=f"{resolved_context.reference_identity}:{features.content_revision}",
            voice_id=resolved_context.voice_id,
            model_id=resolved_context.model_id or resolved_context.model_key,
            reference_audio_path=resolved_context.reference_audio_path,
            reference_text=str(payload.get("text", resolved_context.reference_text)),
            reference_language=resolved_context.reference_language,
            reference_semantic_tokens=np.asarray(payload.get("semantic", ()), dtype=np.int64),
            reference_spectrogram=payload["spectrogram"],
            reference_speaker_embedding=payload["speaker"],
            inference_config_fingerprint=fingerprint_inference_config(config),
            inference_config=config,
            prompt_phones=list(payload.get("phones", ())),
            prompt_bert=payload.get("bert"),
            prompt_norm_text=str(payload.get("text", resolved_context.reference_text)),
            reference_scope=resolved_context.reference_scope,
            reference_identity=resolved_context.reference_identity,
            reference_audio_fingerprint=features.content_revision,
            reference_text_fingerprint=resolved_context.reference_text_fingerprint,
            runtime_model_revision=features.model_revision,
            runtime_sovits_revision=features.sovits_revision,
            runtime_processing_revision=features.processing_revision,
            model_revision=resolved_context.model_revision,
            preset_id=resolved_context.preset_id or resolved_context.voice_id,
            preset_revision=resolved_context.preset_revision,
            reference_bundle=bundle,
            speaker_features=SpeakerFeatures(bundle.speaker_reference, payload=payload),
            style_features=None,
            style_reference_fallback=None,
            reference_component_keys=dict(features.metadata.get("reference_component_keys", {})),
        )

    def _build_segment_request(self, segment) -> SegmentRequest:
        text_language = segment.text_language
        detected_language = getattr(segment, "detected_language", "unknown")
        # S4-A2: 绝不把 "auto" 覆写为 detected_language，仅在空或 "unknown" 时回退
        if text_language in {"unknown", ""} and detected_language != "unknown":
            text_language = detected_language
        elif not text_language:
            text_language = "auto"
        return SegmentRequest(
            segment_id=segment.segment_id,
            text=prepare_render_text(segment.text, text_language),
            language=text_language,
            render_version=segment.render_version,
            language_resolution=getattr(segment, "language_resolution", None),
        )

    def prepare_segment_text(self, segment, context: ReferenceContext, *, progress_callback=None, should_cancel=None) -> TextFrontendArtifact | None:
        request = self._build_segment_request(segment)
        result = self._runtime_call(
            self._runtime.prepare_segment_text,
            self._lease,
            request,
            self._features(context),
            self._config(context),
            Control(segment_id=segment.segment_id, should_cancel=should_cancel),
            observer=_RuntimeObserver(progress_callback, status="preparing"),
        )
        if result.text_frontend is None:
            return None
        text_frontend = result.text_frontend
        return TextFrontendArtifact(
            segment_id=result.segment.segment_id,
            text=result.segment.text,
            language=result.segment.language,
            phones=tuple(getattr(text_frontend, "phones", ())),
            norm_text=str(getattr(text_frontend, "norm_text", "")),
            language_resolution=result.segment.language_resolution,
            text_frontend=text_frontend,
            timings=dict(getattr(text_frontend, "timings", {}) or {}),
        )

    def render_segment_base(
        self,
        segment,
        context: ReferenceContext,
        *,
        text_frontend: TextFrontendArtifact | None = None,
        progress_callback=None,
        should_cancel=None,
    ) -> SegmentRenderAssetPayload:
        request = self._build_segment_request(segment)
        if text_frontend is not None:
            request = replace(
                request,
                language_resolution=text_frontend.language_resolution,
                precomputed_text=text_frontend.text_frontend,
            )
        result = self._runtime_call(
            self._runtime.render_segment,
            self._lease,
            request,
            self._features(context),
            self._config(context),
            Control(segment_id=segment.segment_id, should_cancel=should_cancel),
            observer=_RuntimeObserver(progress_callback),
        )
        trace = dict(result.trace)
        return SegmentRenderAssetPayload(
            render_asset_id=build_render_asset_id(
                segment_id=result.segment_id,
                render_version=result.render_version,
                semantic_tokens=list(result.semantic),
                fingerprint=context.inference_config_fingerprint,
            ),
            segment_id=result.segment_id,
            render_version=result.render_version,
            semantic_tokens=list(result.semantic),
            phone_ids=list(result.phones),
            decoder_frame_count=result.frame_count,
            audio_sample_count=int(result.audio.size),
            left_margin_sample_count=int(np.asarray(result.left_margin_audio).size),
            core_sample_count=int(result.audio.size),
            right_margin_sample_count=int(np.asarray(result.right_margin_audio).size),
            left_margin_audio=np.asarray(result.left_margin_audio, dtype=np.float32).copy(),
            core_audio=np.asarray(result.audio, dtype=np.float32).copy(),
            right_margin_audio=np.asarray(result.right_margin_audio, dtype=np.float32).copy(),
            trace=trace,
            edit_context=dict(getattr(result, "edit_context", None) or {}),
        )

    def render_boundary_asset(self, left_asset, right_asset, edge, context, *, should_cancel=None):
        left = self._segment_result(left_asset)
        right = self._segment_result(right_asset)
        result = self._runtime_call(
            self._runtime.render_boundary,
            self._lease,
            BoundaryRequest(
                edge.edge_id,
                edge.left_segment_id,
                edge.right_segment_id,
                edge.edge_version,
                edge.boundary_strategy,
                edge.effective_boundary_strategy,
            ),
            left,
            right,
            self._features(context),
            self._config(context),
            Control(edge_id=edge.edge_id, should_cancel=should_cancel),
            observer=_RuntimeObserver(),
        )
        return BoundaryAssetPayload(
            boundary_asset_id=build_boundary_asset_id(
                left_segment_id=edge.left_segment_id,
                left_render_version=left_asset.render_version,
                right_segment_id=edge.right_segment_id,
                right_render_version=right_asset.render_version,
                edge_version=edge.edge_version,
                boundary_strategy=result.strategy,
            ),
            left_segment_id=edge.left_segment_id,
            left_render_version=left_asset.render_version,
            right_segment_id=edge.right_segment_id,
            right_render_version=right_asset.render_version,
            edge_version=edge.edge_version,
            boundary_strategy=result.strategy,
            boundary_sample_count=int(result.audio.size),
            boundary_audio=np.asarray(result.audio, dtype=np.float32).copy(),
            trace=dict(result.trace),
        )

    def infer_optimized(self, *, ref_wav_path, prompt_text, prompt_lang, text, text_lang, top_k=15, top_p=1.0, temperature=1.0, speed=1.0, noise_scale=0.35, should_cancel=None, text_split_method="cut5", pause_length=0.3, progress_callback=None, model_revision="", preset_id="", preset_revision="", **kwargs):
        control = Control(should_cancel=should_cancel)
        observer = _RuntimeObserver()
        try:
            check_cancelled(control, "synthesis.start")
            segments = split_text(text)
            if not segments:
                return
            known_extra = {k: v for k, v in kwargs.items() if k not in {"style_ref_audio", "style_ref_text", "style_ref_lang"}}
            config = RenderConfig(
                top_k=top_k,
                top_p=top_p,
                temperature=temperature,
                speed=speed,
                noise_scale=noise_scale,
                margin_frame_count=0,
                seed=kwargs.get("seed"),
                extra=known_extra,
            )
            reference = self._runtime.prepare_reference(
                self._lease,
                self._build_reference_bundle(
                    SimpleNamespace(
                        reference_audio_path=ref_wav_path,
                        reference_text=prompt_text,
                        reference_language=prompt_lang,
                        reference_identity=preset_id or "",
                        reference_audio_fingerprint="",
                        model_revision=model_revision,
                        preset_revision=preset_revision,
                    )
                ),
                control,
                observer,
            )
            chunks = []
            for index, segment in enumerate(segments):
                check_cancelled(control, "semantic.start")
                if callable(progress_callback):
                    progress_callback({"status": "inferencing", "progress": build_segment_progress(completed_segments=index, total_segments=len(segments)), "current_segment": index, "total_segments": len(segments), "message": f"Processing segment {index + 1}/{len(segments)}."})
                result = self._runtime.render_segment(self._lease, SegmentRequest(f"synthesis-{index}", prepare_render_text(segment, text_lang), text_lang), reference, config, control, observer)
                chunks.append(np.asarray(result.audio, dtype=np.float32))
                if pause_length > 0:
                    chunks.append(np.zeros(int(result.sample_rate * pause_length), dtype=np.float32))
            check_cancelled(control, "output.synthesis")
            if callable(progress_callback):
                progress_callback({"status": "completed", "progress": 1.0, "current_segment": len(segments), "total_segments": len(segments), "message": "Inference completed."})
            check_cancelled(control, "output.publish")
            yield np.concatenate(chunks)
        except RuntimeFailure as exc:
            if exc.info.error_code == "CANCELLED":
                raise InferenceCancelledError(str(exc)) from exc
            raise

    def offload_from_gpu(self) -> None:
        if self.resident_device != "cpu":
            self._lease = self._runtime.move_model(self._lease, "cpu", "float32")

    def ensure_on_gpu(self) -> None:
        if self._target_device == "cuda" and self.resident_device != "cuda":
            self._lease = self._runtime.move_model(self._lease, self._target_device, self._target_dtype)

    def close(self) -> None:
        self._runtime.release(self._lease)
        self._runtime.close()

    @staticmethod
    def _runtime_call(operation, *args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except RuntimeFailure as exc:
            if exc.info.error_code == "CANCELLED":
                raise InferenceCancelledError(str(exc)) from exc
            raise

    def _features(self, context: ReferenceContext):
        from runtime.gsv import ReferenceFeatures

        return ReferenceFeatures(
            reference_id=context.reference_context_id,
            content_revision=context.reference_audio_fingerprint,
            model_revision=context.runtime_model_revision,
            sovits_revision=context.runtime_sovits_revision,
            processing_revision=context.runtime_processing_revision,
            resource_revision=context.reference_bundle.resource_revision if context.reference_bundle is not None else "",
            sample_rate=self._lease.identity.sample_rate,
            semantic_tokens=tuple(np.asarray(context.reference_semantic_tokens).reshape(-1).tolist()),
            phones=tuple(context.prompt_phones),
            metadata={
                "reference_language": (
                    context.reference_language.strip().lower()
                    if isinstance(context.reference_language, str) and context.reference_language.strip().lower() in {"zh", "ja"}
                    else None
                ),
                "audio_revision": context.reference_audio_fingerprint,
            },
            payload={
                "semantic": np.asarray(context.reference_semantic_tokens),
                "spectrogram": context.reference_spectrogram,
                "speaker": context.reference_speaker_embedding,
                "phones": tuple(context.prompt_phones),
                "bert": context.prompt_bert,
                "text": context.prompt_norm_text,
            },
        )

    def _build_reference_bundle(self, context) -> ReferenceBundle:
        speaker_path = self._reference_path_resolver(context.reference_audio_path)
        speaker = ReferenceRequest(
            speaker_path,
            prepare_render_text(context.reference_text, context.reference_language),
            context.reference_language,
            identity=context.reference_identity,
            content_revision=content_sha256(speaker_path),
        )
        return ReferenceBundle(
            speaker_reference=speaker,
            style_reference=None,
            model_revision=getattr(context, "model_revision", ""),
            resource_revision=self._runtime.config.shared_resource_revision,
            processing_revision=getattr(context, "runtime_processing_revision", "") or self._runtime.config.processing_revision,
        )

    @staticmethod
    def _config(context: ReferenceContext) -> RenderConfig:
        values = context.inference_config
        known_keys = {
            "top_k", "top_p", "temperature", "speed", "noise_scale",
            "margin_frame_count", "boundary_overlap_frame_count",
            "boundary_padding_frame_count", "boundary_result_frame_count", "seed",
        }
        extra = {k: v for k, v in values.items() if k not in known_keys}
        return RenderConfig(
            top_k=int(values.get("top_k", 15)),
            top_p=float(values.get("top_p", 1.0)),
            temperature=float(values.get("temperature", 1.0)),
            speed=float(values.get("speed", 1.0)),
            noise_scale=float(values.get("noise_scale", 0.35)),
            margin_frame_count=int(values.get("margin_frame_count", 6)),
            boundary_overlap_frame_count=int(values.get("boundary_overlap_frame_count", 6)),
            boundary_padding_frame_count=int(values.get("boundary_padding_frame_count", 4)),
            boundary_result_frame_count=int(values.get("boundary_result_frame_count", 6)),
            seed=values.get("seed"),
            extra=extra,
        )

    def _segment_result(self, asset):
        from runtime.gsv import SegmentResult

        return SegmentResult(
            segment_id=asset.segment_id,
            render_version=asset.render_version,
            sample_rate=self._lease.identity.sample_rate,
            audio=np.asarray(asset.core_audio, dtype=np.float32).copy(),
            frame_count=asset.decoder_frame_count,
            phones=tuple(asset.phone_ids),
            semantic=tuple(asset.semantic_tokens),
            left_margin_audio=np.asarray(asset.left_margin_audio, dtype=np.float32).copy(),
            right_margin_audio=np.asarray(asset.right_margin_audio, dtype=np.float32).copy(),
            trace=dict(asset.trace or {}),
            edit_context=dict(getattr(asset, "edit_context", None) or {}),
        )
