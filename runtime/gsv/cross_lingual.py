"""日文角色 -> 中文合成零训练跨语种增强（R2b 谐波提纯两跳中文种子 + D1 R/S 拆源先验 + EAT/min_p 自适应采样）。

职责边界：
- 仅运行在 runtime.gsv 内部，不依赖任何 backend/FastAPI/Pydantic 模块；
- 仅在 v2Pro / v2ProPlus 底模且 ref_language == 'ja'、目标分段为中文时激活；
- 所有缓存产物严格以 CPU FP32 clone 保存，随 move_to / close 彻底释放。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .errors import RuntimeDiagnostic, RuntimePhase, check_cancelled, emit
from .language import LanguageResolution, resolve_pretrained_models_dir
from .reference import compute_reference_spectrogram, load_reference_audio_once
from .text import run_text_frontend

logger = logging.getLogger("runtime.gsv.cross_lingual")

_DEFAULT_TWO_HOP_SEED_TEXT = "今天下午没什么特别的安排，我们在附近随便走走，顺便买点喝的吧。"
_DEFAULT_TWO_HOP_SEEDS = (303, 202, 606, 101)
_DEFAULT_PRIOR_ANCHOR_WEIGHT = 0.5
_DEFAULT_REF_HF_ATTENUATION_DB = -4.8
_DEFAULT_SEED_PURIFY_STRENGTH = 0.70
_DEFAULT_JA2ZH_SOFT_TEMP_KNEE = 0.80
_DEFAULT_JA2ZH_SOFT_TEMP_SLOPE = 0.30
_DEFAULT_JA2ZH_MAX_TOP_P = 0.90
_DEFAULT_JA2ZH_MIN_P = 0.16
_DEFAULT_JA2ZH_EAT_FLOOR = 0.60
_DEFAULT_JA2ZH_EAT_ENTROPY_LOW = 1.75
_DEFAULT_JA2ZH_EAT_ENTROPY_HIGH = 2.85


def _parse_float_setting(raw: Any, default: float, *, low: float, high: float) -> float:
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not np.isfinite(val):
        return default
    return max(low, min(high, val))


def _parse_bool_flag(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _file_sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:16]


def _zh_char_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def purify_seed_waveform_16k_torch(wav_16k: Any, *, sr: int = 16000, strength: float = _DEFAULT_SEED_PURIFY_STRENGTH) -> Any:
    """对送入 CNHuBERT 重编码前的 16kHz 种子波形做有声帧谐波谷底去气声提纯。

    机理：
    - 仅在低频能量显著高于高频能量的有声元音帧激活，100% 保护清辅音 (s/sh/q/x/t/k) 瞬态；
    - 1600Hz 以下核心共振峰 (F0/F1/F2) 保持零改动，仅压制 1600~8000Hz 谐波谷底的非周期漏气杂讯，
      切断第 1 跳跨语种声码器沙哑底噪在第 2 跳 S1 Prompt 中的复利放大。
    """
    import torch
    import torch.nn.functional as F

    s = max(0.0, min(1.0, float(strength)))
    if s <= 0.0 or wav_16k.numel() < 1024:
        return wav_16k

    orig_dtype = wav_16k.dtype
    y = wav_16k.reshape(-1).to(dtype=torch.float32)
    n_fft = 512
    hop = 128
    win = torch.hann_window(n_fft, device=y.device, dtype=torch.float32)
    stft = torch.stft(y, n_fft=n_fft, hop_length=hop, win_length=n_fft, window=win, return_complex=True)
    mag = torch.abs(stft) + 1e-8  # [F=257, T]
    freqs = torch.linspace(0.0, float(sr) / 2.0, steps=mag.size(0), device=y.device, dtype=torch.float32)

    lf_mask = (freqs >= 180.0) & (freqs <= 1800.0)
    hf_mask = (freqs >= 3500.0) & (freqs <= 7800.0)
    lf_e = (mag[lf_mask] ** 2).sum(dim=0) + 1e-10
    hf_e = (mag[hf_mask] ** 2).sum(dim=0) + 1e-10
    voiced_weight = torch.clamp((torch.log10(lf_e / hf_e) - 0.6) / 0.8, 0.0, 1.0).unsqueeze(0)  # [1, T]

    # 频率轴局部 9-bin (±125Hz) 滑动峰值包络：谐波峰顶 rel_level=1.0，谐波间沙哑杂讯谷底 << 1.0
    local_peak = (
        F.max_pool1d(mag.unsqueeze(0).transpose(1, 2), kernel_size=9, stride=1, padding=4)
        .transpose(1, 2)
        .squeeze(0)
        + 1e-8
    )
    rel_level = torch.clamp(mag / local_peak, 0.0, 1.0)
    freq_mask = torch.clamp((freqs - 1600.0) / (3200.0 - 1600.0), 0.0, 1.0).unsqueeze(1)  # [F, 1]
    valley_gain = torch.clamp(torch.pow(rel_level, 1.35 * s), 0.22, 1.0)
    shelf_db = -3.5 * s * torch.clamp((freqs - 3000.0) / (7500.0 - 3000.0), 0.0, 1.0).unsqueeze(1)
    shelf_gain = torch.pow(10.0, shelf_db / 20.0)

    eff_gain = 1.0 - (voiced_weight * freq_mask) * (1.0 - valley_gain * shelf_gain)
    cleaned = torch.istft(
        stft * eff_gain,
        n_fft=n_fft,
        hop_length=hop,
        win_length=n_fft,
        window=win,
        length=int(y.numel()),
    )
    return cleaned.to(dtype=orig_dtype)


def _score_seed_waveform(wav_np: np.ndarray, sample_rate: int, text: str, stop_reason: str) -> float:
    """结合有声帧谐噪比 (HNR)、有声高频平坦度与语速的轻量种子打分（纯 NumPy 毫秒级完成）。"""
    if stop_reason != "eos":
        return -1e6
    arr = np.asarray(wav_np, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return -1e6
    duration_s = arr.size / max(sample_rate, 1)
    if duration_s < 2.8 or duration_s > 7.5:
        return -1e5

    cps = _zh_char_count(text) / max(duration_s, 1e-3)
    cps_penalty = abs(cps - 4.5) * 2.2
    rms_db = float(20.0 * np.log10(np.sqrt(np.mean(arr * arr)) + 1e-12))

    n_fft = 1024
    hop = 512
    hf_lf_db = -14.0
    voiced_hf_flat = 0.20
    hnr_db = 8.0
    if arr.size >= n_fft:
        n_frames = 1 + (arr.size - n_fft) // hop
        strides = (arr.strides[0] * hop, arr.strides[0])
        frames = np.lib.stride_tricks.as_strided(arr, shape=(n_frames, n_fft), strides=strides)
        window = np.hanning(n_fft).astype(np.float32)
        win_frames = (frames - np.mean(frames, axis=1, keepdims=True)) * window[None, :]
        spec_c = np.fft.rfft(win_frames, n=n_fft, axis=1)
        mag = np.abs(spec_c) + 1e-8
        power = mag * mag
        frame_energy = np.sum(power, axis=1)
        active = frame_energy > (float(np.max(frame_energy)) * 1e-3 + 1e-12)
        if np.any(active):
            mag_act = mag[active]
            pow_act = power[active]
            geo = np.exp(np.mean(np.log(mag_act), axis=1))
            arith = np.mean(mag_act, axis=1)
            flatness = float(np.mean(geo / (arith + 1e-12)))

            freqs = np.fft.rfftfreq(n_fft, d=1.0 / max(sample_rate, 1))
            lf_mask = (freqs >= 200.0) & (freqs <= 2000.0)
            hf_mask = (freqs >= 4000.0) & (freqs <= 12000.0)
            vhf_mask = (freqs >= 2000.0) & (freqs <= 8000.0)
            if np.any(lf_mask) and np.any(hf_mask):
                lf_f = np.sum(pow_act[:, lf_mask], axis=1) + 1e-12
                hf_f = np.sum(pow_act[:, hf_mask], axis=1) + 1e-12
                hf_lf_db = float(10.0 * np.log10(float(np.mean(hf_f)) / float(np.mean(lf_f))))
                voiced_mask = lf_f > (hf_f * 4.0)
                if np.any(voiced_mask) and np.any(vhf_mask):
                    mag_vhf = mag_act[voiced_mask][:, vhf_mask]
                    voiced_hf_flat = float(
                        np.mean(np.exp(np.mean(np.log(mag_vhf), axis=1)) / (np.mean(mag_vhf, axis=1) + 1e-12))
                    )
                    # 有声帧批量 FFT 自相关估计 HNR，奖励声带闭合干净、不沙哑的候选种子
                    v_frames = win_frames[active][voiced_mask]
                    ac_spec = np.fft.rfft(v_frames, n=2048, axis=1)
                    ac = np.fft.irfft(ac_spec * np.conj(ac_spec), n=2048, axis=1)[:, :n_fft]
                    w_spec = np.fft.rfft(window, n=2048)
                    w_ac = np.maximum(np.fft.irfft(w_spec * np.conj(w_spec), n=2048)[:n_fft], 1e-8)
                    w_ac = np.maximum(w_ac / w_ac[0], 0.15)
                    min_lag = max(1, int(sample_rate / 750.0))
                    max_lag = min(n_fft - 1, max(min_lag + 2, int(sample_rate / 130.0)))
                    ac_norm = ac[:, min_lag:max_lag] / (ac[:, :1] + 1e-12) / w_ac[None, min_lag:max_lag]
                    r_peaks = np.clip(np.max(ac_norm, axis=1), 0.05, 0.995)
                    hnr_db = float(np.median(10.0 * np.log10(r_peaks / (1.0 - r_peaks))))
        else:
            flatness = 1.0
    else:
        flatness = 0.5

    hf_breath_penalty = max(0.0, hf_lf_db + 14.0) * 0.6
    return round(
        (rms_db + 25.0) * 0.40
        + (hnr_db - 8.0) * 0.55
        - voiced_hf_flat * 22.0
        - flatness * 110.0
        - hf_breath_penalty
        - cps_penalty,
        4,
    )


@dataclass(frozen=True, slots=True)
class CrossLingualAnchor:
    """已加载的目标语种 R_target 频谱锚点（CPU FP32 clone）。"""

    target_lang: str
    slot: str
    audio_path: str
    revision: str
    spectrogram: Any  # CPU float32 tensor [1, spec_bins, T]


@dataclass(frozen=True, slots=True)
class TwoHopSeedArtifacts:
    """R2b 两跳角色中文种子（CPU 独立拷贝，经有声谐波提纯 + 0.3s 尾静音重编码语义码）。"""

    semantic: np.ndarray
    phones: tuple[int, ...]
    bert: Any  # CPU float32 tensor [1024, T_ph]
    norm_text: str
    seed_id: str
    anchor_slot: str
    anchor_revision: str


def select_anchor_entry(
    config_data: dict[str, Any],
    base_dir: Path,
    target_lang: str,
    speaker_f0_hz: float | None = None,
) -> tuple[str, Path] | None:
    """按目标语种与可选基频选择锚点；目标音域留空时自动回退至最近非空槽位或默认槽位。"""
    lang_cfg = config_data.get(target_lang)
    if not isinstance(lang_cfg, dict):
        return None
    slots = lang_cfg.get("slots")
    if not isinstance(slots, dict):
        return None

    available: list[tuple[str, Path, tuple[float, float]]] = []
    for slot_name, entry in slots.items():
        if not isinstance(entry, dict):
            continue
        raw_path = entry.get("audio_path")
        if not raw_path or not isinstance(raw_path, str):
            continue
        candidate = Path(raw_path)
        resolved = candidate if candidate.is_absolute() else (base_dir / candidate).resolve()
        if not resolved.is_file():
            continue
        f0_range = entry.get("f0_range_hz")
        if isinstance(f0_range, (list, tuple)) and len(f0_range) == 2:
            lo, hi = float(f0_range[0]), float(f0_range[1])
        else:
            lo, hi = 0.0, 1000.0
        available.append((str(slot_name), resolved, (lo, hi)))

    if not available:
        return None

    if speaker_f0_hz is not None and speaker_f0_hz > 0:
        for slot_name, path, (lo, hi) in available:
            if lo <= speaker_f0_hz <= hi:
                return slot_name, path
        available.sort(key=lambda item: abs(0.5 * (item[2][0] + item[2][1]) - speaker_f0_hz))
        return available[0][0], available[0][1]

    default_slot = str(lang_cfg.get("default_slot") or "")
    for slot_name, path, _ in available:
        if slot_name == default_slot:
            return slot_name, path
    return available[0][0], available[0][1]


def is_target_chinese(language: str | None, resolution: LanguageResolution | None) -> bool:
    """仅对纯中文（或不含日语的中文为主中英混杂）分段激活 ja->zh 增强。"""
    if resolution is not None:
        mode = (resolution.mode or "").strip().lower()
        if mode == "zh":
            return True
        if mode == "mixed":
            span_langs = {span.language for span in resolution.spans}
            return "zh" in span_langs and "ja" not in span_langs
        return False
    return (language or "").strip().lower() == "zh"


class Ja2ZhEnhancer:
    """管理跨语种 R_ZH 锚点缓存、R2b 谐波提纯两跳种子缓存与自适应采样策略。"""

    def __init__(self, resources_root: str | Path, *, max_seed_cache_entries: int = 8) -> None:
        self.resources_root = Path(resources_root)
        self._max_seed_cache_entries = max(1, int(max_seed_cache_entries))
        self._anchor_cache: dict[tuple[str, str], CrossLingualAnchor | None] = {}
        self._seed_cache: dict[tuple[str, ...], TwoHopSeedArtifacts] = {}

    def clear_caches(self) -> None:
        self._anchor_cache.clear()
        self._seed_cache.clear()

    @staticmethod
    def is_enabled(config: Any) -> bool:
        extra = getattr(config, "extra", None) or {}
        if "enable_ja2zh_enhance" in extra:
            return _parse_bool_flag(extra.get("enable_ja2zh_enhance"), True)
        return _parse_bool_flag(os.environ.get("NEO_TTS_JA2ZH_ENHANCE"), True)

    @staticmethod
    def resolve_prior_mix_weight(config: Any) -> float:
        """D1 先验频谱混合权重 w ∈ [0, 1]：R_prior = (1-w)*R_JP_mod + w*R_ZH，默认 0.5。"""
        extra = getattr(config, "extra", None) or {}
        if "ja2zh_prior_anchor_weight" in extra:
            return _parse_float_setting(
                extra.get("ja2zh_prior_anchor_weight"), _DEFAULT_PRIOR_ANCHOR_WEIGHT, low=0.0, high=1.0
            )
        return _parse_float_setting(
            os.environ.get("NEO_TTS_JA2ZH_ANCHOR_WEIGHT"),
            _DEFAULT_PRIOR_ANCHOR_WEIGHT,
            low=0.0,
            high=1.0,
        )

    @staticmethod
    def resolve_ref_hf_attenuation_db(config: Any) -> float:
        """送入 ref_enc 的目标角色频谱高频搁架衰减 (dB <= 0)，默认 -4.8 dB 压制强重音沙哑气声，0.0 关闭。"""
        extra = getattr(config, "extra", None) or {}
        if "ja2zh_ref_hf_db" in extra:
            return _parse_float_setting(
                extra.get("ja2zh_ref_hf_db"), _DEFAULT_REF_HF_ATTENUATION_DB, low=-12.0, high=0.0
            )
        return _parse_float_setting(
            os.environ.get("NEO_TTS_JA2ZH_REF_HF_DB"),
            _DEFAULT_REF_HF_ATTENUATION_DB,
            low=-12.0,
            high=0.0,
        )

    @staticmethod
    def resolve_seed_purify_strength(config: Any) -> float:
        """两跳种子送入 CNHuBERT 重编码前的有声谐波去气声提纯强度 [0, 1]，默认 0.70。"""
        extra = getattr(config, "extra", None) or {}
        if "ja2zh_seed_purify_strength" in extra:
            return _parse_float_setting(
                extra.get("ja2zh_seed_purify_strength"), _DEFAULT_SEED_PURIFY_STRENGTH, low=0.0, high=1.0
            )
        return _parse_float_setting(
            os.environ.get("NEO_TTS_JA2ZH_SEED_PURIFY"),
            _DEFAULT_SEED_PURIFY_STRENGTH,
            low=0.0,
            high=1.0,
        )

    @staticmethod
    def _is_sampling_guard_enabled(config: Any) -> bool:
        extra = getattr(config, "extra", None) or {}
        if "ja2zh_cap_sampling" in extra:
            return _parse_bool_flag(extra.get("ja2zh_cap_sampling"), True)
        return _parse_bool_flag(os.environ.get("NEO_TTS_JA2ZH_CAP_SAMPLING"), True)

    @staticmethod
    def resolve_effective_sampling(config: Any) -> tuple[float, float]:
        """跨语种中文基础采样映射：0.80 以上采用平滑柔性压缩替代死封顶，既保默认 1.0->0.86 稳态又保留前端滑块响应。"""
        base_top_p = float(getattr(config, "top_p", 1.0))
        base_temp = float(getattr(config, "temperature", 1.0))
        if not Ja2ZhEnhancer._is_sampling_guard_enabled(config):
            return base_top_p, base_temp

        extra = getattr(config, "extra", None) or {}
        max_top_p = _parse_float_setting(
            extra.get("ja2zh_max_top_p", os.environ.get("NEO_TTS_JA2ZH_MAX_TOP_P")),
            _DEFAULT_JA2ZH_MAX_TOP_P,
            low=0.1,
            high=1.0,
        )
        eff_top_p = min(base_top_p, max_top_p)

        explicit_max_temp = extra.get("ja2zh_max_temperature", os.environ.get("NEO_TTS_JA2ZH_MAX_TEMPERATURE"))
        if explicit_max_temp is not None:
            cap_temp = _parse_float_setting(explicit_max_temp, 0.86, low=0.1, high=2.0)
            return eff_top_p, min(base_temp, cap_temp)

        if base_temp <= _DEFAULT_JA2ZH_SOFT_TEMP_KNEE:
            eff_temp = base_temp
        else:
            eff_temp = min(
                2.0,
                round(
                    _DEFAULT_JA2ZH_SOFT_TEMP_KNEE
                    + _DEFAULT_JA2ZH_SOFT_TEMP_SLOPE * (base_temp - _DEFAULT_JA2ZH_SOFT_TEMP_KNEE),
                    4,
                ),
            )
        return eff_top_p, eff_temp

    @staticmethod
    def resolve_sampling_guards(config: Any) -> tuple[float, float | None, float, float]:
        """返回 (min_p, eat_temperature_floor, eat_entropy_low, eat_entropy_high)。

        通过 min_p 切掉长尾沙哑废码，并仅在高熵失稳帧局部降温至 eat_floor，避免全局低温压扁角色声线。
        """
        extra = getattr(config, "extra", None) or {}
        guard_on = Ja2ZhEnhancer._is_sampling_guard_enabled(config)
        has_explicit_min_p = "ja2zh_min_p" in extra or os.environ.get("NEO_TTS_JA2ZH_MIN_P") is not None
        has_explicit_eat = "ja2zh_eat_floor" in extra or os.environ.get("NEO_TTS_JA2ZH_EAT_FLOOR") is not None
        if not guard_on and not has_explicit_min_p and not has_explicit_eat:
            return 0.0, None, _DEFAULT_JA2ZH_EAT_ENTROPY_LOW, _DEFAULT_JA2ZH_EAT_ENTROPY_HIGH

        min_p = _parse_float_setting(
            extra.get("ja2zh_min_p", os.environ.get("NEO_TTS_JA2ZH_MIN_P")),
            _DEFAULT_JA2ZH_MIN_P if guard_on else 0.0,
            low=0.0,
            high=0.5,
        )
        raw_eat = extra.get("ja2zh_eat_floor", os.environ.get("NEO_TTS_JA2ZH_EAT_FLOOR"))
        eat_val = _parse_float_setting(
            raw_eat,
            _DEFAULT_JA2ZH_EAT_FLOOR if guard_on else 0.0,
            low=0.0,
            high=1.5,
        )
        eat_floor = eat_val if eat_val > 0.0 else None
        h_low = _parse_float_setting(
            extra.get("ja2zh_eat_entropy_low"), _DEFAULT_JA2ZH_EAT_ENTROPY_LOW, low=0.1, high=5.0
        )
        h_high = _parse_float_setting(
            extra.get("ja2zh_eat_entropy_high"), _DEFAULT_JA2ZH_EAT_ENTROPY_HIGH, low=h_low + 0.1, high=6.0
        )
        return min_p, eat_floor, h_low, h_high

    @staticmethod
    def should_activate(
        *,
        is_v2pro: bool,
        ref_language: str | None,
        target_language: str | None,
        resolution: LanguageResolution | None,
        config: Any,
    ) -> bool:
        if not is_v2pro:
            return False
        if not Ja2ZhEnhancer.is_enabled(config):
            return False
        if (ref_language or "").strip().lower() != "ja":
            return False
        return is_target_chinese(target_language, resolution)

    def _anchors_config_path(self) -> Path:
        return resolve_pretrained_models_dir(self.resources_root) / "cross_lingual" / "anchors.json"

    def resolve_anchor(
        self,
        *,
        target_lang: str,
        hps: Any,
        sample_rate: int,
        device: str,
        preferred_slot: str | None = None,
        speaker_f0_hz: float | None = None,
    ) -> CrossLingualAnchor | None:
        """懒加载目标语种频谱锚点并缓存为 CPU FP32 clone。"""
        cfg_path = self._anchors_config_path()
        if not cfg_path.is_file():
            return None

        try:
            config_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to read cross-lingual anchors config %s: %s", cfg_path, exc)
            return None

        selected: tuple[str, Path] | None = None
        if preferred_slot:
            slots = (config_data.get(target_lang) or {}).get("slots") or {}
            entry = slots.get(preferred_slot) if isinstance(slots, dict) else None
            raw_path = entry.get("audio_path") if isinstance(entry, dict) else None
            if isinstance(raw_path, str) and raw_path:
                cand = Path(raw_path)
                resolved = cand if cand.is_absolute() else (cfg_path.parent / cand).resolve()
                if resolved.is_file():
                    selected = (preferred_slot, resolved)
        if selected is None:
            selected = select_anchor_entry(config_data, cfg_path.parent, target_lang, speaker_f0_hz=speaker_f0_hz)
        if selected is None:
            return None

        slot_name, wav_path = selected
        cache_key = (target_lang, f"{slot_name}:{wav_path}")
        if cache_key in self._anchor_cache:
            return self._anchor_cache[cache_key]

        import torch

        audio = None
        spec = None
        try:
            with torch.no_grad():
                audio, _ = load_reference_audio_once(str(wav_path), sample_rate, device)
                spec = compute_reference_spectrogram(audio, hps)
            with torch.inference_mode(False):
                spec_cpu = spec.detach().cpu().float().clone()
            anchor = CrossLingualAnchor(
                target_lang=target_lang,
                slot=slot_name,
                audio_path=str(wav_path),
                revision=_file_sha256_short(wav_path),
                spectrogram=spec_cpu,
            )
            self._anchor_cache[cache_key] = anchor
            return anchor
        finally:
            del audio, spec

    def get_or_build_two_hop_seed(
        self,
        *,
        cache_key: tuple[str, ...],
        anchor: CrossLingualAnchor,
        prior_anchor_weight: float = _DEFAULT_PRIOR_ANCHOR_WEIGHT,
        ref_hf_attenuation_db: float = _DEFAULT_REF_HF_ATTENUATION_DB,
        seed_purify_strength: float = _DEFAULT_SEED_PURIFY_STRENGTH,
        ref_phones: list[int],
        ref_bert: Any,
        ref_semantic: Any,
        spec_obj: Any,
        sv_obj: Any,
        semantic_runner: Any,
        acoustic_runner: Any,
        ssl_model: Any,
        vq_model: Any,
        tokenizer: Any,
        bert_model: Any,
        g2pw_factory: Any,
        model_version: str,
        sample_rate: int,
        device: str,
        dtype: Any,
        enable_static_kv: bool,
        enable_inference_mode: bool,
        enable_cuda_graph: bool,
        control: Any = None,
        observer: Any = None,
    ) -> TwoHopSeedArtifacts | None:
        """首次 ja->zh 推理时一次性生成并缓存谐波提纯版 R2b 中文种子（含 0.3s 尾静音重编码）。"""
        cached = self._seed_cache.get(cache_key)
        if cached is not None:
            return cached

        import torch
        import torchaudio
        from .types import RenderConfig

        seed_text = _DEFAULT_TWO_HOP_SEED_TEXT
        seed_text_out = run_text_frontend(
            seed_text,
            "zh",
            version=model_version,
            tokenizer=tokenizer,
            bert_model=bert_model,
            device=device,
            dtype=dtype,
            g2pw_factory=g2pw_factory,
            checkpoint_prefix="reference",
            control=control,
            observer=observer,
        )

        # 第 1 跳制种专门求稳求干净：压低 noise_scale=0.20 + min_p=0.18 + 更高实声先验权重
        seed_prior_w = max(float(prior_anchor_weight), 0.65) if float(prior_anchor_weight) > 0.0 else 0.0
        seed_config = RenderConfig(
            top_k=15,
            top_p=0.70,
            temperature=0.65,
            speed=1.0,
            noise_scale=0.20,
            margin_frame_count=0,
        )

        best_score = -1e9
        best_wav = None
        best_seed = None

        all_phones = torch.tensor([list(ref_phones) + list(seed_text_out.phones)], dtype=torch.long, device=device)
        all_bert = torch.cat(
            [ref_bert.to(device=device, dtype=dtype), seed_text_out.bert.to(device=device, dtype=dtype)],
            dim=1,
        ).unsqueeze(0)
        prompt = torch.as_tensor(ref_semantic, dtype=torch.long, device=device).view(1, -1)

        try:
            for cand_seed in _DEFAULT_TWO_HOP_SEEDS:
                check_cancelled(control, "reference.ja2zh_seed", observer)
                try:
                    sem_out = semantic_runner.run(
                        all_phones=all_phones,
                        prompt_semantic=prompt,
                        all_bert=all_bert,
                        top_k=seed_config.top_k,
                        top_p=seed_config.top_p,
                        temperature=seed_config.temperature,
                        min_p=0.18,
                        early_stop_num=300,
                        seed=cand_seed,
                        enable_static_kv=enable_static_kv,
                        enable_inference_mode=enable_inference_mode,
                        enable_cuda_graph=enable_cuda_graph,
                        control=control,
                        observer=observer,
                    )
                except TypeError:
                    sem_out = semantic_runner.run(
                        all_phones=all_phones,
                        prompt_semantic=prompt,
                        all_bert=all_bert,
                        top_k=seed_config.top_k,
                        top_p=seed_config.top_p,
                        temperature=seed_config.temperature,
                        early_stop_num=300,
                        seed=cand_seed,
                        enable_static_kv=enable_static_kv,
                        enable_inference_mode=enable_inference_mode,
                        enable_cuda_graph=enable_cuda_graph,
                        control=control,
                        observer=observer,
                    )
                ac_out = acoustic_runner.render_segment(
                    semantic_tokens=sem_out.tokens,
                    phones=seed_text_out.phones,
                    spec=spec_obj,
                    sv_emb=sv_obj,
                    enc_spec=anchor.spectrogram,
                    enc_spec_weight=seed_prior_w,
                    ref_hf_attenuation_db=ref_hf_attenuation_db,
                    config=RenderConfig(
                        top_k=15,
                        top_p=0.70,
                        temperature=0.65,
                        speed=1.0,
                        noise_scale=0.20,
                        margin_frame_count=0,
                        seed=cand_seed,
                    ),
                    device=device,
                    dtype=dtype,
                    enable_ge_cache=False,
                    enable_inference_mode=enable_inference_mode,
                    control=control,
                    observer=observer,
                )
                score = _score_seed_waveform(ac_out.core_audio, sample_rate, seed_text, sem_out.stop_reason)
                if score > best_score:
                    best_score = score
                    best_wav = ac_out.core_audio
                    best_seed = cand_seed
        finally:
            del all_phones, all_bert, prompt

        if best_wav is None or best_score <= -1e5:
            logger.warning("ja2zh two-hop seed search found no valid candidate; falling back to D1-only")
            return None

        # R2b 升级步骤：重采样至 16kHz -> 有声谐波谷底去气声提纯 -> 拼接 0.3s 尾静音 -> CNHuBERT+VQ 重编码
        wav_t = None
        wav_16k = None
        wav_16k_clean = None
        wav_16k_pad = None
        ssl = None
        try:
            with torch.no_grad():
                wav_t = torch.from_numpy(np.asarray(best_wav, dtype=np.float32)).to(device=device).unsqueeze(0)
                if sample_rate != 16000:
                    wav_16k = torchaudio.transforms.Resample(sample_rate, 16000).to(device)(wav_t).flatten()
                else:
                    wav_16k = wav_t.flatten()
                wav_16k_clean = purify_seed_waveform_16k_torch(wav_16k, sr=16000, strength=seed_purify_strength)
                tail_zeros = torch.zeros(int(16000 * 0.3), device=device, dtype=wav_16k_clean.dtype)
                wav_16k_pad = torch.cat([wav_16k_clean, tail_zeros])
                ssl_dtype = next(ssl_model.model.parameters()).dtype
                ssl = (
                    ssl_model.model(wav_16k_pad.to(dtype=ssl_dtype).unsqueeze(0))["last_hidden_state"]
                    .transpose(1, 2)
                    .to(dtype=dtype)
                )
                seed_codes = vq_model.extract_latent(ssl)[0, 0].detach().cpu().numpy().astype(np.int64).copy()
            with torch.inference_mode(False):
                seed_bert_cpu = seed_text_out.bert.detach().cpu().float().clone()
        finally:
            del wav_t, wav_16k, wav_16k_clean, wav_16k_pad, ssl

        entry = TwoHopSeedArtifacts(
            semantic=seed_codes,
            phones=tuple(seed_text_out.phones),
            bert=seed_bert_cpu,
            norm_text=str(seed_text_out.norm_text),
            seed_id=f"ja2zh_s{best_seed}",
            anchor_slot=anchor.slot,
            anchor_revision=anchor.revision,
        )
        if len(self._seed_cache) >= self._max_seed_cache_entries:
            self._seed_cache.pop(next(iter(self._seed_cache)))
        self._seed_cache[cache_key] = entry

        emit(
            observer,
            RuntimeDiagnostic(
                "ja2zh.seed.ready",
                RuntimePhase.REFERENCE,
                "reference.ja2zh_seed",
                {
                    "seed_id": entry.seed_id,
                    "anchor_slot": anchor.slot,
                    "score": f"{best_score:.3f}",
                    "tokens": str(len(seed_codes)),
                },
            ),
        )
        return entry


__all__ = [
    "CrossLingualAnchor",
    "Ja2ZhEnhancer",
    "TwoHopSeedArtifacts",
    "is_target_chinese",
    "purify_seed_waveform_16k_torch",
    "select_anchor_entry",
]
