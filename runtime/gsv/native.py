"""薄编排器：装配 reference / text / semantic / acoustic 四阶段模块，保持 GSVRuntime 外部契约不变。"""
from __future__ import annotations

import logging
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .acoustic import AcousticRunner, split_audio_margins as _split_audio  # noqa: F401 - compatibility export
from .cross_lingual import Ja2ZhEnhancer
from .diagnostics import runtime_entrypoint
from .errors import (
    RuntimeDiagnostic,
    RuntimePhase,
    check_cancelled,
    emit,
    runtime_checkpoint,
)
from .reference import compute_reference_spectrogram as _reference_spectrogram  # noqa: F401 - compatibility export
from .reference import extract_speaker_reference
from .reference import load_reference_audio_once
from .semantic import SemanticRunner
from .text import G2PWManager, run_text_frontend

logger = logging.getLogger("runtime.gsv.native")


def _ensure_gpt_path() -> None:
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    gpt_root = str(Path(root) / "GPT_SoVITS")
    if gpt_root not in sys.path:
        sys.path.insert(0, gpt_root)


def _clean_text_features(
    text: str,
    language: str,
    version: str,
    tokenizer,
    bert_model,
    device: str,
    dtype,
    resolution=None,
    *,
    g2pw_factory=None,
):
    """向后兼容辅助函数（供现有单测直接导入调用）。"""
    out = run_text_frontend(
        text,
        language,
        version=version,
        tokenizer=tokenizer,
        bert_model=bert_model,
        device=device,
        dtype=dtype,
        resolution=resolution,
        g2pw_factory=g2pw_factory,
    )
    return list(out.phones), out.bert, out.norm_text


@runtime_entrypoint(RuntimePhase.REFERENCE, "reference.decode", "REFERENCE_DECODE_FAILED")
def _load_audio(path: str, target_sr: int, device: str):
    """向后兼容辅助函数。"""
    target_audio, _ = load_reference_audio_once(path, target_sr, device)
    return target_audio


