from pathlib import Path
from types import SimpleNamespace
import io
import wave

import pytest

from backend.app.api.routers import edit_session as router
from backend.app.schemas.edit_session import InitializeEditSessionRequest
from backend.app.schemas.model_catalog import PresetCreateRequest
from backend.app.schemas.voice import VoiceProfile
from backend.app.services.model_catalog import ModelCatalogService


def _valid_wav_bytes(samples: int = 3200, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * samples)
    return buf.getvalue()


@pytest.fixture
def identity_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gpt = tmp_path / "voice.ckpt"
    sovits = tmp_path / "voice.pth"
    reference = tmp_path / "voice.wav"
    gpt.write_bytes(b"gpt weights")
    sovits.write_bytes(b"sovits weights")
    reference.write_bytes(_valid_wav_bytes())
    voice = VoiceProfile(
        name="voice", gpt_path=str(gpt), sovits_path=str(sovits),
        ref_audio=str(reference), ref_text="reference text", ref_lang="zh",
    )
    catalog = ModelCatalogService(user_data_root=tmp_path)
    monkeypatch.setattr(catalog, "_static_validate", lambda *_: ())
    model = catalog.register_builtin(model_id=voice.name, gpt_path=gpt, sovits_path=sovits)
    preset = catalog.create_preset(model.model_id, PresetCreateRequest(
        preset_id="voice:default", speaker_reference_audio_path=voice.ref_audio,
        speaker_reference_text=voice.ref_text, speaker_reference_language=voice.ref_lang,
        defaults=voice.defaults.model_dump(),
    ))
    gateway = object()
    settings = SimpleNamespace(
        project_root=tmp_path, user_data_root=tmp_path,
        resources_root=tmp_path, managed_voices_dir=tmp_path / "voices",
    )
    state = SimpleNamespace(
        settings=settings, edit_session_repository=object(), edit_asset_store=object(),
        edit_session_runtime=object(), inference_runtime=object(),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    monkeypatch.setattr(router, "_build_model_catalog", lambda _: catalog)
    monkeypatch.setattr(router, "_build_voice_service", lambda _: SimpleNamespace(get_voice=lambda _: voice))
    monkeypatch.setattr(router, "_build_edit_session_service", lambda _: object())
    monkeypatch.setattr(router, "_build_editable_gateway", lambda _, **kwargs: gateway)
    monkeypatch.setattr(router, "RenderJobService", lambda **kwargs: SimpleNamespace(**kwargs))

    def build():
        return router._build_render_job_service(request, voice_id="voice")

    return SimpleNamespace(
        build=build, state=state, voice=voice, model=model, preset=preset, gateway=gateway,
        gpt=gpt, sovits=sovits, reference=reference,
    )


def test_legacy_identity_is_frozen_from_registered_real_weights(identity_context):
    context = identity_context
    body = InitializeEditSessionRequest(raw_text="hello", voice_id="voice", speed=1.5)
    frozen = context.build().initialize_identity_resolver(body)

    assert (frozen.model_id, frozen.model_revision) == (context.model.model_id, context.model.model_revision)
    assert (frozen.preset_id, frozen.preset_revision) == (context.preset.preset_id, context.preset.preset_revision)
    assert frozen.reference_audio_path == str(context.reference)
    assert frozen.reference_text == context.voice.ref_text
    assert frozen.speed == 1.5
    assert body.model_id == "gpt-sovits-v2"


@pytest.mark.parametrize("field", ["ref_audio", "ref_text", "ref_lang", "defaults"])
def test_stale_legacy_preset_is_rejected(identity_context, field):
    context = identity_context
    if field == "defaults":
        context.voice.defaults.speed = 1.4
    else:
        setattr(context.voice, field, {"ref_audio": str(context.reference.with_name("other.wav")),
                                     "ref_text": "changed text", "ref_lang": "en"}[field])

    with pytest.raises(ValueError, match="Voice defaults changed"):
        context.build().initialize_identity_resolver(
            InitializeEditSessionRequest(raw_text="hello", voice_id="voice"),
        )


@pytest.mark.parametrize("explicit_model", [False, True])
@pytest.mark.parametrize("weight", ["gpt", "sovits"])
def test_modified_weight_content_is_rejected(identity_context, explicit_model, weight):
    context = identity_context
    getattr(context, weight).write_bytes(b"modified weight content")
    body = InitializeEditSessionRequest(
        raw_text="hello", voice_id="voice",
        model_id=context.model.model_id if explicit_model else "gpt-sovits-v2",
    )

    with pytest.raises(ValueError, match="weights changed"):
        context.build().initialize_identity_resolver(body)


def test_explicit_model_uses_catalog_reference_and_preserves_render_parameters(identity_context):
    context = identity_context
    # prepare_initialize_request may supply the selected voice's old reference.
    body = InitializeEditSessionRequest(
        raw_text="hello", voice_id="voice", model_id=context.model.model_id,
        reference_audio_path="old voice reference.wav", reference_text="old reference",
        reference_language="en", speed=1.8, top_k=9,
    )
    context.voice.ref_text = "voice changed independently of explicit model preset"
    frozen = context.build().initialize_identity_resolver(body)

    assert frozen.reference_audio_path == context.preset.speaker_reference_audio_path
    assert frozen.reference_text == context.preset.speaker_reference_text
    assert frozen.reference_language == context.preset.speaker_reference_language
    assert (frozen.speed, frozen.top_k) == (1.8, 9)


def test_custom_reference_is_preserved(identity_context):
    body = InitializeEditSessionRequest(
        raw_text="hello", voice_id="voice", reference_source="custom",
        reference_audio_path="custom.wav", reference_text="custom", reference_language="en",
    )
    frozen = identity_context.build().initialize_identity_resolver(body)

    assert (frozen.reference_audio_path, frozen.reference_text, frozen.reference_language) == (
        "custom.wav", "custom", "en",
    )
    assert frozen.model_revision == identity_context.model.model_revision


def test_omitted_preset_defaults_use_voice_default_values(identity_context, monkeypatch):
    context = identity_context
    # Older legacy projections can omit optional defaults such as noise_scale.
    preset = context.preset.model_copy(update={"defaults": {"speed": 1.0}})
    catalog = SimpleNamespace(resolve=lambda **_: (context.model, preset))
    monkeypatch.setattr(router, "_build_model_catalog", lambda _: catalog)
    frozen = context.build().initialize_identity_resolver(
        InitializeEditSessionRequest(raw_text="hello", voice_id="voice"),
    )
    assert frozen.preset_revision == preset.preset_revision


def test_injected_fake_gateway_keeps_identity_resolver_disabled(identity_context):
    context = identity_context
    context.state.editable_inference_gateway = context.gateway
    context.gpt.unlink()
    service = context.build()

    assert service.initialize_identity_resolver is None
    assert service.gateway is context.gateway
