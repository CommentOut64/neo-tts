from __future__ import annotations

import re
import time

from backend.app.core.logging import get_logger
from backend.app.text.text_pipeline import (
    is_decimal_dot_at,
    normalize_line_whitespace,
    prepare_render_text,
)

text_processing_logger = get_logger("text_processing")


def _log_phones_and_bert_stage(*, stage: str, language: str, started: float, detail: str) -> None:
    text_processing_logger.info(
        "phones_and_bert stage={} language={} elapsed_ms={:.2f} detail={}",
        stage,
        language,
        (time.perf_counter() - started) * 1000,
        detail,
    )


def _report_phones_and_bert_stage(
    stage_reporter,
    *,
    stage: str,
    language: str,
    detail: str,
) -> None:
    if callable(stage_reporter):
        stage_reporter(stage, language, detail)


def normalize_whitespace(text: str) -> str:
    return normalize_line_whitespace(text)


def ensure_sentence_end(text: str, language: str) -> str:
    return prepare_render_text(text, language)


def compute_effective_margin_frame_count(
    *,
    decoder_frame_count: int,
    requested_margin_frame_count: int,
    min_core_frame_count: int = 10,
) -> int:
    if decoder_frame_count <= 0 or requested_margin_frame_count <= 0:
        return 0
    return min(requested_margin_frame_count, max((decoder_frame_count - min_core_frame_count) // 2, 0))


def build_phones_and_bert_features(
    text: str,
    language: str,
    version: str,
    tokenizer,
    bert_model,
    device: str,
    is_half: bool,
    default_lang: str | None = None,
    return_norm_text: bool = False,
    stage_reporter=None,
):
    import torch

    stage_started = time.perf_counter()
    _report_phones_and_bert_stage(
        stage_reporter,
        stage="module_imports",
        language=language,
        detail="return_norm_text={}".format(return_norm_text),
    )
    from GPT_SoVITS.text import cleaned_text_to_sequence
    from GPT_SoVITS.text.LangSegmenter import LangSegmenter
    from GPT_SoVITS.text.cleaner import clean_text
    _log_phones_and_bert_stage(
        stage="module_imports",
        language=language,
        started=stage_started,
        detail="return_norm_text={}".format(return_norm_text),
    )

    normalized_text = re.sub(r" {2,}", " ", text)
    textlist: list[str] = []
    langlist: list[str] = []

    stage_started = time.perf_counter()
    _report_phones_and_bert_stage(
        stage_reporter,
        stage="lang_segment",
        language=language,
        detail="text_len={}".format(len(normalized_text)),
    )
    if language == "all_zh":
        for item in LangSegmenter.getTexts(normalized_text, "zh"):
            langlist.append(item["lang"])
            textlist.append(item["text"])
    elif language == "all_yue":
        for item in LangSegmenter.getTexts(normalized_text, "zh"):
            if item["lang"] == "zh":
                item["lang"] = "yue"
            langlist.append(item["lang"])
            textlist.append(item["text"])
    elif language == "all_ja":
        for item in LangSegmenter.getTexts(normalized_text, "ja"):
            langlist.append(item["lang"])
            textlist.append(item["text"])
    elif language == "all_ko":
        for item in LangSegmenter.getTexts(normalized_text, "ko"):
            langlist.append(item["lang"])
            textlist.append(item["text"])
    elif language == "en":
        langlist.append("en")
        textlist.append(normalized_text)
    elif language == "auto":
        for item in LangSegmenter.getTexts(normalized_text, default_lang=default_lang):
            langlist.append(item["lang"])
            textlist.append(item["text"])
    elif language == "auto_yue":
        for item in LangSegmenter.getTexts(normalized_text, default_lang=default_lang):
            if item["lang"] == "zh":
                item["lang"] = "yue"
            langlist.append(item["lang"])
            textlist.append(item["text"])
    else:
        for item in LangSegmenter.getTexts(normalized_text):
            if langlist:
                same_lang_group = (item["lang"] == "en" and langlist[-1] == "en") or (
                    item["lang"] != "en" and langlist[-1] != "en"
                )
                if same_lang_group:
                    textlist[-1] += item["text"]
                    continue
            if item["lang"] == "en":
                langlist.append(item["lang"])
            else:
                langlist.append(language.replace("all_", ""))
            textlist.append(item["text"])
    _log_phones_and_bert_stage(
        stage="lang_segment",
        language=language,
        started=stage_started,
        detail="chunks={} langs={} text_len={}".format(
            len(textlist),
            ",".join(langlist),
            len(normalized_text),
        ),
    )

    phones_list: list[list[int]] = []
    bert_list: list[torch.Tensor] = []
    norm_text_list: list[str] = []
    target_dtype = torch.float16 if is_half else torch.float32

    for index, current_text in enumerate(textlist):
        lang = langlist[index]
        stage_started = time.perf_counter()
        _report_phones_and_bert_stage(
            stage_reporter,
            stage="clean_text",
            language=lang,
            detail="chunk_index={} text_len={}".format(index, len(current_text)),
        )
        phones, word2ph, norm_text = clean_text(current_text, lang, version)
        word2ph_len_detail = len(word2ph) if word2ph is not None else "none"
        _log_phones_and_bert_stage(
            stage="clean_text",
            language=lang,
            started=stage_started,
            detail="chunk_index={} text_len={} norm_text_len={} word2ph_len={}".format(
                index,
                len(current_text),
                len(norm_text),
                word2ph_len_detail,
            ),
        )
        stage_started = time.perf_counter()
        _report_phones_and_bert_stage(
            stage_reporter,
            stage="cleaned_text_to_sequence",
            language=lang,
            detail="chunk_index={} phone_count={}".format(index, len(phones)),
        )
        phones = cleaned_text_to_sequence(phones, version)
        _log_phones_and_bert_stage(
            stage="cleaned_text_to_sequence",
            language=lang,
            started=stage_started,
            detail="chunk_index={} phone_count={}".format(index, len(phones)),
        )
        norm_text_list.append(norm_text)

        if lang in ["zh", "yue"]:
            stage_started = time.perf_counter()
            _report_phones_and_bert_stage(
                stage_reporter,
                stage="bert_features",
                language=lang,
                detail="chunk_index={} mode=bert".format(index),
            )
            with torch.no_grad():
                inputs = tokenizer(norm_text, return_tensors="pt")
                for key in inputs:
                    inputs[key] = inputs[key].to(device)
                result = bert_model(**inputs, output_hidden_states=True)
                hidden = torch.cat(result["hidden_states"][-3:-2], -1)[0].cpu()[1:-1]
            phone_level_feature = []
            for word_index in range(len(word2ph)):
                phone_level_feature.append(hidden[word_index].repeat(word2ph[word_index], 1))
            bert = torch.cat(phone_level_feature, dim=0).T
            _log_phones_and_bert_stage(
                stage="bert_features",
                language=lang,
                started=stage_started,
                detail="chunk_index={} mode=bert bert_shape={}".format(index, tuple(bert.shape)),
            )
        else:
            stage_started = time.perf_counter()
            _report_phones_and_bert_stage(
                stage_reporter,
                stage="bert_features",
                language=lang,
                detail="chunk_index={} mode=zeros".format(index),
            )
            bert = torch.zeros((1024, len(phones)), dtype=target_dtype)
            _log_phones_and_bert_stage(
                stage="bert_features",
                language=lang,
                started=stage_started,
                detail="chunk_index={} mode=zeros bert_shape={}".format(index, tuple(bert.shape)),
            )

        phones_list.append(phones)
        bert_list.append(bert)

    bert = torch.cat(bert_list, dim=1).to(target_dtype)
    phones = sum(phones_list, [])
    if return_norm_text:
        return phones, bert, "".join(norm_text_list)
    return phones, bert
