from __future__ import annotations

from backend.app.core.error_catalog import (
    ALL_SPECS,
    RUNTIME_SPECS,
    build_error_object,
    build_error_response,
    export_error_catalog,
    get_error_spec,
)
from backend.app.inference.runtime_errors import map_runtime_error
from backend.app.services.project_store import NeoError
from runtime.gsv.errors import ERROR_REGISTRY, error_info


def _neo_subclasses() -> set[type[NeoError]]:
    found: set[type[NeoError]] = set()
    pending = list(NeoError.__subclasses__())
    while pending:
        cls = pending.pop()
        if cls in found:
            continue
        found.add(cls)
        pending.extend(cls.__subclasses__())
    return found


def test_runtime_catalog_covers_every_registry_code() -> None:
    assert set(RUNTIME_SPECS) == set(ERROR_REGISTRY)
    for code, spec in RUNTIME_SPECS.items():
        assert spec.domain == "runtime"
        assert spec.code == code
        assert 400 <= spec.http_status <= 599


def test_application_catalog_covers_every_neo_error_code() -> None:
    codes = {cls.code for cls in _neo_subclasses() if getattr(cls, "code", None)}
    missing = [code for code in codes if ("project", code) not in ALL_SPECS]
    assert not missing, f"missing project error specs: {missing}"


def test_error_catalog_manifest_has_unique_domain_code_pairs() -> None:
    items = export_error_catalog()
    pairs = {(item["domain"], item["code"]) for item in items}
    assert len(pairs) == len(items)
    assert items


def test_runtime_error_envelope_is_consistent_and_safe() -> None:
    info = error_info(
        "CUDA_OOM",
        checkpoint="semantic.decode",
        message="safe message",
        details={"device": "cuda", "private": "C:\\private\\resource"},
    )
    status, payload = map_runtime_error(info, request_id="req-1", job_id="job-1")
    error = payload["error"]
    assert status == error["http_status"] == 503
    assert error["domain"] == "runtime"
    assert error["severity"] == "error"
    assert error["request_id"] == "req-1"
    assert error["job_id"] == "job-1"
    assert "C:\\private" not in str(payload)
    assert payload["detail"] == payload["message"] == "safe message"


def test_unknown_code_keeps_stable_code_and_never_returns_bare_detail() -> None:
    spec = get_error_spec("SOMETHING_NEW", "client")
    assert spec.code == "SOMETHING_NEW"
    assert spec.domain == "client"
    response = build_error_response(
        code="SOMETHING_NEW",
        domain="client",
        message="safe unknown message",
        request_id="req-2",
    )
    assert response["ok"] is False
    assert response["error"]["code"] == "SOMETHING_NEW"
    assert response["error"]["http_status"] == 500
    assert response["detail"] == "safe unknown message"
    assert "traceback" not in str(response)


def test_error_object_rejects_private_details() -> None:
    error = build_error_object(
        code="CUDA_OOM",
        domain="runtime",
        message="safe message",
        details={"path": "C:\\private\\resource", "device": "cuda"},
    )
    assert "path" not in error["details"]
    assert error["details"]["device"] == "cuda"
