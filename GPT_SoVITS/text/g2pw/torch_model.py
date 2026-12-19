"""G2PW 原生 PyTorch 模型与推理转换器（彻底摆脱 ONNX Runtime 依赖）。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import torch
import torch.nn as nn
from opencc import OpenCC
from pypinyin import Style, pinyin
from safetensors.torch import load_file as load_safetensors
from transformers import BertConfig, BertModel
from transformers.models.auto.tokenization_auto import AutoTokenizer

from ..zh_normalization.char_convert import tranditional_to_simplified
from .dataset import get_char_phoneme_labels, get_phoneme_labels, prepare_g2pw_input
from .utils import load_config
from .paths import default_g2pw_model_dir

logger = logging.getLogger(__name__)

_DEFAULT_WEIGHT_FILENAME = "g2pW.safetensors"
_FALLBACK_WEIGHT_FILENAME = "g2pW.pt"
_REQUIRED_MODEL_FILES = (
    "config.py",
    "POLYPHONIC_CHARS.txt",
    "MONOPHONIC_CHARS.txt",
    "bopomofo_to_pinyin_wo_tune_dict.json",
    "char_bopomofo_dict.json",
)


class G2PWTorchModel(nn.Module):
    """与 g2pW.onnx 1:1 数值等价的纯 PyTorch 模型。"""

    def __init__(
        self,
        *,
        vocab_size: int = 21128,
        hidden_size: int = 768,
        num_hidden_layers: int = 12,
        num_attention_heads: int = 12,
        intermediate_size: int = 3072,
        max_position_embeddings: int = 512,
        type_vocab_size: int = 2,
        num_labels: int = 1305,
        num_chars: int = 3582,
        num_pos_tags: int = 11,
    ) -> None:
        super().__init__()
        self.num_pos_tags = num_pos_tags
        bert_config = BertConfig(
            vocab_size=vocab_size,
            hidden_size=hidden_size,
            num_hidden_layers=num_hidden_layers,
            num_attention_heads=num_attention_heads,
            intermediate_size=intermediate_size,
            hidden_act="gelu",
            hidden_dropout_prob=0.0,
            attention_probs_dropout_prob=0.0,
            max_position_embeddings=max_position_embeddings,
            type_vocab_size=type_vocab_size,
            layer_norm_eps=1e-12,
        )
        self.bert = BertModel(bert_config, add_pooling_layer=False)
        self.pos_classifier = nn.Linear(hidden_size, num_pos_tags)
        self.classifier = nn.Linear(hidden_size, num_labels)
        self.descriptor_bias = nn.Embedding(1, num_labels)
        self.char_descriptor = nn.Embedding(num_chars, num_labels)
        self.second_order_descriptor = nn.Embedding(num_chars * num_pos_tags, num_labels)

    def forward(
        self,
        input_ids: torch.Tensor,
        token_type_ids: torch.Tensor,
        attention_mask: torch.Tensor,
        phoneme_mask: torch.Tensor,
        char_ids: torch.Tensor,
        position_ids: torch.Tensor,
    ) -> torch.Tensor:
        hidden = self.bert(
            input_ids=input_ids,
            token_type_ids=token_type_ids,
            attention_mask=attention_mask,
        ).last_hidden_state
        batch_indices = torch.arange(hidden.size(0), device=hidden.device)
        selected = hidden[batch_indices, position_ids]

        # 1:1 复刻 ONNX 尾部 5 步计算：pos_classifier -> conditional sigmoid -> masked softmax -> clamp
        pos_ids = self.pos_classifier(selected).argmax(dim=-1)
        zero_idx = torch.zeros_like(char_ids)
        cond_logits = (
            self.descriptor_bias(zero_idx)
            + self.char_descriptor(char_ids)
            + self.second_order_descriptor(char_ids * self.num_pos_tags + pos_ids)
        )
        alpha = torch.sigmoid(cond_logits)
        masked_alpha = phoneme_mask * alpha

        logits = self.classifier(selected)
        # 在 FP32 下完成数值稳定的加权 softmax，避免 BF16 下的精度漂移
        logits_fp32 = logits.float()
        masked_alpha_fp32 = masked_alpha.float()
        shifted = logits_fp32 - logits_fp32.max(dim=-1, keepdim=True).values
        weighted = torch.exp(shifted) * masked_alpha_fp32
        denom = weighted.sum(dim=-1, keepdim=True)
        probs = (weighted / denom).clamp(1e-6, 1.0 - 1e-6)
        return probs


def resolve_g2pw_weight_path(model_dir: str | Path) -> Path:
    base = Path(model_dir)
    safetensors_path = base / _DEFAULT_WEIGHT_FILENAME
    if safetensors_path.is_file():
        return safetensors_path
    pt_path = base / _FALLBACK_WEIGHT_FILENAME
    if pt_path.is_file():
        return pt_path
    raise FileNotFoundError(str(safetensors_path))


def _resolve_device_and_dtype(device: str | torch.device | None, dtype: str | torch.dtype | None) -> tuple[torch.device, torch.dtype]:
    if device is None:
        resolved_device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    else:
        resolved_device = torch.device(device)
    if resolved_device.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA is not available for G2PW PyTorch model")

    # 遵循 S4-A2.5 规格：CPU 固定 FP32；CUDA 默认 FP32，仅显式请求 BF16 且硬件支持时用 BF16，不使用 FP16
    if resolved_device.type == "cpu":
        return resolved_device, torch.float32
    if dtype in (torch.bfloat16, "bfloat16", "bf16"):
        if torch.cuda.is_bf16_supported():
            return resolved_device, torch.bfloat16
        return resolved_device, torch.float32
    return resolved_device, torch.float32


class G2PWTorchConverter:
    """纯 PyTorch G2PW 多音字预测器，支持自动分块与显式资源回收。"""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        style: str = "bopomofo",
        model_source: str | None = None,
        enable_non_tradional_chinese: bool = False,
        device: str | torch.device | None = None,
        dtype: str | torch.dtype | None = None,
        batch_chunk_size: int = 32,
        local_files_only: bool = True,
        providers: List[str] | None = None,
    ) -> None:
        if not local_files_only:
            # S4-A2.5 禁止运行期联网下载
            local_files_only = True

        # 兼容历史调用方的 providers 提示（仅用于推断目标设备，绝不加载 onnxruntime）
        if device is None and providers:
            if any("CUDA" in str(item).upper() for item in providers):
                device = "cuda"
            else:
                device = "cpu"

        model_dir_path = Path(model_dir) if model_dir is not None else default_g2pw_model_dir()
        for filename in _REQUIRED_MODEL_FILES:
            required_path = model_dir_path / filename
            if not required_path.is_file():
                raise FileNotFoundError(str(required_path))
        weight_path = resolve_g2pw_weight_path(model_dir_path)

        self.config = load_config(config_path=str(model_dir_path / "config.py"), use_default=True)
        self.model_source = model_source if model_source else self.config.model_source
        if not self.model_source or not os.path.isdir(self.model_source):
            raise FileNotFoundError(f"G2PW requires a local tokenizer directory: {self.model_source!r}")

        self.device, self.dtype = _resolve_device_and_dtype(device, dtype)
        self.batch_chunk_size = max(1, int(batch_chunk_size))
        self.enable_opencc = enable_non_tradional_chinese

        self.tokenizer = AutoTokenizer.from_pretrained(self.model_source, local_files_only=True)

        polyphonic_chars_path = model_dir_path / "POLYPHONIC_CHARS.txt"
        monophonic_chars_path = model_dir_path / "MONOPHONIC_CHARS.txt"
        self.polyphonic_chars = [
            line.split("\t") for line in polyphonic_chars_path.read_text(encoding="utf-8").strip().split("\n")
        ]
        self.non_polyphonic = {
            "一", "不", "和", "咋", "嗲", "剖", "差", "攢", "倒", "難",
            "奔", "勁", "拗", "肖", "瘙", "誒", "泊", "听", "噢",
        }
        self.non_monophonic = {"似", "攢"}
        self.monophonic_chars = [
            line.split("\t") for line in monophonic_chars_path.read_text(encoding="utf-8").strip().split("\n")
        ]
        self.labels, self.char2phonemes = (
            get_char_phoneme_labels(polyphonic_chars=self.polyphonic_chars)
            if self.config.use_char_phoneme
            else get_phoneme_labels(polyphonic_chars=self.polyphonic_chars)
        )
        self.chars = sorted(list(self.char2phonemes.keys()))

        self.polyphonic_chars_new = set(self.chars)
        for char in self.non_polyphonic:
            self.polyphonic_chars_new.discard(char)

        self.monophonic_chars_dict = {char: phoneme for char, phoneme in self.monophonic_chars}
        for char in self.non_monophonic:
            self.monophonic_chars_dict.pop(char, None)

        self.pos_tags = ["UNK", "A", "C", "D", "I", "N", "P", "T", "V", "DE", "SHI"]

        self.bopomofo_convert_dict = json.loads(
            (model_dir_path / "bopomofo_to_pinyin_wo_tune_dict.json").read_text(encoding="utf-8")
        )
        self.style_convert_func = {
            "bopomofo": lambda x: x,
            "pinyin": self._convert_bopomofo_to_pinyin,
        }[style]
        self.char_bopomofo_dict = json.loads(
            (model_dir_path / "char_bopomofo_dict.json").read_text(encoding="utf-8")
        )
        if self.enable_opencc:
            self.cc = OpenCC("s2tw")

        self.model = G2PWTorchModel(
            num_labels=len(self.labels),
            num_chars=len(self.chars),
            num_pos_tags=len(self.pos_tags),
        )
        if weight_path.suffix == ".safetensors":
            state_dict = load_safetensors(str(weight_path), device="cpu")
        else:
            state_dict = torch.load(str(weight_path), map_location="cpu", weights_only=True)
        # transformers>=4.31 中 position_ids 为 non-persistent buffer，忽略多余的 position_ids 键
        state_dict.pop("bert.embeddings.position_ids", None)
        missing, unexpected = self.model.load_state_dict(state_dict, strict=False)
        if missing or unexpected:
            raise RuntimeError(
                f"G2PW PyTorch weights mismatch: missing={missing[:8]}, unexpected={unexpected[:8]}"
            )
        self.model.to(device=self.device, dtype=self.dtype).eval()
        self._closed = False

    def _convert_bopomofo_to_pinyin(self, bopomofo: str) -> str | None:
        tone = bopomofo[-1]
        assert tone in "12345"
        component = self.bopomofo_convert_dict.get(bopomofo[:-1])
        if component:
            return component + tone
        logger.warning("G2PW bopomofo '%s' cannot convert to pinyin", bopomofo)
        return None

    def predict_probs(self, model_input: Dict[str, Any]) -> torch.Tensor:
        """返回每个查询多音字的概率分布 [N, num_labels]（CPU FP32 Tensor）。"""
        if self._closed or self.model is None:
            raise RuntimeError("G2PWTorchConverter has been closed")
        total = int(model_input["input_ids"].shape[0])
        if total == 0:
            return torch.empty((0, len(self.labels)), dtype=torch.float32)

        chunks: list[torch.Tensor] = []
        with torch.inference_mode():
            for start in range(0, total, self.batch_chunk_size):
                end = min(start + self.batch_chunk_size, total)
                input_ids = torch.as_tensor(model_input["input_ids"][start:end], dtype=torch.long, device=self.device)
                token_type_ids = torch.as_tensor(model_input["token_type_ids"][start:end], dtype=torch.long, device=self.device)
                attention_mask = torch.as_tensor(model_input["attention_masks"][start:end], dtype=torch.long, device=self.device)
                phoneme_mask = torch.as_tensor(model_input["phoneme_masks"][start:end], dtype=self.dtype, device=self.device)
                char_ids = torch.as_tensor(model_input["char_ids"][start:end], dtype=torch.long, device=self.device)
                position_ids = torch.as_tensor(model_input["position_ids"][start:end], dtype=torch.long, device=self.device)

                probs = self.model(
                    input_ids=input_ids,
                    token_type_ids=token_type_ids,
                    attention_mask=attention_mask,
                    phoneme_mask=phoneme_mask,
                    char_ids=char_ids,
                    position_ids=position_ids,
                )
                chunks.append(probs.detach().cpu().float())
        return torch.cat(chunks, dim=0)

    def predict(self, model_input: Dict[str, Any]) -> Tuple[List[str], List[float]]:
        probs = self.predict_probs(model_input)
        if probs.numel() == 0:
            return [], []
        max_probs, preds = probs.max(dim=-1)
        all_preds = [self.labels[idx] for idx in preds.tolist()]
        all_confidences = max_probs.tolist()
        return all_preds, all_confidences

    def __call__(self, sentences: List[str] | str) -> List[List[str | None]]:
        if isinstance(sentences, str):
            sentences = [sentences]

        if self.enable_opencc:
            translated_sentences = []
            for sent in sentences:
                translated_sent = self.cc.convert(sent)
                assert len(translated_sent) == len(sent)
                translated_sentences.append(translated_sent)
            sentences = translated_sentences

        texts, query_ids, sent_ids, partial_results = self._prepare_data(sentences=sentences)
        if len(texts) == 0:
            return partial_results

        model_input = prepare_g2pw_input(
            tokenizer=self.tokenizer,
            labels=self.labels,
            char2phonemes=self.char2phonemes,
            chars=self.chars,
            texts=texts,
            query_ids=query_ids,
            use_mask=self.config.use_mask,
            window_size=None,
        )
        if not model_input:
            return partial_results

        preds, _ = self.predict(model_input)
        if self.config.use_char_phoneme:
            preds = [pred.split(" ")[1] for pred in preds]

        results = partial_results
        for sent_id, query_id, pred in zip(sent_ids, query_ids, preds):
            results[sent_id][query_id] = self.style_convert_func(pred)
        return results

    def _prepare_data(self, sentences: List[str]) -> Tuple[List[str], List[int], List[int], List[List[str | None]]]:
        texts, query_ids, sent_ids, partial_results = [], [], [], []
        for sent_id, sent in enumerate(sentences):
            sent_s = tranditional_to_simplified(sent)
            pypinyin_result = pinyin(sent_s, neutral_tone_with_five=True, style=Style.TONE3)
            partial_result: List[str | None] = [None] * len(sent)
            for i, char in enumerate(sent):
                if char in self.polyphonic_chars_new:
                    texts.append(sent)
                    query_ids.append(i)
                    sent_ids.append(sent_id)
                elif char in self.monophonic_chars_dict:
                    partial_result[i] = self.style_convert_func(self.monophonic_chars_dict[char])
                elif char in self.char_bopomofo_dict:
                    partial_result[i] = pypinyin_result[i][0]
                else:
                    partial_result[i] = pypinyin_result[i][0]
            partial_results.append(partial_result)
        return texts, query_ids, sent_ids, partial_results

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.model = None
        if self.device.type == "cuda" and torch.cuda.is_available():
            torch.cuda.empty_cache()
