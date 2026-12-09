"""Audit an extracted portable runtime without Electron or development packages.

The unmodified baseline must pass every required case before trial can move files.
Reports are evidence, not a claim that untested hardware is supported.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from portable_runtime_audit_scenarios import AuditFailure, check_wav

DEFAULT_SOURCE = Path(__file__).resolve().parents[1] / "release/0.2.3/NeoTTS-Portable-cu128"
EXPERIMENT_ROOT = Path(__file__).resolve().parents[1] / ".manual-runtime-pruning"
CASES = {
    "S01": "imports, startup, health and resource provenance",
    "S02": "model catalog, reference and prewarm",
    "S03": "supported language real TTS",
    "S04": "reference upload, wav format and parameters",
    "S05": "model import, presets and voice switching",
    "S06": "editable initialization, jobs, SSE and assets",
    "S07": "editing, bindings, undo and redo",
    "S08": "boundaries, audio ranges and exports",
    "S09": "pause, checkpoint and resume",
    "S10": "cancel, cleanup and rerun",
    "S11": "project save, open and rename",
    "S12": "process restart and recovery",
    "S13": "resource release and clean exit",
    "S14": "documented input rejection",
}


def _raise_walk_error(error: OSError) -> None:
    raise error


def stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".new")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def append_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"at": stamp(), **payload}, ensure_ascii=False) + "\n")


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def within(path: Path, root: Path) -> Path:
    # Resolve only after checking every existing ancestor: a junction can point
    # back inside the allowed root and otherwise disappear from the check.
    for ancestor in (path, *path.parents):
        if ancestor.exists():
            reject_link(ancestor)
    resolved = path.resolve()
    if resolved == root.resolve() or root.resolve() not in resolved.parents:
        raise AuditFailure(f"Path is not a child of the allowed root: {path}")
    return resolved


def reject_link(path: Path) -> None:
    info = path.lstat()
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
        raise AuditFailure(f"Reparse points are not allowed: {path}")


def files(root: Path):
    reject_link(root)
    for directory, names, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        for name in names:
            reject_link(Path(directory) / name)
        for name in sorted(filenames):
            path = Path(directory) / name
            reject_link(path)
            yield path


def inventory(root: Path) -> dict:
    entries = []
    for path in files(root):
        info = path.stat()
        entries.append({"path": path.relative_to(root).as_posix(), "bytes": info.st_size,
                        "sha256": digest(path), "identity": [info.st_dev, info.st_ino]})
    entries.sort(key=lambda item: item["path"])
    return {"root": str(root.resolve()), "at": stamp(), "files": entries,
            "bytes": sum(item["bytes"] for item in entries), "count": len(entries)}


def verify_inventory(root: Path, reference: dict) -> None:
    actual_paths = {path.relative_to(root).as_posix() for path in files(root)}
    expected_paths = {item["path"] for item in reference["files"]}
    if actual_paths != expected_paths:
        raise AuditFailure(f"Inventory paths changed in {root}: {actual_paths ^ expected_paths}")
    for index, item in enumerate(reference["files"], 1):
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise AuditFailure(f"Unsafe inventory path: {relative}")
        # files() already checked each ancestor and file for reparse points.
        # Repeat only content checks, not every ancestor stat for 28k files.
        path = root / relative
        if path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]:
            raise AuditFailure(f"Inventory content changed: {path}")
        if index % 1000 == 0:
            print(f"Verifying {root.name}: {index}/{reference['count']}", flush=True)


def copy_independent(source: Path, destination: Path, reference: dict) -> None:
    if destination.exists():
        raise AuditFailure(f"Refusing to overwrite an experiment copy: {destination}")
    destination.mkdir(parents=True)
    source_ids = {tuple(item["identity"]) for item in reference["files"]}
    for index, item in enumerate(reference["files"], 1):
        origin = source / item["path"]
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise AuditFailure(f"Unsafe copy path: {relative}")
        reject_link(origin)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        info = target.stat()
        if (info.st_dev, info.st_ino) in source_ids or info.st_nlink != 1:
            raise AuditFailure(f"Copy shares file identity: {target}")
        if info.st_size != item["bytes"] or digest(target) != item["sha256"]:
            raise AuditFailure(f"Copy integrity failed: {target}")
        if index % 1000 == 0:
            print(f"Copying {destination.name}: {index}/{reference['count']}", flush=True)


def prepare_augmented(source_workspace: Path, workspace: Path, dictionary: Path) -> dict:
    """Versioned local resource addition; never rewrite the original inventory."""
    source_workspace = within(source_workspace, EXPERIMENT_ROOT)
    workspace = within(workspace, EXPERIMENT_ROOT)
    if workspace.exists():
        raise AuditFailure(f"Workspace already exists: {workspace}")
    if source_workspace == workspace or source_workspace in workspace.parents or workspace in source_workspace.parents:
        raise AuditFailure("Source and augmented workspace must be disjoint")
    if not source_workspace.is_dir():
        raise AuditFailure(f"Source workspace does not exist: {source_workspace}")
    clean = within(source_workspace / "candidate", source_workspace)
    reference = read_json(within(source_workspace / "inventory/source.json", source_workspace))
    verify_inventory(clean, reference)
    resource = inventory(dictionary)
    expected = {"COPYING", "char.bin", "left-id.def", "matrix.bin", "pos-id.def", "rewrite.def", "right-id.def", "sys.dic", "unk.dic"}
    if {item["path"] for item in resource["files"]} != expected or resource["bytes"] != 107304813:
        raise AuditFailure("OpenJTalk 1.11 resource file set or byte count is unexpected")
    if "Redistribution and use" not in (dictionary / "COPYING").read_text():
        raise AuditFailure("OpenJTalk redistribution license is missing")
    workspace.mkdir(parents=True)
    write_json(workspace / "inventory/source.json", reference)
    write_json(workspace / "inventory/openjtalk.json", resource)
    relative_dictionary = Path("packages/runtime/py311-cu128-v1/runtime/python/Lib/site-packages/pyopenjtalk/open_jtalk_dic_utf_8-1.11")
    for name in ("baseline", "candidate"):
        copy_independent(clean, workspace / name, reference)
        copy_independent(dictionary, workspace / name / relative_dictionary, resource)
    augmented = inventory(workspace / "baseline")
    if augmented["bytes"] != 9142191703 or augmented["count"] != 28675:
        raise AuditFailure("Augmented baseline size differs from expected source + dictionary")
    write_json(workspace / "inventory/baseline.json", augmented)
    verify_inventory(workspace / "candidate", augmented)
    manifest = {"schema": 2, "source": reference["root"], "source_workspace": str(source_workspace),
                "baseline_inventory": "inventory/baseline.json", "bytes": augmented["bytes"],
                "count": augmented["count"], "created_at": stamp(), "baseline_pass": False,
                "augmentation": {"resource": "OpenJTalk dictionary 1.11", "bytes": resource["bytes"],
                                 "source": str(dictionary), "license": "COPYING retained", "network_used": False}}
    write_json(workspace / "experiment.json", manifest)
    append_json(workspace / "reports/ledger.jsonl", {"phase": "augmented-inventory", "status": "complete", **manifest})
    return manifest


def prepare(source: Path, workspace: Path) -> dict:
    for ancestor in (source, *source.parents):
        if ancestor.exists():
            reject_link(ancestor)
    source = source.resolve()
    workspace = within(workspace, EXPERIMENT_ROOT)
    if workspace.exists():
        raise AuditFailure(f"Workspace already exists; use a new experiment ID: {workspace}")
    if source == workspace or source in workspace.parents or workspace in source.parents:
        raise AuditFailure("Source and workspace must be disjoint")
    workspace.mkdir(parents=True)
    reference = inventory(source)
    write_json(workspace / "inventory/source.json", reference)
    needed = reference["bytes"] * 2 + 10 * 1024**3
    if shutil.disk_usage(workspace).free < needed:
        raise AuditFailure(f"Need {needed} available bytes for two copies and headroom")
    for name in ("baseline", "candidate"):
        print(f"Copying {name}: {reference['count']} files, {reference['bytes']} bytes", flush=True)
        copy_independent(source, workspace / name, reference)
    verify_inventory(source, reference)
    manifest = {"schema": 1, "source": str(source), "bytes": reference["bytes"],
                "count": reference["count"], "created_at": stamp(), "baseline_pass": False}
    write_json(workspace / "experiment.json", manifest)
    append_json(workspace / "reports/ledger.jsonl", {"phase": "inventory", "status": "complete"})
    return manifest


def roots(package: Path) -> dict[str, Path]:
    current = read_json(package / "state/current.json")
    result = {}
    for name, value in current["packages"].items():
        configured = value.get("root")
        if configured:
            path = Path(configured)
            if path.is_absolute():
                raise AuditFailure(f"Absolute package root cannot be relocated safely: {configured}")
        else:
            path = Path("packages") / name / value["version"]
        result[name] = within(package / path, package)
    return result


def backend_env(package: Path, run: Path, device: str) -> dict[str, str]:
    layers = roots(package)
    python = layers["runtime"] / "runtime/python"
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "NUMBER_OF_PROCESSORS",
                                      "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER"}}
    for name in ("data", "exports", "logs", "temp", "home", "cache"):
        (run / name).mkdir(parents=True, exist_ok=True)
    environment.update({
        "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "", "NO_PROXY": "*",
        "PATH": os.pathsep.join([str(python), str(Path(system_root) / "System32"), system_root]),
        "PYTHONPATH": os.pathsep.join([str(layers["app-core"]), str(layers["app-core"] / "GPT_SoVITS")]),
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1", "TEMP": str(run / "temp"), "TMP": str(run / "temp"),
        "HOME": str(run / "home"), "USERPROFILE": str(run / "home"),
        "APPDATA": str(run / "home/AppData/Roaming"), "LOCALAPPDATA": str(run / "home/AppData/Local"),
        "HF_HOME": str(run / "cache/hf"), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "TORCH_HOME": str(run / "cache/torch"), "CUDA_CACHE_PATH": str(run / "cache/cuda"),
        "NUMBA_CACHE_DIR": str(run / "cache/numba"), "MPLCONFIGDIR": str(run / "cache/matplotlib"),
        "NEO_TTS_DISTRIBUTION_KIND": "portable", "NEO_TTS_PROJECT_ROOT": str(package),
        "NEO_TTS_APP_CORE_ROOT": str(layers["app-core"]),
        "NEO_TTS_RESOURCES_ROOT": str(layers["app-core"]),
        "NEO_TTS_GPT_SOVITS_ROOT": str(layers["app-core"] / "GPT_SoVITS"),
        "NEO_TTS_RUNTIME_ROOT": str(layers["runtime"]), "NEO_TTS_MODELS_ROOT": str(layers["models"]),
        "NEO_TTS_PRETRAINED_MODELS_ROOT": str(layers["pretrained-models"]),
        "NEO_TTS_USER_DATA_ROOT": str(run / "data"), "NEO_TTS_EXPORTS_ROOT": str(run / "exports"),
        "NEO_TTS_LOGS_ROOT": str(run / "logs"), "NEO_TTS_DISABLE_FILE_ASSOC": "1",
        "NEO_TTS_DEVICE": device, "NEO_TTS_DTYPE": "auto",
        "CNHUBERT_PATH": str(layers["models"] / "models/builtin/chinese-hubert-base"),
        "BERT_PATH": str(layers["models"] / "models/builtin/chinese-roberta-wwm-ext-large"),
        "SV_MODEL_PATH": str(layers["pretrained-models"] / "pretrained_models/sv/pretrained_eres2netv2w24s4ep4.ckpt"),
        "NLTK_DATA": str(python / "nltk_data"),
    })
    return environment


def verify_probe(probe: dict, package: Path) -> None:
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
    for key in ("python", "torch_file", "torchaudio_file", "runtime_file"):
        within(Path(probe[key]), package)
    for raw in probe.get("loaded_modules", []):
        path = Path(raw).resolve()
        if re.match(r"(?:torch|c10|cublas|cudnn|cufft|cusolver|cusparse|curand|nvrtc|nvjitlink|cudart)", path.name, re.I):
            within(path, package)
            continue
        if package.resolve() in path.parents or system in path.parents:
            continue
        raise AuditFailure(f"Loaded module outside candidate/system roots: {path}")
    for name, raw in probe.get("python_modules", {}).items():
        if name == "__main__":
            continue
        virtual_torch_modules = {"torch.ops": "_ops.py", "torch.classes": "_classes.py"}
        if name in virtual_torch_modules and raw == virtual_torch_modules[name]:
            torch_module = Path(probe["torch_file"]).resolve()
            within(torch_module, package)
            expected = torch_module.parent / raw
            if expected.is_file():
                within(expected, package)
                continue
            raise AuditFailure(f"PyTorch virtual module backing file is missing: {name}: {expected}")
        path = Path(raw).resolve()
        worker = Path(__file__).with_name("portable_runtime_audit_worker.py").resolve()
        if name == "__mp_main__" and path == worker:
            continue
        if package.resolve() not in path.parents:
            raise AuditFailure(f"Python module outside package: {name}: {path}")


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    @staticmethod
    def _origin_tuple(url: str) -> tuple[str, str, int | None]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        port = parsed.port
        if port is None:
            port = 80 if scheme == "http" else 443 if scheme == "https" else None
        return (scheme, (parsed.hostname or "").lower(), port)

    def __init__(self, origin: str) -> None:
        self._origin = self._origin_tuple(origin)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if self._origin_tuple(target) != self._origin:
            raise AuditFailure(f"Cross-origin redirect rejected: {target}")
        return super().redirect_request(req, fp, code, msg, headers, target)


class Backend:
    def __init__(self, package: Path, run: Path, device: str, timeout: float):
        self.package, self.run, self.device, self.timeout = package, run, device, timeout
        self.process = None
        self.streams = []
        self.last_response_headers: dict[str, str] = {}
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            self.port = server.getsockname()[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _SameOriginRedirectHandler(self.origin),
        )

    def start(self, *, restart=False):
        self.run.mkdir(parents=True, exist_ok=restart)
        (self.run / "probe.stop").unlink(missing_ok=True)
        environment = backend_env(self.package, self.run, self.device)
        layers = roots(self.package)
        worker = Path(__file__).with_name("portable_runtime_audit_worker.py").resolve()
        self.generation = getattr(self, "generation", 0) + 1
        self.evidence_path = self.run / f"probe-{self.generation:02}.json"
        command = [str(layers["runtime"] / "runtime/python/python.exe"), "-B", str(worker),
                   "--port", str(self.port), "--evidence", str(self.evidence_path)]
        write_json(self.run / f"launch-{self.generation:02}.json", {"command": command, "environment": environment,
                                              "cwd": str(self.run / "外部 工作目录")})
        cwd = self.run / "外部 工作目录"
        cwd.mkdir(exist_ok=restart)
        self.streams = [(self.run / name).open("ab" if restart else "wb") for name in ("stdout.log", "stderr.log")]
        self.started = time.perf_counter()
        self.process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                        stdout=self.streams[0], stderr=self.streams[1],
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AuditFailure(f"Backend exited before health: exit={self.process.returncode}")
            try:
                self.request("GET", "/health", timeout=1)
                self.health_seconds = time.perf_counter() - self.started
                return
            except (OSError, urllib.error.URLError, TimeoutError):
                time.sleep(0.25)
        raise AuditFailure("Backend health timeout")

    def request(self, method, path, body=None, *, timeout=None, expected=(200,), headers=None):
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        began = time.perf_counter()
        request = urllib.request.Request(self.origin + path, data=payload, method=method, headers=request_headers)
        try:
            response = self.opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            data = response.read()
            self.last_response_headers = {key.lower(): value for key, value in response.headers.items()}
            logged_body = {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()} if isinstance(body, bytes) else body
            info = {"method": method, "path": path, "body": logged_body, "status": response.status,
                    "elapsed": time.perf_counter() - began, "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), "headers": dict(response.headers)}
            json_data = None
            if "json" in response.headers.get("Content-Type", ""):
                json_data = json.loads(data)
                info["response"] = json_data
            elif response.status >= 400:
                info["response"] = data.decode("utf-8", errors="replace")
            append_json(self.run / "http.jsonl", info)
            if response.status not in expected:
                raise AuditFailure(f"{method} {path}: HTTP {response.status}: {info.get('response', '')}")
            return json_data if json_data is not None else data

    def verify_provenance(self, *, after: float | None = None, require_models: bool = False, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + max(0.0, timeout)
        probe: dict | None = None
        while True:
            try:
                candidate = read_json(self.evidence_path)
                observed_at = candidate.get("observed_at")
                timestamp = float(observed_at) if isinstance(observed_at, (int, float)) else self.evidence_path.stat().st_mtime
                fresh = after is None or timestamp >= after
                has_models = not require_models or bool(candidate.get("models"))
                probe = candidate
                if fresh and has_models:
                    break
            except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if probe is None:
            raise AuditFailure(f"Missing probe evidence: {self.evidence_path}")
        if after is not None:
            observed_at = probe.get("observed_at")
            timestamp = float(observed_at) if isinstance(observed_at, (int, float)) else self.evidence_path.stat().st_mtime
            if timestamp < after:
                raise AuditFailure(f"Stale probe evidence at {self.evidence_path}: {timestamp} < {after}")
        verify_probe(probe, self.package)
        if require_models:
            if probe.get("torch_device") != self.device:
                raise AuditFailure(f"Probe did not execute on {self.device}: {probe}")
            models = probe.get("models", [])
            if not models or any(
                not entry.get("models")
                or any(not p["device"].startswith(self.device) for p in entry["models"].values())
                for entry in models
            ):
                raise AuditFailure(f"Actual model device evidence missing or wrong: {models}")
        return probe

    def stop(self):
        marker_error = None
        try:
            if self.process is not None and self.process.poll() is None:
                # The worker catches the local signal file and requests uvicorn shutdown.
                try:
                    self.evidence_path.with_suffix(".stop").write_text("stop", encoding="utf-8")
                except Exception as error:
                    marker_error = error
                    self.process.terminate()
                    self.process.wait(timeout=15)
                    append_json(self.run / "lifecycle.jsonl", {"error": "forced termination after stop-marker failure", "detail": str(error)})
                else:
                    try:
                        self.process.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        self.process.terminate()
                        self.process.wait(timeout=15)
                        append_json(self.run / "lifecycle.jsonl", {"error": "forced termination after graceful timeout"})
            if self.process is not None and self.process.returncode not in (None, 0):
                append_json(self.run / "lifecycle.jsonl", {"error": "nonzero backend exit", "exit_code": self.process.returncode})
            if marker_error is not None:
                raise marker_error
        finally:
            for stream in self.streams:
                try:
                    stream.close()
                except OSError:
                    pass
            self.streams = []


def log_errors(run: Path) -> list[dict]:
    findings = []
    pattern = re.compile(r"Traceback \(most recent call last\)|\[(?:ERROR|CRITICAL)\]|"
                         r"(?:ModuleNotFoundError|ImportError|OSError|RuntimeError):|"
                         r"no kernel image|DLL load failed|CUDA error|"
                         r"\b(?:warning|warn)\b|fallback|selecting.*pypinyin|"
                         r"AUDIT_EXTERNAL_CONNECTION_BLOCKED|AUDIT_CHILD_PROCESS_BLOCKED|AUDIT_OBSERVER_ERROR", re.I)
    for path in run.rglob("*"):
        if not path.is_file() or path.suffix not in (".log", ".jsonl") or path.name in ("http.jsonl", "cases.jsonl"):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            structured_failure = False
            if path.name == "lifecycle.jsonl":
                try:
                    event = json.loads(line)
                    structured_failure = bool(event.get("error") or event.get("exit_code", 0))
                except ValueError:
                    structured_failure = True
            if pattern.search(line) or "runtime-exceptions" in path.parts or structured_failure:
                findings.append({"file": path.relative_to(run).as_posix(), "line": number, "text": line})
    return findings


def baseline(workspace: Path, timeout: float) -> dict:
    manifest = read_json(workspace / "experiment.json")
    source_reference = read_json(workspace / "inventory/source.json")
    reference = read_json(workspace / manifest.get("baseline_inventory", "inventory/source.json"))
    verify_inventory(Path(manifest["source"]), source_reference)
    verify_inventory(workspace / "baseline", reference)
    identifier = dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run_root = workspace / "runs" / (identifier + "-baseline")
    coverage = {device: {key: {"status": "not-run", "description": text}
                         for key, text in CASES.items()} for device in ("cpu", "cuda")}
    result = {"kind": "baseline", "status": "running", "started_at": stamp(), "run": str(run_root)}
    write_json(run_root / "run.json", result)
    try:
        for device in ("cpu", "cuda"):
            run = run_root / device
            backend = Backend(workspace / "baseline", run, device, timeout)
            current = "S01"
            try:
                backend.start()
                backend.request("GET", "/openapi.json")
                backend.request("GET", "/v1/system/version")
                probe = read_json(backend.evidence_path)
                verify_probe(probe, workspace / "baseline")
                if probe["torch_device"] != device:
                    raise AuditFailure(f"Probe did not execute on {device}: {probe}")
                coverage[device][current]["status"] = "pass"
                current = "S02"
                catalog = backend.request("GET", "/v1/model-catalog/tree")
                write_json(run / "catalog.json", catalog)
                loading_deadline = time.monotonic() + timeout
                while True:
                    loading = backend.request("GET", "/v1/system/model-loading")
                    if loading.get("status") == "ready":
                        break
                    if loading.get("status") in ("failed", "error"):
                        raise AuditFailure(f"Model warmup failed: {loading}")
                    if time.monotonic() > loading_deadline:
                        raise AuditFailure(f"Model warmup timeout: {loading}")
                    time.sleep(0.5)
                coverage[device][current]["status"] = "pass"
                current = "S03"
                texts = {"zh": "你好，今天是十二月八日。", "en": "Hello, this is a test.",
                         "ja": "今日はいい天気ですね。",
                         "auto": "你好。Hello. こんにちは。"}
                for language, text in texts.items():
                    wav = backend.request("POST", "/v1/audio/speech", {"input": text, "voice": "neuro2", "text_lang": language})
                    write_json(run / "artifacts" / (language + ".json"), check_wav(wav))
                    (run / "artifacts" / (language + ".wav")).write_bytes(wav)
                after_speech = time.time()
                backend.verify_provenance(after=after_speech, require_models=True)
                coverage[device][current]["status"] = "pass"
                # A partial suite must never unlock deletion. Remaining contracts are
                # populated by the scenario module as the unmodified baseline permits.
                from portable_runtime_audit_scenarios import run_remaining
                run_remaining(backend, coverage[device])
            except Exception as error:
                if coverage[device][current]["status"] != "pass":
                    coverage[device][current].update(status="fail", error=str(error))
                raise
            finally:
                backend.stop()
                findings = log_errors(run)
                write_json(run / "log-findings.json", {"errors": findings})
                if findings and sys.exc_info()[0] is None:
                    raise AuditFailure(f"Runtime errors in {device} logs")
        if not all(item["status"] == "pass" for profile in coverage.values() for item in profile.values()):
            raise AuditFailure("Required coverage incomplete; deletion remains locked")
        result["status"] = "coverage-pass-performance-pending"
    except Exception as error:
        guard_induced = any("AUDIT_CHILD_PROCESS_BLOCKED" in path.read_text(encoding="utf8", errors="replace")
                            for path in run_root.rglob("stdout.log"))
        result.update(status="blocked", error=str(error), traceback=traceback.format_exc(),
                      classification="harness-guard" if guard_induced else "baseline-or-harness-failure-needs-triage")
    finally:
        result["finished_at"] = stamp()
        integrity = {}
        for name, target in (("source", Path(manifest["source"])), ("baseline", workspace / "baseline")):
            try:
                verify_inventory(target, source_reference if name == "source" else reference)
                integrity[name] = {"status": "pass"}
            except Exception as error:
                integrity[name] = {"status": "fail", "error": str(error)}
                result["status"] = "blocked"
        result["integrity"] = integrity
        write_json(run_root / "coverage.json", coverage)
        write_json(run_root / "run.json", result)
        append_json(workspace / "reports/ledger.jsonl", result)
    return result


def quick_languages(workspace: Path, timeout: float, device: str) -> dict:
    """Explicit partial checkpoint; cannot set baseline_pass or unlock trial."""
    package = workspace / "baseline"
    identifier = dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    run = workspace / "runs" / (identifier + "-languages-" + device)
    backend = Backend(package, run, device, timeout)
    result = {"kind": "languages-only", "status": "running", "device": device, "run": str(run), "cases": {}}
    try:
        backend.start()
        for language, text in (("ja", "今日はいい天気ですね。"), ("zh", "你好，今天阳光很好。"), ("en", "Hello, this is a test.")):
            audio = backend.request("POST", "/v1/audio/speech", {"input": text, "voice": "neuro2", "text_lang": language})
            result["cases"][language] = check_wav(audio)
            (run / f"{language}.wav").write_bytes(audio)
        after_speech = time.time()
        probe = backend.verify_provenance(after=after_speech, require_models=True)
        result["models"] = probe.get("models", [])
        result["status"] = "partial-pass"
    except Exception as error:
        result.update(status="blocked", error=str(error), traceback=traceback.format_exc())
    finally:
        backend.stop()
        findings = log_errors(run)
        stdout_path = run / "stdout.log"
        if stdout_path.is_file():
            stdout = stdout_path.read_text(encoding="utf8", errors="replace")
            if "Downloading:" in stdout or "Extracting tar file" in stdout:
                findings.append({"error": "runtime resource download attempted"})
        result["findings"] = findings
        if findings:
            result["status"] = "blocked"
        write_json(run / "result.json", result)
        append_json(workspace / "reports/ledger.jsonl", result)
    return result


def quarantine(candidate: Path, destination: Path, entries: list[dict]) -> None:
    moved = []
    try:
        for entry in entries:
            source = within(candidate / entry["path"], candidate)
            target = within(destination / entry["path"], destination)
            reject_link(source)
            if target.exists() or digest(source) != entry["sha256"]:
                raise AuditFailure(f"Quarantine precondition failed: {source}")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
            moved.append(entry)
    except Exception:
        restore(candidate, destination, moved)
        raise


def restore(candidate: Path, quarantine_root: Path, entries: list[dict]) -> None:
    for entry in reversed(entries):
        source = within(quarantine_root / entry["path"], quarantine_root)
        target = within(candidate / entry["path"], candidate)
        if target.exists() or digest(source) != entry["sha256"]:
            raise AuditFailure(f"Restore precondition failed: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        if digest(target) != entry["sha256"]:
            raise AuditFailure(f"Restore hash mismatch: {target}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inventory", "augment", "languages", "baseline", "trial", "report"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", type=Path, required=True)
        if name == "inventory":
            command.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
        if name == "augment":
            command.add_argument("--source-workspace", type=Path, required=True)
            command.add_argument("--dictionary", type=Path, required=True)
        if name in ("baseline", "languages"):
            command.add_argument("--timeout", type=float, default=600)
        if name == "languages":
            command.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
        if name == "trial":
            command.add_argument("--group", required=True)
    args = parser.parse_args()
    try:
        workspace = within(args.workspace, EXPERIMENT_ROOT)
        if args.command == "inventory":
            result = prepare(args.source, workspace)
        elif args.command == "augment":
            result = prepare_augmented(args.source_workspace, workspace, args.dictionary)
        elif args.command == "baseline":
            result = baseline(workspace, args.timeout)
        elif args.command == "languages":
            result = quick_languages(workspace, args.timeout, args.device)
        elif args.command == "trial":
            if not read_json(workspace / "experiment.json").get("baseline_pass"):
                raise AuditFailure("Deletion locked: complete baseline and performance gates have not passed")
            raise AuditFailure("Trial runner is not enabled until baseline evidence has been reviewed")
        else:
            ledger = workspace / "reports/ledger.jsonl"
            result = {"experiment": read_json(workspace / "experiment.json"),
                      "events": [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") != "blocked" else 1
    except (AuditFailure, OSError, ValueError) as error:
        print(f"AUDIT BLOCKED: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
