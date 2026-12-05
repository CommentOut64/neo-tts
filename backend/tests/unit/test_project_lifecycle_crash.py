import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import ActiveDocumentState
from backend.app.services.project_session_service import ProjectSessionService


def _repository(root: Path) -> EditSessionRepository:
    repository = EditSessionRepository(db_file=root / "session.db")
    repository.initialize_schema()
    return repository


@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
def test_process_crash_recovers_matching_repository_and_pointer(tmp_path, boundary):
    repository = _repository(tmp_path)
    service = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=repository)
    service.create_workspace(project_id="old", workspace_id="old-workspace")
    repository.upsert_active_session(ActiveDocumentState(document_id="old"))
    old_pointer = service.last_project_pointer.read_bytes()
    old_metadata = (service.workspace_path / "workspace.json").read_bytes()
    script = """
import os
from pathlib import Path
import sys
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import ActiveDocumentState
from backend.app.services.project_session_service import ProjectSessionService
root = Path(sys.argv[1])
repository = EditSessionRepository(db_file=root / 'session.db')
repository.initialize_schema()
service = ProjectSessionService(user_data_root=root, edit_session_repository=repository)
if sys.argv[2] == 'after_commit':
    service._publish_lifecycle_pointer = lambda _: os._exit(72)
with service._lifecycle_change():
    service._write_install_file(service.workspace_path / 'workspace.json', b'changed old metadata')
    service.create_workspace(project_id='new', workspace_id='new-workspace')
    repository.upsert_active_session(ActiveDocumentState(document_id='new'))
    if sys.argv[2] == 'before_commit':
        os._exit(71)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), boundary],
        cwd=Path(__file__).resolve().parents[3], capture_output=True, text=True, timeout=30, check=False,
    )
    assert child.returncode == (71 if boundary == "before_commit" else 72), child.stderr
    # Neither boundary publishes the new pointer before durable repo commit.
    assert service.last_project_pointer.read_bytes() == old_pointer
    assert (tmp_path / "project_install.json").is_file()

    restarted = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=_repository(tmp_path))

    if boundary == "before_commit":
        assert restarted.workspace_id == "old-workspace"
        assert repository.get_active_session().document_id == "old"
        assert (restarted.workspace_path / "workspace.json").read_bytes() == old_metadata
        assert not (tmp_path / "workspaces" / "new-workspace").exists()
    else:
        assert restarted.workspace_id == "new-workspace"
        assert repository.get_active_session().document_id == "new"
    assert not (tmp_path / "project_install.json").exists()


def test_failed_compensation_retains_original_error_and_recoverable_journal(tmp_path, monkeypatch):
    repository = _repository(tmp_path)
    service = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=repository)
    service.create_workspace(project_id="old", workspace_id="old-workspace")
    metadata_path = service.workspace_path / "workspace.json"
    original_metadata = metadata_path.read_bytes()
    original_atomic = service._atomic_install_bytes
    fail_restore = False

    def atomic(path, content):
        if fail_restore and path == metadata_path and content == original_metadata:
            raise OSError("injected restore failure")
        original_atomic(path, content)

    monkeypatch.setattr(service, "_atomic_install_bytes", atomic)
    with pytest.raises(ValueError, match="original install failure") as error, service._lifecycle_change():
        service._write_install_file(metadata_path, b"changed metadata")
        fail_restore = True
        raise ValueError("original install failure")

    assert "injected restore failure" in " ".join(error.value.__notes__)
    assert (tmp_path / "project_install.json").is_file()
    restarted = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=_repository(tmp_path))
    assert restarted.workspace_id == "old-workspace"
    assert metadata_path.read_bytes() == original_metadata
    assert json.loads(restarted.last_project_pointer.read_bytes())["workspace_id"] == "old-workspace"
