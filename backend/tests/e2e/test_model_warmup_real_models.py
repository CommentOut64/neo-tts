"""Real loading overlapped with first inference and independent HTTP requests."""

import io
import os
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from backend.app.core.settings import get_settings
from backend.app.main import create_app


@pytest.mark.skipif(
    os.getenv("GPT_SOVITS_E2E") != "1", reason="Real models require GPT_SOVITS_E2E=1"
)
@pytest.mark.parametrize("device", ["cpu", "cuda"])
def test_real_background_loading_and_first_inference_share_resources(
    tmp_path, device, monkeypatch
):
    import torch

    if device == "cuda" and not torch.cuda.is_available():
        pytest.skip("CUDA unavailable")
    base = get_settings()
    monkeypatch.setenv("NEO_TTS_DISABLE_FILE_ASSOC", "1")
    monkeypatch.setenv("NEO_TTS_LOGS_ROOT", str(tmp_path / "logs"))
    settings = replace(
        base,
        user_data_root=tmp_path,
        preload_on_start=True,
        preload_voice_ids=("neuro2",),
        inference_device=device,
        inference_dtype="auto",
        user_models_dir=tmp_path / "models",
        projects_dir=tmp_path / "projects",
        inference_params_cache_file=tmp_path / "params.json",
        synthesis_results_dir=tmp_path / "results",
        edit_session_db_file=tmp_path / "session.db",
        edit_session_assets_dir=tmp_path / "assets",
        edit_session_exports_dir=tmp_path / "exports",
    )
    app = create_app(settings=settings)
    latencies = []
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as executor:
        cache = app.state.model_cache
        inference = executor.submit(
            client.post, "/v1/audio/speech", json={"input": "你好。", "voice": "neuro2"}
        )
        while not inference.done():
            started = time.perf_counter()
            assert client.get("/health").status_code == 200
            assert client.get("/v1/system/model-loading").status_code == 200
            latencies.append(time.perf_counter() - started)
            time.sleep(0.05)
        response = inference.result(timeout=300)
        app.state.model_warmup.future.result(timeout=300)
        assert response.status_code == 200, response.text
        with wave.open(io.BytesIO(response.content), "rb") as audio:
            assert audio.getnframes() > 0
        assert len(cache._engines) == 1
        assert len(cache._frontend_pool._entries) == 1
        assert len(cache._frontend_pool._g2pw_entries) == 1
        assert app.state.model_warmup.describe()["status"] == "ready"
        handle = next(iter(cache._engines.values()))
        assert (
            next(handle.engine._lease.backend.t2s_model.parameters()).device.type
            == device
        )
        assert latencies and max(latencies) < 2.0
        print(
            f"device={device} concurrent_api_max_ms={max(latencies) * 1000:.1f} probes={len(latencies)}"
        )
        # Switching away from the startup model reuses the same shared models.
        second = client.post(
            "/v1/audio/speech", json={"input": "你好。", "voice": "hutao1"}
        )
        assert second.status_code == 200, second.text
        assert len(cache._frontend_pool._entries) == 1
        assert len(cache._frontend_pool._g2pw_entries) == 1
        used = app.state.model_warmup._preferences["last_used"]
        assert "hutao" in used["gpt_path"].lower()
    assert not cache._frontend_pool._entries
    assert not cache._frontend_pool._g2pw_entries
    assert not cache._engines
