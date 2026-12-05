import json
import logging
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from backend.app.api.routers.projects import _project_error_response
from backend.app.services.project_store import NeoCorruptError, NeoWriteBusyError


@pytest.mark.parametrize(
    ("exc", "status", "code", "retryable"),
    [
        (NeoWriteBusyError(r"database locked C:\Users\private\secret.neo"), 409, "NEO_WRITE_BUSY", True),
        (NeoCorruptError(r"bad database F:\private\secret.neo"), 422, "NEO_CORRUPT", False),
        (OSError(r"failed to create F:\private\secret.neo"), 500, "NEO_STORAGE_ERROR", False),
    ],
)
def test_project_error_has_safe_public_message_and_full_local_exception(exc, status, code, retryable, caplog):
    service = SimpleNamespace(workspace_id=None, current_capability={"play": True, "edit": True})
    app = SimpleNamespace(state=SimpleNamespace(project_session_service=service))
    request = Request({"type": "http", "headers": [(b"x-request-id", b"redaction-test")], "app": app})

    with caplog.at_level(logging.WARNING, logger="backend.app.api.routers.projects"):
        response = _project_error_response(exc, request)

    payload = json.loads(response.body)
    assert response.status_code == status
    assert payload["error"]["code"] == code
    assert payload["error"]["retryable"] is retryable
    assert payload["detail"] == payload["error"]
    assert "private" not in payload["error"]["message"]
    assert "secret.neo" not in payload["error"]["message"]
    assert payload["error"]["request_id"] == "redaction-test"
    assert caplog.records[-1].exc_info[1] is exc
