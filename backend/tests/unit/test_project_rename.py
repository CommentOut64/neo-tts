import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.export_service import ExportService
from backend.app.services.project_library_service import ProjectLibraryService
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import (
    NeoWriteBusyError,
    ProjectActiveJobError,
    ProjectInvalidNameError,
    ProjectNotSavedError,
    ProjectRenameConflictError,
    ProjectStore,
    ProjectTargetChangedError,
)
from backend.tests.unit.test_project_store import payload
from backend.tests.unit.test_render_job_service import _build_service


def build_service(root):
    repository = EditSessionRepository(db_file=root / "session.db")
    repository.initialize_schema()
    library = ProjectLibraryService(user_data_root=root)
    runtime = EditSessionRuntime()
    service = ProjectSessionService(user_data_root=root, edit_session_repository=repository,
        project_library=library, edit_session_runtime=runtime)
    return service, repository, library, runtime


def saved_service(root):
    service, repository, library, runtime = build_service(root)
    target = root / "原工程.neo"
    service.save(payload(), target=target)
    return service, repository, library, runtime, target


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_rename_preserves_bytes_dirty_identity_runtime_and_pin_then_save_uses_new_target(tmp_path):
    service, repository, library, runtime, old = saved_service(tmp_path)
    before = digest(old)
    service.mark_dirty(True)
    library.set_pinned(str(old), True)
    runtime._events["paused-history"] = []
    repository_before = repository.get_active_session()

    new = service.rename_project("新 名称", expected_target_path=str(old))

    assert new == tmp_path / "新 名称.neo"
    assert new.is_file() and not old.exists()
    assert digest(new) == before
    assert ProjectStore(new).read_save_revision() == 1
    assert repository.get_active_session() == repository_before
    assert "paused-history" in runtime._events
    meta = json.loads((service.workspace_path / "workspace.json").read_text())
    assert meta["dirty"] is True and meta["last_save_revision"] == 1
    assert meta["target_path"] == str(new)
    recent = library.list_recent()["items"]
    assert len(recent) == 1 and recent[0]["path"] == str(new) and recent[0]["pinned"]
    assert json.loads(service.last_project_pointer.read_text())["target_path"] == str(new)
    assert service.save(payload()) == 2
    assert not old.exists()
    with pytest.raises(ProjectTargetChangedError):
        service.save(payload(), target=old)


def test_readonly_rename_preserves_capability_and_exact_case_name(tmp_path):
    service, _, _, _, old = saved_service(tmp_path)
    service.current_capability = service.capability_for_status("read_only_degraded")
    service.current_model_resolution_status = "read_only_degraded"
    new = service.rename_project("Archive", expected_target_path=str(old))
    expected = digest(new)
    final = service.rename_project("archive", expected_target_path=str(new))
    assert final.name == "archive.neo" and digest(final) == expected
    assert next(path for path in tmp_path.glob("*.neo")).name == "archive.neo"
    assert service.current_capability["edit"] is False
    assert service.rename_project("archive", expected_target_path=str(final)) == final


@pytest.mark.parametrize("name", ["", " ", ".", "..", "CON", "com1.more", "NUL", "a/b", "a\\b", "a:", "a?", "a.", "a ", "a\n", "x" * 252])
def test_invalid_windows_names_do_not_change_source(tmp_path, name):
    service, _, _, _, old = saved_service(tmp_path)
    before = digest(old)
    with pytest.raises(ProjectInvalidNameError):
        service.rename_project(name, expected_target_path=str(old))
    assert old.is_file() and digest(old) == before and service.target_path == old


def test_rename_conflict_unsaved_stale_missing_and_active_work(tmp_path, monkeypatch):
    service, repository, _, runtime = build_service(tmp_path)
    with pytest.raises(ProjectNotSavedError):
        service.rename_project("new", expected_target_path="old")
    old = tmp_path / "old.neo"
    service.save(payload(), target=old)
    occupied = tmp_path / "occupied.neo"
    occupied.write_bytes(b"do not overwrite")
    with pytest.raises(ProjectRenameConflictError):
        service.rename_project("occupied", expected_target_path=str(old))
    assert occupied.read_bytes() == b"do not overwrite"
    with pytest.raises(ProjectTargetChangedError):
        service.rename_project("new", expected_target_path=str(occupied))
    monkeypatch.setattr(runtime, "has_active_job", lambda: True)
    with pytest.raises(ProjectActiveJobError):
        service.rename_project("new", expected_target_path=str(old))
    monkeypatch.setattr(runtime, "has_active_job", lambda: False)
    monkeypatch.setattr(repository, "list_non_terminal_export_jobs", lambda: [SimpleNamespace(status="exporting")])
    with pytest.raises(ProjectActiveJobError):
        service.rename_project("new", expected_target_path=str(old))
    monkeypatch.setattr(repository, "list_non_terminal_export_jobs", lambda: [])
    old.unlink()
    with pytest.raises(FileNotFoundError):
        service.rename_project("new", expected_target_path=str(old))


