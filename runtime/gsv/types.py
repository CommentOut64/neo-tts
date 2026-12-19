from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .language import LanguageResolution


def _absolute(value: str | Path) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"Runtime resources must use absolute paths: {value!r}")
    return str(path.resolve())


def _mapping(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(value or {}))


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    resources_root: str
    device: str = "cpu"
    dtype: str = "auto"
    g2p_provider: str = "official"
    processing_revision: str = "s1"
    cache_budget: int = 0
    reference_cache_entries: int = 32
    reference_cache_bytes: int = 256 * 1024 * 1024
    shared_resource_revision: str = ""
    frontend_pool: Any = field(default=None, repr=False, compare=False)
    cnhubert_path: str | None = None
    bert_path: str | None = None
    # S4-B 独立加速开关（每项独立可测、可回退）
    allow_tf32: bool = False
    enable_static_kv: bool = True
    enable_remove_weight_norm: bool = True
    enable_ge_cache: bool = True
    enable_inference_mode: bool = True
    # None 表示自动策略：仅在 CUDA 半精度（float16/bfloat16）下启用，FP32/CPU 保持关闭；显式 bool 可强制覆盖
    enable_cuda_graph: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "resources_root", _absolute(self.resources_root))
        if self.device not in {"cpu", "cuda", "auto"}:
            raise ValueError("device must be cpu, cuda, or auto")
        if self.g2p_provider != "official":
            raise ValueError("Only the official G2P provider is supported")
        if self.cache_budget < 0:
            raise ValueError("cache_budget cannot be negative")
        if self.reference_cache_entries < 1 or self.reference_cache_bytes < 0:
            raise ValueError("reference cache limits must be non-negative")
        if self.dtype not in {"auto", "float32", "float16", "bfloat16", "half"}:
            raise ValueError("dtype must be auto, float32, float16, or bfloat16")
        for name in ("cnhubert_path", "bert_path"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _absolute(value))


@dataclass(frozen=True, slots=True)
class ModelSpec:
    gpt_path: str
    sovits_path: str
    config_path: str | None = None
    model_revision: str = ""
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "gpt_path", _absolute(self.gpt_path))
        object.__setattr__(self, "sovits_path", _absolute(self.sovits_path))
        if self.config_path:
            object.__setattr__(self, "config_path", _absolute(self.config_path))
        object.__setattr__(self, "capabilities", tuple(self.capabilities))


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    gpt_revision: str
    sovits_revision: str
    sample_rate: int
    quantizer: str = ""
    device: str = "cpu"
    dtype: str = "float32"
    capabilities: tuple[str, ...] = ()
    # S4-A5 面向未来模型族（v3/v4/v5）的边界能力预留标志
    supports_latent_boundary: bool = True
    boundary_mode: str = "latent_overlap"


@dataclass(frozen=True, slots=True)
class ModelLease:
    lease_id: str
    spec: ModelSpec
    identity: ModelIdentity
    backend: Any = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class Control:
    """推理控制上下文。

    非阻塞取消契约：调用方传入的 ``should_cancel`` 必须是非阻塞、无锁等待、
    且不访问 GPU 状态的内存标志读取，以确保 GPT 步级取消检查零同步开销。
    """

    request_id: str | None = None
    job_id: str | None = None
    segment_id: str | None = None
    edge_id: str | None = None
    should_cancel: Any = field(default=None, repr=False, compare=False)
    attempt: int | None = None

    def cancelled(self) -> bool:
        return callable(self.should_cancel) and bool(self.should_cancel())


@dataclass(frozen=True, slots=True)
class ReferenceRequest:
    audio_path: str
    text: str
    language: str
    identity: str = ""
    content_revision: str = ""
    language_resolution: LanguageResolution | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "audio_path", _absolute(self.audio_path))


@dataclass(frozen=True, slots=True)
class SpeakerFeatureKey:
    audio_revision: str
    sovits_revision: str
    cnhubert_revision: str
    sv_revision: str
    spectrogram_revision: str


@dataclass(frozen=True, slots=True)
class StyleSemanticKey:
    audio_revision: str
    cnhubert_revision: str
    quantizer_revision: str


@dataclass(frozen=True, slots=True)
class StyleTextKey:
    text_revision: str
    language: str
    g2p_revision: str
    bert_tokenizer_revision: str


