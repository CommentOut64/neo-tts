"""Real regression for the existing single-segment voice selector."""

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from backend.app.core.path_resolution import resolve_runtime_path
from backend.app.core.settings import get_settings
from backend.app.main import create_app
from backend.app.services.render_config_resolver import RenderConfigResolver
from backend.tests.e2e.test_edit_session_real_models import _wait_for_export_job, _wait_for_terminal_job


@pytest.mark.skipif(os.getenv("GPT_SOVITS_E2E") != "1", reason="Real voice-switch acceptance is opt-in")
@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_single_segment_switch_uses_new_weights_reference_and_survives_project_roundtrip(tmp_path, monkeypatch, device):
    import torch

    if device == "cuda" and not torch.cuda.is_available():
        pytest.skip("CUDA is unavailable")
    base = get_settings()
    raw_voices = json.loads(base.voices_config_path.read_text(encoding="utf-8"))
    selected = {}
    for name in ("neuro2", "八奈见"):
        if name not in raw_voices:
            pytest.skip(f"Required real acceptance voice is unavailable: {name}")
        voice = dict(raw_voices[name])
        for key in ("gpt_path", "sovits_path", "ref_audio"):
            path = resolve_runtime_path(voice[key], project_root=base.project_root, user_data_root=base.user_data_root,
                                        resources_root=base.resources_root, managed_voices_dir=base.managed_voices_dir)
            if not path.is_file():
                pytest.skip(f"Required real acceptance resource is unavailable: {path}")
            voice[key] = str(path)
        selected[name] = voice
    config = tmp_path / "voices.json"
    config.write_text(json.dumps(selected, ensure_ascii=False), encoding="utf-8")
    settings = replace(base, voices_config_path=config, builtin_voices_config_path=config,
                       user_data_root=tmp_path / "user", managed_voices_dir=tmp_path / "managed",
                       projects_dir=tmp_path / "projects", logs_dir=tmp_path / "logs",
                       edit_session_db_file=tmp_path / "edit/session.db",
                       edit_session_assets_dir=tmp_path / "edit/assets", edit_session_exports_dir=tmp_path / "exports",
                       synthesis_results_dir=tmp_path / "synthesis", inference_params_cache_file=tmp_path / "params.json",
                       inference_device=device, preload_on_start=False)
    observed = []
    original_resolve = RenderConfigResolver.resolve_segment

    def record_resolution(self, **kwargs):
        resolved = original_resolve(self, **kwargs)
        observed.append(resolved)
        return resolved

    monkeypatch.setattr(RenderConfigResolver, "resolve_segment", record_resolution)
    application = create_app(settings=settings)
    with TestClient(application) as client:
        initialized = client.post("/v1/edit-session/initialize", json={
            "raw_text": "春天的花开满了山坡。我们一起去公园散步。今天的阳光十分温暖。",
            "voice_id": "neuro2", "text_language": "zh", "segment_boundary_mode": "raw_strong_punctuation",
        })
        assert initialized.status_code == 202, initialized.text
        _wait_for_terminal_job(client, initialized.json()["job"]["job_id"])
        initial = client.get("/v1/edit-session/snapshot").json()
        target_id = initial["segments"][1]["segment_id"]
        store = application.state.edit_asset_store

        def audio_hash(segment):
            return hashlib.sha256((store.segment_asset_path(segment["render_asset_id"]) / "audio.wav").read_bytes()).hexdigest()

        initial_hashes = {s["segment_id"]: audio_hash(s) for s in initial["segments"]}
        catalog = application.state.model_catalog
        target_model, target_preset = catalog.resolve(model_id="八奈见", preset_id="八奈见:default")
        new_voice = selected["八奈见"]
        # This is the legacy UI payload that previously inherited neuro2's four
        # identity fields despite changing the visible voice and weight paths.
        committed = client.patch(f"/v1/edit-session/segments/{target_id}/voice-binding/config", json={
            "voice_id": "八奈见", "model_key": "gpt-sovits-v2",
            "gpt_path": new_voice["gpt_path"], "sovits_path": new_voice["sovits_path"],
        })
        assert committed.status_code == 200, committed.text
        bindings = client.get("/v1/edit-session/voice-bindings").json()["items"]
        pending = client.get("/v1/edit-session/snapshot").json()
        target_segment = next(s for s in pending["segments"] if s["segment_id"] == target_id)
        binding = next(b for b in bindings if b["voice_binding_id"] == target_segment["voice_binding_id"])
        assert (binding["model_id"], binding["model_revision"], binding["preset_id"], binding["preset_revision"]) == (
            target_model.model_id, target_model.model_revision, target_preset.preset_id, target_preset.preset_revision)
        observed.clear()
        rendered = client.post(f"/v1/edit-session/segments/{target_id}/rerender")
        assert rendered.status_code == 202, rendered.text
        _wait_for_terminal_job(client, rendered.json()["job"]["job_id"])
        after = client.get("/v1/edit-session/snapshot").json()
        target_contexts = [r for r in observed if r.segment.segment_id == target_id]
        assert target_contexts
        for resolved in target_contexts:
            assert resolved.voice_binding.model_id == "八奈见"
            assert Path(resolved.voice_binding.gpt_path) == Path(new_voice["gpt_path"])
            assert Path(resolved.voice_binding.sovits_path) == Path(new_voice["sovits_path"])
            assert Path(resolved.resolved_reference.reference_audio_path) == Path(new_voice["ref_audio"])
            assert resolved.resolved_reference.reference_language == new_voice["ref_lang"]
        old_by_id = {s["segment_id"]: s for s in initial["segments"]}
        for segment in after["segments"]:
            if segment["segment_id"] == target_id:
                assert segment["render_asset_id"] != old_by_id[target_id]["render_asset_id"]
                assert audio_hash(segment) != initial_hashes[target_id]
            else:
                assert segment["render_asset_id"] == old_by_id[segment["segment_id"]]["render_asset_id"]
                assert audio_hash(segment) == initial_hashes[segment["segment_id"]]
        project = tmp_path / "mixed-voices.neo"
        saved = client.post("/v1/projects/save", json={"target": str(project), "payload": {"project": {"project_id": after["document_id"]}}})
        assert saved.status_code == 200, saved.text
        assert client.post("/v1/projects/close").status_code == 200
        opened = client.post("/v1/projects/open", json={"path": str(project)})
        assert opened.status_code == 200 and opened.json()["capability"]["edit"], opened.text
        restored = client.get("/v1/edit-session/snapshot").json()
        assert [s["render_asset_id"] for s in restored["segments"]] == [s["render_asset_id"] for s in after["segments"]]
        exported = client.post("/v1/edit-session/exports/composition", json={
            "document_version": restored["document_version"], "target_dir": str(tmp_path / "export"), "overwrite_policy": "replace",
        })
        assert exported.status_code == 202, exported.text
        _wait_for_export_job(client, exported.json()["job"]["export_job_id"])
