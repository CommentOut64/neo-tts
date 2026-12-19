"""The application's single HTTP/SSE projection of Runtime failures."""
from uuid import uuid4
from functools import wraps

from runtime.gsv import Control, RuntimeFailure
from runtime.gsv.diagnostics import request_diagnostics
from runtime.gsv.errors import RuntimeErrorInfo, error_info, report_failure

from backend.app.core.error_catalog import build_error_object


def runtime_job_diagnostics(operation):
    @wraps(operation)
    def invoke(self, job_id: str):
        with request_diagnostics(Control(request_id=job_id, job_id=job_id)):
            return operation(self, job_id)
    return invoke


def record_runtime_failure(exc: RuntimeFailure, *, request_id: str | None = None) -> None:
    with request_diagnostics(Control(request_id=request_id)):
        report_failure(None, exc)


def record_cancellation(exc: BaseException, *, request_id: str | None = None) -> None:
    with request_diagnostics(Control(request_id=request_id)):
        failure = exc.__cause__ if isinstance(exc.__cause__, RuntimeFailure) else None
        if failure is None:
            failure = RuntimeFailure(error_info("CANCELLED", checkpoint="application.cancel", message="Inference was cancelled."), exc)
        report_failure(None, failure)


def map_runtime_error(
    info: RuntimeErrorInfo, *, request_id: str | None = None, job_id: str | None = None
) -> tuple[int, dict]:
    # Keep arbitrary details, exception chains, resource paths and tracebacks in logs.
    safe = info.safe_dict()
    resolved_request_id = info.request_id or request_id or job_id or uuid4().hex
    resolved_job_id = info.job_id or job_id
    error = build_error_object(
        code=info.error_code,
        domain="runtime",
        phase=info.phase.value,
        checkpoint=info.checkpoint,
        message=safe["message"],
        request_id=resolved_request_id,
        job_id=resolved_job_id,
        segment_id=info.segment_id,
        edge_id=info.edge_id,
        details=safe.get("details") if isinstance(safe.get("details"), dict) else None,
        severity=info.severity,
        retryable=info.retryable,
        action=info.action,
    )
    status = int(error["http_status"])
    return status, {
        "ok": False,
        "code": error["code"],
        "error": error,
        "message": safe["message"],
        "detail": safe["message"],
    }
