from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Callable
from urllib.parse import quote
from uuid import uuid4

from backend.app.schemas.model_catalog import (
    CatalogTreeItem,
    ExternalModelImportRequest,
    ModelRecord,
    PresetCreateRequest,
    PresetPatchRequest,
    PresetRecord,
)

ALLOWED_AUDIO_EXTENSIONS = frozenset({".wav", ".flac", ".mp3", ".ogg", ".m4a"})
ALLOWED_REFERENCE_LANGUAGES = frozenset(
    {"zh", "ja", "en", "auto", "yue", "ko", "all_zh", "all_ja", "all_yue", "all_ko"}
)
MAX_PRESET_AUDIO_DURATION_MS = 60_000
DEFAULT_MAX_PRESET_AUDIO_BYTES = 20 * 1024 * 1024


class CatalogNotFoundError(LookupError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = 404


class CatalogError(ValueError):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class CatalogConflictError(CatalogError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=409)


class CatalogValidationError(CatalogError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=422)


class CatalogMismatchError(CatalogError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=400)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_preset_revision(
    *,
    model_revision: str,
    speaker_audio_sha256: str,
    speaker_reference_text: str,
    speaker_reference_language: str,
) -> str:
    """计算预设有效推理输入的确定性 SHA-256 修订号；元数据变更不触发重算。"""
    payload = {
        "v": 1,
        "model_revision": model_revision,
        "speaker_audio_sha256": speaker_audio_sha256,
        "speaker_reference_text": speaker_reference_text.strip(),
        "speaker_reference_language": speaker_reference_language.strip().lower(),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_logical_id(value: str, label: str = "id") -> str:
    cleaned = (value or "").strip()
    if not cleaned or cleaned in {".", ".."}:
        raise CatalogValidationError("PRESET_INVALID_TRIPLET", f"{label} must be a non-empty logical identifier.")
    if any(ch in cleaned for ch in ("/", "\\", "\x00")) or any(ord(ch) < 32 for ch in cleaned):
        raise CatalogValidationError("PRESET_INVALID_TRIPLET", f"{label} contains illegal path characters.")
    return cleaned


def _safe_storage_dir_key(logical_id: str) -> str:
    """将逻辑 ID 编码为 Windows 安全目录名（保留可逆性，规避 ':' 等非法字符）。"""
    return re.sub(r"[^A-Za-z0-9._-]", lambda m: f"_{ord(m.group(0)):02x}_", logical_id)


def _preset_audio_url(model_id: str, preset_id: str) -> str:
    return f"/v1/models/{quote(model_id, safe='')}/presets/{quote(preset_id, safe='')}/audio"


class ModelCatalogService:
    """Atomic JSON model/preset catalog. Runtime never imports this service."""

    SCHEMA_VERSION = 1

    def __init__(
        self,
        *,
        user_data_root: Path,
        builtin_voices: list[dict] | None = None,
        resolve_path: Callable[[str], Path] | None = None,
        max_preset_audio_bytes: int = DEFAULT_MAX_PRESET_AUDIO_BYTES,
    ) -> None:
        self._root = user_data_root.resolve() / "models"
        self._manifest = self._root / "catalog.json"
        self._lock = RLock()
        self._resolve_path = resolve_path or (lambda value: Path(value).resolve())
        self._max_preset_audio_bytes = max_preset_audio_bytes
        self._ensure_manifest()
        if builtin_voices:
            self.sync_legacy_voices(builtin_voices)

    def sync_legacy_voices(self, voices: list[dict]) -> None:
        """Add newly discovered voices without changing any existing identity."""
        with self._lock:
            self._project_legacy_voices(voices)

    def list_tree(self) -> list[CatalogTreeItem]:
        with self._lock:
            data = self._read()
            models = [
                self._with_probed_status(ModelRecord.model_validate(item))
                for item in data["models"]
            ]
            models_by_id = {m.model_id: m for m in models}
            presets_by_model: dict[str, list[PresetRecord]] = {m.model_id: [] for m in models}
            for raw in data["presets"]:
                model_id = str(raw.get("model_id", ""))
                model = models_by_id.get(model_id)
                if model is None:
                    continue
                presets_by_model[model_id].append(self._hydrate_preset(raw, model=model))
            return [CatalogTreeItem(model=model, presets=presets_by_model[model.model_id]) for model in models]

    def get_model(self, model_id: str) -> ModelRecord:
        with self._lock:
            data = self._read()
            matched = next((m for m in data["models"] if m["model_id"] == model_id), None)
            if matched is None:
                raise CatalogNotFoundError("MODEL_NOT_FOUND", f"Model '{model_id}' not found.")
            return self._with_probed_status(ModelRecord.model_validate(matched))

    def _with_probed_status(self, model: ModelRecord) -> ModelRecord:
        """读取时重新校验权重文件存在性。

        外部引用/托管模型只记录一次性路径提示；文件被移动、删除或外置盘拔掉后，
        旧实现仍把 version_status 报成 supported，导致 UI 显示可用、推理时才失败。
        这里把「权重缺失」变成读取时即可见的 missing 状态。
        """
        return model.model_copy(update={"version_status": self._probe_version_status(model)})

    @staticmethod
    def _probe_version_status(model: ModelRecord) -> str:
        if model.version_status in {"failed", "incompatible"}:
            return model.version_status
        for path in (model.gpt_path_hint, model.sovits_path_hint):
            if not path:
                return "missing"
            try:
                if not Path(path).is_file():
                    return "missing"
            except OSError:
                return "missing"
        return model.version_status

    def list_presets(self, model_id: str) -> list[PresetRecord]:
        with self._lock:
            data = self._read()
            model_raw = next((m for m in data["models"] if m["model_id"] == model_id), None)
            if model_raw is None:
                raise CatalogNotFoundError("MODEL_NOT_FOUND", f"Model '{model_id}' not found.")
            model = ModelRecord.model_validate(model_raw)
            return [
                self._hydrate_preset(item, model=model)
                for item in data["presets"]
                if item.get("model_id") == model_id
            ]

    def get_preset(self, model_id: str, preset_id: str) -> PresetRecord:
        with self._lock:
            data = self._read()
            model_raw = next((m for m in data["models"] if m["model_id"] == model_id), None)
            if model_raw is None:
                raise CatalogNotFoundError("MODEL_NOT_FOUND", f"Model '{model_id}' not found.")
            model = ModelRecord.model_validate(model_raw)
            matched = next(
                (p for p in data["presets"] if p.get("model_id") == model_id and p.get("preset_id") == preset_id),
                None,
            )
            if matched is None:
                if any(p.get("preset_id") == preset_id for p in data["presets"]):
                    raise CatalogMismatchError(
                        "PRESET_MODEL_MISMATCH",
                        f"Preset '{preset_id}' does not belong to model '{model_id}'.",
                    )
                raise CatalogNotFoundError(
                    "PRESET_NOT_FOUND",
                    f"Preset '{preset_id}' not found for model '{model_id}'.",
                )
            return self._hydrate_preset(matched, model=model)

    def resolve(
        self,
        *,
        model_id: str,
        model_revision: str = "",
        preset_id: str | None = None,
        preset_revision: str = "",
    ) -> tuple[ModelRecord, PresetRecord]:
        with self._lock:
            model = self.get_model(model_id)
            if model_revision and model.model_revision != model_revision:
                raise CatalogMismatchError(
                    "MODEL_REVISION_MISMATCH",
                    "Requested model_revision does not match the catalog model.",
                )
            if model.version_status == "missing":
                missing_path = next(
                    (
                        path
                        for path in (model.gpt_path_hint, model.sovits_path_hint)
                        if not path or not Path(path).is_file()
                    ),
                    "",
                )
                basename = Path(missing_path).name if missing_path else "weights"
                raise CatalogError(
                    "MODEL_MISSING",
                    f"模型 '{model_id}' 的权重文件不存在（{basename}），请到模型库重新定位外部路径或重新导入。",
                    status_code=424,
                )
            if model.version_status in {"failed", "incompatible", "stale"}:
                raise CatalogError(
                    "MODEL_DEGRADED",
                    "Requested model is read-only degraded and cannot render.",
                    status_code=422,
                )
            presets = self.list_presets(model_id)
            if preset_id:
                preset = next((item for item in presets if item.preset_id == preset_id), None)
                if preset is None:
                    data = self._read()
                    if any(p.get("preset_id") == preset_id for p in data["presets"]):
                        raise CatalogMismatchError(
                            "PRESET_MODEL_MISMATCH",
                            f"Preset '{preset_id}' does not belong to model '{model_id}'.",
                        )
                    raise CatalogNotFoundError(
                        "PRESET_NOT_FOUND",
                        f"Preset '{preset_id}' not found for model '{model_id}'.",
                    )
            else:
                preset = next((item for item in presets if item.is_default), None)
                if preset is None:
                    preset = next((item for item in presets if item.preset_id == f"{model_id}:default"), None)
                if preset is None and presets:
                    preset = presets[0]
                if preset is None:
                    raise CatalogNotFoundError(
                        "PRESET_NOT_FOUND",
                        f"Default preset not found for model '{model_id}'.",
                    )
            if preset.model_id != model.model_id or preset.model_revision != model.model_revision:
                raise CatalogMismatchError(
                    "PRESET_MODEL_MISMATCH",
                    "Preset does not belong to the requested model revision.",
                )
            if preset.status == "missing":
                if not (preset.source == "builtin" and not preset.speaker_reference_audio_sha256):
                    raise CatalogNotFoundError(
                        "PRESET_AUDIO_MISSING",
                        f"Reference audio for preset '{preset.preset_id}' is missing.",
                    )
            if preset.status == "invalid":
                raise CatalogValidationError(
                    "PRESET_AUDIO_INVALID",
                    f"Reference audio or triplet for preset '{preset.preset_id}' is invalid.",
                )
            if preset_revision and preset.preset_revision != preset_revision:
                raise CatalogMismatchError(
                    "PRESET_REVISION_MISMATCH",
                    "Requested preset_revision does not match the catalog preset.",
                )
            return model, preset

    def import_external(self, request: ExternalModelImportRequest) -> ModelRecord:
        gpt = Path(request.gpt_path).expanduser()
        sovits = Path(request.sovits_path).expanduser()
        if not gpt.is_absolute() or not sovits.is_absolute():
            raise ValueError("External model paths must be absolute.")
        return self._register_model(request.model_id, "external", gpt, sovits, request.capabilities)

    def register_builtin(
        self,
        *,
        model_id: str,
        gpt_path: Path,
        sovits_path: Path,
        capabilities: tuple[str, ...] = (),
    ) -> ModelRecord:
        return self._register_model(model_id, "builtin", gpt_path.resolve(), sovits_path.resolve(), capabilities)

    def import_managed(
        self,
        *,
        model_id: str,
        gpt_name: str,
        gpt_bytes: bytes,
        sovits_name: str,
        sovits_bytes: bytes,
    ) -> ModelRecord:
        _validate_logical_id(model_id, "model_id")
        if Path(gpt_name).suffix.lower() != ".ckpt" or Path(sovits_name).suffix.lower() != ".pth":
            raise ValueError("GPT must use .ckpt and SoVITS must use .pth.")
        if not gpt_bytes or not sovits_bytes:
            raise ValueError("Both uploaded checkpoint files must be non-empty.")
        target = self._contained_path(self._root / _safe_storage_dir_key(model_id))
        if target.exists():
            raise ValueError(f"Managed model '{model_id}' already exists.")
        target.mkdir(parents=True)
        try:
            gpt = self._atomic_bytes(target, "gpt.ckpt", gpt_bytes)
            sovits = self._atomic_bytes(target, "sovits.pth", sovits_bytes)
            return self._register_model(model_id, "managed", gpt, sovits, ())
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise

    def create_preset(
        self,
        model_id: str,
        request: PresetCreateRequest,
        *,
        copy_to_managed: bool = False,
        strict_audio_decode: bool = True,
    ) -> PresetRecord:
        with self._lock:
            model = self.get_model(model_id)
            preset_id = _validate_logical_id(request.preset_id or f"preset-{uuid4().hex[:12]}", "preset_id")
            data = self._read()
            if any(p.get("model_id") == model_id and p.get("preset_id") == preset_id for p in data["presets"]):
                raise CatalogConflictError("PRESET_ALREADY_EXISTS", f"Preset '{preset_id}' already exists for model '{model_id}'.")

            clean_name, clean_text, clean_lang = self._validate_triplet(
                name=request.name,
                speaker_reference_text=request.speaker_reference_text,
                speaker_reference_language=request.speaker_reference_language,
                strict=strict_audio_decode,
            )

            raw_audio = Path(request.speaker_reference_audio_path)
            resolved_audio = raw_audio if raw_audio.is_absolute() else self._resolve_path(request.speaker_reference_audio_path)
            audio_sha256, duration_ms, sample_rate, channels = self._validate_and_probe_audio(
                resolved_audio,
                max_bytes=self._max_preset_audio_bytes,
                strict=strict_audio_decode,
            )

            stored_audio_path = str(resolved_audio)
            source = request.source or ("managed" if copy_to_managed else "external")
            created_dir: Path | None = None
            if copy_to_managed:
                source = "managed"
                preset_dir = self._managed_preset_dir(model_id, preset_id)
                created_dir = preset_dir if not preset_dir.exists() else None
                preset_dir.mkdir(parents=True, exist_ok=True)
                try:
                    suffix = resolved_audio.suffix.lower() or ".wav"
                    dest = self._atomic_bytes(preset_dir, f"speaker{suffix}", resolved_audio.read_bytes())
                    stored_audio_path = str(dest)
                except BaseException:
                    if created_dir is not None:
                        shutil.rmtree(created_dir, ignore_errors=True)
                    raise

            now = _now()
            model_presets = [p for p in data["presets"] if p.get("model_id") == model_id]
            is_default = bool(request.is_default) or len(model_presets) == 0 or preset_id == f"{model_id}:default"
            if is_default:
                for p in model_presets:
                    p["is_default"] = False

            preset_revision = compute_preset_revision(
                model_revision=model.model_revision,
                speaker_audio_sha256=audio_sha256,
                speaker_reference_text=clean_text,
                speaker_reference_language=clean_lang,
            )
            record = PresetRecord(
                preset_id=preset_id,
                preset_revision=preset_revision,
                metadata_revision=1,
                model_id=model.model_id,
                model_revision=model.model_revision,
                source=source,
                is_default=is_default,
                name=clean_name,
                emotion_label=request.emotion_label.strip() if request.emotion_label and request.emotion_label.strip() else None,
                speaker_reference_audio_path=stored_audio_path,
                speaker_reference_audio_sha256=audio_sha256,
                speaker_reference_text=clean_text,
                speaker_reference_language=clean_lang,
                speaker_audio_duration_ms=duration_ms,
                speaker_audio_sample_rate=sample_rate,
                speaker_audio_channels=channels,
                defaults=dict(request.defaults),
                status="ready",
                speaker_audio_url=_preset_audio_url(model.model_id, preset_id),
                created_at=now,
                updated_at=now,
            )
            try:
                data["presets"].append(record.model_dump(mode="json"))
                self._write(data)
            except BaseException:
                if created_dir is not None:
                    shutil.rmtree(created_dir, ignore_errors=True)
                raise
            return record

    def create_managed_preset(
        self,
        model_id: str,
        *,
        audio_filename: str,
        audio_bytes: bytes,
        speaker_reference_text: str,
        speaker_reference_language: str,
        name: str = "default",
        emotion_label: str | None = None,
        defaults: dict[str, float | int] | None = None,
        is_default: bool = False,
        preset_id: str | None = None,
    ) -> PresetRecord:
        with self._lock:
            model = self.get_model(model_id)
            resolved_preset_id = _validate_logical_id(preset_id or f"preset-{uuid4().hex[:12]}", "preset_id")
            data = self._read()
            if any(p.get("model_id") == model_id and p.get("preset_id") == resolved_preset_id for p in data["presets"]):
                raise CatalogConflictError(
                    "PRESET_ALREADY_EXISTS",
                    f"Preset '{resolved_preset_id}' already exists for model '{model_id}'.",
                )

            clean_name, clean_text, clean_lang = self._validate_triplet(
                name=name,
                speaker_reference_text=speaker_reference_text,
                speaker_reference_language=speaker_reference_language,
                strict=True,
            )
            suffix = self._validate_audio_upload_meta(audio_filename=audio_filename, audio_bytes=audio_bytes)
            preset_dir = self._managed_preset_dir(model_id, resolved_preset_id)
            dir_existed = preset_dir.exists()
            preset_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix="speaker.tmp.", suffix=suffix, dir=preset_dir)
            tmp_path = Path(tmp_name)
            dest = self._contained_path(preset_dir / f"speaker{suffix}")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(audio_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                audio_sha256, duration_ms, sample_rate, channels = self._validate_and_probe_audio(
                    tmp_path,
                    max_bytes=self._max_preset_audio_bytes,
                    strict=True,
                )
                os.replace(tmp_path, dest)
                now = _now()
                model_presets = [p for p in data["presets"] if p.get("model_id") == model_id]
                resolved_default = bool(is_default) or len(model_presets) == 0 or resolved_preset_id == f"{model_id}:default"
                if resolved_default:
                    for p in model_presets:
                        p["is_default"] = False

                preset_revision = compute_preset_revision(
                    model_revision=model.model_revision,
                    speaker_audio_sha256=audio_sha256,
                    speaker_reference_text=clean_text,
                    speaker_reference_language=clean_lang,
                )
                record = PresetRecord(
                    preset_id=resolved_preset_id,
                    preset_revision=preset_revision,
                    metadata_revision=1,
                    model_id=model.model_id,
                    model_revision=model.model_revision,
                    source="managed",
                    is_default=resolved_default,
                    name=clean_name,
                    emotion_label=emotion_label.strip() if emotion_label and emotion_label.strip() else None,
                    speaker_reference_audio_path=str(dest),
                    speaker_reference_audio_sha256=audio_sha256,
                    speaker_reference_text=clean_text,
                    speaker_reference_language=clean_lang,
                    speaker_audio_duration_ms=duration_ms,
                    speaker_audio_sample_rate=sample_rate,
                    speaker_audio_channels=channels,
                    defaults=dict(defaults or {}),
                    status="ready",
                    speaker_audio_url=_preset_audio_url(model.model_id, resolved_preset_id),
                    created_at=now,
                    updated_at=now,
                )
                data["presets"].append(record.model_dump(mode="json"))
                self._write(data)
                return record
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                dest.unlink(missing_ok=True)
                if not dir_existed:
                    shutil.rmtree(preset_dir, ignore_errors=True)
                raise

    def delete_model(self, model_id: str, *, retire=None) -> bool:
        with self._lock:
            data = self._read()
            model = next((m for m in data["models"] if m["model_id"] == model_id), None)
            if model is None:
                raise CatalogNotFoundError("MODEL_NOT_FOUND", f"Model '{model_id}' not found.")
            data["models"] = [m for m in data["models"] if m["model_id"] != model_id]
            data["presets"] = [p for p in data["presets"] if p["model_id"] != model_id]
            self._write(data)

        def remove_managed_copy() -> None:
            for dir_key in {model_id, _safe_storage_dir_key(model_id)}:
                try:
                    target = self._contained_path(self._root / dir_key)
                except ValueError:
                    continue
                if target.is_dir() and target.resolve() != self._root.resolve():
                    shutil.rmtree(target, ignore_errors=True)

        if callable(retire):
            return bool(
                retire(
                    gpt_fingerprint=model["gpt_content_sha256"],
                    sovits_fingerprint=model["sovits_content_sha256"],
                    on_retired=remove_managed_copy,
                )
            )
        if model["source"] == "managed":
            remove_managed_copy()
        else:
            # 外部/内置模型删除时，仅清理其下托管的 presets 子目录，不删外部权重文件
            for dir_key in {model_id, _safe_storage_dir_key(model_id)}:
                try:
                    presets_dir = self._contained_path(self._root / dir_key / "presets")
                except ValueError:
                    continue
                if presets_dir.is_dir():
                    shutil.rmtree(presets_dir, ignore_errors=True)
        return False

    def delete_preset(self, model_id: str, preset_id: str) -> None:
        with self._lock:
            self.get_model(model_id)
            data = self._read()
            matched = next(
                (p for p in data["presets"] if p.get("model_id") == model_id and p.get("preset_id") == preset_id),
                None,
            )
            if matched is None:
                if any(p.get("preset_id") == preset_id for p in data["presets"]):
                    raise CatalogMismatchError(
                        "PRESET_MODEL_MISMATCH",
                        f"Preset '{preset_id}' does not belong to model '{model_id}'.",
                    )
                raise CatalogNotFoundError("PRESET_NOT_FOUND", f"Preset '{preset_id}' not found for model '{model_id}'.")

            model_presets = [p for p in data["presets"] if p.get("model_id") == model_id]
            is_default = bool(matched.get("is_default")) or preset_id == f"{model_id}:default"
            if is_default or len(model_presets) <= 1:
                raise CatalogConflictError(
                    "PRESET_DEFAULT_PROTECTED",
                    f"Cannot delete protected or sole default preset '{preset_id}' for model '{model_id}'.",
                )

            data["presets"].remove(matched)
            self._write(data)
            self._cleanup_managed_preset_dir(model_id=model_id, preset_id=preset_id, matched=matched)

    def update_preset(
        self,
        model_id: str,
        preset_id: str,
        request: PresetPatchRequest,
        *,
        audio_filename: str | None = None,
        audio_bytes: bytes | None = None,
        copy_path_to_managed: bool = False,
    ) -> PresetRecord:
        with self._lock:
            model = self.get_model(model_id)
            data = self._read()
            matched = next(
                (item for item in data["presets"] if item.get("model_id") == model_id and item.get("preset_id") == preset_id),
                None,
            )
            if matched is None:
                if any(item.get("preset_id") == preset_id for item in data["presets"]):
                    raise CatalogMismatchError(
                        "PRESET_MODEL_MISMATCH",
                        f"Preset '{preset_id}' does not belong to model '{model_id}'.",
                    )
                raise CatalogNotFoundError(
                    "PRESET_NOT_FOUND",
                    f"Preset '{preset_id}' not found for model '{model_id}'.",
                )

            hydrated_current = self._hydrate_preset(matched, model=model)
            changes = request.model_dump(exclude_unset=True)

            next_name = changes.get("name", hydrated_current.name)
            next_text = changes.get("speaker_reference_text", hydrated_current.speaker_reference_text)
            next_lang = changes.get("speaker_reference_language", hydrated_current.speaker_reference_language)
            clean_name, clean_text, clean_lang = self._validate_triplet(
                name=str(next_name),
                speaker_reference_text=str(next_text),
                speaker_reference_language=str(next_lang),
                strict=True,
            )

            old_audio_path = Path(hydrated_current.speaker_reference_audio_path) if hydrated_current.speaker_reference_audio_path else None
            next_audio_path_str = hydrated_current.speaker_reference_audio_path
            next_sha256 = hydrated_current.speaker_reference_audio_sha256
            next_duration_ms = hydrated_current.speaker_audio_duration_ms
            next_sample_rate = hydrated_current.speaker_audio_sample_rate
            next_channels = hydrated_current.speaker_audio_channels
            next_source = hydrated_current.source

            tmp_path_to_clean: Path | None = None
            replaced_old_file: Path | None = None
            new_dest: Path | None = None

            try:
                if audio_bytes is not None:
                    suffix = self._validate_audio_upload_meta(
                        audio_filename=audio_filename or "speaker.wav",
                        audio_bytes=audio_bytes,
                    )
                    preset_dir = self._managed_preset_dir(model_id, preset_id)
                    preset_dir.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix="speaker.tmp.", suffix=suffix, dir=preset_dir)
                    tmp_path_to_clean = Path(tmp_name)
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(audio_bytes)
                        handle.flush()
                        os.fsync(handle.fileno())
                    next_sha256, next_duration_ms, next_sample_rate, next_channels = self._validate_and_probe_audio(
                        tmp_path_to_clean,
                        max_bytes=self._max_preset_audio_bytes,
                        strict=True,
                    )
                    new_dest = self._contained_path(preset_dir / f"speaker{suffix}")
                    os.replace(tmp_path_to_clean, new_dest)
                    tmp_path_to_clean = None
                    next_audio_path_str = str(new_dest)
                    next_source = "managed"
                    if old_audio_path is not None and old_audio_path != new_dest and self._is_inside_managed_preset_dir(old_audio_path, model_id, preset_id):
                        replaced_old_file = old_audio_path
                elif "speaker_reference_audio_path" in changes and changes["speaker_reference_audio_path"] is not None:
                    raw_path = Path(str(changes["speaker_reference_audio_path"]))
                    resolved_audio = raw_path if raw_path.is_absolute() else self._resolve_path(str(changes["speaker_reference_audio_path"]))
                    next_sha256, next_duration_ms, next_sample_rate, next_channels = self._validate_and_probe_audio(
                        resolved_audio,
                        max_bytes=self._max_preset_audio_bytes,
                        strict=True,
                    )
                    if copy_path_to_managed:
                        preset_dir = self._managed_preset_dir(model_id, preset_id)
                        preset_dir.mkdir(parents=True, exist_ok=True)
                        suffix = resolved_audio.suffix.lower() or ".wav"
                        new_dest = self._atomic_bytes(preset_dir, f"speaker{suffix}", resolved_audio.read_bytes())
                        next_audio_path_str = str(new_dest)
                        next_source = "managed"
                        if old_audio_path is not None and old_audio_path != new_dest and self._is_inside_managed_preset_dir(old_audio_path, model_id, preset_id):
                            replaced_old_file = old_audio_path
                    else:
                        next_audio_path_str = str(resolved_audio)
                else:
                    # 未更换音频，也要确保元数据更新时补齐或校对 sha256（若缺失）
                    if not next_sha256 and old_audio_path is not None and old_audio_path.is_file():
                        next_sha256 = _sha256(old_audio_path)

                next_is_default = hydrated_current.is_default
                if "is_default" in changes and changes["is_default"] is not None:
                    requested_default = bool(changes["is_default"])
                    siblings = [p for p in data["presets"] if p.get("model_id") == model_id and p.get("preset_id") != preset_id]
                    if requested_default:
                        for sibling in siblings:
                            sibling["is_default"] = False
                        next_is_default = True
                    else:
                        if hydrated_current.is_default and not any(bool(s.get("is_default")) for s in siblings):
                            raise CatalogConflictError(
                                "PRESET_DEFAULT_PROTECTED",
                                f"Cannot unset default preset '{preset_id}' without another default preset.",
                            )
                        next_is_default = False

                next_emotion = (
                    (changes["emotion_label"].strip() if isinstance(changes["emotion_label"], str) and changes["emotion_label"].strip() else None)
                    if "emotion_label" in changes
                    else hydrated_current.emotion_label
                )
                next_defaults = dict(changes["defaults"]) if "defaults" in changes and changes["defaults"] is not None else dict(hydrated_current.defaults)

                # 确定性内容哈希：只有有效推理输入变化才变更 preset_revision
                inputs_changed = (
                    next_sha256 != hydrated_current.speaker_reference_audio_sha256
                    or clean_text != hydrated_current.speaker_reference_text.strip()
                    or clean_lang != hydrated_current.speaker_reference_language.strip().lower()
                )
                if inputs_changed or not hydrated_current.preset_revision:
                    next_preset_revision = compute_preset_revision(
                        model_revision=model.model_revision,
                        speaker_audio_sha256=next_sha256,
                        speaker_reference_text=clean_text,
                        speaker_reference_language=clean_lang,
                    )
                else:
                    next_preset_revision = hydrated_current.preset_revision

                now = _now()
                updated_record = PresetRecord(
                    preset_id=preset_id,
                    preset_revision=next_preset_revision,
                    metadata_revision=hydrated_current.metadata_revision + 1,
                    model_id=model.model_id,
                    model_revision=model.model_revision,
                    source=next_source,
                    is_default=next_is_default,
                    name=clean_name,
                    emotion_label=next_emotion,
                    speaker_reference_audio_path=next_audio_path_str,
                    speaker_reference_audio_sha256=next_sha256,
                    speaker_reference_text=clean_text,
                    speaker_reference_language=clean_lang,
                    speaker_audio_duration_ms=next_duration_ms,
                    speaker_audio_sample_rate=next_sample_rate,
                    speaker_audio_channels=next_channels,
                    defaults=next_defaults,
                    status="ready",
                    speaker_audio_url=_preset_audio_url(model.model_id, preset_id),
                    created_at=hydrated_current.created_at or now,
                    updated_at=now,
                )
                idx = data["presets"].index(matched)
                data["presets"][idx] = updated_record.model_dump(mode="json")
                self._write(data)
            except BaseException:
                if tmp_path_to_clean is not None:
                    tmp_path_to_clean.unlink(missing_ok=True)
                raise

            if replaced_old_file is not None:
                replaced_old_file.unlink(missing_ok=True)
            return updated_record

    def mark_runtime_failure(self, model_id: str, model_revision: str, error_code: str) -> None:
        """Persist only deterministic model failures; transient runtime errors stay request-local."""
        deterministic = {
            "CHECKPOINT_CORRUPTED",
            "CHECKPOINT_KEY_MISSING",
            "CHECKPOINT_SHAPE_MISMATCH",
            "MODEL_INCOMPATIBLE",
            "NAN_OR_INF_OUTPUT",
        }
        if error_code not in deterministic:
            return
        with self._lock:
            data = self._read()
            for model in data["models"]:
                if model["model_id"] == model_id and model["model_revision"] == model_revision:
                    model["version_status"] = "incompatible" if error_code == "MODEL_INCOMPATIBLE" else "failed"
                    model["updated_at"] = _now()
                    self._write(data)
                    return

    def _register_model(
        self,
        model_id: str,
        source: str,
        gpt: Path,
        sovits: Path,
        capabilities: tuple[str, ...],
        *,
        skip_static_validate: bool = False,
    ) -> ModelRecord:
        if not gpt.is_file() or not sovits.is_file():
            raise FileNotFoundError("Both GPT and SoVITS checkpoint files are required.")
        if gpt.suffix.lower() != ".ckpt" or sovits.suffix.lower() != ".pth":
            raise ValueError("GPT must use .ckpt and SoVITS must use .pth.")
        validated_caps = () if skip_static_validate else self._static_validate(gpt, sovits)
        capabilities = tuple(sorted(set(capabilities) | set(validated_caps)))
        gpt_hash, sovits_hash = _sha256(gpt), _sha256(sovits)
        revision = f"{gpt_hash}:{sovits_hash}"
        now = _now()
        record = ModelRecord(
            model_id=model_id,
            model_revision=revision,
            source=source,
            gpt_path_hint=str(gpt),
            sovits_path_hint=str(sovits),
            gpt_content_sha256=gpt_hash,
            sovits_content_sha256=sovits_hash,
            version_status="supported",
            capabilities=capabilities,
            created_at=now,
            updated_at=now,
            path_probe={
                "gpt_size": gpt.stat().st_size,
                "gpt_mtime_ns": gpt.stat().st_mtime_ns,
                "sovits_size": sovits.stat().st_size,
                "sovits_mtime_ns": sovits.stat().st_mtime_ns,
            },
        )
        with self._lock:
            data = self._read()
            existing = next((m for m in data["models"] if m["model_id"] == model_id), None)
            if existing is not None:
                # A logical model id is immutable. A different content revision must
                # be imported under a new id so the old identity/presets remain intact.
                if existing.get("model_revision") != revision:
                    raise ValueError(
                        f"Model '{model_id}' already refers to a different content revision; "
                        "choose a new model_id."
                    )
                # Same content can be relocated; update only path/probe/source hints.
                existing.update(record.model_dump(mode="json"))
            else:
                data["models"].append(record.model_dump(mode="json"))
            self._write(data)
        return ModelRecord.model_validate(existing) if existing is not None else record

    @staticmethod
    def _static_validate(gpt_path: Path, sovits_path: Path) -> tuple[str, ...]:
        """Validate checkpoint structure without assembling models or synthesizing audio."""
        try:
            from runtime.gsv.loader import _as_namespace, _load_checkpoint, _resolve_sovits_version

            gpt, _ = _load_checkpoint(str(gpt_path), checkpoint="catalog.gpt.deserialize")
            sovits, header = _load_checkpoint(str(sovits_path), checkpoint="catalog.sovits.deserialize")
            if not isinstance(gpt, dict) or not isinstance(gpt.get("weight"), dict) or not isinstance(gpt.get("config"), dict):
                raise ValueError("CHECKPOINT_KEY_MISSING: GPT checkpoint must contain config and weight mappings.")
            if not isinstance(sovits, dict) or not isinstance(sovits.get("weight"), dict) or sovits.get("config") is None:
                raise ValueError("CHECKPOINT_KEY_MISSING: SoVITS checkpoint must contain config and weight mappings.")
            hps = _as_namespace(sovits["config"])
            if not all(hasattr(hps, field) for field in ("model", "data", "train")):
                raise ValueError("CHECKPOINT_KEY_MISSING: SoVITS checkpoint configuration is incomplete.")
            version = _resolve_sovits_version(hps, sovits["weight"], header)
            return (f"sovits_{version}",)
        except ValueError:
            raise
        except Exception as exc:
            code = getattr(getattr(exc, "info", None), "error_code", None)
            if code in {"CHECKPOINT_CORRUPTED", "CHECKPOINT_KEY_MISSING", "CHECKPOINT_SHAPE_MISMATCH", "MODEL_INCOMPATIBLE"}:
                raise ValueError(f"{code}: static checkpoint validation failed.") from exc
            raise ValueError(f"CHECKPOINT_CORRUPTED: static checkpoint validation failed: {type(exc).__name__}") from exc

    def _project_legacy_voices(self, voices: list[dict]) -> None:
        for voice in voices:
            model_id = str(voice.get("name", "")).strip()
            if not model_id:
                continue
            try:
                self.get_model(model_id)
                # Legacy projection is additive only. Never overwrite a user/external
                # catalog entry that happens to use the same voice id.
                continue
            except LookupError:
                pass
            try:
                self._register_model(
                    model_id,
                    "builtin",
                    self._resolve_path(voice["gpt_path"]),
                    self._resolve_path(voice["sovits_path"]),
                    (),
                    # 随包内置模型在首次启动 lifespan 中跳过同步 torch.load 反序列化，
                    # 避免冷启动阻塞 15s+；实际加载与校验交由后台预热/推理阶段完成。
                    skip_static_validate=True,
                )
                self.create_preset(
                    model_id,
                    PresetCreateRequest(
                        preset_id=f"{model_id}:default",
                        speaker_reference_audio_path=str(self._resolve_path(voice["ref_audio"])),
                        speaker_reference_text=str(voice.get("ref_text", "")),
                        speaker_reference_language=str(voice.get("ref_lang", "zh")),
                        defaults=voice.get("defaults", {}),
                        name="default",
                        is_default=True,
                        source="builtin",
                    ),
                    strict_audio_decode=False,
                )
            except (KeyError, FileNotFoundError):
                continue

    def _ensure_manifest(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        if not self._manifest.exists():
            self._write({"schema_version": self.SCHEMA_VERSION, "models": [], "presets": []})

    def _read(self) -> dict:
        try:
            payload = json.loads(self._manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"schema_version": self.SCHEMA_VERSION, "models": [], "presets": []}
        if payload.get("schema_version") != self.SCHEMA_VERSION:
            raise ValueError("Unsupported model catalog schema version.")
        return payload

    def _hydrate_preset(self, raw: dict, *, model: ModelRecord | None = None) -> PresetRecord:
        item = self._normalize_preset(raw, model=model)
        model_id = str(item.get("model_id", ""))
        preset_id = str(item.get("preset_id", ""))
        raw_audio = str(item.get("speaker_reference_audio_path", "") or "")
        text = str(item.get("speaker_reference_text", "") or "").strip()
        lang = str(item.get("speaker_reference_language", "") or "").strip().lower()

        status = "ready"
        recorded_sha = str(item.get("speaker_reference_audio_sha256") or "")
        if not text or not lang:
            status = "invalid"
        elif not raw_audio:
            status = "missing"
        else:
            audio_path = Path(raw_audio) if Path(raw_audio).is_absolute() else self._resolve_path(raw_audio)
            if not audio_path.is_file():
                status = "missing"
            else:
                try:
                    actual_sha = _sha256(audio_path)
                except OSError:
                    status = "missing"
                else:
                    if not recorded_sha:
                        item["speaker_reference_audio_sha256"] = actual_sha
                        recorded_sha = actual_sha
                    elif actual_sha != recorded_sha:
                        status = "invalid"
                    if item.get("speaker_audio_duration_ms") is None:
                        _, duration_ms, sample_rate, channels = self._best_effort_probe(audio_path)
                        if duration_ms is not None:
                            item["speaker_audio_duration_ms"] = duration_ms
                            item["speaker_audio_sample_rate"] = sample_rate
                            item["speaker_audio_channels"] = channels

        if not item.get("preset_revision") and model is not None:
            item["preset_revision"] = compute_preset_revision(
                model_revision=model.model_revision,
                speaker_audio_sha256=recorded_sha,
                speaker_reference_text=text,
                speaker_reference_language=lang,
            )
        item["status"] = status
        if model_id and preset_id:
            item["speaker_audio_url"] = _preset_audio_url(model_id, preset_id)
        return PresetRecord.model_validate(item)

    @staticmethod
    def _normalize_preset(raw: dict, *, model: ModelRecord | None = None) -> dict:
        """Read pre-reference-contract and legacy S2 manifests smoothly."""
        item = dict(raw)
        legacy_speaker = item.pop("speaker_reference", None)
        legacy_style = item.pop("style_reference", None)
        if legacy_speaker is not None:
            item.setdefault("speaker_reference_audio_path", legacy_speaker)
            item.setdefault("speaker_reference_text", "")
            item.setdefault("speaker_reference_language", "")
        if legacy_style is not None:
            item.setdefault("style_reference_audio_path", legacy_style)
            item.setdefault("style_reference_text", "")
            item.setdefault("style_reference_language", "")
        item.setdefault("metadata_revision", 1)
        item.setdefault("speaker_reference_audio_sha256", "")
        preset_id = str(item.get("preset_id", ""))
        model_id = str(item.get("model_id", ""))
        if "is_default" not in item:
            item["is_default"] = preset_id == f"{model_id}:default"
        if "source" not in item:
            if model is not None and model.source == "builtin" and preset_id == f"{model_id}:default":
                item["source"] = "builtin"
            elif model is not None and model.source == "external":
                item["source"] = "external"
            else:
                item["source"] = "managed"
        return item

    def _validate_audio_upload_meta(self, *, audio_filename: str, audio_bytes: bytes) -> str:
        if not audio_filename:
            raise CatalogValidationError("PRESET_AUDIO_INVALID", "audio_file filename is required.")
        suffix = Path(audio_filename).suffix.lower()
        if suffix not in ALLOWED_AUDIO_EXTENSIONS:
            allowed = ", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS))
            raise CatalogValidationError("PRESET_AUDIO_INVALID", f"Unsupported reference audio format '{suffix}'. Allowed: {allowed}.")
        if not audio_bytes:
            raise CatalogValidationError("PRESET_AUDIO_INVALID", "Reference audio file is empty.")
        if len(audio_bytes) > self._max_preset_audio_bytes:
            raise CatalogValidationError(
                "PRESET_AUDIO_INVALID",
                f"Reference audio exceeds max size ({self._max_preset_audio_bytes} bytes).",
            )
        return suffix

    @staticmethod
    def _validate_triplet(
        *,
        name: str,
        speaker_reference_text: str,
        speaker_reference_language: str,
        strict: bool,
    ) -> tuple[str, str, str]:
        clean_name = (name or "").strip()
        clean_text = (speaker_reference_text or "").strip()
        clean_lang = (speaker_reference_language or "").strip().lower()
        if strict:
            if not clean_name:
                raise CatalogValidationError("PRESET_INVALID_TRIPLET", "Preset name must be non-empty.")
            if not clean_text:
                raise CatalogValidationError("PRESET_INVALID_TRIPLET", "speaker_reference_text must be non-empty.")
            if clean_lang not in ALLOWED_REFERENCE_LANGUAGES:
                raise CatalogValidationError(
                    "PRESET_INVALID_TRIPLET",
                    f"Unsupported speaker_reference_language '{speaker_reference_language}'.",
                )
        else:
            clean_name = clean_name or "default"
            clean_lang = clean_lang or "zh"
        return clean_name, clean_text, clean_lang

    def _validate_and_probe_audio(
        self,
        path: Path,
        *,
        max_bytes: int,
        strict: bool,
    ) -> tuple[str, int | None, int | None, int | None]:
        if not path.is_file():
            if not strict:
                return "", None, None, None
            raise CatalogValidationError("PRESET_AUDIO_INVALID", f"Reference audio file not found: {path}")

        suffix = path.suffix.lower()
        if strict and suffix not in ALLOWED_AUDIO_EXTENSIONS:
            allowed = ", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS))
            raise CatalogValidationError("PRESET_AUDIO_INVALID", f"Unsupported reference audio format '{suffix}'. Allowed: {allowed}.")

        size = path.stat().st_size
        if size <= 0:
            raise CatalogValidationError("PRESET_AUDIO_INVALID", "Reference audio file is empty.")
        if strict and size > max_bytes:
            raise CatalogValidationError("PRESET_AUDIO_INVALID", f"Reference audio exceeds max size ({max_bytes} bytes).")

        digest = _sha256(path)
        decode_error, duration_ms, sample_rate, channels = self._best_effort_probe(path)
        if strict:
            if decode_error is not None or duration_ms is None or sample_rate is None or channels is None:
                raise CatalogValidationError(
                    "PRESET_AUDIO_INVALID",
                    f"Failed to decode reference audio '{path.name}': {decode_error or 'invalid audio stream'}",
                )
            if duration_ms <= 0 or duration_ms > MAX_PRESET_AUDIO_DURATION_MS:
                raise CatalogValidationError(
                    "PRESET_AUDIO_INVALID",
                    f"Reference audio duration ({duration_ms}ms) must be between 1ms and {MAX_PRESET_AUDIO_DURATION_MS}ms.",
                )
        return digest, duration_ms, sample_rate, channels

    @staticmethod
    def _best_effort_probe(path: Path) -> tuple[str | None, int | None, int | None, int | None]:
        try:
            import soundfile as sf

            with sf.SoundFile(str(path)) as handle:
                sample_rate = int(handle.samplerate)
                channels = int(handle.channels)
                frames = int(handle.frames)
                if sample_rate <= 0 or channels <= 0 or frames <= 0:
                    return "audio contains zero frames", None, None, None
                chunk = handle.read(min(frames, 1024), always_2d=True)
                if chunk.shape[0] <= 0:
                    return "audio stream produced zero decoded frames", None, None, None
            duration_ms = int(round((frames / sample_rate) * 1000))
            return None, duration_ms, sample_rate, channels
        except Exception as sf_exc:
            # 兜底尝试 torchaudio / librosa，以支持 mp3/m4a/ogg 等扩展格式
            try:
                import torchaudio

                waveform, sr = torchaudio.load(str(path))
                frames = int(waveform.shape[-1])
                channels = int(waveform.shape[0]) if waveform.ndim >= 2 else 1
                sample_rate = int(sr)
                if sample_rate <= 0 or channels <= 0 or frames <= 0:
                    return "audio contains zero frames", None, None, None
                duration_ms = int(round((frames / sample_rate) * 1000))
                return None, duration_ms, sample_rate, channels
            except Exception:
                try:
                    import librosa

                    y, sr = librosa.load(str(path), sr=None, mono=False)
                    sample_rate = int(sr)
                    frames = int(y.shape[-1]) if getattr(y, "ndim", 1) >= 1 else 0
                    channels = int(y.shape[0]) if getattr(y, "ndim", 1) >= 2 else 1
                    if sample_rate <= 0 or channels <= 0 or frames <= 0:
                        return "audio contains zero frames", None, None, None
                    duration_ms = int(round((frames / sample_rate) * 1000))
                    return None, duration_ms, sample_rate, channels
                except Exception:
                    return str(sf_exc), None, None, None

    def _contained_path(self, candidate: Path) -> Path:
        root_resolved = self._root.resolve()
        candidate_resolved = candidate.resolve()
        if not candidate_resolved.is_relative_to(root_resolved):
            raise CatalogValidationError("PRESET_INVALID_TRIPLET", "Path escapes model catalog storage root.")
        return candidate_resolved

    def _managed_preset_dir(self, model_id: str, preset_id: str) -> Path:
        safe_model = _safe_storage_dir_key(_validate_logical_id(model_id, "model_id"))
        safe_preset = _safe_storage_dir_key(_validate_logical_id(preset_id, "preset_id"))
        return self._contained_path(self._root / safe_model / "presets" / safe_preset)

    def _is_inside_managed_preset_dir(self, path: Path, model_id: str, preset_id: str) -> bool:
        try:
            preset_dir = self._managed_preset_dir(model_id, preset_id)
            return path.resolve().is_relative_to(preset_dir)
        except ValueError:
            return False

    def _cleanup_managed_preset_dir(self, *, model_id: str, preset_id: str, matched: dict) -> None:
        raw_audio = str(matched.get("speaker_reference_audio_path") or "")
        preset_dir = self._managed_preset_dir(model_id, preset_id)
        if matched.get("source") == "managed" or (raw_audio and self._is_inside_managed_preset_dir(Path(raw_audio), model_id, preset_id)):
            if preset_dir.is_dir():
                shutil.rmtree(preset_dir, ignore_errors=True)

    def _write(self, payload: dict) -> None:
        fd, name = tempfile.mkstemp(prefix="catalog.", suffix=".tmp", dir=self._root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self._manifest)
        finally:
            try:
                Path(name).unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _atomic_bytes(directory: Path, filename: str, content: bytes) -> Path:
        fd, name = tempfile.mkstemp(prefix=f"{filename}.", suffix=".tmp", dir=directory)
        destination = directory / filename
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)
        return destination
