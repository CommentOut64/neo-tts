"""Application-owned background loading; runtime owns the shared resources."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend.app.core.logging import get_logger

logger = get_logger("model_warmup")


class ModelWarmupService:
    def __init__(self, *, settings, model_cache, catalog) -> None:
        self._settings = settings
        self._cache = model_cache
        self._catalog = catalog
        self._file = settings.user_data_root / "inference" / "model_loading.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="model-warmup"
        )
        self._state = {
            "status": "idle",
            "stage": "idle",
            "model_id": None,
            "error": None,
        }
        try:
            self._preferences = json.loads(self._file.read_text(encoding="utf-8"))
            if not isinstance(self._preferences, dict):
                raise ValueError("Invalid model loading preferences")
        except (OSError, ValueError):
            self._preferences = {}
        self.future = None
        register = getattr(model_cache, "set_use_callback", None)
        if callable(register):
            register(self.record_use)

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self._preferences, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self._file)

    def record_use(self, gpt_path: str, sovits_path: str) -> None:
        with self._lock:
            used = {"gpt_path": gpt_path, "sovits_path": sovits_path}
            if self._preferences.get("last_used") != used:
                self._preferences["last_used"] = used
                self._save()

    def configure(self, model_id: str | None) -> dict:
        if model_id is not None:
            self._catalog.get_model(model_id)
        with self._lock:
            self._preferences["preferred_model_id"] = model_id
            self._save()
        return self.describe()

    def describe(self) -> dict:
        with self._lock:
            return {
                **self._state,
                "preferred_model_id": self._preferences.get("preferred_model_id"),
            }

    def start(self) -> None:
        if self._settings.preload_on_start and self.future is None:
            self.future = self._executor.submit(self._run)

    def _targets(self):
        from backend.app.repositories.voice_repository import VoiceRepository
        from backend.app.core.path_resolution import resolve_runtime_path

        def target(model_id):
            try:
                model = self._catalog.get_model(model_id)
                return model_id, model.gpt_path_hint, model.sovits_path_hint
            except LookupError:
                voice = VoiceRepository(
                    config_path=self._settings.voices_config_path,
                    settings=self._settings,
                ).get_voice(model_id)

                def resolve(path):
                    return str(
                        resolve_runtime_path(
                            path,
                            project_root=self._settings.project_root,
                            user_data_root=self._settings.user_data_root,
                            resources_root=self._settings.resources_root,
                            managed_voices_dir=self._settings.managed_voices_dir,
                        )
                    )

                return (
                    model_id,
                    resolve(voice["gpt_path"]),
                    resolve(voice["sovits_path"]),
                )

        with self._lock:
            preferred = self._preferences.get("preferred_model_id")
            last = self._preferences.get("last_used", {})
        explicit = self._settings.preload_voice_ids or (
            (preferred,) if preferred else ()
        )
        for model_id in explicit:
            try:
                yield target(model_id)
            except LookupError:
                logger.warning("预热指定模型不存在 model_id={}", model_id)
        if explicit:
            return
        if isinstance(last, dict) and all(
            isinstance(last.get(k), str) and Path(last[k]).is_file()
            for k in ("gpt_path", "sovits_path")
        ):
            yield None, last["gpt_path"], last["sovits_path"]
            return
        # Upgrade the existing parameter cache on first use of this service.
        try:
            payload = json.loads(
                self._settings.inference_params_cache_file.read_text(encoding="utf-8")
            )["payload"]
            previous_id = (
                (payload.get("model_id") or payload.get("voice_id"))
                if isinstance(payload, dict)
                else None
            )
            if previous_id:
                yield target(previous_id)
                return
        except (OSError, ValueError, KeyError, LookupError):
            pass
        try:
            yield target("neuro2")
        except LookupError:
            logger.info("默认预热模型 neuro2 不存在，仅准备共享资源")

    def _run(self) -> None:
        try:
            with self._lock:
                self._state.update(status="loading", stage="resources", error=None)
            prepare = getattr(self._cache, "prepare_resources", None)
            if callable(prepare):
                prepare()
            for model_id, gpt_path, sovits_path in self._targets():
                if self._stop.is_set():
                    break
                with self._lock:
                    self._state.update(stage="model", model_id=model_id)
                get_handle = (
                    getattr(self._cache, "get_model_handle", None)
                    or self._cache.get_engine
                )
                get_handle(gpt_path=gpt_path, sovits_path=sovits_path)
            with self._lock:
                self._state.update(
                    status="stopped" if self._stop.is_set() else "ready", stage="idle"
                )
            logger.info("后台模型预热完成")
        except Exception:
            with self._lock:
                self._state.update(status="failed", error="MODEL_WARMUP_FAILED")
            logger.exception("后台模型预热失败，首次推理可重新尝试加载")

    def is_running(self) -> bool:
        return self.future is not None and not self.future.done()

    def request_stop(self) -> None:
        """非阻塞通知后台预热停止：用于应用退出阶段，避免阻塞等待大模型加载完成。"""
        self._stop.set()
        if self.future is not None:
            self.future.cancel()

    def close(self) -> None:
        self._stop.set()
        # Never cancel a running loader and clear its pool underneath it.
        self._executor.shutdown(wait=True, cancel_futures=True)
