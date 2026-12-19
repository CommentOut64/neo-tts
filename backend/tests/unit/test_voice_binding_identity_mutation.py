from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
import io
import wave

import pytest

from backend.app.schemas.edit_session import (
    AppendSegmentsRequest,
    InitializeEditSessionRequest,
    ReferenceBindingOverride,
    SegmentBatchVoiceBindingPatchRequest,
    VoiceBindingPatchRequest,
)
from backend.app.schemas.model_catalog import PresetCreateRequest
from backend.app.schemas.voice import VoiceProfile
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.services.render_config_resolver import RenderConfigResolver
from backend.app.services.segment_group_service import SegmentGroupService
from backend.app.services.voice_binding_identity import VoiceBindingIdentityResolver
from backend.tests.unit.test_render_job_service import _build_service


def _valid_wav_bytes(marker: int = 0, samples: int = 3200, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes([marker & 0xFF, 0]) * samples)
    return buf.getvalue()


@pytest.fixture
def context(tmp_path, monkeypatch):
    catalog = ModelCatalogService(user_data_root=tmp_path / "catalog")
    monkeypatch.setattr(catalog, "_static_validate", lambda *_: ())
    voices, identities = {}, {}
    for idx, name in enumerate(("old", "new"), start=1):
        gpt, sovits, ref = (tmp_path / f"{name}{suffix}" for suffix in (".ckpt", ".pth", ".wav"))
        gpt.write_bytes(f"gpt-{name}".encode())
        sovits.write_bytes(f"sovits-{name}".encode())
        ref.write_bytes(_valid_wav_bytes(marker=idx))
        voice = VoiceProfile(name=name, gpt_path=str(gpt), sovits_path=str(sovits), ref_audio=str(ref), ref_text=name, ref_lang="zh")
        model = catalog.register_builtin(model_id=name, gpt_path=gpt, sovits_path=sovits)
        preset = catalog.create_preset(name, PresetCreateRequest(preset_id=f"{name}:default", speaker_reference_audio_path=str(ref),
            speaker_reference_text=name, speaker_reference_language="zh", defaults=voice.defaults.model_dump()))
        voices[name] = voice
        identities[name] = dict(model_id=name, model_revision=model.model_revision, preset_id=preset.preset_id, preset_revision=preset.preset_revision)
    service = _build_service(tmp_path / "session")
    service._session_service._voice_service = SimpleNamespace(get_voice=lambda name: voices[name])
    accepted = service.create_initialize_job(InitializeEditSessionRequest(raw_text="第一句。第二句。第三句。", voice_id="old", **identities["old"]))
    service.run_initialize_job(accepted.job.job_id)
    resolver = VoiceBindingIdentityResolver(catalog=catalog, voice_service=service._session_service, resolve_path=lambda value: Path(value).resolve())
    service._segment_group_service = SegmentGroupService(binding_identity_resolver=resolver)
    service._model_catalog = catalog
    service._stored_voice_binding_validator = resolver.validate_stored
    service._render_config_resolver = RenderConfigResolver(voice_service=service._session_service, model_catalog=catalog)
    return SimpleNamespace(service=service, catalog=catalog, voices=voices, identities=identities, resolver=resolver)


def test_legacy_segment_switch_freezes_new_identity_and_renders_new_context(context, monkeypatch):
    service = context.service
    before = service.get_head_snapshot()
    segment = before.segments[1]
    service.commit_patch_segment_voice_binding(segment.segment_id, VoiceBindingPatchRequest(
        voice_id="new", model_key="gpt-sovits-v2", gpt_path=context.voices["new"].gpt_path, sovits_path=context.voices["new"].sovits_path))
    committed = service.get_head_snapshot()
    resolved = service._render_config_resolver.resolve_segment(snapshot=committed, segment_id=segment.segment_id)
    assert {key: getattr(resolved.voice_binding, key) for key in context.identities["new"]} == context.identities["new"]
    assert resolved.resolved_reference.reference_audio_path == context.voices["new"].ref_audio
    assert [s.render_asset_id for s in committed.segments] == [s.render_asset_id for s in before.segments]
    seen = []
    original = service._gateway.build_reference_context

    def record(render_context, **kwargs):
        seen.append(render_context)
        return original(render_context, **kwargs)

    monkeypatch.setattr(service._gateway, "build_reference_context", record)
    render = service._gateway.render_segment_base

    def render_new(segment, reference, **kwargs):
        return replace(render(segment, reference, **kwargs), render_asset_id=f"new-{segment.segment_id}", render_version=segment.render_version)

    monkeypatch.setattr(service._gateway, "render_segment_base", render_new)
    accepted = service.create_rerender_segment_job(segment.segment_id)
    service.run_edit_job(accepted.job.job_id)
    assert service.get_job(accepted.job.job_id).status == "completed"
    assert any(item.model_id == "new" and item.reference_audio_path == context.voices["new"].ref_audio for item in seen)
    after = service.get_head_snapshot()
    assert after.segments[1].render_asset_id != before.segments[1].render_asset_id
    assert after.segments[0].render_asset_id == before.segments[0].render_asset_id
    assert after.segments[2].render_asset_id == before.segments[2].render_asset_id


