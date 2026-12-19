from __future__ import annotations

from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.app.text.text_pipeline import normalize_line_whitespace


ResolvedLanguage = Literal["zh", "ja", "en", "mixed", "unknown"]
InferenceExclusionReason = Literal[
    "none",
    "other_language_segment",
    "unsupported_language",
    "language_unresolved",
]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class InitializeEditSessionRequest(BaseModel):
    raw_text: str = Field(description="要初始化为 edit-session 的原始全文文本。")
    text_language: str = Field(default="auto", description="全文文本语言，通常为 `auto` 或 `zh`。")
    voice_id: str | None = Field(default=None, description="兼容字段：旧版音色 ID；新链路可仅传 model_id + preset_id。")
    model_id: str = Field(default="gpt-sovits-v2", description="兼容字段，初始化时记录的模型标识。")
    model_revision: str = Field(default="", description="可选模型内容 revision。")
    preset_id: str | None = Field(default=None, description="可选预设逻辑 ID；缺失时投影为 voice_id。")
    preset_revision: str = Field(default="", description="可选预设 revision。")

    @model_validator(mode="after")
    def _ensure_voice_or_model_id(self) -> "InitializeEditSessionRequest":
        if self.voice_id is None:
            if not self.model_id or not self.model_id.strip() or self.model_id == "gpt-sovits-v2":
                raise ValueError("Either voice_id or a catalog model_id must be provided.")
            self.voice_id = self.model_id.strip()
        elif not self.voice_id.strip() and self.model_id and self.model_id != "gpt-sovits-v2":
            self.voice_id = self.model_id.strip()
        return self
    reference_source: Literal["preset", "custom"] = Field(default="preset", description="初始化参考来源。")
    reference_audio_path: str | None = Field(default=None, description="可选的参考音频路径；未提供时使用 voice 配置默认值。")
    reference_text: str | None = Field(default=None, description="可选的参考文本；未提供时使用 voice 配置默认值。")
    reference_language: str | None = Field(default=None, description="可选的参考文本语言；未提供时使用 voice 配置默认值。")
    style_reference_audio_path: str | None = Field(default=None, description="可选风格参考音频；S1 仅传递，不参与 conditioning。")
    style_reference_text: str | None = Field(default=None, description="可选风格参考文本。")
    style_reference_language: str | None = Field(default=None, description="可选风格参考文本语言。")
    speed: float = Field(default=1.0, description="初始化默认语速。")
    top_k: int = Field(default=15, description="初始化默认采样 top_k。")
    top_p: float = Field(default=1.0, description="初始化默认采样 top_p。")
    temperature: float = Field(default=1.0, description="初始化默认采样温度。")
    pause_duration_seconds: float = Field(
        default=0.3,
        ge=0.0,
        le=10.0,
        description="默认段间停顿秒数。",
    )
    noise_scale: float = Field(default=0.35, description="初始化默认 noise scale。")
    split_soft_max_chars: int | None = Field(default=None, ge=1, le=1000, description="初始化切分软阈值；缺省使用系统默认。")
    split_hard_max_chars: int | None = Field(default=None, ge=1, le=4000, description="初始化切分硬阈值；缺省使用系统默认。")
    split_merge_short_within_line: bool | None = Field(default=None, description="初始化切分是否合并同行短句；缺省使用系统默认。")
    segment_boundary_mode: str = Field(
        default="raw_strong_punctuation",
        description="初始化切段策略，例如 `raw_strong_punctuation` 或 `zh_period`。",
    )


class ReferenceAudioUploadResponse(BaseModel):
    reference_asset_id: str = Field(description="上传后生成的会话临时参考资产 ID。")
    reference_scope: Literal["session_override"] = Field(
        default="session_override",
        description="上传参考的作用域；当前固定为会话临时覆盖。",
    )
    reference_identity: str = Field(description="上传参考的结构化身份。")
    reference_audio_fingerprint: str = Field(description="上传参考音频指纹。")
    reference_text_fingerprint: str = Field(description="上传参考文本指纹。")
    reference_audio_path: str = Field(description="上传后生成的临时参考音频路径。")
    filename: str = Field(description="上传文件名。")


class ConfigurationCommitResponse(BaseModel):
    document_id: str = Field(description="当前文档 ID。")
    document_version: int = Field(description="提交后的 head 文档版本号。")
    head_snapshot_id: str = Field(description="提交后的 head snapshot ID。")


class AudioDeliveryDescriptor(BaseModel):
    asset_id: str = Field(description="音频资产 ID。")
    audio_url: str = Field(description="可直接请求的音频地址。")
    content_type: Literal["audio/wav"] = Field(default="audio/wav", description="音频资源的 MIME 类型。")
    sample_rate: int = Field(description="音频采样率。")
    byte_length: int | None = Field(default=None, description="音频字节长度；若未知则为 null。")
    supports_range: bool = Field(default=True, description="该资源是否支持 HTTP Range 请求。")
    etag: str = Field(description="用于缓存与断点请求的实体标签。")
    expires_at: datetime | None = Field(default=None, description="临时资源的过期时间；正式资产通常为 null。")


class RenderProfile(BaseModel):
    render_profile_id: str = Field(description="render profile 的唯一标识。")
    scope: Literal["session", "group", "segment"] = Field(description="profile 生效范围。")
    name: str = Field(default="", description="profile 展示名称。")
    speed: float = Field(default=1.0, description="语速配置。")
    top_k: int = Field(default=15, description="采样 top_k。")
    top_p: float = Field(default=1.0, description="采样 top_p。")
    temperature: float = Field(default=1.0, description="采样温度。")
    noise_scale: float = Field(default=0.35, description="noise scale。")
    reference_overrides_by_binding: dict[str, "ReferenceBindingOverride"] = Field(
        default_factory=dict,
        description="按 binding_key 组织的参考覆写映射。",
    )
    reference_audio_path: str | None = Field(default=None, description="可选的参考音频路径。")
    reference_text: str | None = Field(default=None, description="可选的参考文本。")
    reference_language: str | None = Field(default=None, description="可选的参考文本语言。")
    extra_overrides: dict[str, Any] = Field(default_factory=dict, description="额外透传给推理层的覆盖项。")


class ReferenceBindingOverride(BaseModel):
    session_reference_asset_id: str | None = Field(default=None, description="会话临时参考资产 ID。")
    reference_identity: str | None = Field(default=None, description="当前参考的结构化身份。")
    reference_audio_fingerprint: str | None = Field(default=None, description="当前参考音频指纹。")
    reference_audio_path: str | None = Field(default=None, description="binding 维度的参考音频覆写。")
    reference_text: str | None = Field(default=None, description="binding 维度的参考文本覆写。")
    reference_text_fingerprint: str | None = Field(default=None, description="当前参考文本指纹。")
    reference_language: str | None = Field(default=None, description="binding 维度的参考语言覆写。")


class ReferenceBindingOverridePatchRequest(BaseModel):
    binding_key: str = Field(description="目标 binding key。")
    operation: Literal["upsert", "clear"] = Field(description="reference override 操作。")
    session_reference_asset_id: str | None = Field(default=None, description="新的会话临时参考资产 ID。")
    reference_identity: str | None = Field(default=None, description="新的参考结构化身份。")
    reference_audio_fingerprint: str | None = Field(default=None, description="新的参考音频指纹。")
    reference_audio_path: str | None = Field(default=None, description="新的参考音频路径。")
    reference_text: str | None = Field(default=None, description="新的参考文本。")
    reference_text_fingerprint: str | None = Field(default=None, description="新的参考文本指纹。")
    reference_language: str | None = Field(default=None, description="新的参考语言。")


