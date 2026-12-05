"""Running voice management must remain selectable without mutating old identities."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.core.settings import AppSettings
from backend.app.main import create_app
from backend.app.services.model_catalog import ModelCatalogService


def _settings(tmp_path):
    config = tmp_path / "config" / "voices.json"
    config.parent.mkdir()
    config.write_text("{}", encoding="utf-8")
    return AppSettings(
        project_root=tmp_path, voices_config_path=config,
        managed_voices_dir=tmp_path / "storage" / "managed_voices",
    )


def _write_relative_voice(settings, name):
    directory = settings.managed_voices_dir / name
    directory.mkdir(parents=True)
    (directory / "model.ckpt").write_bytes(b"gpt-original")
    (directory / "model.pth").write_bytes(b"sovits-original")
    (directory / "reference.wav").write_bytes(b"RIFFreference")
    voice = {
        "gpt_path": f"managed_voices/{name}/model.ckpt",
        "sovits_path": f"managed_voices/{name}/model.pth",
        "ref_audio": f"managed_voices/{name}/reference.wav",
        "ref_text": "original reference", "ref_lang": "en",
    }
    settings.voices_config_path.write_text(json.dumps({name: voice}), encoding="utf-8")
    return directory, voice


def test_running_upload_appears_in_catalog_and_keeps_existing_revisions(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ()))
    # Exercise a real lifespan catalog, rather than the router's fallback constructor.
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/v1/model-catalog/tree").json() == []
        response = client.post(
            "/v1/voices/upload",
            data={"name": "new-voice", "copy_weights_into_project": "true", "ref_text": "hello", "ref_lang": "en"},
            files={
                "gpt_file": ("new.ckpt", b"gpt-new"),
                "sovits_file": ("new.pth", b"sovits-new"),
                "ref_audio_file": ("reference.wav", b"RIFFnew"),
            },
        )
        assert response.status_code == 201, response.text
        response = client.get("/v1/model-catalog/tree")
        assert response.status_code == 200, response.text
        tree = response.json()
        assert [item["model"]["model_id"] for item in tree] == ["new-voice"]
        preset = tree[0]["presets"][0]
        assert preset["speaker_reference_text"] == "hello"
        assert Path(preset["speaker_reference_audio_path"]).is_file()
        assert client.get("/v1/model-catalog/tree").json() == tree


def test_startup_projects_managed_relative_paths_outside_project_cwd(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    directory, _voice = _write_relative_voice(settings, "relative-voice")
    outside = tmp_path / "outside-cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ()))
    app = create_app(settings=settings)
    with TestClient(app) as client:
        # Verify startup itself, before GET's lazy sync could mask a startup defect.
        tree = app.state.model_catalog.list_tree()
        assert len(tree) == 1
        model, preset = tree[0].model, tree[0].presets[0]
        assert Path(model.gpt_path_hint) == directory / "model.ckpt"
        assert Path(model.sovits_path_hint) == directory / "model.pth"
        assert Path(preset.speaker_reference_audio_path) == directory / "reference.wav"
        assert client.get("/v1/model-catalog/tree").status_code == 200


def test_tree_sync_never_overwrites_existing_identity_and_is_concurrent_safe(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ()))
    app = create_app(settings=settings)
    with TestClient(app) as client:
        # This voice appears after startup, matching config reload as well as upload.
        directory, voice = _write_relative_voice(settings, "late-voice")
        with ThreadPoolExecutor(max_workers=4) as executor:
            responses = list(executor.map(lambda _: client.get("/v1/model-catalog/tree"), range(4)))
        assert all(response.status_code == 200 for response in responses)
        original = responses[0].json()
        assert len(original) == 1 and len(original[0]["presets"]) == 1
        assert all(response.json() == original for response in responses)
        (directory / "model.ckpt").write_bytes(b"gpt-replaced")
        voice["ref_text"] = "replaced reference"
        settings.voices_config_path.write_text(json.dumps({"late-voice": voice}), encoding="utf-8")
        assert client.post("/v1/voices/reload").status_code == 200
        assert client.get("/v1/model-catalog/tree").json() == original
