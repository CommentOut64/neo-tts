from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.schemas.edit_session import RenderJobResponse
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore, sha256_bytes


def _payload(project_id: str = "p1") -> dict:
    blob = b"router-audio"
    digest = sha256_bytes(blob)
    return {
        "project": {"project_id": project_id, "workspace_id": "w1", "head_snapshot_id": "s1"},
        "blobs": [{"sha256": digest, "data": blob.decode()}],
        "assets": [{"asset_id": "a1", "kind": "formal", "blob_sha256": digest, "byte_count": len(blob), "ready": 1}],
        "snapshots": [{"snapshot_id": "s1", "kind": "head", "segments": [{"segment_id": "seg1", "text": {"value": "hello"}}]}],
        "references": [],
        "asset_refs": [{"owner_type": "snapshot", "owner_id": "s1", "asset_id": "a1", "purpose": "formal"}],
    }


def test_project_router_new_save_state(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        created = client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        assert created.status_code == 201
        assert created.json()["project_id"] == "p1"
        saved = client.post("/v1/projects/save", json={"payload": _payload()})
        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 1
        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["dirty"] is False


def test_project_router_first_save_initializes_workspace(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        saved = client.post("/v1/projects/save", json={"payload": _payload()})

        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 1
        assert saved.json()["project_id"] == "p1"
        assert saved.json()["workspace_id"]


def test_project_router_first_save_as_initializes_workspace(test_app_settings, tmp_path):
    application = create_app(settings=test_app_settings)
    target = tmp_path / "p1-copy.neo"
    with TestClient(application) as client:
        saved = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload(), "target": str(target)},
        )

        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 0
        assert target.is_file()


