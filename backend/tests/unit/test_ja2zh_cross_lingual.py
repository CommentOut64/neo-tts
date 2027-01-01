"""日文角色 -> 中文跨语种增强 (R2b 两跳种子 + D1 R/S 拆源先验) 契约单测。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
import torch.nn as nn

from GPT_SoVITS.module.models import SynthesizerTrn
from runtime.gsv.acoustic import AcousticRunner
from runtime.gsv.cross_lingual import (
    CrossLingualAnchor,
    Ja2ZhEnhancer,
    TwoHopSeedArtifacts,
    purify_seed_waveform_16k_torch,
    select_anchor_entry,
)
from runtime.gsv.language import LanguageResolution, LanguageSpan
from runtime.gsv.native import NativeInferenceBackend
from runtime.gsv.semantic import SemanticRunner
from runtime.gsv.types import RenderConfig, SegmentRequest


def test_compute_reference_ge_enc_refer_decouples_prior_while_keeping_flow_dec_ge_exact():
    """D1 核心数学契约：传入 enc_refer 时，ge 严格不变，ge_enc 使用 R(enc_refer) + S(sv_emb)。"""
    torch.manual_seed(7)
    model = SynthesizerTrn.__new__(SynthesizerTrn)
    nn.Module.__init__(model)
    model.version = "v2ProPlus"
    model.is_v2pro = True
    # 轻量确定性线性层模拟 ref_enc / sv_emb / prelu / ge_to512
    class _StubRefEnc(nn.Module):
        def __init__(self):
            super().__init__()
            self.proj = nn.Linear(8, 16)

        def forward(self, x, mask):
            # x: [B, 8, T] -> [B, 16, 1]
            return self.proj(x.mean(dim=-1)).unsqueeze(-1)

    model.ref_enc = _StubRefEnc()
    model.sv_emb = nn.Linear(12, 16)
    model.prelu = nn.PReLU(num_parameters=16)
    model.ge_to512 = nn.Linear(16, 8)
    model.eval()

    refer_jp = torch.randn(1, 8, 20)
    refer_zh = torch.randn(1, 8, 16) + 2.5
    sv_jp = torch.randn(1, 12)

    ge_base, ge_enc_base = model.compute_reference_ge([refer_jp], [sv_jp])
    ge_d1, ge_enc_d1 = model.compute_reference_ge([refer_jp], [sv_jp], enc_refer=[refer_zh])

    # 1. flow / dec 使用的 ge 必须与纯目标角色完全逐位一致（零稀释）
    assert torch.equal(ge_d1, ge_base)

    # 2. enc_p 使用的 ge_enc 在 w=1.0 时必须精确等于 ge_to512(PReLU(R(refer_zh) + S(sv_jp)))
    with torch.no_grad():
        r_jp = model.ref_enc(refer_jp[:, :704], torch.ones(1, 1, refer_jp.size(2)))
        r_zh = model.ref_enc(refer_zh[:, :704], torch.ones(1, 1, refer_zh.size(2)))
        s_jp = model.sv_emb(sv_jp).unsqueeze(-1)
        expected_prior = model.prelu(r_zh + s_jp)
        expected_ge_enc = model.ge_to512(expected_prior.transpose(2, 1)).transpose(2, 1)

        expected_prior_half = model.prelu(0.5 * r_jp + 0.5 * r_zh + s_jp)
        expected_ge_enc_half = model.ge_to512(expected_prior_half.transpose(2, 1)).transpose(2, 1)

    assert torch.allclose(ge_enc_d1, expected_ge_enc, atol=1e-6)
    assert not torch.allclose(ge_enc_d1, ge_enc_base, atol=1e-3)

    # 3. w=0.5 混合权重必须精确等于 0.5*R_JP + 0.5*R_ZH，且 flow/dec 的 ge 仍零稀释
    ge_half, ge_enc_half = model.compute_reference_ge([refer_jp], [sv_jp], enc_refer=[refer_zh], enc_refer_weight=0.5)
    assert torch.equal(ge_half, ge_base)
    assert torch.allclose(ge_enc_half, expected_ge_enc_half, atol=1e-6)

    # 4. w=0.0 且 ref_hf_attenuation_db=0.0 必须精确退化回原版
    ge_zero, ge_enc_zero = model.compute_reference_ge([refer_jp], [sv_jp], enc_refer=[refer_zh], enc_refer_weight=0.0)
    assert torch.equal(ge_zero, ge_base)
    assert torch.equal(ge_enc_zero, ge_enc_base)

    # 5. ref_hf_attenuation_db < 0 仅对目标角色 refer 高频段做平滑搁架衰减，不动 sv_emb，=0.0 时逐位退化回原版
    pos_refer_jp = torch.ones(1, 8, 20) * 2.0
    ge_pos_base, _ = model.compute_reference_ge([pos_refer_jp], [sv_jp])
    ge_pos_hf0, _ = model.compute_reference_ge([pos_refer_jp], [sv_jp], ref_hf_attenuation_db=0.0)
    ge_pos_hfm5, ge_enc_hfm5 = model.compute_reference_ge(
        [pos_refer_jp], [sv_jp], enc_refer=[refer_zh], enc_refer_weight=0.5, ref_hf_attenuation_db=-5.0
    )
    assert torch.equal(ge_pos_hf0, ge_pos_base)
    assert not torch.allclose(ge_pos_hfm5, ge_pos_base, atol=1e-4)
    assert torch.isfinite(ge_pos_hfm5).all() and torch.isfinite(ge_enc_hfm5).all()


def test_ja2zh_effective_sampling_cap_and_prior_weight_config(monkeypatch):
    """验证柔性温度压缩 (1.0->0.86, 1.2->0.92)、min_p/EAT 守护及显式上限/关闭覆写。"""
    monkeypatch.delenv("NEO_TTS_JA2ZH_CAP_SAMPLING", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_ANCHOR_WEIGHT", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_MAX_TEMPERATURE", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_MAX_TOP_P", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_MIN_P", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_EAT_FLOOR", raising=False)
    monkeypatch.delenv("NEO_TTS_JA2ZH_REF_HF_DB", raising=False)

    # 默认配置下，temp=1.0 柔性映射为 0.86，temp=1.2 仍单调响应至 0.92（不死锁滑块）
    assert Ja2ZhEnhancer.resolve_effective_sampling(RenderConfig(top_p=1.0, temperature=1.0)) == (0.90, 0.86)
    assert Ja2ZhEnhancer.resolve_effective_sampling(RenderConfig(top_p=1.0, temperature=1.2)) == (0.90, 0.92)
    # 用户已设 <= 0.80 时绝不抬高或改写
    assert Ja2ZhEnhancer.resolve_effective_sampling(RenderConfig(top_p=0.70, temperature=0.60)) == (0.70, 0.60)
    # 显式传入 ja2zh_max_temperature 时严格尊重硬上限
    assert Ja2ZhEnhancer.resolve_effective_sampling(
        RenderConfig(top_p=1.0, temperature=1.0, extra={"ja2zh_max_temperature": 0.78})
    ) == (0.90, 0.78)
    # 显式关闭采样守护时完全保留用户原值且关闭 min_p/EAT
    off_cfg = RenderConfig(top_p=1.0, temperature=1.0, extra={"ja2zh_cap_sampling": False})
    assert Ja2ZhEnhancer.resolve_effective_sampling(off_cfg) == (1.0, 1.0)
    assert Ja2ZhEnhancer.resolve_sampling_guards(off_cfg)[:2] == (0.0, None)

    # 默认开启 min_p=0.16, eat_floor=0.60, ref_hf_db=-4.8, prior_weight=0.5
    assert Ja2ZhEnhancer.resolve_sampling_guards(RenderConfig())[:2] == (0.16, 0.60)
    assert Ja2ZhEnhancer.resolve_ref_hf_attenuation_db(RenderConfig()) == -4.8
    assert Ja2ZhEnhancer.resolve_prior_mix_weight(RenderConfig()) == 0.5
    assert Ja2ZhEnhancer.resolve_prior_mix_weight(RenderConfig(extra={"ja2zh_prior_anchor_weight": 0.35})) == 0.35
    assert Ja2ZhEnhancer.resolve_prior_mix_weight(RenderConfig(extra={"ja2zh_prior_anchor_weight": 1.8})) == 1.0


def test_semantic_eat_and_min_p_suppress_high_entropy_tail_and_preserve_fp16_safety():
    """验证 SemanticRunner._sample_from_logits 在 FP16 输入下安全截断长尾沙哑候选并对高熵帧局部降温。"""
    runner = SemanticRunner(t2s_model=SimpleNamespace(vocab_size=32, EOS=31))
    # 构造 1 个主峰 (idx=0, logit=3.0) + 1 个次优角色候选 (idx=1, logit=2.2) + 30 个长尾杂讯候选 (logit=0.0)
    logits = torch.zeros((1, 32), dtype=torch.float16)
    logits[0, 0] = 3.0
    logits[0, 1] = 2.2

    gen = torch.Generator(device="cpu").manual_seed(42)
    draws = [
        int(
            runner._sample_from_logits(
                logits,
                top_k=15,
                top_p=0.95,
                temperature=1.0,
                repetition_penalty=1.0,
                min_p=0.20,
                eat_temperature_floor=0.60,
                generator=gen,
            ).item()
        )
        for _ in range(80)
    ]
    # exp(0 - 3.0) = 0.0498 < min_p=0.20，30 个长尾候选必须被 100% 剔除，同时 idx=0 和 idx=1 均可被正常采样
    assert set(draws).issubset({0, 1})
    assert 0 in draws and 1 in draws


def test_purify_seed_waveform_16k_suppresses_voiced_interharmonic_noise_and_keeps_consonants():
    """验证 16kHz 种子波形谐波提纯：显著降低有声段 2~8kHz 谐波谷底噪声，但保持清辅音段高频能量。"""
    sr = 16000
    t = torch.arange(0, sr, dtype=torch.float32) / sr  # 1.0s
    # 前 0.7s 为 380Hz 谐波有声元音 + 高频气声白噪；后 0.3s 为模拟清擦音 s/sh (4.5~7.5kHz 高频簇)
    harmonic = sum((0.45 / k) * torch.sin(2.0 * torch.pi * 380.0 * k * t) for k in range(1, 10))
    torch.manual_seed(19)
    noise = 0.08 * torch.randn_like(t)
    voiced_seg = harmonic[: int(0.7 * sr)] + noise[: int(0.7 * sr)]
    sibilant_seg = 0.25 * torch.sin(2.0 * torch.pi * 5600.0 * t[int(0.7 * sr) :]) + 0.15 * torch.sin(
        2.0 * torch.pi * 6400.0 * t[int(0.7 * sr) :]
    )
    raw = torch.cat([voiced_seg, sibilant_seg])

    cleaned = purify_seed_waveform_16k_torch(raw, sr=sr, strength=0.75)
    assert cleaned.shape == raw.shape
    assert torch.isfinite(cleaned).all()

    # 有声段与纯谐波真值的误差必须显著下降（气声杂讯被抑制）
    err_before = float(torch.mean((raw[: int(0.7 * sr)] - harmonic[: int(0.7 * sr)]) ** 2).item())
    err_after = float(torch.mean((cleaned[: int(0.7 * sr)] - harmonic[: int(0.7 * sr)]) ** 2).item())
    assert err_after < err_before * 0.75

    # 清擦音段 (后 0.25s 避开交界窗) 能量保留率 > 92%，不被误伤削糊
    sib_rms_before = float(torch.sqrt(torch.mean(raw[int(0.75 * sr) :] ** 2)).item())
    sib_rms_after = float(torch.sqrt(torch.mean(cleaned[int(0.75 * sr) :] ** 2)).item())
    assert sib_rms_after > sib_rms_before * 0.92


def test_anchor_selection_handles_empty_pitch_slots_and_fallback(tmp_path):
    """验证其他音域槽位留空 (null) 时自动回退到已填充槽位，全空时优雅返回 None。"""
    anchors_dir = tmp_path / "anchors"
    anchors_dir.mkdir()
    female_mid_wav = anchors_dir / "zh_female_mid.wav"
    female_mid_wav.write_bytes(b"RIFF-stub")

    cfg = {
        "zh": {
            "default_slot": "female_mid",
            "slots": {
                "male_low": {"f0_range_hz": [75, 145], "audio_path": None},
                "male_mid": {"f0_range_hz": [145, 200], "audio_path": None},
                "female_mid": {"f0_range_hz": [200, 310], "audio_path": "anchors/zh_female_mid.wav"},
                "female_high": {"f0_range_hz": [310, 650], "audio_path": None},
            },
        }
    }

    # 无 F0 时走 default_slot
    res_default = select_anchor_entry(cfg, tmp_path, "zh")
    assert res_default == ("female_mid", female_mid_wav.resolve())

    # 传入高音 F0 (400Hz) 但 female_high 留空时，自动回退到最近非空槽位 female_mid
    res_high = select_anchor_entry(cfg, tmp_path, "zh", speaker_f0_hz=400.0)
    assert res_high == ("female_mid", female_mid_wav.resolve())

    # 补充 female_high 后精确命中 female_high
    female_high_wav = anchors_dir / "zh_female_high.wav"
    female_high_wav.write_bytes(b"RIFF-stub-high")
    cfg["zh"]["slots"]["female_high"]["audio_path"] = "anchors/zh_female_high.wav"
    res_high_exact = select_anchor_entry(cfg, tmp_path, "zh", speaker_f0_hz=400.0)
    assert res_high_exact == ("female_high", female_high_wav.resolve())

    # 全部留空时安全返回 None
    empty_cfg = {"zh": {"default_slot": "female_mid", "slots": {"female_mid": {"audio_path": None}}}}
    assert select_anchor_entry(empty_cfg, tmp_path, "zh") is None


def test_repo_bundled_anchors_json_has_female_mid_and_empty_other_slots():
    """验收仓库内预置的 pretrained_models/cross_lingual/anchors.json 符合留空约定。"""
    repo_root = Path(__file__).resolve().parents[3]
    cfg_path = repo_root / "pretrained_models" / "cross_lingual" / "anchors.json"
    assert cfg_path.is_file()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    slots = data["zh"]["slots"]
    assert slots["male_low"]["audio_path"] is None
    assert slots["male_mid"]["audio_path"] is None
    assert slots["female_high"]["audio_path"] is None
    assert isinstance(slots["female_mid"]["audio_path"], str)
    resolved = select_anchor_entry(data, cfg_path.parent, "zh")
    assert resolved is not None
    assert resolved[0] == "female_mid"
    assert resolved[1].is_file()


@pytest.mark.parametrize(
    ("is_v2pro", "ref_lang", "target_lang", "resolution", "extra", "expected"),
    [
        (True, "ja", "zh", LanguageResolution("zh", (LanguageSpan("你好", "zh"),)), {}, True),
        (True, "ja", "auto", LanguageResolution("zh", (LanguageSpan("你好", "zh"),)), {}, True),
        (
            True,
            "ja",
            "auto",
            LanguageResolution("mixed", (LanguageSpan("吃", "zh"), LanguageSpan("KFC", "en"))),
            {},
            True,
        ),
        (
            True,
            "ja",
            "auto",
            LanguageResolution("mixed", (LanguageSpan("你好", "zh"), LanguageSpan("こんにちは", "ja"))),
            {},
            False,
        ),
        (True, "ja", "ja", LanguageResolution("ja", (LanguageSpan("こんにちは", "ja"),)), {}, False),
        (True, "zh", "zh", LanguageResolution("zh", (LanguageSpan("你好", "zh"),)), {}, False),
        (True, "en", "zh", LanguageResolution("zh", (LanguageSpan("你好", "zh"),)), {}, False),
        (False, "ja", "zh", LanguageResolution("zh", (LanguageSpan("你好", "zh"),)), {}, False),
        (
            True,
            "ja",
            "zh",
            LanguageResolution("zh", (LanguageSpan("你好", "zh"),)),
            {"enable_ja2zh_enhance": False},
            False,
        ),
    ],
)
def test_ja2zh_activation_gate(is_v2pro, ref_lang, target_lang, resolution, extra, expected, monkeypatch):
    monkeypatch.delenv("NEO_TTS_JA2ZH_ENHANCE", raising=False)
    assert (
        Ja2ZhEnhancer.should_activate(
            is_v2pro=is_v2pro,
            ref_language=ref_lang,
            target_language=target_lang,
            resolution=resolution,
            config=RenderConfig(extra=extra),
        )
        is expected
    )


def test_acoustic_runner_forwards_d1_precomputed_ge_to_segment_and_boundary():
    """验证 AcousticRunner 在主片段和分段边界重渲染中都严格透传 D1 拆源后的 precomputed_ge_enc。"""
    recorded = {"ge_calls": [], "boundary_kwargs": None}

    class StubVQ:
        def compute_reference_ge(self, refer, sv_emb=None, *, enc_refer=None):
            recorded["ge_calls"].append(enc_refer is not None)
            ge = torch.full((1, 4, 1), 1.0)
            ge_enc = torch.full((1, 2, 1), 9.0 if enc_refer is not None else 2.0)
            return ge, ge_enc

        def decode_with_trace(self, semantic, phones, refers, **kwargs):
            recorded["segment_ge"] = kwargs.get("precomputed_ge")
            recorded["segment_ge_enc"] = kwargs.get("precomputed_ge_enc")
            return torch.zeros(1, 1, 6400), {}, torch.zeros(1, 4, 10)

        def decode_boundary_prefix(self, semantic, phones, refers, **kwargs):
            recorded["boundary_kwargs"] = kwargs
            return torch.zeros(1, 1, 3840), 6, {"window_mode": "prefix"}

    runner = AcousticRunner(vq_model=StubVQ(), hps=SimpleNamespace(data=SimpleNamespace(hop_length=640)))
    spec_jp = torch.ones(1, 8, 10)
    sv_jp = torch.ones(1, 12)
    spec_zh = torch.full((1, 8, 10), 2.0)

    runner.render_segment(
        semantic_tokens=(1, 2, 3),
        phones=(4, 5),
        spec=spec_jp,
        sv_emb=sv_jp,
        enc_spec=spec_zh,
        config=RenderConfig(margin_frame_count=0),
        device="cpu",
        dtype=torch.float32,
        ge_cache_key=("rev", "slot_zh"),
        enable_ge_cache=True,
    )
    assert torch.allclose(recorded["segment_ge"], torch.full((1, 4, 1), 1.0))
    assert torch.allclose(recorded["segment_ge_enc"], torch.full((1, 2, 1), 9.0))

    # 边界重渲染命中同一 ge_cache_key，且将 precomputed_ge_enc=9.0 透传进 decode_boundary_prefix
    left = SimpleNamespace(
        right_margin_audio=np.zeros(16, dtype=np.float32),
        edit_context={"right_margin_frames": [[0.1, 0.2, 0.3, 0.4, 0.5, 0.6]]},
        trace={},
    )
    right = SimpleNamespace(
        left_margin_audio=np.zeros(16, dtype=np.float32),
        semantic=(1, 2, 3),
        phones=(4, 5),
    )
    runner.render_boundary(
        request=SimpleNamespace(strategy="latent_overlap", effective_strategy="latent_overlap"),
        left=left,
        right=right,
        spec=spec_jp,
        sv_emb=sv_jp,
        enc_spec=spec_zh,
        ge_cache_key=("rev", "slot_zh"),
        enable_ge_cache=True,
        config=RenderConfig(),
        device="cpu",
        dtype=torch.float32,
    )
    assert recorded["ge_calls"] == [True]  # 边界复用了缓存，未重复计算
    assert torch.allclose(recorded["boundary_kwargs"]["precomputed_ge"], torch.full((1, 4, 1), 1.0))
    assert torch.allclose(recorded["boundary_kwargs"]["precomputed_ge_enc"], torch.full((1, 2, 1), 9.0))


def test_native_backend_orchestrates_r2b_seed_d1_and_boundary_consistency(tmp_path, monkeypatch):
    """验证 NativeInferenceBackend 端到端串联：R2b 种子替换 S1 Prompt、缓存命中、边界透传 D1 且 move_to 清缓存。"""
    vq_stub = SimpleNamespace(is_v2pro=True, to=lambda **kw: vq_stub)
    t2s_stub = SimpleNamespace(to=lambda **kw: t2s_stub)
    hps = SimpleNamespace(
        data=SimpleNamespace(sampling_rate=32000, hop_length=640),
        model=SimpleNamespace(version="v2ProPlus"),
    )
    backend = NativeInferenceBackend(
        t2s_model=t2s_stub,
        vq_model=vq_stub,
        hps=hps,
        device="cpu",
        dtype=torch.float32,
        resources_root=str(tmp_path),
    )
    backend._frontends_ready = True
    backend.ssl_model = SimpleNamespace(to=lambda **kw: None)
    backend.tokenizer = object()
    backend.bert_model = SimpleNamespace(to=lambda **kw: None)
    backend.sv_model = SimpleNamespace(embedding_model=SimpleNamespace(to=lambda **kw: None), is_half=False)

    anchor = CrossLingualAnchor(
        target_lang="zh",
        slot="female_mid",
        audio_path=str(tmp_path / "zh.wav"),
        revision="anchor-rev-1",
        spectrogram=torch.full((1, 8, 12), 3.0),
    )
    seed_artifact = TwoHopSeedArtifacts(
        semantic=np.asarray([91, 92, 93], dtype=np.int64),
        phones=(701, 702),
        bert=torch.full((1024, 2), 0.5),
        norm_text="种子句。",
        seed_id="ja2zh_s303",
        anchor_slot="female_mid",
        anchor_revision="anchor-rev-1",
    )

    seed_build_calls = []

    monkeypatch.setattr(backend._ja2zh_enhancer, "resolve_anchor", lambda **kw: anchor)

    def _fake_get_or_build(**kw):
        key = kw["cache_key"]
        if key not in backend._ja2zh_enhancer._seed_cache:
            seed_build_calls.append(key)
            backend._ja2zh_enhancer._seed_cache[key] = seed_artifact
        return backend._ja2zh_enhancer._seed_cache[key]

    monkeypatch.setattr(backend._ja2zh_enhancer, "get_or_build_two_hop_seed", _fake_get_or_build)

    seen_s1_prompts = []
    seen_s1_sampling = []
    seen_s1_guards = []
    seen_s2_enc_specs = []
    seen_s2_weights = []
    seen_s2_hf_dbs = []
    seen_boundary_enc_specs = []
    seen_boundary_weights = []
    seen_boundary_hf_dbs = []

    def _fake_sem_run(**kw):
        seen_s1_prompts.append((kw["all_phones"].tolist(), kw["prompt_semantic"].tolist()))
        seen_s1_sampling.append((kw["top_p"], kw["temperature"]))
        seen_s1_guards.append((kw.get("min_p"), kw.get("eat_temperature_floor")))
        return SimpleNamespace(
            tokens=(10, 11, 12),
            stop_reason="eos",
            eos_trigger="sample",
            argmax_eos_steps=0,
            mode="static_kv",
            timings={},
        )

    def _fake_ac_render(**kw):
        seen_s2_enc_specs.append(kw.get("enc_spec"))
        seen_s2_weights.append(kw.get("enc_spec_weight"))
        seen_s2_hf_dbs.append(kw.get("ref_hf_attenuation_db"))
        return SimpleNamespace(
            core_audio=np.ones(3200, dtype=np.float32),
            left_margin_audio=np.zeros(0, dtype=np.float32),
            right_margin_audio=np.zeros(0, dtype=np.float32),
            decoder_frame_count=5,
            edit_context={"right_margin_frames": [[0.1]]},
            trace={},
            timings={},
        )

    def _fake_ac_boundary(**kw):
        seen_boundary_enc_specs.append(kw.get("enc_spec"))
        seen_boundary_weights.append(kw.get("enc_spec_weight"))
        seen_boundary_hf_dbs.append(kw.get("ref_hf_attenuation_db"))
        return SimpleNamespace(
            boundary_audio=np.ones(640, dtype=np.float32),
            boundary_strategy="latent_overlap",
            trace={},
            timings={},
        )

    monkeypatch.setattr(backend._semantic_runner, "run", _fake_sem_run)
    monkeypatch.setattr(backend._acoustic_runner, "render_segment", _fake_ac_render)
    monkeypatch.setattr(backend._acoustic_runner, "render_boundary", _fake_ac_boundary)

    precomputed_zh = SimpleNamespace(
        phones=(801, 802),
        bert=torch.ones((1024, 2)),
        norm_text="你好。",
        resolution=LanguageResolution("zh", (LanguageSpan("你好。", "zh"),)),
        timings={},
    )
    features_ja = {
        "phones": (501, 502),
        "bert": torch.zeros((1024, 2)),
        "semantic": np.asarray([11, 12], dtype=np.int64),
        "spectrogram": torch.ones((1, 8, 10)),
        "speaker": torch.ones((1, 12)),
        "reference_language": "ja",
        "audio_revision": "jp-voice-rev-1",
    }

    req1 = SegmentRequest("seg-1", "你好。", "zh", precomputed_text=precomputed_zh)
    req2 = SegmentRequest("seg-2", "你好。", "zh", precomputed_text=precomputed_zh)
    out1 = backend.render_segment(req1, features_ja, RenderConfig())
    out2 = backend.render_segment(req2, features_ja, RenderConfig())

    # S1 收到的是两跳中文种子 phones=[701, 702] + target=[801, 802] 与 seed semantic=[91, 92, 93]，而不是原日语 [501, 502] / [11, 12]
    assert seen_s1_prompts[0] == ([[701, 702, 801, 802]], [[91, 92, 93]])
    assert seen_s1_sampling[0] == (0.90, 0.86)  # 默认 RenderConfig(top_p=1.0, temperature=1.0) 柔性映射至 0.86
    assert seen_s1_guards[0] == (0.16, 0.60)  # min_p + EAT 高熵局部降温守护激活
    assert len(seed_build_calls) == 1  # 第二段直接命中两跳种子缓存
    assert out1.trace["cross_lingual_mode"] == "ja2zh_r2b_d1"
    assert out1.trace["cross_lingual_anchor_slot"] == "female_mid"
    assert out1.trace["cross_lingual_anchor_weight"] == 0.5
    assert out1.trace["cross_lingual_ref_hf_db"] == -4.8
    assert out1.trace["cross_lingual_min_p"] == 0.16
    assert out1.trace["cross_lingual_eat_floor"] == 0.60
    assert out2.trace["cross_lingual_seed_id"] == "ja2zh_s303"
    assert seen_s2_enc_specs[0] is anchor.spectrogram
    assert seen_s2_weights[0] == 0.5
    assert seen_s2_hf_dbs[0] == -4.8

    # 边界重渲染应自动承接 trace 中的 ja2zh_r2b_d1 并传入同一 anchor.spectrogram、weight=0.5 与 ref_hf_db=-4.8
    backend.render_boundary(
        SimpleNamespace(strategy="latent_overlap", effective_strategy="latent_overlap"),
        SimpleNamespace(trace=out1.trace),
        SimpleNamespace(trace=out2.trace),
        features_ja,
        RenderConfig(),
    )
    assert seen_boundary_enc_specs == [anchor.spectrogram]
    assert seen_boundary_weights == [0.5]
    assert seen_boundary_hf_dbs == [-4.8]

    # move_to 必须清空增强器缓存
    backend.move_to("cpu", torch.float32)
    assert len(backend._ja2zh_enhancer._seed_cache) == 0
