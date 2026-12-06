"""GPT 语义生成阶段：拆分 prefill / decode / sample / eos，支持显式 seed 与步级非阻塞取消。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Protocol

import torch
from torch.nn import functional as F

from .errors import RuntimePhase, check_cancelled, runtime_checkpoint


class SemanticBackend(Protocol):
    def render_segment(self, request, features, config, control=None, observer=None): ...


@dataclass(frozen=True, slots=True)
class SemanticOutput:
    """GPT 语义阶段输出（tokens 仅含目标段语义 token，已剥离 prompt 前缀与 EOS）。"""

    tokens: tuple[int, ...]
    stop_reason: str
    timings: dict[str, float] = field(default_factory=dict)


class SemanticRunner:
    """独立 GPT 语义生成执行器（无 tqdm/print、支持显式 seed 与零同步步级取消）。"""

    def __init__(self, t2s_model, *, max_steps: int = 1500) -> None:
        self.t2s_model = t2s_model
        self.max_steps = max(1, int(max_steps))

    def _build_generator(self, device: torch.device, seed: int | None) -> torch.Generator | None:
        if seed is None:
            return None
        gen = torch.Generator(device=device)
        gen.manual_seed(int(seed))
        return gen

    def _prefill(
        self,
        all_phones: torch.Tensor,
        prompt_semantic: torch.Tensor,
        all_bert: torch.Tensor,
    ):
        model = self.t2s_model
        x = model.ar_text_embedding(all_phones)
        x = x + model.bert_proj(all_bert.transpose(1, 2))
        x = model.ar_text_position(x)

        x_len = x.shape[1]
        bsz = x.shape[0]
        y = prompt_semantic
        y_emb = model.ar_audio_embedding(y)
        y_len = y_emb.shape[1]
        y_pos = model.ar_audio_position(y_emb)
        xy_pos = torch.concat([x, y_pos], dim=1)

        src_len = x_len + y_len
        x_attn_mask = torch.zeros((x_len, x_len), dtype=torch.bool)
        x_attn_mask_pad = F.pad(x_attn_mask, (0, y_len), value=True)
        y_attn_mask = F.pad(
            torch.triu(torch.ones(y_len, y_len, dtype=torch.bool), diagonal=1),
            (x_len, 0),
            value=False,
        )
        xy_attn_mask = (
            torch.concat([x_attn_mask_pad, y_attn_mask], dim=0)
            .unsqueeze(0)
            .expand(bsz * model.num_head, -1, -1)
            .view(bsz, model.num_head, src_len, src_len)
            .to(device=x.device, dtype=torch.bool)
        )
        xy_dec, k_cache, v_cache = model.t2s_transformer.process_prompt(xy_pos, xy_attn_mask, None)
        return xy_dec, k_cache, v_cache, y, y_len

    def _sample_token(
        self,
        logits: torch.Tensor,
        previous_tokens: torch.Tensor,
        *,
        top_k: int,
        top_p: float,
        temperature: float,
        repetition_penalty: float = 1.35,
        generator: torch.Generator | None = None,
    ) -> torch.Tensor:
        if generator is None:
            from GPT_SoVITS.AR.models.utils import sample

            return sample(
                logits,
                previous_tokens,
                top_k=top_k,
                top_p=top_p,
                repetition_penalty=repetition_penalty,
                temperature=temperature,
            )[0]

        # 显式 seed 路径：与 utils.sample 数学等价，但使用局部 torch.Generator 避免污染全局 RNG
        work_logits = logits.clone()
        if previous_tokens is not None and repetition_penalty != 1.0:
            score = torch.gather(work_logits, 1, previous_tokens)
            score = torch.where(score < 0, score * repetition_penalty, score / repetition_penalty)
            work_logits.scatter_(1, previous_tokens, score)

        temp = max(float(temperature), 1e-5)
        work_logits = work_logits / temp

        if top_k is not None and int(top_k) > 0:
            k = min(int(top_k), work_logits.size(-1))
            pivot = torch.topk(work_logits, k, dim=-1)[0][..., -1:]
            work_logits = torch.where(work_logits < pivot, torch.full_like(work_logits, float("-inf")), work_logits)

        if top_p is not None and 0.0 < float(top_p) < 1.0:
            sorted_logits, sorted_indices = torch.sort(work_logits, descending=True, dim=-1)
            cumulative_probs = torch.cumsum(F.softmax(sorted_logits, dim=-1), dim=-1)
            sorted_indices_to_remove = cumulative_probs > float(top_p)
            sorted_indices_to_remove[..., 1:] = sorted_indices_to_remove[..., :-1].clone()
            sorted_indices_to_remove[..., 0] = False
            indices_to_remove = sorted_indices_to_remove.scatter(1, sorted_indices, sorted_indices_to_remove)
            work_logits = work_logits.masked_fill(indices_to_remove, float("-inf"))

        probs = F.softmax(work_logits, dim=-1)
        q = torch.empty_like(probs).exponential_(1.0, generator=generator)
        return torch.argmax(probs / q, dim=-1, keepdim=True).to(dtype=torch.int)

    def run(
        self,
        *,
        all_phones: torch.Tensor,
        prompt_semantic: torch.Tensor,
        all_bert: torch.Tensor,
        top_k: int = 15,
        top_p: float = 1.0,
        temperature: float = 1.0,
        repetition_penalty: float = 1.35,
        early_stop_num: int = 1500,
        seed: int | None = None,
        control=None,
        observer=None,
    ) -> SemanticOutput:
        model = self.t2s_model
        total_start = time.perf_counter()
        k_cache = None
        v_cache = None
        y = None
        xy_dec = None

        check_cancelled(control, "semantic.start", observer)
        with torch.no_grad(), runtime_checkpoint(observer, RuntimePhase.SEMANTIC, "semantic.decode", "SEMANTIC_FAILED", control):
            try:
                generator = self._build_generator(all_phones.device, seed)
                prefix_len = int(prompt_semantic.shape[1])

                t_prefill = time.perf_counter()
                xy_dec, k_cache, v_cache, y, y_len = self._prefill(all_phones, prompt_semantic, all_bert)
                prefill_ms = (time.perf_counter() - t_prefill) * 1000.0

                stop_reason = "max_len"
                t_decode = time.perf_counter()
                max_steps = self.max_steps
                for idx in range(max_steps):
                    # 步级非阻塞取消检查（契约要求 should_cancel 为内存标志读取，零 GPU 同步）
                    check_cancelled(control, "semantic.decode", observer)

                    if idx > 0:
                        y_emb = model.ar_audio_embedding(y[:, -1:])
                        xy_pos = (
                            y_emb * model.ar_audio_position.x_scale
                            + model.ar_audio_position.alpha
                            * model.ar_audio_position.pe[:, y_len + idx - 1].to(dtype=y_emb.dtype, device=y_emb.device)
                        )
                        xy_dec, k_cache, v_cache = model.t2s_transformer.decode_next_token(xy_pos, k_cache, v_cache)

                    logits = model.ar_predict_layer(xy_dec[:, -1])
                    if idx < 11:
                        # 至少生成 10 个 token（0.4s）才允许触发 EOS
                        logits = logits[:, :-1]

                    samples = self._sample_token(
                        logits,
                        y,
                        top_k=top_k,
                        top_p=top_p,
                        temperature=temperature,
                        repetition_penalty=repetition_penalty,
                        generator=generator,
                    )
                    y = torch.concat([y, samples], dim=1)

                    if early_stop_num != -1 and (y.shape[1] - prefix_len) > early_stop_num:
                        stop_reason = "early_stop"
                        break

                    if torch.argmax(logits, dim=-1)[0] == model.EOS or samples[0, 0] == model.EOS:
                        stop_reason = "eos"
                        y = y[:, :-1]
                        break

                    if idx == max_steps - 1:
                        stop_reason = "max_len"
                        break

                if y.shape[1] <= prefix_len:
                    y = torch.concat([y, torch.zeros((y.shape[0], 1), dtype=y.dtype, device=y.device)], dim=1)

                decode_ms = (time.perf_counter() - t_decode) * 1000.0
                generated = y[:, prefix_len:].detach().cpu().reshape(-1).tolist()
                token_count = len(generated)
                tok_s = (token_count / (decode_ms / 1000.0)) if decode_ms > 0 else 0.0
                total_ms = (time.perf_counter() - total_start) * 1000.0

                check_cancelled(control, "semantic.complete", observer)
                return SemanticOutput(
                    tokens=tuple(int(tok) for tok in generated),
                    stop_reason=stop_reason,
                    timings={
                        "prefill_ms": round(prefill_ms, 3),
                        "decode_ms": round(decode_ms, 3),
                        "tokens": float(token_count),
                        "tok_s": round(tok_s, 2),
                        "total_ms": round(total_ms, 3),
                    },
                )
            finally:
                # 无论正常完成、取消或异常，均立即释放本次 KV cache 与中间张量
                del k_cache, v_cache, y, xy_dec


__all__ = ["SemanticBackend", "SemanticOutput", "SemanticRunner"]
