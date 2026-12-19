import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.app.schemas.preferences import (
    AppPreferencesResponse,
    AppPreferencesUpdate,
    CacheClearResponse,
    DiagnosticsResponse,
    RuntimePreferences,
)
from backend.app.schemas.system import PrepareExitResponse, SystemVersionResponse
from backend.app.services.app_exit_service import AppExitService
from backend.app.core.logging import get_logger

router = APIRouter(prefix="/v1/system", tags=["System"])
system_logger = get_logger("system")


class FolderSelectResponse(BaseModel):
    path: str | None


class FileSelectResponse(BaseModel):
    path: str | None


class ModelLoadingPreferences(BaseModel):
    preferred_model_id: str | None = None


@router.get("/model-loading")
def get_model_loading(request: Request):
    return request.app.state.model_warmup.describe()


@router.put("/model-loading")
def set_model_loading(body: ModelLoadingPreferences, request: Request):
    try:
        return request.app.state.model_warmup.configure(body.preferred_model_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _preferences(request: Request):
    service = getattr(request.app.state, "app_preferences_service", None)
    if service is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "RUNTIME_NOT_INITIALIZED", "message": "应用偏好服务尚未初始化。"},
        )
    return service


def _preferences_response(service) -> AppPreferencesResponse:
    doc = service.get()
    return AppPreferencesResponse(
        **doc.model_dump(mode="python"),
        runtime_effective=service.runtime_effective(),
    )


@router.get("/app-preferences", response_model=AppPreferencesResponse)
def get_app_preferences(request: Request):
    return _preferences_response(_preferences(request))


@router.put("/app-preferences", response_model=AppPreferencesResponse)
def update_app_preferences(body: AppPreferencesUpdate, request: Request):
    service = _preferences(request)
    try:
        service.update(body)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "SETTINGS_INVALID", "message": str(exc) or "设置参数无效。"},
        ) from exc
    except OSError as exc:
        system_logger.error("app preferences write failed: {}", exc)
        raise HTTPException(
            status_code=500,
            detail={"code": "SETTINGS_WRITE_FAILED", "message": "设置保存失败，请查看本地日志。"},
        ) from exc
    return _preferences_response(service)


@router.get("/runtime-preferences")
def get_runtime_preferences(request: Request):
    service = _preferences(request)
    return {
        "effective": service.runtime_effective().model_dump(mode="json"),
        "preferences": service.get().runtime.model_dump(mode="json"),
    }


@router.put("/runtime-preferences")
def update_runtime_preferences(body: RuntimePreferences, request: Request):
    service = _preferences(request)
    try:
        service.update(AppPreferencesUpdate(runtime=body))
    except (ValueError, OSError) as exc:
        system_logger.error("runtime preferences write failed: {}", exc)
        raise HTTPException(
            status_code=400,
            detail={"code": "SETTINGS_INVALID", "message": str(exc) or "运行设置无效。"},
        ) from exc
    return {
        "effective": service.runtime_effective().model_dump(mode="json"),
        "preferences": service.get().runtime.model_dump(mode="json"),
    }


def _dir_stats(path: Path) -> tuple[int, int]:
    entries = 0
    total_bytes = 0
    if not path.exists():
        return entries, total_bytes
    for child in path.rglob("*"):
        try:
            if child.is_file():
                entries += 1
                total_bytes += child.stat().st_size
        except OSError:
            continue
    return entries, total_bytes


@router.get("/diagnostics", response_model=DiagnosticsResponse)
def get_diagnostics(request: Request):
    service = _preferences(request)
    settings = request.app.state.settings
    assets_dir = Path(settings.edit_session_assets_dir)
    cache_entries, cache_bytes = _dir_stats(assets_dir)
    staging = assets_dir / "staging"
    previews = assets_dir / "formal" / "previews"
    staging_entries, _ = _dir_stats(staging)
    preview_entries, _ = _dir_stats(previews)
    resource_items = {
        "cnhubert": str(settings.cnhubert_base_path),
        "bert": str(settings.bert_path),
        "models_root": str(settings.models_root),
    }
    resources = {
        key: {"path": value, "exists": Path(value).exists()}
        for key, value in resource_items.items()
    }
    warmup = getattr(request.app.state, "model_warmup", None)
    model_loading = warmup.describe() if warmup is not None and hasattr(warmup, "describe") else {}
    return DiagnosticsResponse(
        logs_dir=str(settings.logs_dir),
        cache_entries=cache_entries,
        cache_bytes=cache_bytes,
        staging_entries=staging_entries,
        preview_entries=preview_entries,
        model_loading=model_loading,
        resources=resources,
        runtime_effective=service.runtime_effective(),
    )


