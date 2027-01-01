"""GPT 语义生成阶段：拆分 prefill / decode / sample / eos，支持静态 BHSD KV Cache、掩码重复惩罚、显式 seed 与步级非阻塞取消。"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Protocol

import torch
from torch.nn import functional as F

from .errors import RuntimeFailure, RuntimePhase, check_cancelled, runtime_checkpoint

logger = logging.getLogger("runtime.gsv.semantic")

# GPT_SoVITS SinePositionalEmbedding 的 pe 上限（embedding.py L52）
_MAX_POSITION_EMBEDDING_LEN = 4000
# S4-B2 分桶 CUDA Graph 桶尺寸（按段长分布覆盖短/中/长句）
_CUDA_GRAPH_BUCKETS = (256, 512, 1024, 2048)


class _CudaGraphBucket:
    """单个长度桶的 CUDA Graph 单步解码捕获实例与静态缓冲。"""

    def __init__(self, model, *, bucket_len: int, device: torch.device, dtype: torch.dtype) -> None:
        self.bucket_len = bucket_len
        self.device = device
        self.dtype = dtype
        num_layers = int(model.t2s_transformer.num_blocks)
        num_heads = int(model.num_head)
        head_dim = int(model.model_dim) // num_heads

        # 全部以 zeros 初始化，防止未写入区域出现 NaN 污染 SDPA
        self.k_cache = [
            torch.zeros((1, num_heads, bucket_len, head_dim), dtype=dtype, device=device)
            for _ in range(num_layers)
        ]
        self.v_cache = [
            torch.zeros((1, num_heads, bucket_len, head_dim), dtype=dtype, device=device)
            for _ in range(num_layers)
        ]
        self.static_token = torch.zeros((1, 1), dtype=torch.long, device=device)
        self.static_kv_pos = torch.zeros((1,), dtype=torch.long, device=device)
        self.static_pe_pos = torch.zeros((1,), dtype=torch.long, device=device)
        self.arange_buf = torch.arange(bucket_len, dtype=torch.long, device=device).view(1, 1, 1, bucket_len)
        self.pe_gpu = model.ar_audio_position.pe.to(device=device, dtype=dtype)
        self.static_logits = torch.empty((1, int(model.vocab_size)), dtype=dtype, device=device)

        def _step_forward() -> torch.Tensor:
            y_emb = model.ar_audio_embedding(self.static_token)
            pe_vec = self.pe_gpu.index_select(1, self.static_pe_pos)
            xy_pos = y_emb * model.ar_audio_position.x_scale + model.ar_audio_position.alpha * pe_vec
            valid_mask = self.arange_buf <= self.static_kv_pos.view(1, 1, 1, 1)
            xy_dec = model.t2s_transformer.decode_next_token_cuda_graph(
                xy_pos, self.k_cache, self.v_cache, self.static_kv_pos, valid_mask
            )
            return model.ar_predict_layer(xy_dec[:, -1])

        # 在独立 side stream 上完成 warmup 与图捕获（遵循 PyTorch CUDA Graph 官方要求）
        capture_stream = torch.cuda.Stream(device=device)
        capture_stream.wait_stream(torch.cuda.current_stream(device=device))
        with torch.cuda.stream(capture_stream):
            for _ in range(3):
                _ = _step_forward()
        torch.cuda.current_stream(device=device).wait_stream(capture_stream)

        self.graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(self.graph, stream=capture_stream):
            out = _step_forward()
            self.static_logits.copy_(out)
        torch.cuda.current_stream(device=device).wait_stream(capture_stream)

    def replay(self, token_tensor: torch.Tensor, kv_pos: int, pe_pos: int) -> torch.Tensor:
        self.static_token.copy_(token_tensor)
        self.static_kv_pos.fill_(kv_pos)
        self.static_pe_pos.fill_(pe_pos)
        self.graph.replay()
        return self.static_logits

    def release(self) -> None:
        self.graph = None
        self.k_cache = []
        self.v_cache = []
        self.static_token = None
        self.static_kv_pos = None
        self.static_pe_pos = None
        self.arange_buf = None
        self.pe_gpu = None
        self.static_logits = None


class SemanticBackend(Protocol):
    def render_segment(self, request, features, config, control=None, observer=None): ...


@dataclass(frozen=True, slots=True)
class SemanticOutput:
    """GPT 语义阶段输出（tokens 仅含目标段语义 token，已剥离 prompt 前缀与 EOS）。"""

    tokens: tuple[int, ...]
    stop_reason: str
    timings: dict[str, float] = field(default_factory=dict)
    mode: str = "dynamic_kv"
    eos_trigger: str | None = None
    argmax_eos_steps: int = 0


def apply_repetition_penalty_masked(
    logits: torch.Tensor,
    seen_mask: torch.Tensor | None,
    repetition_penalty: float,
) -> torch.Tensor:
    """固定长度布尔掩码版 repetition_penalty（与 gather/scatter_ 单次惩罚语义等价，消除 GPU 重复下标非确定性）。"""
    if seen_mask is None or repetition_penalty == 1.0:
        return logits
    penalized = torch.where(logits < 0, logits * repetition_penalty, logits / repetition_penalty)
    return torch.where(seen_mask, penalized, logits)


class SemanticRunner:
    """独立 GPT 语义生成执行器（无 tqdm/print、支持静态 BHSD KV、显式 seed 与零同步步级取消）。"""

    def __init__(self, t2s_model, *, max_steps: int = 1500) -> None:
        self.t2s_model = t2s_model
        self.max_steps = max(1, int(max_steps))
        self._cuda_graph_buckets: dict[tuple[int, str, str], _CudaGraphBucket] = {}
        self._cuda_graph_disabled = False
        self._static_kv_disabled = False

    def reset_cuda_graphs(self) -> None:
        """S4-B2 生命周期契约：在 move_to / offload / release / close 或异常降级时彻底销毁所有 CUDA Graph 与静态显存引用。"""
        if not self._cuda_graph_buckets:
            return
        for bucket in self._cuda_graph_buckets.values():
            bucket.release()
        self._cuda_graph_buckets.clear()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def _select_bucket_len(self, required_len: int) -> int | None:
        for size in _CUDA_GRAPH_BUCKETS:
            if required_len <= size:
                return size
        return None

    def _get_or_capture_bucket(self, bucket_len: int, device: torch.device, dtype: torch.dtype) -> _CudaGraphBucket:
        key = (bucket_len, str(device), str(dtype))
        bucket = self._cuda_graph_buckets.get(key)
        if bucket is None:
            bucket = _CudaGraphBucket(self.t2s_model, bucket_len=bucket_len, device=device, dtype=dtype)
            self._cuda_graph_buckets[key] = bucket
        return bucket

    def _run_cuda_graph(
        self,
        *,
        all_phones: torch.Tensor,
        prompt_semantic: torch.Tensor,
        all_bert: torch.Tensor,
        top_k: int,
        top_p: float,
        temperature: float,
        repetition_penalty: float,
        early_stop_num: int,
        seed: int | None,
        min_p: float = 0.0,
        eat_temperature_floor: float | None = None,
        eat_entropy_low: float = 1.75,
        eat_entropy_high: float = 2.85,
        control,
        observer,
    ) -> SemanticOutput:
        model = self.t2s_model
        total_start = time.perf_counter()
        y_buf = None
        seen_mask = None
        xy_dec = None

        try:
            generator = self._build_generator(all_phones.device, seed)
            bsz = int(all_phones.shape[0])
            prefix_len = int(prompt_semantic.shape[1])

            effective_max_steps = min(self.max_steps, max(1, _MAX_POSITION_EMBEDDING_LEN - prefix_len))
            if early_stop_num != -1:
                effective_max_steps = min(effective_max_steps, int(early_stop_num) + 1)

            t_prefill = time.perf_counter()
            xy_pos, xy_attn_mask, _x_len, y_len, src_len = self._build_prefill_inputs(
                all_phones, prompt_semantic, all_bert
            )
            bucket_len = self._select_bucket_len(src_len + effective_max_steps)
            if bucket_len is None:
                # 超出最大桶上限时无缝回退到 B1 static_kv
                return self._run_static_kv(
                    all_phones=all_phones,
                    prompt_semantic=prompt_semantic,
                    all_bert=all_bert,
                    top_k=top_k,
                    top_p=top_p,
                    temperature=temperature,
                    repetition_penalty=repetition_penalty,
                    early_stop_num=early_stop_num,
                    seed=seed,
                    min_p=min_p,
                    eat_temperature_floor=eat_temperature_floor,
                    eat_entropy_low=eat_entropy_low,
                    eat_entropy_high=eat_entropy_high,
                    control=control,
                    observer=observer,
                )

            bucket = self._get_or_capture_bucket(bucket_len, xy_pos.device, xy_pos.dtype)
            xy_dec = model.t2s_transformer.process_prompt_static_kv(
                xy_pos, xy_attn_mask, bucket.k_cache, bucket.v_cache, src_len
            )
            prefill_ms = (time.perf_counter() - t_prefill) * 1000.0

            y_buf = torch.empty((bsz, prefix_len + effective_max_steps + 1), dtype=torch.long, device=all_phones.device)
            y_buf[:, :prefix_len].copy_(prompt_semantic)
            vocab_size = int(model.vocab_size)
            seen_mask = torch.zeros((bsz, vocab_size), dtype=torch.bool, device=all_phones.device)
            seen_mask.scatter_(1, prompt_semantic.long().clamp(0, vocab_size - 1), True)

            cur_y_len = prefix_len
            stop_reason = "max_len"
            eos_trigger: str | None = None
            argmax_eos_steps = 0
            consecutive_argmax_eos = 0
            t_decode = time.perf_counter()

            for idx in range(effective_max_steps):
                check_cancelled(control, "semantic.decode", observer)

                if idx == 0:
                    logits = model.ar_predict_layer(xy_dec[:, -1])
                else:
                    last_token = y_buf[:, cur_y_len - 1 : cur_y_len]
                    logits = bucket.replay(last_token, src_len + idx - 1, y_len + idx - 1)

                if idx < 11:
                    logits_step = logits[:, :-1]
                    step_mask = seen_mask[:, :-1]
                else:
                    logits_step = logits
                    step_mask = seen_mask

                samples = self._sample_from_logits(
                    logits_step,
                    top_k=top_k,
                    top_p=top_p,
                    temperature=temperature,
                    repetition_penalty=repetition_penalty,
                    seen_mask=step_mask,
                    generator=generator,
                    min_p=min_p,
                    eat_temperature_floor=eat_temperature_floor,
                    eat_entropy_low=eat_entropy_low,
                    eat_entropy_high=eat_entropy_high,
                )
                samples_long = samples.long()
                y_buf[:, cur_y_len] = samples_long[:, 0]
                cur_y_len += 1
                seen_mask.scatter_(1, samples_long.clamp(0, vocab_size - 1), True)

                if early_stop_num != -1 and (cur_y_len - prefix_len) > early_stop_num:
                    stop_reason = "early_stop"
                    break

                if idx >= 11:
                    is_sampled_eos = bool(samples_long[0, 0] == model.EOS)
                    is_argmax_eos = bool(torch.argmax(logits, dim=-1)[0] == model.EOS)
                    if is_argmax_eos:
                        argmax_eos_steps += 1
                        consecutive_argmax_eos += 1
                    else:
                        consecutive_argmax_eos = 0

                    # 实际采样到 EOS 立即结束；仅 argmax 为 EOS 时需连续 2 步才结束，防止单步 logit 尖峰误腰斩
                    if is_sampled_eos or consecutive_argmax_eos >= 2:
                        stop_reason = "eos"
                        eos_trigger = "sampled" if is_sampled_eos else "argmax_consecutive"
                        cur_y_len -= 1
                        break

                if idx == effective_max_steps - 1:
                    stop_reason = "max_len"
                    break

            if cur_y_len <= prefix_len:
                y_buf[:, cur_y_len] = 0
                cur_y_len += 1

            decode_ms = (time.perf_counter() - t_decode) * 1000.0
            generated = y_buf[:, prefix_len:cur_y_len].detach().cpu().reshape(-1).tolist()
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
                mode=f"cuda_graph_{bucket_len}",
                eos_trigger=eos_trigger,
                argmax_eos_steps=argmax_eos_steps,
            )
        finally:
            del y_buf, seen_mask, xy_dec

    def _build_generator(self, device: torch.device, seed: int | None) -> torch.Generator | None:
        if seed is None:
            return None
        gen = torch.Generator(device=device)
        gen.manual_seed(int(seed))
        return gen

    def _build_prefill_inputs(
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
        y_emb = model.ar_audio_embedding(prompt_semantic)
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
        return xy_pos, xy_attn_mask, x_len, y_len, src_len

    def _sample_from_logits(
        self,
        logits: torch.Tensor,
        *,
        top_k: int,
        top_p: float,
        temperature: float,
        repetition_penalty: float = 1.35,
        previous_tokens: torch.Tensor | None = None,
        seen_mask: torch.Tensor | None = None,
        generator: torch.Generator | None = None,
        min_p: float = 0.0,
        eat_temperature_floor: float | None = None,
        eat_entropy_low: float = 1.75,
        eat_entropy_high: float = 2.85,
    ) -> torch.Tensor:
        if seen_mask is not None:
            work_logits = apply_repetition_penalty_masked(logits, seen_mask, repetition_penalty)
        elif previous_tokens is not None and repetition_penalty != 1.0:
            work_logits = logits.clone()
            score = torch.gather(work_logits, 1, previous_tokens)
            score = torch.where(score < 0, score * repetition_penalty, score / repetition_penalty)
            work_logits.scatter_(1, previous_tokens, score)
        else:
            work_logits = logits

        temp = max(float(temperature), 1e-5)
        use_eat = eat_temperature_floor is not None and float(eat_temperature_floor) > 0.0
        use_min_p = min_p is not None and float(min_p) > 0.0

        if use_eat or use_min_p:
            # 跨语种高熵防护路径：统一在 FP32 下计算预测熵与 min_p 对数截断，避免 FP16 下溢并保证声线主干不坍缩
            work_logits = work_logits.float()
            if use_eat and temp > float(eat_temperature_floor) and float(eat_entropy_high) > float(eat_entropy_low):
                p_ref = F.softmax(work_logits, dim=-1)
                ent = -(p_ref * torch.log(p_ref.clamp_min(1e-12))).sum(dim=-1, keepdim=True)
                alpha = torch.clamp(
                    (ent - float(eat_entropy_low)) / (float(eat_entropy_high) - float(eat_entropy_low)),
                    0.0,
                    1.0,
                )
                eff_temp = temp - alpha * (temp - float(eat_temperature_floor))
                work_logits = work_logits / eff_temp
            else:
                work_logits = work_logits / temp

            if use_min_p:
                mp = min(max(float(min_p), 1e-6), 1.0)
                max_logit = work_logits.max(dim=-1, keepdim=True).values
                work_logits = work_logits.masked_fill(work_logits < (max_logit + math.log(mp)), float("-inf"))
        else:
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
        if generator is not None:
            q = torch.empty_like(probs).exponential_(1.0, generator=generator)
        else:
            q = torch.empty_like(probs).exponential_(1.0)
        return torch.argmax(probs / q, dim=-1, keepdim=True).to(dtype=torch.int)

    def _run_static_kv(
        self,
        *,
        all_phones: torch.Tensor,
        prompt_semantic: torch.Tensor,
        all_bert: torch.Tensor,
        top_k: int,
        top_p: float,
        temperature: float,
        repetition_penalty: float,
        early_stop_num: int,
        seed: int | None,
        min_p: float = 0.0,
        eat_temperature_floor: float | None = None,
        eat_entropy_low: float = 1.75,
        eat_entropy_high: float = 2.85,
        control,
        observer,
    ) -> SemanticOutput:
        model = self.t2s_model
        total_start = time.perf_counter()
        k_cache = None
        v_cache = None
        y_buf = None
        seen_mask = None
        xy_dec = None

        try:
            generator = self._build_generator(all_phones.device, seed)
            bsz = int(all_phones.shape[0])
            prefix_len = int(prompt_semantic.shape[1])

            # 严守 SinePositionalEmbedding pe 上限（y_len + max_steps <= 4000）
            effective_max_steps = min(self.max_steps, max(1, _MAX_POSITION_EMBEDDING_LEN - prefix_len))
            if early_stop_num != -1:
                effective_max_steps = min(effective_max_steps, int(early_stop_num) + 1)

            t_prefill = time.perf_counter()
            xy_pos, xy_attn_mask, _x_len, y_len, src_len = self._build_prefill_inputs(
                all_phones, prompt_semantic, all_bert
            )
            num_layers = int(model.t2s_transformer.num_blocks)
            num_heads = int(model.num_head)
            head_dim = int(model.model_dim) // num_heads
            kv_capacity = src_len + effective_max_steps

            k_cache = [
                torch.empty((bsz, num_heads, kv_capacity, head_dim), dtype=xy_pos.dtype, device=xy_pos.device)
                for _ in range(num_layers)
            ]
            v_cache = [
                torch.empty((bsz, num_heads, kv_capacity, head_dim), dtype=xy_pos.dtype, device=xy_pos.device)
                for _ in range(num_layers)
            ]

            xy_dec = model.t2s_transformer.process_prompt_static_kv(xy_pos, xy_attn_mask, k_cache, v_cache, src_len)
            prefill_ms = (time.perf_counter() - t_prefill) * 1000.0

            # 预分配 y_buf 与固定长度布尔 seen_mask，彻底消除每步 torch.concat
            y_buf = torch.empty((bsz, prefix_len + effective_max_steps + 1), dtype=torch.long, device=all_phones.device)
            y_buf[:, :prefix_len].copy_(prompt_semantic)
            vocab_size = int(model.vocab_size)
            seen_mask = torch.zeros((bsz, vocab_size), dtype=torch.bool, device=all_phones.device)
            seen_mask.scatter_(1, prompt_semantic.long().clamp(0, vocab_size - 1), True)

            cur_y_len = prefix_len
            stop_reason = "max_len"
            eos_trigger: str | None = None
            argmax_eos_steps = 0
            consecutive_argmax_eos = 0
            t_decode = time.perf_counter()

            for idx in range(effective_max_steps):
                check_cancelled(control, "semantic.decode", observer)

                if idx > 0:
                    last_token = y_buf[:, cur_y_len - 1 : cur_y_len]
                    y_emb = model.ar_audio_embedding(last_token)
                    xy_pos = (
                        y_emb * model.ar_audio_position.x_scale
                        + model.ar_audio_position.alpha
                        * model.ar_audio_position.pe[:, y_len + idx - 1].to(dtype=y_emb.dtype, device=y_emb.device)
                    )
                    xy_dec = model.t2s_transformer.decode_next_token_static_kv(
                        xy_pos, k_cache, v_cache, src_len + idx - 1
                    )

                logits = model.ar_predict_layer(xy_dec[:, -1])
                if idx < 11:
                    logits_step = logits[:, :-1]
                    step_mask = seen_mask[:, :-1]
                else:
                    logits_step = logits
                    step_mask = seen_mask

                samples = self._sample_from_logits(
                    logits_step,
                    top_k=top_k,
                    top_p=top_p,
                    temperature=temperature,
                    repetition_penalty=repetition_penalty,
                    seen_mask=step_mask,
                    generator=generator,
                    min_p=min_p,
                    eat_temperature_floor=eat_temperature_floor,
                    eat_entropy_low=eat_entropy_low,
                    eat_entropy_high=eat_entropy_high,
                )
                samples_long = samples.long()
                y_buf[:, cur_y_len] = samples_long[:, 0]
                cur_y_len += 1
                seen_mask.scatter_(1, samples_long.clamp(0, vocab_size - 1), True)

                if early_stop_num != -1 and (cur_y_len - prefix_len) > early_stop_num:
                    stop_reason = "early_stop"
                    break

                if idx >= 11:
                    is_sampled_eos = bool(samples_long[0, 0] == model.EOS)
                    is_argmax_eos = bool(torch.argmax(logits, dim=-1)[0] == model.EOS)
                    if is_argmax_eos:
                        argmax_eos_steps += 1
                        consecutive_argmax_eos += 1
                    else:
                        consecutive_argmax_eos = 0

                    if is_sampled_eos or consecutive_argmax_eos >= 2:
                        stop_reason = "eos"
                        eos_trigger = "sampled" if is_sampled_eos else "argmax_consecutive"
                        cur_y_len -= 1
                        break

                if idx == effective_max_steps - 1:
                    stop_reason = "max_len"
                    break

            if cur_y_len <= prefix_len:
                y_buf[:, cur_y_len] = 0
                cur_y_len += 1

            decode_ms = (time.perf_counter() - t_decode) * 1000.0
            generated = y_buf[:, prefix_len:cur_y_len].detach().cpu().reshape(-1).tolist()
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
                mode="static_kv",
                eos_trigger=eos_trigger,
                argmax_eos_steps=argmax_eos_steps,
            )
        finally:
            del k_cache, v_cache, y_buf, seen_mask, xy_dec

    def _run_dynamic_kv(
        self,
        *,
        all_phones: torch.Tensor,
        prompt_semantic: torch.Tensor,
        all_bert: torch.Tensor,
        top_k: int,
        top_p: float,
        temperature: float,
        repetition_penalty: float,
        early_stop_num: int,
        seed: int | None,
        min_p: float = 0.0,
        eat_temperature_floor: float | None = None,
        eat_entropy_low: float = 1.75,
        eat_entropy_high: float = 2.85,
        control,
        observer,
    ) -> SemanticOutput:
        model = self.t2s_model
        total_start = time.perf_counter()
        k_cache = None
        v_cache = None
        y = None
        xy_dec = None

        try:
            generator = self._build_generator(all_phones.device, seed)
            prefix_len = int(prompt_semantic.shape[1])

            t_prefill = time.perf_counter()
            xy_pos, xy_attn_mask, _x_len, y_len, _src_len = self._build_prefill_inputs(
                all_phones, prompt_semantic, all_bert
            )
            xy_dec, k_cache, v_cache = model.t2s_transformer.process_prompt(xy_pos, xy_attn_mask, None)
            y = prompt_semantic
            prefill_ms = (time.perf_counter() - t_prefill) * 1000.0

            stop_reason = "max_len"
            eos_trigger: str | None = None
            argmax_eos_steps = 0
            consecutive_argmax_eos = 0
            t_decode = time.perf_counter()
            max_steps = min(self.max_steps, max(1, _MAX_POSITION_EMBEDDING_LEN - prefix_len))
            for idx in range(max_steps):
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
                    logits_step = logits[:, :-1]
                else:
                    logits_step = logits

                samples = self._sample_from_logits(
                    logits_step,
                    top_k=top_k,
                    top_p=top_p,
                    temperature=temperature,
                    repetition_penalty=repetition_penalty,
                    previous_tokens=y,
                    generator=generator,
                    min_p=min_p,
                    eat_temperature_floor=eat_temperature_floor,
                    eat_entropy_low=eat_entropy_low,
                    eat_entropy_high=eat_entropy_high,
                )
                y = torch.concat([y, samples], dim=1)

                if early_stop_num != -1 and (y.shape[1] - prefix_len) > early_stop_num:
                    stop_reason = "early_stop"
                    break

                if idx >= 11:
                    is_sampled_eos = bool(samples[0, 0] == model.EOS)
                    is_argmax_eos = bool(torch.argmax(logits, dim=-1)[0] == model.EOS)
                    if is_argmax_eos:
                        argmax_eos_steps += 1
                        consecutive_argmax_eos += 1
                    else:
                        consecutive_argmax_eos = 0

                    if is_sampled_eos or consecutive_argmax_eos >= 2:
                        stop_reason = "eos"
                        eos_trigger = "sampled" if is_sampled_eos else "argmax_consecutive"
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
                mode="dynamic_kv",
                eos_trigger=eos_trigger,
                argmax_eos_steps=argmax_eos_steps,
            )
        finally:
            del k_cache, v_cache, y, xy_dec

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
        min_p: float = 0.0,
        eat_temperature_floor: float | None = None,
        eat_entropy_low: float = 1.75,
        eat_entropy_high: float = 2.85,
        enable_static_kv: bool = True,
        enable_inference_mode: bool = True,
        enable_cuda_graph: bool = False,
        control=None,
        observer=None,
    ) -> SemanticOutput:
        check_cancelled(control, "semantic.start", observer)
        ctx = torch.inference_mode() if enable_inference_mode else torch.no_grad()
        use_graph = (
            enable_cuda_graph
            and not self._cuda_graph_disabled
            and all_phones.is_cuda
            and int(all_phones.shape[0]) == 1
            and hasattr(self.t2s_model.t2s_transformer, "decode_next_token_cuda_graph")
        )
        use_static = (
            enable_static_kv
            and not self._static_kv_disabled
            and hasattr(self.t2s_model.t2s_transformer, "decode_next_token_static_kv")
        )

        with ctx, runtime_checkpoint(observer, RuntimePhase.SEMANTIC, "semantic.decode", "SEMANTIC_FAILED", control):
            if use_graph:
                try:
                    return self._run_cuda_graph(
                        all_phones=all_phones,
                        prompt_semantic=prompt_semantic,
                        all_bert=all_bert,
                        top_k=top_k,
                        top_p=top_p,
                        temperature=temperature,
                        repetition_penalty=repetition_penalty,
                        early_stop_num=early_stop_num,
                        seed=seed,
                        min_p=min_p,
                        eat_temperature_floor=eat_temperature_floor,
                        eat_entropy_low=eat_entropy_low,
                        eat_entropy_high=eat_entropy_high,
                        control=control,
                        observer=observer,
                    )
                except RuntimeFailure:
                    # 命中取消或阶段失败时立即销毁本次 CUDA Graph 与静态 KV 缓冲，确保零残留（但不永久禁用开关）
                    self.reset_cuda_graphs()
                    raise
                except Exception as exc:
                    logger.warning("CUDA Graph decode failed (%s); disabling CUDA Graph for this backend and falling back to static KV", type(exc).__name__)
                    self._cuda_graph_disabled = True
                    self.reset_cuda_graphs()
            if use_static:
                try:
                    return self._run_static_kv(
                        all_phones=all_phones,
                        prompt_semantic=prompt_semantic,
                        all_bert=all_bert,
                        top_k=top_k,
                        top_p=top_p,
                        temperature=temperature,
                        repetition_penalty=repetition_penalty,
                        early_stop_num=early_stop_num,
                        seed=seed,
                        min_p=min_p,
                        eat_temperature_floor=eat_temperature_floor,
                        eat_entropy_low=eat_entropy_low,
                        eat_entropy_high=eat_entropy_high,
                        control=control,
                        observer=observer,
                    )
                except RuntimeFailure:
                    raise
                except Exception as exc:
                    logger.warning("Static KV path failed (%s); disabling static KV for this backend and falling back to dynamic KV", type(exc).__name__)
                    self._static_kv_disabled = True
            return self._run_dynamic_kv(
                all_phones=all_phones,
                prompt_semantic=prompt_semantic,
                all_bert=all_bert,
                top_k=top_k,
                top_p=top_p,
                temperature=temperature,
                repetition_penalty=repetition_penalty,
                early_stop_num=early_stop_num,
                seed=seed,
                min_p=min_p,
                eat_temperature_floor=eat_temperature_floor,
                eat_entropy_low=eat_entropy_low,
                eat_entropy_high=eat_entropy_high,
                control=control,
                observer=observer,
            )


__all__ = [
    "SemanticBackend",
    "SemanticOutput",
    "SemanticRunner",
    "apply_repetition_penalty_masked",
]