class VoiceBinding(BaseModel):
    voice_binding_id: str = Field(description="voice/model binding 的唯一标识。")
    scope: Literal["session", "group", "segment"] = Field(description="binding 生效范围。")
    voice_id: str = Field(description="音色 ID。")
    model_key: str = Field(description="模型标识。")
    sovits_path: str | None = Field(default=None, description="可选的 SoVITS 模型路径。")
    gpt_path: str | None = Field(default=None, description="可选的 GPT 模型路径。")
    speaker_meta: dict[str, Any] = Field(default_factory=dict, description="可选的说话人附加元数据。")
    model_id: str | None = Field(default=None, description="模型目录中的逻辑模型 ID；缺失时由 model_key 投影。")
    model_revision: str = Field(default="", description="模型内容 revision。")
    preset_id: str | None = Field(default=None, description="模型下的预设 ID；缺失时由 voice_id 投影。")
    preset_revision: str = Field(default="", description="预设内容 revision。")


class SegmentGroup(BaseModel):
    group_id: str = Field(description="段分组 ID。")
    name: str = Field(default="", description="分组名称。")
    segment_ids: list[str] = Field(default_factory=list, description="当前属于该组的段 ID 列表。")
    render_profile_id: str | None = Field(default=None, description="该组绑定的 render profile ID。")
    voice_binding_id: str | None = Field(default=None, description="该组绑定的 voice/model binding ID。")
    created_by: Literal["append", "batch_patch", "manual"] = Field(default="manual", description="分组来源。")

class EditableSegment(BaseModel):
    segment_id: str = Field(description="段 ID。")
    document_id: str = Field(description="所属文档 ID。")
    order_key: int = Field(description="段在文档中的排序键。")
    previous_segment_id: str | None = Field(default=None, description="前一个相邻段 ID；若不存在则为 null。")
    next_segment_id: str | None = Field(default=None, description="后一个相邻段 ID；若不存在则为 null。")
    segment_kind: Literal["speech"] = Field(default="speech", description="段类型；当前仅支持 `speech`。")
    text: str = Field(description="段的可编辑正文。")
    text_language: str = Field(description="该段文本语言。")
    detected_language: ResolvedLanguage = Field(default="unknown", description="标准化阶段解析出的段级语言。")
    inference_exclusion_reason: InferenceExclusionReason = Field(
        default="language_unresolved",
        description="当前段是否应进入推理主路径的排除原因。",
    )
    render_version: int = Field(default=0, description="当前段正式渲染资产的版本号。")
    render_asset_id: str | None = Field(default=None, description="当前段正式渲染资产 ID；未生成时为 null。")
    group_id: str | None = Field(default=None, description="所属分组 ID；未分组时为 null。")
    render_profile_id: str | None = Field(default=None, description="当前段直接绑定的 render profile ID。")
    voice_binding_id: str | None = Field(default=None, description="当前段直接绑定的 voice/model binding ID。")
    render_status: Literal["pending", "rendering", "ready", "paused", "failed"] = Field(
        default="ready",
        description="当前段渲染状态。",
    )
    segment_revision: int = Field(default=1, description="段元数据修订号。")
    effective_duration_samples: int | None = Field(default=None, description="当前有效音频时长，单位 sample。")
    inference_override: dict[str, Any] = Field(default_factory=dict, description="兼容旧链路的段级推理覆盖项。")
    risk_flags: list[str] = Field(default_factory=list, description="该段当前附带的风险标记列表。")
    assembled_audio_span: tuple[int, int] | None = Field(
        default=None,
        description="该段在当前已装配时间线中的 sample 区间；不可用时为 null。",
    )

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_text_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if "text" in value and isinstance(value["text"], str):
            upgraded = dict(value)
            for legacy_key in ("stem", "terminal_raw", "terminal_closer_suffix", "terminal_source", "raw_text", "normalized_text"):
                upgraded.pop(legacy_key, None)
            return upgraded

        upgraded = dict(value)
        stem = upgraded.pop("stem", None)
        terminal_raw = upgraded.pop("terminal_raw", "")
        closer = upgraded.pop("terminal_closer_suffix", "")
        upgraded.pop("terminal_source", None)
        raw_text = upgraded.pop("raw_text", None)
        upgraded.pop("normalized_text", None)
        if isinstance(stem, str):
            raw_t = terminal_raw if isinstance(terminal_raw, str) else ""
            raw_c = closer if isinstance(closer, str) else ""
            upgraded["text"] = f"{stem}{raw_t}{raw_c}"
        elif isinstance(raw_text, str):
            upgraded["text"] = raw_text
        return upgraded

    @field_validator("text")
    @classmethod
    def _validate_text(cls, value: str) -> str:
        normalized = normalize_line_whitespace(value.replace("\r\n", " ").replace("\r", " ").replace("\n", " "))
        if not normalized:
            raise ValueError("text must contain readable speech content.")
        return normalized

    @property
    def display_text(self) -> str:
        return self.text


class EditableSegmentResponse(EditableSegment):
    pass


class CreateSegmentRequest(BaseModel):
    after_segment_id: str | None = Field(default=None, description="新段要插入到哪个段之后；为 null 时插入到最前面。")
    raw_text: str = Field(description="新段的原始文本。")
    text_language: str = Field(default="auto", description="该段文本语言。")
    inference_override: dict[str, Any] = Field(
        default_factory=dict,
        description="兼容旧入口的段级推理覆盖项；新链路更推荐 profile/binding 接口。",
    )


class RenderProfilePatchRequest(BaseModel):
    name: str | None = Field(default=None, description="新的 profile 名称。")
    speed: float | None = Field(default=None, description="新的语速。")
    top_k: int | None = Field(default=None, description="新的 top_k。")
    top_p: float | None = Field(default=None, description="新的 top_p。")
    temperature: float | None = Field(default=None, description="新的 temperature。")
    noise_scale: float | None = Field(default=None, description="新的 noise scale。")
    reference_override: ReferenceBindingOverridePatchRequest | None = Field(
        default=None,
        description="按 binding 写入或清理 reference override。",
    )
    reference_audio_path: str | None = Field(default=None, description="新的参考音频路径。")
    reference_text: str | None = Field(default=None, description="新的参考文本。")
    reference_language: str | None = Field(default=None, description="新的参考文本语言。")
    extra_overrides: dict[str, Any] | None = Field(default=None, description="额外推理覆盖项。")

    @model_validator(mode="after")
    def _validate_has_patch_fields(self) -> "RenderProfilePatchRequest":
        if all(
            value is None
            for value in (
                self.name,
                self.speed,
                self.top_k,
                self.top_p,
                self.temperature,
                self.noise_scale,
                self.reference_override,
                self.reference_audio_path,
                self.reference_text,
                self.reference_language,
                self.extra_overrides,
            )
        ):
            raise ValueError("At least one render profile field must be provided.")
        return self


class VoiceBindingPatchRequest(BaseModel):
    voice_id: str | None = Field(default=None, description="新的音色 ID。")
    model_key: str | None = Field(default=None, description="新的模型标识。")
    sovits_path: str | None = Field(default=None, description="新的 SoVITS 模型路径。")
    gpt_path: str | None = Field(default=None, description="新的 GPT 模型路径。")
    speaker_meta: dict[str, Any] | None = Field(default=None, description="新的说话人附加元数据。")
    model_id: str | None = Field(default=None, description="新的逻辑模型 ID。")
    model_revision: str | None = Field(default=None, description="新的模型 revision。")
    preset_id: str | None = Field(default=None, description="新的预设 ID。")
    preset_revision: str | None = Field(default=None, description="新的预设 revision。")

    @model_validator(mode="after")
    def _validate_has_patch_fields(self) -> "VoiceBindingPatchRequest":
        if all(
            value is None
            for value in (
                self.voice_id,
                self.model_key,
                self.sovits_path,
                self.gpt_path,
                self.speaker_meta,
                self.model_id,
                self.model_revision,
                self.preset_id,
                self.preset_revision,
            )
        ):
            raise ValueError("At least one voice binding field must be provided.")
        return self


