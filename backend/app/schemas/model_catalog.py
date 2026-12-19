from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ModelRecord(BaseModel):
    model_id: str
    model_revision: str
    source: Literal["builtin", "external", "managed"]
    gpt_path_hint: str
    sovits_path_hint: str
    gpt_content_sha256: str = ""
    sovits_content_sha256: str = ""
    version_status: Literal["supported", "unverified", "incompatible", "missing", "stale", "failed"] = "unverified"
    capabilities: tuple[str, ...] = ()
    path_probe: dict[str, str | int] = Field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None


class PresetRecord(BaseModel):
    preset_id: str
    preset_revision: str
    metadata_revision: int = 1
    model_id: str
    model_revision: str
    source: Literal["builtin", "managed", "external"] = "managed"
    is_default: bool = False
    name: str = "default"
    emotion_label: str | None = None
    speaker_reference_audio_path: str
    speaker_reference_audio_sha256: str = ""
    speaker_reference_text: str
    speaker_reference_language: str
    speaker_audio_duration_ms: int | None = None
    speaker_audio_sample_rate: int | None = None
    speaker_audio_channels: int | None = None
    defaults: dict[str, float | int] = Field(default_factory=dict)
    status: Literal["ready", "missing", "invalid"] = "ready"
    speaker_audio_url: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    # 旧字段仅作历史 catalog.json 只读反序列化兼容，新写入请求一律拒绝。
    style_reference_audio_path: str | None = None
    style_reference_text: str | None = None
    style_reference_language: str | None = None


class CatalogTreeItem(BaseModel):
    model: ModelRecord
    presets: list[PresetRecord] = Field(default_factory=list)


class ExternalModelImportRequest(BaseModel):
    model_id: str
    gpt_path: str
    sovits_path: str
    capabilities: tuple[str, ...] = ()


class PresetCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset_id: str | None = None
    speaker_reference_audio_path: str
    speaker_reference_text: str
    speaker_reference_language: str
    defaults: dict[str, float | int] = Field(default_factory=dict)
    name: str = "default"
    emotion_label: str | None = None
    is_default: bool = False
    source: Literal["builtin", "managed", "external"] | None = None


class PresetPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker_reference_audio_path: str | None = None
    speaker_reference_text: str | None = None
    speaker_reference_language: str | None = None
    defaults: dict[str, float | int] | None = None
    name: str | None = None
    emotion_label: str | None = None
    is_default: bool | None = None
