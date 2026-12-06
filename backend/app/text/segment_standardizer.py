from __future__ import annotations

import string
from dataclasses import dataclass
from typing import Literal

from runtime.gsv.language import LanguageResolutionService

from backend.app.text.text_pipeline import (
    normalize_line_whitespace,
    prepare_render_text,
    split_text,
)


SupportedLanguage = Literal["zh", "ja", "en"]
ResolvedLanguage = Literal["zh", "ja", "en", "mixed", "unknown"]
LanguageDetectionSource = Literal["explicit", "auto"]

SHORT_NATURALNESS_RISK = "short_naturalness_risk"
LONG_EDIT_COST_RISK = "long_edit_cost_risk"
_NON_SPEECH_CHARACTERS = set(string.punctuation) | set("，。！？；：、（）【】《》“”‘’…·—")
_APPROX_CHARS_PER_SECOND = 5.0
_SHORT_SEGMENT_SECONDS = 3.0
_LONG_SEGMENT_SECONDS = 30.0
_SUPPORTED_LANGUAGES = {"zh", "ja", "en"}
_language_resolver = LanguageResolutionService()


@dataclass(frozen=True)
class SegmentStandardizationResult:
    text: str
    render_text: str
    detected_language: ResolvedLanguage
    inference_exclusion_reason: str
    risk_flags: list[str]

    @property
    def display_text(self) -> str:
        return self.text

    @property
    def raw_text(self) -> str:
        return self.text


@dataclass(frozen=True)
class SegmentLanguageMeta:
    detected_language: ResolvedLanguage
    inference_exclusion_reason: str


@dataclass(frozen=True)
class StandardizationBatchResult:
    segments: list[SegmentStandardizationResult]
    resolved_document_language: ResolvedLanguage
    language_detection_source: LanguageDetectionSource


@dataclass(frozen=True)
class StandardizationPreviewSegmentResult:
    order_key: int
    text: str
    detected_language: ResolvedLanguage | None
    inference_exclusion_reason: str | None
    warnings: list[str]


@dataclass(frozen=True)
class StandardizationPreviewResult:
    analysis_stage: Literal["light", "complete"]
    document_char_count: int
    total_segments: int
    next_cursor: int | None
    resolved_document_language: ResolvedLanguage | None
    language_detection_source: LanguageDetectionSource | None
    warnings: list[str]
    segments: list[StandardizationPreviewSegmentResult]


def standardize_segment_text(
    raw_text: str,
    text_language: str,
    *,
    detected_language: ResolvedLanguage | None = None,
    inference_exclusion_reason: str | None = None,
) -> SegmentStandardizationResult:
    text = normalize_line_whitespace(raw_text.replace("\r\n", " ").replace("\r", " ").replace("\n", " "))
    if not text:
        raise ValueError("Segment text must not be empty.")

    risk_flags = _derive_risk_flags(text)
    if detected_language is None or inference_exclusion_reason is None:
        language_meta = _resolve_single_segment_language_meta(text, text_language)
        detected_language = language_meta.detected_language
        inference_exclusion_reason = language_meta.inference_exclusion_reason

    render_lang = _resolve_render_language(text_language, detected_language)
    render_text = prepare_render_text(text, render_lang)
    return SegmentStandardizationResult(
        text=text,
        render_text=render_text,
        detected_language=detected_language,
        inference_exclusion_reason=inference_exclusion_reason,
        risk_flags=risk_flags,
    )


def standardize_segment_texts(raw_segments: list[str], text_language: str) -> StandardizationBatchResult:
    cleaned_segments = [
        normalize_line_whitespace(item.replace("\r\n", " ").replace("\r", " ").replace("\n", " "))
        for item in raw_segments
    ]
    segment_language_meta, resolved_document_language, detection_source = _resolve_batch_language_meta(
        cleaned_segments,
        text_language,
    )
    standardized_segments = [
        standardize_segment_text(
            text,
            text_language,
            detected_language=language_meta.detected_language,
            inference_exclusion_reason=language_meta.inference_exclusion_reason,
        )
        for text, language_meta in zip(cleaned_segments, segment_language_meta, strict=True)
    ]
    return StandardizationBatchResult(
        segments=standardized_segments,
        resolved_document_language=resolved_document_language,
        language_detection_source=detection_source,
    )


