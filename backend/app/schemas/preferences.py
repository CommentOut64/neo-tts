from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


ProjectNamingMode = Literal["source_text", "fixed_counter"]
ExportNamingMode = Literal["current", "fixed_counter"]


class ProjectNamingRule(BaseModel):
    mode: ProjectNamingMode = Field(default="source_text", description="默认取输入文本；或固定名称 + 自增编号。")
    fixed_name: str = Field(default="", max_length=120, description="固定名称模式下的用户输入前缀。")
    counter_padding: int = Field(default=2, ge=1, le=6, description="自增编号补零位数。")


class ExportFileNamingRule(BaseModel):
    mode: ExportNamingMode = Field(default="current", description="沿用当前时间戳命名；或固定名称 + 自增编号。")
    fixed_name: str = Field(default="", max_length=120, description="固定名称模式下的用户输入前缀。")
    counter_padding: int = Field(default=2, ge=1, le=6, description="自增编号补零位数。")


class ExportNamingRules(BaseModel):
    wav: ExportFileNamingRule = Field(default_factory=ExportFileNamingRule)
    srt: ExportFileNamingRule = Field(default_factory=ExportFileNamingRule)


class TextDefaults(BaseModel):
    text_language: Literal["auto", "zh", "ja", "en"] = Field(default="auto")
    soft_max_chars: int = Field(default=60, ge=1, le=1000)
    hard_max_chars: int = Field(default=100, ge=1, le=4000)
    merge_short_within_line: bool = Field(default=False)

    @field_validator("hard_max_chars")
    @classmethod
    def _validate_hard_max(cls, value: int, info):
        soft = info.data.get("soft_max_chars")
        if isinstance(soft, int) and value < soft:
            raise ValueError("hard_max_chars must be greater than or equal to soft_max_chars")
        return value


class TextDefaultsUpdate(BaseModel):
    text_language: Literal["auto", "zh", "ja", "en"] | None = None
    soft_max_chars: int | None = Field(default=None, ge=1, le=1000)
    hard_max_chars: int | None = Field(default=None, ge=1, le=4000)
    merge_short_within_line: bool | None = None


class NewProjectDefaults(BaseModel):
    model_id: str | None = Field(default=None)
    preset_id: str | None = Field(default=None)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    temperature: float = Field(default=1.0, ge=0.1, le=2.0)
    top_p: float = Field(default=1.0, ge=0.0, le=1.0)
    top_k: int = Field(default=15, ge=1, le=100)
    noise_scale: float = Field(default=0.35, ge=0.0, le=1.0)
    pause_length: float = Field(default=0.3, ge=0.0, le=10.0)


class RuntimePreferences(BaseModel):
    inference_device: Literal["auto", "cpu", "cuda"] = Field(default="auto")
    inference_dtype: Literal["auto", "float32", "float16", "bfloat16"] = Field(default="auto")
    allow_tf32: bool = Field(default=False)
    gpu_offload_enabled: bool = Field(default=True)
    gpu_min_free_mb: int = Field(default=2048, ge=0, le=1024 * 1024)
    gpu_reserve_mb_for_load: int = Field(default=4096, ge=0, le=1024 * 1024)


class AppPreferencesDocument(BaseModel):
    schema_version: Literal[1] = Field(default=1)
    text_defaults: TextDefaults = Field(default_factory=TextDefaults)
    new_project_defaults: NewProjectDefaults = Field(default_factory=NewProjectDefaults)
    project_naming: ProjectNamingRule = Field(default_factory=ProjectNamingRule)
    export_naming: ExportNamingRules = Field(default_factory=ExportNamingRules)
    runtime: RuntimePreferences = Field(default_factory=RuntimePreferences)


class AppPreferencesUpdate(BaseModel):
    text_defaults: TextDefaultsUpdate | None = None
    new_project_defaults: NewProjectDefaults | None = None
    project_naming: ProjectNamingRule | None = None
    export_naming: ExportNamingRules | None = None
    runtime: RuntimePreferences | None = None


class RuntimeEffectivePreferences(BaseModel):
    inference_device: str
    inference_dtype: str
    allow_tf32: bool
    gpu_offload_enabled: bool
    gpu_min_free_mb: int
    gpu_reserve_mb_for_load: int
    env_locked: list[str] = Field(default_factory=list)
    restart_required: bool = Field(default=False)


class AppPreferencesResponse(AppPreferencesDocument):
    runtime_effective: RuntimeEffectivePreferences


class ProjectNameSuggestionRequest(BaseModel):
    target_dir: str = Field(default="")
    source_text: str = Field(default="")
    rule: ProjectNamingRule = Field(default_factory=ProjectNamingRule)
    existing_name: str | None = None
    is_save_as: bool = False


class ProjectNameSuggestionResponse(BaseModel):
    suggested_name: str


class DiagnosticsResponse(BaseModel):
    logs_dir: str
    cache_entries: int
    cache_bytes: int
    staging_entries: int
    preview_entries: int
    model_loading: dict
    resources: dict
    runtime_effective: RuntimeEffectivePreferences


class CacheClearResponse(BaseModel):
    staging_removed: int
    previews_removed: int
    message: str
