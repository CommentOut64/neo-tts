import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend.app.inference.model_cache import PyTorchModelCache
from backend.app.main import create_app
from backend.app.services.model_warmup import ModelWarmupService
from runtime.gsv.frontend_pool import SharedFrontendPool, content_revision
from runtime.gsv.resource_identity import file_revision


class Catalog:
    def get_model(self, model_id):
        if model_id == "missing":
            raise LookupError(model_id)
        return SimpleNamespace(
            model_id=model_id,
            gpt_path_hint=f"{model_id}.ckpt",
            sovits_path_hint=f"{model_id}.pth",
        )


def test_preload_target_priority_and_last_use_persistence(test_app_settings, tmp_path):
    cache = SimpleNamespace(set_use_callback=lambda callback: None)
    settings = replace(test_app_settings, preload_voice_ids=())
    service = ModelWarmupService(
        settings=settings, model_cache=cache, catalog=Catalog()
    )
    try:
        assert list(service._targets()) == [("neuro2", "neuro2.ckpt", "neuro2.pth")]
        gpt, sovits = tmp_path / "last.ckpt", tmp_path / "last.pth"
        gpt.write_bytes(b"gpt")
        sovits.write_bytes(b"sovits")
        service.record_use(str(gpt), str(sovits))
        assert list(service._targets()) == [(None, str(gpt), str(sovits))]
        service.configure("chosen")
        assert list(service._targets()) == [("chosen", "chosen.ckpt", "chosen.pth")]
        saved = json.loads(service._file.read_text(encoding="utf-8"))
        assert saved["last_used"]["gpt_path"] == str(gpt)
        explicit = ModelWarmupService(
            settings=replace(settings, preload_voice_ids=("explicit",)),
            model_cache=cache,
            catalog=Catalog(),
        )
        try:
            assert list(explicit._targets()) == [
                ("explicit", "explicit.ckpt", "explicit.pth")
            ]
        finally:
            explicit.close()
    finally:
        service.close()


def test_background_resources_do_not_block_api_and_shutdown_waits(
    test_app_settings, monkeypatch
):
    started, proceed = threading.Event(), threading.Event()
    events = []

    class Cache:
        def __init__(self, **kwargs):
            pass

        def prepare_resources(self):
            events.append("resources")
            started.set()
            assert proceed.wait(5)

        def get_model_handle(self, **kwargs):
            events.append("model")

        def clear(self):
            events.append("clear")

    monkeypatch.setattr("backend.app.inference.model_cache.PyTorchModelCache", Cache)
    app = create_app(
        settings=replace(
            test_app_settings, preload_on_start=True, preload_voice_ids=("demo",)
        )
    )
    with TestClient(app) as client:
        try:
            assert started.wait(2)
            # These requests must finish while the loader is still suspended.
            assert client.get("/health").json() == {"status": "ok"}
            state = client.get("/v1/system/model-loading").json()
            assert state["status"] == "loading"
            assert state["stage"] == "resources"
            assert client.get("/v1/system/version").status_code == 200
        finally:
            proceed.set()
        app.state.model_warmup.future.result(timeout=5)
    assert events == ["resources", "model", "clear"]


def test_model_loading_preferences_api_is_persistent_and_validated(test_app_settings):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        # Catalog-less fixtures have no selectable model; clearing remains valid.
        assert (
            client.put(
                "/v1/system/model-loading", json={"preferred_model_id": "missing"}
            ).status_code
            == 404
        )
        response = client.put(
            "/v1/system/model-loading", json={"preferred_model_id": None}
        )
        assert response.status_code == 200
        assert response.json()["preferred_model_id"] is None
    saved = json.loads(
        (test_app_settings.user_data_root / "inference/model_loading.json").read_text(
            encoding="utf-8"
        )
    )
    assert saved["preferred_model_id"] is None