@pytest.mark.parametrize("invalid", ["old_identity", "partial_identity", "wrong_revision", "wrong_path", "wrong_model_key"])
def test_conflicting_switch_is_rejected_before_commit(context, invalid):
    service = context.service
    before = service.get_head_snapshot()
    patch = dict(voice_id="new", **context.identities["new"])
    if invalid == "old_identity":
        patch.update(context.identities["old"])
    elif invalid == "partial_identity":
        patch.pop("preset_revision")
    elif invalid == "wrong_revision":
        patch["preset_revision"] = "stale"
    elif invalid == "wrong_path":
        patch["gpt_path"] = context.voices["old"].gpt_path
    else:
        patch["model_key"] = "old"
    with pytest.raises(ValueError):
        service.commit_patch_segment_voice_binding(before.segments[1].segment_id, VoiceBindingPatchRequest(**patch))
    assert service.get_head_snapshot() == before


def test_custom_reference_moves_only_for_selected_segment(context):
    service = context.service
    head = service.get_head_snapshot()
    original_profile = head.render_profiles[0]
    custom = ReferenceBindingOverride(reference_audio_path=context.voices["old"].ref_audio, reference_text="custom", reference_language="en")
    previous_new = ReferenceBindingOverride(reference_audio_path=context.voices["new"].ref_audio, reference_text="stale previous new reference", reference_language="zh")
    original_profile.reference_overrides_by_binding = {"old:old": custom, "new:new": previous_new}
    service._repository.save_snapshot(head)
    service.commit_patch_segment_voice_binding(head.segments[1].segment_id, VoiceBindingPatchRequest(voice_id="new"))
    after = service.get_head_snapshot()
    changed = service._render_config_resolver.resolve_segment(snapshot=after, segment_id=head.segments[1].segment_id)
    untouched = service._render_config_resolver.resolve_segment(snapshot=after, segment_id=head.segments[0].segment_id)
    assert changed.resolved_reference.reference_text == "custom"
    assert changed.resolved_reference.reference_language == "en"
    assert changed.render_profile.render_profile_id != untouched.render_profile.render_profile_id
    assert untouched.voice_binding.model_id == "old"
    assert untouched.render_profile.reference_overrides_by_binding == {"old:old": custom, "new:new": previous_new}


def test_mixed_batch_preserves_each_reference_source_without_reviving_destination_history(context):
    service = context.service
    head = service.get_head_snapshot()
    shared = head.render_profiles[0]
    stale = ReferenceBindingOverride(reference_audio_path=context.voices["new"].ref_audio,
        reference_text="previous destination custom", reference_language="en")
    custom = ReferenceBindingOverride(reference_audio_path=context.voices["old"].ref_audio,
        reference_text="current selected custom", reference_language="en")
    shared.reference_overrides_by_binding = {"new:new": stale}
    custom_profile = shared.model_copy(deep=True, update={"render_profile_id": "custom-segment", "scope": "segment",
        "reference_overrides_by_binding": {"old:old": custom, "new:new": stale}})
    head.render_profiles.append(custom_profile)
    head.segments[0].render_profile_id = custom_profile.render_profile_id
    service._repository.save_snapshot(head)

    service.commit_patch_segments_voice_binding_batch(SegmentBatchVoiceBindingPatchRequest(
        segment_ids=[item.segment_id for item in head.segments[:2]], patch=VoiceBindingPatchRequest(voice_id="new")))

    after = service.get_head_snapshot()
    resolved = [service._render_config_resolver.resolve_segment(snapshot=after, segment_id=item.segment_id) for item in head.segments]
    assert resolved[0].resolved_reference.source == "custom"
    assert resolved[0].resolved_reference.reference_text == "current selected custom"
    assert resolved[1].resolved_reference.source == "preset"
    assert resolved[1].resolved_reference.reference_text == context.voices["new"].ref_text
    assert resolved[2].voice_binding.model_id == "old"
    assert resolved[2].resolved_reference.source == "preset"
    assert resolved[2].render_profile.reference_overrides_by_binding == {"new:new": stale}
    assert next(profile for profile in after.render_profiles if profile.render_profile_id == custom_profile.render_profile_id).reference_overrides_by_binding == {"old:old": custom, "new:new": stale}


