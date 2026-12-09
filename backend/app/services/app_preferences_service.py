from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from backend.app.schemas.preferences import (
    AppPreferencesDocument,
    AppPreferencesUpdate,
    ProjectNamingRule,
    RuntimeEffectivePreferences,
)

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_MAX_FILENAME_BYTES = 240


def sanitize_filename_component(value: str, *, fallback: str = "未命名", max_chars: int = 80) -> str:
    cleaned = _INVALID_FILENAME_CHARS.sub("", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = "".join(list(cleaned)[:max_chars]).strip(" .")
    if not cleaned:
        cleaned = fallback
    stem_before_dot = cleaned.split(".", 1)[0]
    if stem_before_dot.upper() in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    # Prevent exceeding common Windows path component limits while preserving extension.
    while len(cleaned.encode("utf-8")) > _MAX_FILENAME_BYTES:
        cleaned = cleaned[:-1]
    return cleaned or fallback


def build_source_text_stem(text: str, *, max_chars: int = 16) -> str:
    first_line = next(
        (line.strip() for line in (text or "").splitlines() if line.strip()),
        "",
    )
    return sanitize_filename_component(first_line, fallback="未命名工程", max_chars=max_chars)


def next_available_counter(
    directory: Path,
    *,
    stem: str,
    suffix: str,
    padding: int,
) -> int:
    used: set[int] = set()
    try:
        if directory.is_dir():
            matcher = re.compile(rf"^{re.escape(stem)}-(\d+){re.escape(suffix)}$", re.IGNORECASE)
            for child in directory.iterdir():
                match = matcher.match(child.name)
                if match:
                    try:
                        used.add(int(match.group(1)))
                    except ValueError:
                        continue
    except OSError:
        pass
    counter = 1
    while counter in used:
        counter += 1
    return counter


def format_counter_name(*, stem: str, counter: int, padding: int, suffix: str) -> str:
    return f"{stem}-{counter:0{padding}d}{suffix}"


class AppPreferencesService:
    """Persist global, cross-project settings in one atomic JSON document."""

    def __init__(self, *, user_data_root: str | Path, settings: Any | None = None) -> None:
        self._root = Path(user_data_root).resolve()
        self._file = self._root / "app_preferences.json"
        self._settings = settings
        self._lock = threading.RLock()
        self._document = self._load()

    @property
    def file_path(self) -> Path:
        return self._file

    def _load(self) -> AppPreferencesDocument:
        if not self._file.is_file():
            return AppPreferencesDocument()
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            return AppPreferencesDocument.model_validate(raw)
        except Exception:
            # A malformed preference file must never prevent app startup.
            return AppPreferencesDocument()

    def get(self) -> AppPreferencesDocument:
        with self._lock:
            return self._document.model_copy(deep=True)

    def update(self, patch: AppPreferencesUpdate) -> AppPreferencesDocument:
        with self._lock:
            current = self._document.model_dump(mode="python")
            incoming = patch.model_dump(exclude_unset=True, mode="python")
            merged = _deep_merge(current, incoming)
            next_doc = AppPreferencesDocument.model_validate(merged)
            self._write(next_doc)
            self._document = next_doc
            return next_doc.model_copy(deep=True)

    def _write(self, doc: AppPreferencesDocument) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
        with NamedTemporaryFile("w", encoding="utf-8", dir=self._root, delete=False) as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            temp_path = Path(tmp.name)
        os.replace(temp_path, self._file)

    def runtime_effective(self) -> RuntimeEffectivePreferences:
        with self._lock:
            prefs = self._document.runtime
        effective_device = getattr(self._settings, "inference_device", prefs.inference_device)
        effective_dtype = getattr(self._settings, "inference_dtype", prefs.inference_dtype)
        effective_tf32 = getattr(self._settings, "allow_tf32", prefs.allow_tf32)
        effective_offload = getattr(self._settings, "gpu_offload_enabled", prefs.gpu_offload_enabled)
        effective_min_free = getattr(self._settings, "gpu_min_free_mb", prefs.gpu_min_free_mb)
        effective_reserve = getattr(self._settings, "gpu_reserve_mb_for_load", prefs.gpu_reserve_mb_for_load)
        env_locked = [
            name
            for name, env_name in (
                ("inference_device", "NEO_TTS_DEVICE"),
                ("inference_dtype", "NEO_TTS_DTYPE"),
                ("allow_tf32", "NEO_TTS_ALLOW_TF32"),
                ("gpu_offload_enabled", "GPT_SOVITS_GPU_OFFLOAD_ENABLED"),
                ("gpu_min_free_mb", "GPT_SOVITS_GPU_MIN_FREE_MB"),
                ("gpu_reserve_mb_for_load", "GPT_SOVITS_GPU_RESERVE_MB_FOR_LOAD"),
            )
            if os.environ.get(env_name) is not None
        ]
        locked_set = set(env_locked)
        comparisons = (
            ("inference_device", str(prefs.inference_device) != str(effective_device)),
            ("inference_dtype", str(prefs.inference_dtype) != str(effective_dtype)),
            ("allow_tf32", bool(prefs.allow_tf32) != bool(effective_tf32)),
            ("gpu_offload_enabled", bool(prefs.gpu_offload_enabled) != bool(effective_offload)),
            ("gpu_min_free_mb", int(prefs.gpu_min_free_mb) != int(effective_min_free)),
            ("gpu_reserve_mb_for_load", int(prefs.gpu_reserve_mb_for_load) != int(effective_reserve)),
        )
        restart_required = any(
            changed for name, changed in comparisons if name not in locked_set
        )
        return RuntimeEffectivePreferences(
            inference_device=str(effective_device),
            inference_dtype=str(effective_dtype),
            allow_tf32=bool(effective_tf32),
            gpu_offload_enabled=bool(effective_offload),
            gpu_min_free_mb=int(effective_min_free),
            gpu_reserve_mb_for_load=int(effective_reserve),
            env_locked=env_locked,
            restart_required=restart_required,
        )

    def export_rule(self, file_kind: str) -> Any:
        kind = "srt" if str(file_kind).lower() == "srt" else "wav"
        with self._lock:
            return getattr(self._document.export_naming, kind)


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def suggest_project_name(
    *,
    target_dir: str,
    source_text: str,
    rule: ProjectNamingRule,
    existing_name: str | None = None,
    is_save_as: bool = False,
) -> str:
    if rule.mode == "fixed_counter" and rule.fixed_name.strip():
        stem = sanitize_filename_component(rule.fixed_name, fallback=build_source_text_stem(source_text), max_chars=80)
        directory = Path(target_dir) if target_dir else Path.cwd()
        counter = next_available_counter(directory, stem=stem, suffix=".neo", padding=rule.counter_padding)
        return format_counter_name(stem=stem, counter=counter, padding=rule.counter_padding, suffix=".neo")
    if existing_name:
        stem = sanitize_filename_component(existing_name, fallback="未命名工程", max_chars=80)
        return f"{stem}-副本.neo" if is_save_as else f"{stem}.neo"
    return f"{build_source_text_stem(source_text)}.neo"


def resolve_export_base_name(
    *,
    target_dir: Path,
    rule: Any,
    timestamp_name: str,
    suffix: str,
) -> str:
    """Return the preferred stem for a single exported file (without suffix)."""
    if getattr(rule, "mode", "current") == "fixed_counter" and getattr(rule, "fixed_name", "").strip():
        stem = sanitize_filename_component(rule.fixed_name, fallback="导出", max_chars=80)
        padding = int(getattr(rule, "counter_padding", 2))
        counter = next_available_counter(target_dir, stem=stem, suffix=suffix, padding=padding)
        formatted = format_counter_name(stem=stem, counter=counter, padding=padding, suffix=suffix)
        return formatted[: -len(suffix)] if suffix else formatted
    return timestamp_name