class AppendSegmentsRequest(BaseModel):
    raw_text: str = Field(description="要追加到尾部的新文本。")
    text_language: str = Field(default="auto", description="追加文本语言。")
    after_segment_id: str | None = Field(default=None, description="可选的插入锚点；不传时默认追加到尾部。")
    segment_boundary_mode: str = Field(default="raw_strong_punctuation", description="追加文本切段策略。")
    target_group_id: str | None = Field(default=None, description="可选的目标组 ID；新段会加入该组。")
    group_render_profile: RenderProfilePatchRequest | None = Field(
        default=None,
        description="可选的组级 render profile patch；提供时可能自动创建组。",
    )
    group_voice_binding: VoiceBindingPatchRequest | None = Field(
        default=None,
        description="可选的组级 voice/model binding patch；提供时可能自动创建组。",
    )


class SegmentTextPatch(BaseModel):
    text: str | None = Field(default=None, description="新的段完整文本。")
    stem: str | None = Field(default=None, description="兼容字段：新的段正文 stem。")
    terminal_raw: str | None = Field(default=None, description="兼容字段：新的原始强标点簇。")
    terminal_closer_suffix: str | None = Field(default=None, description="兼容字段：新的尾随闭合符串。")
    terminal_source: Literal["original", "synthetic"] | None = Field(default=None, description="兼容字段：新的句尾来源。")

    @model_validator(mode="after")
    def _validate_has_patch_fields(self) -> "SegmentTextPatch":
        if (
            self.text is None
            and self.stem is None
            and self.terminal_raw is None
            and self.terminal_closer_suffix is None
            and self.terminal_source is None
        ):
            raise ValueError("At least one text patch field must be provided.")
        return self


class UpdateSegmentRequest(BaseModel):
    text: str | None = Field(default=None, description="新的段完整文本。")
    text_patch: SegmentTextPatch | None = Field(default=None, description="兼容旧入口的结构化段文本 patch。")
    text_language: str | None = Field(default=None, description="更新后的文本语言。")
    inference_override: dict[str, Any] | None = Field(default=None, description="兼容旧入口的推理覆盖项。")

    @model_validator(mode="after")
    def _validate_has_patch_fields(self) -> "UpdateSegmentRequest":
        if (
            self.text is None
            and self.text_patch is None
            and self.text_language is None
            and self.inference_override is None
        ):
            raise ValueError("At least one segment field must be provided.")
        return self


class SwapSegmentsRequest(BaseModel):
    first_segment_id: str = Field(description="第一个目标段 ID。")
    second_segment_id: str = Field(description="第二个目标段 ID。")

    @model_validator(mode="after")
    def _validate_distinct_segment_ids(self) -> "SwapSegmentsRequest":
        if self.first_segment_id == self.second_segment_id:
            raise ValueError("Swap segment ids must be different.")
        return self


class MoveSegmentRangeRequest(BaseModel):
    segment_ids: list[str] = Field(min_length=1, description="要整体移动的一组连续段 ID。")
    after_segment_id: str | None = Field(default=None, description="移动目标锚点；移动区间会放到该段之后。")

    @model_validator(mode="after")
    def _validate_unique_segment_ids(self) -> "MoveSegmentRangeRequest":
        if len(set(self.segment_ids)) != len(self.segment_ids):
            raise ValueError("Move range segment ids must be unique.")
        if self.after_segment_id is not None and self.after_segment_id in self.segment_ids:
            raise ValueError("Move target cannot be inside the moving range.")
        return self


class ReorderSegmentsRequest(BaseModel):
    base_document_version: int = Field(ge=1, description="本次重排所基于的文档版本号。")
    ordered_segment_ids: list[str] = Field(min_length=1, description="重排后的完整 segment ID 顺序。")

    @model_validator(mode="after")
    def _validate_unique_segment_ids(self) -> "ReorderSegmentsRequest":
        if len(set(self.ordered_segment_ids)) != len(self.ordered_segment_ids):
            raise ValueError("Reorder segment ids must be unique.")
        return self


class SplitSegmentRequest(BaseModel):
    segment_id: str = Field(description="要拆分的目标段 ID。")
    left_text: str = Field(description="拆分后左半段文本。")
    right_text: str = Field(description="拆分后右半段文本。")
    text_language: str | None = Field(default=None, description="可选的拆分后统一语言。")


class MergeSegmentsRequest(BaseModel):
    left_segment_id: str = Field(description="左侧目标段 ID。")
    right_segment_id: str = Field(description="右侧目标段 ID。")

    @model_validator(mode="after")
    def _validate_distinct_segment_ids(self) -> "MergeSegmentsRequest":
        if self.left_segment_id == self.right_segment_id:
            raise ValueError("Merge segment ids must be different.")
        return self


class EditableEdge(BaseModel):
    edge_id: str = Field(description="边 ID。")
    document_id: str = Field(description="所属文档 ID。")
    left_segment_id: str = Field(description="左侧相邻段 ID。")
    right_segment_id: str = Field(description="右侧相邻段 ID。")
    pause_duration_seconds: float = Field(
        default=0.3,
        ge=0.0,
        le=10.0,
        description="用户配置的段间停顿秒数。",
    )
    boundary_strategy: str = Field(
        default="latent_overlap_then_equal_power_crossfade",
        description="请求使用的边界拼接策略。",
    )
    boundary_strategy_locked: bool = Field(
        default=False,
        description="该边界策略是否被系统锁定，不允许用户修改。",
    )
    effective_boundary_strategy: str | None = Field(default=None, description="实际生效的边界策略。")
    pause_sample_count: int | None = Field(default=None, description="当前停顿区间的 sample 数。")
    boundary_sample_count: int | None = Field(default=None, description="当前边界拼接区间的 sample 数。")
    edge_status: Literal["pending", "rendering", "ready", "failed"] = Field(
        default="ready",
        description="当前边渲染状态。",
    )
    edge_version: int = Field(default=1, description="边界资产版本号。")


class EditableEdgeResponse(EditableEdge):
    pass


class UpdateEdgeRequest(BaseModel):
    pause_duration_seconds: float | None = Field(
        default=None,
        ge=0.0,
        le=10.0,
        description="新的段间停顿秒数。",
    )
    boundary_strategy: str | None = Field(default=None, description="新的边界策略。")

    @model_validator(mode="after")
    def _validate_has_patch_fields(self) -> "UpdateEdgeRequest":
        if self.pause_duration_seconds is None and self.boundary_strategy is None:
            raise ValueError("At least one edge field must be provided.")
        return self


class ActiveDocumentState(BaseModel):
    document_id: str
    session_status: Literal["initializing", "ready", "failed"] = "initializing"
    baseline_snapshot_id: str | None = None
    head_snapshot_id: str | None = None
    active_job_id: str | None = None
    editable_mode: str = "segment"
    history_cursor: int | None = None
    initialize_request: InitializeEditSessionRequest | None = None
    created_at: datetime = Field(default_factory=_now_utc)
    updated_at: datetime = Field(default_factory=_now_utc)


class EditHistoryEntryRecord(BaseModel):
    entry_id: str = Field(description="历史条目 ID。")
    document_id: str = Field(description="所属文档 ID。")
    seq: int = Field(ge=1, description="单调递增序号。")
    snapshot_id: str = Field(description="关联的不可变快照 ID。")
    label: str = Field(description="用户可读的动作标签。")
    created_at: datetime = Field(default_factory=_now_utc, description="创建时间。")


class EditHistorySummary(BaseModel):
    can_undo: bool = Field(default=False, description="是否可撤销到上一版本。")
    can_redo: bool = Field(default=False, description="是否可重做到下一版本。")
    undo_label: str | None = Field(default=None, description="当前可撤销动作标签。")
    redo_label: str | None = Field(default=None, description="当前可重做动作标签。")
    cursor: int | None = Field(default=None, description="当前历史指针 seq。")
    depth: int = Field(default=0, ge=0, description="当前历史栈总深度。")


