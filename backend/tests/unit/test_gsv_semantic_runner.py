"""S4-A1 SemanticRunner 与 T2SBlock 参数引用治理单测。"""
from __future__ import annotations

import pytest
import torch

from GPT_SoVITS.AR.models.t2s_model import Text2SemanticDecoder
from runtime.gsv.errors import RuntimeFailure
from runtime.gsv.semantic import SemanticRunner
from runtime.gsv.types import Control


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


def test_t2s_block_preserves_parameter_identity_and_numerical_consistency_after_dtype_transfer():
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).eval()

    # 初始绑定检查
    for i in range(model.num_layers):
        layer = model.h.layers[i]
        block = model.t2s_transformer.blocks[i]
        assert block.qkv_w is layer.self_attn.in_proj_weight
        assert block.out_w is layer.self_attn.out_proj.weight
        assert block.mlp.w1 is layer.linear1.weight
        assert block.mlp.w2 is layer.linear2.weight

    # 迁移到 float64 再迁回 float32，验证 _apply 自动重建并保持 Parameter 对象身份 (is) 与数值一致
    x = torch.randn(1, 5, 32)
    mask = torch.zeros((1, 4, 5, 5), dtype=torch.bool)
    with torch.no_grad():
        out_before, _, _ = model.t2s_transformer.process_prompt(x, mask)

    model.to(dtype=torch.float64)
    for i in range(model.num_layers):
        layer = model.h.layers[i]
        block = model.t2s_transformer.blocks[i]
        assert block.qkv_w is layer.self_attn.in_proj_weight
        assert block.qkv_w.dtype == torch.float64

    model.to(dtype=torch.float32)
    for i in range(model.num_layers):
        layer = model.h.layers[i]
        block = model.t2s_transformer.blocks[i]
        assert block.qkv_w is layer.self_attn.in_proj_weight
        assert block.qkv_w.dtype == torch.float32

    with torch.no_grad():
        out_after, _, _ = model.t2s_transformer.process_prompt(x, mask)
    assert torch.allclose(out_before, out_after, atol=1e-6)


def test_semantic_runner_deterministic_with_explicit_seed():
    torch.manual_seed(42)
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).eval()
    runner = SemanticRunner(model, max_steps=16)

    phones = torch.tensor([[1, 2, 3, 4]], dtype=torch.long)
    prompt = torch.tensor([[5, 6, 7]], dtype=torch.long)
    bert = torch.zeros((1, 1024, 4), dtype=torch.float32)

    out1 = runner.run(all_phones=phones, prompt_semantic=prompt, all_bert=bert, top_k=8, temperature=1.0, seed=12345)
    out2 = runner.run(all_phones=phones, prompt_semantic=prompt, all_bert=bert, top_k=8, temperature=1.0, seed=12345)

    assert out1.tokens == out2.tokens
    assert len(out1.tokens) > 0
    assert out1.stop_reason in {"eos", "early_stop", "max_len"}
    assert "prefill_ms" in out1.timings and "decode_ms" in out1.timings


def test_semantic_runner_supports_step_level_non_blocking_cancellation():
    torch.manual_seed(7)
    model = Text2SemanticDecoder(_tiny_t2s_config(), top_k=3).eval()
    runner = SemanticRunner(model, max_steps=50)

    checks = {"count": 0}

    def should_cancel() -> bool:
        checks["count"] += 1
        return checks["count"] >= 4

    phones = torch.tensor([[1, 2, 3, 4]], dtype=torch.long)
    prompt = torch.tensor([[5, 6, 7]], dtype=torch.long)
    bert = torch.zeros((1, 1024, 4), dtype=torch.float32)

    with pytest.raises(RuntimeFailure) as exc_info:
        runner.run(
            all_phones=phones,
            prompt_semantic=prompt,
            all_bert=bert,
            seed=99,
            control=Control(segment_id="seg-cancel", should_cancel=should_cancel),
        )
    assert exc_info.value.info.error_code == "CANCELLED"
    # 命中取消时应在远少于 max_steps 的步数内退出
    assert checks["count"] <= 6