@pytest.mark.parametrize("phase", ["move", "metadata", "recent"])
def test_rename_failure_rolls_back_filename_metadata_pointer_and_recent(tmp_path, monkeypatch, phase):
    service, _, library, _, old = saved_service(tmp_path)
    metadata = service.workspace_path / "workspace.json"
    before = {p: p.read_bytes() for p in (old, metadata, service.last_project_pointer, library.recent_file)}
    write = service._write_install_file
    if phase == "move":
        monkeypatch.setattr(service, "_rename_file_no_replace", lambda *_: (_ for _ in ()).throw(PermissionError("locked")))
    else:
        def fail(path, content, **kwargs):
            write(path, content, **kwargs)
            if path == (metadata if phase == "metadata" else library.recent_file):
                raise OSError("injected write failure")
        monkeypatch.setattr(service, "_write_install_file", fail)
    with pytest.raises((OSError, NeoWriteBusyError)):
        service.rename_project("new", expected_target_path=str(old))
    assert service.target_path == old
    assert not (tmp_path / "new.neo").exists()
    assert all(path.read_bytes() == content for path, content in before.items())
    assert not service._lifecycle_journal_path.exists()


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
def test_rename_process_exit_recovers_consistent_file_and_pointer(tmp_path, boundary):
    service, _, library, _, old = saved_service(tmp_path)
    library.set_pinned(str(old), True)
    before = digest(old)
    code = """
import os,sys
from pathlib import Path
from backend.tests.unit.test_project_rename import build_service
service,_,_,_=build_service(Path(sys.argv[1]))
if sys.argv[2]=='before_commit':
    service._persist_last_project_pointer=lambda _:os._exit(71)
else:
    service._publish_lifecycle_pointer=lambda _:os._exit(72)
service.rename_project('new',expected_target_path=str(service.target_path))
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path), boundary], cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=30)
    assert child.returncode == (71 if boundary == "before_commit" else 72), child.stderr
    restarted, _, restored_library, _ = build_service(tmp_path)
    target = old if boundary == "before_commit" else tmp_path / "new.neo"
    assert restarted.target_path == target and target.is_file() and digest(target) == before
    assert len(list(tmp_path.glob("*.neo"))) == 1
    assert restored_library.list_recent()["items"][0]["path"] == str(target)
    assert restored_library.list_recent()["items"][0]["pinned"] is True
    assert not restarted._lifecycle_journal_path.exists()


def test_case_only_rename_process_exit_between_moves_restores_original_name(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Case-insensitive Windows filename transition")
    service, _, _, _, old = saved_service(tmp_path)
    old = service.rename_project("Original", expected_target_path=str(old))
    before = digest(old)
    code = """
import os,sys
from pathlib import Path
from backend.tests.unit.test_project_rename import build_service
service,_,_,_=build_service(Path(sys.argv[1]))
move=service._move_project_file
def terminate(source,target):
    move(source,target)
    os._exit(73)
