from __future__ import annotations

import re

CLOSER_CHARACTERS = frozenset(
    ('”', "’", '"', "'", ")", "）", "]", "】", ">", "》", "」", "』", "〉", "〕", "｝", "｠")
)
TERMINAL_END_CHARACTERS = frozenset("。！？.!?…")
_STRONG_PUNCTUATION = frozenset("。！？!?；;")
_WEAK_PUNCTUATION = frozenset("，,、：:")
_NON_SPEECH_CHARACTERS = (
    CLOSER_CHARACTERS
    | TERMINAL_END_CHARACTERS
    | _STRONG_PUNCTUATION
    | _WEAK_PUNCTUATION
    | frozenset("~～—-·_@#%^&*+=|\\/<>《》【】（）()[]{}\"'` \t\r\n")
)
_ENGLISH_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "etc",
        "inc",
        "ltd",
        "corp",
        "fig",
        "no",
        "vol",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)
_INITIALISM_RE = re.compile(r"(?:^|[^A-Za-z0-9])(?:[A-Za-z]\.){1,}[A-Za-z]$")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
_HORIZONTAL_SPACE_RE = re.compile(r"[ \t\f\v]+")


def normalize_line_whitespace(text: str) -> str:
    return _HORIZONTAL_SPACE_RE.sub(" ", text).strip()


def is_decimal_dot_at(text: str, index: int) -> bool:
    return (
        0 < index < len(text) - 1
        and text[index] == "."
        and text[index - 1].isdigit()
        and text[index + 1].isdigit()
    )


def is_abbreviation_dot_at(text: str, index: int) -> bool:
    if index < 0 or index >= len(text) or text[index] != ".":
        return False
    # 点号后紧跟字母或数字（如 U.S. 内部点、版本号 v0.0.3、域名），不作为句子切分点
    if index + 1 < len(text) and text[index + 1].isalnum():
        return True

    prefix = text[:index]
    if _INITIALISM_RE.search(prefix):
        return True

    word_start = index
    while word_start > 0 and prefix[word_start - 1].isalpha():
        word_start -= 1
    token = prefix[word_start:index]
    if not token:
        return False
    if token.lower() in _ENGLISH_ABBREVIATIONS:
        return True
    # 单个大写字母人名缩写（如 "J. K. Rowling"），后随空白和大写字母时不切分
    if len(token) == 1 and token.isupper() and (word_start == 0 or not prefix[word_start - 1].isalnum()):
        cursor = index + 1
        while cursor < len(text) and text[cursor] in " \t":
            cursor += 1
        if cursor > index + 1 and cursor < len(text) and text[cursor].isupper():
            return True
    return False


def _has_speech_content(text: str) -> bool:
    return any(char not in _NON_SPEECH_CHARACTERS and not char.isspace() for char in text)


def _consume_trailing_closers(text: str, start_index: int) -> int:
    end = start_index
    cursor = start_index
    while cursor < len(text):
        ws_cursor = cursor
        while ws_cursor < len(text) and text[ws_cursor] in " \t":
            ws_cursor += 1
        if ws_cursor < len(text) and text[ws_cursor] in CLOSER_CHARACTERS:
            cursor = ws_cursor + 1
            end = cursor
            continue
        break
    return end


def _match_strong_boundary_end(text: str, index: int) -> int | None:
    char = text[index]
    if char == "…":
        end = index + 1
        while end < len(text) and text[end] == "…":
            end += 1
        return _consume_trailing_closers(text, end)

    if text.startswith("...", index):
        end = index + 3
        while end < len(text) and text[end] == ".":
            end += 1
        return _consume_trailing_closers(text, end)

    if char in _STRONG_PUNCTUATION:
        end = index + 1
        while end < len(text) and text[end] in _STRONG_PUNCTUATION:
            end += 1
        return _consume_trailing_closers(text, end)

    if char == ".":
        if is_decimal_dot_at(text, index) or is_abbreviation_dot_at(text, index):
            return None
        next_pos = index + 1
        if next_pos == len(text) or text[next_pos].isspace() or text[next_pos] in CLOSER_CHARACTERS:
            return _consume_trailing_closers(text, next_pos)
    return None


