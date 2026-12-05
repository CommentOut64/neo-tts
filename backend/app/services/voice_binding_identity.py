"""Freeze legacy voice selections into the catalog's executable identity."""

from pathlib import Path
from typing import Callable

from backend.app.inference.asset_fingerprint import cached_content_sha256
from backend.app.schemas.edit_session import VoiceBinding, VoiceBindingPatchRequest
from backend.app.schemas.voice import VoiceDefaults


class VoiceBindingIdentityResolver:
    def __init__(self, *, catalog, voice_service, resolve_path: Callable[[str], Path]) -> None:
        self.catalog = catalog
        self.voice_service = voice_service
        self.resolve_path = resolve_path

    def __call__(self, base: VoiceBinding, patch: VoiceBindingPatchRequest) -> VoiceBindingPatchRequest:
        selection_fields = ("voice_id", "model_key", "model_id", "model_revision", "preset_id", "preset_revision", "gpt_path", "sovits_path")
        if not any(getattr(patch, field) is not None for field in selection_fields):
            return patch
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
            registered = (self.resolve_path(preset.speaker_reference_audio_path), preset.speaker_reference_text, preset.speaker_reference_language)
            if current != registered or voice.defaults != VoiceDefaults.model_validate(preset.defaults):
                raise ValueError("Voice defaults changed; update its catalog preset")
        if patch.model_key not in (None, "gpt-sovits-v2", model.model_id):
            raise ValueError("Model key conflicts with the model identity")
        for field, expected in (("gpt_path", model_hashes[0]), ("sovits_path", model_hashes[1])):
            path = getattr(patch, field)
            if path is not None and self._hash(path) != expected:
                raise ValueError("Weight path conflicts with the model identity")
        return patch.model_copy(update={
            "voice_id": voice_id, "model_key": model.model_id,
            "model_id": model.model_id, "model_revision": model.model_revision,
            "preset_id": preset.preset_id, "preset_revision": preset.preset_revision,
            "gpt_path": str(self.resolve_path(model.gpt_path_hint)),
            "sovits_path": str(self.resolve_path(model.sovits_path_hint)),
        })

    def _hash(self, path: str) -> str:
        return cached_content_sha256(self.resolve_path(path))

    def validate_stored(self, binding: VoiceBinding) -> None:
        """Validate executable identity without inferring provenance from a voice label."""
        keys = ("model_id", "model_revision", "preset_id", "preset_revision")
        if not all(isinstance(getattr(binding, key), str) and getattr(binding, key).strip() for key in keys):
            raise ValueError("Stored model and preset identity is incomplete")
        model, _preset = self.catalog.resolve(**{key: getattr(binding, key) for key in keys})
        for field, catalog_path, expected in (
            ("gpt_path", model.gpt_path_hint, model.gpt_content_sha256),
            ("sovits_path", model.sovits_path_hint, model.sovits_content_sha256),
        ):
            if self._hash(catalog_path) != expected:
                raise ValueError("Model weights changed; register their current revision")
            path = getattr(binding, field)
            if path and self._hash(path) != expected:
                raise ValueError("Stored weight path conflicts with the model identity")
