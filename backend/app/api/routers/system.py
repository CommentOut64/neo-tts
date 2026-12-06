import json
import subprocess
import sys

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.app.schemas.system import PrepareExitResponse, SystemVersionResponse
from backend.app.services.app_exit_service import AppExitService
from backend.app.services.inference_residual_service import InferenceResidualService
from backend.app.services.synthesis_result_store import SynthesisResultStore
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


def _build_result_store(request: Request) -> SynthesisResultStore:
    existing = getattr(request.app.state, "synthesis_result_store", None)
    if existing is not None:
        return existing
    settings = request.app.state.settings
    store = SynthesisResultStore(
        project_root=settings.project_root,
        results_dir=settings.synthesis_results_dir,
    )
    request.app.state.synthesis_result_store = store
    return store


def _build_inference_residual_service(request: Request) -> InferenceResidualService:
    return InferenceResidualService(
        settings=request.app.state.settings,
        runtime=request.app.state.inference_runtime,
        result_store=_build_result_store(request),
    )


def _build_app_exit_service(request: Request) -> AppExitService:
    warmup = getattr(request.app.state, "model_warmup", None)
    if warmup is not None:
        warmup.close()
    return AppExitService(
        settings=request.app.state.settings,
        edit_session_repository=request.app.state.edit_session_repository,
        edit_session_runtime=request.app.state.edit_session_runtime,
        inference_runtime=request.app.state.inference_runtime,
        residual_service=_build_inference_residual_service(request),
        model_cache=getattr(request.app.state, "model_cache", None),
        editable_inference_gateway_cache=getattr(request.app.state, "editable_inference_gateway_cache", None),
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
