from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import os

from fastapi import FastAPI

from backend.app.core.logging import get_logger
from backend.app.core.path_resolution import resolve_runtime_path
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.repositories.voice_repository import VoiceRepository
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.edit_session_maintenance_service import EditSessionMaintenanceService
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.export_service import ExportService
from backend.app.services.inference_params_cache import InferenceParamsCacheStore
from backend.app.services.inference_runtime import InferenceRuntimeController
from backend.app.services.synthesis_result_store import SynthesisResultStore
from backend.app.services.project_library_service import ProjectLibraryService
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.services.windows_file_association import ensure_neo_file_icon_registered

lifespan_logger = get_logger("lifespan")


def _resolve_runtime_voice_path(app: FastAPI, raw_path: str) -> str:
    settings = app.state.settings
    return str(
        resolve_runtime_path(
            raw_path,
            project_root=settings.project_root,
            user_data_root=settings.user_data_root,
            resources_root=settings.resources_root,
            managed_voices_dir=settings.managed_voices_dir,
        )
    )


def _preload_configured_voices(app: FastAPI, model_cache) -> None:
    settings = app.state.settings
    if not settings.preload_on_start or not settings.preload_voice_ids:
        return

    repository = VoiceRepository(config_path=settings.voices_config_path, settings=settings)
    for voice_id in settings.preload_voice_ids:
        try:
            voice = repository.get_voice(voice_id)
        except LookupError as exc:
            lifespan_logger.warning("启动预加载跳过，未找到音色 voice_id={} reason={}", voice_id, exc)
            continue

        try:
            resolved_gpt_path = _resolve_runtime_voice_path(app, str(voice["gpt_path"]))
            resolved_sovits_path = _resolve_runtime_voice_path(app, str(voice["sovits_path"]))
            get_model_handle = getattr(model_cache, "get_model_handle", None)
            if callable(get_model_handle):
                handle = get_model_handle(
                    gpt_path=resolved_gpt_path,
                    sovits_path=resolved_sovits_path,
                )
                handle.pinned = True
            else:
                model_cache.get_engine(
                    gpt_path=resolved_gpt_path,
                    sovits_path=resolved_sovits_path,
                )
            lifespan_logger.info("启动预加载完成 voice_id={}", voice_id)
        except Exception as exc:
            lifespan_logger.warning("启动预加载失败 voice_id={} reason={}", voice_id, exc)


def _ensure_windows_neo_file_association(settings) -> None:
    """在 Windows 启动阶段幂等确保 `.neo` 工程文件绑定到随包图标。"""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("NEO_TTS_DISABLE_FILE_ASSOC") == "1":
        return
    try:
        result = ensure_neo_file_icon_registered(
            app_core_root=settings.app_core_root,
            project_root=settings.project_root,
            user_data_root=settings.user_data_root,
        )
        if result.status == "registered":
            lifespan_logger.info("已自动绑定 .neo 文件图标 path={}", result.icon_path)
        else:
            lifespan_logger.debug(
                "跳过 .neo 文件图标绑定 status={} detail={}",
                result.status,
                result.detail,
            )
    except Exception as exc:
        lifespan_logger.warning("自动绑定 .neo 文件图标失败 reason={}", exc)


@asynccontextmanager
async def app_lifespan(app: FastAPI):
    from backend.app.inference.engine import PyTorchInferenceEngine
    from backend.app.inference.model_cache import PyTorchModelCache, build_model_cache_from_settings

    settings = app.state.settings
    _ensure_windows_neo_file_association(settings)
    model_cache = build_model_cache_from_settings(
        settings=settings,
        model_cache_cls=PyTorchModelCache,
    )
    _preload_configured_voices(app, model_cache)
    inference_engine = PyTorchInferenceEngine(
        model_cache=model_cache,
        project_root=settings.project_root,
    )
    inference_runtime = InferenceRuntimeController()
    synthesis_result_store = SynthesisResultStore(
        project_root=settings.project_root,
        results_dir=settings.synthesis_results_dir,
    )
    inference_params_cache_store = InferenceParamsCacheStore(
        project_root=settings.project_root,
        cache_file=settings.inference_params_cache_file,
    )
    edit_session_repository = EditSessionRepository(
        project_root=settings.project_root,
        db_file=settings.edit_session_db_file,
    )
    edit_session_repository.initialize_schema()
    edit_asset_store = EditAssetStore(
        project_root=settings.project_root,
        assets_dir=settings.edit_session_assets_dir,
        export_root=settings.edit_session_exports_dir,
        staging_ttl_seconds=settings.edit_session_staging_ttl_seconds,
    )
    edit_session_runtime = EditSessionRuntime()
    project_library_service = ProjectLibraryService(
        user_data_root=settings.user_data_root,
        default_projects_dir=settings.projects_dir,
    )
    project_session_service = ProjectSessionService(
        user_data_root=settings.user_data_root,
        asset_store=edit_asset_store,
        edit_session_repository=edit_session_repository,
        edit_session_runtime=edit_session_runtime,
        project_library=project_library_service,
    )
    edit_session_export_service = ExportService(
        repository=edit_session_repository,
        asset_store=edit_asset_store,
        asset_pinner=project_session_service.pin_assets,
        lifecycle_lock=edit_session_runtime.lifecycle_lock,
    )
    try:
        builtin_voices = VoiceRepository(
            config_path=settings.voices_config_path,
            settings=settings,
        ).list_voices()
    except Exception as exc:
        lifespan_logger.warning("项目模型目录初始化跳过内置音色 reason={}", exc)
        builtin_voices = []
    app.state.model_catalog = ModelCatalogService(
        user_data_root=settings.user_data_root,
        builtin_voices=builtin_voices,
        resolve_path=lambda value: resolve_runtime_path(
            value, project_root=settings.project_root, user_data_root=settings.user_data_root,
            resources_root=settings.resources_root, managed_voices_dir=settings.managed_voices_dir,
        ),
        max_preset_audio_bytes=settings.max_preset_audio_bytes,
    )
    project_session_service.set_model_catalog(app.state.model_catalog)
    edit_session_maintenance_service = EditSessionMaintenanceService(
        repository=edit_session_repository,
        asset_store=edit_asset_store,
        runtime=edit_session_runtime,
        project_session=project_session_service,
    )
    await edit_session_maintenance_service.reconcile_on_startup()
    cleanup_task = asyncio.create_task(edit_session_maintenance_service.run_periodic_loop())
    app.state.model_cache = model_cache
    app.state.inference_engine = inference_engine
    app.state.inference_runtime = inference_runtime
    app.state.synthesis_result_store = synthesis_result_store
    app.state.inference_params_cache_store = inference_params_cache_store
    app.state.edit_session_repository = edit_session_repository
    app.state.edit_asset_store = edit_asset_store
    app.state.edit_session_runtime = edit_session_runtime
    app.state.edit_session_export_service = edit_session_export_service
    app.state.edit_session_maintenance_service = edit_session_maintenance_service
    app.state.edit_session_cleanup_task = cleanup_task
    app.state.project_library_service = project_library_service
    app.state.project_session_service = project_session_service
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await cleanup_task
        finally:
            model_cache.clear()