class NativeInferenceBackend:
    """薄编排器：调度 reference / text / semantic / acoustic 四个独立阶段模块。"""

    def __init__(
        self,
        *,
        t2s_model,
        vq_model,
        hps,
        device: str,
        dtype,
        resources_root: str,
        cnhubert_path=None,
        bert_path=None,
        frontend_pool=None,
        enable_static_kv: bool = True,
        enable_ge_cache: bool = True,
        enable_inference_mode: bool = True,
        enable_cuda_graph: bool | None = None,
        sovits_revision: str = "",
    ) -> None:
        self.t2s_model = t2s_model
        self.vq_model = vq_model
        self.hps = hps
        self.device = device
        self.dtype = dtype
        self.sample_rate = int(hps.data.sampling_rate)
        self.resources_root = Path(resources_root)
        self.cnhubert_path = cnhubert_path
        self.bert_path = bert_path
        self._frontend_pool = frontend_pool
        self._frontend_pool_key = None
        self._frontend_revisions: tuple[str, str, str] = ()
        self._frontends_ready = False
        self._closed = False
        self.enable_static_kv = enable_static_kv
        self.enable_ge_cache = enable_ge_cache
        self.enable_inference_mode = enable_inference_mode
        self.enable_cuda_graph = enable_cuda_graph
        self._sovits_revision = sovits_revision

        self._g2pw_manager = G2PWManager(
            resources_root=self.resources_root,
            bert_path=self.bert_path,
            device=self.device,
            dtype="float32",
            frontend_pool=self._frontend_pool,
        )
        self._semantic_runner = SemanticRunner(self.t2s_model)
        self._acoustic_runner = AcousticRunner(self.vq_model, self.hps)
        self._ja2zh_enhancer = Ja2ZhEnhancer(self.resources_root)

    @property
    def _g2pw(self):
        return self._g2pw_manager._g2pw

    @_g2pw.setter
    def _g2pw(self, value) -> None:
        self._g2pw_manager._g2pw = value

    def _should_use_cuda_graph(self) -> bool:
        import torch

        if self.enable_cuda_graph is not None:
            return bool(self.enable_cuda_graph)
        return self.device == "cuda" and self.dtype in (torch.float16, torch.bfloat16)

    def _ensure_frontends(self) -> None:
        if self._frontends_ready:
            return
        from .resources import acquire_frontends
        from .types import RuntimeConfig

        config = RuntimeConfig(
            str(self.resources_root), device=self.device,
            cnhubert_path=self.cnhubert_path, bert_path=self.bert_path,
            frontend_pool=self._frontend_pool,
        )
        self._frontend_pool_key, resources, self._frontend_revisions = acquire_frontends(config, self.device, self.dtype)
        self.ssl_model = resources["ssl_model"]
        self.tokenizer = resources["tokenizer"]
        self.bert_model = resources["bert_model"]
        self.sv_model = resources["sv_model"]
        self._frontends_ready = True

    def frontend_revisions(self) -> tuple[str, str, str]:
        """Return content revisions for resources used by reference components."""
        self._ensure_frontends()
        return self._frontend_revisions

    def _get_g2pw(self, control=None, observer=None):
        _ensure_gpt_path()
        return self._g2pw_manager.get(control=control, observer=observer)

    def prepare_speaker_reference(self, request, control=None, observer=None):
        """Extract only audio-derived speaker material; output is CPU-owned."""
        check_cancelled(control, "reference.start", observer)
        with runtime_checkpoint(observer, RuntimePhase.RESOURCE, "resources.frontends", "RESOURCE_MISSING", control):
            self._ensure_frontends()
        check_cancelled(control, "reference.frontends", observer)
        artifacts = extract_speaker_reference(
            request,
            sample_rate=self.sample_rate,
            hps=self.hps,
            ssl_model=self.ssl_model,
            vq_model=self.vq_model,
            sv_model=self.sv_model,
            device=self.device,
            dtype=self.dtype,
            control=control,
            observer=observer,
        )
        return artifacts.to_payload()

    def prepare_reference_text(self, request, control=None, observer=None):
        """Extract transcript-derived material independently from speaker audio."""
        check_cancelled(control, "reference.text.start", observer)
        with runtime_checkpoint(observer, RuntimePhase.RESOURCE, "resources.frontends", "RESOURCE_MISSING", control):
            self._ensure_frontends()
        text_out = run_text_frontend(
            request.text,
            request.language,
            version=self.hps.model.version,
            tokenizer=self.tokenizer,
            bert_model=self.bert_model,
            device=self.device,
            dtype=self.dtype,
            resolution=request.language_resolution,
            g2pw_factory=lambda: self._get_g2pw(control, observer),
            checkpoint_prefix="reference",
            control=control,
            observer=observer,
        )
        check_cancelled(control, "reference.output", observer)
        return {
            "phones": text_out.phones,
            "bert": text_out.bert.detach().cpu().clone(),
            "text": text_out.norm_text,
        }

    def compose_reference(self, speaker, text):
        """Combine isolated CPU components into the legacy backend payload shape."""
        return {**speaker, **text}

    def prepare_reference(self, request, control=None, observer=None):
        """Compatibility entrypoint for callers not using Runtime component caching."""
        return self.compose_reference(
            self.prepare_speaker_reference(request, control, observer),
            self.prepare_reference_text(request, control, observer),
        )

    def prepare_text_frontend(self, request, config, control=None, observer=None):
        """Run only the language/text frontend stage for one segment."""
        check_cancelled(control, "text.start", observer)
        with runtime_checkpoint(observer, RuntimePhase.RESOURCE, "resources.frontends", "RESOURCE_MISSING", control):
            self._ensure_frontends()
        enable_whole_bert = bool(getattr(config, "extra", {}).get("enable_whole_sentence_bert", False))
        return run_text_frontend(
            request.text,
            request.language,
            version=self.hps.model.version,
            tokenizer=self.tokenizer,
            bert_model=self.bert_model,
            device=self.device,
            dtype=self.dtype,
            resolution=request.language_resolution,
            g2pw_factory=lambda: self._get_g2pw(control, observer),
            enable_whole_sentence_bert=enable_whole_bert,
            checkpoint_prefix="text",
            control=control,
            observer=observer,
        )

    def render_segment(self, request, features, config, control=None, observer=None):
        import torch

        total_start = time.perf_counter()
        if request.precomputed_text is not None:
            text_out = request.precomputed_text
        else:
            text_out = self.prepare_text_frontend(request, config, control, observer)
        with runtime_checkpoint(observer, RuntimePhase.RESOURCE, "resources.frontends", "RESOURCE_MISSING", control):
            self._ensure_frontends()

        # 2. 跨语种 ja->zh 增强 (R2b 两跳轻快中文种子 + D1 R/S 拆源先验条件)
        spec_obj = features["spectrogram"]
        sv_obj = features["speaker"]
        sv_rev = self._frontend_revisions[2] if len(self._frontend_revisions) >= 3 else ""
        audio_rev = str(features.get("audio_revision") or "")
        spec_sig = f"{tuple(getattr(spec_obj, 'shape', ()))}:{float(spec_obj.sum().item()):.6f}" if hasattr(spec_obj, "sum") else ""
        sv_sig = f"{tuple(getattr(sv_obj, 'shape', ()))}:{float(sv_obj.sum().item()):.6f}" if hasattr(sv_obj, "sum") else ""
        ref_lang = features.get("reference_language")
        enc_spec_obj = None
        enc_spec_weight = 0.0
        ref_hf_atten_db = 0.0
        xling_mode = "none"
        xling_anchor_slot = ""
        xling_anchor_rev = ""
        xling_seed_id = ""
        effective_top_p = config.top_p
        effective_temperature = config.temperature
        eff_min_p = 0.0
        eff_eat_floor: float | None = None
        eff_eat_low = 1.75
        eff_eat_high = 2.85

        ref_phones = list(features["phones"])
        ref_bert_src = features["bert"]
        ref_semantic_src = features["semantic"]

        if self._ja2zh_enhancer.should_activate(
            is_v2pro=bool(getattr(self.vq_model, "is_v2pro", False)),
            ref_language=ref_lang,
            target_language=getattr(request, "language", None),
            resolution=getattr(text_out, "resolution", None),
            config=config,
        ):
            anchor = self._ja2zh_enhancer.resolve_anchor(
                target_lang="zh",
                hps=self.hps,
                sample_rate=self.sample_rate,
                device=self.device,
            )
            if anchor is not None:
                enc_spec_obj = anchor.spectrogram
                enc_spec_weight = self._ja2zh_enhancer.resolve_prior_mix_weight(config)
                ref_hf_atten_db = self._ja2zh_enhancer.resolve_ref_hf_attenuation_db(config)
                seed_purify = self._ja2zh_enhancer.resolve_seed_purify_strength(config)
                effective_top_p, effective_temperature = self._ja2zh_enhancer.resolve_effective_sampling(config)
                eff_min_p, eff_eat_floor, eff_eat_low, eff_eat_high = self._ja2zh_enhancer.resolve_sampling_guards(config)
                xling_anchor_slot = anchor.slot
                xling_anchor_rev = anchor.revision
                xling_mode = "ja2zh_d1"
                seed_cache_key = (
                    audio_rev,
                    spec_sig,
                    sv_sig,
                    self._sovits_revision,
                    str(getattr(self.hps.model, "version", "")),
                    anchor.slot,
                    anchor.revision,
                    f"w={enc_spec_weight:.3f}",
                    f"hf={ref_hf_atten_db:.2f}",
                    f"sp={seed_purify:.2f}",
                    str(self.dtype),
                )
                two_hop = self._ja2zh_enhancer.get_or_build_two_hop_seed(
                    cache_key=seed_cache_key,
                    anchor=anchor,
                    prior_anchor_weight=enc_spec_weight,
                    ref_hf_attenuation_db=ref_hf_atten_db,
                    seed_purify_strength=seed_purify,
                    ref_phones=ref_phones,
                    ref_bert=ref_bert_src,
                    ref_semantic=ref_semantic_src,
                    spec_obj=spec_obj,
                    sv_obj=sv_obj,
                    semantic_runner=self._semantic_runner,
                    acoustic_runner=self._acoustic_runner,
                    ssl_model=self.ssl_model,
                    vq_model=self.vq_model,
                    tokenizer=self.tokenizer,
                    bert_model=self.bert_model,
                    g2pw_factory=lambda: self._get_g2pw(control, observer),
                    model_version=self.hps.model.version,
                    sample_rate=self.sample_rate,
                    device=self.device,
                    dtype=self.dtype,
                    enable_static_kv=self.enable_static_kv,
                    enable_inference_mode=self.enable_inference_mode,
                    enable_cuda_graph=self._should_use_cuda_graph(),
                    control=control,
                    observer=observer,
                )
                if two_hop is not None:
                    ref_phones = list(two_hop.phones)
                    ref_bert_src = two_hop.bert
                    ref_semantic_src = two_hop.semantic
                    xling_seed_id = two_hop.seed_id
                    xling_mode = "ja2zh_r2b_d1"

        # 3. GPT semantic stage
        ref_bert = None
        prompt = None
        text_bert = None
        all_phones = None
        all_bert = None
        try:
            ref_bert = ref_bert_src.to(device=self.device, dtype=self.dtype)
            prompt = torch.as_tensor(ref_semantic_src, dtype=torch.long, device=self.device).view(1, -1)
            text_bert = text_out.bert.to(device=self.device, dtype=self.dtype)
            all_phones = torch.tensor([ref_phones + list(text_out.phones)], dtype=torch.long, device=self.device)
            all_bert = torch.cat([ref_bert, text_bert], dim=1).unsqueeze(0)

            sem_kwargs: dict[str, Any] = {}
            if eff_min_p > 0.0 or eff_eat_floor is not None:
                sem_kwargs = {
                    "min_p": eff_min_p,
                    "eat_temperature_floor": eff_eat_floor,
                    "eat_entropy_low": eff_eat_low,
                    "eat_entropy_high": eff_eat_high,
                }
            semantic_out = self._semantic_runner.run(
                all_phones=all_phones,
                prompt_semantic=prompt,
                all_bert=all_bert,
                top_k=config.top_k,
                top_p=effective_top_p,
                temperature=effective_temperature,
                early_stop_num=1500,
                seed=getattr(config, "seed", None),
                enable_static_kv=self.enable_static_kv,
                enable_inference_mode=self.enable_inference_mode,
                enable_cuda_graph=self._should_use_cuda_graph(),
                control=control,
                observer=observer,
                **sem_kwargs,
            )
        finally:
            del ref_bert, prompt, text_bert, all_phones, all_bert

        # 4. SoVITS acoustic stage
        # S4-B1.3: ge 缓存 key 严格包含 sovits_revision / sv_revision / speaker_audio_sha256 / dtype / conditioning 内容摘要 / 跨语种锚点摘要
        ge_cache_key = (
            self._sovits_revision,
            sv_rev,
            audio_rev,
            str(self.dtype),
            spec_sig,
            sv_sig,
            xling_anchor_slot,
            xling_anchor_rev,
            f"w={enc_spec_weight:.3f}",
            f"hf={ref_hf_atten_db:.2f}",
        )
        acoustic_out = self._acoustic_runner.render_segment(
            semantic_tokens=semantic_out.tokens,
            phones=text_out.phones,
            spec=spec_obj,
            sv_emb=sv_obj,
            enc_spec=enc_spec_obj,
            enc_spec_weight=enc_spec_weight,
            ref_hf_attenuation_db=ref_hf_atten_db,
            config=config,
            device=self.device,
            dtype=self.dtype,
            ge_cache_key=ge_cache_key,
            enable_ge_cache=self.enable_ge_cache,
            enable_inference_mode=self.enable_inference_mode,
            control=control,
            observer=observer,
        )

        total_ms = (time.perf_counter() - total_start) * 1000.0
        total_samples = (
            int(acoustic_out.core_audio.size)
            + int(acoustic_out.left_margin_audio.size)
            + int(acoustic_out.right_margin_audio.size)
        )
        audio_ms = (total_samples / max(self.sample_rate, 1)) * 1000.0
        rtf = (total_ms / audio_ms) if audio_ms > 0 else 0.0
        dtype_str = str(self.dtype).removeprefix("torch.")

        if semantic_out.stop_reason == "max_len":
            logger.warning(
                "segment_id=%s reached semantic max_len (%d tokens); audio may be truncated",
                request.segment_id,
                len(semantic_out.tokens),
            )

        # 4. 发射单行段级汇总诊断（供主日志 INFO 仅输出 1 行汇总）
        emit(
            observer,
            RuntimeDiagnostic(
                "segment.done",
                RuntimePhase.OUTPUT,
                "segment.done",
                {
                    "device": self.device,
                    "dtype": dtype_str,
                    "mode": semantic_out.mode,
                    "g2p_ms": f"{text_out.timings.get('g2p_ms', 0.0):.1f}",
                    "bert_ms": f"{text_out.timings.get('bert_ms', 0.0):.1f}",
                    "prefill_ms": f"{semantic_out.timings.get('prefill_ms', 0.0):.1f}",
                    "decode_ms": f"{semantic_out.timings.get('decode_ms', 0.0):.1f}",
                    "tokens": str(len(semantic_out.tokens)),
                    "tok_s": f"{semantic_out.timings.get('tok_s', 0.0):.1f}",
                    "stop": semantic_out.stop_reason,
                    "eos_trigger": semantic_out.eos_trigger or "none",
                    "argmax_eos_steps": str(semantic_out.argmax_eos_steps),
                    "sovits_ms": f"{acoustic_out.timings.get('sovits_ms', 0.0):.1f}",
                    "audio_ms": f"{audio_ms:.0f}",
                    "rtf": f"{rtf:.3f}",
                    "total_ms": f"{total_ms:.1f}",
                    "xling": xling_mode,
                },
            ),
        )

        merged_trace = dict(acoustic_out.trace or {})
        merged_trace.update(
            {
                "semantic_stop_reason": semantic_out.stop_reason,
                "semantic_eos_trigger": semantic_out.eos_trigger,
                "semantic_argmax_eos_steps": semantic_out.argmax_eos_steps,
                "semantic_truncated_at_max_len": semantic_out.stop_reason == "max_len",
                "cross_lingual_mode": xling_mode,
                "cross_lingual_anchor_slot": xling_anchor_slot,
                "cross_lingual_anchor_weight": enc_spec_weight,
                "cross_lingual_ref_hf_db": ref_hf_atten_db,
                "cross_lingual_seed_id": xling_seed_id,
                "cross_lingual_effective_temperature": effective_temperature,
                "cross_lingual_effective_top_p": effective_top_p,
                "cross_lingual_min_p": eff_min_p,
                "cross_lingual_eat_floor": eff_eat_floor,
            }
        )

        return SimpleNamespace(
            core_audio=acoustic_out.core_audio,
            left_margin_audio=acoustic_out.left_margin_audio,
            right_margin_audio=acoustic_out.right_margin_audio,
            decoder_frame_count=acoustic_out.decoder_frame_count,
            phone_ids=list(text_out.phones),
            semantic_tokens=list(semantic_out.tokens),
            edit_context=acoustic_out.edit_context,
            trace=merged_trace,
        )

    def render_boundary(self, request, left, right, features, config, control=None, observer=None):
        spec_obj = features["spectrogram"]
        sv_obj = features["speaker"]
        enc_spec_obj = None
        enc_spec_weight = 0.0
        ref_hf_atten_db = 0.0
        anchor_slot = ""
        anchor_rev = ""
        # 边界重渲染与主体片段保持完全一致的 D1 先验与 ref_enc 高频柔化条件，杜绝拼接缝音色跳变
        right_trace = getattr(right, "trace", None) or {}
        left_trace = getattr(left, "trace", None) or {}
        seg_mode = str(right_trace.get("cross_lingual_mode") or left_trace.get("cross_lingual_mode") or "none")
        if (
            seg_mode.startswith("ja2zh")
            and bool(getattr(self.vq_model, "is_v2pro", False))
            and self._ja2zh_enhancer.is_enabled(config)
        ):
            preferred_slot = str(
                right_trace.get("cross_lingual_anchor_slot")
                or left_trace.get("cross_lingual_anchor_slot")
                or ""
            ) or None
            anchor = self._ja2zh_enhancer.resolve_anchor(
                target_lang="zh",
                hps=self.hps,
                sample_rate=self.sample_rate,
                device=self.device,
                preferred_slot=preferred_slot,
            )
            if anchor is not None:
                enc_spec_obj = anchor.spectrogram
                anchor_slot = anchor.slot
                anchor_rev = anchor.revision
                trace_weight = right_trace.get("cross_lingual_anchor_weight")
                if trace_weight is None:
                    trace_weight = left_trace.get("cross_lingual_anchor_weight")
                enc_spec_weight = (
                    float(trace_weight)
                    if trace_weight is not None
                    else self._ja2zh_enhancer.resolve_prior_mix_weight(config)
                )
                trace_hf = right_trace.get("cross_lingual_ref_hf_db")
                if trace_hf is None:
                    trace_hf = left_trace.get("cross_lingual_ref_hf_db")
                ref_hf_atten_db = (
                    float(trace_hf)
                    if trace_hf is not None
                    else self._ja2zh_enhancer.resolve_ref_hf_attenuation_db(config)
                )

        sv_rev = self._frontend_revisions[2] if len(self._frontend_revisions) >= 3 else ""
        audio_rev = str(features.get("audio_revision") or "")
        spec_sig = f"{tuple(getattr(spec_obj, 'shape', ()))}:{float(spec_obj.sum().item()):.6f}" if hasattr(spec_obj, "sum") else ""
        sv_sig = f"{tuple(getattr(sv_obj, 'shape', ()))}:{float(sv_obj.sum().item()):.6f}" if hasattr(sv_obj, "sum") else ""
        ge_cache_key = (
            self._sovits_revision,
            sv_rev,
            audio_rev,
            str(self.dtype),
            spec_sig,
            sv_sig,
            anchor_slot,
            anchor_rev,
            f"w={enc_spec_weight:.3f}",
            f"hf={ref_hf_atten_db:.2f}",
        )

        boundary_out = self._acoustic_runner.render_boundary(
            request=request,
            left=left,
            right=right,
            spec=spec_obj,
            sv_emb=sv_obj,
            enc_spec=enc_spec_obj,
            enc_spec_weight=enc_spec_weight,
            ref_hf_attenuation_db=ref_hf_atten_db,
            ge_cache_key=ge_cache_key,
            enable_ge_cache=self.enable_ge_cache,
            config=config,
            device=self.device,
            dtype=self.dtype,
            control=control,
            observer=observer,
        )
        emit(
            observer,
            RuntimeDiagnostic(
                "boundary.done",
                RuntimePhase.BOUNDARY,
                "boundary.done",
                {
                    "strategy": boundary_out.boundary_strategy,
                    "elapsed_ms": f"{boundary_out.timings.get('elapsed_ms', 0.0):.1f}",
                },
            ),
        )
        return SimpleNamespace(
            boundary_audio=boundary_out.boundary_audio,
            boundary_strategy=boundary_out.boundary_strategy,
            trace=boundary_out.trace,
        )

    def synthesize(self, request, control=None, observer=None):
        from .types import SegmentRequest

        features = self.prepare_reference(request.reference, control, observer)
        if isinstance(features, dict) and "reference_language" not in features:
            features = {
                **features,
                "reference_language": getattr(request.reference, "language", None),
                "audio_revision": getattr(request.reference, "content_revision", "") or "",
            }
        result = self.render_segment(
            SegmentRequest("synthesis", request.text, request.language, language_resolution=request.language_resolution),
            features,
            replace(request.config, margin_frame_count=0),
            control,
            observer,
        )
        return result.core_audio

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.t2s_model = None
        self.vq_model = None
        self._semantic_runner.reset_cuda_graphs()
        self._acoustic_runner.clear_ge_cache()
        self._ja2zh_enhancer.clear_caches()
        self._g2pw_manager.release()
        if self._frontend_pool is not None:
            self._frontend_pool.release(self._frontend_pool_key)
            self._frontend_pool_key = None
        self._frontend_revisions = ()
        self._frontends_ready = False
        for name in ("ssl_model", "bert_model", "sv_model", "tokenizer"):
            model = getattr(self, name, None)
            if model is not None:
                delattr(self, name)

    def move_to(self, device: str, dtype) -> None:
        import torch

        # S4-B2 / B1.3: 设备或精度迁移前必须彻底销毁所有 CUDA Graph 捕获并清空 ge 缓存（防止跨精度复用已舍入 ge）
        self._semantic_runner.reset_cuda_graphs()
        self._acoustic_runner.clear_ge_cache()
        self._ja2zh_enhancer.clear_caches()
        self.t2s_model.to(device=device, dtype=dtype)
        if hasattr(self.t2s_model, "rebuild_inference_blocks"):
            self.t2s_model.rebuild_inference_blocks()
        self.vq_model.to(device=device, dtype=dtype)
        if self._frontends_ready:
            if self._frontend_pool is not None:
                self._frontend_pool.release(self._frontend_pool_key)
                self._frontend_pool_key = None
                self._frontend_revisions = ()
                for name in ("ssl_model", "bert_model", "sv_model", "tokenizer"):
                    delattr(self, name)
                self._frontends_ready = False
            else:
                self.ssl_model.to(device=device)
                self.bert_model.to(device=device)
                self.sv_model.embedding_model.to(device=device, dtype=dtype)
                self.sv_model.is_half = dtype == torch.float16
        self._g2pw_manager.update_device(device, "float32")
        self.device = device
        self.dtype = dtype
