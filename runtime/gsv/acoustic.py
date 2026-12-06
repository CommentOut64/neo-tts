"""SoVITS 声学解码与边界渲染阶段：统一校验、margin 拆分与不透明 edit_context 输出。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np

from .errors import RuntimeFailure, RuntimePhase, check_cancelled, error_info, runtime_checkpoint


class AcousticBackend(Protocol):
    def render_boundary(self, request, left, right, features, config, control=None, observer=None): ...


@dataclass(frozen=True, slots=True)
class AcousticOutput:
    """声学解码阶段输出（跨出 Runtime 前全部为 CPU 独立拷贝）。"""

    core_audio: np.ndarray
    left_margin_audio: np.ndarray
    right_margin_audio: np.ndarray
    decoder_frame_count: int
    edit_context: dict[str, Any] = field(default_factory=dict)
    trace: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BoundaryOutput:
    """边界渲染阶段输出（跨出 Runtime 前为 CPU 独立拷贝）。"""

    boundary_audio: np.ndarray
    boundary_strategy: str
    trace: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)


def split_audio_margins(audio: np.ndarray, encoder_frames, margin_frames: int, stride: int) -> dict[str, Any]:
    count = int(encoder_frames.shape[-1])
    margin = min(max((count - 10) // 2, 0), margin_frames) if count > 0 else 0
    samples = margin * stride
    if margin == 0:
        return {
            "decoder_frame_count": count,
            "core_audio": audio.astype(np.float32, copy=True),
            "left_margin_audio": np.zeros(0, np.float32),
            "right_margin_audio": np.zeros(0, np.float32),
            "left_margin_frames": [],
            "right_margin_frames": [],
        }
    left = audio[:samples].astype(np.float32, copy=True)
    core = audio[samples:-samples].astype(np.float32, copy=True)
    right = audio[-samples:].astype(np.float32, copy=True)
    return {
        "decoder_frame_count": count,
        "core_audio": core,
        "left_margin_audio": left,
        "right_margin_audio": right,
        "left_margin_frames": encoder_frames[..., :margin].detach().cpu().float().squeeze(0).tolist(),
        "right_margin_frames": encoder_frames[..., -margin:].detach().cpu().float().squeeze(0).tolist(),
    }


def _check_finite_waveform(waveform: np.ndarray, checkpoint: str, control) -> None:
    if not np.all(np.isfinite(waveform)):
        raise RuntimeFailure(
            error_info(
                "NAN_OR_INF_OUTPUT",
                checkpoint=checkpoint,
                message="Acoustic decoder produced non-finite audio.",
                control=control,
            )
        )


def _equal_power_crossfade(left_audio: np.ndarray, right_audio: np.ndarray) -> np.ndarray:
    left_arr = np.asarray(left_audio, dtype=np.float32)
    right_arr = np.asarray(right_audio, dtype=np.float32)
    overlap = min(left_arr.size, right_arr.size)
    if overlap == 0:
        return np.concatenate([left_arr, right_arr]).astype(np.float32, copy=True)
    theta = np.linspace(0, np.pi / 2, overlap, dtype=np.float32)
    return np.concatenate(
        [
            left_arr[:-overlap],
            np.cos(theta) * left_arr[-overlap:] + np.sin(theta) * right_arr[:overlap],
            right_arr[overlap:],
        ]
    ).astype(np.float32, copy=True)


class AcousticRunner:
    """SoVITS 声学解码与边界渲染执行器。"""

    def __init__(self, vq_model, hps) -> None:
        self.vq_model = vq_model
        self.hps = hps

    def render_segment(
        self,
        *,
        semantic_tokens: tuple[int, ...],
        phones: tuple[int, ...],
        spec,
        sv_emb,
        config,
        device: str,
        dtype,
        control=None,
        observer=None,
    ) -> AcousticOutput:
        import torch

        t0 = time.perf_counter()
        semantic_tensor = None
        phone_tensor = None
        spec_tensor = None
        sv_tensor = None
        audio = None
        frames = None
        try:
            with torch.no_grad(), runtime_checkpoint(observer, RuntimePhase.ACOUSTIC, "acoustic.decode", "ACOUSTIC_FAILED", control):
                semantic_tensor = torch.tensor(semantic_tokens, dtype=torch.long, device=device).view(1, 1, -1)
                phone_tensor = torch.tensor(phones, dtype=torch.long, device=device).unsqueeze(0)
                spec_tensor = spec.to(device=device, dtype=dtype)
                sv_tensor = sv_emb.to(device=device, dtype=dtype)

                if getattr(config, "seed", None) is not None:
                    # 局部保护 RNG 状态，确保固定 seed 下声学采样可复现且不污染外部 RNG
                    devices = [device] if str(device).startswith("cuda") else []
                    with torch.random.fork_rng(devices=devices):
                        torch.manual_seed(int(config.seed))
                        audio, trace, frames = self.vq_model.decode_with_trace(
                            semantic_tensor,
                            phone_tensor,
                            [spec_tensor],
                            noise_scale=config.noise_scale,
                            speed=config.speed,
                            sv_emb=[sv_tensor],
                        )
                else:
                    audio, trace, frames = self.vq_model.decode_with_trace(
                        semantic_tensor,
                        phone_tensor,
                        [spec_tensor],
                        noise_scale=config.noise_scale,
                        speed=config.speed,
                        sv_emb=[sv_tensor],
                    )

                check_cancelled(control, "acoustic.complete", observer)
                waveform = audio[0][0] if audio.dim() == 3 else audio.reshape(-1)
                waveform_np = waveform.detach().cpu().float().numpy()
                _check_finite_waveform(waveform_np, "acoustic.validate", control)
                peak = float(np.max(np.abs(waveform_np), initial=0.0))
                if peak > 1.0:
                    waveform_np = waveform_np / peak
                split = split_audio_margins(
                    waveform_np,
                    frames,
                    config.margin_frame_count,
                    int(self.hps.data.hop_length),
                )

            edit_context = {
                "boundary_mode": "latent_overlap",
                "decoder_frame_count": split["decoder_frame_count"],
                "left_margin_frames": split["left_margin_frames"],
                "right_margin_frames": split["right_margin_frames"],
            }
            merged_trace = dict(trace or {})
            merged_trace.update(
                {
                    "left_margin_frames": split["left_margin_frames"],
                    "right_margin_frames": split["right_margin_frames"],
                }
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return AcousticOutput(
                core_audio=split["core_audio"],
                left_margin_audio=split["left_margin_audio"],
                right_margin_audio=split["right_margin_audio"],
                decoder_frame_count=split["decoder_frame_count"],
                edit_context=edit_context,
                trace=merged_trace,
                timings={"sovits_ms": elapsed_ms},
            )
        finally:
            del semantic_tensor, phone_tensor, spec_tensor, sv_tensor, audio, frames

    def render_boundary(
        self,
        *,
        request,
        left,
        right,
        spec,
        sv_emb,
        config,
        device: str,
        dtype,
        control=None,
        observer=None,
    ) -> BoundaryOutput:
        import torch

        t0 = time.perf_counter()
        check_cancelled(control, "boundary.start", observer)
        strategy = request.effective_strategy or request.strategy

        if strategy == "crossfade_only":
            with runtime_checkpoint(observer, RuntimePhase.BOUNDARY, "boundary.crossfade", "BOUNDARY_RENDER_FAILED", control):
                audio_np = _equal_power_crossfade(left.right_margin_audio, right.left_margin_audio)
                _check_finite_waveform(audio_np, "boundary.validate", control)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return BoundaryOutput(
                boundary_audio=audio_np,
                boundary_strategy=strategy,
                trace={"boundary_kind": "crossfade_only"},
                timings={"elapsed_ms": elapsed_ms},
            )

        overlap = None
        right_semantic = None
        right_phones = None
        spec_tensor = None
        sv_tensor = None
        audio = None
        try:
            with torch.no_grad(), runtime_checkpoint(observer, RuntimePhase.BOUNDARY, "boundary.decode", "BOUNDARY_RENDER_FAILED", control):
                left_ctx = getattr(left, "edit_context", None) or {}
                raw_overlap = left_ctx.get("right_margin_frames")
                if not raw_overlap:
                    raw_overlap = (getattr(left, "trace", None) or {}).get("right_margin_frames", [])
                overlap = torch.tensor(raw_overlap, dtype=torch.float32, device=device)
                if overlap.numel() == 0:
                    raise RuntimeFailure(
                        error_info(
                            "BOUNDARY_CONTEXT_MISSING",
                            checkpoint="boundary.validate",
                            message="Left segment is missing boundary margin frames.",
                            control=control,
                        )
                    )
                if overlap.ndim == 1:
                    overlap = overlap.view(1, 1, -1)
                elif overlap.ndim == 2:
                    overlap = overlap.unsqueeze(0)

                right_semantic = torch.tensor(right.semantic, dtype=torch.long, device=device).view(1, 1, -1)
                right_phones = torch.tensor(right.phones, dtype=torch.long, device=device).unsqueeze(0)
                spec_tensor = spec.to(device=device, dtype=dtype)
                sv_tensor = sv_emb.to(device=device, dtype=dtype)

                audio, frame_count, trace = self.vq_model.decode_boundary_prefix(
                    right_semantic,
                    right_phones,
                    [spec_tensor],
                    left_overlap_frames=overlap,
                    boundary_overlap_frame_count=config.boundary_overlap_frame_count,
                    boundary_padding_frame_count=config.boundary_padding_frame_count,
                    boundary_result_frame_count=config.boundary_result_frame_count,
                    noise_scale=config.noise_scale,
                    speed=config.speed,
                    sv_emb=[sv_tensor],
                )
                check_cancelled(control, "boundary.complete", observer)
                waveform_np = (audio[0][0] if audio.dim() == 3 else audio.reshape(-1)).detach().cpu().float().numpy().copy()
                _check_finite_waveform(waveform_np, "boundary.validate", control)

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return BoundaryOutput(
                boundary_audio=waveform_np,
                boundary_strategy=strategy,
                trace={**(trace or {}), "boundary_frame_count": frame_count},
                timings={"elapsed_ms": elapsed_ms},
            )
        finally:
            del overlap, right_semantic, right_phones, spec_tensor, sv_tensor, audio


__all__ = [
    "AcousticBackend",
    "AcousticOutput",
    "AcousticRunner",
    "BoundaryOutput",
    "split_audio_margins",
]
