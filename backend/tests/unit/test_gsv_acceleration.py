"""S4-B 推理加速与四维对照单测：Static KV BHSD、掩码 repetition_penalty、SV FP32 保护、remove_weight_norm、ge 缓存、受控半精度/TF32 与 CUDA Graph。"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import torch
import torch.nn as nn
from torch.nn.utils import weight_norm

from GPT_SoVITS.AR.models.t2s_model import Text2SemanticDecoder
from runtime.gsv.acoustic import AcousticRunner
from runtime.gsv.loader import remove_sovits_weight_norm_explicit, resolve_torch_dtype
from runtime.gsv.semantic import SemanticRunner, apply_repetition_penalty_masked
from runtime.gsv.types import RenderConfig


def _tiny_t2s_config() -> dict:
    return {
        "model": {
            "hidden_dim": 32,
            "embedding_dim": 32,
            "head": 4,
            "n_layer": 2,
            "vocab_size": 33,
            "phoneme_vocab_size": 64,
            "dropout": 0.0,
            "EOS": 32,
        }
    }


def test_static_kv_bhsd_matches_dynamic_kv_under_fixed_seed():
    torch.manual_seed(123)
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).eval()
    runner = SemanticRunner(model, max_steps=16)

    phones = torch.tensor([[1, 2, 3, 4, 5]], dtype=torch.long)
    prompt = torch.tensor([[7, 8, 9]], dtype=torch.long)
    bert = torch.randn((1, 1024, 5), dtype=torch.float32)

    out_dyn = runner.run(
        all_phones=phones,
        prompt_semantic=prompt,
        all_bert=bert,
        top_k=5,
        temperature=0.8,
        seed=2026,
        enable_static_kv=False,
        enable_inference_mode=False,
    )
    out_static = runner.run(
        all_phones=phones,
        prompt_semantic=prompt,
        all_bert=bert,
        top_k=5,
        temperature=0.8,
        seed=2026,
        enable_static_kv=True,
        enable_inference_mode=True,
    )

    assert out_dyn.mode == "dynamic_kv"
    assert out_static.mode == "static_kv"
    assert out_static.tokens == out_dyn.tokens
    assert out_static.stop_reason == out_dyn.stop_reason


def test_masked_repetition_penalty_matches_gather_scatter_reference():
    torch.manual_seed(0)
    logits = torch.randn((2, 64), dtype=torch.float32)
    prev = torch.tensor([[1, 3, 3, 10, 1], [5, 5, 20, 63, 0]], dtype=torch.long)
    rp = 1.35

    # 原版 gather/scatter_ 语义（重复下标仅惩罚一次，因为 gather 取原值再 scatter_ 回去）
    ref = logits.clone()
    score = torch.gather(ref, 1, prev)
    score = torch.where(score < 0, score * rp, score / rp)
    ref.scatter_(1, prev, score)

    # 掩码版
    mask = torch.zeros((2, 64), dtype=torch.bool)
    mask.scatter_(1, prev, True)
    masked = apply_repetition_penalty_masked(logits, mask, rp)

    assert torch.allclose(masked, ref, atol=1e-6)


def test_sv_kaldi_fbank_always_receives_fp32_even_when_is_half_true(monkeypatch):
    import GPT_SoVITS.sv as sv_mod

    observed_dtypes = []

    def fake_fbank(wav_in, **kwargs):
        observed_dtypes.append(wav_in.dtype)
        return torch.zeros((10, 80), dtype=wav_in.dtype)

    monkeypatch.setattr(sv_mod, "torch", torch)
    monkeypatch.setattr(sv_mod.Kaldi, "fbank", fake_fbank, raising=False)

    fake_sv = sv_mod.SV.__new__(sv_mod.SV)
    fake_sv.is_half = True

    class DummyEmbed(nn.Module):
        def __init__(self):
            super().__init__()
            self.w = nn.Parameter(torch.zeros(1, dtype=torch.float32))

        def forward3(self, feat):
            return feat.mean(dim=1)

    fake_sv.embedding_model = DummyEmbed()
    wav_fp16 = torch.randn((1, 1600), dtype=torch.float16)
    out = fake_sv.compute_embedding3(wav_fp16)
    assert observed_dtypes == [torch.float32]
    assert out.dtype == torch.float32


def test_remove_sovits_weight_norm_explicit_preserves_numerical_output():
    class TinyDec(nn.Module):
        def __init__(self):
            super().__init__()
            self.conv1 = weight_norm(nn.Conv1d(4, 4, 3, padding=1))
            self.plain = nn.Conv1d(4, 4, 1)

        def forward(self, x):
            return self.plain(self.conv1(x))

    class TinyFlowLayer(nn.Module):
        def __init__(self):
            super().__init__()
            self.enc = weight_norm(nn.Conv1d(4, 4, 3, padding=1))

    class TinyVQ(nn.Module):
        def __init__(self):
            super().__init__()
            self.dec = TinyDec()
            self.flow = SimpleNamespace(flows=nn.ModuleList([TinyFlowLayer()]))
            self.enc_p = SimpleNamespace(mrte=weight_norm(nn.Conv1d(4, 4, 1)))

    vq = TinyVQ().eval()
    x = torch.randn(1, 4, 16)
    with torch.no_grad():
        y_before = vq.dec(x)

    removed = remove_sovits_weight_norm_explicit(vq)
    assert removed == 3
    assert not hasattr(vq.dec.conv1, "weight_g")

    # 二次调用安全幂等
    assert remove_sovits_weight_norm_explicit(vq) == 0

    with torch.no_grad():
        y_after = vq.dec(x)
    assert torch.allclose(y_before, y_after, atol=1e-6)


def test_acoustic_runner_ge_cache_stores_isolated_cpu_fp32_clones():
    calls = {"ge": 0}

    class FakeVQ:
        def compute_reference_ge(self, refer, sv_emb=None):
            calls["ge"] += 1
            ge = torch.ones((1, 8, 1), dtype=torch.float32) * 2.0
            return ge, ge * 3.0

        def decode_with_trace(self, codes, text, refer, **kwargs):
            assert kwargs.get("precomputed_ge") is not None
            audio = torch.ones((1, 1, 64), dtype=torch.float32) * 0.2
            frames = torch.zeros((1, 4, 16), dtype=torch.float32)
            return audio, {"ok": True}, frames

    runner = AcousticRunner(FakeVQ(), SimpleNamespace(data=SimpleNamespace(hop_length=4)))
    spec = torch.randn((1, 16, 8))
    sv = torch.randn((1, 8))
    key = ("sovits-rev1", "sv-rev1", "audio-sha1")

    runner.render_segment(
        semantic_tokens=(1, 2, 3), phones=(4, 5), spec=spec, sv_emb=sv,
        config=RenderConfig(margin_frame_count=2), device="cpu", dtype=torch.float32,
        ge_cache_key=key, enable_ge_cache=True, enable_inference_mode=True,
    )
    runner.render_segment(
        semantic_tokens=(1, 2, 3), phones=(4, 5), spec=spec, sv_emb=sv,
        config=RenderConfig(margin_frame_count=2), device="cpu", dtype=torch.float32,
        ge_cache_key=key, enable_ge_cache=True, enable_inference_mode=True,
    )
    assert calls["ge"] == 1
    cached_ge, cached_ge_enc = runner._ge_cache[key]
    assert cached_ge.device.type == "cpu" and cached_ge.dtype == torch.float32
    assert not cached_ge.is_inference()
    assert not cached_ge_enc.is_inference()


def test_resolve_torch_dtype_enforces_cpu_fp32_and_gpu_blocklist(monkeypatch):
    assert resolve_torch_dtype("cpu", "auto") == torch.float32
    assert resolve_torch_dtype("cpu", "float16") == torch.float32

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda idx=0: (7, 5))
    monkeypatch.setattr(torch.cuda, "get_device_name", lambda idx=0: "NVIDIA GeForce GTX 1660 Ti")
    assert resolve_torch_dtype("cuda", "auto") == torch.float32

    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda idx=0: (8, 9))
    monkeypatch.setattr(torch.cuda, "get_device_name", lambda idx=0: "NVIDIA GeForce RTX 4060 Laptop GPU")
    assert resolve_torch_dtype("cuda", "auto") == torch.float16
    assert resolve_torch_dtype("cuda", "float32") == torch.float32


@pytest.mark.cuda
def test_cuda_graph_decode_matches_static_kv_and_recovers_on_error(monkeypatch):
    if not torch.cuda.is_available():
        pytest.skip("CUDA unavailable")

    torch.manual_seed(99)
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).to(device="cuda", dtype=torch.float16).eval()
    runner = SemanticRunner(model, max_steps=16)

    phones = torch.tensor([[1, 2, 3, 4, 5]], dtype=torch.long, device="cuda")
    prompt = torch.tensor([[7, 8, 9]], dtype=torch.long, device="cuda")
    bert = torch.randn((1, 1024, 5), dtype=torch.float16, device="cuda")

    out_static = runner.run(
        all_phones=phones, prompt_semantic=prompt, all_bert=bert,
        top_k=5, temperature=0.8, seed=777, enable_static_kv=True, enable_cuda_graph=False,
    )
    out_graph = runner.run(
        all_phones=phones, prompt_semantic=prompt, all_bert=bert,
        top_k=5, temperature=0.8, seed=777, enable_static_kv=True, enable_cuda_graph=True,
    )
    assert out_graph.mode.startswith("cuda_graph_")
    assert out_graph.tokens == out_static.tokens

    # 验证生命周期销毁清空图缓存
    assert len(runner._cuda_graph_buckets) == 1
    runner.reset_cuda_graphs()
    assert len(runner._cuda_graph_buckets) == 0

    # 验证图捕获异常时自动无感降级回 static_kv
    monkeypatch.setattr(runner, "_run_cuda_graph", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("simulated graph capture OOM")))
    out_fallback = runner.run(
        all_phones=phones, prompt_semantic=prompt, all_bert=bert,
        top_k=5, temperature=0.8, seed=777, enable_static_kv=True, enable_cuda_graph=True,
    )
    assert out_fallback.mode == "static_kv"
    assert out_fallback.tokens == out_static.tokens


def test_tf32_setting_flows_from_settings_to_model_cache_and_runtime_config(tmp_path, monkeypatch):
    from backend.app.core.settings import AppSettings
    from backend.app.inference.model_cache import PyTorchModelCache, build_model_cache_from_settings

    settings = AppSettings(
        project_root=tmp_path,
        voices_config_path=tmp_path / "voices.json",
        allow_tf32=True,
    )
    cache = build_model_cache_from_settings(settings=settings, model_cache_cls=PyTorchModelCache)
    assert cache._allow_tf32 is True


def test_static_kv_failure_persistently_disables_static_path(monkeypatch):
    torch.manual_seed(11)
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).eval()
    runner = SemanticRunner(model, max_steps=12)

    phones = torch.tensor([[1, 2, 3, 4]], dtype=torch.long)
    prompt = torch.tensor([[5, 6, 7]], dtype=torch.long)
    bert = torch.zeros((1, 1024, 4), dtype=torch.float32)

    attempts = {"count": 0}

    def broken_static(**kwargs):
        attempts["count"] += 1
        raise RuntimeError("simulated static kv failure")

    monkeypatch.setattr(runner, "_run_static_kv", broken_static)

    out1 = runner.run(all_phones=phones, prompt_semantic=prompt, all_bert=bert, seed=1, enable_static_kv=True)
    out2 = runner.run(all_phones=phones, prompt_semantic=prompt, all_bert=bert, seed=1, enable_static_kv=True)
    assert out1.mode == "dynamic_kv"
    assert out2.mode == "dynamic_kv"
    assert runner._static_kv_disabled is True
    # 连续两次请求只尝试进入失败路径 1 次，第二次直接走安全降级路径
    assert attempts["count"] == 1


def test_default_dtype_auto_and_cuda_graph_policy(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from backend.app.core.settings import AppSettings, get_settings
    from runtime.gsv.native import NativeInferenceBackend
    from runtime.gsv.types import RuntimeConfig

    monkeypatch.delenv("NEO_TTS_DTYPE", raising=False)
    default_settings = AppSettings(project_root=tmp_path, voices_config_path=tmp_path / "voices.json")
    assert default_settings.inference_dtype == "auto"

    monkeypatch.setenv("NEO_TTS_DTYPE", "float32")
    fallback_settings = get_settings()
    assert fallback_settings.inference_dtype == "float32"

    cfg = RuntimeConfig(str(tmp_path))
    assert cfg.dtype == "auto"
    assert cfg.enable_cuda_graph is None

    dummy_hps = SimpleNamespace(data=SimpleNamespace(sampling_rate=32000))
    dummy_t2s = SimpleNamespace()
    dummy_vq = SimpleNamespace()

    backend_fp16 = NativeInferenceBackend(
        t2s_model=dummy_t2s, vq_model=dummy_vq, hps=dummy_hps,
        device="cuda", dtype=torch.float16, resources_root=str(tmp_path),
    )
    assert backend_fp16._should_use_cuda_graph() is True

    backend_fp32_cuda = NativeInferenceBackend(
        t2s_model=dummy_t2s, vq_model=dummy_vq, hps=dummy_hps,
        device="cuda", dtype=torch.float32, resources_root=str(tmp_path),
    )
    assert backend_fp32_cuda._should_use_cuda_graph() is False

    backend_cpu = NativeInferenceBackend(
        t2s_model=dummy_t2s, vq_model=dummy_vq, hps=dummy_hps,
        device="cpu", dtype=torch.float32, resources_root=str(tmp_path),
    )
    assert backend_cpu._should_use_cuda_graph() is False

    backend_forced_off = NativeInferenceBackend(
        t2s_model=dummy_t2s, vq_model=dummy_vq, hps=dummy_hps,
        device="cuda", dtype=torch.float16, resources_root=str(tmp_path),
        enable_cuda_graph=False,
    )
    assert backend_forced_off._should_use_cuda_graph() is False

    backend_forced_on = NativeInferenceBackend(
        t2s_model=dummy_t2s, vq_model=dummy_vq, hps=dummy_hps,
        device="cuda", dtype=torch.float32, resources_root=str(tmp_path),
        enable_cuda_graph=True,
    )
    assert backend_forced_on._should_use_cuda_graph() is True
