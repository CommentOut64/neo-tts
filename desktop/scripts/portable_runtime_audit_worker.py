"""Minimal isolated launcher; executed only by the package's Python interpreter."""
import argparse
import ctypes
import ipaddress
import json
import os
import shutil
from pathlib import Path
import sys
import threading
import time
import urllib.parse


def loaded_modules():
    if sys.platform != "win32":
        return []
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    process = kernel.GetCurrentProcess()
    psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    psapi.GetModuleFileNameExW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    capacity = 4096
    for _ in range(5):
        modules = (wintypes.HMODULE * capacity)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        if needed.value <= ctypes.sizeof(modules):
            break
        required_count = (needed.value + ctypes.sizeof(wintypes.HMODULE) - 1) // ctypes.sizeof(wintypes.HMODULE)
        capacity = max(capacity * 2, required_count + 256)
    else:
        raise RuntimeError(
            f"EnumProcessModules buffer remained too small: needed={needed.value}, allocated={ctypes.sizeof(modules)}"
        )
    paths = []
    for module in modules[: needed.value // ctypes.sizeof(wintypes.HMODULE)]:
        value = ctypes.create_unicode_buffer(32768)
        length = psapi.GetModuleFileNameExW(process, module, value, len(value))
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length >= len(value):
            raise RuntimeError(f"GetModuleFileNameExW truncated module path at length {length}")
        paths.append(value.value)
    return paths


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()

    def audit(event, values):
        if event == "urllib.Request":
            host = urllib.parse.urlsplit(values[0]).hostname
            if host not in ("127.0.0.1", "localhost", "::1"):
                print("AUDIT_EXTERNAL_CONNECTION_BLOCKED", str(values[0]), flush=True)
                raise PermissionError("Audit run forbids non-loopback urllib requests")
        if event == "socket.connect":
            address = values[1]
            host = address[0] if isinstance(address, tuple) else ""
            loopback = host.lower() == "localhost" if isinstance(host, str) else False
            try:
                loopback = loopback or ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
            if not loopback:
                print("AUDIT_EXTERNAL_CONNECTION_BLOCKED", repr(address), flush=True)
                raise PermissionError("Audit run forbids non-loopback connections")
        if event in ("subprocess.Popen", "os.system", "os.spawn"):
            if event == "subprocess.Popen":
                executable, command = values[:2]
                system_cmd = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "system32/cmd.exe").lower()
                if executable and str(executable).lower() == system_cmd and str(command).lower() == system_cmd + ' /d /c "ver"':
                    print("AUDIT_READONLY_SYSTEM_PROBE", str(command), flush=True)
                    return
                # Match ordinary missing-executable behavior for optional probes
                # without creating an unrestricted child process.
                if executable is None and str(command) in ("lscpu", "ffmpeg -version", "avconv -version"):
                    program = str(command).split()[0]
                    if shutil.which(program) is None:
                        raise FileNotFoundError(2, "Optional executable absent from isolated PATH", program)
            print("AUDIT_CHILD_PROCESS_BLOCKED", repr(values), flush=True)
            raise PermissionError("Uninstrumented child processes are forbidden during offline audit")

    sys.addaudithook(audit)
    if sys.platform == "win32":
        import platform

        # 冻结的 stdlib platform._syscmd_ver 会不带 /d 启动 cmd.exe；改用 sys.getwindowsversion 避免拉起命令解释器。
        def _win32_api_ver(system="", release="", version="", supported_platforms=("win32", "win16", "dos")):
            if sys.platform not in supported_platforms:
                return system, release, version
            winver = sys.getwindowsversion()
            major, minor, build = getattr(winver, "platform_version", None) or winver[:3]
            return "Microsoft", "Windows", f"{major}.{minor}.{build}"

        platform._syscmd_ver = _win32_api_ver
    import torch
    import torchaudio
    import runtime
    device = os.environ["NEO_TTS_DEVICE"]
    tensor = torch.ones(1, device=device)
    if device == "cuda":
        torch.cuda.synchronize()
    evidence = {"python": sys.executable, "sys_path": sys.path, "torch": torch.__version__,
                "torch_file": torch.__file__, "torchaudio_file": torchaudio.__file__,
                "runtime_file": runtime.__file__, "torch_device": tensor.device.type,
                "device_name": torch.cuda.get_device_name() if device == "cuda" else "cpu",
                "network_guard": "Python socket non-loopback connects and child processes rejected; native networking not verified"}
    evidence["loaded_modules"] = loaded_modules()
    args.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    import uvicorn
    from backend.app.main import create_app
    app = create_app()
    server = None

    def observe():
        while server is None or not server.should_exit:
            try:
                cycle_started = time.time()
                cache = getattr(app.state, "model_cache", None)
                evidence["preset_prewarm_supported"] = hasattr(cache, "prepare_reference")
                observations = []
                for handle in list(getattr(cache, "_engines", {}).copy().values()):
                    backend = getattr(getattr(handle.engine, "_lease", None), "backend", None)
                    if backend is None:
                        continue
                    models = {}
                    for name in ("t2s_model", "vq_model"):
                        model = getattr(backend, name, None)
                        if model is not None:
                            parameter = next(model.parameters())
                            models[name] = {"device": str(parameter.device), "dtype": str(parameter.dtype)}
                    observations.append({"resident_device": handle.resident_device, "models": models})
                if observations:
                    evidence["models"] = observations
                evidence["loaded_modules"] = loaded_modules()
                evidence["python_modules"] = {name: str(module.__file__) for name, module in list(sys.modules.items())
                                              if getattr(module, "__file__", None)}
                evidence["observed_at"] = cycle_started
                temporary = args.evidence.with_suffix(".json.new")
                temporary.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary.replace(args.evidence)
            except Exception as error:
                print("AUDIT_OBSERVER_ERROR", repr(error), flush=True)
            time.sleep(0.5)

    from backend.app.cli import build_parser
    cli_args = build_parser().parse_args(["--host", "127.0.0.1", "--port", str(args.port)])
    evidence["cli_parser"] = vars(cli_args)
    args.evidence.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    server = uvicorn.Server(uvicorn.Config(app,
                                          host="127.0.0.1", port=args.port, log_config=None))

    def stop_watch():
        while not server.should_exit:
            if args.evidence.with_suffix(".stop").exists():
                server.should_exit = True
                return
            time.sleep(0.2)

    threading.Thread(target=stop_watch, daemon=True).start()
    threading.Thread(target=observe, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
