from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.main import create_app


def test_app_preferences_and_diagnostics_roundtrip(test_app_settings):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        initial = client.get("/v1/system/app-preferences")
        assert initial.status_code == 200
        assert initial.json()["text_defaults"]["soft_max_chars"] == 60

        updated = client.put(
            "/v1/system/app-preferences",
            json={
                "text_defaults": {
                    "text_language": "ja",
                    "soft_max_chars": 42,
                    "hard_max_chars": 88,
                    "merge_short_within_line": True,
                },
                "project_naming": {
                    "mode": "fixed_counter",
                    "fixed_name": "旁白",
                    "counter_padding": 2,
                },
                "export_naming": {
                    "wav": {"mode": "fixed_counter", "fixed_name": "音频", "counter_padding": 2},
                    "srt": {"mode": "current", "fixed_name": "", "counter_padding": 2},
                },
            },
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["text_defaults"]["text_language"] == "ja"
        assert body["project_naming"]["fixed_name"] == "旁白"
        assert body["export_naming"]["wav"]["mode"] == "fixed_counter"

        diagnostics = client.get("/v1/system/diagnostics")
        assert diagnostics.status_code == 200
        assert "logs_dir" in diagnostics.json()

        suggestion = client.post(
            "/v1/projects/suggest-name",
            json={
                "target_dir": str(test_app_settings.user_data_root),
                "source_text": "第一行旁白\n第二行",
                "rule": {"mode": "fixed_counter", "fixed_name": "旁白", "counter_padding": 2},
            },
        )
        assert suggestion.status_code == 200
        assert suggestion.json()["suggested_name"] == "旁白-01.neo"
