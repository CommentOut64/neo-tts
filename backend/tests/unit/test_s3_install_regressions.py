import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from backend.app.inference.editable_types import build_boundary_asset_id
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    InitializeEditSessionRequest,
    ReferenceBindingOverride,
)
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import NeoHashMismatchError
from backend.tests.unit.test_render_job_service import _build_service


def _tree_hashes(root):
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


def _target(root):
    repository = EditSessionRepository(db_file=root / "active-edit.db")
    repository.initialize_schema()
    store = EditAssetStore(project_root=root, assets_dir=root / "assets", export_root=root / "exports", staging_ttl_seconds=60)
    service = ProjectSessionService(user_data_root=root / "user", edit_session_repository=repository, asset_store=store)
    return service, repository, store


def _legacy_with_checkpoint(root):
    render = _build_service(root)
    accepted = render.create_initialize_job(InitializeEditSessionRequest(raw_text="第一句。第二句。第三句。", voice_id="demo"))
    render.pause_job(accepted.job.job_id)
    render.run_initialize_job(accepted.job.job_id)
    active = render._repository.get_active_session()
    checkpoint = render._repository.get_latest_checkpoint(active.document_id)
    # Store the reference under the source document's managed layout, as the
    # historical UI did before persisting profile overrides.
    reference = render._session_service._session_reference_asset_service.create_asset(
        session_id=active.document_id, filename="speaker.wav", payload=b"reference-audio",
        reference_text="参考文本", reference_language="zh",
    )
    for snapshot_id in (active.head_snapshot_id, checkpoint.working_snapshot_id):
        snapshot = render._repository.get_snapshot(snapshot_id)
        profile = snapshot.render_profiles[0].model_copy(update={"reference_overrides_by_binding": {
            "demo:gpt-sovits-v2": ReferenceBindingOverride(
                session_reference_asset_id=reference.reference_asset_id,
                reference_audio_path=reference.audio_path,
                reference_text=reference.reference_text,
                reference_text_fingerprint=reference.reference_text_fingerprint,
                reference_language=reference.reference_language,
            ),
        }})
        # Round-trip through Pydantic so this is a real repository override.
        snapshot = type(snapshot).model_validate(snapshot.model_copy(update={"render_profiles": [profile]}).model_dump())
        render._repository.save_snapshot(snapshot)
    return render, active, checkpoint, reference


def test_import_restores_checkpoint_managed_reference_and_materials_to_single_active_repository(tmp_path):
    _source, active, checkpoint, reference = _legacy_with_checkpoint(tmp_path / "legacy")
    before = _tree_hashes(tmp_path / "legacy")
    service, repository, store = _target(tmp_path / "target")

    root = service.import_legacy_session(tmp_path / "legacy" / "session.db")

    assert not (root / "session.db").exists()
    assert _tree_hashes(tmp_path / "legacy") == before
    restored = repository.get_active_session()
    assert restored.head_snapshot_id == active.head_snapshot_id
    assert repository.get_latest_checkpoint(active.document_id) == checkpoint
    assert len(restored.initialize_request.raw_text.splitlines()) == 3
    working = repository.get_snapshot(checkpoint.working_snapshot_id)
    assert len(working.segments) == 3
    head = repository.get_snapshot(restored.head_snapshot_id)
    completed = head.segments[0]
    assert store.load_segment_asset(completed.render_asset_id).segment_id == completed.segment_id
    assert store.load_timeline_manifest(head.timeline_manifest_id).document_id == active.document_id
    relocated = head.render_profiles[0].reference_overrides_by_binding["demo:gpt-sovits-v2"]
    assert Path(relocated.reference_audio_path).read_bytes() == b"reference-audio"
    assert str(store.assets_root) in relocated.reference_audio_path
    assert relocated.session_reference_asset_id == reference.reference_asset_id
    assert service.current_capability["edit"] is False


