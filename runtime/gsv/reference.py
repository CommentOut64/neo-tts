"""参考音频特征提取阶段：单次解码、特征派生与 CPU 独立产物输出。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .errors import RuntimePhase, check_cancelled, runtime_checkpoint
from .types import ReferenceFeatures, ReferenceRequest


@dataclass(frozen=True, slots=True)
class ReferenceAudioArtifacts:
    """参考音频阶段输出（全部为 CPU 独立拷贝）。"""

    semantic: np.ndarray
    spectrogram: Any
    speaker: Any
    timings: dict[str, float] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "semantic": self.semantic,
            "spectrogram": self.spectrogram,
            "speaker": self.speaker,
        }


def load_reference_audio_once(path: str, target_sr: int, device: str):
    """单次 librosa.load 解码参考音频，并按需派生目标采样率与 16kHz 音频。

    严格保留原有声道合并语义：先重采样再多声道求均值。
    """
    import librosa
    import torch
    import torchaudio

    waveform, source_sr = librosa.load(path, sr=None, mono=False)
    if waveform.ndim == 1:
        waveform = waveform[None, :]
    raw = torch.from_numpy(np.asarray(waveform, dtype=np.float32)).to(device)

    if source_sr != target_sr:
        target_audio = torchaudio.transforms.Resample(source_sr, target_sr).to(device)(raw)
    else:
        target_audio = raw
    if target_audio.shape[0] > 1:
        target_audio = target_audio.mean(0, keepdim=True)

    if target_sr == 16000:
        audio_16k = target_audio
    else:
        if source_sr != 16000:
            audio_16k = torchaudio.transforms.Resample(source_sr, 16000).to(device)(raw)
        else:
            audio_16k = raw
        if audio_16k.shape[0] > 1:
            audio_16k = audio_16k.mean(0, keepdim=True)

    return target_audio, audio_16k


def compute_reference_spectrogram(audio, hps):
    from GPT_SoVITS.module.mel_processing import spectrogram_torch

    return spectrogram_torch(
        audio,
        hps.data.filter_length,
        hps.data.sampling_rate,
        hps.data.hop_length,
        hps.data.win_length,
        center=False,
    )


def extract_speaker_reference(
    request: ReferenceRequest,
    *,
    sample_rate: int,
    hps,
    ssl_model,
    vq_model,
    sv_model,
    device: str,
    dtype,
    control=None,
    observer=None,
) -> ReferenceAudioArtifacts:
    """提取参考音频的 semantic / spectrogram / speaker embedding。"""
    import torch

    total_start = time.perf_counter()
    timings: dict[str, float] = {}

    check_cancelled(control, "reference.start", observer)
    audio = None
    audio_16k = None
    wav16k_padded = None
    ssl = None
    spec = None
    speaker = None
    try:
        t0 = time.perf_counter()
        with runtime_checkpoint(observer, RuntimePhase.REFERENCE, "reference.decode", "REFERENCE_DECODE_FAILED", control):
            audio, audio_16k = load_reference_audio_once(request.audio_path, sample_rate, device)
        timings["decode_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)

        with torch.no_grad(), runtime_checkpoint(observer, RuntimePhase.REFERENCE, "reference.features", "REFERENCE_FEATURE_FAILED", control):
            t_spec = time.perf_counter()
            spec = compute_reference_spectrogram(audio, hps).to(dtype=dtype)
            timings["spec_ms"] = round((time.perf_counter() - t_spec) * 1000.0, 3)

            # 严格保留：CNHubert 拼 0.3s 尾静音，SV 不拼尾静音
            t_ssl = time.perf_counter()
            wav16k_flat = audio_16k.flatten()
            wav16k_padded = torch.cat(
                [wav16k_flat, torch.zeros(int(16000 * 0.3), device=device, dtype=wav16k_flat.dtype)]
            )
            ssl = ssl_model.model(wav16k_padded.unsqueeze(0))["last_hidden_state"].transpose(1, 2).to(dtype=dtype)
            semantic = vq_model.extract_latent(ssl)[0, 0].detach().cpu().numpy().copy()
            timings["ssl_ms"] = round((time.perf_counter() - t_ssl) * 1000.0, 3)

            check_cancelled(control, "reference.semantic", observer)

            t_sv = time.perf_counter()
            speaker = sv_model.compute_embedding3(audio_16k).detach().cpu().clone()
            timings["sv_ms"] = round((time.perf_counter() - t_sv) * 1000.0, 3)

            spec_cpu = spec.detach().cpu().clone()

        check_cancelled(control, "reference.speaker", observer)
        timings["total_ms"] = round((time.perf_counter() - total_start) * 1000.0, 3)
        return ReferenceAudioArtifacts(
            semantic=semantic,
            spectrogram=spec_cpu,
            speaker=speaker,
            timings=timings,
        )
    finally:
        # 显式释放本阶段临时 GPU 中间张量引用
        del audio, audio_16k, wav16k_padded, ssl, spec, speaker


__all__ = [
    "ReferenceAudioArtifacts",
    "ReferenceFeatures",
    "ReferenceRequest",
    "compute_reference_spectrogram",
    "extract_speaker_reference",
    "load_reference_audio_once",
]
