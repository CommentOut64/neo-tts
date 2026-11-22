from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from backend.app.services.project_session_service import CaptureToken, ProjectSessionService
from backend.app.services.project_store import NeoError


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/projects", tags=["projects"])


def _service(request: Request) -> ProjectSessionService:
    service = getattr(request.app.state, "project_session_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="project storage is not initialized")
    catalog = getattr(request.app.state, "model_catalog", None)
    if catalog is not None:
        service.set_model_catalog(catalog)
    return service


def _summary(service: ProjectSessionService, *, root=None, project_id: str | None = None) -> dict[str, Any]:
    if root is None and service.workspace_id is None:
        return {
            "ok": True,
            "project_id": project_id,
            "workspace_id": None,
            "workspace_path": None,
            "target_path": None,
            "save_revision": 0,
            "dirty": False,
            "last_save_stale": getattr(service, "last_save_stale", False),
            "model_resolution_status": getattr(service, "current_model_resolution_status", "exact"),
            "capability": getattr(service, "current_capability", service.capability_for_status("exact")),
        }
    root = root or service.workspace_path
    metadata_path = root / "workspace.json"
    metadata: dict[str, Any] = {}
    if metadata_path.is_file():
        import json

        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    target_path = metadata.get("target_path")
    if not target_path and getattr(service, "target_path", None) is not None:
        target_path = str(service.target_path)
    return {
        "ok": True,
        "project_id": project_id or metadata.get("project_id"),
        "workspace_id": metadata.get("workspace_id", service.workspace_id),
        "workspace_path": str(root),
        "target_path": target_path,
        "save_revision": metadata.get("last_save_revision", 0),
        "dirty": metadata.get("dirty", False),
        "last_save_stale": getattr(service, "last_save_stale", False),
        "model_resolution_status": getattr(
            service,
            "current_model_resolution_status",
            metadata.get("model_resolution_status", "exact"),
        ),
        "capability": getattr(service, "current_capability", service.capability_for_status("exact")),
    }


def _request_id(request: Request) -> str:
    """Return a caller supplied trace id, or create one for this operation."""
    return request.headers.get("x-request-id") or uuid4().hex


def _safe_active_snapshot(request: Request) -> dict[str, Any]:
    service = getattr(request.app.state, "project_session_service", None)
    if service is not None:
        try:
            return _summary(service)
        except Exception:
            pass
    return {
        "project_id": None,
        "workspace_id": getattr(service, "workspace_id", None) if service is not None else None,
        "workspace_path": None,
        "target_path": None,
        "save_revision": 0,
        "dirty": False,
        "model_resolution_status": "exact",
        "capability": {
            "play": True,
            "export": True,
            "edit": True,
            "render": True,
            "boundary": True,
        },
    }


def _project_error_response(exc: Exception, request: Request) -> JSONResponse:
    """Map storage/validation failures to the S3 safe error envelope.

    The router deliberately does not expose exception reprs or tracebacks.  The
    stable fields are consumed by the desktop client and are kept identical for
    all project-file actions.
    """
    request_id = _request_id(request)
    if isinstance(exc, NeoError):
        code = exc.code
        if code == "READ_ONLY_DEGRADED":
            status_code, retryable, action, phase = 423, False, "save_as_or_resolve_model", "capability"
        elif code == "ACTIVE_JOB_CONFLICT":
            status_code, retryable, action, phase = 409, True, "wait_or_cancel_job", "lifecycle"
        elif code == "WORKSPACE_CREATE_FAILED":
            status_code, retryable, action, phase = 500, False, "retry_or_check_disk", "workspace"
        elif code == "DRAFT_FLUSH_FAILED":
            status_code, retryable, action, phase = 422, False, "retry_or_discard_draft", "draft"
        elif code in {"NEO_WRITE_BUSY", "NEO_TARGET_BUSY"}:
            status_code, retryable, action, phase = 409, True, "retry", "storage"
        else:
            status_code, retryable, action, phase = 422, False, "repair_project", "storage"
    elif isinstance(exc, FileNotFoundError):
        code, status_code, retryable, action, phase = "NEO_NOT_FOUND", 404, False, "choose_path", "storage"
    elif isinstance(exc, (KeyError, TypeError, ValueError)):
        code, status_code, retryable, action, phase = "PROJECT_INVALID_REQUEST", 400, False, "fix_request", "validation"
    else:
        code, status_code, retryable, action, phase = "NEO_STORAGE_ERROR", 500, False, "view_logs", "storage"
    message = str(exc) or code
    active_state = _safe_active_snapshot(request)
    logger.warning(
        "project_action_failed request_id=%s project_id=%s save_revision=%s phase=%s error_code=%s",
        request_id,
        active_state.get("project_id"),
        active_state.get("save_revision"),
        phase,
        code,
    )
    error = {
        "code": code,
        "phase": phase,
        "retryable": retryable,
        "action": action,
        "request_id": request_id,
        "message": message,
    }
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "project_id": active_state.get("project_id"),
            "workspace_id": active_state.get("workspace_id"),
            "workspace_path": active_state.get("workspace_path"),
            "target_path": active_state.get("target_path"),
            "save_revision": active_state.get("save_revision", 0),
            "dirty": active_state.get("dirty", False),
            "model_resolution_status": active_state.get("model_resolution_status", "exact"),
            "capability": active_state.get("capability"),
            # ``detail`` keeps compatibility with FastAPI HTTPException clients;
            # ``error`` is the S3 project-action envelope used by new clients.
            "detail": error,
            "error": error,
        },
    )


def _raise_project_error(exc: Exception, request: Request) -> JSONResponse:
    """Backward-compatible name used by route handlers."""
    return _project_error_response(exc, request)


@router.post("/new", status_code=status.HTTP_201_CREATED)
def create_project(body: dict[str, Any], request: Request):
    service = _service(request)
    try:
        service.assert_no_active_job()
        root = service.create_workspace(
            project_id=body.get("project_id"),
            workspace_id=body.get("workspace_id"),
        )
        return _summary(service, root=root, project_id=body.get("project_id"))
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.post("/open")
def open_project(body: dict[str, Any], request: Request):
    service = _service(request)
    try:
        data = service.open_project(body["path"])
        return {**_summary(service), "project": data["project"]}
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.post("/close")
def close_project(request: Request):
    service = _service(request)
    try:
        service.close_project()
        return _summary(service)
    except Exception as exc:
        return _raise_project_error(exc, request)


def _save(body: dict[str, Any], request: Request, *, require_target: bool) -> dict[str, Any]:
    service = _service(request)
    try:
        target = body.get("target")
        if require_target and not target:
            raise ValueError("target is required")
        token_payload = body.get("token")
        token = CaptureToken(**token_payload) if token_payload else None
        revision = service.save(body["payload"], token, target=target, force_partial=require_target)
        return {**_summary(service), "save_revision": revision}
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.post("/save")
def save_project(body: dict[str, Any], request: Request):
    return _save(body, request, require_target=False)


@router.post("/save-as")
def save_project_as(body: dict[str, Any], request: Request):
    return _save(body, request, require_target=True)


@router.post("/import-legacy", status_code=status.HTTP_201_CREATED)
def import_legacy(body: dict[str, Any], request: Request):
    service = _service(request)
    try:
        root = service.import_legacy_session(body["path"], project_id=body.get("project_id"))
        return _summary(service, root=root, project_id=body.get("project_id"))
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.get("/state")
def project_state(request: Request):
    service = _service(request)
    try:
        return _summary(service)
    except Exception as exc:
        return _raise_project_error(exc, request)
