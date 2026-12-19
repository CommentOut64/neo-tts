from backend.app.text.text_pipeline import (
    is_abbreviation_dot_at,
    is_decimal_dot_at,
    normalize_line_whitespace,
    prepare_render_text,
    split_text,
    strip_trailing_punctuation,
)


def test_normalize_line_whitespace_collapses_horizontal_spaces():
    assert normalize_line_whitespace("  hello   world\t!  ") == "hello world !"


def test_split_text_forces_split_on_newline_without_punctuation():
    raw = "第一行没有标点\n\n第二行也没有标点\r\n第三行继续"
    assert split_text(raw) == [
        "第一行没有标点",
        "第二行也没有标点",
        "第三行继续",
    ]


def test_split_text_handles_strong_punctuation_and_closers():
    raw = '他说：“真的吗？！”然后转身离开。“好吧。”'
    assert split_text(raw) == [
        "他说：“真的吗？！”",
        "然后转身离开。",
        "“好吧。”",
    ]


def test_split_text_preserves_decimals_and_english_abbreviations():
    raw = "Dr. Smith paid 3.14 dollars in the U.S. Next sentence starts here."
    assert split_text(raw) == [
        "Dr. Smith paid 3.14 dollars in the U.S. Next sentence starts here.",
    ]

    raw2 = "The price is 3.14. Next sentence."
    assert split_text(raw2) == [
        "The price is 3.14.",
        "Next sentence.",
    ]
    assert is_decimal_dot_at("3.14", 1) is True
    assert is_abbreviation_dot_at("Dr. Smith", 2) is True


def test_split_text_soft_splits_long_segment_at_weak_punctuation():
    raw = (
        "这是一段非常长的中文台词前半部分，中间包含了很多修饰和说明性的内容，"
        "并且继续延伸到后半部分，最终才迎来句号。"
    )
    segments = split_text(raw, soft_max_chars=30, hard_max_chars=80)
    assert len(segments) >= 2
    assert all(len(item) <= 35 for item in segments)
    assert "".join(segments) == raw


def test_split_text_hard_splits_unpunctuated_long_segment():
    raw = "这是一段完全没有任何标点符号的超长连续文本用来验证硬切分兜底能力绝对不会因为整段没有标点而把全部内容塞进单次推理造成显存溢出"
    segments = split_text(raw, soft_max_chars=20, hard_max_chars=25)
    assert len(segments) >= 3
    assert all(len(item) <= 25 for item in segments)
    assert "".join(segments) == raw


def test_split_text_hard_splits_english_at_word_boundary():
    raw = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    segments = split_text(raw, soft_max_chars=12, hard_max_chars=12)
    assert len(segments) >= 2
    assert " ".join(segments) == raw


def test_prepare_render_text_appends_period_only_when_missing_without_mutating_source():
    source = "没有标点的一行"
    assert prepare_render_text(source, "zh") == "没有标点的一行。"
    assert prepare_render_text(source, "ja") == "没有标点的一行。"
    assert prepare_render_text("Hello world", "en") == "Hello world."
    assert source == "没有标点的一行"

    assert prepare_render_text("Already done!", "en") == "Already done!"
    assert prepare_render_text("真的吗？！", "zh") == "真的吗？！"
    assert prepare_render_text("他说“好吧。”", "zh") == "他说“好吧。”"
    assert prepare_render_text("他说“好吧”", "zh") == "他说“好吧”。"


def test_strip_trailing_punctuation_removes_terminal_and_closers():
    assert strip_trailing_punctuation("真的吗？！") == "真的吗"
    assert strip_trailing_punctuation("他说“好吧。”") == "他说“好吧"
    assert strip_trailing_punctuation("Hello...") == "Hello"
    assert strip_trailing_punctuation("没有标点") == "没有标点"