service._move_project_file=terminate
service.rename_project('original',expected_target_path=str(service.target_path))
"""
    child = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=30)
    assert child.returncode == 73, child.stderr
    assert not old.exists()
    restarted, _, _, _ = build_service(tmp_path)
    assert restarted.target_path == old and digest(old) == before
    assert next(tmp_path.glob("*.neo")).name == "Original.neo"
    assert not list(tmp_path.glob("*.rename"))


def test_postcommit_pointer_failure_is_finished_on_restart(tmp_path, monkeypatch):
    service, _, _, _, old = saved_service(tmp_path)
    before = digest(old)
    monkeypatch.setattr(service, "_publish_lifecycle_pointer", lambda _: (_ for _ in ()).throw(OSError("publish failed")))
    with pytest.raises(OSError, match="publish failed"):
        service.rename_project("new", expected_target_path=str(old))
    assert service.target_path == tmp_path / "new.neo" and not old.exists()
    assert service._lifecycle_journal_path.exists()
    restarted, _, _, _ = build_service(tmp_path)
    assert restarted.target_path == tmp_path / "new.neo"
    assert digest(restarted.target_path) == before
    assert json.loads(restarted.last_project_pointer.read_text())["target_path"] == str(restarted.target_path)
    assert not restarted._lifecycle_journal_path.exists()


def test_destination_created_after_intent_is_not_moved_or_overwritten_by_compensation(tmp_path, monkeypatch):
    service, _, _, _, old = saved_service(tmp_path)
    original = digest(old)
    target = tmp_path / "new.neo"
    def collide(source, destination):
        assert source == old and destination == target
        destination.write_bytes(b"foreign destination")
        raise FileExistsError("destination won the race")
    monkeypatch.setattr(service, "_rename_file_no_replace", collide)
    with pytest.raises(ProjectRenameConflictError):
        service.rename_project("new", expected_target_path=str(old))
    assert old.is_file() and digest(old) == original
    assert target.read_bytes() == b"foreign destination"
    assert service.target_path == old and not service._lifecycle_journal_path.exists()


def test_rename_waits_for_save_capture_and_late_explicit_old_save_is_rejected(tmp_path, monkeypatch):
    service, _, _, _, old = saved_service(tmp_path)
    captured, release = threading.Event(), threading.Event()
    hydrate = service._hydrate_payload_assets
    def held(*args, **kwargs):
        captured.set()
        assert release.wait(10)
        return hydrate(*args, **kwargs)
    monkeypatch.setattr(service, "_hydrate_payload_assets", held)
    errors = []
    def saving():
        try:
            service.save(payload(), target=old)
        except Exception as exc:
            errors.append(exc)
    saver = threading.Thread(target=saving)
    saver.start()
    assert captured.wait(5)
    renamed = threading.Event()
    def rename():
        service.rename_project("new", expected_target_path=str(old))
        renamed.set()
    renamer = threading.Thread(target=rename)
    renamer.start()
    assert not renamed.wait(.05)
    release.set()
    saver.join(10)
    renamer.join(10)
    assert not errors and renamed.is_set() and not old.exists()
    assert ProjectStore(tmp_path / "new.neo").read_save_revision() == 2
    with pytest.raises(ProjectTargetChangedError):
        service.save(payload(), target=old)


def test_rename_router_returns_updated_summary_and_safe_validation_error(test_app_settings, tmp_path):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        old = tmp_path / "old.neo"
        app.state.project_session_service.save(payload(), target=old)
        renamed = client.post("/v1/projects/rename", json={"name": "新名字", "expected_target_path": str(old)})
        assert renamed.status_code == 200
        assert renamed.json()["display_name"] == "新名字"
        assert renamed.json()["target_path"] == str(tmp_path / "新名字.neo")
        invalid = client.post("/v1/projects/rename", json={"name": "CON", "expected_target_path": renamed.json()["target_path"]})
        assert invalid.status_code == 400 and invalid.json()["error"]["code"] == "PROJECT_INVALID_NAME"


def test_export_admission_and_rename_share_lifecycle_lock(tmp_path, monkeypatch):
    from backend.app.schemas.edit_session import ExportRequest, InitializeEditSessionRequest

    render = _build_service(tmp_path)
    job = render.create_initialize_job(InitializeEditSessionRequest(raw_text="第一句。第二句。", voice_id="demo"))
    render.run_initialize_job(job.job.job_id)
    repository = render._repository
    service = ProjectSessionService(user_data_root=tmp_path / "user", edit_session_repository=repository,
        edit_session_runtime=render._runtime, asset_store=render._asset_store)
    old = tmp_path / "original.neo"
    service.save(payload(project_id=job.job.document_id), target=old)
    exporter = ExportService(repository=repository, asset_store=render._asset_store,
        run_jobs_in_background=False, lifecycle_lock=render._runtime.lifecycle_lock)
    entered, release, rejected = threading.Event(), threading.Event(), threading.Event()
    start = exporter._start_job
    def held(export_job):
        entered.set()
        assert release.wait(10)
        start(export_job)
    monkeypatch.setattr(exporter, "_start_job", held)
    errors = []
    def exporting():
        try:
            exporter.create_export_job(ExportRequest(document_version=1, target_dir=str(tmp_path / "exports"), audio={"kind": "composition"}))
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=exporting)
    thread.start()
    assert entered.wait(5)
    def rename():
        try:
            service.rename_project("new", expected_target_path=str(old))
        except ProjectActiveJobError:
            rejected.set()
    renamer = threading.Thread(target=rename)
    renamer.start()
    assert not rejected.wait(.05)
    release.set()
    thread.join(10)
    renamer.join(10)
    assert rejected.is_set() and not errors and old.is_file()
