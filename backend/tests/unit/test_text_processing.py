import sys
from types import ModuleType

import pytest
import torch

from backend.app.inference.text_processing import (
    build_phones_and_bert_features,
    ensure_sentence_end,
    normalize_whitespace,
)


def test_normalize_whitespace_collapses_multiple_spaces():
    assert normalize_whitespace("hello   world") == "hello world"
    assert normalize_whitespace("  a   b  ") == "a b"


def test_ensure_sentence_end_delegates_to_prepare_render_text():
    assert ensure_sentence_end("你好", "zh") == "你好。"
    assert ensure_sentence_end("Hello world", "en") == "Hello world."
    assert ensure_sentence_end("Already done!", "en") == "Already done!"


def test_build_phones_and_bert_features_logs_stage_breakdown(monkeypatch):
    logged: list[tuple[str, tuple]] = []

    class _FakeLogger:
        def info(self, message, *args):
            logged.append(("info", (message, *args)))

        def debug(self, message, *args):
            logged.append(("debug", (message, *args)))

    fake_root = ModuleType("GPT_SoVITS")
    fake_text_package = ModuleType("GPT_SoVITS.text")
    fake_lang_segmenter_module = ModuleType("GPT_SoVITS.text.LangSegmenter")
    fake_cleaner_module = ModuleType("GPT_SoVITS.text.cleaner")

    class _FakeLangSegmenter:
        @staticmethod
        def getTexts(text, default_lang=None):
            del default_lang
            return [{"lang": "en", "text": text}]

    fake_lang_segmenter_module.LangSegmenter = _FakeLangSegmenter
    fake_text_package.cleaned_text_to_sequence = lambda phones, version: [len(phones), len(version)]
    fake_cleaner_module.clean_text = lambda text, lang, version: (["AA"], None, f"{text}:{lang}:{version}")
    fake_root.text = fake_text_package

    monkeypatch.setattr("backend.app.inference.text_processing.text_processing_logger", _FakeLogger())
    monkeypatch.setitem(sys.modules, "GPT_SoVITS", fake_root)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text", fake_text_package)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text.LangSegmenter", fake_lang_segmenter_module)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text.cleaner", fake_cleaner_module)

    phones, bert, norm_text = build_phones_and_bert_features(
        text="Hello world",
        language="en",
        version="v2",
        tokenizer=lambda *args, **kwargs: None,
        bert_model=None,
        device="cpu",
        is_half=False,
        return_norm_text=True,
    )

    assert phones == [1, 2]
    assert tuple(bert.shape) == (1024, 2)
    assert norm_text == "Hello world:en:v2"
    info_entries = [entry[1] for entry in logged if entry[0] == "info"]
    assert any(
        len(entry) == 5
        and entry[0] == "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}"
        and entry[1] == "module_imports"
        and entry[2] == "en"
        for entry in info_entries
    )
    assert any(
        len(entry) == 5
        and entry[0] == "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}"
        and entry[1] == "lang_segment"
        and entry[2] == "en"
        for entry in info_entries
    )
    assert any(
        len(entry) == 5
        and entry[0] == "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}"
        and entry[1] == "clean_text"
        and entry[2] == "en"
        and "word2ph_len=none" in entry[4]
        for entry in info_entries
    )
    assert any(
        len(entry) == 5
        and entry[0] == "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}"
        and entry[1] == "cleaned_text_to_sequence"
        and entry[2] == "en"
        for entry in info_entries
    )
    assert any(
        len(entry) == 5
        and entry[0] == "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}"
        and entry[1] == "bert_features"
        and entry[2] == "en"
        and "mode=zeros" in entry[4]
        for entry in info_entries
    )


def test_build_phones_and_bert_features_reports_stage_before_clean_text(monkeypatch):
    stage_events: list[tuple[str, str, str]] = []

    fake_root = ModuleType("GPT_SoVITS")
    fake_text_package = ModuleType("GPT_SoVITS.text")
    fake_lang_segmenter_module = ModuleType("GPT_SoVITS.text.LangSegmenter")
    fake_cleaner_module = ModuleType("GPT_SoVITS.text.cleaner")

    class _FakeLangSegmenter:
        @staticmethod
        def getTexts(text, default_lang=None):
            del default_lang
            return [{"lang": "en", "text": text}]

    def _fake_clean_text(text, lang, version):
        assert stage_events[-1][0] == "clean_text"
        assert stage_events[-1][1] == "en"
        assert "chunk_index=0" in stage_events[-1][2]
        return ["AA"], None, f"{text}:{lang}:{version}"

    fake_lang_segmenter_module.LangSegmenter = _FakeLangSegmenter
    fake_text_package.cleaned_text_to_sequence = lambda phones, version: [len(phones), len(version)]
    fake_cleaner_module.clean_text = _fake_clean_text
    fake_root.text = fake_text_package

    monkeypatch.setitem(sys.modules, "GPT_SoVITS", fake_root)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text", fake_text_package)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text.LangSegmenter", fake_lang_segmenter_module)
    monkeypatch.setitem(sys.modules, "GPT_SoVITS.text.cleaner", fake_cleaner_module)

    build_phones_and_bert_features(
        text="Hello world",
        language="en",
        version="v2",
        tokenizer=lambda *args, **kwargs: None,
        bert_model=None,
        device="cpu",
        is_half=False,
        return_norm_text=True,
        stage_reporter=lambda stage, language, detail: stage_events.append((stage, language, detail)),
    )

    assert [stage for stage, _, _ in stage_events[:4]] == [
        "module_imports",
        "lang_segment",
        "clean_text",
        "cleaned_text_to_sequence",
    ]
