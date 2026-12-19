import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    DocumentSnapshot,
    EditableSegment,
    InitializeEditSessionRequest,
    RenderJobRecord,
    VoiceBinding,
)
from backend.app.services.edit_session_maintenance_service import EditSessionMaintenanceService
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.project_session_service import ProjectSessionService
from backend.tests.unit.test_s3_install_regressions import _target


def _catalog_and_binding(tmp_path, *, missing=False, relocated=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    gpt = tmp_path / "model.ckpt"
    sovits = tmp_path / "model.pth"
    gpt.write_bytes(b"frozen gpt checkpoint")
    sovits.write_bytes(b"frozen sovits checkpoint")
    gpt_hash = hashlib.sha256(gpt.read_bytes()).hexdigest()
    sovits_hash = hashlib.sha256(sovits.read_bytes()).hexdigest()
    revision = f"{gpt_hash}:{sovits_hash}"
    model = SimpleNamespace(model_id="verified", model_revision=revision, gpt_path_hint=str(gpt),
        sovits_path_hint=str(sovits), gpt_content_sha256=gpt_hash, sovits_content_sha256=sovits_hash,
        version_status="supported", capabilities=())
    preset = SimpleNamespace(preset_id="verified:default", preset_revision="preset-frozen", model_revision=revision)
    class Catalog:
        def resolve(self, **identity):
            if missing or identity["model_id"] != model.model_id:
                raise LookupError("model unavailable")
            if identity.get("model_revision") != revision or identity.get("preset_revision") != preset.preset_revision:
                raise ValueError("identity revision mismatch")
            return model, preset

        def list_tree(self):
            return [] if missing else [SimpleNamespace(model=model, presets=[preset])]

    binding = VoiceBinding(voice_binding_id="session-binding", scope="session", voice_id="verified",
        model_key="old-location" if relocated else model.model_id, model_id="old-location" if relocated else model.model_id, model_revision=revision,
        preset_id=preset.preset_id, preset_revision=preset.preset_revision)
    return Catalog(), binding


def _seed_live_session(service, repository, binding):
    root = service.create_workspace(project_id="live-document", workspace_id="upgrade-workspace")
    snapshot = DocumentSnapshot(snapshot_id="dirty-live-head", document_id="live-document", snapshot_kind="head",
        document_version=7, default_voice_binding_id=binding.voice_binding_id, voice_bindings=[binding],
        segments=[EditableSegment(segment_id="live-segment", document_id="live-document", order_key=0,
            stem="尚未保存的内容", text_language="zh", render_asset_id="live-render", render_status="ready")])
    repository.save_snapshot(snapshot)
    repository.upsert_active_session(ActiveDocumentState(document_id="live-document", session_status="ready",
        head_snapshot_id=snapshot.snapshot_id, baseline_snapshot_id=snapshot.snapshot_id,
        initialize_request=InitializeEditSessionRequest(raw_text="尚未保存的内容", voice_id=binding.voice_id)))
    service.mark_dirty(True)
    # Simulate an older workspace whose exact marker predates identity proof.
    metadata = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
    metadata["model_resolution_status"] = "exact"
    (root / "workspace.json").write_text(json.dumps(metadata), encoding="utf-8")
    return snapshot


@pytest.mark.parametrize("identity", ["legacy_adapter", "unknown_binding", "missing_catalog_model", "verified"])
def test_startup_revalidates_live_identity_and_synchronizes_metadata_without_losing_dirty_head(tmp_path, identity):
    service, repository, store = _target(tmp_path / "target")
    catalog, binding = _catalog_and_binding(tmp_path / "models", missing=identity == "missing_catalog_model")
    if identity in {"legacy_adapter", "unknown_binding"}:
        binding = binding.model_copy(update={"model_key": "gpt-sovits-v2", "model_id": "gpt-sovits-v2",
            "model_revision": "", "preset_revision": ""})
    snapshot = _seed_live_session(service, repository, binding)
    if identity == "unknown_binding":
        snapshot = snapshot.model_copy(update={"voice_bindings": [], "default_voice_binding_id": None})
        repository.save_snapshot(snapshot)
    restarted = ProjectSessionService(user_data_root=service.user_data_root, edit_session_repository=repository,
        asset_store=store, model_catalog=catalog)

    result = restarted.recover_workspace_on_startup()

    assert result["status"] == "workspace_only"
    assert repository.get_snapshot(snapshot.snapshot_id) == snapshot
    assert repository.get_active_session().head_snapshot_id == snapshot.snapshot_id
    capability = restarted.current_capability
    assert capability["play"] is True and capability["export"] is True
    assert capability["edit"] is (identity == "verified")
    assert capability["render"] is (identity == "verified")
    assert capability["boundary"] is (identity == "verified")
    metadata = json.loads((restarted.workspace_path / "workspace.json").read_text(encoding="utf-8"))
    assert metadata["dirty"] is True
    assert metadata["model_resolution_status"] == restarted.current_model_resolution_status
    assert metadata["capability"] == capability
    assert metadata["diagnostics"] == restarted.last_model_diagnostics
    if identity != "verified":
        assert restarted.current_model_resolution_status == "read_only_degraded"
        assert restarted.last_model_diagnostics.get("code")


def test_startup_identity_validation_preserves_jobs_for_following_zombie_reconciliation(tmp_path):
    service, repository, store = _target(tmp_path / "target")
    catalog, binding = _catalog_and_binding(tmp_path / "models")
    _seed_live_session(service, repository, binding)
    job = RenderJobRecord(job_id="interrupted-job", document_id="live-document", job_kind="segment_update",
        status="rendering", progress=0.4, message="interrupted")
    repository.save_render_job(job)
    active = repository.get_active_session()
    repository.upsert_active_session(active.model_copy(update={"active_job_id": job.job_id}))
    service.set_model_catalog(catalog)
    runtime = EditSessionRuntime()
    service.set_edit_session_runtime(runtime)
    maintenance = EditSessionMaintenanceService(repository=repository, asset_store=store,
        runtime=runtime, project_session=service)

    report = asyncio.run(maintenance.reconcile_on_startup())

    assert report.zombie_job_ids == [job.job_id]
    assert repository.get_render_job(job.job_id).status == "failed"
    assert repository.get_active_session().active_job_id is None
    assert service.current_model_resolution_status == "exact"


def test_startup_normalizes_hash_relocated_live_bindings_without_dropping_job_history(tmp_path):
    service, repository, _ = _target(tmp_path / "target")
    catalog, binding = _catalog_and_binding(tmp_path / "models", relocated=True)
    snapshot = _seed_live_session(service, repository, binding)
    job = RenderJobRecord(job_id="preserved-job", document_id="live-document", job_kind="segment_update",
        status="rendering", progress=0.4, message="interrupted")
    repository.save_render_job(job)
    service.set_model_catalog(catalog)

    service.recover_workspace_on_startup()

    restored = repository.get_snapshot(snapshot.snapshot_id)
    assert restored.voice_bindings[0].model_id == "verified"
    assert restored.voice_bindings[0].model_key == "verified"
    assert restored.voice_bindings[0].preset_id == binding.preset_id
    assert restored.document_version == snapshot.document_version
    assert restored.segments == snapshot.segments
    assert repository.get_render_job(job.job_id) == job
    assert repository.get_active_session().initialize_request.model_id == "verified"
    assert service.current_model_resolution_status == "exact"
    assert service.last_model_diagnostics["code"] == "MODEL_RELOCATED"


def test_startup_identity_validation_does_not_load_old_target_over_dirty_repository(tmp_path, monkeypatch):
    service, repository, _ = _target(tmp_path / "target")
    _, binding = _catalog_and_binding(tmp_path / "models")
    snapshot = _seed_live_session(service, repository, binding)
    target = tmp_path / "outdated.neo"
    target.write_bytes(b"older project")
    metadata_path = service.workspace_path / "workspace.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["target_path"] = str(target)
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(service, "_is_store_readable", lambda *args, **kwargs: True)
    monkeypatch.setattr(service, "open_project", lambda *args, **kwargs: pytest.fail("startup must preserve live dirty state"))

    assert service.recover_workspace_on_startup()["status"] == "target_intact"
    assert repository.get_snapshot(snapshot.snapshot_id) == snapshot
    assert target.read_bytes() == b"older project"


def test_startup_without_workspace_or_active_document_is_safe(tmp_path):
    service, repository, _ = _target(tmp_path / "target")
    assert service.recover_workspace_on_startup()["status"] == "no_active_workspace"
    service.create_workspace(project_id="empty", workspace_id="empty")
    assert service.recover_workspace_on_startup()["status"] == "workspace_only"
    assert service.validate_restored_model_state()["status"] == "no_active_document"
    assert repository.get_active_session() is None
