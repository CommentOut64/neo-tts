from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from .diagnostics import runtime_entrypoint
from .errors import RuntimeDiagnostic, RuntimeFailure, RuntimePhase, emit, error_info

SUPPORTED_LANGUAGES = frozenset({"zh", "ja", "en"})


def resolve_pretrained_models_dir(resources_root: str | Path) -> Path:
    """Locate the ``pretrained_models`` directory for auxiliary models.

    Prefers the packaged ``NEO_TTS_PRETRAINED_MODELS_ROOT`` (the pretrained-models
    layer), which may point either at the ``pretrained_models`` directory itself or
    at its parent package root. Falls back to ``<resources_root>/pretrained_models``
    for development layouts where the models sit next to the app-core sources.
    """
    configured = os.environ.get("NEO_TTS_PRETRAINED_MODELS_ROOT", "").strip()
    if configured:
        base = Path(configured).expanduser()
        return base if base.name == "pretrained_models" else base / "pretrained_models"
    return Path(resources_root) / "pretrained_models"


@dataclass(frozen=True, slots=True)
class LanguageSpan:
    text: str
    language: str


@dataclass(frozen=True, slots=True)
class LanguageResolution:
    mode: str
    spans: tuple[LanguageSpan, ...]
    fallback: str | None = None
    source_text: str | None = field(default=None, repr=False, compare=False)
    declared_language: str | None = field(default=None, compare=False)
    primary_hint: str | None = field(default=None, compare=False)
    unsupported_languages: tuple[str, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "spans", tuple(self.spans))
        object.__setattr__(self, "unsupported_languages", tuple(self.unsupported_languages))

    @property
    def mixed(self) -> bool:
        supported = {span.language for span in self.spans if span.language in SUPPORTED_LANGUAGES}
        return len(supported) > 1

    @property
    def inference_language(self) -> str:
        if self.fallback == "auto" or self.mode in {"mixed", "unknown"}:
            return "auto"
        return self.mode

    def matches(self, declared_language: str, text: str, *, primary_hint: str | None = None) -> bool:
        content = " ".join(text.split())
        norm_hint = _normalize_primary_hint(primary_hint)
        return (
            self.source_text == content
            and self.declared_language == (declared_language or "auto").lower()
            and self.primary_hint == norm_hint
            and re.sub(r"\s", "", "".join(span.text for span in self.spans)) == re.sub(r"\s", "", content)
        )


_HAN = re.compile(r"[\u3400-\u9fff]")
_KANA = re.compile(r"[\u3040-\u30ff]")
_LATIN = re.compile(r"[A-Za-z]")
_HANGUL = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_UNSUPPORTED_SCRIPT = re.compile(
    r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af"  # Hangul
    r"\u0400-\u04ff"  # Cyrillic
    r"\u0600-\u06ff"  # Arabic
    r"\u0e00-\u0e7f]"  # Thai
)
# 常见简体中文特有高频字与日文和制/新字体高频特征字（用于孤立纯汉字消歧）
_SIMPLIFIED_ZH_HINTS = frozenset("这那为们说个国学时间来对还会过发样后里么点请您谢谢帮给把让被从给着吗呢吧啊哦")
_JAPANESE_KANJI_HINTS = frozenset("駅図広沢渋斎桜滝辺働込畑辻枠峠笹榊")

_LANG_ALIAS_MAP = {
    "zh": "zh",
    "zh-cn": "zh",
    "zh-tw": "zh",
    "zh-hk": "zh",
    "yue": "zh",
    "wuu": "zh",
    "ja": "ja",
    "en": "en",
}

_SEGMENTER_LOCK = threading.RLock()


def _normalize_primary_hint(primary_hint: str | None) -> str | None:
    if not primary_hint:
        return None
    norm = primary_hint.strip().lower()
    return norm if norm in {"zh", "ja"} else None


def _has_speech_script(text: str) -> bool:
    return bool(_HAN.search(text) or _KANA.search(text) or _LATIN.search(text) or _UNSUPPORTED_SCRIPT.search(text))


