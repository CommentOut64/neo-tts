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