def _split_line_by_strong_punctuation(line: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    index = 0
    while index < len(line):
        boundary_end = _match_strong_boundary_end(line, index)
        if boundary_end is None:
            index += 1
            continue
        piece = line[start:boundary_end].strip()
        if piece:
            pieces.append(piece)
        start = boundary_end
        while start < len(line) and line[start].isspace():
            start += 1
        index = start

    tail = line[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces


def _effective_length(text: str) -> int:
    # 中文/日文等非 ASCII 字符按 1 单位计；英文等 ASCII 词按 2 单位折算（约 30 词对应 60 字软上限）
    ascii_spans = [(m.start(), m.end()) for m in _ASCII_WORD_RE.finditer(text)]
    if not ascii_spans:
        return len(text)

    units = 0
    cursor = 0
    for start, end in ascii_spans:
        for ch in text[cursor:start]:
            if not ch.isspace() and ch not in _NON_SPEECH_CHARACTERS:
                units += 1
        word_len = end - start
        units += max(2, word_len // 6)
        cursor = end
    for ch in text[cursor:]:
        if not ch.isspace() and ch not in _NON_SPEECH_CHARACTERS:
            units += 1
    return units


def _merge_short_pieces_within_line(pieces: list[str], soft_max_chars: int) -> list[str]:
    if len(pieces) < 2:
        return pieces
    merged: list[str] = []
    for piece in pieces:
        if merged and _effective_length(merged[-1]) < 4:
            combined = _join_fragments(merged[-1], piece)
            if _effective_length(combined) <= soft_max_chars:
                merged[-1] = combined
                continue
        merged.append(piece)
    if len(merged) >= 2 and _effective_length(merged[-1]) < 4:
        combined = _join_fragments(merged[-2], merged[-1])
        if _effective_length(combined) <= soft_max_chars:
            merged[-2] = combined
            merged.pop()
    return merged


def _join_fragments(left: str, right: str) -> str:
    if left and right and left[-1].isascii() and left[-1].isalnum() and right[0].isascii() and right[0].isalnum():
        return f"{left} {right}"
    return f"{left}{right}"


def _find_midpoint_weak_split(text: str) -> int | None:
    mid = len(text) // 2
    candidates: list[tuple[int, int]] = []
    for idx, ch in enumerate(text):
        if ch not in _WEAK_PUNCTUATION:
            continue
        if idx == 0 or idx >= len(text) - 1:
            continue
        split_end = _consume_trailing_closers(text, idx + 1)
        if split_end >= len(text):
            continue
        left = text[:split_end].strip()
        right = text[split_end:].strip()
        if not _has_speech_content(left) or not _has_speech_content(right):
            continue
        candidates.append((abs(split_end - mid), split_end))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _hard_cut_segment(text: str, hard_max_chars: int) -> list[str]:
    if _effective_length(text) <= hard_max_chars and len(text) <= hard_max_chars * 4:
        return [text]

    # 按字符或英文词边界向前推进，避免从英文单词中间切断
    pieces: list[str] = []
    remaining = text.strip()
    while remaining and (_effective_length(remaining) > hard_max_chars or len(remaining) > hard_max_chars * 4):
        target_end = min(len(remaining) - 1, hard_max_chars)
        while target_end < len(remaining) and _effective_length(remaining[:target_end]) < hard_max_chars:
            next_end = target_end + 1
            if next_end > hard_max_chars * 4:
                break
            target_end = next_end

        if target_end < len(remaining) and remaining[target_end].isascii() and remaining[target_end].isalnum():
            space_back = remaining.rfind(" ", 1, target_end + 1)
            if space_back > 0:
                target_end = space_back

        left = remaining[:target_end].strip()
        right = remaining[target_end:].strip()
        if not left or not right:
            break
        pieces.append(left)
        remaining = right

    if remaining:
        pieces.append(remaining)
    return pieces


def _split_long_segment(segment: str, *, soft_max_chars: int, hard_max_chars: int) -> list[str]:
    if _effective_length(segment) <= soft_max_chars and len(segment) <= hard_max_chars * 4:
        return [segment]

    weak_split = _find_midpoint_weak_split(segment)
    if weak_split is not None:
        left = segment[:weak_split].strip()
        right = segment[weak_split:].strip()
        return (
            _split_long_segment(left, soft_max_chars=soft_max_chars, hard_max_chars=hard_max_chars)
            + _split_long_segment(right, soft_max_chars=soft_max_chars, hard_max_chars=hard_max_chars)
        )

    return _hard_cut_segment(segment, hard_max_chars)


def split_text(
    raw_text: str,
    *,
    soft_max_chars: int = 60,
    hard_max_chars: int = 100,
    merge_short_within_line: bool = False,
) -> list[str]:
    """统一极简切分管线：预清洗 -> 硬换行必切 -> 强标点切分 -> 超长弱标点软切/硬切兜底。"""
    if not raw_text:
        return []

    normalized_newlines = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = [normalize_line_whitespace(line) for line in normalized_newlines.split("\n")]
    lines = [line for line in raw_lines if line]
    if not lines:
        return []

    results: list[str] = []
    for line in lines:
        line_pieces = _split_line_by_strong_punctuation(line)
        if merge_short_within_line:
            line_pieces = _merge_short_pieces_within_line(line_pieces, soft_max_chars)

        expanded: list[str] = []
        for piece in line_pieces:
            expanded.extend(
                _split_long_segment(
                    piece,
                    soft_max_chars=soft_max_chars,
                    hard_max_chars=hard_max_chars,
                )
            )

        for item in expanded:
            cleaned = item.strip()
            if not cleaned:
                continue
            if not _has_speech_content(cleaned):
                if results:
                    results[-1] = f"{results[-1]}{cleaned}"
                continue
            results.append(cleaned)
    return results


def prepare_render_text(text: str, language: str = "auto") -> str:
    """仅在送入 runtime/gsv 推理前调用，按需补齐句末终止标点，绝不回写展示原文。"""
    cleaned = normalize_line_whitespace(text.replace("\r\n", " ").replace("\r", " ").replace("\n", " "))
    if not cleaned:
        return ""

    core_end = len(cleaned)
    while core_end > 0 and (cleaned[core_end - 1] in CLOSER_CHARACTERS or cleaned[core_end - 1].isspace()):
        core_end -= 1

    if core_end > 0 and cleaned[core_end - 1] in TERMINAL_END_CHARACTERS:
        return cleaned

    suffix = "." if (language or "").lower() == "en" else "。"
    return f"{cleaned}{suffix}"


def strip_trailing_punctuation(text: str) -> str:
    """去除段末标点簇与尾随闭合符，供字幕导出可选剥离。"""
    cleaned = text.strip()
    if not cleaned:
        return ""

    end = len(cleaned)
    while end > 0 and (cleaned[end - 1] in CLOSER_CHARACTERS or cleaned[end - 1].isspace()):
        end -= 1
    while end > 0 and cleaned[end - 1] in TERMINAL_END_CHARACTERS:
        end -= 1
    stripped = cleaned[:end].rstrip()
    return stripped or cleaned
