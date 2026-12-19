from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.main import create_app


def test_projects_endpoints_registered_and_clean_state_returns_200(test_app_settings):
    application = create_app(settings=test_app_settings)
    registered_paths = {getattr(route, "path", None) for route in application.routes}
    expected_routes = {
        "/v1/projects/new",
        "/v1/projects/state",
        "/v1/projects/save",
        "/v1/projects/save-as",
        "/v1/projects/open",
        "/v1/projects/close",
        "/v1/projects/import-legacy",
    }
    assert expected_routes.issubset(registered_paths)

    with TestClient(application) as client:
        response = client.get("/v1/projects/state")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["project_id"] is None
    assert body["workspace_id"] is None
    assert body["save_revision"] == 0
    assert body["dirty"] is False
    assert body["capability"]["edit"] is True