def test_project_router_invalid_first_save_returns_validation_error(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        response = client.post("/v1/projects/save", json={"payload": {}})

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "PROJECT_INVALID_REQUEST"
        assert response.json()["workspace_id"] is None


def test_project_router_missing_required_fields_returns_stable_error_envelope(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        created = client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        assert created.status_code == 201

        response = client.post("/v1/projects/open", json={})

    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == body["detail"]
    assert body["error"]["code"] == "PROJECT_INVALID_REQUEST"
    assert body["error"]["phase"] == "validation"
    assert body["error"]["retryable"] is False
    assert body["error"]["action"] == "fix_request"
    assert body["error"]["request_id"]


def test_project_router_invalid_capture_token_does_not_return_500(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        response = client.post(
            "/v1/projects/save",
            json={"payload": _payload(), "token": {"workspace_id": "w1"}},
            headers={"X-Request-ID": "test-project-request"},
        )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "PROJECT_INVALID_REQUEST"
    assert error["request_id"] == "test-project-request"


def test_project_router_nonzero_token_on_first_save_is_write_busy_not_storage_error(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        response = client.post(
            "/v1/projects/save",
            json={
                "payload": _payload(),
                "token": {
                    "workspace_id": "stale-workspace",
                    "project_id": "p1",
                    "expected_save_revision": 3,
                },
            },
        )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "NEO_WRITE_BUSY"
    assert error["retryable"] is True
    assert error["action"] == "retry"


def test_save_survives_restart_same_file(tmp_path):
    user_data = tmp_path / "user-data"
    target = tmp_path / "visible" / "my-project.neo"

    first = ProjectSessionService(user_data_root=user_data)
    assert first.save(_payload(), target=target) == 1
    assert target.is_file()
    first_wid = first.workspace_id

    restarted = ProjectSessionService(user_data_root=user_data)
    assert restarted.workspace_id == first_wid
    assert restarted.target_path == target.resolve()
    token = restarted.capture_token({"project": {"project_id": "p1", "save_revision": 1}})
    assert restarted.save(_payload(), token) == 2

    assert ProjectStore(target).read_save_revision() == 2
    assert len(list((user_data / "workspaces").iterdir())) == 1


def test_readonly_save_rejected_423_and_capability_not_overwritten(test_app_settings, tmp_path):
    neo_path = tmp_path / "ro-project.neo"
    ro_payload = _payload()
    ro_payload["project"]["model_identity"] = {"model_id": "m1", "model_revision": "r1"}
    ProjectStore(neo_path).save(ro_payload)

    class MissingCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("missing model")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        application.state.model_catalog = MissingCatalog()
        opened = client.post("/v1/projects/open", json={"path": str(neo_path)})
        assert opened.status_code == 200
        assert opened.json()["capability"]["edit"] is False
        assert opened.json()["model_resolution_status"] == "read_only_degraded"

        tampered = _payload()
        tampered["project"]["model_resolution_status"] = "exact"
        rejected = client.post("/v1/projects/save", json={"payload": tampered})

        assert rejected.status_code == 423
        body = rejected.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "READ_ONLY_DEGRADED"
        assert body["capability"]["edit"] is False
        assert body["model_resolution_status"] == "read_only_degraded"
        assert application.state.project_session_service.current_capability["edit"] is False
        assert ProjectStore(neo_path).read_save_revision() == 1


def test_close_resets_readonly_capability(test_app_settings, tmp_path):
    neo_path = tmp_path / "ro-close.neo"
    ro_payload = _payload()
    ro_payload["project"]["model_identity"] = {"model_id": "m1", "model_revision": "r1"}
    ProjectStore(neo_path).save(ro_payload)

    class MissingCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("missing model")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        application.state.model_catalog = MissingCatalog()
        opened = client.post("/v1/projects/open", json={"path": str(neo_path)})
        assert opened.status_code == 200
        assert opened.json()["capability"]["edit"] is False

        closed = client.post("/v1/projects/close")
        assert closed.status_code == 200
        assert closed.json()["workspace_id"] is None
        assert closed.json()["target_path"] is None
        assert closed.json()["capability"]["edit"] is True
        assert closed.json()["model_resolution_status"] == "exact"

        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["workspace_id"] is None
        assert state.json()["capability"]["edit"] is True

    restarted = ProjectSessionService(user_data_root=test_app_settings.user_data_root)
    assert restarted.workspace_id is None


def test_open_rejects_active_job_and_rolls_back_on_error(test_app_settings, tmp_path):
    good_neo = tmp_path / "good.neo"
    ProjectStore(good_neo).save(_payload("good"))
    bad_neo = tmp_path / "bad.neo"
    bad_neo.write_bytes(b"not-a-sqlite-neo-file")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        opened = client.post("/v1/projects/open", json={"path": str(good_neo)})
        assert opened.status_code == 200
        prev_wid = opened.json()["workspace_id"]
        prev_target = opened.json()["target_path"]

        runtime = application.state.edit_session_runtime
        runtime.start_job(RenderJobResponse(job_id="job-1", document_id="good", status="rendering"))
        blocked = client.post("/v1/projects/open", json={"path": str(good_neo)})
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "ACTIVE_JOB_CONFLICT"
        assert blocked.json()["workspace_id"] == prev_wid

        runtime.update_job("job-1", status="completed")
        failed = client.post("/v1/projects/open", json={"path": str(bad_neo)})
        assert failed.status_code == 422
        assert failed.json()["workspace_id"] == prev_wid
        assert failed.json()["target_path"] == prev_target

        repo = application.state.edit_session_repository
        active = repo.get_active_session()
        assert active is not None
        assert active.document_id == "good"
        assert len(list((test_app_settings.user_data_root / "workspaces").iterdir())) == 1


def test_save_as_overwriting_existing_target_increments_target_revision(test_app_settings, tmp_path):
    existing = tmp_path / "existing.neo"
    ProjectStore(existing).save(_payload("old"))
    assert ProjectStore(existing).read_save_revision() == 1

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        client.post("/v1/projects/save", json={"payload": _payload("p1")})
        saved_as = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload("p1"), "target": str(existing)},
        )
        assert saved_as.status_code == 200

    assert ProjectStore(existing).read_save_revision() == 2