class _ScriptedSemanticModel:
    """确定性语义替身：按步输出预设 logits，验证 EOS argmax 与采样解耦逻辑。"""

    def __init__(self, step_argmax_eos: set[int], *, vocab_size: int = 33, eos_id: int = 32) -> None:
        from types import SimpleNamespace

        self.vocab_size = vocab_size
        self.EOS = eos_id
        self.num_head = 1
        self.model_dim = 8
        self._step_argmax_eos = set(step_argmax_eos)
        self._step = 0

        self.ar_text_embedding = lambda x: torch.zeros((x.shape[0], x.shape[1], 8), dtype=torch.float32)
        self.bert_proj = lambda b: torch.zeros((b.shape[0], b.shape[1], 8), dtype=torch.float32)
        self.ar_text_position = lambda x: x
        self.ar_audio_embedding = lambda y: torch.zeros((y.shape[0], y.shape[1], 8), dtype=torch.float32)
        self.ar_audio_position = SimpleNamespace(
            x_scale=1.0,
            alpha=1.0,
            pe=torch.zeros((1, 256, 8), dtype=torch.float32),
            __call__=lambda y: y,
        )
        # callable ar_audio_position
        class _AudioPos:
            x_scale = 1.0
            alpha = 1.0
            pe = torch.zeros((1, 256, 8), dtype=torch.float32)

            def __call__(self, y):
                return y

        self.ar_audio_position = _AudioPos()

        class _Transformer:
            num_blocks = 1

            @staticmethod
            def process_prompt(xy_pos, xy_attn_mask, _):
                del xy_attn_mask
                return xy_pos[:, -1:, :], [xy_pos], [xy_pos]

            @staticmethod
            def decode_next_token(xy_pos, k_cache, v_cache):
                return xy_pos, k_cache, v_cache

            @staticmethod
            def process_prompt_static_kv(xy_pos, xy_attn_mask, k_cache, v_cache, src_len):
                del xy_attn_mask, k_cache, v_cache, src_len
                return xy_pos[:, -1:, :]

            @staticmethod
            def decode_next_token_static_kv(xy_pos, k_cache, v_cache, kv_len):
                del k_cache, v_cache, kv_len
                return xy_pos

        self.t2s_transformer = _Transformer()

    def ar_predict_layer(self, hidden: torch.Tensor) -> torch.Tensor:
        logits = torch.full((hidden.shape[0], self.vocab_size), -10.0, dtype=torch.float32)
        logits[:, 1] = 5.0
        if self._step in self._step_argmax_eos:
            # EOS logit 最高，同时保留普通 token 1 以便测试非采样 EOS 的行为
            logits[:, self.EOS] = 10.0
        self._step += 1
        return logits


@pytest.mark.parametrize("mode", ["dynamic_kv", "static_kv", "cuda_graph"])
def test_semantic_runner_ignores_single_argmax_eos_spike_when_not_sampled(monkeypatch, mode):
    # 第 11 步触发单步 argmax==EOS，但强制采样始终返回普通 token 1 -> 不应在第 11 步腰斩
    model = _ScriptedSemanticModel(step_argmax_eos={11})
    runner = SemanticRunner(model, max_steps=15)
    monkeypatch.setattr(runner, "_sample_from_logits", lambda logits_step, **kw: torch.ones((logits_step.shape[0], 1), dtype=torch.int))

    phones = torch.tensor([[1, 2, 3]], dtype=torch.long)
    prompt = torch.tensor([[4, 5]], dtype=torch.long)
    bert = torch.zeros((1, 1024, 3), dtype=torch.float32)

    if mode == "dynamic_kv":
        out = runner._run_dynamic_kv(  # noqa: SLF001
            all_phones=phones, prompt_semantic=prompt, all_bert=bert,
            top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
            early_stop_num=-1, seed=1, control=None, observer=None,
        )
    elif mode == "static_kv":
        out = runner._run_static_kv(  # noqa: SLF001
            all_phones=phones, prompt_semantic=prompt, all_bert=bert,
            top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
            early_stop_num=-1, seed=1, control=None, observer=None,
        )
    else:
        class _FakeBucket:
            k_cache = []
            v_cache = []

            @staticmethod
            def replay(last_token, kv_pos, pe_pos):
                del last_token, kv_pos, pe_pos
                return model.ar_predict_layer(torch.zeros((1, 8), dtype=torch.float32))

        monkeypatch.setattr(runner, "_get_or_capture_bucket", lambda *a, **kw: _FakeBucket())
        out = runner._run_cuda_graph(  # noqa: SLF001
            all_phones=phones, prompt_semantic=prompt, all_bert=bert,
            top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
            early_stop_num=-1, seed=1, control=None, observer=None,
        )

    assert out.stop_reason == "max_len"
    assert len(out.tokens) == 15
    assert out.eos_trigger is None
    assert out.argmax_eos_steps == 1


