from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Literal

from backend.app.core.exceptions import EditSessionNotFoundError
from backend.app.inference.asset_fingerprint import cached_content_sha256, fingerprint_text
from backend.app.schemas.edit_session import (
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    ReferenceBindingOverride,
    RenderProfile,
    VoiceBinding,
)
from backend.app.services.reference_binding import build_binding_key, merge_reference_override
from backend.app.services.session_reference_asset_service import SessionReferenceAsset
from backend.app.services.model_catalog import ModelCatalogService


def effective_voice_binding_id(snapshot: DocumentSnapshot, segment: EditableSegment) -> str | None:
    """Resolve inheritance without loading models or changing the saved configuration."""
    binding_id = snapshot.default_voice_binding_id
    if segment.group_id is not None:
        group = next((item for item in snapshot.groups if item.group_id == segment.group_id), None)
        if group is None:
            raise EditSessionNotFoundError(f"Segment group '{segment.group_id}' not found.")
        if group.voice_binding_id is not None:
            binding_id = group.voice_binding_id
    return segment.voice_binding_id if segment.voice_binding_id is not None else binding_id


@dataclass(frozen=True)
class ResolvedSegmentConfig:
    segment: EditableSegment
    render_profile: RenderProfile
    voice_binding: VoiceBinding
    render_context_fingerprint: str
    model_cache_key: str
    resolved_reference: "ResolvedReferenceSelection | None" = None

    @property
    def render_profile_fingerprint(self) -> str:
        return self.render_context_fingerprint


@dataclass(frozen=True)
class ResolvedReferenceSelection:
    binding_key: str
    source: Literal["preset", "custom"]
    reference_scope: str
    reference_identity: str
    reference_audio_path: str
    reference_audio_fingerprint: str
    reference_text: str
    reference_text_fingerprint: str
    reference_language: str
    style_reference_audio_path: str | None = None
    style_reference_text: str | None = None
    style_reference_language: str | None = None


@dataclass(frozen=True)
class ResolvedEdgeConfig:
    edge: EditableEdge
    left_binding: VoiceBinding
    right_binding: VoiceBinding
    effective_boundary_strategy: str


@dataclass(frozen=True)
class FrozenPresetSnapshot:
    model_id: str
    model_revision: str
    preset_id: str
    preset_revision: str
    audio_path: str
    audio_sha256: str
    reference_text: str
    reference_language: str
    preset_name_snapshot: str = "default"
    emotion_label_snapshot: str | None = None
    source: str = "preset_managed"
    audio_suffix: str = ".wav"


def load_workspace_preset_snapshot(assets_root: Path, preset_revision: str) -> FrozenPresetSnapshot | None:
    """从当前 workspace 已展开的 references/presets/<preset_revision>/ 读取并校验冻结预设快照。"""
    cleaned_rev = (preset_revision or "").strip()
    if not cleaned_rev or "/" in cleaned_rev or "\\" in cleaned_rev or cleaned_rev in {".", ".."}:
        return None
    snapshot_dir = assets_root / "references" / "presets" / cleaned_rev
    meta_path = snapshot_dir / "metadata.json"
    if not snapshot_dir.is_dir() or snapshot_dir.is_symlink() or not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(metadata, dict):
        return None
    suffix = str(metadata.get("audio_suffix") or ".wav").lower()
    if not suffix.startswith(".") or "/" in suffix or "\\" in suffix:
        suffix = ".wav"
    audio_path = snapshot_dir / f"speaker{suffix}"
    if not audio_path.is_file() or audio_path.is_symlink():
        return None
    expected_sha = str(metadata.get("audio_sha256") or "")
    try:
        actual_sha = cached_content_sha256(audio_path)
    except OSError:
        return None
    if expected_sha and actual_sha != expected_sha:
        return None
    ref_text = str(metadata.get("reference_text") or "")
    ref_lang = str(metadata.get("reference_language") or "")
    if not ref_text.strip() or not ref_lang.strip():
        return None
    return FrozenPresetSnapshot(
        model_id=str(metadata.get("model_id") or ""),
        model_revision=str(metadata.get("model_revision") or ""),
        preset_id=str(metadata.get("preset_id") or ""),
        preset_revision=cleaned_rev,
        audio_path=str(audio_path.resolve()),
        audio_sha256=actual_sha,
        reference_text=ref_text,
        reference_language=ref_lang,
        preset_name_snapshot=str(metadata.get("preset_name_snapshot") or "default"),
        emotion_label_snapshot=(
            str(metadata["emotion_label_snapshot"])
            if metadata.get("emotion_label_snapshot") is not None
            else None
        ),
        source=str(metadata.get("source") or "preset_managed"),
        audio_suffix=suffix,
    )


