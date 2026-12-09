from __future__ import annotations

from collections.abc import Mapping
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.app.core.error_catalog import build_error_response, get_error_spec
from backend.app.core.logging import get_logger
from backend.app.inference.runtime_errors import map_runtime_error
from runtime.gsv import RuntimeFailure


class EditSessionNotFoundError(LookupError):
    pass


class ActiveRenderJobConflictError(RuntimeError):
    pass


class SnapshotStateError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class AssetNotFoundError(LookupError):
    pass


class AssetExpiredError(RuntimeError):
    pass


class InvalidRangeError(RuntimeError):
    pass


class ProjectReadOnlyError(PermissionError):
    code = "READ_ONLY_DEGRADED"


class ExportBlockedPendingRenderError(RuntimeError):
    code = "EXPORT_BLOCKED_PENDING_RENDER"

    def __init__(self, message: str, *, pending_segment_count: int = 0) -> None:
        super().__init__(message)
        self.pending_segment_count = pending_segment_count


def _request_id(request: Request) -> str:
    return (
        getattr(request.state, "request_id", None)
        or request.headers.get("x-request-id")
        or uuid4().hex
    )


def _action_for_http_status(status_code: int) -> str:
    if status_code in {400, 422}:
        return "fix_request"
    if status_code in {401, 403}:
        return "refresh_state"
    if status_code in {404, 409, 410, 423}:
        return "refresh_state"
    if status_code in {408, 429, 502, 503, 504}:
        return "retry"
    return "view_logs"


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    domain: str,
    request_id: str,
    phase: str | None = None,
    checkpoint: str | None = None,
    details: dict[str, object] | None = None,
    action: str | None = None,
    retryable: bool | None = None,
    extra: dict[str, object] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    payload = build_error_response(
        code=code,
        domain=domain,
        message=message,
        request_id=request_id,
        phase=phase,
        checkpoint=checkpoint,
        details=details,
        http_status=status_code,
        action=action or _action_for_http_status(status_code),
        retryable=retryable,
    )
    if extra:
        payload.update(extra)
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(RuntimeFailure)
    async def _gsv_runtime_error_handler(request: Request, exc: RuntimeFailure) -> JSONResponse:
        status, payload = map_runtime_error(exc.info, request_id=_request_id(request))
        get_logger("gsv_runtime").opt(exception=exc).error(
            "Runtime request failed request_id={} code={} checkpoint={}",
            payload["error"]["request_id"],
            exc.info.error_code,
            exc.info.checkpoint,
        )
        return JSONResponse(status_code=status, content=payload)

    @app.exception_handler(RequestValidationError)
    async def _request_validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        fields = []
        reasons = []
        for item in exc.errors():
            location = ".".join(str(part) for part in item.get("loc", ()) if part != "body")
            if location:
                fields.append(location)
            reason = item.get("msg")
            if isinstance(reason, str) and reason:
                reasons.append(reason)
        details: dict[str, object] = {}
        if fields:
            details["fields"] = ", ".join(fields[:8])
        if reasons:
            details["reason"] = "; ".join(reasons[:3])
        return _error_response(
            status_code=422,
            code="VALIDATION_FAILED",
            domain="validation",
            message="请求参数校验失败，请检查输入后重试。",
            request_id=_request_id(request),
            details=details or None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            code = str(detail.get("code") or f"HTTP_{exc.status_code}")
            message = str(detail.get("message") or detail.get("detail") or "请求失败。")
            details = {
                key: value
                for key, value in detail.items()
                if key not in {"code", "message", "detail"}
            }
            return _error_response(
                status_code=exc.status_code,
                code=code,
                domain=str(detail.get("domain") or "http"),
                message=message,
                request_id=_request_id(request),
                details=details or None,
                headers=exc.headers,
            )
        message = str(detail) if detail is not None else f"HTTP {exc.status_code}"
        return _error_response(
            status_code=exc.status_code,
            code=f"HTTP_{exc.status_code}",
            domain="http",
            message=message,
            request_id=_request_id(request),
            headers=exc.headers,
        )

    @app.exception_handler(EditSessionNotFoundError)
    async def _edit_session_not_found_handler(
        request: Request, exc: EditSessionNotFoundError
    ) -> JSONResponse:
        message = str(exc)
        is_render_job = "render job" in message.lower() or "export job" in message.lower()
        return _error_response(
            status_code=404,
            code="JOB_NOT_FOUND" if is_render_job else "SESSION_NOT_FOUND",
            domain="edit_session",
            message=message or "活动编辑会话不存在。",
            request_id=_request_id(request),
        )

    @app.exception_handler(AssetNotFoundError)
    async def _asset_not_found_handler(
        request: Request, exc: AssetNotFoundError
    ) -> JSONResponse:
        return _error_response(
            status_code=404,
            code="ASSET_NOT_FOUND",
            domain="edit_session",
            message=str(exc) or "音频资产不存在。",
            request_id=_request_id(request),
        )

    @app.exception_handler(AssetExpiredError)
    async def _asset_expired_handler(request: Request, exc: AssetExpiredError) -> JSONResponse:
        return _error_response(
            status_code=410,
            code="ASSET_EXPIRED",
            domain="edit_session",
            message=str(exc) or "音频资产已过期。",
            request_id=_request_id(request),
        )

    @app.exception_handler(InvalidRangeError)
    async def _invalid_range_handler(request: Request, exc: InvalidRangeError) -> JSONResponse:
        return _error_response(
            status_code=416,
            code="INVALID_RANGE",
            domain="edit_session",
            message=str(exc) or "请求的音频范围无效。",
            request_id=_request_id(request),
        )

    @app.exception_handler(ActiveRenderJobConflictError)
    async def _active_job_conflict_handler(
        request: Request, exc: ActiveRenderJobConflictError
    ) -> JSONResponse:
        return _error_response(
            status_code=409,
            code="ACTIVE_RENDER_JOB_CONFLICT",
            domain="edit_session",
            message=str(exc) or "已有渲染作业正在运行。",
            request_id=_request_id(request),
            retryable=True,
            action="wait_or_cancel_job",
        )

    @app.exception_handler(SnapshotStateError)
    async def _snapshot_state_error_handler(
        request: Request, exc: SnapshotStateError
    ) -> JSONResponse:
        return _error_response(
            status_code=409,
            code=exc.code or "STATE_REVISION_CONFLICT",
            domain="edit_session",
            message=str(exc) or "编辑状态版本冲突。",
            request_id=_request_id(request),
            action="refresh_state",
        )

    @app.exception_handler(ExportBlockedPendingRenderError)
    async def _export_blocked_pending_render_handler(
        request: Request, exc: ExportBlockedPendingRenderError
    ) -> JSONResponse:
        return _error_response(
            status_code=409,
            code=exc.code,
            domain="export",
            message=str(exc) or "存在尚未生成的音频段，暂时不能导出。",
            request_id=_request_id(request),
            details={"pending_segment_count": exc.pending_segment_count},
            action="update_audio",
            extra={"pending_segment_count": exc.pending_segment_count},
        )

    @app.exception_handler(ProjectReadOnlyError)
    async def _project_read_only_handler(
        request: Request, exc: ProjectReadOnlyError
    ) -> JSONResponse:
        return _error_response(
            status_code=423,
            code=exc.code,
            domain="project",
            message=str(exc) or "当前工程为只读状态。",
            request_id=_request_id(request),
            action="save_as_or_resolve_model",
        )

    @app.exception_handler(ValueError)
    async def _value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
        return _error_response(
            status_code=400,
            code="VALIDATION_FAILED",
            domain="validation",
            message=str(exc) or "请求参数无效。",
            request_id=_request_id(request),
        )

    @app.exception_handler(LookupError)
    async def _lookup_error_handler(request: Request, exc: LookupError) -> JSONResponse:
        return _error_response(
            status_code=404,
            code="HTTP_404",
            domain="http",
            message=str(exc) or "请求的资源不存在。",
            request_id=_request_id(request),
        )

    # Import locally so the core error handlers do not force the heavier service
    # modules to load while `create_app()` is being imported.
    from backend.app.services.project_store import NeoError

    @app.exception_handler(NeoError)
    async def _neo_error_handler(request: Request, exc: NeoError) -> JSONResponse:
        spec = get_error_spec(exc.code, "project")
        return _error_response(
            status_code=spec.http_status,
            code=spec.code,
            domain="project",
            message=str(exc) or "工程操作失败。",
            request_id=_request_id(request),
            action=spec.action,
            retryable=spec.retryable,
        )

    from backend.app.services.model_catalog import CatalogError, CatalogNotFoundError

    @app.exception_handler(CatalogNotFoundError)
    async def _catalog_not_found_handler(
        request: Request, exc: CatalogNotFoundError
    ) -> JSONResponse:
        spec = get_error_spec(exc.code, "catalog")
        return _error_response(
            status_code=spec.http_status,
            code=spec.code,
            domain="catalog",
            message=str(exc) or "模型或预设不存在。",
            request_id=_request_id(request),
            action=spec.action,
            retryable=spec.retryable,
        )

    @app.exception_handler(CatalogError)
    async def _catalog_error_handler(request: Request, exc: CatalogError) -> JSONResponse:
        spec = get_error_spec(exc.code, "catalog")
        return _error_response(
            status_code=spec.http_status,
            code=spec.code,
            domain="catalog",
            message=str(exc) or "模型目录操作失败。",
            request_id=_request_id(request),
            action=spec.action,
            retryable=spec.retryable,
        )

    @app.exception_handler(Exception)
    async def _unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
        get_logger("unexpected_error").opt(exception=exc).error(
            "Unhandled application error request_id={} type={}",
            _request_id(request),
            type(exc).__name__,
        )
        return _error_response(
            status_code=500,
            code="UNEXPECTED_APP_ERROR",
            domain="system",
            message="服务器内部错误，请稍后重试或查看日志。",
            request_id=_request_id(request),
        )