@dataclass(frozen=True, slots=True)
class SpeakerFeatures:
    """Speaker reference features; payload is runtime-owned and optional for adapters."""

    reference: ReferenceRequest
    payload: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class StyleFeatures:
    """Optional style exemplar features. S1 carries this contract only."""

    reference: ReferenceRequest
    payload: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class ReferenceBundle:
    speaker_reference: ReferenceRequest
    style_reference: ReferenceRequest | None = None
    model_revision: str = ""
    resource_revision: str = ""
    processing_revision: str = ""

    @property
    def style_reference_exemplar(self) -> ReferenceRequest | None:
        return self.style_reference

    # Single-reference compatibility projection used by existing adapters/tests.
    @property
    def audio_path(self) -> str:
        return self.speaker_reference.audio_path

    @property
    def text(self) -> str:
        return self.speaker_reference.text

    @property
    def language(self) -> str:
        return self.speaker_reference.language

    @property
    def identity(self) -> str:
        return self.speaker_reference.identity

    @property
    def content_revision(self) -> str:
        return self.speaker_reference.content_revision


@dataclass(frozen=True, slots=True)
class ReferenceFeatures:
    reference_id: str
    content_revision: str
    model_revision: str
    sample_rate: int
    sovits_revision: str = ""
    processing_revision: str = ""
    resource_revision: str = ""
    semantic_tokens: tuple[int, ...] = ()
    phones: tuple[int, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    payload: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "semantic_tokens", tuple(self.semantic_tokens))
        object.__setattr__(self, "phones", tuple(self.phones))
        object.__setattr__(self, "metadata", _mapping(self.metadata))


@dataclass(frozen=True, slots=True)
class RenderConfig:
    top_k: int = 15
    top_p: float = 1.0
    temperature: float = 1.0
    speed: float = 1.0
    noise_scale: float = 0.35
    margin_frame_count: int = 6
    boundary_overlap_frame_count: int = 6
    boundary_padding_frame_count: int = 4
    boundary_result_frame_count: int = 6
    seed: int | None = None
    # S4-A5 面向未来模型族的参数透传位（对未知模型专属参数不报错丢弃）
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra", _mapping(self.extra))


@dataclass(frozen=True, slots=True)
class SegmentRequest:
    segment_id: str
    text: str
    language: str = "auto"
    render_version: int = 1
    language_resolution: LanguageResolution | None = None
    precomputed_text: Any = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class SegmentTextResult:
    segment: SegmentRequest
    text_frontend: Any = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class BoundaryRequest:
    edge_id: str
    left_segment_id: str
    right_segment_id: str
    edge_version: int = 1
    strategy: str = "latent_overlap_then_equal_power_crossfade"
    effective_strategy: str | None = None


@dataclass(frozen=True, slots=True)
class SegmentResult:
    segment_id: str
    render_version: int
    sample_rate: int
    audio: Any
    frame_count: int = 0
    phones: tuple[int, ...] = ()
    semantic: tuple[int, ...] = ()
    left_margin_audio: Any = None
    right_margin_audio: Any = None
    trace: Mapping[str, Any] = field(default_factory=dict)
    # S4-A5 不透明边界编辑载荷（仅由对应模型族 acoustic.render_boundary 消费）
    edit_context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "phones", tuple(self.phones))
        object.__setattr__(self, "semantic", tuple(self.semantic))
        object.__setattr__(self, "trace", _mapping(self.trace))
        object.__setattr__(self, "edit_context", _mapping(self.edit_context))


@dataclass(frozen=True, slots=True)
class BoundaryResult:
    edge_id: str
    left_segment_id: str
    right_segment_id: str
    edge_version: int
    sample_rate: int
    audio: Any
    strategy: str
    trace: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "trace", _mapping(self.trace))


@dataclass(frozen=True, slots=True)
class SynthesisRequest:
    text: str
    reference: ReferenceRequest
    config: RenderConfig = field(default_factory=RenderConfig)
    language: str = "auto"
    model_spec: ModelSpec | None = None
    language_resolution: LanguageResolution | None = None


@dataclass(frozen=True, slots=True)
class SynthesisResult:
    sample_rate: int
    audio: Any
    trace: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "trace", _mapping(self.trace))


@dataclass(frozen=True, slots=True)
class RuntimeDescription:
    name: str
    version: str
    processing_revision: str
    capabilities: tuple[str, ...]
    device: str
    dtype: str