class DocumentSnapshot(BaseModel):
    snapshot_id: str = Field(description="快照 ID。")
    document_id: str = Field(description="文档 ID。")
    snapshot_kind: Literal["baseline", "head", "staging"] = Field(description="快照类型。")
    document_version: int = Field(description="该快照对应的文档版本号。")
    segment_ids: list[str] = Field(default_factory=list, description="当前快照内全部段 ID，按顺序排列。")
    edge_ids: list[str] = Field(default_factory=list, description="当前快照内全部边 ID。")
    block_ids: list[str] = Field(default_factory=list, description="当前时间线 block ID 列表；兼容旧视图。")
    groups: list[SegmentGroup] = Field(default_factory=list, description="当前版本中的全部段分组。")
    render_profiles: list[RenderProfile] = Field(default_factory=list, description="当前版本中的全部 render profile。")
    voice_bindings: list[VoiceBinding] = Field(default_factory=list, description="当前版本中的全部 voice/model binding。")
    default_render_profile_id: str | None = Field(default=None, description="默认 session-scope render profile ID。")
    default_voice_binding_id: str | None = Field(default=None, description="默认 session-scope voice binding ID。")
    composition_manifest_id: str | None = Field(default=None, description="兼容字段；若当前版本已有导出 composition，则为对应资产 ID。")
    playback_map_version: int | None = Field(default=None, description="兼容字段；保留给旧 playback-map 视图。")
    timeline_manifest_id: str | None = Field(default=None, description="当前权威 timeline manifest ID。")
    created_at: datetime = Field(default_factory=_now_utc, description="快照创建时间。")
    segments: list[EditableSegment] = Field(default_factory=list, description="内联返回的段详情列表。")
    edges: list[EditableEdge] = Field(default_factory=list, description="内联返回的边详情列表。")

    @model_validator(mode="after")
    def _sync_entity_ids(self) -> "DocumentSnapshot":
        if self.segments and not self.segment_ids:
            self.segment_ids = [segment.segment_id for segment in self.segments]
        if self.edges and not self.edge_ids:
            self.edge_ids = [edge.edge_id for edge in self.edges]
        return self


RenderJobPhase = Literal[
    "queued",
    "loading_model",
    "preparing_reference",
    "rendering",
    "rendering_segments",
    "composing_audio",
    "committing",
    "completed",
    "paused",
    "cancelled",
    "failed",
]
RenderJobCurrentStage = Literal[
    "model",
    "reference",
    "text_frontend",
    "inference",
    "compose",
    "commit",
]
RenderJobStageStatus = Literal["pending", "running", "completed", "skipped", "failed"]
RenderJobProgressMode = Literal["indeterminate", "determinate"]


class RenderJobStageState(BaseModel):
    state: RenderJobStageStatus = Field(default="pending", description="阶段状态。")
    completed: int = Field(default=0, ge=0, description="阶段已完成数量。")
    total: int = Field(default=0, ge=0, description="阶段总数量。")
    progress: float = Field(default=0.0, ge=0.0, le=1.0, description="阶段内进度，0~1。")
    current_id: str | None = Field(default=None, description="当前处理的段/模型/块 ID。")
    current_checkpoint: str | None = Field(default=None, description="当前 Runtime 检查点。")
    message: str = Field(default="", description="阶段说明。")
    cache_state: str | None = Field(default=None, description="模型缓存状态：cold/cached。")


def _default_stage() -> RenderJobStageState:
    return RenderJobStageState()


class RenderJobStages(BaseModel):
    model: RenderJobStageState = Field(default_factory=_default_stage)
    reference: RenderJobStageState = Field(default_factory=_default_stage)
    text_frontend: RenderJobStageState = Field(default_factory=_default_stage)
    inference: RenderJobStageState = Field(default_factory=_default_stage)
    compose: RenderJobStageState = Field(default_factory=_default_stage)
    commit: RenderJobStageState = Field(default_factory=_default_stage)


class RenderJobResponse(BaseModel):
    job_id: str = Field(description="渲染作业 ID。")
    document_id: str = Field(description="该作业所属文档 ID。")
    status: Literal[
        "queued",
        "preparing",
        "rendering",
        "composing",
        "committing",
        "pause_requested",
        "paused",
        "cancel_requested",
        "cancelled_partial",
        "completed",
        "failed",
    ] = Field(description="render job 当前状态。")
    phase: RenderJobPhase = Field(default="queued", description="面向前端展示的粗粒度作业阶段。")
    current_stage: RenderJobCurrentStage = Field(
        default="model",
        description="当前正在执行的细粒度阶段：model/reference/text_frontend/inference/compose/commit。",
    )
    stages: RenderJobStages = Field(default_factory=RenderJobStages, description="各阶段独立状态与计数。")
    progress_seq: int = Field(default=0, ge=0, description="状态快照单调序号，用于丢弃乱序 SSE。")
    progress_mode: RenderJobProgressMode = Field(
        default="indeterminate",
        description="进度条显示模式：indeterminate 或 determinate。",
    )
    progress: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="兼容字段：推理阶段进度；非推理阶段前端不显示。",
    )
    completed_segments: int = Field(default=0, ge=0, description="当前阶段已完成的段数量。")
    total_segments: int = Field(default=0, ge=0, description="当前阶段需要处理的段总数。")
    document_segment_count: int = Field(default=0, ge=0, description="文档总段数，仅用于文案。")
    current_segment_id: str | None = Field(default=None, description="当前正在处理的段 ID。")
    current_segment_order_key: int | None = Field(default=None, description="当前段顺序号。")
    current_checkpoint: str | None = Field(default=None, description="当前 Runtime 检查点。")
    message: str = Field(default="", description="面向调用方的当前进度说明。")
    error_code: str | None = Field(default=None, description="Runtime 失败的稳定错误码。")
    runtime_error: dict[str, Any] | None = Field(default=None, description="Runtime 失败的安全结构化字段。")
    cancel_requested: bool = Field(default=False, description="是否已收到取消请求。")
    pause_requested: bool = Field(default=False, description="是否已收到暂停请求。")
    current_segment_index: int | None = Field(default=None, ge=0, description="当前已处理的段计数。")
    total_segment_count: int | None = Field(default=None, ge=0, description="本次作业预计处理的段总数。")
    current_block_index: int | None = Field(default=None, ge=0, description="当前已完成的 block 计数。")
    total_block_count: int | None = Field(default=None, ge=0, description="本次作业预计处理的 block 总数。")
    result_document_version: int | None = Field(default=None, description="成功完成后提交出的 document_version。")
    committed_document_version: int | None = Field(default=None, description="已提交正式版本的 document_version。")
    committed_timeline_manifest_id: str | None = Field(
        default=None,
        description="已提交正式版本的 timeline manifest ID。",
    )
    committed_playable_sample_span: tuple[int, int] | None = Field(
        default=None,
        description="已提交正式版本的可播放 sample 区间。",
    )
    changed_block_asset_ids: list[str] = Field(
        default_factory=list,
        description="本次提交中真正发生变化的 block asset ID 列表。",
    )
    checkpoint_id: str | None = Field(default=None, description="若作业暂停或 partial commit，关联的 checkpoint ID。")
    resume_token: str | None = Field(default=None, description="可恢复作业的 resume token。")
    updated_at: datetime = Field(default_factory=_now_utc, description="作业最后更新时间。")


class RenderJobRecord(RenderJobResponse):
    job_kind: str
    snapshot_id: str | None = None
    target_segment_ids: list[str] = Field(default_factory=list)
    target_edge_ids: list[str] = Field(default_factory=list)
    target_block_ids: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_now_utc)


