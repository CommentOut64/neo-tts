from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.core.settings import AppSettings
from backend.app.main import create_app


def _build_settings(tmp_path: Path) -> AppSettings:
    return AppSettings(
        project_root=tmp_path,
        voices_config_path=tmp_path / "voices.json",
        inference_params_cache_file=tmp_path / "state" / "params_cache.json",
    )


def test_inference_params_cache_put_and_get(tmp_path: Path):
    settings = _build_settings(tmp_path)
    app = create_app(settings=settings)
    client = TestClient(app)

    payload = {
        "voice": "demo",
        "params": {
            "speed": 0.9,
            "temperature": 1.0,
            "top_k": 12,
        },
    }
    put_response = client.put("/v1/audio/inference/params-cache", json={"payload": payload})
    assert put_response.status_code == 200
    assert put_response.json()["payload"] == payload
    assert put_response.json()["updated_at"] is not None

    get_response = client.get("/v1/audio/inference/params-cache")
    assert get_response.status_code == 200
    assert get_response.json()["payload"] == payload


def test_legacy_tts_routes_are_removed(tmp_path: Path):
    settings = _build_settings(tmp_path)
    app = create_app(settings=settings)
    client = TestClient(app)

    assert client.post("/v1/audio/speech", json={"input": "hello", "voice": "demo"}).status_code == 404
    assert client.get("/v1/audio/inference/progress").status_code == 404
    assert client.post("/v1/audio/inference/force-pause").status_code == 404
    assert client.post("/v1/audio/inference/cleanup-residuals").status_code == 404
    assert client.delete("/v1/audio/results/abc").status_code == 404