@router.post("/maintenance/clear-caches", response_model=CacheClearResponse)
def clear_caches(request: Request):
    repository = getattr(request.app.state, "edit_session_repository", None)
    active_session = repository.get_active_session() if repository is not None else None
    if active_session is not None:
        runtime = getattr(request.app.state, "edit_session_runtime", None)
        if runtime is not None and hasattr(runtime, "has_active_job") and runtime.has_active_job():
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "CACHE_CLEAR_BUSY",
                    "message": "当前有生成任务正在进行，请先暂停或取消后再清理缓存。",
                },
            )
    asset_store = getattr(request.app.state, "edit_asset_store", None)
    if asset_store is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "RUNTIME_NOT_INITIALIZED", "message": "缓存服务尚未初始化。"},
        )
    staging_removed = int(asset_store.cleanup_expired_staging())
    previews_removed = int(asset_store.purge_expired_preview_assets())
    return CacheClearResponse(
        staging_removed=staging_removed,
        previews_removed=previews_removed,
        message="已清理过期临时缓存；正式工程与当前生成结果未受影响。",
    )


@router.post("/open-logs")
def open_logs_folder(request: Request):
    logs_dir = Path(request.app.state.settings.logs_dir).resolve()
    logs_dir.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(logs_dir))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(logs_dir)])
        else:
            subprocess.Popen(["xdg-open", str(logs_dir)])
    except Exception as exc:
        system_logger.error("open logs folder failed: {}", exc)
        raise HTTPException(
            status_code=404,
            detail={"code": "LOG_DIR_UNAVAILABLE", "message": "无法打开日志目录，请查看本地日志。"},
        ) from exc
    return {"ok": True, "path": str(logs_dir)}


def _build_app_exit_service(request: Request) -> AppExitService:
    warmup = getattr(request.app.state, "model_warmup", None)
    warmup_running = False
    if warmup is not None:
        request_stop = getattr(warmup, "request_stop", None)
        if callable(request_stop):
            request_stop()
        else:
            warmup.close()
        is_running = getattr(warmup, "is_running", None)
        warmup_running = bool(is_running()) if callable(is_running) else False
    return AppExitService(
        settings=request.app.state.settings,
        edit_session_repository=request.app.state.edit_session_repository,
        edit_session_runtime=request.app.state.edit_session_runtime,
        model_cache=getattr(request.app.state, "model_cache", None),
        editable_inference_gateway_cache=getattr(request.app.state, "editable_inference_gateway_cache", None),
        skip_model_cache_clear=warmup_running,
    )


_TK_DIALOG_RUNNER = """
import json, os, sys, tkinter as tk
from pathlib import Path
from tkinter import filedialog

if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

mode = sys.argv[1]
params = json.loads(sys.argv[2])
root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass

if sys.platform == "win32":
    def _bring_to_front():
        try:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            cur_pid = os.getpid()
            HWND_TOPMOST = -1
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_SHOWWINDOW = 0x0040
            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _cb(hwnd, _):
                pid = wintypes.DWORD()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == cur_pid and u32.IsWindowVisible(hwnd):
                    u32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
                    u32.SetForegroundWindow(hwnd)
                return True
            u32.EnumWindows(_cb, 0)
        except Exception:
            pass
    root.after(120, _bring_to_front)

kwargs = {}
initial_dir = params.get("initial_dir")
if isinstance(initial_dir, str) and initial_dir and Path(initial_dir).is_dir():
    kwargs["initialdir"] = initial_dir
if mode == "folder":
    kwargs["title"] = "请选择导出目录"
    selected = filedialog.askdirectory(**kwargs)
elif mode == "file":
    kwargs["title"] = "请选择文件"
    kwargs["filetypes"] = [tuple(pair) for pair in params.get("filetypes", [("所有文件", "*.*")])]
    selected = filedialog.askopenfilename(**kwargs)
elif mode == "save_file":
    kwargs["title"] = params.get("title") or "保存 .neo 工程"
    kwargs["filetypes"] = [tuple(pair) for pair in params.get("filetypes", [("NeoTTS 工程文件", "*.neo"), ("所有文件", "*.*")])]
    kwargs["confirmoverwrite"] = True
    default_ext = params.get("default_extension")
    if isinstance(default_ext, str) and default_ext:
        kwargs["defaultextension"] = default_ext
    initial_file = params.get("initial_file")
    if isinstance(initial_file, str) and initial_file:
        kwargs["initialfile"] = initial_file
    selected = filedialog.asksaveasfilename(**kwargs)
else:
    raise ValueError(f"unsupported dialog mode: {mode}")
root.destroy()
print(json.dumps({"path": selected if selected else None}, ensure_ascii=False))
""".strip()