def classify_preset_resolution(
    *,
    model_id: str | None,
    model_revision: str = "",
    preset_id: str | None,
    preset_revision: str = "",
    model_catalog: ModelCatalogService | None,
    preset_snapshot_resolver: Callable[[str], FrozenPresetSnapshot | None] | None,
) -> dict[str, Any]:
    """判定预设在当前工作区与全局 catalog 中的解析状态。"""
    resolved_model_id = (model_id or "").strip()
    resolved_preset_id = (preset_id or "").strip()
    if model_catalog is not None and resolved_model_id and resolved_model_id != "gpt-sovits-v2":
        try:
            model, preset = model_catalog.resolve(
                model_id=resolved_model_id,
                model_revision=model_revision,
                preset_id=resolved_preset_id or None,
                preset_revision=preset_revision,
            )
            return {
                "status": "matched",
                "model_id": model.model_id,
                "model_revision": model.model_revision,
                "preset_id": preset.preset_id,
                "preset_revision": preset.preset_revision,
                "source": "catalog",
            }
        except (LookupError, ValueError):
            if preset_snapshot_resolver is not None and preset_revision:
                snapshot = preset_snapshot_resolver(preset_revision)
                if snapshot is not None:
                    # 区分全局预设被删 vs 全局预设存在但内容已改
                    try:
                        model_catalog.get_preset(resolved_model_id, resolved_preset_id)
                        status_code = "preset_modified_using_snapshot"
                    except (LookupError, ValueError):
                        status_code = "preset_missing_using_snapshot"
                    return {
                        "status": status_code,
                        "model_id": resolved_model_id,
                        "model_revision": model_revision,
                        "preset_id": resolved_preset_id or snapshot.preset_id,
                        "preset_revision": preset_revision,
                        "source": "project_snapshot",
                    }
            return {
                "status": "reference_missing",
                "model_id": resolved_model_id,
                "model_revision": model_revision,
                "preset_id": resolved_preset_id,
                "preset_revision": preset_revision,
                "source": "none",
            }
    if preset_snapshot_resolver is not None and preset_revision:
        snapshot = preset_snapshot_resolver(preset_revision)
        if snapshot is not None:
            return {
                "status": "preset_missing_using_snapshot",
                "model_id": resolved_model_id,
                "model_revision": model_revision,
                "preset_id": resolved_preset_id or snapshot.preset_id,
                "preset_revision": preset_revision,
                "source": "project_snapshot",
            }
    return {
        "status": "matched" if resolved_model_id == "gpt-sovits-v2" else "reference_missing",
        "model_id": resolved_model_id,
        "model_revision": model_revision,
        "preset_id": resolved_preset_id,
        "preset_revision": preset_revision,
        "source": "legacy" if resolved_model_id == "gpt-sovits-v2" else "none",
    }