class RenderJobAcceptedResponse(BaseModel):
    job: RenderJobResponse = Field(description="已接受的 render job 当前状态。")


class CheckpointState(BaseModel):
    checkpoint_id: str = Field(description="checkpoint ID。")
    document_id: str = Field(description="所属文档 ID。")
    job_id: str = Field(description="生成该 checkpoint 的作业 ID。")
    document_version: int = Field(description="checkpoint 对应的文档版本。")
    head_snapshot_id: str = Field(description="提交后的 head snapshot ID。")
    timeline_manifest_id: str = Field(description="checkpoint 对应的 timeline manifest ID。")
    working_snapshot_id: str = Field(description="可恢复工作快照 ID。")
    next_segment_cursor: int = Field(ge=0, description="恢复时下一个待处理段的游标。")
    completed_segment_ids: list[str] = Field(default_factory=list, description="已完成段 ID 列表。")
    remaining_segment_ids: list[str] = Field(default_factory=list, description="剩余待完成段 ID 列表。")
    status: Literal["paused", "cancelled_partial", "resumable"] = Field(description="checkpoint 当前状态。")
    resume_token: str | None = Field(default=None, description="恢复该 checkpoint 的 token。")
    updated_at: datetime = Field(default_factory=_now_utc, description="checkpoint 最后更新时间。")


class CurrentCheckpointResponse(BaseModel):
    checkpoint: CheckpointState | None = Field(default=None, description="当前可恢复 checkpoint；若不存在则为 null。")


class MaterializeCheckpointRequest(BaseModel):
    document_id: str = Field(min_length=1, description="目标文档 ID。")
    base_document_version: int = Field(ge=1, description="预期当前文档版本号。")
    working_snapshot_id: str = Field(min_length=1, description="预期 checkpoint 关联的工作快照 ID。")


class MaterializeCheckpointResponse(BaseModel):
    document_id: str = Field(description="目标文档 ID。")
    document_version: int = Field(ge=1, description="物化提交后的新正式文档版本号。")
    head_snapshot_id: str = Field(description="物化提交后的新 head 快照 ID。")
    timeline_manifest_id: str | None = Field(default=None, description="新版本前缀时间线 ID；无已完成前缀时为 null。")
    playback_coverage: Literal["none", "partial", "complete"] = Field(
        default="none",
        description="物化后的音频播放覆盖度。",
    )
    ready_segment_count: int = Field(default=0, description="已完成并保留 ready 的段数量。")
    pending_segment_count: int = Field(default=0, description="保留内容且转为 pending 待渲染的段数量。")
    history: EditHistorySummary = Field(default_factory=EditHistorySummary, description="最新历史栈摘要。")


class PlaybackMapEntry(BaseModel):
    segment_id: str = Field(description="段 ID。")
    order_key: int = Field(description="段顺序。")
    audio_sample_span: tuple[int, int] = Field(description="该段在整条音频中的 sample 区间。")


class PlaybackMapResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    composition_manifest_id: str | None = Field(default=None, description="若当前版本已有导出 composition，则为对应资产 ID。")
    playable_sample_span: tuple[int, int] | None = Field(default=None, description="整条可播放 sample 区间。")
    entries: list[PlaybackMapEntry] = Field(default_factory=list, description="按段顺序排列的播放区间列表。")


class TimelineBlockEntry(BaseModel):
    block_asset_id: str = Field(description="block 资产 ID。")
    segment_ids: list[str] = Field(default_factory=list, description="该 block 包含的段 ID 列表。")
    start_sample: int = Field(description="block 在整条时间线中的起始 sample。")
    end_sample: int = Field(description="block 在整条时间线中的结束 sample。")
    audio_sample_count: int = Field(description="block 音频 sample 数。")
    audio_url: str = Field(description="block 音频地址。")


class TimelineSegmentEntry(BaseModel):
    segment_id: str = Field(description="段 ID。")
    order_key: int = Field(description="段顺序。")
    start_sample: int = Field(description="段在整条时间线中的起始 sample。")
    end_sample: int = Field(description="段在整条时间线中的结束 sample。")
    render_status: str = Field(default="ready", description="段当前渲染状态。")
    group_id: str | None = Field(default=None, description="若该段属于某个 group，则为 group ID。")
    render_profile_id: str | None = Field(default=None, description="生效的 render profile ID。")
    voice_binding_id: str | None = Field(default=None, description="生效的 voice binding ID。")


class TimelineEdgeEntry(BaseModel):
    edge_id: str = Field(description="边 ID。")
    left_segment_id: str = Field(description="左侧段 ID。")
    right_segment_id: str = Field(description="右侧段 ID。")
    pause_duration_seconds: float = Field(description="用户设置的停顿秒数。")
    boundary_strategy: str = Field(description="请求的边界策略。")
    effective_boundary_strategy: str = Field(description="实际生效的边界策略。")
    boundary_start_sample: int = Field(description="边界音频起始 sample。")
    boundary_end_sample: int = Field(description="边界音频结束 sample。")
    pause_start_sample: int = Field(description="停顿区间起始 sample。")
    pause_end_sample: int = Field(description="停顿区间结束 sample。")


class TimelineMarkerEntry(BaseModel):
    marker_id: str = Field(description="marker ID。")
    marker_type: Literal[
        "segment_start",
        "segment_end",
        "edge_gap_start",
        "edge_gap_end",
        "block_start",
        "block_end",
    ] = Field(description="marker 类型，用于标记段、边与 block 的关键 sample 位置。")
    sample: int = Field(description="marker 所在 sample 位置。")
    related_id: str = Field(description="与该 marker 关联的段、边或 block ID。")


class TimelineManifest(BaseModel):
    timeline_manifest_id: str = Field(description="timeline manifest ID。")
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="该时间线对应的文档版本。")
    timeline_version: int = Field(description="时间线版本号。")
    sample_rate: int = Field(description="整条时间线采样率。")
    playable_sample_span: tuple[int, int] = Field(description="整条时间线可播放 sample 区间。")
    block_entries: list[TimelineBlockEntry] = Field(default_factory=list, description="按顺序排列的 block 条目。")
    segment_entries: list[TimelineSegmentEntry] = Field(default_factory=list, description="按顺序排列的 segment 条目。")
    edge_entries: list[TimelineEdgeEntry] = Field(default_factory=list, description="按顺序排列的 edge 条目。")
    markers: list[TimelineMarkerEntry] = Field(default_factory=list, description="供前端 seek 和标记显示使用的 marker 列表。")
    created_at: datetime = Field(default_factory=_now_utc, description="manifest 创建时间。")


class CompositionResponse(BaseModel):
    composition_manifest_id: str = Field(description="composition 资产 ID。")
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="该 composition 对应的文档版本。")
    materialized_audio_available: bool = Field(description="是否已有可直接下载的整条音频。")
    audio_delivery: AudioDeliveryDescriptor = Field(description="整条音频的下载描述。")

    @model_validator(mode="after")
    def _validate_non_expiring_delivery(self) -> "CompositionResponse":
        if self.audio_delivery.expires_at is not None:
            raise ValueError("CompositionResponse.audio_delivery.expires_at must be null for formal assets.")
        return self


class GroupListResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    items: list[SegmentGroup] = Field(default_factory=list, description="当前版本中的全部组。")


class RenderProfileListResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    items: list[RenderProfile] = Field(default_factory=list, description="当前版本中的全部 render profile。")


class VoiceBindingListResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    items: list[VoiceBinding] = Field(default_factory=list, description="当前版本中的全部 voice/model binding。")


class ExportRequestBase(BaseModel):
    document_version: int = Field(ge=1, description="要导出的已提交 document_version。")
    target_dir: str = Field(description="导出根目录，强制要求绝对路径。")
    overwrite_policy: Literal["fail", "replace", "new_folder"] = Field(
        default="fail",
        description="自动命名后的最终导出产物发生重名时的处理策略。",
    )