def _run_tk_dialog_subprocess(mode: str, params: dict) -> str | None:
    run_kwargs: dict = {}
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(-1)
        except Exception:
            pass
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 1
        run_kwargs["startupinfo"] = startupinfo
    completed = subprocess.run(
        [sys.executable, "-c", _TK_DIALOG_RUNNER, mode, json.dumps(params, ensure_ascii=False)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        **run_kwargs,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "dialog subprocess failed").strip()
        system_logger.error("system dialog failed mode={} detail={}", mode, detail)
        raise HTTPException(status_code=500, detail=f"系统文件对话框打开失败: {detail}")
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    data = json.loads(lines[-1])
    path_val = data.get("path")
    return path_val if isinstance(path_val, str) and path_val else None


def _open_folder_dialog(initial_dir: str | None = None) -> str | None:
    return _run_tk_dialog_subprocess("folder", {"initial_dir": initial_dir})


def _build_file_dialog_filetypes(accept: str | None) -> list[tuple[str, str]]:
    if accept is None:
        return [("所有文件", "*.*")]
    extensions = []
    for raw_item in accept.split(","):
        normalized = raw_item.strip().lower()
        if not normalized:
            continue
        if not normalized.startswith("."):
            normalized = f".{normalized}"
        extensions.append(normalized)
    if not extensions:
        return [("所有文件", "*.*")]
    patterns = " ".join(f"*{extension}" for extension in extensions)
    return [("支持的文件", patterns), ("所有文件", "*.*")]


def _open_file_dialog(initial_dir: str | None = None, accept: str | None = None) -> str | None:
    return _run_tk_dialog_subprocess(
        "file",
        {
            "initial_dir": initial_dir,
            "filetypes": _build_file_dialog_filetypes(accept),
        },
    )


def _build_save_file_dialog_params(
    initial_dir: str | None = None,
    suggested_name: str | None = None,
    accept: str | None = ".neo",
) -> dict:
    extensions: list[str] = []
    if accept:
        for raw_item in accept.split(","):
            normalized = raw_item.strip().lower()
            if not normalized:
                continue
            if not normalized.startswith("."):
                normalized = f".{normalized}"
            extensions.append(normalized)

    if extensions == [".neo"]:
        filetypes = [("NeoTTS 工程文件", "*.neo"), ("所有文件", "*.*")]
        default_extension = ".neo"
    else:
        filetypes = _build_file_dialog_filetypes(accept)
        default_extension = extensions[0] if extensions else ""

    initial_file = None
    if isinstance(suggested_name, str) and suggested_name.strip():
        candidate = suggested_name.strip().replace("\\", "/").rsplit("/", 1)[-1].strip()
        if candidate:
            initial_file = candidate

    return {
        "title": "保存 .neo 工程",
        "initial_dir": initial_dir,
        "initial_file": initial_file,
        "default_extension": default_extension,
        "filetypes": filetypes,
    }


def _open_save_file_dialog(
    initial_dir: str | None = None,
    suggested_name: str | None = None,
    accept: str | None = ".neo",
) -> str | None:
    return _run_tk_dialog_subprocess(
        "save_file",
        _build_save_file_dialog_params(
            initial_dir=initial_dir,
            suggested_name=suggested_name,
            accept=accept,
        ),
    )


@router.get("/dialog/folder", response_model=FolderSelectResponse)
def open_folder_dialog(initial_dir: str | None = None):
    return FolderSelectResponse(path=_open_folder_dialog(initial_dir))


@router.get("/dialog/file", response_model=FileSelectResponse)
def open_file_dialog(initial_dir: str | None = None, accept: str | None = None):
    selected = _open_file_dialog(initial_dir, accept)
    system_logger.info(
        "file dialog completed accept={} selected={}",
        accept,
        bool(selected),
    )
    return FileSelectResponse(path=selected)


@router.get("/dialog/save-file", response_model=FileSelectResponse)
def open_save_file_dialog(
    initial_dir: str | None = None,
    suggested_name: str | None = None,
    accept: str | None = ".neo",
):
    selected = _open_save_file_dialog(
        initial_dir=initial_dir,
        suggested_name=suggested_name,
        accept=accept,
    )
    system_logger.info(
        "save file dialog completed accept={} selected={}",
        accept,
        bool(selected),
    )
    return FileSelectResponse(path=selected)


@router.post("/prepare-exit", response_model=PrepareExitResponse)
def prepare_exit(request: Request) -> PrepareExitResponse:
    return _build_app_exit_service(request).prepare_exit()


@router.get("/version", response_model=SystemVersionResponse)
def get_version(request: Request) -> SystemVersionResponse:
    settings = request.app.state.settings
    return SystemVersionResponse(
        version=settings.display_version,
        build_version=settings.app_version,
    )