def test_tts_model_wait_keeps_event_loop_responsive(test_app_settings):
    import asyncio
    import httpx
    import numpy as np
    from backend.app.services.inference_runtime import InferenceRuntimeController

    entered, proceed = threading.Event(), threading.Event()

    class Engine:
        def synthesize_stream(self, request, **kwargs):
            entered.set()
            assert proceed.wait(3)
            return 32000, iter([np.zeros(32, dtype=np.float32)])

    async def scenario():
        app = create_app(settings=test_app_settings)
        app.state.inference_engine = Engine()
        app.state.inference_runtime = InferenceRuntimeController()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            inference = asyncio.create_task(
                client.post(
                    "/v1/audio/speech", json={"input": "hello", "voice": "demo"}
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                response = await asyncio.wait_for(client.get("/health"), timeout=1)
                assert response.status_code == 200
                assert not inference.done()
            finally:
                proceed.set()
            assert (await inference).status_code == 200

    asyncio.run(scenario())


def test_simultaneous_warmup_and_request_construct_model_once(tmp_path):
    gpt, sovits = tmp_path / "gpt.ckpt", tmp_path / "sovits.pth"
    gpt.write_bytes(b"gpt")
    sovits.write_bytes(b"sovits")
    started, proceed = threading.Event(), threading.Event()
    calls = []

    def factory(*args):
        calls.append(args)
        started.set()
        assert proceed.wait(5)
        return SimpleNamespace(resident_device="cpu")

    cache = PyTorchModelCache(
        project_root=tmp_path,
        cnhubert_base_path="hubert",
        bert_path="bert",
        inference_device="cpu",
        engine_factory=factory,
    )
    with ThreadPoolExecutor(max_workers=3) as executor:
        warmup = executor.submit(cache.get_model_handle, gpt, sovits)
        try:
            assert started.wait(2)
            request = executor.submit(cache.acquire_model_handle, gpt, sovits)
            request2 = executor.submit(cache.acquire_model_handle, gpt, sovits)
        finally:
            proceed.set()
        assert warmup.result(timeout=5) is request.result(timeout=5)
        assert request.result() is request2.result(timeout=5)
    assert len(calls) == 1
    assert warmup.result().active_count == 2
    cache.release_model_handle(warmup.result().cache_key)
    cache.release_model_handle(warmup.result().cache_key)
    cache.clear()


def test_loading_failure_is_retryable_and_clear_does_not_publish_inflight(tmp_path):
    gpt, sovits = tmp_path / "gpt", tmp_path / "sovits"
    gpt.write_bytes(b"gpt")
    sovits.write_bytes(b"sovits")
    calls, closed = [], []

    def factory(*args):
        calls.append(True)
        if len(calls) == 1:
            raise ValueError("failed load")
        cache.clear()
        return SimpleNamespace(close=lambda: closed.append(True))

    cache = PyTorchModelCache(
        project_root=tmp_path,
        cnhubert_base_path="hubert",
        bert_path="bert",
        inference_device="cpu",
        engine_factory=factory,
    )
    import pytest

    with pytest.raises(ValueError, match="failed load"):
        cache.get_model_handle(gpt, sovits)
    with pytest.raises(RuntimeError, match="cleared during loading"):
        cache.get_model_handle(gpt, sovits)
    assert len(calls) == 2
    assert closed == [True]
    assert not cache._engines


def test_shared_pool_concurrent_acquire_is_single_construction(tmp_path):
    paths = [tmp_path / name for name in ("hubert", "bert", "sv")]
    for path in paths:
        path.write_bytes(path.name.encode())
    pool, calls = SharedFrontendPool(), []

    def factory():
        calls.append(True)
        return {"model": object()}

    def acquire():
        return pool.acquire(
            cnhubert_path=paths[0],
            bert_path=paths[1],
            sv_path=paths[2],
            device="cpu",
            dtype="float32",
            factory=factory,
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        leases = list(executor.map(lambda _: acquire(), range(4)))
    assert len(calls) == 1
    assert all(value is leases[0][1] for _, value in leases)
    for key, _ in leases:
        pool.release(key)
    assert not pool._entries


def test_resource_identity_reuses_reads_and_detects_changes(tmp_path, monkeypatch):
    file = tmp_path / "weights"
    file.write_bytes(b"first")
    from pathlib import Path

    original = Path.open
    reads = []

    def counted(self, *args, **kwargs):
        if args and args[0] == "rb":
            reads.append(str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    first = file_revision(file)
    assert file_revision(file) == first
    directory_first = content_revision(tmp_path)
    assert content_revision(tmp_path) == directory_first
    assert len(reads) == 2
    file.write_bytes(b"updated-weights")
    assert file_revision(file) != first
    assert content_revision(tmp_path) != directory_first


def test_acquire_rechecks_handle_after_concurrent_clear(tmp_path, monkeypatch):
    gpt, sovits = tmp_path / "gpt", tmp_path / "sovits"
    gpt.write_bytes(b"gpt")
    sovits.write_bytes(b"sovits")
    closed = []
    cache = PyTorchModelCache(
        project_root=tmp_path,
        cnhubert_base_path="hubert",
        bert_path="bert",
        inference_device="cpu",
        engine_factory=lambda *args: SimpleNamespace(
            resident_device="cpu", close=lambda: closed.append(True)
        ),
    )
    original = cache.get_model_handle
    calls = []

    def interrupted(*args, **kwargs):
        handle = original(*args, **kwargs)
        calls.append(handle)
        if len(calls) == 1:
            cache.clear()
        return handle

    monkeypatch.setattr(cache, "get_model_handle", interrupted)
    acquired = cache.acquire_model_handle(gpt, sovits)
    assert acquired is calls[1]
    assert acquired.active_count == 1
    assert closed == [True]
    cache.release_model_handle(acquired.cache_key)
    cache.clear()