class SegmentExportRequest(ExportRequestBase):
    pass


class CompositionExportRequest(ExportRequestBase):
    pass


class ExportAudioRequest(BaseModel):
    kind: Literal["segments", "composition"] = Field(description="要导出的音频类型。")
    overwrite_policy: Literal["fail", "replace", "new_folder"] = Field(
        default="fail",
        description="自动命名后的最终导出产物发生重名时的处理策略。",
    )


class ExportSubtitleRequest(BaseModel):
    enabled: bool = Field(default=False, description="是否同时导出字幕文件。")
    format: Literal["srt"] = Field(default="srt", description="当前字幕导出格式；v1 仅支持 `srt`。")
    offset_seconds: float = Field(default=0.0, description="作用于全部字幕段的全局时间偏移。")
    strip_trailing_punctuation: bool = Field(
        default=False,
        description="是否在字幕文本中去除每段段末标点与尾随闭合符。",
    )

    @field_validator("offset_seconds", mode="before")
    @classmethod
    def _validate_offset_precision(cls, value: object) -> object:
        try:
            decimal_value = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError("offset_seconds must be a valid decimal number.") from exc
        normalized = decimal_value.quantize(Decimal("0.1"))
        if normalized != decimal_value:
            raise ValueError("offset_seconds must use 0.1 precision.")
        return float(decimal_value)


class ExportRequest(BaseModel):
    document_version: int = Field(ge=1, description="要导出的已提交 document_version。")
    target_dir: str = Field(description="导出根目录，强制要求绝对路径。")
    audio: ExportAudioRequest = Field(description="音频导出选项。")
    subtitle: ExportSubtitleRequest = Field(
        default_factory=ExportSubtitleRequest,
        description="字幕导出选项；未启用时保持兼容现状。",
    )


class ExportSubtitleManifest(BaseModel):
    format: Literal["srt"] = Field(description="本次导出的字幕格式。")
    offset_seconds: float = Field(description="本次字幕导出的全局时间偏移。")
    strip_trailing_punctuation: bool = Field(
        default=False,
        description="本次字幕导出是否去除了段末标点与尾随闭合符。",
    )


class SegmentBatchRenderProfilePatchRequest(BaseModel):
    segment_ids: list[str] = Field(min_length=1, description="要批量绑定 render profile 的段 ID 列表。")
    patch: RenderProfilePatchRequest = Field(description="要应用到这批段的新 profile patch。")

    @model_validator(mode="after")
    def _validate_unique_segment_ids(self) -> "SegmentBatchRenderProfilePatchRequest":
        if len(set(self.segment_ids)) != len(self.segment_ids):
            raise ValueError("Batch render profile segment ids must be unique.")
        return self


class SegmentBatchVoiceBindingPatchRequest(BaseModel):
    segment_ids: list[str] = Field(min_length=1, description="要批量绑定 voice/model 的段 ID 列表。")
    patch: VoiceBindingPatchRequest = Field(description="要应用到这批段的新 voice binding patch。")

    @model_validator(mode="after")
    def _validate_unique_segment_ids(self) -> "SegmentBatchVoiceBindingPatchRequest":
        if len(set(self.segment_ids)) != len(self.segment_ids):
            raise ValueError("Batch voice binding segment ids must be unique.")
        return self


class ExportOutputManifest(BaseModel):
    export_kind: Literal["segments", "composition"] = Field(description="导出类型。")
    target_dir: str = Field(description="最终导出落点所在目录；分段导出为自动创建的导出目录，整条导出为用户选择的导出根目录。")
    files: list[str] = Field(default_factory=list, description="本次导出的全部文件路径。")
    audio_files: list[str] = Field(default_factory=list, description="本次导出的全部音频文件路径。")
    subtitle_files: list[str] = Field(default_factory=list, description="本次导出的全部字幕文件路径。")
    segment_files: list[str] = Field(default_factory=list, description="分段导出的 wav 文件列表。")
    composition_file: str | None = Field(default=None, description="整条音频导出的 wav 文件路径。")
    composition_manifest_id: str | None = Field(default=None, description="若导出类型为 composition，则为对应正式资产 ID。")
    subtitle_manifest: ExportSubtitleManifest | None = Field(default=None, description="若导出了字幕，则为对应字幕元信息。")
    manifest_file: str = Field(description="导出 manifest 文件路径。")
    exported_at: datetime = Field(default_factory=_now_utc, description="导出完成时间。")


class ExportJobResponse(BaseModel):
    export_job_id: str = Field(description="导出作业 ID。")
    document_id: str = Field(description="所属文档 ID。")
    document_version: int = Field(description="导出的文档版本。")
    timeline_manifest_id: str = Field(description="导出使用的 timeline manifest ID。")
    export_kind: Literal["segments", "composition"] = Field(description="导出类型。")
    subtitle: ExportSubtitleRequest = Field(
        default_factory=ExportSubtitleRequest,
        description="本次导出作业使用的字幕选项；未启用时保持默认值。",
    )
    status: Literal["queued", "exporting", "completed", "failed"] = Field(description="导出作业当前状态。")
    target_dir: str = Field(description="解析后的导出根目录。")
    overwrite_policy: Literal["fail", "replace", "new_folder"] = Field(description="自动命名后的最终导出产物发生重名时的处理策略。")
    progress: float = Field(default=0.0, ge=0.0, le=1.0, description="当前导出进度，范围 0~1。")
    message: str = Field(default="", description="当前导出进度说明。")
    output_manifest: ExportOutputManifest | None = Field(default=None, description="导出成功后的输出清单。")
    staging_dir: str | None = Field(default=None, description="导出执行中的 staging 目录；终态时通常为 null。")
    updated_at: datetime = Field(default_factory=_now_utc, description="作业最后更新时间。")


class ExportJobRecord(ExportJobResponse):
    created_at: datetime = Field(default_factory=_now_utc)


class ExportJobAcceptedResponse(BaseModel):
    job: ExportJobResponse = Field(description="已接受的 export job 当前状态。")


class PreviewRequest(BaseModel):
    segment_id: str | None = Field(default=None, description="要预览的段 ID。")
    edge_id: str | None = Field(default=None, description="要预览的边 ID。")
    block_id: str | None = Field(default=None, description="要预览的 block ID。")

    @model_validator(mode="after")
    def _validate_selector(self) -> "PreviewRequest":
        chosen = [self.segment_id, self.edge_id, self.block_id]
        selected_count = sum(value is not None for value in chosen)
        if selected_count != 1:
            raise ValueError("Exactly one of segment_id, edge_id, block_id must be provided.")
        return self


class PreviewResponse(BaseModel):
    preview_asset_id: str = Field(description="预览资产 ID。")
    preview_kind: Literal["segment", "edge", "block"] = Field(description="预览资产类型。")
    audio_delivery: AudioDeliveryDescriptor = Field(description="带过期时间的预览音频描述。")

    @model_validator(mode="after")
    def _validate_expiring_delivery(self) -> "PreviewResponse":
        if self.audio_delivery.expires_at is None:
            raise ValueError("PreviewResponse.audio_delivery.expires_at is required.")
        return self


class StandardizationPreviewRequest(BaseModel):
    raw_text: str = Field(min_length=1, description="待标准化预览的原始全文文本。")
    text_language: str = Field(default="auto", description="文本语言，支持 `auto`、`zh`、`ja`、`en`。")
    request_id: str | None = Field(default=None, description="可选请求 ID，仅用于追踪。")
    segment_limit: int = Field(default=80, ge=1, le=500, description="当前页最多返回的 preview 段数。")
    cursor: int | None = Field(default=None, ge=0, description="下一页游标；null 表示从头开始。")
    include_language_analysis: bool = Field(default=True, description="是否包含语言分析结果。")