@pytest.mark.parametrize("mode", ["dynamic_kv", "static_kv", "cuda_graph"])
def test_semantic_runner_stops_on_consecutive_argmax_eos_or_sampled_eos(monkeypatch, mode):
    # 连续两步（11, 12）argmax==EOS，即使采样仍返回普通 token 1，也应在第 12 步收敛终止（留下 12 个 token）
    model = _ScriptedSemanticModel(step_argmax_eos={11, 12})
    runner = SemanticRunner(model, max_steps=15)
    monkeypatch.setattr(runner, "_sample_from_logits", lambda logits_step, **kw: torch.ones((logits_step.shape[0], 1), dtype=torch.int))

    phones = torch.tensor([[1, 2, 3]], dtype=torch.long)
    prompt = torch.tensor([[4, 5]], dtype=torch.long)
    bert = torch.zeros((1, 1024, 3), dtype=torch.float32)

    def _run():
        if mode == "dynamic_kv":
            return runner._run_dynamic_kv(  # noqa: SLF001
                all_phones=phones, prompt_semantic=prompt, all_bert=bert,
                top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
                early_stop_num=-1, seed=1, control=None, observer=None,
            )
        if mode == "static_kv":
            return runner._run_static_kv(  # noqa: SLF001
                all_phones=phones, prompt_semantic=prompt, all_bert=bert,
                top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
                early_stop_num=-1, seed=1, control=None, observer=None,
            )
        class _FakeBucket:
            k_cache = []
            v_cache = []

            @staticmethod
            def replay(last_token, kv_pos, pe_pos):
                del last_token, kv_pos, pe_pos
                return model.ar_predict_layer(torch.zeros((1, 8), dtype=torch.float32))

        monkeypatch.setattr(runner, "_get_or_capture_bucket", lambda *a, **kw: _FakeBucket())
        return runner._run_cuda_graph(  # noqa: SLF001
            all_phones=phones, prompt_semantic=prompt, all_bert=bert,
            top_k=5, top_p=1.0, temperature=1.0, repetition_penalty=1.0,
            early_stop_num=-1, seed=1, control=None, observer=None,
        )

    out_consec = _run()
    assert out_consec.stop_reason == "eos"
    assert out_consec.eos_trigger == "argmax_consecutive"
    assert out_consec.argmax_eos_steps == 2
    assert len(out_consec.tokens) == 12

    # 直接采样到 EOS 时应立即终止（11 步）
    model._step = 0
    model._step_argmax_eos = set()
    monkeypatch.setattr(
        runner,
        "_sample_from_logits",
        lambda logits_step, **kw: torch.full((logits_step.shape[0], 1), model.EOS if model._step >= 12 else 1, dtype=torch.int),
    )
    out_sampled = _run()
    assert out_sampled.stop_reason == "eos"
    assert out_sampled.eos_trigger == "sampled"
    assert len(out_sampled.tokens) == 11
