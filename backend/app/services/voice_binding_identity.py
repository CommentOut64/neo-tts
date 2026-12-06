"""Freeze catalog preset and legacy voice selections into executable identity."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from backend.app.inference.asset_fingerprint import cached_content_sha256
from backend.app.schemas.edit_session import VoiceBinding, VoiceBindingPatchRequest
from backend.app.schemas.voice import VoiceDefaults


class VoiceBindingIdentityResolver:
    def __init__(
        self,
        *,
        catalog,
        voice_service,
        resolve_path: Callable[[str], Path],
        preset_snapshot_resolver: Callable[[str], object | None] | None = None,
    ) -> None:
        self.catalog = catalog
        self.voice_service = voice_service
        self.resolve_path = resolve_path
        self._preset_snapshot_resolver = preset_snapshot_resolver

    def __call__(self, base: VoiceBinding, patch: VoiceBindingPatchRequest) -> VoiceBindingPatchRequest:
        selection_fields = (
            "voice_id",
            "model_key",
            "model_id",
            "model_revision",
            "preset_id",
            "preset_revision",
            "gpt_path",
            "sovits_path",
        )
        if not any(getattr(patch, field) is not None for field in selection_fields):
            return patch

        has_explicit_model = isinstance(patch.model_id, str) and bool(patch.model_id.strip()) and patch.model_id != "gpt-sovits-v2"
        has_explicit_preset = isinstance(patch.preset_id, str) and bool(patch.preset_id.strip())
        if has_explicit_model or has_explicit_preset:
            return self._resolve_catalog_patch(base, patch)
        return self._resolve_legacy_patch(base, patch)

    def _resolve_catalog_patch(self, base: VoiceBinding, patch: VoiceBindingPatchRequest) -> VoiceBindingPatchRequest:
        target_model_id = (
            patch.model_id.strip()
            if isinstance(patch.model_id, str) and patch.model_id.strip() and patch.model_id != "gpt-sovits-v2"
            else (base.model_id or base.model_key)
        )
        if not target_model_id or target_model_id == "gpt-sovits-v2":
            raise ValueError("Target model_id is required when selecting a preset.")

        # 若调用方只传了一半 revision 锁（例如只传 model_revision 漏传 preset_revision），拒绝残缺身份锁。
        has_model_rev = isinstance(patch.model_revision, str) and bool(patch.model_revision.strip())
        has_preset_rev = isinstance(patch.preset_revision, str) and bool(patch.preset_revision.strip())
        if has_model_rev != has_preset_rev:
            raise ValueError("Model and preset identity must be supplied together")

        model, preset = self.catalog.resolve(
            model_id=target_model_id,
            model_revision=(patch.model_revision or "").strip(),
            preset_id=patch.preset_id.strip() if isinstance(patch.preset_id, str) and patch.preset_id.strip() else None,
            preset_revision=(patch.preset_revision or "").strip(),
        )
        model_hashes = (model.gpt_content_sha256, model.sovits_content_sha256)
        if (self._hash(model.gpt_path_hint), self._hash(model.sovits_path_hint)) != model_hashes:
            raise ValueError("Model weights changed; register their current revision")
        if preset.speaker_reference_audio_sha256 and self._hash(preset.speaker_reference_audio_path) != preset.speaker_reference_audio_sha256:
            raise ValueError("Preset reference audio changed; update its catalog preset")

        if patch.model_key not in (None, "gpt-sovits-v2", model.model_id):
            raise ValueError("Model key conflicts with the model identity")
        for field, expected in (("gpt_path", model_hashes[0]), ("sovits_path", model_hashes[1])):
            path = getattr(patch, field)
            if path is not None and self._hash(path) != expected:
                raise ValueError("Weight path conflicts with the model identity")

        resolved_voice_id = patch.voice_id if patch.voice_id is not None else model.model_id
        # 仅当请求显式附带了 voice_id 且该 voice 确实存在于旧 voices.json 时，校验权重不矛盾；
        # 新模型与新预设完全脱离 voices.json，不存在则直接放行。
        if patch.voice_id is not None and self.voice_service is not None:
            try:
                voice = self.voice_service.get_voice_profile(patch.voice_id)
            except LookupError:
                voice = None
            if voice is not None:
                voice_hashes = (self._hash(voice.gpt_path), self._hash(voice.sovits_path))
                if voice_hashes != model_hashes:
                    raise ValueError("Selected voice conflicts with the model identity")

        return patch.model_copy(
            update={
                "voice_id": resolved_voice_id,
                "model_key": model.model_id,
                "model_id": model.model_id,
                "model_revision": model.model_revision,
                "preset_id": preset.preset_id,
                "preset_revision": preset.preset_revision,
                "gpt_path": str(self.resolve_path(model.gpt_path_hint)),
                "sovits_path": str(self.resolve_path(model.sovits_path_hint)),
            }
        )

    def _resolve_legacy_patch(self, base: VoiceBinding, patch: VoiceBindingPatchRequest) -> VoiceBindingPatchRequest:
        voice_id = patch.voice_id if patch.voice_id is not None else base.voice_id
        identity_fields = ("model_id", "model_revision", "preset_id", "preset_revision")
        explicit = any(getattr(patch, field) is not None for field in identity_fields)
        if explicit and not all(isinstance(getattr(patch, field), str) and getattr(patch, field).strip() for field in identity_fields):
            raise ValueError("Model and preset identity must be supplied together")
        if explicit:
            model, preset = self.catalog.resolve(**{field: getattr(patch, field) for field in identity_fields})
        else:
            # Compatibility requests select a voice, never inherit another voice's identity.
            model, preset = self.catalog.resolve(model_id=voice_id, preset_id=f"{voice_id}:default")

        voice = self.voice_service.get_voice_profile(voice_id)
        voice_hashes = (self._hash(voice.gpt_path), self._hash(voice.sovits_path))
        model_hashes = (model.gpt_content_sha256, model.sovits_content_sha256)
        if voice_hashes != model_hashes:
            raise ValueError("Selected voice conflicts with the model identity")
        if (self._hash(model.gpt_path_hint), self._hash(model.sovits_path_hint)) != model_hashes:
            raise ValueError("Model weights changed; register their current revision")
        if preset.preset_id == f"{voice_id}:default":
            current = (self.resolve_path(voice.ref_audio), voice.ref_text, voice.ref_lang)
            registered = (
                self.resolve_path(preset.speaker_reference_audio_path),
                preset.speaker_reference_text,
                preset.speaker_reference_language,
            )
            if current != registered or voice.defaults != VoiceDefaults.model_validate(preset.defaults):
                raise ValueError("Voice defaults changed; update its catalog preset")
        if patch.model_key not in (None, "gpt-sovits-v2", model.model_id):
            raise ValueError("Model key conflicts with the model identity")
        for field, expected in (("gpt_path", model_hashes[0]), ("sovits_path", model_hashes[1])):
            path = getattr(patch, field)
            if path is not None and self._hash(path) != expected:
                raise ValueError("Weight path conflicts with the model identity")
        return patch.model_copy(
            update={
                "voice_id": voice_id,
                "model_key": model.model_id,
                "model_id": model.model_id,
                "model_revision": model.model_revision,
                "preset_id": preset.preset_id,
                "preset_revision": preset.preset_revision,
                "gpt_path": str(self.resolve_path(model.gpt_path_hint)),
                "sovits_path": str(self.resolve_path(model.sovits_path_hint)),
            }
        )

    def _hash(self, path: str) -> str:
        return cached_content_sha256(self.resolve_path(path))

    def validate_stored(self, binding: VoiceBinding) -> None:
        """Validate executable identity without inferring provenance from a voice label."""
        keys = ("model_id", "model_revision", "preset_id", "preset_revision")
        if not all(isinstance(getattr(binding, key), str) and getattr(binding, key).strip() for key in keys):
            raise ValueError("Stored model and preset identity is incomplete")

        model = self.catalog.get_model(binding.model_id)
        if model.model_revision != binding.model_revision:
            raise ValueError("Requested model_revision does not match the catalog model.")
        if model.version_status in {"failed", "incompatible", "missing", "stale"}:
            raise ValueError("Requested model is read-only degraded and cannot render.")

        for field, catalog_path, expected in (
            ("gpt_path", model.gpt_path_hint, model.gpt_content_sha256),
            ("sovits_path", model.sovits_path_hint, model.sovits_content_sha256),
        ):
            if self._hash(catalog_path) != expected:
                raise ValueError("Model weights changed; register their current revision")
            path = getattr(binding, field)
            if path and self._hash(path) != expected:
                raise ValueError("Stored weight path conflicts with the model identity")

        try:
            _model, preset = self.catalog.resolve(
                model_id=binding.model_id,
                model_revision=binding.model_revision,
                preset_id=binding.preset_id,
                preset_revision=binding.preset_revision,
            )
            if preset.speaker_reference_audio_sha256 and self._hash(preset.speaker_reference_audio_path) != preset.speaker_reference_audio_sha256:
                raise ValueError("Preset reference audio changed; update its catalog preset")
        except (LookupError, ValueError):
            if self._preset_snapshot_resolver is not None:
                snapshot = self._preset_snapshot_resolver(binding.preset_revision)
                if snapshot is not None:
                    return
            raise
