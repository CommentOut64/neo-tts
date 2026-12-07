from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Request, status
from fastapi.responses import JSONResponse

from backend.app.services.project_library_service import ProjectLibraryService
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


def _library(request: Request) -> ProjectLibraryService:
    library = getattr(request.app.state, "project_library_service", None)
    if library is None:
        raise HTTPException(status_code=503, detail="project library is not initialized")
    return library


def _summary(service: ProjectSessionService, *, root=None, project_id: str | None = None) -> dict[str, Any]:
    if root is None and service.workspace_id is None:
        return {
            "ok": True,
            "project_id": project_id,
            "workspace_id": None,
            "workspace_path": None,
            "target_path": None,
            "display_name": None,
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
        "display_name": Path(target_path).stem if target_path else None,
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
        elif code == "NEO_STORAGE_ERROR":
            status_code, retryable, action, phase = 500, False, "view_logs", "storage"
        elif code == "PROJECT_RENAME_CONFLICT":
            status_code, retryable, action, phase = 409, False, "choose_name", "rename"
        elif code == "PROJECT_TARGET_CHANGED":
            status_code, retryable, action, phase = 409, True, "refresh_state", "rename"
        elif code == "PROJECT_NOT_SAVED":
            status_code, retryable, action, phase = 400, False, "save_first", "rename"
        elif code == "PROJECT_INVALID_NAME":
            status_code, retryable, action, phase = 400, False, "fix_request", "rename"
        elif code == "LIBRARY_DIR_NOT_FOUND":
            status_code, retryable, action, phase = 404, False, "choose_directory", "library"
        elif code == "LIBRARY_DIR_INVALID":
            status_code, retryable, action, phase = 400, False, "choose_directory", "library"
        elif code == "RECENT_ITEM_NOT_FOUND":
            status_code, retryable, action, phase = 404, False, "refresh_recent", "library"
        else:
            status_code, retryable, action, phase = 422, False, "repair_project", "storage"
    elif isinstance(exc, FileNotFoundError):
        code, status_code, retryable, action, phase = "NEO_NOT_FOUND", 404, False, "choose_path", "storage"
    elif isinstance(exc, (KeyError, TypeError, ValueError)):
        code, status_code, retryable, action, phase = "PROJECT_INVALID_REQUEST", 400, False, "fix_request", "validation"
    else:
        code, status_code, retryable, action, phase = "NEO_STORAGE_ERROR", 500, False, "view_logs", "storage"
    message = {
        "READ_ONLY_DEGRADED": "当前工程为只读状态，请另存归档副本或检查模型身份。",
        "ACTIVE_JOB_CONFLICT": "当前任务尚未结束，请等待完成或先暂停、取消任务。",
        "WORKSPACE_CREATE_FAILED": "无法创建工程工作区，请检查磁盘后重试。",
        "DRAFT_FLUSH_FAILED": "无法保存当前草稿，请重试或检查未应用修改。",
        "NEO_WRITE_BUSY": "工程文件正在被使用，请稍后重试。",
        "NEO_TARGET_BUSY": "保存目标正在被使用，请稍后重试或选择其他位置。",
        "NEO_NOT_FOUND": "所选工程文件不存在，请重新选择。",
        "NEO_UNSUPPORTED_VERSION": "该工程版本暂不受支持，请使用兼容版本打开。",
        "NEO_CORRUPT": "工程文件已损坏或无法读取，请选择有效工程或备份。",
        "NEO_SCHEMA_INVALID": "工程结构不完整，无法打开该文件。",
        "NEO_CLOSURE_BROKEN": "工程引用的材料不完整，请选择有效工程或备份。",
        "NEO_HASH_MISMATCH": "工程材料校验失败，请选择有效工程或备份。",
        "LIBRARY_DIR_NOT_FOUND": "工程目录不存在，请重新选择目录。",
        "LIBRARY_DIR_INVALID": "工程目录设置无效，请检查目录和扫描选项。",
        "RECENT_ITEM_NOT_FOUND": "最近工程记录不存在，请刷新列表。",
        "PROJECT_INVALID_REQUEST": "工程操作参数无效，请检查输入后重试。",
        "PROJECT_RENAME_CONFLICT": "同目录已存在该名称的工程，请使用其他名称。",
        "PROJECT_TARGET_CHANGED": "当前工程路径已变化，请刷新状态后重试。",
        "PROJECT_NOT_SAVED": "请先保存工程，再修改文件名。",
        "PROJECT_INVALID_NAME": "工程名称无效，请避免保留名称、特殊字符或末尾空格和句点。",
    }.get(code, "工程操作失败，请查看本地日志并检查磁盘状态。")
    active_state = _safe_active_snapshot(request)
    logger.warning(
        "project_action_failed request_id=%s project_id=%s save_revision=%s phase=%s error_code=%s",
        request_id,
        active_state.get("project_id"),
        active_state.get("save_revision"),
        phase,
        code,
        exc_info=(type(exc), exc, exc.__traceback__),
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
        root = service.new_project(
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


@router.post("/rename")
def rename_project(body: dict[str, Any], request: Request):
    service = _service(request)
    try:
        service.rename_project(body["name"], expected_target_path=body["expected_target_path"])
        return _summary(service)
    except Exception as exc:
        return _raise_project_error(exc, request)


def _save(body: dict[str, Any], request: Request, *, require_target: bool) -> dict[str, Any]:
    service = _service(request)
    try:
        target = body.get("target")
        if require_target and not target:
            raise ValueError("target is required")
        bind_target = bool(body.get("bind_target", False))
        token_payload = body.get("token")
        token = CaptureToken(**token_payload) if token_payload else None
        revision = service.save(
            body["payload"],
            token,
            target=target,
            force_partial=require_target,
            bind_target=bind_target,
        )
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
        summary = _summary(service)
        library = getattr(request.app.state, "project_library_service", None)
        if library is not None:
            config = library.get_config()
            summary["default_projects_dir"] = config["default_projects_dir"]
            summary["show_welcome_on_clean_start"] = config["show_welcome_on_clean_start"]
        return summary
    except Exception as exc:
        return _raise_project_error(exc, request)


def _active_target_path(request: Request) -> Path | None:
    service = getattr(request.app.state, "project_session_service", None)
    if service is None or service.workspace_id is None:
        return None
    return getattr(service, "target_path", None)


@router.get("/recent")
def list_recent_projects(
    request: Request,
    limit: int = 20,
    include_missing: bool = True,
):
    library = _library(request)
    try:
        return library.list_recent(
            active_target_path=_active_target_path(request),
            limit=limit,
            include_missing=include_missing,
        )
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.delete("/recent")
def remove_recent_project(
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
):
    library = _library(request)
    try:
        payload = body if isinstance(body, dict) else {}
        return library.remove_recent(
            path=payload.get("path"),
            remove_missing=payload.get("remove_missing", False),
        )
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.patch("/recent/pin")
def pin_recent_project(
    body: dict[str, Any],
    request: Request,
):
    library = _library(request)
    try:
        if "pinned" not in body:
            raise ValueError("pinned is required")
        return library.set_pinned(body["path"], body["pinned"])
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.get("/discover")
def discover_projects(
    request: Request,
    directory: str | None = None,
    depth: int | None = None,
    query: str | None = None,
):
    library = _library(request)
    try:
        return library.discover_projects(
            active_target_path=_active_target_path(request),
            directory=directory,
            depth=depth,
            query=query,
        )
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.get("/library-config")
def get_project_library_config(request: Request):
    library = _library(request)
    try:
        return {"ok": True, **library.get_config()}
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.put("/library-config")
def update_project_library_config(
    body: dict[str, Any],
    request: Request,
):
    library = _library(request)
    try:
        kwargs: dict[str, Any] = {}
        for key in (
            "default_projects_dir",
            "scan_dirs",
            "scan_depth",
            "show_welcome_on_clean_start",
        ):
            if key in body:
                kwargs[key] = body[key]
        return {"ok": True, **library.update_config(**kwargs)}
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.post("/reassign-model")
def reassign_project_model(
    body: dict[str, Any],
    request: Request,
):
    service = _service(request)
    try:
        if not isinstance(body, dict) or not str(body.get("model_id") or "").strip():
            raise ValueError("model_id is required")
        return service.reassign_model(
            model_id=str(body["model_id"]),
            preset_id=str(body["preset_id"]) if body.get("preset_id") is not None else None,
        )
    except Exception as exc:
        return _raise_project_error(exc, request)


@router.post("/reassign-model/smoke")
def verify_project_model_replacement_smoke(request: Request):
    service = _service(request)
    try:
        return service.verify_replacement_smoke()
    except Exception as exc:
        return _raise_project_error(exc, request)
