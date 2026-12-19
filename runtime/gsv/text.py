"""文本前端阶段：语言切分、PyTorch G2PW 懒加载/池化托管、G2P 与 BERT 协同。"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import RuntimeDiagnostic, RuntimeFailure, RuntimePhase, check_cancelled, emit, error_info, runtime_checkpoint
from .language import LanguageResolution, LanguageResolutionService, LanguageSpan, SUPPORTED_LANGUAGES, resolve_pretrained_models_dir

logger = logging.getLogger("runtime.gsv.text")


def _is_g2pw_explicitly_disabled() -> bool:
    raw = os.environ.get("is_g2pw")
    if raw is None or raw.strip() == "":
        return False
    return raw.strip().lower() in {"0", "false", "no", "off"}


class _PypinyinFallbackConverter:
    """当显式设置 is_g2pw=false 时的紧急降级转换器：直接走 pypinyin，不加载也不触发全局 G2PW。"""

    def lazy_pinyin(self, text: str, **kwargs):
        from pypinyin import lazy_pinyin

        return lazy_pinyin(text, **kwargs)


@dataclass(frozen=True, slots=True)
class TextFrontendOutput:
    """文本前端阶段输出。"""

    phones: tuple[int, ...]
    bert: Any
    norm_text: str
    resolution: LanguageResolution
    timings: dict[str, float] = field(default_factory=dict)


class G2PWManager:
    """托管 PyTorch G2PW 按语种懒加载、池化共享与显存回收（无 ONNX Runtime 依赖）。"""

    def __init__(
        self,
        *,
        resources_root: Path,
        bert_path: str | None,
        device: str,
        dtype: str = "float32",
        frontend_pool=None,
    ) -> None:
        self.resources_root = Path(resources_root)
        self.bert_path = bert_path
        self.device = device
        self.dtype = dtype
        self._frontend_pool = frontend_pool
        self._g2pw = None
        self._pool_key = None

    def _resolve_paths(self) -> tuple[Path, Path]:
        g2pw_dir = resolve_pretrained_models_dir(self.resources_root) / "g2pw" / "G2PWModel"
        bert_dir = Path(self.bert_path) if self.bert_path else resolve_pretrained_models_dir(self.resources_root) / "chinese-roberta-wwm-ext-large"
        return g2pw_dir, bert_dir

    def get(self, control=None, observer=None):
        """仅在中文 v2+ 文本前端需要时懒加载 PyTorch G2PW。"""
        if self._g2pw is not None:
            return self._g2pw

        with runtime_checkpoint(observer, RuntimePhase.TEXT_FRONTEND, "resources.g2pw", "TEXT_FRONTEND_FAILED", control):
            g2pw_dir, bert_dir = self._resolve_paths()
            g2pw_dtype = "float32"

            def _build():
                from text.g2pw import G2PWPinyin

                return G2PWPinyin(
                    model_dir=str(g2pw_dir),
                    model_source=str(bert_dir),
                    v_to_u=False,
                    neutral_tone_with_five=True,
                    device=self.device,
                    dtype=g2pw_dtype,
                    local_files_only=True,
                )

            try:
                if self._frontend_pool is not None and hasattr(self._frontend_pool, "acquire_g2pw") and g2pw_dir.is_dir() and bert_dir.is_dir():
                    self._pool_key, self._g2pw = self._frontend_pool.acquire_g2pw(
                        g2pw_dir=g2pw_dir,
                        bert_path=bert_dir,
                        device=self.device,
                        dtype=g2pw_dtype,
                        factory=_build,
                    )
                else:
                    self._g2pw = _build()
                emit(
                    observer,
                    RuntimeDiagnostic(
                        "success",
                        RuntimePhase.TEXT_FRONTEND,
                        "resources.g2pw.backend",
                        {"device": self.device, "dtype": g2pw_dtype},
                    ),
                )
            except RuntimeFailure:
                raise
            except (FileNotFoundError, ImportError) as exc:
                raise RuntimeFailure(
                    error_info(
                        "LANGUAGE_RESOURCE_MISSING",
                        checkpoint="resources.g2pw",
                        message="Required Chinese pronunciation resources are missing.",
                        control=control,
                    ),
                    exc,
                ) from exc
            except Exception as exc:
                if type(exc).__name__ == "OutOfMemoryError" or "out of memory" in str(exc).lower():
                    raise RuntimeFailure(
                        error_info(
                            "CUDA_OOM",
                            checkpoint="resources.g2pw",
                            message="There is not enough GPU memory for Chinese pronunciation.",
                            control=control,
                        ),
                        exc,
                    ) from exc
                raise RuntimeFailure(
                    error_info(
                        "TEXT_FRONTEND_FAILED",
                        checkpoint="resources.g2pw",
                        message="The Chinese pronunciation model could not be initialized.",
                        control=control,
                    ),
                    exc,
                ) from exc
        return self._g2pw

    def update_device(self, device: str, dtype: str = "float32") -> None:
        if device != self.device or dtype != self.dtype:
            self.release()
            self.device = device
            self.dtype = dtype

    def release(self) -> None:
        if self._pool_key is not None and self._frontend_pool is not None:
            self._frontend_pool.release_g2pw(self._pool_key)
            self._pool_key = None
        elif self._g2pw is not None:
            close_fn = getattr(self._g2pw, "close", None)
            if callable(close_fn):
                close_fn()
        self._g2pw = None


def _compute_zh_bert(norm_text: str, word2ph: list[int], tokenizer, bert_model, device: str):
    import torch

    inputs = tokenizer(norm_text, return_tensors="pt")
    inputs = {key: value.to(device) for key, value in inputs.items()}
    try:
        with torch.no_grad():
            hidden = bert_model(**inputs, output_hidden_states=True)["hidden_states"][-2][0].cpu()[1:-1]
        if hidden.shape[0] != len(word2ph):
            raise ValueError(f"BERT hidden length {hidden.shape[0]} != word2ph length {len(word2ph)}")
        return torch.cat([hidden[index].repeat(word2ph[index], 1) for index in range(len(word2ph))], dim=0).T
    finally:
        del inputs


def run_text_frontend(
    text: str,
    language: str,
    *,
    version: str,
    tokenizer,
    bert_model,
    device: str,
    dtype,
    resolution: LanguageResolution | None = None,
    primary_hint: str | None = None,
    g2pw_factory=None,
    language_service: LanguageResolutionService | None = None,
    enable_whole_sentence_bert: bool = False,
    checkpoint_prefix: str = "text",
    control=None,
    observer=None,
) -> TextFrontendOutput:
    """执行完整文本前端：语言解析 -> 逐 span G2P -> RoBERTa 特征提取。"""
    import torch

    from GPT_SoVITS.text import cleaned_text_to_sequence
    from GPT_SoVITS.text.cleaner import clean_text

    total_start = time.perf_counter()
    timings: dict[str, float] = {"language_ms": 0.0, "g2p_ms": 0.0, "bert_ms": 0.0}

    check_cancelled(control, f"{checkpoint_prefix}.start", observer)

    t_lang = time.perf_counter()
    if resolution is None:
        resolver = language_service or LanguageResolutionService()
        resolution = resolver.resolve(language, text, primary_hint=primary_hint, observer=observer)
    timings["language_ms"] = round((time.perf_counter() - t_lang) * 1000.0, 3)

    phones_all: list[int] = []
    bert_all: list[Any] = []
    norm_all: list[str] = []
    g2p_items: list[tuple[str, list[int], list[int] | None, str]] = []

    t_g2p = time.perf_counter()
    with runtime_checkpoint(observer, RuntimePhase.TEXT_FRONTEND, f"{checkpoint_prefix}.g2p", "TEXT_FRONTEND_FAILED", control):
        for span in resolution.spans:
            lang = span.language
            chunk = span.text
            if not chunk:
                continue
            if lang not in SUPPORTED_LANGUAGES:
                # 不支持语种已在解析层产出诊断，避免进入底层 cleaner.py 静默变空格或崩溃整篇作业
                logger.warning("Skipping unsupported language span lang=%s len=%d", lang, len(chunk))
                continue
            if lang == "zh" and version != "v1":
                if _is_g2pw_explicitly_disabled():
                    phones, word2ph, norm = clean_text(
                        chunk, lang, version, pinyin_converter=_PypinyinFallbackConverter()
                    )
                elif g2pw_factory is not None:
                    phones, word2ph, norm = clean_text(chunk, lang, version, pinyin_converter=g2pw_factory())
                else:
                    phones, word2ph, norm = clean_text(chunk, lang, version)
            else:
                phones, word2ph, norm = clean_text(chunk, lang, version)
            ids = cleaned_text_to_sequence(phones, version)
            g2p_items.append((lang, ids, word2ph, norm))
            phones_all.extend(ids)
            norm_all.append(norm)
        if not phones_all:
            raise ValueError("Text frontend produced no phones")
    timings["g2p_ms"] = round((time.perf_counter() - t_g2p) * 1000.0, 3)

    t_bert = time.perf_counter()
    with runtime_checkpoint(observer, RuntimePhase.TEXT_FRONTEND, f"{checkpoint_prefix}.bert", "TEXT_FRONTEND_FAILED", control):
        # 可选整句单次 RoBERTa（默认关闭，对齐失败自动回退逐 span BERT）
        zh_items = [(idx, norm, word2ph) for idx, (lang, _, word2ph, norm) in enumerate(g2p_items) if lang == "zh"]
        whole_bert_slices: dict[int, Any] | None = None
        if enable_whole_sentence_bert and len(zh_items) > 1:
            try:
                joined_norm = "".join(norm for _, norm, _ in zh_items)
                joined_w2p = [w for _, _, w2p in zh_items for w in (w2p or ())]
                whole_bert = _compute_zh_bert(joined_norm, joined_w2p, tokenizer, bert_model, device)
                offset = 0
                slices: dict[int, Any] = {}
                for idx, _, w2p in zh_items:
                    span_phones = sum(w2p or ())
                    slices[idx] = whole_bert[:, offset : offset + span_phones]
                    offset += span_phones
                if offset == whole_bert.shape[1]:
                    whole_bert_slices = slices
            except Exception:
                logger.warning("Whole-sentence BERT alignment failed; falling back to per-span BERT")
                whole_bert_slices = None

        for idx, (lang, ids, word2ph, norm) in enumerate(g2p_items):
            if lang == "zh":
                if whole_bert_slices is not None and idx in whole_bert_slices:
                    bert = whole_bert_slices[idx]
                else:
                    bert = _compute_zh_bert(norm, word2ph, tokenizer, bert_model, device)
            else:
                # 严守上游预训练分布：ja / en 的 BERT 特征填全 0
                bert = torch.zeros((1024, len(ids)), dtype=dtype)
            bert_all.append(bert)

        merged_bert = torch.cat(bert_all, dim=1).to(dtype)
        if merged_bert.shape[1] != len(phones_all):
            raise ValueError(f"BERT feature length {merged_bert.shape[1]} != phone count {len(phones_all)}")
    timings["bert_ms"] = round((time.perf_counter() - t_bert) * 1000.0, 3)
    timings["total_ms"] = round((time.perf_counter() - total_start) * 1000.0, 3)

    return TextFrontendOutput(
        phones=tuple(phones_all),
        bert=merged_bert,
        norm_text="".join(norm_all),
        resolution=resolution,
        timings=timings,
    )


__all__ = [
    "G2PWManager",
    "LanguageResolution",
    "LanguageResolutionService",
    "LanguageSpan",
    "TextFrontendOutput",
    "run_text_frontend",
]
