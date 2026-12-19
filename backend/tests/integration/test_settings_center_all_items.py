from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.main import create_app


def test_settings_center_every_item_has_a_working_backend_path(test_app_settings, tmp_path):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        # General/storage: welcome behavior lives in the project library config.
        projects_dir = tmp_path / "projects"
        projects_dir.mkdir()
        library = client.put(
            "/v1/projects/library-config",
            json={
                "default_projects_dir": str(projects_dir),
                "scan_dirs": [str(projects_dir)],
                "scan_depth": 2,
                "show_welcome_on_clean_start": False,
            },
        )
        assert library.status_code == 200
        assert library.json()["show_welcome_on_clean_start"] is False
        assert library.json()["scan_depth"] == 2

        # Text (new-project defaults), defaults, naming and runtime are one
        # atomic app-preferences document; each section must round-trip.
        preferences = client.put(
            "/v1/system/app-preferences",
            json={
                "text_defaults": {
                    "text_language": "ja",
                    "soft_max_chars": 42,
                    "hard_max_chars": 88,
                    "merge_short_within_line": True,
                },
                "new_project_defaults": {
                    "model_id": "neuro2",
                    "preset_id": "neuro2:default",
                    "speed": 1.1,
                    "temperature": 1.2,
                    "top_p": 0.9,
                    "top_k": 12,
                    "noise_scale": 0.4,
                    "pause_length": 0.5,
                },
                "project_naming": {
                    "mode": "fixed_counter",
                    "fixed_name": "旁白",
                    "counter_padding": 2,
                },
                "export_naming": {
                    "wav": {"mode": "fixed_counter", "fixed_name": "音频", "counter_padding": 2},
                    "srt": {"mode": "fixed_counter", "fixed_name": "字幕", "counter_padding": 3},
                },
                "runtime": {
                    "inference_device": "cpu",
                    "inference_dtype": "float32",
                    "allow_tf32": True,
                    "gpu_offload_enabled": False,
                    "gpu_min_free_mb": 1024,
                    "gpu_reserve_mb_for_load": 3072,
                },
            },
        )
        assert preferences.status_code == 200
        body = preferences.json()
        assert body["text_defaults"]["soft_max_chars"] == 42
        assert body["new_project_defaults"]["speed"] == 1.1
        assert body["project_naming"]["mode"] == "fixed_counter"
        assert body["export_naming"]["srt"]["counter_padding"] == 3
        assert body["runtime"]["inference_device"] == "cpu"

        runtime = client.get("/v1/system/runtime-preferences")
        assert runtime.status_code == 200
        assert runtime.json()["preferences"]["allow_tf32"] is True

        # Inference: startup preload preference is accepted by the existing API.
        loading = client.put("/v1/system/model-loading", json={"preferred_model_id": None})
        assert loading.status_code == 200
        assert loading.json()["preferred_model_id"] is None

        # Storage maintenance: cache cleanup and recent-list cleanup are safe no-ops
        # until there is actually something to remove.
        assert client.post("/v1/system/maintenance/clear-caches").status_code == 200
        assert client.delete("/v1/projects/recent/all").status_code == 200

        # Diagnostics and resource health are readable.
        diagnostics = client.get("/v1/system/diagnostics")
        assert diagnostics.status_code == 200
        assert "resources" in diagnostics.json()

        # Project naming: source-text and fixed-counter paths both work.
        source_name = client.post(
            "/v1/projects/suggest-name",
            json={
                "target_dir": str(projects_dir),
                "source_text": "测试标题\n第二行",
                "rule": {"mode": "source_text", "fixed_name": "", "counter_padding": 2},
            },
        )
        assert source_name.status_code == 200
        assert source_name.json()["suggested_name"] == "测试标题.neo"

        fixed_name = client.post(
            "/v1/projects/suggest-name",
            json={
                "target_dir": str(projects_dir),
                "source_text": "",
                "rule": {"mode": "fixed_counter", "fixed_name": "旁白", "counter_padding": 2},
            },
        )
        assert fixed_name.status_code == 200
        assert fixed_name.json()["suggested_name"] == "旁白-01.neo"