def _disambiguate_han_chunk(text: str, *, left_lang: str | None, right_lang: str | None, primary_hint: str | None) -> str:
    # 1. 紧邻假名（ja span）优先归 ja
    if left_lang == "ja" or right_lang == "ja":
        return "ja"
    # 2. 简体 / 和制汉字特征
    zh_score = sum(1 for ch in text if ch in _SIMPLIFIED_ZH_HINTS)
    ja_score = sum(1 for ch in text if ch in _JAPANESE_KANJI_HINTS)
    if ja_score > zh_score:
        return "ja"
    if zh_score > ja_score:
        return "zh"
    # 3. 参考音频语言偏置（仅限 zh/ja）
    if primary_hint in {"zh", "ja"}:
        return primary_hint
    # 4. 兜底 zh
    return "zh"


def _merge_spans(spans: list[LanguageSpan]) -> tuple[LanguageSpan, ...]:
    merged: list[LanguageSpan] = []
    for span in spans:
        if not span.text:
            continue
        if merged and merged[-1].language == span.language:
            merged[-1] = LanguageSpan(merged[-1].text + span.text, span.language)
        else:
            merged.append(span)
    return tuple(merged)


class LanguageResolutionService:
    def __init__(self, resources_root: str | None = None) -> None:
        self._resources_root = Path(resources_root) if resources_root else Path(__file__).resolve().parents[2]
        self._detector = None

    def close(self) -> None:
        with _SEGMENTER_LOCK:
            self._detector = None

    def resolve_or_reuse(
        self,
        declared_language: str,
        text: str,
        resolution=None,
        *,
        primary_hint: str | None = None,
        observer=None,
    ) -> LanguageResolution:
        if resolution is None or not resolution.matches(declared_language, text, primary_hint=primary_hint):
            return self.resolve(declared_language, text, primary_hint=primary_hint, observer=observer)
        if resolution.fallback == "auto":
            emit(observer, RuntimeDiagnostic("language_fallback", RuntimePhase.TEXT_FRONTEND, "language.resolve", {"language_fallback": "auto"}))
        return resolution

    @runtime_entrypoint(RuntimePhase.TEXT_FRONTEND, "language.resolve", "TEXT_FRONTEND_FAILED")
    def resolve(
        self,
        declared_language: str,
        text: str,
        *,
        strict: bool = False,
        primary_hint: str | None = None,
        observer=None,
    ) -> LanguageResolution:
        content = " ".join(text.split())
        if not content:
            raise RuntimeFailure(error_info("TEXT_EMPTY", checkpoint="language.resolve", message="Text is empty."))
        declared = (declared_language or "auto").lower()
        hint = _normalize_primary_hint(primary_hint)

        has_han = bool(_HAN.search(content))
        has_kana = bool(_KANA.search(content))
        has_latin = bool(_LATIN.search(content))
        has_unsupported = bool(_UNSUPPORTED_SCRIPT.search(content))

        # 1. declared == "en" 遇汉字或假名：strict 报错，否则自动 fallback 到 auto
        if declared == "en" and (has_han or has_kana):
            if strict:
                raise RuntimeFailure(error_info("MIXED_LANGUAGE_REQUIRES_AUTO", checkpoint="language.resolve", message="English mode cannot process mixed-language text."))
            resolution = replace(
                self.resolve("auto", content, strict=False, primary_hint=hint, observer=observer),
                fallback="auto",
                declared_language=declared,
            )
            emit(observer, RuntimeDiagnostic("language_fallback", RuntimePhase.TEXT_FRONTEND, "language.resolve", {"language_fallback": "auto"}))
            return resolution

        # 2. declared == "zh" 遇假名：自动 fallback 到 auto 并记录诊断
        if declared == "zh" and has_kana:
            resolution = replace(
                self.resolve("auto", content, strict=False, primary_hint=hint, observer=observer),
                fallback="auto",
                declared_language=declared,
            )
            emit(observer, RuntimeDiagnostic("language_fallback", RuntimePhase.TEXT_FRONTEND, "language.resolve", {"language_fallback": "auto"}))
            return resolution

        # 3. 单一无歧义脚本快速路径（不触发外部切分器）
        if not has_unsupported:
            if declared == "en" and not has_han and not has_kana:
                return LanguageResolution("en", (LanguageSpan(content, "en"),), source_text=content, declared_language=declared, primary_hint=hint)
            if declared in {"zh", "ja"} and not (has_latin and (has_han or has_kana)):
                target_lang = "en" if (has_latin and not has_han and not has_kana) else declared
                return LanguageResolution(target_lang, (LanguageSpan(content, target_lang),), source_text=content, declared_language=declared, primary_hint=hint)
            if declared == "auto":
                if has_kana and not has_han and not has_latin:
                    return LanguageResolution("ja", (LanguageSpan(content, "ja"),), source_text=content, declared_language=declared, primary_hint=hint)
                if not has_han and not has_kana and not has_latin:
                    # 纯符号/数字/emoji：兜底至 primary_hint 或 zh
                    fallback_lang = hint or "zh"
                    return LanguageResolution(fallback_lang, (LanguageSpan(content, fallback_lang),), source_text=content, declared_language=declared, primary_hint=hint)

        # 4. 始终传 default_lang="" 给 LangSegmenter，避免覆写非英文块
        raw_spans = self._official_spans(content, "")
        spans, unsupported_tags = self._converge_spans(
            raw_spans or (LanguageSpan(content, "x"),),
            declared=declared,
            primary_hint=hint,
        )
        if unsupported_tags:
            emit(
                observer,
                RuntimeDiagnostic(
                    "unsupported_language",
                    RuntimePhase.TEXT_FRONTEND,
                    "language.resolve",
                    {"count": str(len(unsupported_tags))},
                ),
            )
        if re.sub(r"\s", "", "".join(span.text for span in spans)) != re.sub(r"\s", "", content):
            raise RuntimeFailure(error_info("TEXT_FRONTEND_FAILED", checkpoint="language.resolve", message="Language segmentation did not preserve the input text."))

        langs = {item.language for item in spans}
        if langs == {"unknown"}:
            mode = "unknown"
        elif len(langs - {"unknown"}) > 1:
            mode = "mixed"
        elif len(langs - {"unknown"}) == 1:
            mode = next(iter(langs - {"unknown"}))
        else:
            mode = "unknown"

        return LanguageResolution(
            mode,
            spans,
            source_text=content,
            declared_language=declared,
            primary_hint=hint,
            unsupported_languages=unsupported_tags,
        )

    def _converge_spans(
        self,
        raw_spans: tuple[LanguageSpan, ...],
        *,
        declared: str,
        primary_hint: str | None,
    ) -> tuple[tuple[LanguageSpan, ...], tuple[str, ...]]:
        """将切分器输出确定性收敛到 {'zh', 'ja', 'en'}（不支持语种标为 'unknown'）。"""
        unsupported_tags: list[str] = []
        tagged: list[tuple[str, str]] = []

        for span in raw_spans:
            chunk = span.text
            if not chunk:
                continue
            raw_lang = (span.language or "x").lower()

            # 纯符号/空白/数字/emoji 暂标为 "__punct__"，随后附着到相邻合法 span
            if not _has_speech_script(chunk):
                tagged.append((chunk, "__punct__"))
                continue

            # 真正包含不支持脚本（韩文谚文/西里尔/阿拉伯/泰文）且无三语脚本
            if _UNSUPPORTED_SCRIPT.search(chunk) and not (_HAN.search(chunk) or _KANA.search(chunk) or _LATIN.search(chunk)):
                tag = "ko" if _HANGUL.search(chunk) else (raw_lang if raw_lang != "x" else "unsupported")
                if tag not in unsupported_tags:
                    unsupported_tags.append(tag)
                tagged.append((chunk, "unknown"))
                continue

            # declared in {"zh", "ja"} 且无跨脚本冲突：仅保留 en，其余归 declared
            if declared in {"zh", "ja"}:
                if raw_lang == "en" and _LATIN.search(chunk) and not _HAN.search(chunk) and not _KANA.search(chunk):
                    tagged.append((chunk, "en"))
                else:
                    tagged.append((chunk, declared))
                continue

            # auto 模式三语收敛
            mapped = _LANG_ALIAS_MAP.get(raw_lang)
            if mapped == "en":
                tagged.append((chunk, "en"))
            elif mapped == "ja":
                # 若仅含汉字不含假名，视作待消歧的纯汉字块（防止短中文被 fast_langdetect 误判为 ja）
                if _KANA.search(chunk):
                    tagged.append((chunk, "ja"))
                elif _HAN.search(chunk):
                    tagged.append((chunk, "__han__"))
                else:
                    tagged.append((chunk, "ja"))
            elif mapped == "zh":
                if _KANA.search(chunk):
                    tagged.append((chunk, "ja"))
                elif _HAN.search(chunk) and primary_hint == "ja" and len(re.sub(r"\s", "", chunk)) <= 4 and not any(ch in _SIMPLIFIED_ZH_HINTS for ch in chunk):
                    tagged.append((chunk, "__han__"))
                else:
                    tagged.append((chunk, "zh"))
            elif raw_lang == "ko":
                # 屏蔽 ko 误识别：无韩文谚文时按纯汉字/英文处理
                if _HANGUL.search(chunk):
                    if "ko" not in unsupported_tags:
                        unsupported_tags.append("ko")
                    tagged.append((chunk, "unknown"))
                elif _KANA.search(chunk):
                    tagged.append((chunk, "ja"))
                elif _HAN.search(chunk):
                    tagged.append((chunk, "__han__"))
                elif _LATIN.search(chunk):
                    tagged.append((chunk, "en"))
                else:
                    tagged.append((chunk, "__punct__"))
            else:
                # raw_lang == "x" 或其他未知语言
                if _KANA.search(chunk):
                    tagged.append((chunk, "ja"))
                elif _HAN.search(chunk):
                    tagged.append((chunk, "__han__"))
                elif _LATIN.search(chunk) and not _UNSUPPORTED_SCRIPT.search(chunk):
                    tagged.append((chunk, "en"))
                else:
                    if raw_lang not in {"x", "unknown", ""}:
                        if raw_lang not in unsupported_tags:
                            unsupported_tags.append(raw_lang)
                    tagged.append((chunk, "unknown"))

        # 第一轮：解析 __han__（参考左右相邻已知语种）
        resolved: list[tuple[str, str]] = list(tagged)
        for idx, (chunk, lang) in enumerate(resolved):
            if lang != "__han__":
                continue
            left_lang = next((l for _, l in reversed(resolved[:idx]) if l in SUPPORTED_LANGUAGES), None)
            right_lang = next((l for _, l in resolved[idx + 1 :] if l in SUPPORTED_LANGUAGES), None)
            resolved[idx] = (
                chunk,
                _disambiguate_han_chunk(chunk, left_lang=left_lang, right_lang=right_lang, primary_hint=primary_hint),
            )

        # 第二轮：将 __punct__ 附着到相邻合法 span
        final_spans: list[LanguageSpan] = []
        for idx, (chunk, lang) in enumerate(resolved):
            if lang != "__punct__":
                final_spans.append(LanguageSpan(chunk, lang))
                continue
            target_lang = next((s.language for s in reversed(final_spans) if s.language in SUPPORTED_LANGUAGES), None)
            if target_lang is None:
                target_lang = next((l for _, l in resolved[idx + 1 :] if l in SUPPORTED_LANGUAGES), None)
            if target_lang is None:
                target_lang = primary_hint or "zh"
            final_spans.append(LanguageSpan(chunk, target_lang))

        return _merge_spans(final_spans), tuple(unsupported_tags)

    @staticmethod
    def _get_segmenter():
        from GPT_SoVITS.text.LangSegmenter import LangSegmenter

        return LangSegmenter

    def _official_spans(self, text: str, default_language: str = "") -> tuple[LanguageSpan, ...]:
        cache_dir = resolve_pretrained_models_dir(self._resources_root) / "fast_langdetect"
        if not (cache_dir / "lid.176.bin").is_file():
            raise RuntimeFailure(error_info("LANGUAGE_RESOURCE_MISSING", checkpoint="language.resources", message="The language detection model is missing."))
        try:
            segmenter = self._get_segmenter()
            from fast_langdetect import infer

            # The official splitter uses fast_langdetect's singleton. Keep its
            # resource selection scoped to this call, including concurrent runtimes.
            with _SEGMENTER_LOCK:
                if self._detector is None:
                    self._detector = infer.LangDetector(infer.LangDetectConfig(cache_dir=str(cache_dir)))
                previous = infer._default_detector
                try:
                    infer._default_detector = self._detector
                    items = segmenter.getTexts(text, default_lang=default_language)
                finally:
                    infer._default_detector = previous
            return tuple(
                LanguageSpan(str(item["text"]), str(item.get("lang", "unknown")))
                for item in items if item.get("text")
            )
        except (ImportError, FileNotFoundError) as exc:
            raise RuntimeFailure(error_info("LANGUAGE_RESOURCE_MISSING", checkpoint="language.resources", message="A language frontend resource is missing."), exc) from exc
        except RuntimeFailure:
            raise
        except Exception as exc:
            raise RuntimeFailure(error_info("TEXT_FRONTEND_FAILED", checkpoint="language.resolve", message="Language detection failed."), exc) from exc