class RenderConfigResolver:
    def __init__(
        self,
        *,
        voice_service: object | None = None,
        model_catalog: ModelCatalogService | None = None,
        preset_snapshot_resolver: Callable[[str], FrozenPresetSnapshot | None] | None = None,
    ) -> None:
        self._voice_service = voice_service
        self._model_catalog = model_catalog
        self._preset_snapshot_resolver = preset_snapshot_resolver

    def resolve_segment(self, *, snapshot: DocumentSnapshot, segment_id: str) -> ResolvedSegmentConfig:
        segment = next((item for item in snapshot.segments if item.segment_id == segment_id), None)
        if segment is None:
            raise EditSessionNotFoundError(f"Segment '{segment_id}' not found.")

        render_profile = self._resolve_render_profile(snapshot=snapshot, segment=segment)
        voice_binding = self._resolve_voice_binding(snapshot=snapshot, segment=segment)
        voice_binding = self._resolve_catalog_binding(voice_binding)
        resolved_reference = self._resolve_reference_selection(
            render_profile=render_profile,
            voice_binding=voice_binding,
        )
        effective_render_profile = self._apply_effective_reference(
            render_profile=render_profile,
            resolved_reference=resolved_reference,
        )
        fingerprint_data = {
            "speed": effective_render_profile.speed,
            "top_k": effective_render_profile.top_k,
            "top_p": effective_render_profile.top_p,
            "temperature": effective_render_profile.temperature,
            "noise_scale": effective_render_profile.noise_scale,
            "reference_audio_path": effective_render_profile.reference_audio_path or "",
            "reference_text": effective_render_profile.reference_text or "",
            "reference_language": effective_render_profile.reference_language or "",
            "reference_scope": resolved_reference.reference_scope if resolved_reference is not None else "",
            "reference_identity": resolved_reference.reference_identity if resolved_reference is not None else "",
            "reference_audio_fingerprint": (
                resolved_reference.reference_audio_fingerprint if resolved_reference is not None else ""
            ),
            "reference_text_fingerprint": (
                resolved_reference.reference_text_fingerprint if resolved_reference is not None else ""
            ),
            "model_id": voice_binding.model_id or voice_binding.model_key,
            "model_revision": voice_binding.model_revision,
            "preset_id": voice_binding.preset_id or voice_binding.voice_id,
            "preset_revision": voice_binding.preset_revision,
        }
        extra_overrides = getattr(effective_render_profile, "extra_overrides", None)
        if extra_overrides:
            fingerprint_data["extra_overrides"] = dict(extra_overrides)
        fingerprint_payload = json.dumps(
            fingerprint_data,
            ensure_ascii=True,
            sort_keys=True,
        )
        render_context_fingerprint = hashlib.sha1(fingerprint_payload.encode("utf-8")).hexdigest()
        model_cache_key = build_binding_key(
            voice_id=voice_binding.voice_id,
            model_key=voice_binding.model_id or voice_binding.model_key,
        )
        if voice_binding.model_revision or voice_binding.preset_revision:
            model_cache_key = f"{model_cache_key}:{voice_binding.model_revision}:{voice_binding.preset_revision}"
        return ResolvedSegmentConfig(
            segment=segment,
            render_profile=effective_render_profile,
            voice_binding=voice_binding,
            render_context_fingerprint=render_context_fingerprint,
            model_cache_key=model_cache_key,
            resolved_reference=resolved_reference,
        )

    def _resolve_catalog_binding(self, binding: VoiceBinding) -> VoiceBinding:
        if self._model_catalog is None or not binding.model_id or binding.model_id == "gpt-sovits-v2":
            return binding
        try:
            model, preset = self._model_catalog.resolve(
                model_id=binding.model_id,
                model_revision=binding.model_revision,
                preset_id=binding.preset_id,
                preset_revision=binding.preset_revision,
            )
            return binding.model_copy(
                update={
                    "model_key": model.model_id,
                    "model_id": model.model_id,
                    "model_revision": model.model_revision,
                    "preset_id": preset.preset_id,
                    "preset_revision": preset.preset_revision,
                    "gpt_path": model.gpt_path_hint,
                    "sovits_path": model.sovits_path_hint,
                }
            )
        except (LookupError, ValueError):
            if self._preset_snapshot_resolver is not None and binding.preset_revision:
                snapshot = self._preset_snapshot_resolver(binding.preset_revision)
                if snapshot is not None:
                    model = self._model_catalog.get_model(binding.model_id)
                    if binding.model_revision and model.model_revision != binding.model_revision:
                        raise ValueError("Requested model_revision does not match the catalog model.")
                    if model.version_status in {"failed", "incompatible", "missing", "stale"}:
                        raise ValueError("Requested model is read-only degraded and cannot render.")
                    return binding.model_copy(
                        update={
                            "model_key": model.model_id,
                            "model_id": model.model_id,
                            "model_revision": model.model_revision,
                            "gpt_path": model.gpt_path_hint,
                            "sovits_path": model.sovits_path_hint,
                        }
                    )
            raise

    def _resolve_segment_for_edge(
        self,
        *,
        snapshot: DocumentSnapshot,
        segment_id: str,
    ) -> tuple[ResolvedSegmentConfig, bool]:
        try:
            return self.resolve_segment(snapshot=snapshot, segment_id=segment_id), True
        except EditSessionNotFoundError:
            raise
        except (LookupError, ValueError):
            segment = next((item for item in snapshot.segments if item.segment_id == segment_id), None)
            if segment is None:
                raise EditSessionNotFoundError(f"Segment '{segment_id}' not found.")
            return (
                ResolvedSegmentConfig(
                    segment=segment,
                    render_profile=self._resolve_render_profile(snapshot=snapshot, segment=segment),
                    voice_binding=self._resolve_voice_binding(snapshot=snapshot, segment=segment),
                    render_context_fingerprint="",
                    model_cache_key="",
                    resolved_reference=None,
                ),
                False,
            )

    def resolve_edge(self, *, snapshot: DocumentSnapshot, edge_id: str) -> ResolvedEdgeConfig:
        edge = next((item for item in snapshot.edges if item.edge_id == edge_id), None)
        if edge is None:
            raise EditSessionNotFoundError(f"Edge '{edge_id}' not found.")

        left, left_resolved = self._resolve_segment_for_edge(snapshot=snapshot, segment_id=edge.left_segment_id)
        right, right_resolved = self._resolve_segment_for_edge(snapshot=snapshot, segment_id=edge.right_segment_id)
        left_ref = getattr(left, "resolved_reference", None)
        right_ref = getattr(right, "resolved_reference", None)
        # 任一端预设已缺失且无冻结快照时，不可做特征级拼接，安全降级为纯波形交叉淡入
        effective_boundary_strategy = (
            "crossfade_only"
            if not (left_resolved and right_resolved)
            else self.resolve_boundary_strategy(
                left_binding=left.voice_binding,
                right_binding=right.voice_binding,
                requested_strategy=edge.boundary_strategy,
                left_reference_identity=self._effective_reference_key(left_ref),
                right_reference_identity=self._effective_reference_key(right_ref),
                left_speed=left.render_profile.speed,
                right_speed=right.render_profile.speed,
                left_noise_scale=left.render_profile.noise_scale,
                right_noise_scale=right.render_profile.noise_scale,
            )
        )
        return ResolvedEdgeConfig(
            edge=edge,
            left_binding=left.voice_binding,
            right_binding=right.voice_binding,
            effective_boundary_strategy=effective_boundary_strategy,
        )

    @staticmethod
    def _effective_reference_key(ref: ResolvedReferenceSelection | None) -> str | None:
        """构造有效参考三元组身份键，避免无 SessionReferenceAsset 时同绑定不同自定义参考碰撞。"""
        if ref is None:
            return None
        audio_sig = ref.reference_audio_fingerprint or ref.reference_audio_path or ""
        text_sig = ref.reference_text_fingerprint or ref.reference_text or ""
        return f"{ref.reference_identity}|{audio_sig}|{text_sig}|{ref.reference_language or ''}"

    def _resolve_render_profile(self, *, snapshot: DocumentSnapshot, segment: EditableSegment) -> RenderProfile:
        profile_id = snapshot.default_render_profile_id
        if segment.group_id is not None:
            group = next((item for item in snapshot.groups if item.group_id == segment.group_id), None)
            if group is None:
                raise EditSessionNotFoundError(f"Segment group '{segment.group_id}' not found.")
            if group.render_profile_id is not None:
                profile_id = group.render_profile_id
        if segment.render_profile_id is not None:
            profile_id = segment.render_profile_id
        if profile_id is None:
            raise EditSessionNotFoundError("Default render profile not found.")
        return self._get_render_profile(snapshot=snapshot, render_profile_id=profile_id)

    def _resolve_voice_binding(self, *, snapshot: DocumentSnapshot, segment: EditableSegment) -> VoiceBinding:
        binding_id = effective_voice_binding_id(snapshot, segment)
        if binding_id is None:
            raise EditSessionNotFoundError("Default voice binding not found.")
        return self._get_voice_binding(snapshot=snapshot, voice_binding_id=binding_id)

    @staticmethod
    def resolve_boundary_strategy(
        *,
        left_binding: VoiceBinding,
        right_binding: VoiceBinding,
        requested_strategy: str,
        left_reference_identity: str | None = None,
        right_reference_identity: str | None = None,
        left_supports_latent_boundary: bool = True,
        right_supports_latent_boundary: bool = True,
        left_sample_rate: int | None = None,
        right_sample_rate: int | None = None,
        left_speed: float | None = None,
        right_speed: float | None = None,
        left_noise_scale: float | None = None,
        right_noise_scale: float | None = None,
    ) -> str:
        if not left_supports_latent_boundary or not right_supports_latent_boundary:
            return "crossfade_only"
        if left_sample_rate is not None and right_sample_rate is not None and left_sample_rate != right_sample_rate:
            return "crossfade_only"
        if left_speed is not None and right_speed is not None and abs(float(left_speed) - float(right_speed)) > 1e-6:
            return "crossfade_only"
        if (
            left_noise_scale is not None
            and right_noise_scale is not None
            and abs(float(left_noise_scale) - float(right_noise_scale)) > 1e-6
        ):
            return "crossfade_only"
        if left_binding.voice_id != right_binding.voice_id:
            return "crossfade_only"
        if (left_binding.model_id or left_binding.model_key, left_binding.model_revision) != (
            right_binding.model_id or right_binding.model_key,
            right_binding.model_revision,
        ):
            return "crossfade_only"
        # S4-A5: 纳入 preset_id / preset_revision 比较（兼容旧空字段）
        left_preset = (left_binding.preset_id or "", left_binding.preset_revision or "")
        right_preset = (right_binding.preset_id or "", right_binding.preset_revision or "")
        if any(left_preset) or any(right_preset):
            if left_preset != right_preset:
                return "crossfade_only"
        if left_reference_identity and right_reference_identity and left_reference_identity != right_reference_identity:
            return "crossfade_only"
        return requested_strategy

    @staticmethod
    def _get_render_profile(*, snapshot: DocumentSnapshot, render_profile_id: str) -> RenderProfile:
        profile = next((item for item in snapshot.render_profiles if item.render_profile_id == render_profile_id), None)
        if profile is None:
            raise EditSessionNotFoundError(f"Render profile '{render_profile_id}' not found.")
        return profile

    @staticmethod
    def _get_voice_binding(*, snapshot: DocumentSnapshot, voice_binding_id: str) -> VoiceBinding:
        binding = next((item for item in snapshot.voice_bindings if item.voice_binding_id == voice_binding_id), None)
        if binding is None:
            raise EditSessionNotFoundError(f"Voice binding '{voice_binding_id}' not found.")
        return binding

    def _resolve_reference_selection(
        self,
        *,
        render_profile: RenderProfile,
        voice_binding: VoiceBinding,
    ) -> ResolvedReferenceSelection | None:
        binding_key = build_binding_key(
            voice_id=voice_binding.voice_id,
            model_key=voice_binding.model_id or voice_binding.model_key,
        )
        override = render_profile.reference_overrides_by_binding.get(binding_key)
        legacy_override = self._build_legacy_reference_override(render_profile)
        active_override = override or legacy_override or self._resolve_legacy_binding_fallback(render_profile)
        session_reference_asset = self._resolve_session_reference_asset(active_override)

        if self._model_catalog is not None and voice_binding.model_id and voice_binding.model_id != "gpt-sovits-v2":
            if active_override is None:
                try:
                    _, preset = self._model_catalog.resolve(
                        model_id=voice_binding.model_id,
                        model_revision=voice_binding.model_revision,
                        preset_id=voice_binding.preset_id,
                        preset_revision=voice_binding.preset_revision,
                    )
                    return ResolvedReferenceSelection(
                        binding_key=binding_key,
                        source="preset",
                        reference_scope="model_preset",
                        reference_identity=f"{preset.preset_id}:{preset.preset_revision}",
                        reference_audio_path=preset.speaker_reference_audio_path,
                        reference_audio_fingerprint=(
                            preset.speaker_reference_audio_sha256
                            or self._safe_content_sha256(preset.speaker_reference_audio_path)
                        ),
                        reference_text=preset.speaker_reference_text,
                        reference_text_fingerprint=fingerprint_text(preset.speaker_reference_text),
                        reference_language=preset.speaker_reference_language,
                        style_reference_audio_path=preset.style_reference_audio_path,
                        style_reference_text=preset.style_reference_text,
                        style_reference_language=preset.style_reference_language,
                    )
                except (LookupError, ValueError):
                    if self._preset_snapshot_resolver is not None and voice_binding.preset_revision:
                        frozen = self._preset_snapshot_resolver(voice_binding.preset_revision)
                        if frozen is not None:
                            return ResolvedReferenceSelection(
                                binding_key=binding_key,
                                source="preset",
                                reference_scope="project_preset_snapshot",
                                reference_identity=f"{voice_binding.preset_id or frozen.preset_id}:{frozen.preset_revision}",
                                reference_audio_path=frozen.audio_path,
                                reference_audio_fingerprint=frozen.audio_sha256,
                                reference_text=frozen.reference_text,
                                reference_text_fingerprint=fingerprint_text(frozen.reference_text),
                                reference_language=frozen.reference_language,
                            )
                    raise

        if self._voice_service is None:
            if active_override is None:
                return None
            payload = self._build_effective_override_payload(
                active_override=active_override,
                session_reference_asset=session_reference_asset,
            )
            return ResolvedReferenceSelection(
                binding_key=binding_key,
                source="custom",
                reference_scope="session_override",
                reference_identity=self._build_session_reference_identity(
                    binding_key=binding_key,
                    session_reference_asset=session_reference_asset,
                ),
                reference_audio_path=payload.get("reference_audio_path") or "",
                reference_audio_fingerprint=self._resolve_reference_audio_fingerprint(
                    payload.get("reference_audio_path") or "",
                    session_reference_asset=session_reference_asset,
                ),
                reference_text=payload.get("reference_text") or "",
                reference_text_fingerprint=fingerprint_text(payload.get("reference_text") or ""),
                reference_language=payload.get("reference_language") or "",
            )

        try:
            if hasattr(self._voice_service, "get_voice_profile"):
                preset_voice = self._voice_service.get_voice_profile(voice_binding.voice_id)
            elif hasattr(self._voice_service, "get_voice"):
                preset_voice = self._voice_service.get_voice(voice_binding.voice_id)
            else:
                if active_override is None:
                    return None
                payload = self._build_effective_override_payload(
                    active_override=active_override,
                    session_reference_asset=session_reference_asset,
                )
                return ResolvedReferenceSelection(
                    binding_key=binding_key,
                    source="custom",
                    reference_scope="session_override",
                    reference_identity=self._build_session_reference_identity(
                        binding_key=binding_key,
                        session_reference_asset=session_reference_asset,
                    ),
                    reference_audio_path=payload.get("reference_audio_path") or "",
                    reference_audio_fingerprint=self._resolve_reference_audio_fingerprint(
                        payload.get("reference_audio_path") or "",
                        session_reference_asset=session_reference_asset,
                    ),
                    reference_text=payload.get("reference_text") or "",
                    reference_text_fingerprint=fingerprint_text(payload.get("reference_text") or ""),
                    reference_language=payload.get("reference_language") or "",
                )
        except Exception:
            if active_override is None:
                return None
            payload = self._build_effective_override_payload(
                active_override=active_override,
                session_reference_asset=session_reference_asset,
            )
            return ResolvedReferenceSelection(
                binding_key=binding_key,
                source="custom",
                reference_scope="session_override",
                reference_identity=self._build_session_reference_identity(
                    binding_key=binding_key,
                    session_reference_asset=session_reference_asset,
                ),
                reference_audio_path=payload.get("reference_audio_path") or "",
                reference_audio_fingerprint=self._resolve_reference_audio_fingerprint(
                    payload.get("reference_audio_path") or "",
                    session_reference_asset=session_reference_asset,
                ),
                reference_text=payload.get("reference_text") or "",
                reference_text_fingerprint=fingerprint_text(payload.get("reference_text") or ""),
                reference_language=payload.get("reference_language") or "",
            )
        merged_reference = merge_reference_override(
            preset_voice=preset_voice,
            override=self._build_effective_override_payload(
                active_override=active_override,
                session_reference_asset=session_reference_asset,
            )
            if active_override is not None
            else None,
        )
        # Older project captures can carry a path produced by resolving an
        # empty reference value (for example the user-data ``storage``
        # directory).  Such a directory is never valid reference audio. Drop
        # only that malformed override and retain the current voice preset so
        # imported projects remain editable.
        malformed_override = self._is_directory_reference_path(
            merged_reference["reference_audio_path"]
        )
        if malformed_override:
            merged_reference = merge_reference_override(
                preset_voice=preset_voice,
                override=None,
            )
        reference_scope = "voice_preset" if malformed_override else (
            "session_override" if active_override is not None else "voice_preset"
        )
        reference_identity = (
            self._build_session_reference_identity(
                binding_key=binding_key,
                session_reference_asset=session_reference_asset,
            )
            if active_override is not None and not malformed_override
            else f"{voice_binding.voice_id}:preset"
        )
        return ResolvedReferenceSelection(
            binding_key=binding_key,
            source="custom" if active_override is not None and not malformed_override else "preset",
            reference_scope=reference_scope,
            reference_identity=reference_identity,
            reference_audio_path=merged_reference["reference_audio_path"],
            reference_audio_fingerprint=self._safe_content_sha256(merged_reference["reference_audio_path"]),
            reference_text=merged_reference["reference_text"],
            reference_text_fingerprint=fingerprint_text(merged_reference["reference_text"]),
            reference_language=merged_reference["reference_language"],
        )

    def _resolve_session_reference_asset(
        self,
        override: ReferenceBindingOverride | None,
    ) -> SessionReferenceAsset | None:
        if (
            override is None
            or not override.session_reference_asset_id
            or self._voice_service is None
            or not hasattr(self._voice_service, "get_session_reference_asset")
        ):
            return None
        return self._voice_service.get_session_reference_asset(override.session_reference_asset_id)

    @staticmethod
    def _build_effective_override_payload(
        *,
        active_override: ReferenceBindingOverride,
        session_reference_asset: SessionReferenceAsset | None,
    ) -> dict[str, str | None]:
        payload = active_override.model_dump(mode="json")
        if session_reference_asset is None:
            return payload
        payload["reference_audio_path"] = session_reference_asset.audio_path
        if not RenderConfigResolver._has_value(payload.get("reference_text")) and session_reference_asset.reference_text:
            payload["reference_text"] = session_reference_asset.reference_text
        if (
            not RenderConfigResolver._has_value(payload.get("reference_language"))
            and session_reference_asset.reference_language
        ):
            payload["reference_language"] = session_reference_asset.reference_language
        return payload

    @staticmethod
    def _build_session_reference_identity(
        *,
        binding_key: str,
        session_reference_asset: SessionReferenceAsset | None,
    ) -> str:
        if session_reference_asset is None:
            return binding_key
        return f"{session_reference_asset.session_id}:{session_reference_asset.reference_asset_id}"

    @staticmethod
    def _resolve_reference_audio_fingerprint(
        raw_path: str,
        *,
        session_reference_asset: SessionReferenceAsset | None,
    ) -> str:
        del session_reference_asset
        return RenderConfigResolver._safe_content_sha256(raw_path)

    @staticmethod
    def _has_value(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())

    @staticmethod
    def _apply_effective_reference(
        *,
        render_profile: RenderProfile,
        resolved_reference: ResolvedReferenceSelection | None,
    ) -> RenderProfile:
        if resolved_reference is None:
            return render_profile
        return render_profile.model_copy(
            update={
                "reference_audio_path": resolved_reference.reference_audio_path,
                "reference_text": resolved_reference.reference_text,
                "reference_language": resolved_reference.reference_language,
            }
        )

    @staticmethod
    def _build_legacy_reference_override(render_profile: RenderProfile) -> ReferenceBindingOverride | None:
        if (
            render_profile.reference_audio_path is None
            and render_profile.reference_text is None
            and render_profile.reference_language is None
        ):
            return None
        return ReferenceBindingOverride(
            reference_audio_path=render_profile.reference_audio_path,
            reference_text=render_profile.reference_text,
            reference_language=render_profile.reference_language,
        )

    @staticmethod
    def _resolve_legacy_binding_fallback(render_profile: RenderProfile) -> ReferenceBindingOverride | None:
        if not render_profile.extra_overrides.get("legacy_reference_binding_fallback"):
            return None
        if len(render_profile.reference_overrides_by_binding) != 1:
            return None
        return next(iter(render_profile.reference_overrides_by_binding.values()))

    @staticmethod
    def _safe_content_sha256(raw_path: str) -> str:
        if not raw_path:
            return ""
        try:
            return cached_content_sha256(raw_path)
        except OSError:
            return ""

    @staticmethod
    def _is_directory_reference_path(raw_path: str) -> bool:
        return bool(raw_path) and Path(raw_path).is_dir()