class StandardizationPreviewSegment(BaseModel):
    order_key: int = Field(description="preview 段顺序。")
    text: str = Field(description="切分后的段文本。")
    detected_language: ResolvedLanguage | None = Field(default=None, description="段级语言；未分析时为 null。")
    inference_exclusion_reason: InferenceExclusionReason | None = Field(
        default=None,
        description="段是否进入推理主路径的排除原因；未分析时为 null。",
    )
    warnings: list[str] = Field(default_factory=list, description="当前段的 warning 列表。")


class StandardizationPreviewResponse(BaseModel):
    analysis_stage: Literal["light", "complete"] = Field(description="本次 preview 的分析阶段。")
    document_char_count: int = Field(ge=0, description="预览输入的字符数。")
    total_segments: int = Field(ge=0, description="标准化后的总段数。")
    next_cursor: int | None = Field(default=None, description="下一页游标；无下一页时为 null。")
    resolved_document_language: ResolvedLanguage | None = Field(default=None, description="文档级解析语言。")
    language_detection_source: Literal["explicit", "auto"] | None = Field(
        default=None,
        description="语言检测来源；未分析时为 null。",
    )
    warnings: list[str] = Field(default_factory=list, description="文档级 warning 列表。")
    segments: list[StandardizationPreviewSegment] = Field(default_factory=list, description="当前页 preview 段列表。")


class SegmentAssetResponse(BaseModel):
    render_asset_id: str = Field(description="段正式资产 ID。")
    segment_id: str = Field(description="所属段 ID。")
    render_version: int = Field(description="该资产对应的 render_version。")
    audio_delivery: AudioDeliveryDescriptor = Field(description="正式段音频的访问描述。")

    @model_validator(mode="after")
    def _validate_non_expiring_delivery(self) -> "SegmentAssetResponse":
        if self.audio_delivery.expires_at is not None:
            raise ValueError("SegmentAssetResponse.audio_delivery.expires_at must be null for formal assets.")
        return self


class BoundaryAssetResponse(BaseModel):
    boundary_asset_id: str = Field(description="边界正式资产 ID。")
    left_segment_id: str = Field(description="左侧段 ID。")
    right_segment_id: str = Field(description="右侧段 ID。")
    edge_version: int = Field(description="该资产对应的 edge_version。")
    audio_delivery: AudioDeliveryDescriptor = Field(description="正式边界音频的访问描述。")

    @model_validator(mode="after")
    def _validate_non_expiring_delivery(self) -> "BoundaryAssetResponse":
        if self.audio_delivery.expires_at is not None:
            raise ValueError("BoundaryAssetResponse.audio_delivery.expires_at must be null for formal assets.")
        return self


class BaselineSnapshotResponse(BaseModel):
    baseline_snapshot: DocumentSnapshot | None = Field(default=None, description="baseline 快照；若尚未初始化则为 null。")


class EditSessionSnapshotResponse(BaseModel):
    session_status: Literal["empty", "initializing", "ready", "failed"] = Field(default="empty", description="当前会话状态。")
    document_id: str | None = Field(default=None, description="当前活动文档 ID。")
    document_version: int | None = Field(default=None, description="当前 head 对应的版本号。")
    source_text: str | None = Field(
        default=None,
        description="保留原始换行的全文文本，供 WorkspaceEditorHost 组合式布局使用。",
    )
    default_render_profile_id: str | None = Field(default=None, description="默认 session-scope render profile ID。")
    default_voice_binding_id: str | None = Field(default=None, description="默认 session-scope voice binding ID。")
    baseline_version: int | None = Field(default=None, description="baseline 版本号。")
    head_version: int | None = Field(default=None, description="head 版本号。")
    total_segment_count: int = Field(default=0, description="当前版本的段总数。")
    total_edge_count: int = Field(default=0, description="当前版本的边总数。")
    ready_segment_count: int = Field(default=0, description="已有正式段资产的段数量。")
    ready_block_count: int = Field(default=0, description="当前 timeline 中 ready block 数量。")
    timeline_manifest_id: str | None = Field(default=None, description="当前版本的权威 timeline manifest ID。")
    composition_manifest_id: str | None = Field(default=None, description="若当前版本已有导出 composition，则为其资产 ID。")
    composition_audio_url: str | None = Field(default=None, description="兼容整条音频地址；未导出时为 null。")
    playable_sample_span: tuple[int, int] | None = Field(default=None, description="当前版本整体可播放 sample 区间。")
    active_job: RenderJobResponse | None = Field(default=None, description="当前活动作业；若无则为 null。")
    history: EditHistorySummary = Field(
        default_factory=EditHistorySummary,
        description="当前文档的快照级 Undo/Redo 历史摘要。",
    )
    preset_resolution_map: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="当前 head 快照中各 voice_binding 的预设解析状态映射。",
    )
    segments: list[EditableSegmentResponse] = Field(default_factory=list, description="内联返回的段列表；大文档时可能为空。")
    edges: list[EditableEdgeResponse] = Field(default_factory=list, description="内联返回的边列表；大文档时可能为空。")


class ApplyDefaultConfigPatch(BaseModel):
    render_profile: RenderProfilePatchRequest | None = Field(default=None, description="项目默认采样参数补丁。")
    voice_binding: VoiceBindingPatchRequest | None = Field(default=None, description="项目默认模型/预设绑定补丁。")


class ApplySegmentOp(BaseModel):
    op: Literal["insert", "update", "delete"] = Field(description="段变更操作类型。")
    local_id: str | None = Field(default=None, description="前端临时段 ID（insert 必填）。")
    after_id: str | None = Field(default=None, description="插入锚点（可为已有 serverId 或同批 local_id；null 插在首位）。")
    segment_id: str | None = Field(default=None, description="目标段 ID（update/delete 必填）。")
    text: str | None = Field(default=None, description="段文本。")
    text_language: str | None = Field(default=None, description="段文本语言。")
    binding: VoiceBindingPatchRequest | None = Field(default=None, description="段级模型/预设覆盖。")
    render_profile: RenderProfilePatchRequest | None = Field(default=None, description="段级采样参数覆盖。")
    clear_binding_override: bool = Field(default=False, description="是否清除段级模型/预设覆盖并回退继承。")
    clear_render_profile_override: bool = Field(default=False, description="是否清除段级采样参数覆盖并回退继承。")

    @model_validator(mode="after")
    def _validate_op_fields(self) -> "ApplySegmentOp":
        if self.op == "insert":
            if not self.local_id or not self.local_id.strip():
                raise ValueError("insert op requires non-empty local_id.")
            if self.text is None or not self.text.strip():
                raise ValueError("insert op requires non-empty text.")
        elif not self.segment_id or not self.segment_id.strip():
            raise ValueError(f"{self.op} op requires non-empty segment_id.")
        return self


class ApplyEdgePatch(BaseModel):
    left_id: str = Field(description="左侧段 ID（可为 serverId 或同批 local_id）。")
    right_id: str = Field(description="右侧段 ID（可为 serverId 或同批 local_id）。")
    pause_duration_seconds: float | None = Field(default=None, ge=0.0, le=10.0, description="新的段间停顿秒数。")
    boundary_strategy: str | None = Field(default=None, description="新的边界策略。")

    @model_validator(mode="after")
    def _validate_patch_fields(self) -> "ApplyEdgePatch":
        if self.pause_duration_seconds is None and self.boundary_strategy is None:
            raise ValueError("ApplyEdgePatch requires pause_duration_seconds or boundary_strategy.")
        return self


