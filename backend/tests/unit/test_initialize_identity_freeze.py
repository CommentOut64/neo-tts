import pytest

from backend.app.schemas.edit_session import InitializeEditSessionRequest
from backend.tests.unit.test_render_job_service import _build_service


def test_initialize_freezes_resolved_identity_before_persisting_and_rendering(tmp_path):
    service = _build_service(tmp_path)

    def resolve_identity(request):
        assert request.reference_audio_path == "fake.wav"
        return request.model_copy(update={
            "model_id": "demo-model",
            "model_revision": "gpt-content:sovits-content",
            "preset_id": "demo-model:custom",
            "preset_revision": "preset-content",
        })

    service._initialize_identity_resolver = resolve_identity
    accepted = service.create_initialize_job(InitializeEditSessionRequest(raw_text="第一句。", voice_id="demo"))
    persisted = service._session_service.require_active_session().initialize_request
    assert persisted.model_id == "demo-model"
    assert persisted.model_revision == "gpt-content:sovits-content"
    assert persisted.preset_id == "demo-model:custom"
    assert persisted.preset_revision == "preset-content"
    context = service._build_resolved_context_from_request(persisted)
    assert context.preset_id == persisted.preset_id
    assert context.resolved_voice_binding.preset_id == persisted.preset_id

    service.run_initialize_job(accepted.job.job_id)
    assert service.get_job(accepted.job.job_id).status == "completed"
    head = service.get_head_snapshot()
    binding = next(item for item in head.voice_bindings if item.voice_binding_id == head.default_voice_binding_id)
    assert binding.model_id == persisted.model_id
    assert binding.model_revision == persisted.model_revision
    assert binding.preset_id == persisted.preset_id
    assert binding.preset_revision == persisted.preset_revision


def test_unresolvable_initialize_identity_does_not_create_document_or_job(tmp_path):
    service = _build_service(tmp_path)

    def reject_identity(request):
        raise ValueError("Requested model identity is stale.")

    service._initialize_identity_resolver = reject_identity
    with pytest.raises(ValueError, match="identity is stale"):
        service.create_initialize_job(InitializeEditSessionRequest(raw_text="第一句。", voice_id="demo"))
    assert service._repository.get_active_session() is None
    assert not service._runtime.has_active_job()
    assert not service._queued_requests