def test_preexisting_contradictory_binding_cannot_enqueue_rerender(context):
    service = context.service
    before = service.get_head_snapshot()
    before.voice_bindings[0].voice_id = "new"
    before.voice_bindings[0].gpt_path = context.voices["new"].gpt_path
    before.voice_bindings[0].sovits_path = context.voices["new"].sovits_path
    service._repository.save_snapshot(before)
    with pytest.raises(ValueError, match="conflicts"):
        service.create_rerender_segment_job(before.segments[0].segment_id)
    assert not service._runtime.has_active_job()
    assert service.get_head_snapshot() == before


def test_explicit_catalog_initialization_with_independent_voice_label_can_rerender(context):
    service = context.service
    before = service.get_head_snapshot()
    # Explicit catalog initialization has always allowed an independent label.
    before.voice_bindings[0].voice_id = "new"
    before.voice_bindings[0].gpt_path = None
    before.voice_bindings[0].sovits_path = None
    service._repository.save_snapshot(before)
    accepted = service.create_rerender_segment_job(before.segments[0].segment_id)
    assert accepted.job.status == "preparing"


@pytest.mark.parametrize("scope", ["session", "batch", "append", "group"])
def test_all_binding_entry_points_freeze_legacy_selection(context, scope):
    service = context.service
    head = service.get_head_snapshot()
    patch = VoiceBindingPatchRequest(voice_id="new")
    if scope == "session":
        service.commit_patch_session_voice_binding(patch)
    elif scope == "batch":
        service.commit_patch_segments_voice_binding_batch(SegmentBatchVoiceBindingPatchRequest(segment_ids=[s.segment_id for s in head.segments[:2]], patch=patch))
    elif scope == "append":
        accepted = service.create_append_job(AppendSegmentsRequest(raw_text="追加一句。", group_voice_binding=patch))
        assert service._queued_edit_jobs[accepted.job.job_id].snapshot.voice_bindings[-1].model_id == "new"
        return
    else:
        grouped = service._segment_group_service.ensure_group(snapshot=head, target_group_id=None, created_by="manual")
        group = service._segment_group_service.attach_segments(snapshot=grouped.snapshot, group_id=grouped.group.group_id,
            segment_ids=[head.segments[1].segment_id])
        service._repository.save_snapshot(group.snapshot)
        accepted = service.create_patch_group_voice_binding_job(group.group.group_id, patch)
        assert service._queued_edit_jobs[accepted.job.job_id].snapshot.voice_bindings[-1].model_id == "new"
        return
    assert service.get_head_snapshot().voice_bindings[-1].model_id == "new"


def test_verified_alias_and_nondefault_preset_remain_valid(context):
    voice = context.voices["new"]
    model = context.catalog.register_builtin(model_id="same-content-alias", gpt_path=Path(voice.gpt_path), sovits_path=Path(voice.sovits_path))
    preset = context.catalog.create_preset(model.model_id, PresetCreateRequest(preset_id="alternate", speaker_reference_audio_path=voice.ref_audio,
        speaker_reference_text="alternate reference text", speaker_reference_language="en"))
    head = context.service.get_head_snapshot()
    context.service.commit_patch_segment_voice_binding(head.segments[1].segment_id, VoiceBindingPatchRequest(
        voice_id="new", model_key=model.model_id, model_id=model.model_id, model_revision=model.model_revision,
        preset_id=preset.preset_id, preset_revision=preset.preset_revision))
    after = context.service.get_head_snapshot()
    resolved = context.service._render_config_resolver.resolve_segment(snapshot=after, segment_id=head.segments[1].segment_id)
    assert resolved.voice_binding.model_id == "same-content-alias"
    assert resolved.resolved_reference.reference_text == "alternate reference text"
    accepted = context.service.create_rerender_segment_job(head.segments[1].segment_id)
    assert accepted.job.status == "preparing"
