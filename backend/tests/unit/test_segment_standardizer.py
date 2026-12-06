import backend.app.text.segment_standardizer as segment_standardizer
from backend.app.text.segment_standardizer import (
    build_segment_render_text,
    build_standardization_preview,
    standardize_segment_text,
    standardize_segment_texts,
)


def test_standardize_segment_text_auto_detects_en_for_single_segment():
    result = standardize_segment_text("Hello world!", "auto")

    assert result.text == "Hello world!"
    assert result.display_text == "Hello world!"
    assert result.render_text == "Hello world!"
    assert result.detected_language == "en"
    assert result.inference_exclusion_reason == "none"


def test_standardize_segment_text_preserves_display_and_computes_render_text():
    result = standardize_segment_text('真的么？！」', "zh")
    assert result.text == '真的么？！」'
    assert result.render_text == '真的么？！」'

    unpunctuated = standardize_segment_text('没有句末标点', "zh")
    assert unpunctuated.text == '没有句末标点'
    assert unpunctuated.render_text == '没有句末标点。'


def test_standardize_segment_text_marks_explicit_unsupported_language():
    result = standardize_segment_text("안녕하세요!", "ko")

    assert result.detected_language == "unknown"
    assert result.inference_exclusion_reason == "unsupported_language"


def test_standardize_segment_text_auto_uses_lang_segmenter(monkeypatch):
    calls: list[tuple[str, str]] = []

    class FakeLangSegmenter:
        @staticmethod
        def getTexts(text: str, default_lang: str = ""):
            calls.append((text, default_lang))
            return [{"lang": "en", "text": text}]

    monkeypatch.setattr(segment_standardizer._language_resolver, "_get_segmenter", lambda: FakeLangSegmenter)

    result = standardize_segment_text("Hello world!", "auto")

    assert result.detected_language == "en"
    assert calls == [("Hello world!", "")]


def test_standardize_segment_texts_auto_uses_lang_segmenter_for_batch_document_language(monkeypatch):
    calls: list[tuple[str, str]] = []

    class FakeLangSegmenter:
        @staticmethod
        def getTexts(text: str, default_lang: str = ""):
            calls.append((text, default_lang))
            if "Second" in text:
                return [{"lang": "en", "text": text}]
            return [{"lang": "zh", "text": text}]

    monkeypatch.setattr(segment_standardizer._language_resolver, "_get_segmenter", lambda: FakeLangSegmenter)

    batch = standardize_segment_texts(["第一句？！", "Second sentence!"], "auto")

    assert batch.resolved_document_language == "mixed"
    assert [segment.detected_language for segment in batch.segments] == ["zh", "en"]
    assert calls == [("第一句？！", ""), ("Second sentence!", "")]


def test_standardize_segment_text_auto_preserves_mixed_segment(monkeypatch):
    class FakeLangSegmenter:
        @staticmethod
        def getTexts(text: str, default_lang: str = ""):
            return [
                {"lang": "zh", "text": "今天开始 "},
                {"lang": "en", "text": "deploy API server。"},
            ]

    monkeypatch.setattr(segment_standardizer._language_resolver, "_get_segmenter", lambda: FakeLangSegmenter)

    result = standardize_segment_text("今天开始 deploy API server。", "auto")

    assert result.detected_language == "mixed"
    assert result.inference_exclusion_reason == "none"


def test_standardize_segment_text_auto_preserves_real_mixed_script_segment():
    result = standardize_segment_text("版本号是 v0.0.3，ready to ship 吗？", "auto")

    assert result.detected_language == "mixed"
    assert result.inference_exclusion_reason == "none"


def test_build_standardization_preview_splits_on_newline_without_rewriting_source_text():
    preview = build_standardization_preview(
        raw_text="厉声吩咐秘书不要来打扰他，\n然后抓起话筒“",
        text_language="zh",
        segment_limit=20,
        cursor=None,
        include_language_analysis=True,
    )

    assert [item.text for item in preview.segments] == [
        "厉声吩咐秘书不要来打扰他，",
        "然后抓起话筒“",
    ]


def test_build_segment_render_text_helper():
    assert build_segment_render_text(text="Hello world", text_language="en") == "Hello world."
    assert build_segment_render_text(text='真的么？！」', text_language="zh") == '真的么？！」'
