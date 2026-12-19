"""Workspace lifecycle and capture coordination for S3 project files."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import wave
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from backend.app.core.exceptions import AssetNotFoundError
from backend.app.inference.asset_fingerprint import fingerprint_text
from backend.app.inference.editable_types import build_boundary_asset_id
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    CheckpointState,
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    InitializeEditSessionRequest,
    RenderProfile,
    SegmentGroup,
    VoiceBinding,
)
from backend.app.services.project_store import (
    NeoClosureError,
    NeoError,
    NeoHashMismatchError,
    NeoTargetBusyError,
    NeoWriteBusyError,
    ProjectActiveJobError,
    ProjectInvalidNameError,
    ProjectNotSavedError,
    ProjectReadOnlyError,
    ProjectRenameConflictError,
    ProjectStore,
    ProjectTargetChangedError,
    WorkspaceCreateError,
    sha256_bytes,
)
from backend.app.services.render_config_resolver import (
    effective_voice_binding_id,
    load_workspace_preset_snapshot,
)
from backend.app.services.session_reference_asset_service import (
    SessionReferenceAsset,
    SessionReferenceAssetService,
)

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class CaptureToken:
    workspace_id: str
    project_id: str
    head_revision: int = 0
    baseline_revision: int = 0
    timeline_revision: int = 0
    checkpoint_partial_revision: int = 0
    checkpoint_working_revision: int = 0
    draft_revision: int = 0
    input_revision: int = 0
    reference_hashes: dict[str, str] | None = None
    root_asset_ids: tuple[str, ...] = ()
    expected_save_revision: int = 0
    created_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "head_revision": self.head_revision,
            "baseline_revision": self.baseline_revision,
            "timeline_revision": self.timeline_revision,
            "checkpoint_partial_revision": self.checkpoint_partial_revision,
            "checkpoint_working_revision": self.checkpoint_working_revision,
            "draft_revision": self.draft_revision,
            "input_revision": self.input_revision,
            "reference_hashes": self.reference_hashes or {},
            "root_asset_ids": list(self.root_asset_ids),
            "expected_save_revision": self.expected_save_revision,
            "created_at": self.created_at,
        }


class ProjectSessionService:
    def __init__(
        self,
        *,
        user_data_root: str | Path,
        workspace_id: str | None = None,
        asset_store: object | None = None,
        model_catalog: object | None = None,
        edit_session_repository: object | None = None,
        session_reference_asset_service: SessionReferenceAssetService | None = None,
        edit_session_runtime: object | None = None,
        project_library: object | None = None,
    ) -> None:
        self.user_data_root = Path(user_data_root).resolve()
        self.workspaces_root = self.user_data_root / "workspaces"
        self.workspaces_root.mkdir(parents=True, exist_ok=True)
        self.pins_dir = self.user_data_root / "pins"
        self.pins_dir.mkdir(parents=True, exist_ok=True)
        self.last_project_pointer = self.user_data_root / "last_project.json"
        self._lifecycle_journal_path = self.user_data_root / "project_install.json"
        self.workspace_id = workspace_id
        self.target_path: Path | None = None
        self._lock = threading.RLock()
        self._file_operation_lock = threading.RLock()
        self._gc_lock = threading.RLock()
        self._pins: dict[str, int] = {}
        self._asset_store = asset_store
        self._model_catalog = model_catalog
        self._edit_session_repository = edit_session_repository
        self._edit_session_runtime = edit_session_runtime
        self._project_library = project_library
        if session_reference_asset_service is not None:
            self._session_reference_asset_service = session_reference_asset_service
        elif asset_store is not None and hasattr(asset_store, "assets_root"):
            self._session_reference_asset_service = SessionReferenceAssetService(
                assets_root=Path(asset_store.assets_root)
            )
        else:
            self._session_reference_asset_service = None
        self.current_model_resolution_status = "exact"
        self.current_capability = self.capability_for_status("exact")
        self.last_model_diagnostics: dict[str, Any] = {}
        self.last_save_stale = False
        self._dirty_mark_epoch = 0
        self._save_capture_ctx = threading.local()
        self._recover_lifecycle_install()
        if self.workspace_id is None:
            self._restore_last_project_pointer()
        else:
            self._load_workspace_state(self.workspace_id)

    def _load_workspace_state(self, workspace_id: str) -> None:
        meta_path = self._workspace_path(workspace_id) / "workspace.json"
        if not meta_path.is_file():
            return
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        raw_target = meta.get("target_path")
        self.target_path = Path(raw_target).resolve() if isinstance(raw_target, str) and raw_target else None
        status = str(meta.get("model_resolution_status") or "exact")
        self.current_model_resolution_status = status
        self.current_capability = self.capability_for_status(status)
        diagnostics = meta.get("diagnostics")
        self.last_model_diagnostics = dict(diagnostics) if isinstance(diagnostics, dict) else {}

    def current_identity(self) -> tuple[str | None, str | None]:
        """返回当前活动工作区的 (project_id, workspace_id) 身份对。"""
        with self._lock:
            workspace_id = self.workspace_id
            if not workspace_id:
                return None, None
            meta_path = self._workspace_path(workspace_id) / "workspace.json"
            project_id: str | None = None
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    raw_project_id = meta.get("project_id")
                    if isinstance(raw_project_id, str) and raw_project_id.strip():
                        project_id = raw_project_id
                except (OSError, json.JSONDecodeError):
                    project_id = None
            return project_id, workspace_id

    def _persist_last_project_pointer(self, workspace_id: str) -> None:
        payload = {
            "workspace_id": workspace_id,
            "target_path": str(self.target_path) if self.target_path else None,
            "updated_at": _now(),
        }
        content = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        journal = getattr(self, "_lifecycle_journal", None)
        if journal is not None:
            journal["new_pointer"] = base64.b64encode(content).decode("ascii")
            self._persist_lifecycle_journal()
            return
        self._atomic_install_bytes(self.last_project_pointer, content)

    def _clear_last_project_pointer(self) -> None:
        journal = getattr(self, "_lifecycle_journal", None)
        if journal is not None:
            journal["new_pointer"] = None
            self._persist_lifecycle_journal()
            return
        if self.last_project_pointer.exists():
            self.last_project_pointer.unlink(missing_ok=True)

    @staticmethod
    def _atomic_install_bytes(path: Path, content: bytes | None) -> None:
        if content is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _persist_lifecycle_journal(self) -> None:
        self._atomic_install_bytes(
            self._lifecycle_journal_path,
            json.dumps(self._lifecycle_journal, sort_keys=True).encode("utf-8"),
        )

    def _publish_lifecycle_pointer(self, journal: dict[str, Any]) -> None:
        encoded = journal["new_pointer"]
        self._atomic_install_bytes(
            self.last_project_pointer, base64.b64decode(encoded) if encoded is not None else None,
        )

    def _restore_lifecycle_files(self, journal: dict[str, Any]) -> list[str]:
        failures = []
        for move in reversed(journal.get("file_moves", [])):
            try:
                source, target = Path(move["source"]), Path(move["target"])
                if not target.exists():
                    continue
                probe = target.stat()
                if (probe.st_dev, probe.st_ino) != (move["device"], move["inode"]):
                    # The intent was journalled, but the actual move may have
                    # failed because another file won the destination race.
                    continue
                if not source.exists():
                    self._rename_file_no_replace(target, source)
                else:
                    raise OSError("Cannot restore rename because both paths exist")
            except OSError as exc:
                failures.append(f"rename {move['target']}: {exc}")
        for raw_path, encoded in journal["old_files"].items():
            try:
                self._atomic_install_bytes(Path(raw_path), base64.b64decode(encoded) if encoded is not None else None)
            except OSError as exc:
                failures.append(f"{raw_path}: {exc}")
        for raw_root in journal["created_workspaces"]:
            root = Path(raw_root)
            try:
                if root.parent == self.workspaces_root and root.exists():
                    shutil.rmtree(root)
            except OSError as exc:
                failures.append(f"{raw_root}: {exc}")
        return failures

    def _recover_lifecycle_install(self) -> None:
        if not self._lifecycle_journal_path.is_file():
            return
        journal = json.loads(self._lifecycle_journal_path.read_text(encoding="utf-8"))
        repository = self._edit_session_repository
        if journal["uses_repository"] and repository is None:
            raise RuntimeError("Project install recovery requires its edit-session repository")
        committed = (repository.project_install_committed(journal["token"])
                     if journal["uses_repository"] else journal.get("committed", False))
        if committed:
            self._publish_lifecycle_pointer(journal)
        else:
            failures = self._restore_lifecycle_files(journal)
            if failures:
                raise OSError("Project install recovery incomplete: " + "; ".join(failures))
        self._lifecycle_journal_path.unlink(missing_ok=True)

    def _record_recent_safely(
        self,
        target_path: Path | None,
        *,
        last_action: str,
        project_id: str | None = None,
        save_revision: int | None = None,
    ) -> None:
        library = getattr(self, "_project_library", None)
        if library is None or target_path is None or not hasattr(library, "record_recent"):
            return
        try:
            library.record_recent(
                target_path,
                last_action=last_action,
                project_id=project_id,
                save_revision=save_revision,
            )
        except Exception as exc:
            logger.warning("Failed to record recent project '%s': %s", target_path, exc)

    def _restore_last_project_pointer(self) -> None:
        if not self.last_project_pointer.is_file():
            return
        try:
            pointer = json.loads(self.last_project_pointer.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        wid = pointer.get("workspace_id") if isinstance(pointer, dict) else None
        if not isinstance(wid, str) or not wid:
            return
        try:
            meta_path = self._workspace_path(wid) / "workspace.json"
        except ValueError:
            return
        if not meta_path.is_file():
            return
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if meta.get("clean_closed", False):
            return
        self.workspace_id = wid
        self._load_workspace_state(wid)

    def set_edit_session_runtime(self, runtime: object | None) -> None:
        self._edit_session_runtime = runtime

    def assert_no_active_job(self) -> None:
        runtime = self._edit_session_runtime
        if runtime is not None and hasattr(runtime, "has_active_job") and runtime.has_active_job():
            raise ProjectActiveJobError("cannot switch or close project while a render job is active")

    @contextmanager
    def _lifecycle_change(self, *, reset_runtime: bool = True):
        runtime_lock = getattr(self._edit_session_runtime, "lifecycle_lock", None)
        with self._file_operation_lock, runtime_lock if runtime_lock is not None else nullcontext():
            self.assert_no_active_job()
            with self._lock:
                # A prior committed publication or compensation may have failed.
                # Finish it before replacing the sole recovery journal.
                self._recover_lifecycle_install()
                repository = self._edit_session_repository
                transaction = getattr(repository, "transaction", None)
                previous = (self.workspace_id, self.target_path, dict(self.current_capability),
                            self.current_model_resolution_status, dict(self.last_model_diagnostics),
                            self.last_save_stale, self._dirty_mark_epoch)
                paths = [self.last_project_pointer]
                if self.workspace_id:
                    paths.append(self.workspace_path / "workspace.json")
                metadata = {p: p.read_bytes() if p.is_file() else None for p in paths}
                self._install_file_changes = {}
                self._install_created_workspaces = []
                journal = {
                    "token": uuid4().hex,
                    "uses_repository": transaction is not None,
                    "committed": False,
                    "old_files": {str(p): base64.b64encode(content).decode("ascii") if content is not None else None
                                  for p, content in metadata.items()},
                    "new_pointer": base64.b64encode(metadata[self.last_project_pointer]).decode("ascii")
                                   if metadata[self.last_project_pointer] is not None else None,
                    "created_workspaces": [],
                    "file_moves": [],
                }
                self._lifecycle_journal = journal
                committed = False
                try:
                    self._persist_lifecycle_journal()
                    with transaction() if transaction else nullcontext():
                        yield
                        if transaction is not None:
                            repository.record_project_install(journal["token"])
                    if transaction is None:
                        journal["committed"] = True
                        self._persist_lifecycle_journal()
                    committed = True
                    self._publish_lifecycle_pointer(journal)
                    self._lifecycle_journal_path.unlink(missing_ok=True)
                except BaseException as exc:
                    if not committed:
                        (self.workspace_id, self.target_path, self.current_capability,
                         self.current_model_resolution_status, self.last_model_diagnostics,
                         self.last_save_stale, self._dirty_mark_epoch) = previous
                        failures = self._restore_lifecycle_files(journal)
                        if failures:
                            diagnostic = "Project install rollback incomplete: " + "; ".join(failures)
                            logger.error(diagnostic)
                            exc.add_note(diagnostic)
                        else:
                            try:
                                self._lifecycle_journal_path.unlink(missing_ok=True)
                            except OSError as cleanup_error:
                                diagnostic = f"Project install rollback journal retained: {cleanup_error}"
                                logger.error(diagnostic)
                                exc.add_note(diagnostic)
                    else:
                        # The repository has committed. Keep its matching in-memory
                        # state and durable journal; startup completes publication.
                        logger.exception("Project install committed; pointer publication requires recovery")
                    raise
                else:
                    if reset_runtime and self._edit_session_runtime is not None:
                        self._edit_session_runtime.reset()
                finally:
                    del self._install_file_changes
                    del self._install_created_workspaces
                    del self._lifecycle_journal

    def _write_install_file(self, path: Path, content: bytes, *, immutable: bool = False) -> None:
        changes = getattr(self, "_install_file_changes", None)
        if immutable and path.is_file():
            if self._file_sha256(str(path)) != sha256_bytes(content):
                raise NeoHashMismatchError("Existing asset identity has different content")
            return
        if changes is not None and path not in changes:
            changes[path] = path.read_bytes() if path.is_file() else None
            journal = self._lifecycle_journal
            previous = changes[path]
            journal["old_files"].setdefault(
                str(path), base64.b64encode(previous).decode("ascii") if previous is not None else None,
            )
            self._persist_lifecycle_journal()
        self._atomic_install_bytes(path, content)

    def new_project(self, *, project_id: str | None = None, workspace_id: str | None = None) -> Path:
        with self._lifecycle_change():
            root = self.create_workspace(project_id=project_id, workspace_id=workspace_id)
            if self._edit_session_repository is not None:
                self._edit_session_repository.clear()
            return root

    @staticmethod
    def _validate_project_name(name: str) -> str:
        reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                    *{f"COM{i}" for i in range(1, 10)}, *{f"LPT{i}" for i in range(1, 10)},
                    "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
        if (not isinstance(name, str) or not name.strip() or name in {".", ".."}
                or name.endswith((" ", ".")) or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
                or name.split(".")[0].upper() in reserved
                or len((name + ".neo").encode("utf-16-le")) // 2 > 255):
            raise ProjectInvalidNameError("Invalid Windows project filename")
        return name

    @staticmethod
    def _rename_file_no_replace(source: Path, target: Path) -> None:
        # Windows os.rename never replaces an existing destination, including a
        # file created after our eligibility check. No project bytes are copied.
        if target.exists():
            raise FileExistsError("Project rename destination already exists")
        source.rename(target)

    def _move_project_file(self, source: Path, target: Path) -> None:
        probe = source.stat()
        self._lifecycle_journal["file_moves"].append({
            "source": str(source), "target": str(target),
            "device": probe.st_dev, "inode": probe.st_ino,
        })
        self._persist_lifecycle_journal()
        self._rename_file_no_replace(source, target)

    def rename_project(self, name: str, *, expected_target_path: str) -> Path:
        name = self._validate_project_name(name)
        with self._lifecycle_change(reset_runtime=False):
            if self.workspace_id is None or self.target_path is None:
                raise ProjectNotSavedError("Save the project before renaming it")
            source = self.target_path
            if not isinstance(expected_target_path, str) or not expected_target_path:
                raise ProjectTargetChangedError("Expected project target is required")
            if Path(expected_target_path).resolve() != source.resolve():
                raise ProjectTargetChangedError("Active project target changed")
            if source.is_symlink() or not source.is_file():
                raise FileNotFoundError("Project source is unavailable")
            repository = self._edit_session_repository
            if repository is not None and hasattr(repository, "list_non_terminal_export_jobs"):
                if repository.list_non_terminal_export_jobs():
                    raise ProjectActiveJobError("Cannot rename while an export is active")
            target = source.with_name(name + ".neo")
            if str(target) == str(source):
                return source
            case_only = os.path.normcase(str(target)) == os.path.normcase(str(source))
            if not case_only and target.exists():
                raise ProjectRenameConflictError("Project rename destination already exists")
            with self._workspace_write_lock():
                # Validate and close every SQLite handle before Windows rename.
                ProjectStore(source).read_save_revision()
                try:
                    if case_only:
                        temporary = source.with_name(f".{source.name}.{uuid4().hex}.rename")
                        self._move_project_file(source, temporary)
                        self._move_project_file(temporary, target)
                    else:
                        self._move_project_file(source, target)
                except FileExistsError as exc:
                    raise ProjectRenameConflictError("Project rename destination already exists") from exc
                except PermissionError as exc:
                    raise NeoWriteBusyError("Project rename source is in use") from exc
                self.target_path = target
                metadata_path = self.workspace_path / "workspace.json"
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                metadata["target_path"] = str(target)
                self._write_install_file(metadata_path, json.dumps(metadata, sort_keys=True).encode("utf-8"))
                library = self._project_library
                if library is not None:
                    library.rename_recent(source, target, writer=self._write_install_file)
                self._persist_last_project_pointer(self.workspace_id)
            return target

    @staticmethod
    def capability_for_status(status: str) -> dict[str, bool]:
        if status == "exact":
            return {"play": True, "export": True, "edit": True, "render": True, "boundary": True}
        # ``replacement_checking`` and ``replacement_compatible`` are only
        # forward-compatible values reserved for a later S2/S7 replacement
        # workflow.  S3 never produces or validates either state, so opening
        # such a file must remain degraded rather than unlocking edits based
        # on an unverified candidate model.
        return {"play": True, "export": True, "edit": False, "render": False, "boundary": False}

    @staticmethod
    def _validate_logical_id(value: str, label: str) -> str:
        normalized = str(value).strip()
        if not normalized or normalized in {".", ".."} or any(separator in normalized for separator in ("/", "\\")):
            raise ValueError(f"invalid {label}")
        return normalized

    def set_model_catalog(self, catalog: object | None) -> None:
        """Install the S2 resolver without copying or owning its catalog."""
        self._model_catalog = catalog

    def set_edit_session_repository(self, repository: object | None) -> None:
        self._edit_session_repository = repository

    def _workspace_path(self, workspace_id: str) -> Path:
        if (
            not workspace_id
            or Path(workspace_id).name != workspace_id
            or any(c in workspace_id for c in "/\\")
        ):
            raise ValueError("invalid workspace id")
        path = (self.workspaces_root / workspace_id).resolve()
        if self.workspaces_root not in path.parents:
            raise ValueError("workspace escapes root")
        return path

    @property
    def workspace_path(self) -> Path:
        if self.workspace_id is None:
            raise RuntimeError("workspace not initialized")
        return self._workspace_path(self.workspace_id)

    @property
    def session_db(self) -> Path:
        return self.workspace_path / "session.db"

    def _prepare_save_workspace(
        self,
        payload: dict[str, Any],
        token: CaptureToken | None,
    ) -> str:
        """Validate the capture and lazily create its first workspace.

        The application service is constructed before a project is selected,
        so ``workspace_id`` is intentionally unset during startup.  A first
        save is still a valid way to materialize a project, but only when the
        request contains a usable project identity.  A non-zero capture
        revision is evidence that the caller expected an existing target; do
        not create a new empty workspace and turn that stale/invalid request
        into an apparently valid save.
        """
        if not isinstance(payload, dict):
            raise ValueError("project payload is required")
        project = payload.get("project")
        if not isinstance(project, dict):
            raise ValueError("project payload is required")
        raw_project_id = project.get("project_id")
        if raw_project_id is None:
            raise ValueError("project id is required")
        project_id = self._validate_logical_id(str(raw_project_id), "project id")

        if self.workspace_id is None:
            if token is not None and token.expected_save_revision != 0:
                # Preserve the pre-existing initialization failure for a
                # token that refers to a prior save.  Creating a blank
                # workspace here would bypass the expected-revision check.
                # Surface it as the same stable conflict used for an
                # existing target whose revision no longer matches.  The
                # router previously treated the RuntimeError as a generic
                # NEO_STORAGE_ERROR, which made a stale first-save request
                # look like an infrastructure failure to the client.
                raise NeoWriteBusyError("workspace not initialized")
            with self._lock:
                if self.workspace_id is None:
                    self.create_workspace(project_id=project_id)
        return project_id

    def create_workspace(
        self, *, project_id: str | None = None, workspace_id: str | None = None
    ) -> Path:
        with self._lock:
            wid = workspace_id or uuid4().hex
            root = self._workspace_path(wid)
            pid = self._validate_logical_id(project_id or uuid4().hex, "project id")
            try:
                root.mkdir(parents=True, exist_ok=False)
                created = getattr(self, "_install_created_workspaces", None)
                if created is not None:
                    created.append(root)
                    self._lifecycle_journal["created_workspaces"].append(str(root))
                    self._persist_lifecycle_journal()
                # Per D-A: global EditSessionRepository + EditAssetStore is the
                # single active truth; workspace stores only lightweight metadata.
                (root / "workspace.json").write_text(
                    json.dumps(
                        {
                            "workspace_id": wid,
                            "project_id": pid,
                            "target_path": None,
                            "clean_closed": False,
                            "model_resolution_status": "exact",
                            "created_at": _now(),
                            "last_opened_at": _now(),
                            "last_save_revision": 0,
                            "dirty": False,
                            "schema_version": 1,
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
            except OSError as exc:
                raise WorkspaceCreateError(str(exc)) from exc
            self.workspace_id = wid
            self.target_path = None
            self.current_model_resolution_status = "exact"
            self.current_capability = self.capability_for_status("exact")
            self.last_model_diagnostics = {}
            self.last_save_stale = False
            self._persist_last_project_pointer(wid)
            return root

    def mark_dirty(self, dirty: bool = True) -> None:
        if dirty:
            self._dirty_mark_epoch += 1
        path = self.workspace_path / "workspace.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data["dirty"] = dirty
        data["last_opened_at"] = _now()
        self._write_install_file(path, json.dumps(data, sort_keys=True).encode("utf-8"))

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _active_cross_process_pinned_asset_ids(self) -> set[str]:
        pinned: set[str] = set()
        if not self.pins_dir.is_dir():
            return pinned
        now = time.time()
        for lease_file in list(self.pins_dir.glob("*.pin.json")):
            if lease_file.is_symlink():
                continue
            try:
                data = json.loads(lease_file.read_text(encoding="utf-8"))
                expires_at = float(data["expires_at"])
                pid = int(data["pid"])
                asset_ids = data.get("asset_ids", [])
                if not isinstance(asset_ids, list):
                    raise ValueError("invalid pin asset_ids")
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                lease_file.unlink(missing_ok=True)
                continue
            if expires_at <= now or not self._is_pid_alive(pid):
                lease_file.unlink(missing_ok=True)
                continue
            for item in asset_ids:
                if isinstance(item, str) and item:
                    pinned.add(item)
        return pinned

    @contextmanager
    def pin_assets(
        self,
        asset_ids: Iterator[str] | list[str] | set[str],
        *,
        ttl_seconds: float = 3600.0,
    ) -> Iterator[None]:
        """Pin a captured asset closure across save/play/export/GC operations."""
        ids = [str(asset_id) for asset_id in asset_ids]
        lease_path: Path | None = None
        if ids:
            self.pins_dir.mkdir(parents=True, exist_ok=True)
            lease_path = self.pins_dir / f"{os.getpid()}-{uuid4().hex}.pin.json"
            lease_tmp = lease_path.with_name(f".{lease_path.name}.tmp")
            lease_payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "asset_ids": sorted(set(ids)),
                    "created_at": _now(),
                    "expires_at": time.time() + ttl_seconds,
                },
                sort_keys=True,
            )
            lease_tmp.write_text(lease_payload, encoding="utf-8")
            os.rename(lease_tmp, lease_path)
        with self._gc_lock:
            for asset_id in ids:
                self._pins[asset_id] = self._pins.get(asset_id, 0) + 1
        try:
            yield
        finally:
            if lease_path is not None:
                lease_path.unlink(missing_ok=True)
            with self._gc_lock:
                for asset_id in ids:
                    count = self._pins.get(asset_id, 0) - 1
                    if count > 0:
                        self._pins[asset_id] = count
                    else:
                        self._pins.pop(asset_id, None)

    def pinned_asset_ids(self) -> set[str]:
        with self._gc_lock:
            local = set(self._pins)
        return local | self._active_cross_process_pinned_asset_ids()

    @contextmanager
    def read_assets(self, asset_ids: Iterator[str] | list[str] | set[str]) -> Iterator[None]:
        """Pin formal assets for the lifetime of a playback/read operation."""
        with self.pin_assets(asset_ids):
            yield

    def capture_token(
        self, state: dict[str, Any], *, reference_hashes: dict[str, str] | None = None
    ) -> CaptureToken:
        project = state.get("project", state)
        return CaptureToken(
            workspace_id=self.workspace_id or str(project.get("workspace_id", "")),
            project_id=str(project.get("project_id", "")),
            head_revision=int(
                project.get("head_revision", project.get("head_document_version", 0))
            ),
            baseline_revision=int(project.get("baseline_revision", 0)),
            timeline_revision=int(project.get("timeline_revision", 0)),
            checkpoint_partial_revision=int(
                project.get("checkpoint_partial_revision", 0)
            ),
            checkpoint_working_revision=int(
                project.get("checkpoint_working_revision", 0)
            ),
            draft_revision=int(project.get("draft_revision", 0)),
            input_revision=int(project.get("input_revision", 0)),
            reference_hashes=reference_hashes or {},
            root_asset_ids=tuple(
                sorted(
                    {
                        str(item.get("asset_id")) if isinstance(item, dict) else str(item)
                        for item in state.get("assets", project.get("asset_ids", []))
                        if (isinstance(item, dict) and item.get("asset_id")) or isinstance(item, str)
                    }
                )
            ),
            expected_save_revision=int(project.get("save_revision", 0)),
            created_at=_now(),
        )

    @staticmethod
    def is_token_stale(token: CaptureToken, state: dict[str, Any]) -> bool:
        project = state.get("project", state)
        fields = (
            ("head_revision", token.head_revision),
            ("baseline_revision", token.baseline_revision),
            ("timeline_revision", token.timeline_revision),
            ("checkpoint_partial_revision", token.checkpoint_partial_revision),
            ("checkpoint_working_revision", token.checkpoint_working_revision),
            ("draft_revision", token.draft_revision),
            ("input_revision", token.input_revision),
        )
        # A caller may provide a partial capture payload (for example while a
        # checkpoint is still being materialized). Missing counters are not
        # evidence of a new edit; only counters explicitly present in the
        # payload can invalidate the token.
        return any(
            name in project and int(project[name]) != expected
            for name, expected in fields
        ) or (
            "reference_hashes" in project
            and token.reference_hashes is not None
            and dict(project.get("reference_hashes") or {}) != dict(token.reference_hashes)
        )

    def _capture_live_session_state(self) -> dict[str, Any] | None:
        repository = self._edit_session_repository
        if repository is None or not hasattr(repository, "get_active_session"):
            return None
        with self._lock:
            active = repository.get_active_session()
            if active is None:
                return None
            head = (
                repository.get_snapshot(active.head_snapshot_id)
                if active.head_snapshot_id and hasattr(repository, "get_snapshot")
                else None
            )
            checkpoint = (
                repository.get_latest_checkpoint(active.document_id)
                if hasattr(repository, "get_latest_checkpoint")
                else None
            )
            return {
                "document_id": active.document_id,
                "head_snapshot_id": active.head_snapshot_id,
                "baseline_snapshot_id": active.baseline_snapshot_id,
                "timeline_manifest_id": head.timeline_manifest_id if head is not None else None,
                "checkpoint_id": checkpoint.checkpoint_id if checkpoint is not None else None,
                "document_version": head.document_version if head is not None else None,
            }

    def _resolve_save_target_path(
        self,
        payload: dict[str, Any],
        target: str | Path | None,
    ) -> Path:
        meta_path = self.workspace_path / "workspace.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        persisted_target = meta.get("target_path")
        resolved_persisted_target = (
            Path(persisted_target).resolve()
            if isinstance(persisted_target, str) and persisted_target
            else None
        )
        target_path = (
            Path(target).resolve()
            if target
            else (
                self.target_path
                or resolved_persisted_target
                or (
                    self.workspace_path
                    / f"{payload.get('project', {}).get('project_id', self.workspace_id)}.neo"
                )
            )
        )
        if target_path.suffix.lower() != ".neo":
            target_path = target_path.with_suffix(".neo")
        return target_path

    def save(
        self,
        payload: dict[str, Any],
        token: CaptureToken | None = None,
        *,
        target: str | Path | None = None,
        force_partial: bool = False,
        bind_target: bool = False,
        cancel_token: threading.Event | None = None,
    ) -> int:
        with self._file_operation_lock:
            return self._save_serialized(payload, token, target=target, force_partial=force_partial,
                                         bind_target=bind_target, cancel_token=cancel_token)

    def _save_serialized(
        self,
        payload: dict[str, Any],
        token: CaptureToken | None = None,
        *,
        target: str | Path | None = None,
        force_partial: bool = False,
        bind_target: bool = False,
        cancel_token: threading.Event | None = None,
    ) -> int:
        if (target is not None and not force_partial and self.target_path is not None
                and Path(target).resolve() != self.target_path.resolve()):
            raise ProjectTargetChangedError("Ordinary save target differs from the active project")
        is_save_as = target is not None and force_partial
        if not is_save_as and not self.current_capability.get("edit", False):
            raise ProjectReadOnlyError(
                "project is read-only degraded and cannot overwrite the original .neo file"
            )
        if is_save_as and not self.current_capability.get("edit", False) and self.target_path is not None and Path(target).resolve() == self.target_path.resolve():
            raise ProjectReadOnlyError("read-only archive must use a different target")
        if is_save_as and not self.current_capability.get("edit", False) and self.target_path is not None:
            return self._save_read_only_archive(Path(target), bind_target=bind_target)
        if cancel_token is not None and cancel_token.is_set():
            raise NeoWriteBusyError("save cancelled before capture")
        # Resolve the workspace before taking the cross-process lock.  The
        # service starts without an active workspace in the application
        # lifespan, and ``_workspace_write_lock`` necessarily needs a real
        # workspace path to create/open its lock file.
        self._prepare_save_workspace(payload, token)
        with self._lock:
            captured_live = self._capture_live_session_state()
            captured_dirty_epoch = self._dirty_mark_epoch
        # Register every captured asset before the writer releases the session
        # lock.  GC observes the pin count under the same workspace mutex and
        # therefore cannot delete an asset between closure capture and replace.
        asset_ids = {
            str(item["asset_id"])
            for item in payload.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        asset_ids.update(
            str(item["asset_id"])
            for item in payload.get("asset_refs", [])
            if isinstance(item, dict) and item.get("asset_id")
        )
        if token is not None:
            asset_ids.update(token.root_asset_ids)
        payload = self._augment_payload_from_edit_session(payload)
        self._validate_live_binding_projection(payload)
        asset_ids.update(
            str(item["asset_id"])
            for item in payload.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        )
        existing_blob_digests: set[str] | None = None
        existing_assets: dict[str, dict[str, Any]] | None = None
        if not force_partial:
            resolved_target = self._resolve_save_target_path(payload, target)
            if resolved_target.exists() and not resolved_target.is_symlink():
                existing_store = ProjectStore(resolved_target)
                existing_blob_digests = existing_store.list_existing_blob_digests()
                existing_assets = existing_store.list_existing_assets()
        with self.pin_assets(asset_ids):
            hydrated = self._hydrate_payload_assets(
                payload,
                existing_blob_digests=existing_blob_digests,
                existing_assets=existing_assets,
            )
            if cancel_token is not None and cancel_token.is_set():
                raise NeoWriteBusyError("save cancelled before write critical section")
            prev_ctx = getattr(self._save_capture_ctx, "value", None)
            self._save_capture_ctx.value = (
                captured_live,
                captured_dirty_epoch,
                cancel_token,
                bind_target,
            )
            try:
                return self._save_impl(
                    hydrated,
                    token,
                    target=target,
                    force_partial=force_partial,
                )
            finally:
                self._save_capture_ctx.value = prev_ctx

    def _save_read_only_archive(self, target: Path, *, bind_target: bool) -> int:
        """Archive the original container byte-for-byte, including unknown fields."""
        with self._lock, self._workspace_write_lock():
            source = self.target_path
            if source is None:
                raise ProjectReadOnlyError("read-only archive has no source container")
            target = target.resolve().with_suffix(".neo")
            if target == source.resolve() or target.is_symlink():
                raise ProjectReadOnlyError("read-only archive must use a different target")
            revision = ProjectStore(source).read_save_revision()
            partial = target.with_name(target.name + ".partial")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with partial.open("xb") as destination, source.open("rb") as original:
                    shutil.copyfileobj(original, destination)
                ProjectStore(partial).load_metadata()
                os.replace(partial, target)
            except FileExistsError as exc:
                raise NeoTargetBusyError("archive target is busy") from exc
            if bind_target:
                self.target_path = target
                meta_path = self.workspace_path / "workspace.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta.update(target_path=str(target), last_save_revision=revision,
                            model_resolution_status=self.current_model_resolution_status, dirty=False)
                self._write_install_file(meta_path, json.dumps(meta, sort_keys=True).encode("utf-8"))
                self._persist_last_project_pointer(self.workspace_id)
            self._record_recent_safely(target, last_action="save_as", save_revision=revision)
            return revision

    def _validate_live_binding_projection(self, payload: dict[str, Any]) -> None:
        """New content-identified sessions must never persist a partial identity.

        Old readable containers remain supported, including read-only archive copies.
        Validation uses the active repository configuration, not a client exact flag.
        """
        if not self.current_capability.get("edit", False) or self._edit_session_repository is None:
            return
        identity = payload.get("project", {}).get("model_identity", {})
        revision = str(identity.get("model_revision", ""))
        hashes = revision.split(":")
        if len(hashes) != 2 or not all(len(value) == 64 for value in hashes):
            return
        for raw in payload.get("snapshots", []):
            snapshot = self._to_document_snapshot(raw, str(payload["project"]["project_id"]))
            bindings = {item.voice_binding_id: item for item in snapshot.voice_bindings}
            for segment, projected in zip(snapshot.segments, raw.get("segments", [])):
                binding = bindings.get(effective_voice_binding_id(snapshot, segment))
                keys = ("model_id", "model_revision", "preset_id", "preset_revision")
                if binding is None or any(not isinstance(getattr(binding, key), str) or not getattr(binding, key).strip() for key in keys):
                    raise NeoClosureError("new session contains an incomplete model binding")
                projection = projected.get("binding_json", projected.get("binding", {}))
                if any(projection.get(key) != getattr(binding, key) for key in keys):
                    raise NeoClosureError("model binding projection differs from configuration")

    def _augment_payload_from_edit_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        repository = self._edit_session_repository
        if repository is None or not hasattr(repository, "get_active_session"):
            return payload
        active = repository.get_active_session()
        if active is None or not active.head_snapshot_id:
            return payload
        requested_project_id = str(payload.get("project", {}).get("project_id", ""))
        if requested_project_id and requested_project_id != active.document_id:
            return payload
        snapshot_ids: list[str] = []
        for snapshot_id in (active.head_snapshot_id, active.baseline_snapshot_id):
            if snapshot_id and snapshot_id not in snapshot_ids:
                snapshot_ids.append(snapshot_id)
        checkpoint = repository.get_latest_checkpoint(active.document_id)
        if checkpoint is not None:
            for snapshot_id in (checkpoint.head_snapshot_id, checkpoint.working_snapshot_id):
                if snapshot_id and snapshot_id not in snapshot_ids:
                    snapshot_ids.append(snapshot_id)
        snapshots: list[dict[str, Any]] = []
        assets_by_id = {
            str(item.get("asset_id")): dict(item)
            for item in payload.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        asset_refs = [dict(item) for item in payload.get("asset_refs", []) if isinstance(item, dict)]
        for snapshot_id in snapshot_ids:
            snapshot = repository.get_snapshot(snapshot_id)
            if snapshot is None:
                continue
            converted = self._snapshot_to_payload(snapshot)
            snapshots.append(converted)
            for asset in converted.pop("_assets", []):
                assets_by_id[str(asset["asset_id"])] = asset
            asset_refs.extend(converted.pop("_asset_refs", []))
        if not snapshots:
            return payload
        valid_snapshot_ids = {str(item["snapshot_id"]) for item in snapshots}
        valid_segment_ids = {
            str(segment["segment_id"])
            for item in snapshots
            for segment in item.get("segments", [])
        }
        valid_edge_ids = {
            str(edge["edge_id"])
            for item in snapshots
            for edge in item.get("edges", [])
        }
        asset_refs = [
            ref
            for ref in asset_refs
            if ref.get("owner_type") not in {"project", "snapshot", "segment", "edge"}
            or (
                ref.get("owner_type") == "project" and str(ref.get("owner_id")) == active.document_id
            )
            or (
                ref.get("owner_type") == "snapshot" and str(ref.get("owner_id")) in valid_snapshot_ids
            )
            or (
                ref.get("owner_type") == "segment" and str(ref.get("owner_id")) in valid_segment_ids
            )
            or (
                ref.get("owner_type") == "edge" and str(ref.get("owner_id")) in valid_edge_ids
            )
        ]
        project = dict(payload.get("project", {}))
        draft_payload = dict(project.get("draft_payload")) if isinstance(project.get("draft_payload"), dict) else {}
        if active.initialize_request is not None:
            if isinstance(active.initialize_request.raw_text, str) and active.initialize_request.raw_text:
                draft_payload["session_source_text"] = active.initialize_request.raw_text
            if isinstance(active.initialize_request.text_language, str) and active.initialize_request.text_language:
                draft_payload["session_text_language"] = active.initialize_request.text_language
        project.update(
            {
                "project_id": active.document_id,
                "head_snapshot_id": active.head_snapshot_id,
                "baseline_snapshot_id": active.baseline_snapshot_id,
                "draft_payload": draft_payload,
            }
        )
        identity, used_models, used_presets = self._collect_project_model_and_preset_identities(snapshots)
        if identity:
            if used_models:
                identity["used_models"] = used_models
            if used_presets:
                identity["used_presets"] = used_presets
            project["model_identity"] = identity
            project.pop("model_identity_json", None)
        if checkpoint is not None:
            project["checkpoint_partial_id"] = checkpoint.head_snapshot_id
            project["checkpoint_working_id"] = checkpoint.working_snapshot_id
            project["timeline_manifest_id"] = checkpoint.timeline_manifest_id
            cp_asset_id = f"checkpoint-{checkpoint.checkpoint_id}"
            cp_bytes = json.dumps(
                checkpoint.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            cp_digest = sha256_bytes(cp_bytes)
            assets_by_id[cp_asset_id] = {
                "asset_id": cp_asset_id,
                "kind": "checkpoint",
                "role": "checkpoint",
                "blob_sha256": cp_digest,
                "media_type": "application/json",
                "codec": "json",
                "byte_count": len(cp_bytes),
                "ready": 1,
                "metadata": {"format_version": 1, "checkpoint_id": checkpoint.checkpoint_id},
            }
            asset_refs.append(
                {
                    "owner_type": "project",
                    "owner_id": active.document_id,
                    "asset_id": cp_asset_id,
                    "purpose": "checkpoint",
                }
            )
            blobs_list = [dict(b) for b in payload.get("blobs", []) if isinstance(b, dict)]
            if not any(b.get("sha256") == cp_digest for b in blobs_list):
                blobs_list.append({"sha256": cp_digest, "byte_count": len(cp_bytes), "data": cp_bytes})
            payload = {**payload, "blobs": blobs_list}
        elif snapshots:
            project["timeline_manifest_id"] = snapshots[0].get("config", {}).get("timeline_manifest_id")
        augmented = dict(payload)
        augmented["project"] = project
        augmented["snapshots"] = snapshots
        augmented["assets"] = list(assets_by_id.values())
        unique_refs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for ref in asset_refs:
            key = (
                str(ref.get("owner_type", "")),
                str(ref.get("owner_id", "")),
                str(ref.get("asset_id", "")),
                str(ref.get("purpose", "")),
            )
            unique_refs[key] = ref
        augmented["asset_refs"] = list(unique_refs.values())
        augmented = self._augment_timeline_block_assets(augmented)
        return self._augment_reference_assets(
            augmented,
            session_id=active.document_id,
        )

    def _augment_timeline_block_assets(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Expand block assets referenced by timeline manifests into the capture closure.

        A timeline manifest stores ``block_asset_id`` values inside its JSON
        payload.  ProjectStore only validates explicit asset rows/refs, so
        these nested references must be promoted to first-class assets before
        hydration; otherwise an imported project has a playable manifest but
        no block audio/metadata on disk.
        """
        store = self._asset_store
        if store is None or not hasattr(store, "timeline_manifest_path"):
            return payload
        assets = [dict(item) for item in payload.get("assets", []) if isinstance(item, dict)]
        refs = [dict(item) for item in payload.get("asset_refs", []) if isinstance(item, dict)]
        known = {str(item.get("asset_id")) for item in assets if item.get("asset_id")}
        for timeline in list(assets):
            if str(timeline.get("kind", "")) != "timeline" and str(timeline.get("role", "")) != "timeline":
                continue
            timeline_id = str(timeline.get("asset_id", ""))
            if not timeline_id:
                continue
            try:
                manifest_path = store.timeline_manifest_path(timeline_id) / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (AttributeError, OSError, ValueError, json.JSONDecodeError):
                continue
            entries = manifest.get("block_entries", []) if isinstance(manifest, dict) else []
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("block_asset_id"):
                    continue
                block_id = str(entry["block_asset_id"])
                if block_id not in known:
                    assets.append({
                        "asset_id": block_id,
                        "kind": "formal",
                        "role": "block",
                        "media_type": "audio/wav",
                        "codec": "raw",
                        "byte_count": 0,
                        "ready": 0,
                        "metadata": {"format_version": 1},
                    })
                    known.add(block_id)
                snapshot_owner = next(
                    (
                        str(ref.get("owner_id"))
                        for ref in refs
                        if ref.get("asset_id") == timeline_id and ref.get("owner_type") == "snapshot"
                    ),
                    None,
                )
                project_id = str((payload.get("project") or {}).get("project_id") or "")
                if snapshot_owner:
                    refs.append(
                        {
                            "owner_type": "snapshot",
                            "owner_id": snapshot_owner,
                            "asset_id": block_id,
                            "purpose": "block",
                        }
                    )
                elif project_id:
                    refs.append(
                        {
                            "owner_type": "project",
                            "owner_id": project_id,
                            "asset_id": block_id,
                            "purpose": "block",
                        }
                    )
        deduped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for ref in refs:
            key = (str(ref.get("owner_type", "")), str(ref.get("owner_id", "")), str(ref.get("asset_id", "")), str(ref.get("purpose", "")))
            deduped[key] = ref
        return {**payload, "assets": assets, "asset_refs": list(deduped.values())}

    @staticmethod
    def _snapshot_to_payload(snapshot: DocumentSnapshot) -> dict[str, Any]:
        bindings = {binding.voice_binding_id: binding.model_dump(mode="json") for binding in snapshot.voice_bindings}
        assets: list[dict[str, Any]] = []
        refs: list[dict[str, Any]] = []
        segments: list[dict[str, Any]] = []
        for position, segment in enumerate(snapshot.segments):
            binding_id = effective_voice_binding_id(snapshot, segment)
            binding = dict(bindings.get(binding_id or "", {}))
            # Effective identity is a projection; retain the original inheritance.
            binding["voice_binding_id"] = segment.voice_binding_id
            binding["render_profile_id"] = segment.render_profile_id
            for key in ("model_id", "model_revision", "preset_id", "preset_revision"):
                binding.setdefault(key, None)
            asset_id = segment.render_asset_id
            if asset_id:
                assets.append({
                    "asset_id": asset_id,
                    "kind": "formal",
                    "role": "segment",
                    "media_type": "audio/wav",
                    "codec": "raw",
                    "byte_count": 0,
                    "ready": 0,
                    "metadata": {"format_version": 1},
                })
                refs.append({"owner_type": "segment", "owner_id": segment.segment_id, "asset_id": asset_id, "purpose": "formal"})
            segments.append({
                "segment_id": segment.segment_id,
                "position": position,
                "group_id": segment.group_id,
                "text": {
                    "order_key": segment.order_key,
                    "previous_segment_id": segment.previous_segment_id,
                    "next_segment_id": segment.next_segment_id,
                    "segment_kind": segment.segment_kind,
                    "text": segment.text,
                    "text_language": segment.text_language,
                    "detected_language": segment.detected_language,
                    "inference_exclusion_reason": segment.inference_exclusion_reason,
                },
                "binding": binding,
                "parameters": segment.inference_override,
                "status": {
                    "render_status": segment.render_status,
                    "render_version": segment.render_version,
                    "segment_revision": segment.segment_revision,
                    "risk_flags": segment.risk_flags,
                    "effective_duration_samples": segment.effective_duration_samples,
                    "assembled_audio_span": segment.assembled_audio_span,
                },
                "formal_asset_id": asset_id,
            })
        segments_by_id = {segment.segment_id: segment for segment in snapshot.segments}
        edges = []
        for position, edge in enumerate(snapshot.edges):
            edges.append({
                "edge_id": edge.edge_id,
                "position": position,
                "from_segment_id": edge.left_segment_id,
                "to_segment_id": edge.right_segment_id,
                "policy": {
                    "pause_duration_seconds": edge.pause_duration_seconds,
                    "boundary_strategy": edge.boundary_strategy,
                    "effective_boundary_strategy": edge.effective_boundary_strategy,
                    "boundary_strategy_locked": edge.boundary_strategy_locked,
                },
                "status": {"edge_status": edge.edge_status, "edge_version": edge.edge_version,
                           "pause_sample_count": edge.pause_sample_count, "boundary_sample_count": edge.boundary_sample_count},
            })
            left = segments_by_id.get(edge.left_segment_id)
            right = segments_by_id.get(edge.right_segment_id)
            if left is None or right is None or not left.render_asset_id or not right.render_asset_id:
                continue
            boundary_asset_id = build_boundary_asset_id(
                left_segment_id=edge.left_segment_id,
                left_render_version=left.render_version,
                right_segment_id=edge.right_segment_id,
                right_render_version=right.render_version,
                edge_version=edge.edge_version,
                boundary_strategy=edge.effective_boundary_strategy or edge.boundary_strategy,
            )
            assets.append({
                "asset_id": boundary_asset_id,
                "kind": "boundary",
                "role": "boundary",
                "media_type": "audio/wav",
                "codec": "raw",
                "byte_count": 0,
                "ready": 0,
                "metadata": {"format_version": 1},
            })
            refs.append({
                "owner_type": "edge",
                "owner_id": edge.edge_id,
                "asset_id": boundary_asset_id,
                "purpose": "boundary",
            })
        if snapshot.timeline_manifest_id:
            assets.append({
                "asset_id": snapshot.timeline_manifest_id,
                "kind": "timeline",
                "role": "timeline",
                "media_type": "application/json",
                "codec": "json",
                "byte_count": 0,
                "ready": 0,
                "metadata": {"format_version": 1},
            })
            refs.append({"owner_type": "snapshot", "owner_id": snapshot.snapshot_id, "asset_id": snapshot.timeline_manifest_id, "purpose": "timeline"})
        return {
            "snapshot_id": snapshot.snapshot_id,
            "kind": "working" if snapshot.snapshot_kind == "staging" else snapshot.snapshot_kind,
            "revision": snapshot.document_version,
            "created_at": snapshot.created_at.isoformat(),
            "config": {
                "default_render_profile_id": snapshot.default_render_profile_id,
                "default_voice_binding_id": snapshot.default_voice_binding_id,
                "timeline_manifest_id": snapshot.timeline_manifest_id,
                "composition_manifest_id": snapshot.composition_manifest_id,
                "playback_map_version": snapshot.playback_map_version,
                "block_ids": list(snapshot.block_ids),
                "groups": [group.model_dump(mode="json") for group in snapshot.groups],
                "render_profiles": [profile.model_dump(mode="json") for profile in snapshot.render_profiles],
                "voice_bindings": [binding.model_dump(mode="json") for binding in snapshot.voice_bindings],
            },
            "segments": segments,
            "edges": edges,
            "groups": [{**group.model_dump(mode="json"),
                        "position": position,
                        "binding": dict(bindings.get(group.voice_binding_id or snapshot.default_voice_binding_id or "", {})),
                        "parameters": {"render_profile_id": group.render_profile_id}}
                       for position, group in enumerate(snapshot.groups)],
            "_assets": assets,
            "_asset_refs": refs,
        }

    def _augment_reference_assets(
        self,
        payload: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Freeze session reference overrides into the portable asset closure.

        The live edit-session stores only a logical ``session_reference_asset_id``
        in render-profile overrides.  A project capture must copy the managed
        audio bytes and the text/language fingerprints into the v1 tables so a
        different workspace does not depend on the old absolute path.  Style
        conditioning is intentionally not inferred here; S4 has not defined a
        runtime reference contract yet.
        """
        assets = [dict(item) for item in payload.get("assets", []) if isinstance(item, dict)]
        blobs = [dict(item) for item in payload.get("blobs", []) if isinstance(item, dict)]
        references = [
            dict(item)
            for item in payload.get("references", payload.get("reference_entries", []))
            if isinstance(item, dict)
        ]
        asset_refs = [dict(item) for item in payload.get("asset_refs", []) if isinstance(item, dict)]
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in assets
            if item.get("asset_id")
        }
        blobs_by_digest = {
            str(item.get("sha256")): item
            for item in blobs
            if item.get("sha256")
        }
        references_by_id = {
            str(item.get("reference_id")): item
            for item in references
            if item.get("reference_id")
        }
        asset_ref_keys = {
            (
                str(item.get("owner_type", "")),
                str(item.get("owner_id", "")),
                str(item.get("asset_id", "")),
                str(item.get("purpose", "")),
            )
            for item in asset_refs
        }

        # A payload may be supplied directly by a non-UI caller.  In that case
        # only a session override with a managed ID is safe to materialize; an
        # arbitrary preset path remains an external dependency and is not
        # silently copied into a project file.
        candidates: list[tuple[str, dict[str, Any], int]] = []
        for snapshot in payload.get("snapshots", []):
            if not isinstance(snapshot, dict):
                continue
            config = snapshot.get("config_json", snapshot.get("config", {}))
            if not isinstance(config, dict):
                continue
            revision = int(snapshot.get("revision", snapshot.get("document_version", 0)) or 0)
            for profile in config.get("render_profiles", []):
                if not isinstance(profile, dict):
                    continue
                overrides = profile.get("reference_overrides_by_binding", {})
                if not isinstance(overrides, dict):
                    continue
                for binding_key, raw_override in overrides.items():
                    if not isinstance(raw_override, dict):
                        continue
                    reference_asset_id = raw_override.get("session_reference_asset_id")
                    if reference_asset_id:
                        candidates.append((str(binding_key), raw_override, revision))

        if not candidates:
            return self._augment_preset_reference_assets(
                payload,
                assets=assets,
                blobs=blobs,
                references=references,
                asset_refs=asset_refs,
                assets_by_id=assets_by_id,
                blobs_by_digest=blobs_by_digest,
                references_by_id=references_by_id,
                asset_ref_keys=asset_ref_keys,
                session_id=session_id,
            )

        for binding_key, override, revision in candidates:
            reference_asset_id = self._validate_logical_id(
                str(override["session_reference_asset_id"]),
                "session reference asset id",
            )
            reference_id = f"speaker-{reference_asset_id}"
            audio_asset_id = f"reference-audio-{reference_asset_id}"
            captured = self._read_session_reference_capture(
                session_id=session_id,
                reference_asset_id=reference_asset_id,
                override=override,
            )
            existing_asset = assets_by_id.get(audio_asset_id)
            if existing_asset is None:
                existing_asset = {
                    "asset_id": audio_asset_id,
                    "kind": "reference_audio",
                    "role": "speaker",
                    "media_type": captured["media_type"],
                    "codec": "raw",
                    "byte_count": captured["byte_count"],
                    "ready": int(captured["ready"]),
                    "metadata": captured["metadata"],
                }
                if captured["blob_sha256"]:
                    existing_asset["blob_sha256"] = captured["blob_sha256"]
                assets.append(existing_asset)
                assets_by_id[audio_asset_id] = existing_asset
            else:
                # The same managed reference can be bound to multiple profiles;
                # retain the one BLOB identity and merge only diagnostic binding
                # keys.  A changed file is rejected by _read_session_reference_capture.
                existing_asset.update(
                    {
                        "kind": "reference_audio",
                        "role": "speaker",
                        "media_type": captured["media_type"],
                        "codec": "raw",
                        "byte_count": captured["byte_count"],
                        "ready": int(captured["ready"]),
                    }
                )
                if captured["blob_sha256"]:
                    existing_asset["blob_sha256"] = captured["blob_sha256"]
                else:
                    existing_asset.pop("blob_sha256", None)
                existing_metadata = existing_asset.get("metadata", {})
                if not isinstance(existing_metadata, dict):
                    existing_metadata = {}
                existing_metadata = {**dict(existing_metadata), **captured["metadata"]}
                existing_keys = existing_metadata.get("binding_keys", [])
                if not isinstance(existing_keys, list):
                    existing_keys = []
                if binding_key not in existing_keys:
                    existing_keys.append(binding_key)
                existing_metadata["binding_keys"] = sorted({str(item) for item in existing_keys})
                existing_asset["metadata"] = existing_metadata

            if captured["blob_sha256"] and captured["data"] is not None:
                digest = str(captured["blob_sha256"])
                if digest not in blobs_by_digest:
                    blob = {
                        "sha256": digest,
                        "byte_count": len(captured["data"]),
                        "data": captured["data"],
                    }
                    blobs.append(blob)
                    blobs_by_digest[digest] = blob

            existing_reference = references_by_id.get(reference_id)
            if existing_reference is None:
                existing_reference = {
                    "reference_id": reference_id,
                    "role": "speaker",
                    "audio_asset_id": audio_asset_id,
                    "text_hash": captured["text_hash"],
                    "language": captured["language"],
                    "source": "session_override",
                    "revision": revision,
                    "status": captured["status"],
                    "metadata": {
                        **captured["metadata"],
                        "binding_keys": [binding_key],
                    },
                }
                references.append(existing_reference)
                references_by_id[reference_id] = existing_reference
            else:
                if (
                    existing_reference.get("text_hash") != captured["text_hash"]
                    or existing_reference.get("language", "") != captured["language"]
                ):
                    existing_reference["status"] = "invalid"
                metadata = existing_reference.get("metadata", {})
                if not isinstance(metadata, dict):
                    metadata = {}
                keys = metadata.get("binding_keys", [])
                if not isinstance(keys, list):
                    keys = []
                if binding_key not in keys:
                    keys.append(binding_key)
                metadata["binding_keys"] = sorted({str(item) for item in keys})
                existing_reference["metadata"] = metadata

            ref_key = ("reference", reference_id, audio_asset_id, "audio")
            if ref_key not in asset_ref_keys:
                asset_refs.append(
                    {
                        "owner_type": "reference",
                        "owner_id": reference_id,
                        "asset_id": audio_asset_id,
                        "purpose": "audio",
                    }
                )
                asset_ref_keys.add(ref_key)

        augmented = dict(payload)
        augmented["assets"] = assets
        augmented["blobs"] = blobs
        augmented["references"] = references
        augmented["asset_refs"] = asset_refs
        return self._augment_preset_reference_assets(
            augmented,
            assets=assets,
            blobs=blobs,
            references=references,
            asset_refs=asset_refs,
            assets_by_id=assets_by_id,
            blobs_by_digest=blobs_by_digest,
            references_by_id=references_by_id,
            asset_ref_keys=asset_ref_keys,
            session_id=session_id,
        )

    def _collect_referenced_bindings(self, snapshots: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
        collected: list[tuple[dict[str, Any], int]] = []
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            config = snapshot.get("config_json", snapshot.get("config", {}))
            if not isinstance(config, dict):
                continue
            revision = int(snapshot.get("revision", snapshot.get("document_version", 0)) or 0)
            bindings_by_id = {
                str(b.get("voice_binding_id")): b
                for b in config.get("voice_bindings", [])
                if isinstance(b, dict) and b.get("voice_binding_id")
            }
            groups_by_id = {
                str(g.get("group_id")): g
                for g in config.get("groups", [])
                if isinstance(g, dict) and g.get("group_id")
            }
            referenced_ids: list[str] = []
            default_id = config.get("default_voice_binding_id")
            if default_id:
                referenced_ids.append(str(default_id))
            for group in groups_by_id.values():
                gid_binding = group.get("voice_binding_id")
                if gid_binding:
                    referenced_ids.append(str(gid_binding))
            for segment in snapshot.get("segments", []):
                if not isinstance(segment, dict):
                    continue
                seg_binding = segment.get("voice_binding_id")
                if not seg_binding:
                    binding_proj = segment.get("binding_json", segment.get("binding", {}))
                    if isinstance(binding_proj, dict):
                        seg_binding = binding_proj.get("voice_binding_id")
                if not seg_binding and segment.get("group_id") in groups_by_id:
                    seg_binding = groups_by_id[segment["group_id"]].get("voice_binding_id")
                if not seg_binding:
                    seg_binding = default_id
                if seg_binding:
                    referenced_ids.append(str(seg_binding))
            seen_ids: set[str] = set()
            for bid in referenced_ids:
                if bid in seen_ids:
                    continue
                seen_ids.add(bid)
                binding = bindings_by_id.get(bid)
                if binding is not None:
                    collected.append((binding, revision))
        return collected

    def _lookup_preset_metadata_snapshot(
        self,
        *,
        model_id: str,
        model_revision: str,
        preset_id: str,
        preset_revision: str,
    ) -> tuple[str, str | None]:
        if self._model_catalog is not None and model_id and model_id != "gpt-sovits-v2":
            try:
                _, preset = self._model_catalog.resolve(
                    model_id=model_id,
                    model_revision=model_revision,
                    preset_id=preset_id,
                    preset_revision=preset_revision,
                )
                return str(getattr(preset, "name", "default") or "default"), getattr(preset, "emotion_label", None)
            except (LookupError, ValueError):
                pass
        store = self._asset_store
        if store is not None and hasattr(store, "assets_root") and preset_revision:
            frozen = load_workspace_preset_snapshot(Path(store.assets_root), preset_revision)
            if frozen is not None:
                return frozen.preset_name_snapshot, frozen.emotion_label_snapshot
        return "default", None

    def _collect_project_model_and_preset_identities(
        self,
        snapshots: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        if not snapshots:
            return {}, [], []
        head_config = snapshots[0].get("config_json", snapshots[0].get("config", {}))
        if not isinstance(head_config, dict):
            return {}, [], []
        default_binding = next(
            (
                b
                for b in head_config.get("voice_bindings", [])
                if isinstance(b, dict) and b.get("voice_binding_id") == head_config.get("default_voice_binding_id")
            ),
            None,
        )
        identity: dict[str, Any] = {}
        if default_binding and default_binding.get("model_revision") and default_binding.get("preset_revision"):
            identity = {
                key: default_binding.get(key)
                for key in ("model_id", "model_revision", "preset_id", "preset_revision")
            }
            hashes = str(identity["model_revision"]).split(":")
            if len(hashes) == 2 and all(len(h) == 64 for h in hashes):
                identity.update(gpt_content_sha256=hashes[0], sovits_content_sha256=hashes[1])

        used_models_map: dict[tuple[str, str], dict[str, Any]] = {}
        used_presets_map: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for binding, _ in self._collect_referenced_bindings(snapshots):
            model_id = str(binding.get("model_id") or binding.get("model_key") or "").strip()
            model_rev = str(binding.get("model_revision") or "").strip()
            preset_id = str(binding.get("preset_id") or "").strip()
            preset_rev = str(binding.get("preset_revision") or "").strip()
            if not model_id or model_id == "gpt-sovits-v2" or not model_rev:
                continue
            hashes = model_rev.split(":")
            gpt_sha = hashes[0] if len(hashes) == 2 and all(len(h) == 64 for h in hashes) else ""
            sovits_sha = hashes[1] if len(hashes) == 2 and all(len(h) == 64 for h in hashes) else ""
            used_models_map.setdefault(
                (model_id, model_rev),
                {
                    "model_id": model_id,
                    "model_revision": model_rev,
                    "gpt_content_sha256": gpt_sha,
                    "sovits_content_sha256": sovits_sha,
                },
            )
            if preset_id and preset_rev:
                key = (model_id, model_rev, preset_id, preset_rev)
                if key not in used_presets_map:
                    name_snap, emotion_snap = self._lookup_preset_metadata_snapshot(
                        model_id=model_id,
                        model_revision=model_rev,
                        preset_id=preset_id,
                        preset_revision=preset_rev,
                    )
                    used_presets_map[key] = {
                        "model_id": model_id,
                        "model_revision": model_rev,
                        "preset_id": preset_id,
                        "preset_revision": preset_rev,
                        "reference_id": f"preset-speaker-{preset_rev[:16]}",
                        "preset_name_snapshot": name_snap,
                        "emotion_label_snapshot": emotion_snap,
                    }
        return identity, list(used_models_map.values()), list(used_presets_map.values())

    def _read_preset_snapshot_capture(
        self,
        *,
        model_id: str,
        model_revision: str,
        preset_id: str,
        preset_revision: str,
    ) -> dict[str, Any] | None:
        if self._model_catalog is not None:
            try:
                _, preset = self._model_catalog.resolve(
                    model_id=model_id,
                    model_revision=model_revision,
                    preset_id=preset_id,
                    preset_revision=preset_revision,
                )
                raw_audio = getattr(preset, "speaker_reference_audio_path", None)
                if not raw_audio:
                    return None
                audio_path = Path(raw_audio)
                if audio_path.is_file() and not audio_path.is_symlink():
                    audio_bytes = audio_path.read_bytes()
                    probed = self._probe_audio_metadata(audio_bytes, audio_path) or {}
                    suffix = audio_path.suffix.lower() or ".wav"
                    preset_source = getattr(preset, "source", "managed")
                    return {
                        "audio_bytes": audio_bytes,
                        "audio_sha256": sha256_bytes(audio_bytes),
                        "audio_suffix": suffix,
                        "media_type": probed.get("media_type") or f"audio/{suffix.lstrip('.') or 'wav'}",
                        "codec": probed.get("codec") or "raw",
                        "duration_ms": probed.get("duration_ms") or getattr(preset, "speaker_audio_duration_ms", None),
                        "sample_rate": probed.get("sample_rate") or getattr(preset, "speaker_audio_sample_rate", None),
                        "channels": probed.get("channels") or getattr(preset, "speaker_audio_channels", None),
                        "reference_text": str(preset.speaker_reference_text),
                        "reference_language": str(preset.speaker_reference_language),
                        "preset_name_snapshot": str(getattr(preset, "name", "default") or "default"),
                        "emotion_label_snapshot": getattr(preset, "emotion_label", None),
                        "source": f"preset_{preset_source}",
                    }
            except (LookupError, ValueError, OSError):
                pass
        store = self._asset_store
        if store is not None and hasattr(store, "assets_root"):
            frozen = load_workspace_preset_snapshot(Path(store.assets_root), preset_revision)
            if frozen is not None:
                audio_path = Path(frozen.audio_path)
                if audio_path.is_file() and not audio_path.is_symlink():
                    audio_bytes = audio_path.read_bytes()
                    probed = self._probe_audio_metadata(audio_bytes, audio_path) or {}
                    return {
                        "audio_bytes": audio_bytes,
                        "audio_sha256": sha256_bytes(audio_bytes),
                        "audio_suffix": frozen.audio_suffix,
                        "media_type": probed.get("media_type") or f"audio/{frozen.audio_suffix.lstrip('.') or 'wav'}",
                        "codec": probed.get("codec") or "raw",
                        "duration_ms": probed.get("duration_ms"),
                        "sample_rate": probed.get("sample_rate"),
                        "channels": probed.get("channels"),
                        "reference_text": frozen.reference_text,
                        "reference_language": frozen.reference_language,
                        "preset_name_snapshot": frozen.preset_name_snapshot,
                        "emotion_label_snapshot": frozen.emotion_label_snapshot,
                        "source": frozen.source,
                    }
        return None

    def _augment_preset_reference_assets(
        self,
        payload: dict[str, Any],
        *,
        assets: list[dict[str, Any]],
        blobs: list[dict[str, Any]],
        references: list[dict[str, Any]],
        asset_refs: list[dict[str, Any]],
        assets_by_id: dict[str, dict[str, Any]],
        blobs_by_digest: dict[str, dict[str, Any]],
        references_by_id: dict[str, dict[str, Any]],
        asset_ref_keys: set[tuple[str, str, str, str]],
        session_id: str | None,
    ) -> dict[str, Any]:
        project_id = str(payload.get("project", {}).get("project_id") or session_id or "")
        seen_tuples: dict[tuple[str, str, str, str], int] = {}
        for binding, revision in self._collect_referenced_bindings(payload.get("snapshots", [])):
            model_id = str(binding.get("model_id") or binding.get("model_key") or "").strip()
            model_rev = str(binding.get("model_revision") or "").strip()
            preset_id = str(binding.get("preset_id") or "").strip()
            preset_rev = str(binding.get("preset_revision") or "").strip()
            if not model_id or model_id == "gpt-sovits-v2" or not model_rev or not preset_id or not preset_rev:
                continue
            key = (model_id, model_rev, preset_id, preset_rev)
            seen_tuples[key] = max(seen_tuples.get(key, 0), revision)

        for (model_id, model_rev, preset_id, preset_rev), revision in seen_tuples.items():
            captured = self._read_preset_snapshot_capture(
                model_id=model_id,
                model_revision=model_rev,
                preset_id=preset_id,
                preset_revision=preset_rev,
            )
            if captured is None:
                continue
            audio_sha = captured["audio_sha256"]
            audio_bytes = captured["audio_bytes"]
            ref_text = captured["reference_text"]
            ref_lang = captured["reference_language"]
            text_bytes = ref_text.encode("utf-8")
            text_sha = sha256_bytes(text_bytes)

            audio_asset_id = f"preset-ref-audio-{audio_sha[:16]}"
            text_asset_id = f"preset-ref-text-{text_sha[:16]}"
            reference_id = f"preset-speaker-{preset_rev[:16]}"

            if audio_sha not in blobs_by_digest:
                blob = {"sha256": audio_sha, "byte_count": len(audio_bytes), "data": audio_bytes}
                blobs.append(blob)
                blobs_by_digest[audio_sha] = blob
            if text_sha not in blobs_by_digest:
                text_blob = {"sha256": text_sha, "byte_count": len(text_bytes), "data": text_bytes}
                blobs.append(text_blob)
                blobs_by_digest[text_sha] = text_blob

            if audio_asset_id not in assets_by_id:
                audio_asset = {
                    "asset_id": audio_asset_id,
                    "kind": "reference_audio",
                    "role": "speaker",
                    "blob_sha256": audio_sha,
                    "media_type": captured["media_type"],
                    "codec": captured["codec"],
                    "byte_count": len(audio_bytes),
                    "duration_ms": captured["duration_ms"],
                    "sample_rate": captured["sample_rate"],
                    "channels": captured["channels"],
                    "ready": 1,
                    "metadata": {
                        "preset_audio_sha256": audio_sha,
                        "audio_suffix": captured["audio_suffix"],
                        "reference_text": ref_text,
                        "reference_text_fingerprint": text_sha,
                        "reference_language": ref_lang,
                    },
                }
                assets.append(audio_asset)
                assets_by_id[audio_asset_id] = audio_asset

            if text_asset_id not in assets_by_id:
                text_asset = {
                    "asset_id": text_asset_id,
                    "kind": "reference_text",
                    "role": "speaker",
                    "blob_sha256": text_sha,
                    "media_type": "text/plain; charset=utf-8",
                    "codec": "utf-8",
                    "byte_count": len(text_bytes),
                    "ready": 1,
                    "metadata": {
                        "reference_text": ref_text,
                        "text_hash": text_sha,
                        "language": ref_lang,
                    },
                }
                assets.append(text_asset)
                assets_by_id[text_asset_id] = text_asset

            if reference_id not in references_by_id:
                ref_entry = {
                    "reference_id": reference_id,
                    "role": "speaker",
                    "audio_asset_id": audio_asset_id,
                    "text_hash": text_sha,
                    "language": ref_lang,
                    "source": captured["source"],
                    "revision": revision,
                    "status": "present",
                    "metadata": {
                        "model_id": model_id,
                        "model_revision": model_rev,
                        "preset_id": preset_id,
                        "preset_revision": preset_rev,
                        "preset_name_snapshot": captured["preset_name_snapshot"],
                        "emotion_label_snapshot": captured["emotion_label_snapshot"],
                        "text_asset_id": text_asset_id,
                        "reference_text": ref_text,
                        "audio_suffix": captured["audio_suffix"],
                    },
                }
                references.append(ref_entry)
                references_by_id[reference_id] = ref_entry

            for owner_type, owner_id, asset_id, purpose in (
                ("reference", reference_id, audio_asset_id, "audio"),
                ("reference", reference_id, text_asset_id, "reference_text"),
                ("project", project_id, audio_asset_id, "preset_speaker_reference"),
                ("project", project_id, text_asset_id, "preset_speaker_reference_text"),
            ):
                if not owner_id:
                    continue
                ref_key = (owner_type, owner_id, asset_id, purpose)
                if ref_key not in asset_ref_keys:
                    asset_refs.append(
                        {
                            "owner_type": owner_type,
                            "owner_id": owner_id,
                            "asset_id": asset_id,
                            "purpose": purpose,
                        }
                    )
                    asset_ref_keys.add(ref_key)

        augmented = dict(payload)
        augmented["assets"] = assets
        augmented["blobs"] = blobs
        augmented["references"] = references
        augmented["asset_refs"] = asset_refs
        return self._with_reference_hashes(augmented, references)

    def _with_reference_hashes(
        self,
        payload: dict[str, Any],
        references: list[dict[str, Any]],
    ) -> dict[str, Any]:
        hashes: dict[str, str] = {}
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in payload.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        for reference in references:
            if not isinstance(reference, dict):
                continue
            metadata = reference.get("metadata", reference.get("metadata_json", {}))
            metadata = metadata if isinstance(metadata, dict) else {}
            binding_keys = metadata.get("binding_keys", [])
            if not isinstance(binding_keys, list):
                binding_keys = []
            asset = assets_by_id.get(str(reference.get("audio_asset_id")), {})
            asset_metadata = asset.get("metadata", asset.get("metadata_json", {})) if isinstance(asset, dict) else {}
            asset_metadata = asset_metadata if isinstance(asset_metadata, dict) else {}
            audio_hash = str(
                asset_metadata.get("reference_audio_fingerprint")
                or asset.get("blob_sha256", "")
                or ""
            )
            text_hash = str(reference.get("text_hash") or "")
            language = str(reference.get("language") or "")
            value = "|".join((audio_hash, text_hash, language))
            for binding_key in binding_keys:
                hashes[str(binding_key)] = value
        if not hashes:
            return payload
        augmented = dict(payload)
        project = dict(payload.get("project", {}))
        project["reference_hashes"] = hashes
        augmented["project"] = project
        return augmented

    def _read_session_reference_capture(
        self,
        *,
        session_id: str | None,
        reference_asset_id: str,
        override: dict[str, Any],
    ) -> dict[str, Any]:
        """Read and verify one managed reference without leaking its path."""
        fallback_text = str(override.get("reference_text") or "")
        fallback_language = str(override.get("reference_language") or "")
        fallback_text_hash = str(override.get("reference_text_fingerprint") or "") or None
        metadata: dict[str, Any] = {
            "reference_asset_id": reference_asset_id,
            "session_id": session_id,
            "reference_identity": override.get("reference_identity"),
            "reference_text": fallback_text,
            "reference_language": fallback_language,
            "reference_text_fingerprint": fallback_text_hash,
            "reference_audio_fingerprint": override.get("reference_audio_fingerprint"),
            "binding_keys": [],
        }
        asset: SessionReferenceAsset | None = None
        if self._session_reference_asset_service is not None and session_id:
            try:
                asset = self._session_reference_asset_service.get_asset(
                    session_id=session_id,
                    reference_asset_id=reference_asset_id,
                )
            except (AssetNotFoundError, ValueError, OSError):
                asset = None

        audio_path: Path | None = None
        if asset is not None:
            metadata.update(
                {
                    "reference_identity": f"{asset.session_id}:{asset.reference_asset_id}",
                    "reference_text": asset.reference_text,
                    "reference_language": asset.reference_language,
                    "reference_text_fingerprint": asset.reference_text_fingerprint,
                    "reference_audio_fingerprint": asset.audio_fingerprint,
                    "audio_suffix": Path(asset.audio_path).suffix.lower() or ".wav",
                    "created_at": asset.created_at.isoformat(),
                }
            )
            audio_path = self._safe_reference_audio_path(asset)
            if audio_path is not None and audio_path.is_file():
                data = audio_path.read_bytes()
                actual_digest = sha256_bytes(data)
                if asset.audio_fingerprint and asset.audio_fingerprint != actual_digest:
                    raise NeoHashMismatchError(reference_asset_id)
        else:
            # A missing session asset is recoverable metadata.  Keep a pending
            # reference row so opening the project can report the missing input
            # instead of dropping the binding or fabricating audio bytes.
            data = None

        if asset is None or audio_path is None or data is None:
            return {
                "ready": False,
                "data": None,
                "blob_sha256": None,
                "byte_count": 0,
                "media_type": "audio/wav",
                "text_hash": fallback_text_hash,
                "language": fallback_language,
                "status": "missing",
                "metadata": metadata,
            }

        text_hash = asset.reference_text_fingerprint or fallback_text_hash
        language = asset.reference_language or fallback_language
        status = "present" if text_hash and language.strip() else "invalid"
        metadata["audio_byte_count"] = len(data)
        return {
            "ready": True,
            "data": data,
            "blob_sha256": sha256_bytes(data),
            "byte_count": len(data),
            "media_type": self._reference_media_type(metadata.get("audio_suffix", ".wav")),
            "text_hash": text_hash,
            "language": language,
            "status": status,
            "metadata": metadata,
        }

    def _safe_reference_audio_path(self, asset: SessionReferenceAsset) -> Path | None:
        raw_path = Path(asset.audio_path)
        if not raw_path.is_absolute() or not hasattr(self._asset_store, "assets_root"):
            return None
        allowed_root = (
            Path(self._asset_store.assets_root)
            / "references"
            / self._validate_logical_id(asset.session_id, "session id")
            / self._validate_logical_id(asset.reference_asset_id, "reference asset id")
        ).resolve()
        if raw_path.is_symlink():
            return None
        resolved = raw_path.resolve()
        if allowed_root not in resolved.parents or resolved == allowed_root or resolved.is_symlink():
            return None
        return resolved

    @staticmethod
    def _reference_media_type(suffix: str) -> str:
        return {
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
            ".flac": "audio/flac",
        }.get(str(suffix).lower(), "application/octet-stream")

    @staticmethod
    def _probe_audio_metadata(data: bytes, path: Path) -> dict[str, Any]:
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            try:
                with wave.open(io.BytesIO(data), "rb") as wav_file:
                    channels = int(wav_file.getnchannels())
                    sample_rate = int(wav_file.getframerate())
                    sampwidth = int(wav_file.getsampwidth())
                    nframes = int(wav_file.getnframes())
                    duration_ms = round(nframes * 1000 / sample_rate) if sample_rate > 0 else None
                    return {
                        "media_type": "audio/wav",
                        "codec": f"pcm_s{sampwidth * 8}le" if sampwidth > 0 else "raw",
                        "sample_rate": sample_rate if sample_rate > 0 else None,
                        "channels": channels if channels > 0 else None,
                        "duration_ms": duration_ms,
                    }
            except (wave.Error, EOFError):
                pass
        if data[:4] == b"fLaC":
            return {"media_type": "audio/flac", "codec": "flac"}
        if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
            return {"media_type": "audio/mpeg", "codec": "mp3"}
        if path.suffix.lower() == ".json":
            return {"media_type": "application/json", "codec": "json"}
        return {}

    @staticmethod
    def _is_stub_asset_metadata(metadata: Any) -> bool:
        """判断资产元数据是否仅为占位结构（空值或只含 format_version）。"""
        return (
            not isinstance(metadata, dict)
            or not metadata
            or set(metadata.keys()).issubset({"format_version"})
        )

    @classmethod
    def _resolve_hydrated_asset_metadata(
        cls,
        asset: dict[str, Any],
        path: Path,
        *,
        prior: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """合并磁盘 metadata.json、既有 .neo 元数据与请求元数据，避免增量保存被占位元数据覆盖。"""
        existing_meta = asset.get("metadata", asset.get("metadata_json", {}))
        existing_meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
        prior_raw = prior.get("metadata_json") if isinstance(prior, dict) else None
        prior_meta = dict(prior_raw) if isinstance(prior_raw, dict) else {}

        disk_meta: dict[str, Any] | None = None
        metadata_path = path.parent / "metadata.json"
        if metadata_path.is_file() and not metadata_path.is_symlink():
            try:
                decoded = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(decoded, dict):
                    disk_meta = decoded
            except (OSError, json.JSONDecodeError):
                disk_meta = None

        if str(asset.get("kind", "")) == "reference_audio":
            if isinstance(disk_meta, dict):
                merged = dict(disk_meta)
            elif not cls._is_stub_asset_metadata(prior_meta):
                merged = dict(prior_meta)
            else:
                merged = dict(existing_meta)
            for key in (
                "reference_text",
                "reference_language",
                "reference_text_fingerprint",
                "binding_key",
                "reference_identity",
            ):
                if not merged.get(key):
                    if existing_meta.get(key):
                        merged[key] = existing_meta[key]
                    elif prior_meta.get(key):
                        merged[key] = prior_meta[key]
            return merged or None

        # 增量保存时调用方常附带 {"format_version": 1} 占位；优先用磁盘真实 metadata.json（可自愈旧档）或既有 .neo 元数据
        if isinstance(disk_meta, dict) and not cls._is_stub_asset_metadata(disk_meta):
            return dict(disk_meta)
        if not cls._is_stub_asset_metadata(prior_meta):
            return dict(prior_meta)
        if not cls._is_stub_asset_metadata(existing_meta):
            return dict(existing_meta)
        if isinstance(disk_meta, dict) and disk_meta:
            return dict(disk_meta)
        if existing_meta:
            return dict(existing_meta)
        if prior_meta:
            return dict(prior_meta)
        return None

    def _hydrate_payload_assets(
        self,
        payload: dict[str, Any],
        *,
        existing_blob_digests: set[str] | None = None,
        existing_assets: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Attach bytes for existing formal assets captured by logical ID.

        The browser capture intentionally carries only stable asset IDs.  When
        the workspace has a materialized formal asset, the backend is the only
        layer allowed to read it and convert it into the `.neo` BLOB closure.
        Missing pending assets remain ``ready=0``; an already-ready asset with
        no readable material is rejected instead of silently dropping audio.
        """
        if self._asset_store is None or not payload.get("assets"):
            return payload
        assets = [dict(asset) for asset in payload.get("assets", [])]
        blobs = [dict(blob) for blob in payload.get("blobs", [])]
        blob_by_digest = {str(blob.get("sha256")): blob for blob in blobs if blob.get("sha256")}
        known_existing_digests = existing_blob_digests or set()
        known_existing_assets = existing_assets or {}
        for asset in assets:
            asset_id = str(asset.get("asset_id", ""))
            if not asset_id:
                continue
            prior = known_existing_assets.get(asset_id)
            current_digest = asset.get("blob_sha256")
            if current_digest and (
                current_digest in blob_by_digest
                or (current_digest in known_existing_digests and int(asset.get("ready", 0)))
            ):
                prior_meta = prior.get("metadata_json") if isinstance(prior, dict) else None
                if (
                    self._is_stub_asset_metadata(asset.get("metadata", asset.get("metadata_json")))
                    and isinstance(prior_meta, dict)
                    and not self._is_stub_asset_metadata(prior_meta)
                ):
                    asset["metadata"] = dict(prior_meta)
                    asset.pop("metadata_json", None)
                continue
            path = self._asset_material_path(asset)
            if path is None:
                if int(asset.get("ready", 0)):
                    raise NeoClosureError(f"ready asset {asset_id} is not materialized")
                continue
            if (
                prior is not None
                and int(prior.get("ready", 0)) == 1
                and prior.get("blob_sha256") in known_existing_digests
                and int(prior.get("byte_count", -1)) == path.stat().st_size
            ):
                for field in (
                    "blob_sha256",
                    "byte_count",
                    "media_type",
                    "codec",
                    "duration_ms",
                    "sample_rate",
                    "channels",
                    "ready",
                ):
                    asset[field] = prior[field]
                resolved_metadata = self._resolve_hydrated_asset_metadata(asset, path, prior=prior)
                if resolved_metadata is not None:
                    asset["metadata"] = resolved_metadata
                    asset.pop("metadata_json", None)
                continue
            data = path.read_bytes()
            digest = sha256_bytes(data)
            asset["blob_sha256"] = digest
            asset["byte_count"] = len(data)
            asset["ready"] = 1
            if path.name.endswith(".json"):
                asset["media_type"] = "application/json"
                asset["codec"] = "json"
            else:
                probed = self._probe_audio_metadata(data, path)
                if probed:
                    for key, value in probed.items():
                        if value is not None:
                            asset[key] = value
                else:
                    if not asset.get("media_type") or asset.get("media_type") == "application/octet-stream":
                        asset["media_type"] = "audio/wav"
                    if not asset.get("codec"):
                        asset["codec"] = "raw"
            resolved_metadata = self._resolve_hydrated_asset_metadata(asset, path, prior=prior)
            if resolved_metadata is not None:
                asset["metadata"] = resolved_metadata
                asset.pop("metadata_json", None)
            if digest not in blob_by_digest and digest not in known_existing_digests:
                blob = {"sha256": digest, "byte_count": len(data), "data": data}
                blobs.append(blob)
                blob_by_digest[digest] = blob
        hydrated = dict(payload)
        hydrated["assets"] = assets
        hydrated["blobs"] = blobs
        references = [
            dict(item)
            for item in payload.get("references", payload.get("reference_entries", []))
            if isinstance(item, dict)
        ]
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in assets
            if isinstance(item, dict) and item.get("asset_id")
        }
        for reference in references:
            if not isinstance(reference, dict):
                continue
            asset = assets_by_id.get(str(reference.get("audio_asset_id", "")))
            if asset is None or str(asset.get("kind", "")) != "reference_audio":
                continue
            ref_meta = reference.get("metadata", reference.get("metadata_json", {}))
            if not isinstance(ref_meta, dict):
                ref_meta = {}
            asset_meta = asset.get("metadata", {})
            if not isinstance(asset_meta, dict):
                asset_meta = {}
            text_value = str(ref_meta.get("reference_text") or asset_meta.get("reference_text") or "")
            text_hash = str(
                ref_meta.get("reference_text_fingerprint")
                or reference.get("text_hash")
                or asset_meta.get("reference_text_fingerprint")
                or (fingerprint_text(text_value) if text_value else "")
            ) or None
            language = str(reference.get("language") or asset_meta.get("reference_language") or "")
            reference["text_hash"] = text_hash
            reference["language"] = language
            reference["status"] = "present" if int(asset.get("ready", 0)) and text_hash and language.strip() else (
                "missing" if not int(asset.get("ready", 0)) else "invalid"
            )
        hydrated["references"] = references
        hydrated = self._with_reference_hashes(hydrated, references)
        return hydrated

    def _asset_material_path(self, asset: dict[str, Any]) -> Path | None:
        store = self._asset_store
        if store is None:
            return None
        asset_id = str(asset.get("asset_id", ""))
        kind = str(asset.get("kind", ""))
        role = str(asset.get("role", ""))
        try:
            if kind == "reference_audio":
                return self._reference_payload_material_path(asset)
            if kind == "timeline" or role == "timeline":
                root = store.timeline_manifest_path(asset_id)
            elif kind == "boundary" or role == "boundary":
                root = store.boundary_asset_path(asset_id)
            elif role == "block":
                root = store.block_asset_path(asset_id)
            elif role == "composition":
                root = store.composition_asset_path(asset_id)
            elif kind == "formal" or role == "segment":
                root = store.segment_asset_path(asset_id)
            else:
                return None
        except (AttributeError, ValueError):
            return None
        for filename in ("audio.wav", "manifest.json", "metadata.json"):
            candidate = root / filename
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        return None

    def _reference_payload_material_path(self, asset: dict[str, Any]) -> Path | None:
        metadata = asset.get("metadata", asset.get("metadata_json", {}))
        if not isinstance(metadata, dict) or self._asset_store is None:
            return None
        raw_path = metadata.get("audio_path")
        session_id = metadata.get("session_id")
        reference_asset_id = metadata.get("reference_asset_id")
        if not session_id or not reference_asset_id or not hasattr(self._asset_store, "assets_root"):
            return None
        try:
            allowed_root = (
                Path(self._asset_store.assets_root)
                / "references"
                / self._validate_logical_id(str(session_id), "session id")
                / self._validate_logical_id(str(reference_asset_id), "reference asset id")
            ).resolve()
        except ValueError:
            return None
        if isinstance(raw_path, str) and raw_path:
            candidate = Path(raw_path)
            if candidate.is_absolute() and not candidate.is_symlink():
                resolved = candidate.resolve()
                if allowed_root in resolved.parents and resolved.is_file():
                    return resolved
        if not allowed_root.is_dir() or allowed_root.is_symlink():
            return None
        for candidate in sorted(allowed_root.glob("audio.*")):
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        return None

    @contextmanager
    def _workspace_write_lock(self) -> Iterator[None]:
        """Take a bounded, cross-process writer lock for this workspace.

        The in-process ``RLock`` protects one service instance only.  The
        sibling lock file extends the same invariant to another backend
        process without serializing readers or relying on SQLite's longer
        busy timeout.  The file is intentionally retained after release so a
        crash cannot leave a stale path that looks like an active lock; the OS
        releases the byte-range lock with the descriptor.
        """
        lock_path = self.workspace_path / ".project-write.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError) as exc:
                raise NeoWriteBusyError("workspace writer lock is busy") from exc
            try:
                yield
            finally:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except (OSError, IOError):
                    # The OS closes the descriptor immediately afterwards and
                    # releases the lock even if explicit unlock is unavailable.
                    pass

    @staticmethod
    def _sanitize_payload_for_storage(payload: dict[str, Any]) -> dict[str, Any]:
        """Strip host-local absolute paths from snapshots, assets, and references before writing .neo."""
        sanitized = dict(payload)
        next_snapshots: list[dict[str, Any]] = []
        for snap in payload.get("snapshots", []):
            if not isinstance(snap, dict):
                next_snapshots.append(snap)
                continue
            snap_copy = dict(snap)
            config_key = "config_json" if "config_json" in snap_copy else "config"
            raw_config = snap_copy.get(config_key)
            if isinstance(raw_config, dict):
                config_copy = dict(raw_config)
                bindings = config_copy.get("voice_bindings")
                if isinstance(bindings, list):
                    cleaned_bindings = []
                    for binding in bindings:
                        if isinstance(binding, dict):
                            b_copy = dict(binding)
                            b_copy.pop("gpt_path", None)
                            b_copy.pop("sovits_path", None)
                            cleaned_bindings.append(b_copy)
                        else:
                            cleaned_bindings.append(binding)
                    config_copy["voice_bindings"] = cleaned_bindings
                profiles = config_copy.get("render_profiles")
                if isinstance(profiles, list):
                    cleaned_profiles = []
                    for profile in profiles:
                        if isinstance(profile, dict):
                            p_copy = dict(profile)
                            p_copy.pop("reference_audio_path", None)
                            overrides = p_copy.get("reference_overrides_by_binding")
                            if isinstance(overrides, dict):
                                cleaned_overrides = {}
                                for b_key, ov in overrides.items():
                                    if isinstance(ov, dict):
                                        ov_copy = dict(ov)
                                        ov_copy.pop("reference_audio_path", None)
                                        cleaned_overrides[b_key] = ov_copy
                                    else:
                                        cleaned_overrides[b_key] = ov
                                p_copy["reference_overrides_by_binding"] = cleaned_overrides
                            cleaned_profiles.append(p_copy)
                        else:
                            cleaned_profiles.append(profile)
                    config_copy["render_profiles"] = cleaned_profiles
                snap_copy[config_key] = config_copy
            segments = snap_copy.get("segments")
            if isinstance(segments, list):
                cleaned_segments = []
                for seg in segments:
                    if isinstance(seg, dict):
                        seg_copy = dict(seg)
                        for b_key in ("binding_json", "binding"):
                            if isinstance(seg_copy.get(b_key), dict):
                                b_copy = dict(seg_copy[b_key])
                                b_copy.pop("gpt_path", None)
                                b_copy.pop("sovits_path", None)
                                seg_copy[b_key] = b_copy
                        cleaned_segments.append(seg_copy)
                    else:
                        cleaned_segments.append(seg)
                snap_copy["segments"] = cleaned_segments
            next_snapshots.append(snap_copy)
        sanitized["snapshots"] = next_snapshots

        def _strip_meta(items: Any) -> list[Any]:
            cleaned: list[Any] = []
            for item in items or []:
                if not isinstance(item, dict):
                    cleaned.append(item)
                    continue
                copy_item = dict(item)
                for meta_key in ("metadata_json", "metadata"):
                    if isinstance(copy_item.get(meta_key), dict):
                        meta_copy = dict(copy_item[meta_key])
                        meta_copy.pop("audio_path", None)
                        meta_copy.pop("legacy_path", None)
                        copy_item[meta_key] = meta_copy
                cleaned.append(copy_item)
            return cleaned

        if "assets" in sanitized:
            sanitized["assets"] = _strip_meta(sanitized["assets"])
        for ref_key in ("references", "reference_entries"):
            if ref_key in sanitized:
                sanitized[ref_key] = _strip_meta(sanitized[ref_key])
        return sanitized

    def _save_impl(
        self,
        payload: dict[str, Any],
        token: CaptureToken | None = None,
        *,
        target: str | Path | None = None,
        force_partial: bool = False,
        bind_target: bool = False,
    ) -> int:
        with self._workspace_write_lock():
            return self._save_impl_locked(
                payload,
                token,
                target=target,
                force_partial=force_partial,
                bind_target=bind_target,
            )

    def _save_impl_locked(
        self,
        payload: dict[str, Any],
        token: CaptureToken | None = None,
        *,
        target: str | Path | None = None,
        force_partial: bool = False,
        bind_target: bool = False,
    ) -> int:
        save_ctx = getattr(self._save_capture_ctx, "value", (None, None, None, False))
        if len(save_ctx) >= 4:
            captured_live, captured_dirty_epoch, cancel_token, ctx_bind_target = save_ctx[:4]
        else:
            captured_live, captured_dirty_epoch, cancel_token = save_ctx[:3]
            ctx_bind_target = False
        effective_bind_target = bool(bind_target or ctx_bind_target)
        with self._lock:
            if self.workspace_id is None:
                raise RuntimeError("workspace not initialized")
            if cancel_token is not None and cancel_token.is_set():
                raise NeoWriteBusyError("save cancelled before write critical section")
            payload = self._sanitize_payload_for_storage(dict(payload))
            project_payload = dict(payload.get("project", {}))
            self._validate_logical_id(str(project_payload.get("project_id", "")), "project id")
            project_payload["workspace_id"] = self.workspace_id
            # Backend owns model resolution status; client payload cannot elevate it.
            project_payload["model_resolution_status"] = self.current_model_resolution_status
            payload["project"] = project_payload
            meta_path = self.workspace_path / "workspace.json"
            meta = (
                json.loads(meta_path.read_text(encoding="utf-8"))
                if meta_path.exists()
                else {}
            )
            target_path = self._resolve_save_target_path(payload, target)
            if target_path.exists() and target_path.is_symlink():
                raise ValueError("project target must not be a symlink")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            partial = target_path.with_name(target_path.name + ".partial")
            if partial.exists():
                raise NeoTargetBusyError(f"partial save already exists: {partial.name}")
            base_revision = 0
            if target_path.exists() and not force_partial:
                base_revision = ProjectStore(target_path).read_save_revision()
                if token is not None and base_revision != token.expected_save_revision:
                    raise NeoWriteBusyError(
                        f"expected revision {token.expected_save_revision}, got {base_revision}"
                    )
            elif force_partial and target_path.exists():
                # D-B: overwriting an existing .neo via save-as increments from its revision.
                base_revision = ProjectStore(target_path).read_save_revision()
            elif not force_partial and token is not None and token.expected_save_revision != 0:
                raise NeoWriteBusyError(
                    "expected existing target revision but target does not exist"
                )
            if target_path.exists() and not force_partial:
                # D-C: ordinary saves run in DELETE journal mode under one
                # BEGIN IMMEDIATE transaction and verify only newly written BLOBs.
                store = ProjectStore(target_path)
                rev = store.save(
                    payload,
                    expected_save_revision=base_revision,
                    validate_all_blobs=False,
                )
            else:
                # First save, save-as, migration and explicit compaction use a
                # sibling partial and replace only after a complete validation.
                store = ProjectStore(partial)
                try:
                    rev = store.save(payload, base_save_revision=base_revision)
                    last_error: PermissionError | None = None
                    for delay in (0.05, 0.1, 0.2):
                        try:
                            os.replace(partial, target_path)
                            last_error = None
                            break
                        except PermissionError as exc:
                            last_error = exc
                            import time
                            time.sleep(delay)
                    if last_error is not None:
                        raise NeoTargetBusyError(str(last_error)) from last_error
                except Exception:
                    # retain partial for diagnostics; never remove a previously valid target
                    raise
            # A save-as writes an independent capture to ``target_path`` while
            # the source workspace remains the active project.  Its revision
            # and dirty/open metadata therefore belong to the source capture,
            # not to the newly-created target file.  Read the source metadata
            # after the target replace (so target failures leave it untouched)
            # and return that active revision to callers.
            save_as = target is not None and force_partial
            current_live = self._capture_live_session_state() if captured_live is not None else None
            live_stale = (
                (captured_live is not None and current_live != captured_live)
                or (captured_dirty_epoch is not None and self._dirty_mark_epoch != captured_dirty_epoch)
            )
            stale = bool(live_stale or (token is not None and self.is_token_stale(token, payload)))
            self.last_save_stale = stale
            if save_as and not effective_bind_target:
                self._record_recent_safely(
                    target_path,
                    last_action="save_as",
                    project_id=str(project_payload.get("project_id") or "") or None,
                    save_revision=rev,
                )
                return int(meta.get("last_save_revision", 0))
            last_action = "save_as" if save_as else "save"
            self.target_path = target_path
            meta.update(
                {
                    "project_id": str(project_payload["project_id"]),
                    "target_path": str(target_path),
                    "model_resolution_status": self.current_model_resolution_status,
                    "clean_closed": False,
                    "last_save_revision": rev,
                    "dirty": stale,
                    "last_opened_at": _now(),
                }
            )
            self._write_install_file(meta_path, json.dumps(meta, sort_keys=True).encode("utf-8"))
            self._persist_last_project_pointer(self.workspace_id)
            self._record_recent_safely(
                target_path,
                last_action=last_action,
                project_id=str(project_payload.get("project_id") or "") or None,
                save_revision=rev,
            )
            return rev

    def collect_unreferenced_formal_assets(
        self,
        referenced_asset_paths: set[str],
        *,
        asset_store: object | None = None,
    ) -> object:
        """Run formal-asset GC while honoring workspace pins.

        ``EditAssetStore`` uses category-relative paths while capture tokens
        use logical asset IDs.  Expand pinned IDs to every formal category so
        the existing store remains the single deletion implementation.
        """
        store = asset_store or self._asset_store
        if store is None or not hasattr(store, "collect_unreferenced_formal_assets"):
            raise RuntimeError("asset store is not configured")
        protected = set(referenced_asset_paths)
        has_workspace_dir = self.workspace_id is not None and (self.workspaces_root / self.workspace_id).is_dir()
        if has_workspace_dir:
            with self._workspace_write_lock():
                with self.gc_mutex():
                    for asset_id in self.pinned_asset_ids():
                        protected.update(
                            f"{category}/{asset_id}"
                            for category in ("segments", "boundaries", "blocks", "compositions", "timelines")
                        )
                    return store.collect_unreferenced_formal_assets(protected)
        with self.gc_mutex():
            for asset_id in self.pinned_asset_ids():
                protected.update(
                    f"{category}/{asset_id}"
                    for category in ("segments", "boundaries", "blocks", "compositions", "timelines")
                )
            return store.collect_unreferenced_formal_assets(protected)

    @staticmethod
    def _is_store_readable(path: Path, *, verify_blobs: bool = False) -> bool:
        if not path.is_file() or path.is_symlink():
            return False
        try:
            store = ProjectStore(path)
            with store.connect(readonly=True) as conn:
                check = conn.execute("PRAGMA quick_check").fetchone()
                if check is None or check[0] != "ok":
                    return False
            store.read_save_revision()
            if verify_blobs:
                store.load()
                for _ in store.iter_blobs():
                    pass
            else:
                store.load_metadata()
            return True
        except (NeoError, sqlite3.DatabaseError, OSError, ValueError, KeyError):
            return False

    def validate_restored_model_state(self) -> dict[str, Any]:
        """Revalidate the live repository, including unsaved state, after restart."""
        repository = self._edit_session_repository
        if self.workspace_id is None or repository is None:
            return {"status": "no_active_workspace", "workspace_id": self.workspace_id}
        metadata_path = self.workspace_path / "workspace.json"
        if not metadata_path.is_file():
            return {"status": "workspace_missing", "workspace_id": self.workspace_id}
        active = repository.get_active_session()
        if active is None or not active.head_snapshot_id:
            return {"status": "no_active_document", "workspace_id": self.workspace_id}
        runtime_lock = getattr(self._edit_session_runtime, "lifecycle_lock", None)
        with runtime_lock if runtime_lock is not None else nullcontext():
            self.assert_no_active_job()
            with self._lock:
                snapshot_ids = [active.head_snapshot_id, active.baseline_snapshot_id]
                checkpoint = repository.get_latest_checkpoint(active.document_id)
                if checkpoint is not None:
                    snapshot_ids.extend((checkpoint.head_snapshot_id, checkpoint.working_snapshot_id))
                originals = {}
                snapshots = []
                assets = []
                for snapshot_id in dict.fromkeys(snapshot_ids):
                    snapshot = repository.get_snapshot(snapshot_id) if snapshot_id else None
                    if snapshot is None:
                        continue
                    originals[snapshot.snapshot_id] = snapshot
                    raw = self._snapshot_to_payload(snapshot)
                    assets.extend(raw.pop("_assets", []))
                    raw.pop("_asset_refs", None)
                    snapshots.append(raw)
                head = originals.get(active.head_snapshot_id)
                if head is None:
                    return {"status": "no_active_document", "workspace_id": self.workspace_id}
                binding = next((item for item in head.voice_bindings if item.voice_binding_id == head.default_voice_binding_id), None)
                identity = {key: getattr(binding, key, None) for key in (
                    "model_id", "model_revision", "preset_id", "preset_revision",
                )}
                if binding is not None:
                    identity["model_id"] = binding.model_id or binding.model_key
                    identity["preset_id"] = binding.preset_id or binding.voice_id
                    hashes = binding.model_revision.split(":")
                    if len(hashes) == 2 and all(len(value) == 64 for value in hashes):
                        identity.update(gpt_content_sha256=hashes[0], sovits_content_sha256=hashes[1])
                data = {"project": {"project_id": active.document_id, "head_snapshot_id": active.head_snapshot_id,
                                    "baseline_snapshot_id": active.baseline_snapshot_id, "model_identity": identity},
                        "snapshots": snapshots, "assets": assets}
                before_configs = {raw["snapshot_id"]: json.dumps(raw["config"], sort_keys=True) for raw in snapshots}
                resolved = self._apply_model_resolution(data)
                transaction = getattr(repository, "transaction", None)
                with transaction() if transaction else nullcontext():
                    for raw in resolved.get("snapshots", []):
                        config = raw.get("config_json", raw.get("config", {}))
                        if json.dumps(config, sort_keys=True) == before_configs.get(raw["snapshot_id"]):
                            continue
                        original = originals[raw["snapshot_id"]]
                        normalized = self._to_document_snapshot(raw, active.document_id)
                        repository.save_snapshot(original.model_copy(update={
                            "voice_bindings": normalized.voice_bindings,
                            "render_profiles": normalized.render_profiles,
                        }))
                    current_head = repository.get_snapshot(active.head_snapshot_id)
                    binding = next((item for item in current_head.voice_bindings
                                    if item.voice_binding_id == current_head.default_voice_binding_id), None)
                    if binding is not None and active.initialize_request is not None:
                        request = active.initialize_request.model_copy(update={
                            "model_id": binding.model_id or binding.model_key,
                            "model_revision": binding.model_revision,
                            "preset_id": binding.preset_id or binding.voice_id,
                            "preset_revision": binding.preset_revision,
                        })
                        if request != active.initialize_request:
                            repository.upsert_active_session(active.model_copy(update={"initialize_request": request}))
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                metadata.update(model_resolution_status=self.current_model_resolution_status,
                                capability=self.current_capability, diagnostics=self.last_model_diagnostics)
                self._write_install_file(metadata_path, json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"))
                return {"status": self.current_model_resolution_status, "workspace_id": self.workspace_id,
                        "capability": self.current_capability, "diagnostics": self.last_model_diagnostics}

    def _persist_live_model_state(self, *, dirty: bool | None = None) -> None:
        if self.workspace_id is None:
            return
        metadata_path = self.workspace_path / "workspace.json"
        if not metadata_path.is_file():
            return
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.update(
            model_resolution_status=self.current_model_resolution_status,
            capability=self.current_capability,
            diagnostics=self.last_model_diagnostics,
        )
        if dirty is not None:
            metadata["dirty"] = bool(dirty)
        self._write_install_file(
            metadata_path,
            json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )

    @staticmethod
    def _is_model_version_incompatible(model: object) -> bool:
        version_status = str(getattr(model, "version_status", "supported") or "supported").lower()
        if version_status == "incompatible":
            return True
        for attr in ("model_version", "architecture", "version"):
            raw = str(getattr(model, attr, "") or "").lower()
            if "v3" in raw or "v4" in raw:
                return True
        return False

    def reassign_model(
        self,
        *,
        model_id: str,
        preset_id: str | None = None,
    ) -> dict[str, Any]:
        """重新指定或替换当前工程的模型与预设，按同权重/同构v2试解锁/v3v4不兼容分级处理。"""
        target_model_id = str(model_id or "").strip()
        if not target_model_id:
            raise ValueError("model_id is required")
        target_preset_id = str(preset_id).strip() if preset_id is not None and str(preset_id).strip() else None

        runtime_lock = getattr(self._edit_session_runtime, "lifecycle_lock", None)
        with runtime_lock if runtime_lock is not None else nullcontext():
            self.assert_no_active_job()
            with self._lock:
                catalog = self._model_catalog
                if catalog is None or not hasattr(catalog, "get_model"):
                    self.current_model_resolution_status = "read_only_degraded"
                    self.current_capability = self.capability_for_status("read_only_degraded")
                    self.last_model_diagnostics = {
                        "code": "MODEL_MISSING",
                        "model_id": target_model_id,
                        "smoke_status": "not_required",
                        "message": "Model catalog is unavailable.",
                    }
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": self.current_model_resolution_status,
                        "capability": dict(self.current_capability),
                        "smoke_status": "not_required",
                        "diagnostics": dict(self.last_model_diagnostics),
                    }

                try:
                    model = catalog.get_model(target_model_id)
                except LookupError:
                    self.current_model_resolution_status = "read_only_degraded"
                    self.current_capability = self.capability_for_status("read_only_degraded")
                    self.last_model_diagnostics = {
                        "code": "MODEL_MISSING",
                        "model_id": target_model_id,
                        "smoke_status": "not_required",
                        "message": f"Model '{target_model_id}' not found in catalog.",
                    }
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": self.current_model_resolution_status,
                        "capability": dict(self.current_capability),
                        "smoke_status": "not_required",
                        "diagnostics": dict(self.last_model_diagnostics),
                    }

                version_status = str(getattr(model, "version_status", "supported") or "supported").lower()
                if self._is_model_version_incompatible(model):
                    self.current_model_resolution_status = "incompatible"
                    self.current_capability = self.capability_for_status("incompatible")
                    self.last_model_diagnostics = {
                        "code": "MODEL_INCOMPATIBLE",
                        "model_id": target_model_id,
                        "version_status": version_status,
                        "smoke_status": "not_required",
                        "message": "Target model architecture/version is incompatible (only v2 supported).",
                    }
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": "incompatible",
                        "capability": dict(self.current_capability),
                        "smoke_status": "not_required",
                        "diagnostics": dict(self.last_model_diagnostics),
                    }

                if version_status in {"missing", "stale", "failed"}:
                    code = "MODEL_MISSING" if version_status in {"missing", "stale"} else "MODEL_INCOMPATIBLE"
                    self.current_model_resolution_status = "read_only_degraded"
                    self.current_capability = self.capability_for_status("read_only_degraded")
                    self.last_model_diagnostics = {
                        "code": code,
                        "model_id": target_model_id,
                        "version_status": version_status,
                        "smoke_status": "not_required",
                        "message": f"Target model is in '{version_status}' state.",
                    }
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": "read_only_degraded",
                        "capability": dict(self.current_capability),
                        "smoke_status": "not_required",
                        "diagnostics": dict(self.last_model_diagnostics),
                    }

                gpt_hint = str(getattr(model, "gpt_path_hint", "") or "")
                sovits_hint = str(getattr(model, "sovits_path_hint", "") or "")
                if (gpt_hint and not Path(gpt_hint).is_file()) or (sovits_hint and not Path(sovits_hint).is_file()):
                    self.current_model_resolution_status = "read_only_degraded"
                    self.current_capability = self.capability_for_status("read_only_degraded")
                    self.last_model_diagnostics = {
                        "code": "MODEL_MISSING",
                        "model_id": target_model_id,
                        "smoke_status": "not_required",
                        "message": "Target model weight files are missing on disk.",
                    }
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": "read_only_degraded",
                        "capability": dict(self.current_capability),
                        "smoke_status": "not_required",
                        "diagnostics": dict(self.last_model_diagnostics),
                    }

                preset_obj = None
                if target_preset_id is not None and hasattr(catalog, "get_preset"):
                    preset_obj = catalog.get_preset(target_model_id, target_preset_id)
                elif hasattr(catalog, "list_presets"):
                    presets = list(catalog.list_presets(target_model_id) or ())
                    if presets:
                        preset_obj = presets[0]

                target_gpt_sha = str(getattr(model, "gpt_content_sha256", "") or "")
                target_sovits_sha = str(getattr(model, "sovits_content_sha256", "") or "")
                target_model_rev = str(getattr(model, "model_revision", "") or "")
                if not target_model_rev and target_gpt_sha and target_sovits_sha:
                    target_model_rev = f"{target_gpt_sha}:{target_sovits_sha}"
                target_hashes: tuple[str, str] | None = None
                if target_gpt_sha and target_sovits_sha:
                    target_hashes = (target_gpt_sha, target_sovits_sha)
                elif ":" in target_model_rev:
                    parts = target_model_rev.split(":", 1)
                    if all(len(part) == 64 for part in parts):
                        target_hashes = (parts[0], parts[1])

                resolved_preset_id = str(getattr(preset_obj, "preset_id", None) or target_preset_id or "")
                resolved_preset_rev = str(getattr(preset_obj, "preset_revision", "") or "")

                repository = self._edit_session_repository
                active = repository.get_active_session() if repository is not None else None
                head = (
                    repository.get_snapshot(active.head_snapshot_id)
                    if repository is not None and active is not None and active.head_snapshot_id
                    else None
                )

                current_binding = None
                if head is not None:
                    current_binding = next(
                        (
                            item
                            for item in head.voice_bindings
                            if item.voice_binding_id == head.default_voice_binding_id
                        ),
                        head.voice_bindings[0] if head.voice_bindings else None,
                    )

                current_model_rev = str(
                    getattr(current_binding, "model_revision", None)
                    or getattr(getattr(active, "initialize_request", None), "model_revision", None)
                    or ""
                )
                current_hashes: tuple[str, str] | None = None
                if ":" in current_model_rev:
                    parts = current_model_rev.split(":", 1)
                    if all(len(part) == 64 for part in parts):
                        current_hashes = (parts[0], parts[1])

                same_hashes = (
                    target_hashes is not None
                    and current_hashes is not None
                    and target_hashes == current_hashes
                )
                same_rev = bool(target_model_rev and current_model_rev and target_model_rev == current_model_rev)
                is_exact = same_hashes or same_rev

                if not resolved_preset_id and current_binding is not None:
                    resolved_preset_id = current_binding.preset_id or current_binding.voice_id
                if not resolved_preset_rev and current_binding is not None and is_exact:
                    resolved_preset_rev = current_binding.preset_revision

                pending_count = 0
                dirty_flag = False
                if head is not None and repository is not None:
                    transaction = getattr(repository, "transaction", None)
                    with transaction() if transaction is not None else nullcontext():
                        default_binding_id = head.default_voice_binding_id
                        new_bindings = []
                        for binding in head.voice_bindings:
                            if default_binding_id is None or binding.voice_binding_id == default_binding_id:
                                binding_updates: dict[str, Any] = {
                                    "model_id": target_model_id,
                                    "model_key": target_model_id,
                                    "model_revision": target_model_rev or binding.model_revision,
                                }
                                if gpt_hint:
                                    binding_updates["gpt_path"] = gpt_hint
                                if sovits_hint:
                                    binding_updates["sovits_path"] = sovits_hint
                                if resolved_preset_id:
                                    binding_updates["preset_id"] = resolved_preset_id
                                    binding_updates["voice_id"] = resolved_preset_id
                                if resolved_preset_rev:
                                    binding_updates["preset_revision"] = resolved_preset_rev
                                new_bindings.append(binding.model_copy(update=binding_updates))
                            else:
                                new_bindings.append(binding)

                        new_segments = list(head.segments)
                        if not is_exact:
                            # 同构跨模型替换：保留既有 render_asset_id 作为参考基线，仅把状态置为 pending 提示待重推理
                            updated_segments = []
                            for seg in head.segments:
                                if seg.render_status != "pending":
                                    pending_count += 1
                                updated_segments.append(seg.model_copy(update={"render_status": "pending"}))
                            new_segments = updated_segments

                        updated_head = head.model_copy(
                            update={
                                "voice_bindings": new_bindings,
                                "segments": new_segments,
                            }
                        )
                        if updated_head != head:
                            repository.save_snapshot(updated_head)
                            dirty_flag = True

                        if active is not None and active.initialize_request is not None:
                            init_updates: dict[str, Any] = {
                                "model_id": target_model_id,
                                "model_revision": target_model_rev or active.initialize_request.model_revision,
                            }
                            if resolved_preset_id:
                                init_updates["preset_id"] = resolved_preset_id
                            if resolved_preset_rev:
                                init_updates["preset_revision"] = resolved_preset_rev
                            next_init = active.initialize_request.model_copy(update=init_updates)
                            if next_init != active.initialize_request:
                                repository.upsert_active_session(
                                    active.model_copy(update={"initialize_request": next_init})
                                )
                                dirty_flag = True

                status = "exact" if is_exact else "replacement_compatible"
                smoke_status = "not_required" if is_exact else "pending"
                self.current_model_resolution_status = status
                # 仅在内存活动会话中尝试性解锁编辑能力，保留磁盘打开时 capability_for_status 的只读保护语义
                self.current_capability = {
                    "play": True,
                    "export": True,
                    "edit": True,
                    "render": True,
                    "boundary": True,
                }
                self.last_model_diagnostics = {
                    "code": "MODEL_REASSIGNED_EXACT" if is_exact else "MODEL_REPLACEMENT_COMPATIBLE",
                    "model_id": target_model_id,
                    "model_revision": target_model_rev,
                    "preset_id": resolved_preset_id or None,
                    "preset_revision": resolved_preset_rev or None,
                    "smoke_status": smoke_status,
                    "pending_segment_count": pending_count,
                }
                if dirty_flag:
                    self.mark_dirty(True)
                self._persist_live_model_state(dirty=dirty_flag or None)
                return {
                    "ok": True,
                    "model_resolution_status": self.current_model_resolution_status,
                    "capability": dict(self.current_capability),
                    "smoke_status": smoke_status,
                    "diagnostics": dict(self.last_model_diagnostics),
                }

    def verify_replacement_smoke(
        self,
        *,
        smoke_runner: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """对替换后的新模型执行轻量级冒烟验证；失败则回锁为只读降级态。"""
        runtime_lock = getattr(self._edit_session_runtime, "lifecycle_lock", None)
        with runtime_lock if runtime_lock is not None else nullcontext():
            self.assert_no_active_job()
            with self._lock:
                diagnostics = dict(self.last_model_diagnostics or {})
                model_id = str(diagnostics.get("model_id") or "").strip()

                def _default_smoke_runner() -> None:
                    catalog = self._model_catalog
                    if catalog is None or not hasattr(catalog, "get_model") or not model_id:
                        raise RuntimeError("catalog or model unavailable for smoke verification")
                    model = catalog.get_model(model_id)
                    if self._is_model_version_incompatible(model):
                        raise RuntimeError("incompatible model version")
                    for raw_path in (
                        getattr(model, "gpt_path_hint", ""),
                        getattr(model, "sovits_path_hint", ""),
                    ):
                        if raw_path:
                            path = Path(raw_path)
                            if not path.is_file() or path.stat().st_size <= 0:
                                raise FileNotFoundError(f"missing or empty weight file: {raw_path}")

                runner = smoke_runner or _default_smoke_runner
                try:
                    runner()
                except Exception:
                    # 仅保留脱敏诊断信息，严禁透传内部异常或宿主路径堆栈
                    self.current_model_resolution_status = "read_only_degraded"
                    self.current_capability = self.capability_for_status("read_only_degraded")
                    diagnostics.update(
                        {
                            "code": "REPLACEMENT_SMOKE_FAILED",
                            "smoke_status": "failed",
                            "message": "Replacement model smoke verification failed; workspace relocked as read-only.",
                        }
                    )
                    self.last_model_diagnostics = diagnostics
                    self._persist_live_model_state()
                    return {
                        "ok": False,
                        "model_resolution_status": "read_only_degraded",
                        "capability": dict(self.current_capability),
                        "smoke_status": "failed",
                        "diagnostics": dict(diagnostics),
                    }

                diagnostics.update(
                    {
                        "code": "REPLACEMENT_SMOKE_PASSED",
                        "smoke_status": "passed",
                        "message": "Replacement model smoke verification passed.",
                    }
                )
                self.last_model_diagnostics = diagnostics
                self._persist_live_model_state()
                return {
                    "ok": True,
                    "model_resolution_status": self.current_model_resolution_status,
                    "capability": dict(self.current_capability),
                    "smoke_status": "passed",
                    "diagnostics": dict(diagnostics),
                }

    def recover_workspace_on_startup(self) -> dict[str, Any]:
        """Reconcile stale pin leases and interrupted ``.partial`` project saves."""
        self._active_cross_process_pinned_asset_ids()
        self.validate_restored_model_state()
        if self.workspace_id is None:
            return {"status": "no_active_workspace", "workspace_id": None}
        workspace_dir = self._workspace_path(self.workspace_id)
        if not workspace_dir.is_dir():
            return {"status": "workspace_missing", "workspace_id": self.workspace_id}
        with self._lock:
            try:
                with self._workspace_write_lock():
                    meta_path = workspace_dir / "workspace.json"
                    meta = (
                        json.loads(meta_path.read_text(encoding="utf-8"))
                        if meta_path.is_file()
                        else {}
                    )
                    raw_target = meta.get("target_path")
                    if not isinstance(raw_target, str) or not raw_target:
                        return {"status": "workspace_only", "workspace_id": self.workspace_id}
                    target = Path(raw_target).resolve()
                    partial = target.with_name(target.name + ".partial")
                    if self._is_store_readable(target, verify_blobs=False):
                        if partial.exists() and not partial.is_symlink():
                            partial.unlink(missing_ok=True)
                            action = "partial_cleaned"
                        else:
                            action = "target_intact"
                    elif partial.exists() and self._is_store_readable(partial, verify_blobs=True):
                        os.replace(partial, target)
                        meta["last_save_revision"] = ProjectStore(target).read_save_revision()
                        action = "partial_promoted"
                    else:
                        if partial.exists() and not partial.is_symlink():
                            partial.unlink(missing_ok=True)
                        action = "unreadable_target"
                    if action in {"partial_cleaned", "partial_promoted"}:
                        meta["recovered_at"] = _now()
                        self._write_install_file(meta_path, json.dumps(meta, sort_keys=True).encode("utf-8"))
                    return {
                        "status": action,
                        "workspace_id": self.workspace_id,
                        "target_path": str(target),
                    }
            except NeoWriteBusyError:
                return {"status": "locked", "workspace_id": self.workspace_id}

    def open_project(self, path: str | Path) -> dict[str, Any]:
        with self._lifecycle_change():
            return self._open_project_locked(path)

    def _open_project_locked(self, path: str | Path) -> dict[str, Any]:
        self.assert_no_active_job()
        raw_source = Path(path)
        if raw_source.is_symlink():
            raise ValueError("project path must not be a symlink")
        source = raw_source.resolve()
        if source.suffix != ".neo" or not source.is_file():
            raise ValueError("project path must be a .neo file")
        with self._lock:
            prev_state = (
                self.workspace_id,
                self.target_path,
                dict(self.current_capability),
                self.current_model_resolution_status,
                dict(self.last_model_diagnostics),
                self.last_save_stale,
            )
            created_root: Path | None = None
            try:
                source_store = ProjectStore(source)
                loaded = source_store.load_metadata()
                # Validate snapshot payload conversion before mutating workspace or live session.
                self._validate_snapshots_convertible(loaded)
                data = self._apply_model_resolution(loaded)
                project = data["project"]
                created_root = self.create_workspace(project_id=project["project_id"])
                project["workspace_id"] = self.workspace_id
                self._materialize_assets(data, created_root, blob_store=source_store)
                self._install_edit_session_state(data, blob_store=source_store)
                status = str(data.get("project", {}).get("model_resolution_status", "exact"))
                self.target_path = source
                self.current_model_resolution_status = status
                self.current_capability = self.capability_for_status(status)
                self.last_model_diagnostics = dict(data.get("project", {}).get("diagnostics_json") or {})
                self.last_save_stale = False
                workspace_meta = json.loads((created_root / "workspace.json").read_text(encoding="utf-8"))
                workspace_meta.update(
                    {
                        "target_path": str(source),
                        "model_resolution_status": status,
                        "diagnostics": self.last_model_diagnostics,
                        "last_save_revision": int(data["project"].get("save_revision", 0)),
                        "dirty": False,
                        "clean_closed": False,
                        "last_opened_at": _now(),
                    }
                )
                self._write_install_file(created_root / "workspace.json", json.dumps(workspace_meta, sort_keys=True).encode("utf-8"))
                self._persist_last_project_pointer(self.workspace_id)
                self._record_recent_safely(
                    source,
                    last_action="open",
                    project_id=str(project.get("project_id") or "") or None,
                    save_revision=int(data["project"].get("save_revision", 0)),
                )
                return data
            except Exception:
                (
                    self.workspace_id,
                    self.target_path,
                    self.current_capability,
                    self.current_model_resolution_status,
                    self.last_model_diagnostics,
                    self.last_save_stale,
                ) = prev_state
                if created_root is not None and created_root.exists():
                    shutil.rmtree(created_root, ignore_errors=True)
                if prev_state[0] is not None:
                    self._persist_last_project_pointer(prev_state[0])
                else:
                    self._clear_last_project_pointer()
                raise

    def close_project(self) -> None:
        with self._lifecycle_change():
            self._close_project_locked()

    def _close_project_locked(self) -> None:
        self.assert_no_active_job()
        with self._lock:
            if self.workspace_id is not None:
                try:
                    meta_path = self.workspace_path / "workspace.json"
                    if meta_path.is_file():
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        meta.update(
                            {
                                "clean_closed": True,
                                "dirty": False,
                                "last_opened_at": _now(),
                            }
                        )
                        self._write_install_file(meta_path, json.dumps(meta, sort_keys=True).encode("utf-8"))
                except OSError:
                    pass
            self._clear_last_project_pointer()
            self.workspace_id = None
            self.target_path = None
            self.last_save_stale = False
            self.current_model_resolution_status = "exact"
            self.current_capability = self.capability_for_status("exact")
            self.last_model_diagnostics = {}

            if self._edit_session_repository is not None:
                self._edit_session_repository.clear()

    def _validate_snapshots_convertible(self, data: dict[str, Any]) -> None:
        project = data.get("project", {})
        document_id = str(project.get("project_id") or "")
        for raw in data.get("snapshots", []):
            self._to_document_snapshot(raw, document_id)

    def _materialize_assets(
        self,
        data: dict[str, Any],
        workspace_root: Path,
        *,
        blob_store: ProjectStore | None = None,
    ) -> None:
        blobs = {
            str(blob["sha256"]): bytes(blob["data"])
            for blob in data.get("blobs", [])
            if blob.get("sha256")
        }
        assets_by_digest: dict[str, list[dict[str, Any]]] = {}
        for asset in data.get("assets", []):
            if not int(asset.get("ready", 0)) or not asset.get("blob_sha256"):
                continue
            if str(asset.get("kind", "")) == "checkpoint":
                continue
            digest = str(asset["blob_sha256"])
            assets_by_digest.setdefault(digest, []).append(asset)

        def materialize_one(asset: dict[str, Any], data_bytes: bytes) -> None:
            asset_id = self._validate_logical_id(str(asset["asset_id"]), "asset id")
            kind = str(asset.get("kind", ""))
            role = str(asset.get("role", ""))
            metadata = asset.get("metadata_json", asset.get("metadata", {}))
            if kind == "reference_text":
                return
            if kind == "reference_audio":
                if asset_id.startswith("preset-ref-audio-"):
                    self._materialize_preset_reference_snapshots(
                        data=data,
                        data_bytes=data_bytes,
                        asset=asset,
                        workspace_root=workspace_root,
                        blobs=blobs,
                        blob_store=blob_store,
                    )
                    return
                self._materialize_reference_asset(
                    data_bytes=data_bytes,
                    asset=asset,
                    metadata=metadata if isinstance(metadata, dict) else {},
                    workspace_root=workspace_root,
                )
                return
            category = {
                "boundary": "boundaries",
                "timeline": "timelines",
            }.get(kind, {
                "boundary": "boundaries",
                "block": "blocks",
                "composition": "compositions",
                "timeline": "timelines",
            }.get(role, "segments"))
            filename = "manifest.json" if category == "timelines" else "audio.wav"
            store = self._asset_store
            if store is None:
                target_dir = workspace_root / "assets" / "formal" / category / asset_id
                target_dir.mkdir(parents=True, exist_ok=True)
                self._write_install_file(target_dir / filename, data_bytes, immutable=True)
                if isinstance(metadata, dict) and metadata:
                    self._write_materialized_metadata_if_safe(target_dir, metadata)
                return
            try:
                path_builder = {
                    "boundaries": store.boundary_asset_path,
                    "blocks": store.block_asset_path,
                    "compositions": store.composition_asset_path,
                    "timelines": store.timeline_manifest_path,
                    "segments": store.segment_asset_path,
                }[category]
                active_dir = path_builder(asset_id)
                active_dir.mkdir(parents=True, exist_ok=True)
                self._write_install_file(active_dir / filename, data_bytes, immutable=True)
                if isinstance(metadata, dict) and metadata:
                    self._write_materialized_metadata_if_safe(active_dir, metadata)
            except (AttributeError, ValueError):
                return

        if blobs:
            for digest, asset_list in assets_by_digest.items():
                data_bytes = blobs.get(digest)
                if data_bytes is None:
                    continue
                for asset in asset_list:
                    materialize_one(asset, data_bytes)
        elif blob_store is not None and assets_by_digest:
            for digest, _byte_count, data_bytes in blob_store.iter_blobs():
                for asset in assets_by_digest.get(digest, []):
                    materialize_one(asset, data_bytes)

    def _write_materialized_metadata_if_safe(self, asset_dir: Path, metadata: dict[str, Any]) -> None:
        """避免打开历史占位元数据档时覆盖本地已有的完整资产 metadata.json。"""
        metadata_path = asset_dir / "metadata.json"
        if self._is_stub_asset_metadata(metadata) and metadata_path.is_file() and not metadata_path.is_symlink():
            try:
                existing = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = None
            if isinstance(existing, dict) and not self._is_stub_asset_metadata(existing):
                return
        self._write_install_file(metadata_path, json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"))

    def _materialize_reference_asset(
        self,
        *,
        data_bytes: bytes,
        asset: dict[str, Any],
        metadata: dict[str, Any],
        workspace_root: Path,
    ) -> None:
        reference_asset_id = self._validate_logical_id(
            str(metadata.get("reference_asset_id") or str(asset["asset_id"]).removeprefix("reference-audio-")),
            "reference asset id",
        )
        session_id = self._validate_logical_id(
            str(metadata.get("session_id") or "project"),
            "session id",
        )
        suffix = str(metadata.get("audio_suffix") or ".wav").lower()
        if suffix not in {".wav", ".mp3", ".flac"}:
            suffix = ".wav"
        digest = sha256_bytes(data_bytes)
        created_at = str(metadata.get("created_at") or _now())

        def write_references_dir(ref_root: Path) -> None:
            target_dir = ref_root / session_id / reference_asset_id
            target_dir.mkdir(parents=True, exist_ok=True)
            audio_path = target_dir / f"audio{suffix}"
            self._write_install_file(audio_path, data_bytes, immutable=True)
            reference_metadata = {
                "reference_asset_id": reference_asset_id,
                "session_id": session_id,
                "binding_key": metadata.get("binding_key"),
                "audio_path": str(audio_path.resolve()),
                "audio_fingerprint": digest,
                "reference_text": str(metadata.get("reference_text") or ""),
                "reference_text_fingerprint": str(metadata.get("reference_text_fingerprint") or ""),
                "reference_language": str(metadata.get("reference_language") or ""),
                "created_at": created_at,
            }
            self._write_install_file(target_dir / "metadata.json", json.dumps(reference_metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"))

        store = self._asset_store
        if store is not None and hasattr(store, "assets_root"):
            write_references_dir(Path(store.assets_root) / "references")
        else:
            write_references_dir(workspace_root / "assets" / "references")

    def _materialize_preset_reference_snapshots(
        self,
        *,
        data: dict[str, Any],
        data_bytes: bytes,
        asset: dict[str, Any],
        workspace_root: Path,
        blobs: dict[str, bytes],
        blob_store: ProjectStore | None = None,
    ) -> None:
        audio_asset_id = str(asset.get("asset_id") or "")
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in data.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        references = [
            item
            for item in data.get("references", data.get("reference_entries", []))
            if isinstance(item, dict)
            and str(item.get("audio_asset_id") or "") == audio_asset_id
            and str(item.get("reference_id") or "").startswith("preset-speaker-")
        ]
        if not references:
            return

        store = self._asset_store
        ref_root = (
            Path(store.assets_root) / "references" / "presets"
            if store is not None and hasattr(store, "assets_root")
            else workspace_root / "assets" / "references" / "presets"
        )
        audio_sha = sha256_bytes(data_bytes)

        for reference in references:
            ref_meta = reference.get("metadata_json", reference.get("metadata", {}))
            if not isinstance(ref_meta, dict):
                ref_meta = {}
            preset_rev = str(ref_meta.get("preset_revision") or "").strip()
            if not preset_rev:
                continue
            preset_rev = self._validate_logical_id(preset_rev, "preset revision")
            suffix = str(ref_meta.get("audio_suffix") or ".wav").lower()
            if suffix not in {".wav", ".flac", ".mp3", ".ogg", ".m4a"}:
                suffix = ".wav"

            ref_text = str(ref_meta.get("reference_text") or "")
            if not ref_text:
                text_asset_id = str(ref_meta.get("text_asset_id") or "")
                text_asset = assets_by_id.get(text_asset_id)
                text_digest = str(text_asset.get("blob_sha256") or "") if isinstance(text_asset, dict) else ""
                if text_digest and text_digest in blobs:
                    ref_text = blobs[text_digest].decode("utf-8", errors="replace")
                elif text_digest and blob_store is not None:
                    for digest, _count, raw_text_bytes in blob_store.iter_blobs():
                        if digest == text_digest:
                            ref_text = bytes(raw_text_bytes).decode("utf-8", errors="replace")
                            break

            target_dir = ref_root / preset_rev
            target_dir.mkdir(parents=True, exist_ok=True)
            audio_path = target_dir / f"speaker{suffix}"
            self._write_install_file(audio_path, data_bytes, immutable=True)
            snapshot_meta = {
                "model_id": str(ref_meta.get("model_id") or ""),
                "model_revision": str(ref_meta.get("model_revision") or ""),
                "preset_id": str(ref_meta.get("preset_id") or ""),
                "preset_revision": preset_rev,
                "preset_name_snapshot": str(ref_meta.get("preset_name_snapshot") or "default"),
                "emotion_label_snapshot": ref_meta.get("emotion_label_snapshot"),
                "audio_path": str(audio_path.resolve()),
                "audio_sha256": audio_sha,
                "audio_suffix": suffix,
                "reference_text": ref_text,
                "reference_language": str(reference.get("language") or ""),
                "source": str(reference.get("source") or "preset_managed"),
            }
            self._write_install_file(
                target_dir / "metadata.json",
                json.dumps(snapshot_meta, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )

    def _derive_block_ids_from_timeline(self, timeline_manifest_id: str | None) -> list[str]:
        store = self._asset_store
        if not timeline_manifest_id or store is None or not hasattr(store, "timeline_manifest_path"):
            return []
        try:
            manifest_path = store.timeline_manifest_path(timeline_manifest_id) / "manifest.json"
            if not manifest_path.is_file():
                return []
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (AttributeError, OSError, ValueError, json.JSONDecodeError):
            return []
        entries = manifest.get("block_entries", []) if isinstance(manifest, dict) else []
        if not isinstance(entries, list):
            return []
        return [
            str(entry["block_asset_id"])
            for entry in entries
            if isinstance(entry, dict) and entry.get("block_asset_id")
        ]

    def _install_edit_session_state(
        self,
        data: dict[str, Any],
        *,
        blob_store: ProjectStore | None = None,
    ) -> None:
        repository = self._edit_session_repository
        if repository is None:
            return
        project = data["project"]
        snapshots = data.get("snapshots", [])
        has_head_snapshot = project.get("head_snapshot_id") is not None or any(
            isinstance(item, dict) and item.get("kind") == "head"
            for item in snapshots
        )
        # S3 §3.2: an initial-only project (no head/timeline) opens as an empty
        # live edit-session rather than fabricating a ready session.
        if not has_head_snapshot:
            repository.clear()
            return
        converted: list[DocumentSnapshot] = []
        for raw in snapshots:
            snapshot_obj = self._to_document_snapshot(
                self._rewrite_reference_overrides(
                    raw,
                    data,
                    document_id=str(project["project_id"]),
                ),
                project["project_id"],
            )
            if snapshot_obj.timeline_manifest_id is None and project.get("timeline_manifest_id"):
                snapshot_obj = snapshot_obj.model_copy(
                    update={"timeline_manifest_id": project.get("timeline_manifest_id")}
                )
            if not snapshot_obj.block_ids and snapshot_obj.timeline_manifest_id:
                derived_blocks = self._derive_block_ids_from_timeline(snapshot_obj.timeline_manifest_id)
                if derived_blocks:
                    snapshot_obj = snapshot_obj.model_copy(update={"block_ids": derived_blocks})
            converted.append(snapshot_obj)
        if not converted:
            return
        repository.clear()
        for snapshot in converted:
            repository.save_snapshot(snapshot)
        head_id = project.get("head_snapshot_id") or next(
            (item.snapshot_id for item in converted if item.snapshot_kind == "head"),
            converted[-1].snapshot_id,
        )
        baseline_id = project.get("baseline_snapshot_id")
        # A project capture predates the live edit-session runtime, so it does
        # not contain the transient initialize request.  Rebuild the request
        # from the restored head snapshot; edit/render endpoints require this
        # context and otherwise report a misleading "active session not found".
        head_snapshot = next((item for item in converted if item.snapshot_id == head_id), converted[-1])
        # A paused head contains only completed segments; its working root owns
        # the full input needed by resume and subsequent draft comparisons.
        source_snapshot = next((item for item in converted if item.snapshot_id == project.get("checkpoint_working_id")), head_snapshot)
        # 既无分段也无时间线/块/合成资产时（如起稿态保存或旧版 0 段空壳快照），保持空会话让前端进入文本输入页
        has_materialized_content = bool(
            head_snapshot.segments
            or source_snapshot.segments
            or head_snapshot.timeline_manifest_id
            or head_snapshot.block_ids
            or head_snapshot.composition_manifest_id
        )
        if not has_materialized_content:
            repository.clear()
            return
        binding_id = head_snapshot.default_voice_binding_id
        binding = next(
            (item for item in head_snapshot.voice_bindings if item.voice_binding_id == binding_id),
            head_snapshot.voice_bindings[0] if head_snapshot.voice_bindings else None,
        )
        raw_text, text_language = self._resolve_restored_initialize_source(project, source_snapshot)
        initialize_request = InitializeEditSessionRequest(
            raw_text=raw_text,
            text_language=text_language,
            voice_id=binding.voice_id if binding is not None else "",
            model_id=(binding.model_id or binding.model_key) if binding is not None else "gpt-sovits-v2",
            model_revision=binding.model_revision if binding is not None else "",
            preset_id=(binding.preset_id or binding.voice_id) if binding is not None else None,
            preset_revision=binding.preset_revision if binding is not None else "",
        )
        repository.upsert_active_session(
            ActiveDocumentState(
                document_id=str(project["project_id"]),
                session_status="ready",
                baseline_snapshot_id=baseline_id,
                head_snapshot_id=head_id,
                initialize_request=initialize_request,
            )
        )
        if hasattr(repository, "save_checkpoint"):
            blobs_by_digest = {
                str(blob["sha256"]): bytes(blob["data"])
                for blob in data.get("blobs", [])
                if isinstance(blob, dict) and blob.get("sha256")
            }
            for asset in data.get("assets", []):
                if not isinstance(asset, dict):
                    continue
                if str(asset.get("kind", "")) != "checkpoint" or not int(asset.get("ready", 0)):
                    continue
                digest = asset.get("blob_sha256")
                if not digest:
                    continue
                raw_bytes = blobs_by_digest.get(str(digest))
                if raw_bytes is None and blob_store is not None:
                    raw_bytes = blob_store.get_blob(str(digest))
                if raw_bytes is None:
                    continue
                checkpoint_state = CheckpointState.model_validate_json(raw_bytes.decode("utf-8"))
                repository.save_checkpoint(checkpoint_state)

    @staticmethod
    def _resolve_restored_initialize_source(
        project: dict[str, Any],
        source_snapshot: DocumentSnapshot,
    ) -> tuple[str, str]:
        """还原工程打开后的 initialize raw_text 与语言，避免把各段强行按 \\n 拼接。"""
        raw_draft = project.get("draft_payload")
        draft_payload = raw_draft if isinstance(raw_draft, dict) else {}
        saved_source_text = draft_payload.get("session_source_text")
        saved_text_language = draft_payload.get("session_text_language")
        text_language = (
            saved_text_language.strip()
            if isinstance(saved_text_language, str) and saved_text_language.strip()
            else "auto"
        )
        if isinstance(saved_source_text, str) and saved_source_text:
            return saved_source_text, text_language

        # 兼容历史 .neo 文件：仅当 inputDraft.text 与快照段文本一致时保留其原始换行
        input_draft = draft_payload.get("inputDraft")
        draft_text = input_draft.get("text") if isinstance(input_draft, dict) else None
        joined_segments = "".join(segment.display_text for segment in source_snapshot.segments)
        if isinstance(draft_text, str) and draft_text:
            normalized_draft = "".join(line.strip() for line in draft_text.replace("\r\n", "\n").split("\n"))
            normalized_segments = "".join(segment.display_text.strip() for segment in source_snapshot.segments)
            if normalized_draft == normalized_segments:
                return draft_text, text_language

        return joined_segments, text_language

    def _rewrite_reference_overrides(
        self,
        raw: dict[str, Any],
        data: dict[str, Any],
        *,
        document_id: str,
    ) -> dict[str, Any]:
        """Point restored profile overrides at the relocated session asset."""
        config = raw.get("config_json", raw.get("config", {}))
        if not isinstance(config, dict):
            return raw
        references_by_binding: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in data.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        for reference in data.get("references", data.get("reference_entries", [])):
            if not isinstance(reference, dict):
                continue
            metadata = reference.get("metadata_json", reference.get("metadata", {}))
            metadata = metadata if isinstance(metadata, dict) else {}
            binding_keys = metadata.get("binding_keys", [])
            if not isinstance(binding_keys, list):
                continue
            asset = assets_by_id.get(str(reference.get("audio_asset_id")))
            for binding_key in binding_keys:
                references_by_binding[str(binding_key)] = (reference, asset)
        if not references_by_binding:
            return raw
        profiles = config.get("render_profiles", [])
        if not isinstance(profiles, list):
            return raw
        next_config = dict(config)
        next_profiles: list[dict[str, Any]] = []
        target_profile_index = next(
            (
                index
                for index, profile in enumerate(profiles)
                if isinstance(profile, dict) and profile.get("scope") == "session"
            ),
            0,
        )
        for profile_index, profile in enumerate(profiles):
            if not isinstance(profile, dict):
                next_profiles.append(profile)
                continue
            overrides = profile.get("reference_overrides_by_binding", {})
            if not isinstance(overrides, dict):
                next_profiles.append(profile)
                continue
            next_overrides = {str(key): dict(value) for key, value in overrides.items() if isinstance(value, dict)}
            if profile_index == target_profile_index:
                for binding_key in references_by_binding:
                    next_overrides.setdefault(binding_key, {})
            for binding_key, override in next_overrides.items():
                match = references_by_binding.get(binding_key)
                if match is None:
                    continue
                reference, asset = match
                reference_metadata = reference.get("metadata_json", reference.get("metadata", {}))
                reference_metadata = reference_metadata if isinstance(reference_metadata, dict) else {}
                reference_asset_id = reference_metadata.get("reference_asset_id")
                if not reference_asset_id:
                    continue
                reference_asset_id = self._validate_logical_id(str(reference_asset_id), "reference asset id")
                audio_path = self._materialized_reference_audio_path(document_id, reference_asset_id)
                asset_metadata = asset.get("metadata_json", asset.get("metadata", {})) if isinstance(asset, dict) else {}
                asset_metadata = asset_metadata if isinstance(asset_metadata, dict) else {}
                override.update(
                    {
                        "session_reference_asset_id": reference_asset_id,
                        "reference_identity": f"{document_id}:{reference_asset_id}",
                        "reference_audio_fingerprint": asset.get("blob_sha256") if isinstance(asset, dict) else override.get("reference_audio_fingerprint"),
                        "reference_text": asset_metadata.get("reference_text", override.get("reference_text")),
                        "reference_text_fingerprint": reference.get("text_hash", asset_metadata.get("reference_text_fingerprint")),
                        "reference_language": reference.get("language", asset_metadata.get("reference_language", override.get("reference_language"))),
                    }
                )
                if audio_path is not None:
                    override["reference_audio_path"] = str(audio_path)
            next_profiles.append({**profile, "reference_overrides_by_binding": next_overrides})
        next_config["render_profiles"] = next_profiles
        return {**raw, "config": next_config, "config_json": next_config}

    def _materialized_reference_audio_path(self, session_id: str, reference_asset_id: str) -> Path | None:
        store = self._asset_store
        if store is None or not hasattr(store, "assets_root"):
            return None
        try:
            root = (
                Path(store.assets_root)
                / "references"
                / self._validate_logical_id(session_id, "session id")
                / self._validate_logical_id(reference_asset_id, "reference asset id")
            )
        except ValueError:
            return None
        if not root.is_dir() or root.is_symlink():
            return None
        for candidate in sorted(root.glob("audio.*")):
            if candidate.is_file() and not candidate.is_symlink():
                return candidate.resolve()
        return None

    @staticmethod
    def _to_document_snapshot(raw: dict[str, Any], document_id: str) -> DocumentSnapshot:
        config = raw.get("config_json", raw.get("config", {}))
        config = config if isinstance(config, dict) else {}
        segments: list[EditableSegment] = []
        for position, item in enumerate(raw.get("segments", [])):
            text = item.get("text_json", item.get("text", {}))
            binding = item.get("binding_json", item.get("binding", {}))
            parameters = item.get("parameter_json", item.get("parameters", {}))
            status = item.get("status_json", item.get("status", {}))
            text = text if isinstance(text, dict) else {}
            binding = binding if isinstance(binding, dict) else {}
            parameters = parameters if isinstance(parameters, dict) else {}
            status = status if isinstance(status, dict) else {}
            raw_text = text.get("text")
            if not isinstance(raw_text, str):
                if "stem" in text:
                    stem = str(text.get("stem", ""))
                    terminal_raw = str(text.get("terminal_raw", ""))
                    closer = str(text.get("terminal_closer_suffix", ""))
                    raw_text = f"{stem}{terminal_raw}{closer}"
                else:
                    raw_text = str(text.get("value", text.get("raw_text", "")))
            segments.append(
                EditableSegment(
                    segment_id=str(item["segment_id"]),
                    document_id=document_id,
                    order_key=int(text.get("order_key", item.get("position", position))),
                    previous_segment_id=text.get("previous_segment_id"),
                    next_segment_id=text.get("next_segment_id"),
                    segment_kind=text.get("segment_kind", "speech"),
                    text=raw_text,
                    text_language=str(text.get("text_language", "auto")),
                    detected_language=text.get("detected_language", "unknown"),
                    inference_exclusion_reason=text.get("inference_exclusion_reason", "language_unresolved"),
                    render_version=int(status.get("render_version", 0)),
                    render_asset_id=item.get("formal_asset_id", item.get("render_asset_id")),
                    group_id=item.get("group_id"),
                    render_profile_id=binding.get("render_profile_id"),
                    voice_binding_id=binding.get("voice_binding_id"),
                    render_status=status.get("render_status", "ready"),
                    segment_revision=int(status.get("segment_revision", 1)),
                    inference_override=parameters,
                    risk_flags=list(status.get("risk_flags", [])),
                    effective_duration_samples=status.get("effective_duration_samples"),
                    assembled_audio_span=status.get("assembled_audio_span"),
                )
            )
        segment_ids = {item.segment_id for item in segments}
        edges: list[EditableEdge] = []
        for position, item in enumerate(raw.get("edges", [])):
            policy = item.get("policy_json", item.get("policy", {}))
            status = item.get("status_json", item.get("status", {}))
            policy = policy if isinstance(policy, dict) else {}
            status = status if isinstance(status, dict) else {}
            left_id = str(item.get("from_segment_id", item.get("left_segment_id", "")))
            right_id = str(item.get("to_segment_id", item.get("right_segment_id", "")))
            if left_id not in segment_ids or right_id not in segment_ids:
                continue
            edges.append(
                EditableEdge(
                    edge_id=str(item["edge_id"]),
                    document_id=document_id,
                    left_segment_id=left_id,
                    right_segment_id=right_id,
                    pause_duration_seconds=float(policy.get("pause_duration_seconds", 0.3)),
                    boundary_strategy=str(policy.get("boundary_strategy", "latent_overlap_then_equal_power_crossfade")),
                    effective_boundary_strategy=policy.get("effective_boundary_strategy"),
                    boundary_strategy_locked=policy.get("boundary_strategy_locked", False),
                    pause_sample_count=status.get("pause_sample_count"),
                    boundary_sample_count=status.get("boundary_sample_count"),
                    edge_status=status.get("edge_status", "ready"),
                    edge_version=int(status.get("edge_version", 1)),
                )
            )
        groups = [SegmentGroup.model_validate(item) for item in config.get("groups", []) if isinstance(item, dict)]
        profiles = [RenderProfile.model_validate(item) for item in config.get("render_profiles", []) if isinstance(item, dict)]
        bindings = [VoiceBinding.model_validate(item) for item in config.get("voice_bindings", []) if isinstance(item, dict)]
        return DocumentSnapshot(
            snapshot_id=str(raw["snapshot_id"]),
            document_id=document_id,
            snapshot_kind="head" if raw.get("kind") == "head" else "baseline" if raw.get("kind") == "baseline" else "staging",
            document_version=int(raw.get("revision", raw.get("document_version", 0))),
            segment_ids=[item.segment_id for item in segments],
            edge_ids=[item.edge_id for item in edges],
            block_ids=list(config.get("block_ids") or []),
            groups=groups,
            render_profiles=profiles,
            voice_bindings=bindings,
            default_render_profile_id=config.get("default_render_profile_id"),
            default_voice_binding_id=config.get("default_voice_binding_id"),
            composition_manifest_id=config.get("composition_manifest_id"),
            playback_map_version=config.get("playback_map_version"),
            timeline_manifest_id=config.get("timeline_manifest_id"),
            **({"created_at": raw["created_at"]} if raw.get("created_at") else {}),
            segments=segments,
            edges=edges,
        )

    def _try_relocate_model_by_hashes(
        self,
        catalog: object,
        identity: dict[str, Any],
    ) -> tuple[object, object | None] | None:
        gpt_hash = str(identity.get("gpt_content_sha256") or "").strip()
        sovits_hash = str(identity.get("sovits_content_sha256") or "").strip()
        if not gpt_hash or not sovits_hash or not hasattr(catalog, "list_tree"):
            return None
        try:
            tree = catalog.list_tree()
        except Exception:
            return None
        preset_id = identity.get("preset_id")
        for item in tree:
            model = getattr(item, "model", None)
            if model is None:
                continue
            if getattr(model, "version_status", "active") in {"incompatible", "failed", "missing", "stale"}:
                continue
            if (
                getattr(model, "gpt_content_sha256", "") != gpt_hash
                or getattr(model, "sovits_content_sha256", "") != sovits_hash
            ):
                continue
            gpt_hint = getattr(model, "gpt_path_hint", "")
            sovits_hint = getattr(model, "sovits_path_hint", "")
            if not gpt_hint or not sovits_hint or not Path(gpt_hint).is_file() or not Path(sovits_hint).is_file():
                continue
            try:
                if self._file_sha256(gpt_hint) != gpt_hash or self._file_sha256(sovits_hint) != sovits_hash:
                    continue
            except OSError:
                continue
            presets = list(getattr(item, "presets", ()) or ())
            matched_preset = next(
                (p for p in presets if preset_id and getattr(p, "preset_id", None) == preset_id
                 and getattr(p, "preset_revision", None) == identity.get("preset_revision")
                 and getattr(p, "model_revision", None) == getattr(model, "model_revision", None)),
                None,
            )
            if matched_preset is None:
                continue
            return model, matched_preset
        return None

    def _apply_model_resolution(self, data: dict[str, Any]) -> dict[str, Any]:
        project = data.get("project")
        if not isinstance(project, dict):
            return data
        prior_diagnostics = project.get("diagnostics_json", project.get("diagnostics", {})) or {}
        unverified_archive = prior_diagnostics.get("code") == "MODEL_IDENTITY_UNVERIFIED"
        if not unverified_archive:
            self._resolve_project_model_identity(data)
        else:
            project["model_resolution_status"] = "read_only_degraded"
            project["diagnostics_json"] = dict(prior_diagnostics)
        failures: list[dict[str, Any]] = []
        relocations: list[dict[str, Any]] = []
        preset_resolution_map: dict[str, dict[str, Any]] = {}
        identity_keys = ("model_id", "model_revision", "preset_id", "preset_revision")
        for raw in data.get("snapshots", []):
            config = raw.get("config_json", raw.get("config", {})) or {}
            bindings = {b.get("voice_binding_id"): b for b in config.get("voice_bindings", [])}
            groups = {g.get("group_id"): g for g in config.get("groups", [])}
            used: dict[str, dict[str, Any]] = {}
            default_id = config.get("default_voice_binding_id")
            if default_id:
                used[str(default_id)] = bindings.get(default_id, {})
            for segment in raw.get("segments", []):
                projection = segment.get("binding_json", segment.get("binding", {})) or {}
                group = groups.get(segment.get("group_id"), {})
                binding_id = projection.get("voice_binding_id") or group.get("voice_binding_id") or config.get("default_voice_binding_id")
                binding = bindings.get(binding_id) if binding_id else projection
                if not isinstance(binding, dict) or not all(isinstance(binding.get(k), str) and binding[k].strip() for k in identity_keys):
                    failures.append({"snapshot_id": raw.get("snapshot_id"), "segment_id": segment.get("segment_id"), "code": "MODEL_IDENTITY_UNVERIFIED"})
                    continue
                used[str(binding_id or segment.get("segment_id"))] = binding
            # Validate group bindings even when the group is currently empty.
            for group in groups.values():
                binding_id = group.get("voice_binding_id") or config.get("default_voice_binding_id")
                if binding_id:
                    used[str(binding_id)] = bindings.get(binding_id, {})
            for binding_id, binding in used.items():
                identity = {key: binding.get(key) for key in identity_keys}
                hashes = str(identity.get("model_revision") or "").split(":")
                if len(hashes) == 2 and all(len(h) == 64 for h in hashes):
                    identity.update(gpt_content_sha256=hashes[0], sovits_content_sha256=hashes[1])
                if not all(isinstance(identity.get(k), str) and identity[k].strip() for k in identity_keys):
                    failures.append({"snapshot_id": raw.get("snapshot_id"), "binding_id": binding_id, "code": "MODEL_IDENTITY_UNVERIFIED"})
                    continue
                probe = {
                    "project": {"model_identity": identity},
                    "assets": data.get("assets", []),
                    "references": data.get("references", data.get("reference_entries", [])),
                }
                self._resolve_project_model_identity(probe)
                resolved = probe["project"]
                diagnostic = resolved.get("diagnostics_json", {})
                if resolved.get("model_resolution_status", "exact") != "exact":
                    failures.append({"snapshot_id": raw.get("snapshot_id"), "binding_id": binding_id, **diagnostic})
                else:
                    preset_status = str(diagnostic.get("preset_resolution_status") or "matched")
                    preset_resolution_map[binding_id] = {
                        "status": preset_status,
                        "model_id": binding.get("model_id"),
                        "model_revision": binding.get("model_revision"),
                        "preset_id": binding.get("preset_id"),
                        "preset_revision": binding.get("preset_revision"),
                    }
                if diagnostic.get("code") == "MODEL_RELOCATED":
                    previous = dict(identity)
                    previous_model_key = binding.get("model_id") or binding.get("model_key")
                    binding.update(model_id=diagnostic["relocated_model_id"], model_key=diagnostic["relocated_model_id"],
                                   model_revision=diagnostic["model_revision"], preset_id=diagnostic["preset_id"],
                                   preset_revision=diagnostic["preset_revision"],
                                   gpt_path=diagnostic["path_hint"]["gpt"], sovits_path=diagnostic["path_hint"]["sovits"])
                    relocations.append({"snapshot_id": raw.get("snapshot_id"), "binding_id": binding_id, "original_identity": previous, **diagnostic})
                    # Reference overrides are keyed by voice/model identity.
                    # Move the key with the verified model alias, preserving
                    # the frozen audio/text/language triple unchanged.
                    from backend.app.services.reference_binding import build_binding_key
                    old_key = build_binding_key(voice_id=binding.get("voice_id", ""), model_key=previous_model_key or "")
                    new_key = build_binding_key(voice_id=binding.get("voice_id", ""), model_key=binding["model_id"])
                    for profile in config.get("render_profiles", []):
                        overrides = profile.get("reference_overrides_by_binding", {}) or {}
                        if old_key in overrides and old_key != new_key:
                            if new_key in overrides and overrides[new_key] != overrides[old_key]:
                                failures.append({"snapshot_id": raw.get("snapshot_id"), "binding_id": binding_id, "code": "MODEL_REFERENCE_CONFLICT"})
                            else:
                                overrides[new_key] = overrides.pop(old_key)
            # Keep effective projections consistent with executable configuration.
            for segment in raw.get("segments", []):
                key = "binding_json" if "binding_json" in segment else "binding"
                projection = segment.get(key, {}) or {}
                group = groups.get(segment.get("group_id"), {})
                binding_id = projection.get("voice_binding_id") or group.get("voice_binding_id") or config.get("default_voice_binding_id")
                if binding_id in bindings:
                    segment[key] = {**projection, **{k: bindings[binding_id].get(k) for k in identity_keys}}
            for group in raw.get("groups", []):
                key = "binding_json" if "binding_json" in group else "binding"
                configured = groups.get(group.get("group_id"), {})
                binding_id = configured.get("voice_binding_id") or config.get("default_voice_binding_id")
                if binding_id in bindings:
                    group[key] = {**(group.get(key) or {}), **{k: bindings[binding_id].get(k) for k in identity_keys}}
        status = str(project.get("model_resolution_status", "exact"))
        diagnostics = dict(project.get("diagnostics_json", {}))
        if failures:
            status = "incompatible" if status == "incompatible" else "read_only_degraded"
            diagnostics.update(binding_failures=failures)
            if diagnostics.get("code") != "MODEL_IDENTITY_UNVERIFIED":
                diagnostics["code"] = "MODEL_IDENTITY_UNVERIFIED" if any(f["code"] == "MODEL_IDENTITY_UNVERIFIED" for f in failures) else failures[0]["code"]
        if relocations:
            diagnostics["binding_relocations"] = relocations
        if preset_resolution_map:
            diagnostics["preset_resolution_map"] = preset_resolution_map
        project["model_resolution_status"] = status
        project["diagnostics_json"] = diagnostics
        project["capability"] = self.capability_for_status(status)
        self.current_model_resolution_status = status
        self.current_capability = project["capability"]
        self.last_model_diagnostics = diagnostics
        return data

    def _has_frozen_preset_snapshot(self, data: dict[str, Any], identity: dict[str, Any]) -> bool:
        preset_rev = str(identity.get("preset_revision") or "").strip()
        if not preset_rev:
            return False
        store = self._asset_store
        if store is not None and hasattr(store, "assets_root"):
            if load_workspace_preset_snapshot(Path(store.assets_root), preset_rev) is not None:
                return True
        assets_by_id = {
            str(item.get("asset_id")): item
            for item in data.get("assets", [])
            if isinstance(item, dict) and item.get("asset_id")
        }
        for ref in data.get("references", data.get("reference_entries", [])):
            if not isinstance(ref, dict):
                continue
            ref_id = str(ref.get("reference_id") or "")
            if not ref_id.startswith("preset-speaker-"):
                continue
            meta = ref.get("metadata_json", ref.get("metadata", {}))
            if not isinstance(meta, dict):
                meta = {}
            if str(meta.get("preset_revision") or "") != preset_rev:
                continue
            audio_asset = assets_by_id.get(str(ref.get("audio_asset_id") or ""))
            if not isinstance(audio_asset, dict) or not int(audio_asset.get("ready", 0)) or not audio_asset.get("blob_sha256"):
                continue
            lang = str(ref.get("language") or "").strip()
            text_val = str(meta.get("reference_text") or "").strip()
            text_asset = assets_by_id.get(str(meta.get("text_asset_id") or ""))
            has_text = bool(text_val) or (
                isinstance(text_asset, dict)
                and bool(int(text_asset.get("ready", 0)))
                and bool(text_asset.get("blob_sha256"))
            )
            if lang and has_text:
                return True
        return False

    def _verify_catalog_model_only(
        self,
        catalog: object,
        identity: dict[str, Any],
    ) -> tuple[object | None, str | None, str | None]:
        model_id = str(identity.get("model_id") or "").strip()
        model_rev = str(identity.get("model_revision") or "").strip()
        if not model_id or model_id == "gpt-sovits-v2":
            return None, "read_only_degraded", "MODEL_IDENTITY_UNVERIFIED"
        if not hasattr(catalog, "get_model"):
            return None, "read_only_degraded", "MODEL_MISSING"
        try:
            model = catalog.get_model(model_id)
        except LookupError:
            return None, "read_only_degraded", "MODEL_MISSING"
        version_status = getattr(model, "version_status", "supported")
        if version_status in {"missing", "stale"}:
            return None, "read_only_degraded", "MODEL_MISSING"
        if version_status == "incompatible":
            return None, "incompatible", "MODEL_INCOMPATIBLE"
        if version_status == "failed":
            return None, "read_only_degraded", "MODEL_INCOMPATIBLE"
        if model_rev and getattr(model, "model_revision", "") != model_rev:
            return None, "read_only_degraded", "MODEL_REVISION_MISMATCH"
        model_paths = [
            getattr(model, "gpt_path_hint", ""),
            getattr(model, "sovits_path_hint", ""),
        ]
        if any(path and not Path(path).is_file() for path in model_paths):
            return None, "read_only_degraded", "MODEL_MISSING"
        expected_hashes = {
            "gpt_content_sha256": getattr(model, "gpt_content_sha256", ""),
            "sovits_content_sha256": getattr(model, "sovits_content_sha256", ""),
        }
        stored_hashes = {
            key: str(identity.get(key, ""))
            for key in expected_hashes
            if identity.get(key)
        }
        if stored_hashes and any(stored_hashes[k] != expected_hashes[k] for k in stored_hashes):
            return None, "read_only_degraded", "MODEL_INCOMPATIBLE"
        for key, path in zip(("gpt_content_sha256", "sovits_content_sha256"), model_paths):
            if not path or not expected_hashes[key]:
                continue
            try:
                if self._file_sha256(path) != expected_hashes[key]:
                    return None, "read_only_degraded", "MODEL_INCOMPATIBLE"
            except OSError:
                return None, "read_only_degraded", "MODEL_MISSING"
        return model, None, None

    def _resolve_project_model_identity(self, data: dict[str, Any]) -> dict[str, Any]:
        project = data.get("project")
        if not isinstance(project, dict):
            return data
        status = str(project.get("model_resolution_status", "exact"))
        identity = project.get("model_identity_json", project.get("model_identity", {}))
        identity = identity if isinstance(identity, dict) else {}
        model_id = str(identity.get("model_id", "")).strip()
        catalog = self._model_catalog
        diagnostics = project.get("diagnostics_json", project.get("diagnostics", {}))
        diagnostics = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        # A runtime adapter name cannot prove which weights produced saved audio.
        identity_keys = ("model_id", "model_revision", "preset_id", "preset_revision")
        has_audio = any(str(a.get("kind")) in {"formal", "boundary", "block"} for a in data.get("assets", []))
        if (model_id == "gpt-sovits-v2" or (status == "exact" and has_audio and not all(identity.get(key) for key in identity_keys))):
            project["model_resolution_status"] = "read_only_degraded"
            project["diagnostics_json"] = {
                **diagnostics,
                "code": "MODEL_IDENTITY_UNVERIFIED",
                "model_id": model_id,
            }
            project["capability"] = self.capability_for_status("read_only_degraded")
            self.current_model_resolution_status = "read_only_degraded"
            self.current_capability = project["capability"]
            self.last_model_diagnostics = project["diagnostics_json"]
            return data
        if not model_id or catalog is None:
            project["capability"] = self.capability_for_status(status)
            self.current_model_resolution_status = status
            self.current_capability = project["capability"]
            self.last_model_diagnostics = diagnostics
            return data

        try:
            model, preset = catalog.resolve(
                model_id=model_id,
                model_revision=str(identity.get("model_revision", "")),
                preset_id=identity.get("preset_id"),
                preset_revision=str(identity.get("preset_revision", "")),
            )
        except (LookupError, ValueError) as exc:
            verified_model, _err_status, _err_code = self._verify_catalog_model_only(catalog, identity)
            if verified_model is not None and self._has_frozen_preset_snapshot(data, identity):
                preset_status = "preset_missing_using_snapshot"
                if hasattr(catalog, "get_preset"):
                    try:
                        catalog.get_preset(model_id, str(identity.get("preset_id") or ""))
                        preset_status = "preset_modified_using_snapshot"
                    except (LookupError, ValueError):
                        preset_status = "preset_missing_using_snapshot"
                status = "exact"
                diagnostics.update(
                    {
                        "code": "MODEL_RESOLVED",
                        "model_id": getattr(verified_model, "model_id", model_id),
                        "model_revision": getattr(verified_model, "model_revision", identity.get("model_revision", "")),
                        "preset_id": identity.get("preset_id"),
                        "preset_revision": identity.get("preset_revision", ""),
                        "preset_resolution_status": preset_status,
                        "capabilities": list(getattr(verified_model, "capabilities", ())),
                    }
                )
            elif isinstance(exc, LookupError):
                relocated = self._try_relocate_model_by_hashes(catalog, identity)
                if relocated is not None:
                    relocated_model, relocated_preset = relocated
                    status = "exact"
                    diagnostics.update(
                        {
                            "code": "MODEL_RELOCATED",
                            "model_id": model_id,
                            "relocated_model_id": getattr(relocated_model, "model_id", model_id),
                            "model_revision": getattr(relocated_model, "model_revision", identity.get("model_revision")),
                            "preset_revision": getattr(relocated_preset, "preset_revision", None),
                            "path_hint": {
                                "gpt": getattr(relocated_model, "gpt_path_hint", ""),
                                "sovits": getattr(relocated_model, "sovits_path_hint", ""),
                            },
                            "preset_id": getattr(relocated_preset, "preset_id", identity.get("preset_id")),
                            "capabilities": list(getattr(relocated_model, "capabilities", ())),
                        }
                    )
                else:
                    status = "read_only_degraded"
                    diagnostics.update({"code": "MODEL_MISSING", "message": str(exc), "model_id": model_id})
            else:
                status = "read_only_degraded"
                code = "MODEL_INCOMPATIBLE"
                relocated = None
                try:
                    model_record = catalog.get_model(model_id)
                    version_status = getattr(model_record, "version_status", "")
                    if version_status in {"missing", "stale"}:
                        code = "MODEL_MISSING"
                        relocated = self._try_relocate_model_by_hashes(catalog, identity)
                    elif version_status == "incompatible":
                        status = "incompatible"
                        code = "MODEL_INCOMPATIBLE"
                    elif version_status != "failed":
                        code = "MODEL_REVISION_MISMATCH"
                except LookupError:
                    code = "MODEL_MISSING"
                diagnostics.update({"code": code, "message": str(exc), "model_id": model_id})
                if relocated is not None:
                    relocated_model, relocated_preset = relocated
                    status = "exact"
                    diagnostics.update({
                        "code": "MODEL_RELOCATED", "model_id": model_id,
                        "relocated_model_id": relocated_model.model_id,
                        "model_revision": relocated_model.model_revision,
                        "preset_id": relocated_preset.preset_id,
                        "preset_revision": relocated_preset.preset_revision,
                        "path_hint": {"gpt": relocated_model.gpt_path_hint, "sovits": relocated_model.sovits_path_hint},
                    })
        else:
            model_paths = [
                getattr(model, "gpt_path_hint", ""),
                getattr(model, "sovits_path_hint", ""),
            ]
            missing_paths = [path for path in model_paths if path and not Path(path).is_file()]
            expected_hashes = {
                "gpt_content_sha256": getattr(model, "gpt_content_sha256", ""),
                "sovits_content_sha256": getattr(model, "sovits_content_sha256", ""),
            }
            stored_hashes = {
                key: str(identity.get(key, ""))
                for key in expected_hashes
                if identity.get(key)
            }
            actual_hashes: dict[str, str] = {}
            unreadable_paths: list[str] = []
            for key, path in zip(("gpt_content_sha256", "sovits_content_sha256"), model_paths):
                if not path or not Path(path).is_file():
                    continue
                try:
                    actual_hashes[key] = self._file_sha256(path)
                except OSError:
                    unreadable_paths.append(path)
            if missing_paths or unreadable_paths:
                relocated = self._try_relocate_model_by_hashes(catalog, identity)
                if relocated is not None:
                    relocated_model, relocated_preset = relocated
                    status = "exact"
                    diagnostics.update(
                        {
                            "code": "MODEL_RELOCATED",
                            "model_id": model_id,
                            "relocated_model_id": getattr(relocated_model, "model_id", model_id),
                            "model_revision": getattr(relocated_model, "model_revision", identity.get("model_revision")),
                            "preset_revision": getattr(relocated_preset, "preset_revision", None),
                            "path_hint": {
                                "gpt": getattr(relocated_model, "gpt_path_hint", ""),
                                "sovits": getattr(relocated_model, "sovits_path_hint", ""),
                            },
                            "preset_id": getattr(relocated_preset, "preset_id", identity.get("preset_id")),
                            "capabilities": list(getattr(relocated_model, "capabilities", ())),
                        }
                    )
                else:
                    status = "read_only_degraded"
                    diagnostics.update({"code": "MODEL_MISSING", "message": "catalog model path is missing", "model_id": model_id})
            elif (
                stored_hashes and any(stored_hashes[key] != value for key, value in expected_hashes.items() if key in stored_hashes)
            ) or (
                actual_hashes and any(actual_hashes[key] != value for key, value in expected_hashes.items() if value and key in actual_hashes)
            ):
                status = "read_only_degraded"
                diagnostics.update({"code": "MODEL_INCOMPATIBLE", "message": "catalog content hash differs", "model_id": model_id})
            else:
                status = "exact"
                diagnostics.update({
                    "code": "MODEL_RESOLVED",
                    "model_id": getattr(model, "model_id", model_id),
                    "model_revision": getattr(model, "model_revision", identity.get("model_revision", "")),
                    "preset_id": getattr(preset, "preset_id", identity.get("preset_id")),
                    "preset_revision": getattr(preset, "preset_revision", identity.get("preset_revision", "")),
                    "preset_resolution_status": "matched",
                    "capabilities": list(getattr(model, "capabilities", ())),
                })
        if status == "exact" and isinstance(identity.get("used_models"), list):
            for used_model in identity["used_models"]:
                if not isinstance(used_model, dict):
                    continue
                _, err_status, err_code = self._verify_catalog_model_only(catalog, used_model)
                if err_status is not None:
                    status = err_status
                    diagnostics.update(
                        {
                            "code": err_code or "MODEL_MISSING",
                            "model_id": used_model.get("model_id"),
                            "message": f"Required model '{used_model.get('model_id')}' is unavailable.",
                        }
                    )
                    break
        project["model_resolution_status"] = status
        project["diagnostics_json"] = diagnostics
        project["capability"] = self.capability_for_status(status)
        self.current_model_resolution_status = status
        self.current_capability = project["capability"]
        self.last_model_diagnostics = diagnostics
        return data

    @staticmethod
    def _file_sha256(raw_path: str) -> str:
        digest = hashlib.sha256()
        with Path(raw_path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def import_legacy_session(
        self, session_db: str | Path, *, project_id: str | None = None
    ) -> Path:
        with self._lifecycle_change():
            return self._import_legacy_locked(session_db, project_id=project_id)

    def _import_legacy_locked(self, session_db: str | Path, *, project_id: str | None = None) -> Path:
        source = Path(session_db).resolve()
        if source.name != "session.db" or not source.is_file():
            raise ValueError("legacy session.db required")
        payload = self._apply_model_resolution(
            self._read_legacy_payload(source, project_id=project_id)
        )
        self._validate_snapshots_convertible(payload)
        root = self.create_workspace(project_id=payload["project"]["project_id"])
        payload["project"]["workspace_id"] = self.workspace_id
        self._materialize_assets(payload, root)
        self._install_edit_session_state(payload)
        status = str(payload.get("project", {}).get("model_resolution_status", "exact"))
        self.current_model_resolution_status = status
        self.current_capability = self.capability_for_status(status)
        self.last_model_diagnostics = dict(payload.get("project", {}).get("diagnostics_json") or {})
        self._write_install_file(root / "legacy.session.db", source.read_bytes())
        workspace_meta = json.loads((root / "workspace.json").read_text(encoding="utf-8"))
        workspace_meta["last_save_revision"] = int(payload["project"].get("save_revision", 0))
        workspace_meta["model_resolution_status"] = status
        self._write_install_file(root / "workspace.json", json.dumps(workspace_meta, sort_keys=True).encode("utf-8"))
        self.mark_dirty(True)
        return root

    @staticmethod
    def _read_legacy_payload(source: Path, *, project_id: str | None) -> dict[str, Any]:
        """Convert the stable legacy repository tables into a v1 payload."""
        with sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"snapshots", "segments", "edges"}
            if not required <= tables:
                raise ValueError("legacy session.db missing required snapshot tables")
            active = None
            if "active_session" in tables:
                row = conn.execute("SELECT payload FROM active_session WHERE singleton_key='active'").fetchone()
                active = json.loads(row[0]) if row else None
            snapshot_rows = conn.execute("SELECT snapshot_id,document_id,document_version,created_at,payload FROM snapshots").fetchall()
            if not snapshot_rows:
                raise ValueError("legacy session.db has no snapshots")
            document_id = project_id or str((active or {}).get("document_id") or snapshot_rows[0]["document_id"])
            snapshots: list[dict[str, Any]] = []
            for row in snapshot_rows:
                raw = json.loads(row["payload"])
                kind = str(raw.get("snapshot_kind", "head"))
                kind = {"staging": "working"}.get(kind, kind)
                if kind not in {"head", "baseline", "working"}:
                    kind = "working"
                segments = [json.loads(item[0]) for item in conn.execute("SELECT payload FROM segments WHERE snapshot_id=? ORDER BY order_key", (row["snapshot_id"],))]
                edges = [json.loads(item[0]) for item in conn.execute("SELECT payload FROM edges WHERE snapshot_id=? ORDER BY edge_order_key", (row["snapshot_id"],))]
                raw.update({"snapshot_id": row["snapshot_id"], "kind": kind, "revision": row["document_version"], "created_at": row["created_at"], "segments": segments, "edges": edges, "groups": raw.get("groups", [])})
                raw["config"] = {key: raw[key] for key in (
                    "block_ids", "timeline_manifest_id", "composition_manifest_id", "groups", "render_profiles",
                    "voice_bindings", "default_render_profile_id", "default_voice_binding_id",
                ) if key in raw} | dict(raw.get("config", {}))
                if segments and any(
                    "stem" in segment or "raw_text" in segment or isinstance(segment.get("text"), str)
                    for segment in segments
                ):
                    # Native repository rows use top-level domain fields, not .neo text/binding JSON.
                    upgrader = EditSessionRepository(db_file=source)
                    domain = dict(raw)
                    domain.update(document_id=row["document_id"], document_version=row["document_version"],
                                  snapshot_kind="staging" if kind == "working" else kind,
                                  segment_ids=[item["segment_id"] for item in segments],
                                  edge_ids=[item["edge_id"] for item in edges])
                    snapshot = DocumentSnapshot.model_validate(upgrader._upgrade_snapshot_payload(domain))
                    converted = ProjectSessionService._snapshot_to_payload(snapshot)
                    converted.pop("_asset_refs", None)
                    # Legacy asset enumeration below still needs domain IDs.
                    converted.update(block_ids=list(snapshot.block_ids), timeline_manifest_id=snapshot.timeline_manifest_id,
                                     composition_manifest_id=snapshot.composition_manifest_id)
                    raw = converted
                snapshots.append(raw)
            snapshots = [item for item in snapshots if next((r["document_id"] for r in snapshot_rows if r["snapshot_id"] == item["snapshot_id"]), document_id) == (active or {}).get("document_id", document_id)]
            if not snapshots:
                raise ValueError("legacy active document has no snapshots")
            head = (active or {}).get("head_snapshot_id") or next((item["snapshot_id"] for item in snapshots if item["kind"] == "head"), snapshots[-1]["snapshot_id"])
            baseline = (active or {}).get("baseline_snapshot_id") or next((item["snapshot_id"] for item in snapshots if item["kind"] == "baseline"), None)
            assets, blobs, asset_refs = ProjectSessionService._read_legacy_assets(source.parent / "assets", snapshots)
            for asset_ref in asset_refs:
                asset_ref["owner_id"] = document_id
            timeline_id = next((item.get("timeline_manifest_id") for item in snapshots if item["snapshot_id"] == head), None)
            checkpoint = None
            if "checkpoints" in tables:
                row = conn.execute(
                    "SELECT payload FROM checkpoints WHERE document_id=? ORDER BY updated_at DESC,checkpoint_id DESC LIMIT 1",
                    ((active or {}).get("document_id", document_id),),
                ).fetchone()
                if row:
                    checkpoint = CheckpointState.model_validate_json(row[0])
                    if {checkpoint.head_snapshot_id, checkpoint.working_snapshot_id} - {item["snapshot_id"] for item in snapshots}:
                        raise NeoClosureError("Legacy checkpoint snapshot is missing")
                    checkpoint = checkpoint.model_copy(update={"document_id": document_id})
                    cp_bytes = checkpoint.model_dump_json().encode("utf-8")
                    digest = sha256_bytes(cp_bytes)
                    asset_id = f"checkpoint-{checkpoint.checkpoint_id}"
                    assets.append({"asset_id": asset_id, "kind": "checkpoint", "role": "checkpoint", "ready": 1,
                                   "blob_sha256": digest, "media_type": "application/json", "codec": "json", "byte_count": len(cp_bytes)})
                    blobs.append({"sha256": digest, "data": cp_bytes})
                    asset_refs.append({"owner_type": "project", "owner_id": document_id, "asset_id": asset_id, "purpose": "checkpoint"})
            references: dict[str, dict[str, Any]] = {}
            reference_assets: dict[str, dict[str, Any]] = {}
            for snapshot in snapshots:
                for profile in snapshot.get("config", {}).get("render_profiles", []):
                    for binding_key, override in profile.get("reference_overrides_by_binding", {}).items():
                        reference_id = override.get("session_reference_asset_id")
                        if not reference_id:
                            continue
                        reference_id = ProjectSessionService._validate_logical_id(str(reference_id), "reference asset id")
                        source_document_id = str((active or {}).get("document_id") or document_id)
                        local_root = source.parent / "assets" / "references" / source_document_id / reference_id
                        roots = [local_root]
                        raw_path = Path(str(override.get("reference_audio_path") or ""))
                        # Old repositories may retain the original managed-reference
                        # root after a user copies session.db and formal assets.
                        if (raw_path.is_absolute() and raw_path.parent.name == reference_id
                                and raw_path.parent.parent.name == source_document_id
                                and raw_path.parent.parent.parent.name == "references"):
                            roots.append(raw_path.parent)
                        root = next((item for item in roots if (item / "metadata.json").is_file()), local_root)
                        metadata_file = root / "metadata.json"
                        data = None
                        metadata = dict(override)
                        if metadata_file.is_file():
                            if root.is_symlink() or metadata_file.is_symlink():
                                raise NeoClosureError("Legacy reference must be a regular managed asset")
                            reference_metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
                            if (reference_metadata.get("reference_asset_id") != reference_id
                                    or reference_metadata.get("session_id") != source_document_id):
                                raise NeoClosureError("Legacy reference metadata identity does not match")
                            audio_file = next((root / f"audio{ext}" for ext in (".wav", ".mp3", ".flac") if (root / f"audio{ext}").is_file()), None)
                            if audio_file is not None:
                                if audio_file.is_symlink():
                                    raise NeoClosureError("Legacy reference audio must be a regular file")
                                data = audio_file.read_bytes()
                                if reference_metadata.get("audio_fingerprint") != sha256_bytes(data):
                                    raise NeoHashMismatchError("Legacy reference audio fingerprint does not match")
                                metadata.update(reference_metadata, audio_suffix=audio_file.suffix)
                        metadata.update(reference_asset_id=reference_id, session_id=document_id)
                        asset_id = f"reference-audio-{reference_id}"
                        digest = sha256_bytes(data) if data is not None else None
                        if asset_id not in reference_assets:
                            reference_assets[asset_id] = {"asset_id": asset_id, "kind": "reference_audio", "role": "speaker",
                                "blob_sha256": digest, "media_type": ProjectSessionService._reference_media_type(metadata.get("audio_suffix", ".wav")),
                                "codec": "raw", "byte_count": len(data) if data is not None else 0, "ready": int(data is not None), "metadata": metadata}
                            if data is not None:
                                blobs.append({"sha256": digest, "data": data})
                        reference = references.setdefault(reference_id, {"reference_id": f"speaker-{reference_id}", "role": "speaker",
                            "audio_asset_id": asset_id, "text_hash": metadata.get("reference_text_fingerprint"),
                            "language": metadata.get("reference_language", ""), "source": "session_override",
                            "revision": snapshot.get("revision", 0), "status": "present" if data is not None else "missing",
                            "metadata": {**metadata, "binding_keys": []}})
                        if binding_key not in reference["metadata"]["binding_keys"]:
                            reference["metadata"]["binding_keys"].append(binding_key)
            assets.extend(reference_assets.values())
            for reference in references.values():
                asset_refs.append({"owner_type": "reference", "owner_id": reference["reference_id"], "asset_id": reference["audio_asset_id"], "purpose": "audio"})
            model_identity: dict[str, Any] = {}
            head_raw = next((item for item in snapshots if item["snapshot_id"] == head), snapshots[-1])
            bindings = head_raw.get("config", {}).get("voice_bindings", head_raw.get("voice_bindings"))
            if isinstance(bindings, list) and bindings and isinstance(bindings[0], dict):
                b0 = bindings[0]
                model_identity = {
                    "model_id": b0.get("model_id") or b0.get("model_key") or "",
                    "model_revision": b0.get("model_revision") or "",
                    "preset_id": b0.get("preset_id") or b0.get("voice_id"),
                    "preset_revision": b0.get("preset_revision") or "",
                }
            elif isinstance((active or {}).get("initialize_request"), dict):
                init_req = active["initialize_request"]
                if init_req.get("model_id"):
                    model_identity = {
                        "model_id": init_req.get("model_id") or "",
                        "model_revision": init_req.get("model_revision") or "",
                        "preset_id": init_req.get("preset_id") or init_req.get("voice_id"),
                        "preset_revision": init_req.get("preset_revision") or "",
                    }
            legacy_draft_payload: dict[str, Any] = {}
            init_req = (active or {}).get("initialize_request")
            if isinstance(init_req, dict):
                raw_source_text = init_req.get("raw_text")
                if isinstance(raw_source_text, str) and raw_source_text:
                    legacy_draft_payload["session_source_text"] = raw_source_text
                raw_text_language = init_req.get("text_language")
                if isinstance(raw_text_language, str) and raw_text_language:
                    legacy_draft_payload["session_text_language"] = raw_text_language
            return {
                "project": {
                    "project_id": document_id,
                    "head_snapshot_id": head,
                    "baseline_snapshot_id": baseline,
                    "timeline_manifest_id": timeline_id,
                    "checkpoint_partial_id": checkpoint.head_snapshot_id if checkpoint else None,
                    "checkpoint_working_id": checkpoint.working_snapshot_id if checkpoint else None,
                    "draft_payload": legacy_draft_payload,
                    "model_identity": model_identity,
                    "workspace_id": None,
                },
                "snapshots": snapshots,
                "assets": assets,
                "references": list(references.values()),
                "asset_refs": asset_refs,
                "blobs": blobs,
            }

    @staticmethod
    def _read_legacy_assets(assets_root: Path, snapshots: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Read only the asset layout owned by EditAssetStore; missing files stay pending."""
        specs: dict[str, tuple[str, str, str]] = {}
        for snapshot in snapshots:
            for asset in snapshot.pop("_assets", []):
                asset_id = str(asset["asset_id"])
                directory = {"boundary": "boundaries", "timeline": "timelines"}.get(asset["kind"], "segments")
                specs[asset_id] = (asset["kind"], directory, asset_id)
            for segment in snapshot.get("segments", []):
                asset_id = segment.get("render_asset_id") or segment.get("formal_asset_id")
                if asset_id:
                    specs[str(asset_id)] = ("formal", "segments", str(asset_id))
            for edge in snapshot.get("edges", []):
                asset_id = edge.get("asset_id") or edge.get("boundary_asset_id")
                if asset_id:
                    specs[str(asset_id)] = ("boundary", "boundaries", str(asset_id))
            for asset_id in snapshot.get("block_ids", []):
                # ``block`` is the legacy domain role, while the v1 container
                # kind is intentionally limited to the stable ``formal``
                # category.  Preserve the role so the importer does not
                # invent a new storage kind that ProjectStore cannot validate.
                specs[str(asset_id)] = ("formal", "blocks", str(asset_id))
            for key, kind, directory in (("composition_manifest_id", "formal", "compositions"), ("timeline_manifest_id", "timeline", "timelines")):
                if snapshot.get(key):
                    specs[str(snapshot[key])] = (kind, directory, str(snapshot[key]))
        assets: list[dict[str, Any]] = []
        blobs: list[dict[str, Any]] = []
        refs: list[dict[str, Any]] = []
        for asset_id, (kind, directory, leaf) in specs.items():
            root = assets_root / "formal" / directory / leaf
            audio_path = root / "audio.wav"
            json_path = root / ("manifest.json" if kind == "timeline" else "metadata.json")
            path = json_path if kind == "timeline" and json_path.is_file() else audio_path if audio_path.is_file() else None
            data = path.read_bytes() if path else b""
            digest = sha256_bytes(data) if path else None
            if path:
                blobs.append({"sha256": digest, "data": data})
            metadata: dict[str, Any] = {"legacy_path": str(path) if path else None}
            metadata_path = root / "metadata.json"
            if metadata_path.is_file() and not metadata_path.is_symlink():
                decoded_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if isinstance(decoded_metadata, dict):
                    metadata.update(decoded_metadata)
            role = {
                "blocks": "block",
                "compositions": "composition",
            }.get(directory, kind)
            assets.append({"asset_id": asset_id, "kind": kind, "role": role, "blob_sha256": digest, "media_type": "audio/wav" if path is audio_path else "application/json", "codec": "raw", "byte_count": len(data), "ready": int(path is not None), "metadata": metadata})
            refs.append({"owner_type": "project", "owner_id": "legacy", "asset_id": asset_id, "purpose": role})
        return assets, blobs, refs

    @contextmanager
    def gc_mutex(self) -> Iterator[None]:
        with self._gc_lock:
            yield