@pytest.mark.parametrize("failure", ["materialization", "repository_install", "workspace_metadata"])
def test_failed_legacy_install_restores_old_repository_pointer_and_assets(tmp_path, monkeypatch, failure):
    source_render, _, _, _ = _legacy_with_checkpoint(tmp_path / "legacy")
    source_before = _tree_hashes(tmp_path / "legacy")
    service, repository, store = _target(tmp_path / "target")
    old_render = _build_service(tmp_path / "old")
    accepted = old_render.create_initialize_job(InitializeEditSessionRequest(raw_text="原来的工程。", voice_id="demo"))
    old_render.run_initialize_job(accepted.job.job_id)
    old_active = old_render._repository.get_active_session()
    old_head = old_render.get_head_snapshot()
    repository.save_snapshot(old_head)
    repository.upsert_active_session(old_active)
    service.create_workspace(project_id=old_active.document_id, workspace_id="old-workspace")
    service.target_path = tmp_path / "old.neo"
    service._persist_last_project_pointer(service.workspace_id)
    marker = store.assets_root / "existing" / "keep.bin"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"existing asset")
    shared_asset_id = source_render.get_head_snapshot().segments[0].render_asset_id
    shared_dir = store.segment_asset_path(shared_asset_id)
    shared_dir.mkdir(parents=True)
    (shared_dir / "audio.wav").write_bytes(
        (source_render._asset_store.segment_asset_path(shared_asset_id) / "audio.wav").read_bytes()
    )
    (shared_dir / "metadata.json").write_text('{"prior_metadata":"must survive failed installation"}', encoding="utf-8")
    before_assets = _tree_hashes(store.assets_root)
    before_pointer = service.last_project_pointer.read_bytes()
    before_metadata = (service.workspace_path / "workspace.json").read_bytes()
    old_workspace = service.workspace_id
    old_workspaces = {path.name for path in service.workspaces_root.iterdir()}
    old_target = service.target_path
    if failure == "materialization":
        original = service._write_install_file
        def fail_write(path, content, **kwargs):
            original(path, content, **kwargs)
            if path.name == "audio.wav":
                raise OSError("injected materialization failure")
        monkeypatch.setattr(service, "_write_install_file", fail_write)
    elif failure == "repository_install":
        original = service._install_edit_session_state
        def fail_install(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected repository installation failure")
        monkeypatch.setattr(service, "_install_edit_session_state", fail_install)
    else:
        original = service.mark_dirty
        def fail_metadata(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected workspace metadata failure")
        monkeypatch.setattr(service, "mark_dirty", fail_metadata)

    with pytest.raises(OSError, match="injected"):
        service.import_legacy_session(tmp_path / "legacy" / "session.db")

    assert _tree_hashes(tmp_path / "legacy") == source_before
    assert repository.get_active_session() == old_active
    assert repository.get_snapshot(old_head.snapshot_id) == old_head
    assert service.workspace_id == old_workspace
    assert service.target_path == old_target
    assert service.last_project_pointer.read_bytes() == before_pointer
    assert (service.workspace_path / "workspace.json").read_bytes() == before_metadata
    assert _tree_hashes(store.assets_root) == before_assets
    assert {path.name for path in service.workspaces_root.iterdir()} == old_workspaces


def test_corrupt_legacy_reference_is_rejected_instead_of_becoming_pending(tmp_path):
    _, _, _, reference = _legacy_with_checkpoint(tmp_path / "legacy")
    Path(reference.audio_path).write_bytes(b"tampered")
    service, repository, _ = _target(tmp_path / "target")
    with pytest.raises(NeoHashMismatchError):
        service.import_legacy_session(tmp_path / "legacy" / "session.db")
    assert repository.get_active_session() is None
    assert service.workspace_id is None


def test_corrupt_existing_legacy_material_metadata_is_not_silently_imported_as_pending(tmp_path):
    render, _, _, _ = _legacy_with_checkpoint(tmp_path / "legacy")
    asset_id = render.get_head_snapshot().segments[0].render_asset_id
    (render._asset_store.segment_asset_path(asset_id) / "metadata.json").write_text("{broken json", encoding="utf-8")
    before = _tree_hashes(tmp_path / "legacy")
    service, repository, _ = _target(tmp_path / "target")
    with pytest.raises(json.JSONDecodeError):
        service.import_legacy_session(tmp_path / "legacy" / "session.db")
    assert repository.get_active_session() is None
    assert service.workspace_id is None
    assert _tree_hashes(tmp_path / "legacy") == before


def test_real_round3_legacy_fixture_keeps_active_head_baseline_and_available_assets(tmp_path):
    fixture = Path(__file__).resolve().parents[3] / "_s3_e2e_tmp" / "round3-20261204" / "legacy"
    if not (fixture / "session.db").is_file():
        pytest.skip("local round3 legacy fixture is unavailable")
    source = tmp_path / "legacy"
    shutil.copytree(fixture, source)
    # The historical session and formal assets were archived separately from
    # managed references. Build one portable source inside this test's temp root.
    reference_fixture = fixture.parent / "isolated-restored-assets" / "references"
    if not reference_fixture.is_dir():
        pytest.skip("local round3 managed-reference fixture is unavailable")
    shutil.copytree(reference_fixture, source / "assets" / "references", dirs_exist_ok=True)
    before = _tree_hashes(source)
    with sqlite3.connect(f"{(source / 'session.db').as_uri()}?mode=ro", uri=True) as connection:
        active = json.loads(connection.execute("SELECT payload FROM active_session").fetchone()[0])
        expected_snapshots = [row[0] for row in connection.execute("SELECT snapshot_id FROM snapshots WHERE document_id=?", (active["document_id"],))]
    service, repository, store = _target(tmp_path / "target")
    root = service.import_legacy_session(source / "session.db")
    restored = repository.get_active_session()
    assert restored.head_snapshot_id == active["head_snapshot_id"]
    assert restored.baseline_snapshot_id == active["baseline_snapshot_id"]
    assert not (root / "session.db").exists()
    assert all(repository.get_snapshot(snapshot_id) is not None for snapshot_id in expected_snapshots)
    assert repository.get_latest_checkpoint(restored.document_id) is None
    for snapshot_id in (restored.head_snapshot_id, restored.baseline_snapshot_id):
        snapshot = repository.get_snapshot(snapshot_id)
        assert len(snapshot.segments) == 5
        assert len(snapshot.edges) == 4
        for segment in snapshot.segments:
            source_audio = source / "assets" / "formal" / "segments" / segment.render_asset_id / "audio.wav"
            if source_audio.is_file():
                assert (store.segment_asset_path(segment.render_asset_id) / "audio.wav").read_bytes() == source_audio.read_bytes()
        for edge in snapshot.edges:
            segments = {item.segment_id: item for item in snapshot.segments}
            boundary_id = build_boundary_asset_id(left_segment_id=edge.left_segment_id,
                left_render_version=segments[edge.left_segment_id].render_version, right_segment_id=edge.right_segment_id,
                right_render_version=segments[edge.right_segment_id].render_version, edge_version=edge.edge_version,
                boundary_strategy=edge.effective_boundary_strategy or edge.boundary_strategy)
            source_audio = source / "assets" / "formal" / "boundaries" / boundary_id / "audio.wav"
            if source_audio.is_file():
                assert (store.boundary_asset_path(boundary_id) / "audio.wav").read_bytes() == source_audio.read_bytes()
        assert store.load_timeline_manifest(snapshot.timeline_manifest_id).document_id == restored.document_id
        for block_id in snapshot.block_ids:
            source_audio = source / "assets" / "formal" / "blocks" / block_id / "audio.wav"
            if source_audio.is_file():
                assert (store.block_asset_path(block_id) / "audio.wav").read_bytes() == source_audio.read_bytes()
        for profile in snapshot.render_profiles:
            for override in profile.reference_overrides_by_binding.values():
                if override.session_reference_asset_id:
                    assert override.reference_audio_path
                    assert str(store.assets_root) in override.reference_audio_path
                    assert Path(override.reference_audio_path).is_file()
                    assert hashlib.sha256(Path(override.reference_audio_path).read_bytes()).hexdigest() == override.reference_audio_fingerprint
    assert _tree_hashes(source) == before


def test_repeated_new_open_import_publishes_matching_pointer_without_leftover_journal(tmp_path):
    from backend.app.services.project_store import ProjectStore
    from backend.tests.unit.test_project_store import payload

    _, legacy_active, _, _ = _legacy_with_checkpoint(tmp_path / "legacy")
    archive = tmp_path / "source.neo"
    ProjectStore(archive).save(payload(project_id="archive"))
    service, repository, _ = _target(tmp_path / "target")

    for _ in range(2):
        service.new_project(project_id="blank")
        assert repository.get_active_session() is None
        assert json.loads(service.last_project_pointer.read_bytes())["workspace_id"] == service.workspace_id
        service.open_project(archive)
        assert repository.get_active_session().document_id == "archive"
        assert json.loads(service.last_project_pointer.read_bytes())["target_path"] == str(archive.resolve())
        service.import_legacy_session(tmp_path / "legacy" / "session.db")
        assert repository.get_active_session().document_id == legacy_active.document_id
        assert json.loads(service.last_project_pointer.read_bytes())["workspace_id"] == service.workspace_id
        assert not (service.user_data_root / "project_install.json").exists()

    restarted = ProjectSessionService(
        user_data_root=service.user_data_root, edit_session_repository=repository,
    )
    assert restarted.workspace_id == service.workspace_id
    assert repository.get_active_session().document_id == legacy_active.document_id