def build_standardization_preview(
    *,
    raw_text: str,
    text_language: str,
    segment_limit: int,
    cursor: int | None,
    include_language_analysis: bool,
) -> StandardizationPreviewResult:
    segments = split_text(raw_text)
    if not segments:
        raise ValueError("请输入有效文本")

    offset = cursor or 0
    if offset < 0:
        raise ValueError("cursor must be >= 0")
    if offset > len(segments):
        raise ValueError("cursor out of range")

    if include_language_analysis:
        batch = standardize_segment_texts(segments, text_language)
        resolved_document_language: ResolvedLanguage | None = batch.resolved_document_language
        language_detection_source: LanguageDetectionSource | None = batch.language_detection_source
        standardized_segments = batch.segments
        analysis_stage: Literal["light", "complete"] = "complete"
    else:
        standardized_segments = [standardize_segment_text(raw_segment, "unknown") for raw_segment in segments]
        resolved_document_language = None
        language_detection_source = None
        analysis_stage = "light"

    page = standardized_segments[offset:offset + segment_limit]
    next_cursor = offset + len(page)
    if next_cursor >= len(standardized_segments):
        next_cursor = None

    return StandardizationPreviewResult(
        analysis_stage=analysis_stage,
        document_char_count=len(normalize_line_whitespace(raw_text.replace("\r\n", " ").replace("\r", " ").replace("\n", " "))),
        total_segments=len(standardized_segments),
        next_cursor=next_cursor,
        resolved_document_language=resolved_document_language,
        language_detection_source=language_detection_source,
        warnings=[],
        segments=[
            StandardizationPreviewSegmentResult(
                order_key=offset + index,
                text=segment.text,
                detected_language=segment.detected_language if include_language_analysis else None,
                inference_exclusion_reason=segment.inference_exclusion_reason if include_language_analysis else None,
                warnings=list(segment.risk_flags),
            )
            for index, segment in enumerate(page, start=1)
        ],
    )


def build_segment_render_text(*, text: str, text_language: str) -> str:
    return prepare_render_text(text, text_language)


def _resolve_render_language(text_language: str, detected_language: ResolvedLanguage) -> str:
    normalized = (text_language or "").lower()
    if normalized in _SUPPORTED_LANGUAGES:
        return normalized
    if detected_language in _SUPPORTED_LANGUAGES:
        return detected_language
    return "auto"


def _resolve_single_segment_language_meta(text: str, text_language: str) -> SegmentLanguageMeta:
    language = (text_language or "").lower()
    if language not in _SUPPORTED_LANGUAGES | {"auto", "mixed"}:
        reason = "language_unresolved" if language in {"unknown", ""} else "unsupported_language"
        return SegmentLanguageMeta(detected_language="unknown", inference_exclusion_reason=reason)
    if not text.strip():
        return SegmentLanguageMeta(detected_language="unknown", inference_exclusion_reason="language_unresolved")
    resolution = _language_resolver.resolve(language, text)
    supported = all(span.language in _SUPPORTED_LANGUAGES for span in resolution.spans)
    detected = resolution.mode if supported else "unknown"
    return SegmentLanguageMeta(
        detected_language=detected,
        inference_exclusion_reason="none" if supported else "language_unresolved",
    )


def _resolve_batch_language_meta(
    raw_segments: list[str],
    text_language: str,
) -> tuple[list[SegmentLanguageMeta], ResolvedLanguage, LanguageDetectionSource]:
    metadata = [_resolve_single_segment_language_meta(text, text_language) for text in raw_segments]
    resolved = _resolve_document_language([item.detected_language for item in metadata])
    return metadata, resolved, "auto" if (text_language or "").lower() in {"auto", "mixed"} else "explicit"


def _resolve_document_language(detected_languages: list[ResolvedLanguage]) -> ResolvedLanguage:
    known = {language for language in detected_languages if language != "unknown"}
    if not known:
        return "unknown"
    return "mixed" if len(known) > 1 or "mixed" in known else next(iter(known))


def _derive_risk_flags(speech_text: str) -> list[str]:
    speech_char_count = sum(
        1
        for char in speech_text
        if not char.isspace() and char not in _NON_SPEECH_CHARACTERS
    )
    if speech_char_count <= 0:
        raise ValueError("Segment text must contain readable speech content.")

    approx_seconds = speech_char_count / _APPROX_CHARS_PER_SECOND
    risk_flags: list[str] = []
    if approx_seconds < _SHORT_SEGMENT_SECONDS:
        risk_flags.append(SHORT_NATURALNESS_RISK)
    if approx_seconds > _LONG_SEGMENT_SECONDS:
        risk_flags.append(LONG_EDIT_COST_RISK)
    return risk_flags