class ApplyChangesRequest(BaseModel):
    document_id: str | None = Field(default=None, description="目标文档 ID（携带回执时用于校验目标文档）。")
    base_document_version: int = Field(ge=1, description="前端当前基于的文档版本号。")
    default_config_patch: ApplyDefaultConfigPatch | None = Field(default=None, description="项目默认配置更新。")
    apply_default_to_all: bool = Field(default=False, description="是否清除所有段覆盖并统一应用默认配置。")
    segment_ops: list[ApplySegmentOp] = Field(default_factory=list, description="批段变更操作序列。")
    ordered_ids: list[str] | None = Field(default=None, description="可选的新段顺序（支持 serverId 与同批 local_id 混排）。")
    edge_patches: list[ApplyEdgePatch] = Field(default_factory=list, description="批边停顿/策略补丁。")
    trigger_render: bool = Field(default=True, description="是否在提交后立即触发受影响段/边界渲染。")
    target_segment_ids: list[str] | None = Field(default=None, description="可选显式指定额外重推理段 ID 列表。")
    history_label: str | None = Field(default=None, description="历史栈展示标签。")


class ApplyChangesResponse(BaseModel):
    document_version: int = Field(ge=1, description="变更后的目标文档版本号。")
    id_mapping: dict[str, str] = Field(default_factory=dict, description="insert 操作 local_id 到 server_id 的映射。")
    job: RenderJobResponse | None = Field(default=None, description="若触发渲染，则返回已入队的渲染作业。")
    snapshot: EditSessionSnapshotResponse | None = Field(default=None, description="若未触发渲染直接落盘，则返回最新快照。")
    history: EditHistorySummary = Field(default_factory=EditHistorySummary, description="最新历史栈摘要。")


class SegmentListResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    items: list[EditableSegmentResponse] = Field(default_factory=list, description="当前页段列表。")
    next_cursor: int | None = Field(default=None, description="下一页游标；无下一页时为 null。")


class EdgeListResponse(BaseModel):
    document_id: str = Field(description="文档 ID。")
    document_version: int = Field(description="当前版本号。")
    items: list[EditableEdgeResponse] = Field(default_factory=list, description="当前页边列表。")
    next_cursor: int | None = Field(default=None, description="下一页游标；无下一页时为 null。")


class CheckpointWorkingSnapshotProjection(BaseModel):
    snapshot_id: str = Field(description="checkpoint 工作快照 ID。")
    document_id: str = Field(description="所属文档 ID。")
    document_version: int = Field(description="checkpoint 对应文档版本号。")
    default_render_profile_id: str | None = Field(default=None, description="默认 render profile ID。")
    default_voice_binding_id: str | None = Field(default=None, description="默认 voice binding ID。")
    segments: list[EditableSegmentResponse] = Field(default_factory=list, description="完整工作快照段列表。")
    edges: list[EditableEdgeResponse] = Field(default_factory=list, description="完整工作快照边列表。")
    groups: list[SegmentGroup] = Field(default_factory=list, description="完整工作快照分组列表。")
    render_profiles: list[RenderProfile] = Field(default_factory=list, description="完整工作快照参数配置列表。")
    voice_bindings: list[VoiceBinding] = Field(default_factory=list, description="完整工作快照音色绑定列表。")
    preset_resolution_map: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="工作快照中各 voice_binding 的预设解析状态映射。",
    )


class EditorStateResponse(BaseModel):
    state_revision: int = Field(default=0, description="工作区级单调递增修订围栏（阶段 3 启用严格递增）。")
    project_id: str | None = Field(default=None, description="当前工作区项目 ID。")
    workspace_id: str | None = Field(default=None, description="当前活动工作区 ID。")
    session_status: Literal["empty", "initializing", "ready", "failed"] = Field(
        default="empty",
        description="当前编辑会话状态。",
    )
    document_id: str | None = Field(default=None, description="当前活动文档 ID。")
    document_version: int | None = Field(default=None, description="当前 head 文档版本号。")
    head_snapshot_id: str | None = Field(default=None, description="当前 head 快照 ID。")
    snapshot: EditSessionSnapshotResponse = Field(
        default_factory=EditSessionSnapshotResponse,
        description="当前会话快照摘要。",
    )
    segments: list[EditableSegmentResponse] = Field(default_factory=list, description="当前正式 head 全量段列表。")
    edges: list[EditableEdgeResponse] = Field(default_factory=list, description="当前正式 head 全量边列表。")
    groups: list[SegmentGroup] = Field(default_factory=list, description="当前正式 head 全量分组列表。")
    render_profiles: list[RenderProfile] = Field(default_factory=list, description="当前正式 head 全量参数配置列表。")
    voice_bindings: list[VoiceBinding] = Field(default_factory=list, description="当前正式 head 全量音色绑定列表。")
    timeline: TimelineManifest | None = Field(default=None, description="当前版本权威时间线；无播放范围时为 null。")
    history: EditHistorySummary = Field(default_factory=EditHistorySummary, description="当前文档快照级历史摘要。")
    active_job: RenderJobResponse | None = Field(default=None, description="当前活动作业；若无则为 null。")
    checkpoint: CheckpointState | None = Field(default=None, description="当前文档最新 checkpoint（含 cancelled_partial）。")
    checkpoint_working_snapshot: CheckpointWorkingSnapshotProjection | None = Field(
        default=None,
        description="存在合法 checkpoint 时的完整工作快照投影；无 checkpoint 时为 null。",
    )
    playback_coverage: Literal["none", "partial", "complete"] = Field(
        default="none",
        description="当前正式 head 的音频播放覆盖度。",
    )


class EditorOperationReceipt(BaseModel):
    client_request_id: str = Field(min_length=1, description="客户端幂等请求 ID。")
    action: str = Field(min_length=1, description="业务动作名。")
    fingerprint: str = Field(min_length=1, description="规范化请求指纹。")
    expected_state_revision: int | None = Field(default=None, description="请求预期的工作区修订。")
    expected_document_id: str | None = Field(default=None, description="请求预期的文档 ID。")
    expected_document_version: int | None = Field(default=None, description="请求预期的文档版本。")
    expected_project_id: str | None = Field(default=None, description="请求预期的项目 ID。")
    expected_workspace_id: str | None = Field(default=None, description="请求预期的工作区 ID。")
    status: Literal["registered", "accepted", "finished"] = Field(
        default="registered",
        description="最小回执状态。",
    )
    outcome: str | None = Field(
        default=None,
        description="确定性结果标签（如 applied / not_applied / completed / paused / cancelled_partial / failed / pending_recovery）。",
    )
    job_id: str | None = Field(default=None, description="关联渲染作业 ID。")
    id_mapping: dict[str, str] = Field(default_factory=dict, description="insert 精确 local_id -> server_id 映射。")
    result_state_revision: int | None = Field(default=None, description="操作结果工作区修订。")
    result_project_id: str | None = Field(default=None, description="操作结果项目 ID。")
    result_workspace_id: str | None = Field(default=None, description="操作结果工作区 ID。")
    result_document_id: str | None = Field(default=None, description="操作结果文档 ID。")
    result_document_version: int | None = Field(default=None, description="操作结果文档版本号。")
    result_snapshot_id: str | None = Field(default=None, description="操作结果快照 ID。")
    result_checkpoint_id: str | None = Field(default=None, description="操作结果 checkpoint ID。")
    committed: bool = Field(default=False, description="本次操作是否已产生正式提交。")
    install_token: str | None = Field(default=None, description="关联工程安装日志 token。")
    response_payload: dict[str, Any] | None = Field(default=None, description="重放返回的序列化业务响应。")
    error_code: str | None = Field(default=None, description="结构化错误码。")
    error_detail: str | None = Field(default=None, description="错误详情。")
    created_at: datetime = Field(default_factory=_now_utc, description="创建时间。")
    updated_at: datetime = Field(default_factory=_now_utc, description="更新时间。")


class ResolveOperationRequest(BaseModel):
    action: str = Field(min_length=1, description="原动作名。")
    fingerprint: str = Field(min_length=1, description="原请求规范化指纹。")
    expected_state_revision: int | None = Field(default=None, description="原请求预期工作区修订。")
