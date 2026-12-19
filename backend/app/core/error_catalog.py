"""Single source of truth for application-facing error codes.

Every error that can cross an API, SSE or persisted-job boundary must have a
stable ``(domain, code)`` pair in this module.  The frontend consumes the
generated catalog and provides the localized copy/presentation for each pair.

Runtime error metadata still originates from :mod:`runtime.gsv.errors`; this
module only projects it into the application's HTTP/SSE envelope.  Keep runtime
codes untouched here so exception ownership remains in the Runtime layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping

from runtime.gsv.errors import ERROR_REGISTRY, RuntimePhase, safe_message

ErrorDomain = Literal[
    "runtime",
    "project",
    "catalog",
    "edit_session",
    "export",
    "system",
    "validation",
    "http",
    "network",
    "client",
]
ErrorSeverity = Literal["info", "warning", "error", "fatal"]


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    code: str
    domain: ErrorDomain
    http_status: int
    severity: ErrorSeverity = "error"
    retryable: bool = False
    action: str = "view_logs"


def _runtime_http_status(
    *,
    code: str,
    phase: RuntimePhase,
    retryable: bool,
) -> int:
    if code in {
        "TEXT_EMPTY",
        "MIXED_LANGUAGE_REQUIRES_AUTO",
        "REFERENCE_INVALID",
        "REFERENCE_DECODE_FAILED",
        "SEMANTIC_INPUT_INVALID",
    }:
        return 422
    if code in {
        "REFERENCE_STALE",
        "LEASE_EXPIRED",
        "STALE_REQUEST",
        "RUNTIME_CLOSED",
        "CANCELLED",
    }:
        return 409
    if phase == RuntimePhase.RESOURCE or code in {
        "MODEL_NOT_FOUND",
        "MODEL_INCOMPATIBLE",
        "CHECKPOINT_KEY_MISSING",
        "CHECKPOINT_SHAPE_MISMATCH",
        "CHECKPOINT_CORRUPTED",
        "LANGUAGE_RESOURCE_MISSING",
    }:
        return 424
    if phase == RuntimePhase.DEVICE or retryable:
        return 503
    return 500


RUNTIME_SPECS: dict[str, ErrorSpec] = {
    code: ErrorSpec(
        code=code,
        domain="runtime",
        http_status=_runtime_http_status(
            code=code,
            phase=spec.phase,
            retryable=spec.retryable,
        ),
        severity=spec.severity,  # type: ignore[arg-type]
        retryable=spec.retryable,
        action=spec.action,
    )
    for code, spec in ERROR_REGISTRY.items()
}


def _spec(
    code: str,
    domain: ErrorDomain,
    http_status: int,
    *,
    severity: ErrorSeverity = "error",
    retryable: bool = False,
    action: str = "view_logs",
) -> ErrorSpec:
    return ErrorSpec(
        code=code,
        domain=domain,
        http_status=http_status,
        severity=severity,
        retryable=retryable,
        action=action,
    )


APP_SPECS: dict[tuple[ErrorDomain, str], ErrorSpec] = {
    # Project / .neo storage
    ("project", "NEO_UNSUPPORTED_VERSION"): _spec("NEO_UNSUPPORTED_VERSION", "project", 422, action="repair_project"),
    ("project", "NEO_CORRUPT"): _spec("NEO_CORRUPT", "project", 422, action="repair_project"),
    ("project", "NEO_SCHEMA_INVALID"): _spec("NEO_SCHEMA_INVALID", "project", 422, action="repair_project"),
    ("project", "NEO_CLOSURE_BROKEN"): _spec("NEO_CLOSURE_BROKEN", "project", 422, action="repair_project"),
    ("project", "NEO_HASH_MISMATCH"): _spec("NEO_HASH_MISMATCH", "project", 422, action="repair_project"),
    ("project", "NEO_WRITE_BUSY"): _spec("NEO_WRITE_BUSY", "project", 409, retryable=True, action="retry"),
    ("project", "NEO_TARGET_BUSY"): _spec("NEO_TARGET_BUSY", "project", 409, retryable=True, action="retry"),
    ("project", "NEO_STORAGE_ERROR"): _spec("NEO_STORAGE_ERROR", "project", 500, action="view_logs"),
    ("project", "NEO_NOT_FOUND"): _spec("NEO_NOT_FOUND", "project", 404, action="choose_path"),
    ("project", "READ_ONLY_DEGRADED"): _spec("READ_ONLY_DEGRADED", "project", 423, action="save_as_or_resolve_model"),
    ("project", "ACTIVE_JOB_CONFLICT"): _spec("ACTIVE_JOB_CONFLICT", "project", 409, retryable=True, action="wait_or_cancel_job"),
    ("project", "PROJECT_RENAME_CONFLICT"): _spec("PROJECT_RENAME_CONFLICT", "project", 409, action="choose_name"),
    ("project", "PROJECT_NOT_SAVED"): _spec("PROJECT_NOT_SAVED", "project", 400, action="save_first"),
    ("project", "PROJECT_TARGET_CHANGED"): _spec("PROJECT_TARGET_CHANGED", "project", 409, retryable=True, action="refresh_state"),
    ("project", "PROJECT_INVALID_NAME"): _spec("PROJECT_INVALID_NAME", "project", 400, action="fix_request"),
    ("project", "PROJECT_INVALID_REQUEST"): _spec("PROJECT_INVALID_REQUEST", "project", 400, action="fix_request"),
    ("project", "PROJECT_REQUEST_FAILED"): _spec("PROJECT_REQUEST_FAILED", "project", 500, action="view_logs"),
    ("project", "WORKSPACE_CREATE_FAILED"): _spec("WORKSPACE_CREATE_FAILED", "project", 500, action="retry_or_check_disk"),
    ("project", "DRAFT_FLUSH_FAILED"): _spec("DRAFT_FLUSH_FAILED", "project", 422, action="retry_or_discard_draft"),
    ("project", "LIBRARY_DIR_NOT_FOUND"): _spec("LIBRARY_DIR_NOT_FOUND", "project", 404, action="choose_directory"),
    ("project", "LIBRARY_DIR_INVALID"): _spec("LIBRARY_DIR_INVALID", "project", 400, action="choose_directory"),
    ("project", "RECENT_ITEM_NOT_FOUND"): _spec("RECENT_ITEM_NOT_FOUND", "project", 404, action="refresh_recent"),
    ("project", "STALE_CAPTURE"): _spec("STALE_CAPTURE", "project", 409, retryable=True, action="retry"),
    # Model catalog / presets
    ("catalog", "MODEL_NOT_FOUND"): _spec("MODEL_NOT_FOUND", "catalog", 404, action="select_model"),
    ("catalog", "MODEL_MISSING"): _spec("MODEL_MISSING", "catalog", 424, action="install_resource"),
    ("catalog", "MODEL_DEGRADED"): _spec("MODEL_DEGRADED", "catalog", 422, action="select_model"),
    ("catalog", "MODEL_INCOMPATIBLE"): _spec("MODEL_INCOMPATIBLE", "catalog", 422, action="select_model"),
    ("catalog", "MODEL_REVISION_MISMATCH"): _spec("MODEL_REVISION_MISMATCH", "catalog", 400, action="refresh_state"),
    ("catalog", "PRESET_NOT_FOUND"): _spec("PRESET_NOT_FOUND", "catalog", 404, action="select_reference"),
    ("catalog", "PRESET_MODEL_MISMATCH"): _spec("PRESET_MODEL_MISMATCH", "catalog", 400, action="fix_request"),
    ("catalog", "PRESET_AUDIO_MISSING"): _spec("PRESET_AUDIO_MISSING", "catalog", 404, action="select_reference"),
    ("catalog", "PRESET_AUDIO_INVALID"): _spec("PRESET_AUDIO_INVALID", "catalog", 422, action="fix_request"),
    ("catalog", "PRESET_INVALID_TRIPLET"): _spec("PRESET_INVALID_TRIPLET", "catalog", 422, action="fix_request"),
    ("catalog", "PRESET_ALREADY_EXISTS"): _spec("PRESET_ALREADY_EXISTS", "catalog", 409, action="choose_name"),
    ("catalog", "PRESET_DEFAULT_PROTECTED"): _spec("PRESET_DEFAULT_PROTECTED", "catalog", 409, action="fix_request"),
    ("catalog", "PRESET_REVISION_MISMATCH"): _spec("PRESET_REVISION_MISMATCH", "catalog", 400, action="refresh_state"),
    # Edit session / render jobs / checkpoint
    ("edit_session", "SESSION_NOT_FOUND"): _spec("SESSION_NOT_FOUND", "edit_session", 404, action="refresh_state"),
    ("edit_session", "JOB_NOT_FOUND"): _spec("JOB_NOT_FOUND", "edit_session", 404, action="refresh_state"),
    ("edit_session", "ASSET_NOT_FOUND"): _spec("ASSET_NOT_FOUND", "edit_session", 404, action="refresh_state"),
    ("edit_session", "ASSET_EXPIRED"): _spec("ASSET_EXPIRED", "edit_session", 410, action="refresh_state"),
    ("edit_session", "INVALID_RANGE"): _spec("INVALID_RANGE", "edit_session", 416, action="fix_request"),
    ("edit_session", "ACTIVE_RENDER_JOB_CONFLICT"): _spec("ACTIVE_RENDER_JOB_CONFLICT", "edit_session", 409, retryable=True, action="wait_or_cancel_job"),
    ("edit_session", "STATE_REVISION_CONFLICT"): _spec("STATE_REVISION_CONFLICT", "edit_session", 409, action="refresh_state"),
    ("edit_session", "DOCUMENT_TARGET_CONFLICT"): _spec("DOCUMENT_TARGET_CONFLICT", "edit_session", 409, action="refresh_state"),
    ("edit_session", "REQUEST_ID_CONFLICT"): _spec("REQUEST_ID_CONFLICT", "edit_session", 409, action="refresh_state"),
    ("edit_session", "CHECKPOINT_CONFLICT"): _spec("CHECKPOINT_CONFLICT", "edit_session", 409, action="refresh_state"),
    # Export
    ("export", "EXPORT_BLOCKED_PENDING_RENDER"): _spec("EXPORT_BLOCKED_PENDING_RENDER", "export", 409, action="update_audio"),
    ("export", "EXPORT_FAILED"): _spec("EXPORT_FAILED", "export", 500, action="retry"),
    # System / settings / update / maintenance
    ("system", "SETTINGS_INVALID"): _spec("SETTINGS_INVALID", "system", 400, action="fix_request"),
    ("system", "SETTINGS_WRITE_FAILED"): _spec("SETTINGS_WRITE_FAILED", "system", 500, action="view_logs"),
    ("system", "RUNTIME_SETTINGS_BUSY"): _spec("RUNTIME_SETTINGS_BUSY", "system", 409, retryable=True, action="wait_or_cancel_job"),
    ("system", "DIALOG_FAILED"): _spec("DIALOG_FAILED", "system", 500, action="view_logs"),
    ("system", "CACHE_CLEAR_BUSY"): _spec("CACHE_CLEAR_BUSY", "system", 409, retryable=True, action="wait_or_cancel_job"),
    ("system", "CACHE_CLEAR_FAILED"): _spec("CACHE_CLEAR_FAILED", "system", 500, action="view_logs"),
    ("system", "LOG_DIR_UNAVAILABLE"): _spec("LOG_DIR_UNAVAILABLE", "system", 404, action="view_logs"),
    ("system", "UPDATE_CHECK_FAILED"): _spec("UPDATE_CHECK_FAILED", "system", 502, retryable=True, action="retry"),
    ("system", "UPDATE_DOWNLOAD_FAILED"): _spec("UPDATE_DOWNLOAD_FAILED", "system", 502, retryable=True, action="retry"),
    ("system", "UPDATE_SWITCH_FAILED"): _spec("UPDATE_SWITCH_FAILED", "system", 500, retryable=True, action="restart_app"),
    ("system", "RUNTIME_NOT_INITIALIZED"): _spec("RUNTIME_NOT_INITIALIZED", "system", 503, retryable=True, action="retry"),
    ("system", "MODEL_LOADING_CONFIG_FAILED"): _spec("MODEL_LOADING_CONFIG_FAILED", "system", 400, action="fix_request"),
    # Validation / generic
    ("validation", "VALIDATION_FAILED"): _spec("VALIDATION_FAILED", "validation", 422, action="fix_request"),
    ("http", "HTTP_ERROR"): _spec("HTTP_ERROR", "http", 500, action="view_logs"),
    ("system", "UNEXPECTED_APP_ERROR"): _spec("UNEXPECTED_APP_ERROR", "system", 500, action="view_logs"),
}


ALL_SPECS: dict[tuple[ErrorDomain, str], ErrorSpec] = {
    **{("runtime", code): spec for code, spec in RUNTIME_SPECS.items()},
    **APP_SPECS,
}


def get_error_spec(
    code: str,
    domain: ErrorDomain | str | None = None,
) -> ErrorSpec:
    if domain:
        spec = ALL_SPECS.get((domain, code))  # type: ignore[arg-type]
        if spec is not None:
            return spec
    for (candidate_domain, candidate_code), spec in ALL_SPECS.items():
        if candidate_code == code:
            return spec
    fallback_domain: ErrorDomain = "system"
    if domain in {
        "runtime",
        "project",
        "catalog",
        "edit_session",
        "export",
        "system",
        "validation",
        "http",
        "network",
        "client",
    }:
        fallback_domain = domain  # type: ignore[assignment]
    return ErrorSpec(
        code=code,
        domain=fallback_domain,
        http_status=500,
        severity="error",
        retryable=False,
        action="view_logs",
    )


def build_error_object(
    *,
    code: str,
    message: str,
    domain: ErrorDomain | str | None = None,
    phase: str | None = None,
    checkpoint: str | None = None,
    request_id: str | None = None,
    job_id: str | None = None,
    segment_id: str | None = None,
    edge_id: str | None = None,
    details: Mapping[str, Any] | None = None,
    http_status: int | None = None,
    severity: str | None = None,
    retryable: bool | None = None,
    action: str | None = None,
) -> dict[str, Any]:
    spec = get_error_spec(code, domain)
    safe_text = safe_message(message) if message else "Operation failed."
    safe_details = {
        str(key): str(value)
        for key, value in (details or {}).items()
        if value is not None and not safe_message_is_private(str(value))
    }
    return {
        "schema_version": 1,
        "code": spec.code,
        "domain": spec.domain,
        "phase": phase,
        "checkpoint": checkpoint,
        "severity": severity or spec.severity,
        "retryable": spec.retryable if retryable is None else retryable,
        "action": action or spec.action,
        "message": safe_text,
        "request_id": request_id,
        "job_id": job_id,
        "segment_id": segment_id,
        "edge_id": edge_id,
        "http_status": http_status if http_status is not None else spec.http_status,
        "details": safe_details,
    }


def build_error_response(
    *,
    code: str,
    message: str,
    domain: ErrorDomain | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    error = build_error_object(code=code, message=message, domain=domain, **kwargs)
    return {
        "ok": False,
        # Compatibility alias for older clients; new clients read error.code.
        "code": error["code"],
        "error": error,
        "detail": error["message"],
    }


def safe_message_is_private(value: str) -> bool:
    """Reuse the Runtime sanitizer for app details without importing its state."""
    return safe_message(value) != value


def export_error_catalog() -> list[dict[str, Any]]:
    return [
        {
            "domain": spec.domain,
            "code": spec.code,
            "http_status": spec.http_status,
            "severity": spec.severity,
            "retryable": spec.retryable,
            "action": spec.action,
        }
        for _, spec in sorted(ALL_SPECS.items(), key=lambda item: (item[0][0], item[0][1]))
    ]
