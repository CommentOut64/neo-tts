"""Isolated local end-to-end acceptance test for online portable updates.

Copies the baseline portable build into an isolated temporary workspace (never
mutating desktop/release/*), serves the prepared online snapshot via a local
Range-capable HTTP server, drives the real NeoTTS.exe bootstrap control API
through check -> download -> restart -> candidate ready commit, verifies final
state and baseline purity, and writes .acceptance-passed.json gate metadata.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request


CONTROL_ORIGIN_RE = re.compile(r'"origin"\s*:\s*"(http://127\.0\.0\.1:\d+)"')
ACCEPTANCE_FILENAME = ".acceptance-passed.json"


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_snapshot_digest(snapshot_root: Path) -> str:
    """Deterministic SHA-256 over all release files in snapshot (excluding acceptance gate)."""
    resolved = snapshot_root.resolve()
    entries: list[str] = []
    for path in sorted(resolved.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(resolved).as_posix()
        if rel in (ACCEPTANCE_FILENAME, "diff-report.json"):
            continue
        entries.append(f"{rel}|{path.stat().st_size}|{file_sha256(path)}")
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def compute_purity_fingerprint(root: Path) -> str:
    """Fast purity fingerprint over baseline portable root (relative path + size + mtime_ns)."""
    resolved = root.resolve()
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(resolved):
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(resolved).as_posix()
        for filename in sorted(filenames):
            full_path = Path(dirpath) / filename
            stat = full_path.stat()
            rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
            entries.append(f"{rel}|{stat.st_size}|{stat.st_mtime_ns}")
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def make_range_handler(snapshot_root: Path):
    resolved_root = snapshot_root.resolve()

    class OnlineSnapshotHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _resolve_file(self) -> Path | None:
            path_only = self.path.split("?", 1)[0]
            if not path_only.startswith("/updates/"):
                return None
            rel = path_only[len("/updates/"):].lstrip("/")
            candidate = (resolved_root / rel).resolve()
            try:
                candidate.relative_to(resolved_root)
            except ValueError:
                return None
            if not candidate.is_file():
                return None
            return candidate

        def do_HEAD(self) -> None:  # noqa: N802
            target = self._resolve_file()
            if target is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(target.stat().st_size))
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            target = self._resolve_file()
            if target is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            total_size = target.stat().st_size
            range_header = self.headers.get("Range", "").strip()
            start = 0
            end = total_size - 1
            status = HTTPStatus.OK

            if range_header.startswith("bytes="):
                spec = range_header[len("bytes="):].split(",", 1)[0].strip()
                left, _, right = spec.partition("-")
                if left:
                    start = int(left)
                if right:
                    end = min(int(right), total_size - 1)
                if start >= total_size or start > end:
                    self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    return
                status = HTTPStatus.PARTIAL_CONTENT

            length = end - start + 1
            self.send_response(status)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
            if target.name == "latest.json":
                self.send_header("Cache-Control", "no-store")
            self.end_headers()

            with target.open("rb") as stream:
                stream.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    return OnlineSnapshotHandler


def copy_portable_isolated(source: Path, dest: Path) -> None:
    if dest.exists():
        raise FileExistsError(f"Refusing to overwrite acceptance copy: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["robocopy.exe", str(source), str(dest), "/E", "/R:2", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"],
        check=False,
    )
    if result.returncode >= 8:
        raise RuntimeError(f"robocopy failed with exit code {result.returncode}")


def http_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 15.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_for_control_origin(logs_dir: Path, start_time: float, timeout_sec: float) -> str:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if logs_dir.exists():
            for log_file in sorted(logs_dir.glob("launcher_*.log"), key=lambda p: p.stat().st_mtime, reverse=True):
                if log_file.stat().st_mtime + 2 < start_time:
                    continue
                text = log_file.read_text(encoding="utf-8", errors="ignore")
                matches = CONTROL_ORIGIN_RE.findall(text)
                if matches:
                    return matches[-1]
        time.sleep(0.3)
    raise TimeoutError(f"Timed out waiting for bootstrap control server origin in {logs_dir}")


def kill_processes_under_root(root: Path) -> None:
    """Terminate any lingering processes whose executable resides under the isolated copy."""
    prefix = str(root.resolve()).lower()
    ps_script = (
        f"$p = '{prefix.replace(chr(39), chr(39)*2)}'; "
        "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower().StartsWith($p) } "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_acceptance(
    baseline_portable: Path,
    snapshot_root: Path,
    work_root: Path | None,
    timeout_seconds: int,
    keep_work_root: bool,
) -> dict:
    baseline_portable = baseline_portable.resolve()
    snapshot_root = snapshot_root.resolve()

    latest_path = snapshot_root / "channels" / "stable" / "latest.json"
    if not latest_path.exists():
        raise FileNotFoundError(f"Missing snapshot latest.json: {latest_path}")
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    target_release_id = str(latest["releaseId"])
    manifest = json.loads((snapshot_root / latest["manifestUrl"]).read_text(encoding="utf-8"))
    expected_changed_pkgs = set(manifest["packages"].keys())

    baseline_state = json.loads((baseline_portable / "state" / "current.json").read_text(encoding="utf-8"))
    baseline_release_id = str(baseline_state["releaseId"])

    print(f"[online-acceptance] Recording baseline purity fingerprint: {baseline_portable}")
    purity_before = compute_purity_fingerprint(baseline_portable)

    created_temp = work_root is None
    if work_root is None:
        work_root = Path(tempfile.mkdtemp(prefix="neotts-online-acceptance-"))
    else:
        work_root = work_root.resolve()
        work_root.mkdir(parents=True, exist_ok=True)
    isolated_portable = work_root / "portable"

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_range_handler(snapshot_root))
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{port}/updates"
    print(f"[online-acceptance] Serving snapshot at {base_url}")

    try:
        print(f"[online-acceptance] Copying baseline portable to isolated dir: {isolated_portable}")
        copy_portable_isolated(baseline_portable, isolated_portable)

        # 仅在隔离副本内写入测试用 update-service.json，确保即使经过 update-agent 重启也能连上本地源
        (isolated_portable / "update-service.json").write_text(
            json.dumps({"enabled": True, "baseUrl": base_url, "latestUrl": ""}, indent=2) + "\n",
            encoding="utf-8",
        )

        launch_time = time.time()
        bootstrap_exe = isolated_portable / "NeoTTS.exe"
        env = os.environ.copy()
        # 清除 IDE/宿主机可能注入的 Electron 环境变量，避免 NeoTTSApp.exe 以 Node 模式秒退
        for polluted_key in ("ELECTRON_RUN_AS_NODE", "ELECTRON_NO_ATTACH_CONSOLE"):
            env.pop(polluted_key, None)
        env["NEO_TTS_UPDATE_BASE_URL"] = base_url
        print(f"[online-acceptance] Launching isolated baseline NeoTTS.exe ({baseline_release_id})...")
        subprocess.Popen([str(bootstrap_exe)], cwd=str(isolated_portable), env=env)

        logs_dir = isolated_portable / "data" / "logs"
        control_origin = wait_for_control_origin(logs_dir, launch_time, timeout_sec=min(60, timeout_seconds))
        print(f"[online-acceptance] Connected to bootstrap control: {control_origin}")

        # 1. Check
        check_resp = http_json(
            f"{control_origin}/v1/update/check",
            method="POST",
            body={"channel": "stable", "automatic": False},
        )
        if check_resp.get("status") != "update-available" or check_resp.get("releaseId") != target_release_id:
            raise AssertionError(f"Unexpected check response: {check_resp}")
        if set(check_resp.get("changedPackages") or []) != expected_changed_pkgs:
            raise AssertionError(
                f"Changed packages mismatch: got {check_resp.get('changedPackages')}, want {sorted(expected_changed_pkgs)}"
            )
        print(f"[online-acceptance] Check OK: {target_release_id}, packages={check_resp.get('changedPackages')}")

        # 2. Download & poll until ready-to-restart
        http_json(
            f"{control_origin}/v1/update/download",
            method="POST",
            body={"releaseId": target_release_id},
        )
        dl_deadline = time.monotonic() + timeout_seconds
        seen_byte_progress = False
        while time.monotonic() < dl_deadline:
            poll = http_json(
                f"{control_origin}/v1/update/check",
                method="POST",
                body={"channel": "stable", "automatic": True},
            )
            progress = poll.get("progress") or {}
            if (progress.get("currentPackageBytes") or 0) > 0:
                seen_byte_progress = True
            status = poll.get("status")
            if status == "ready-to-restart":
                break
            if status == "error":
                raise AssertionError(f"Download/staging failed: {poll}")
            time.sleep(0.5)
        else:
            raise TimeoutError("Timed out waiting for download to reach ready-to-restart")
        print(f"[online-acceptance] Staging complete (byteProgressObserved={seen_byte_progress})")

        # 3. Trigger restart & switch
        meta = http_json(f"{control_origin}/v1/meta")
        session_id = meta.get("sessionId") or ""
        http_json(f"{control_origin}/v1/update/restart", method="POST", body={"releaseId": target_release_id})
        http_json(f"{control_origin}/v1/session/restart-for-update", method="POST", body={"sessionId": session_id})
        # 优雅结束当前隔离副本中的 NeoTTSApp.exe，触发 bootstrap 主循环执行切换（模拟 Electron 退出）
        ps_stop_shell = (
            f"$p = '{str(isolated_portable).lower().replace(chr(39), chr(39)*2)}'; "
            "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'NeoTTSApp.exe' -and $_.ExecutablePath -and $_.ExecutablePath.ToLower().StartsWith($p) } "
            "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps_stop_shell], check=False)

        # 4. 等待候选版启动、上报 ready 并提交 pending-switch
        commit_deadline = time.monotonic() + timeout_seconds
        current_path = isolated_portable / "state" / "current.json"
        pending_path = isolated_portable / "state" / "pending-switch.json"
        failed_path = isolated_portable / "state" / "failed-release.json"
        while time.monotonic() < commit_deadline:
            if failed_path.exists():
                raise AssertionError(f"Candidate rolled back: {failed_path.read_text(encoding='utf-8')}")
            if current_path.exists() and not pending_path.exists():
                cur = json.loads(current_path.read_text(encoding="utf-8"))
                if cur.get("releaseId") == target_release_id:
                    break
            time.sleep(0.5)
        else:
            raise TimeoutError("Timed out waiting for candidate commit (current.json updated & pending-switch cleared)")

        # 5. 校验最终状态文件
        final_current = json.loads(current_path.read_text(encoding="utf-8"))
        final_lkg = json.loads((isolated_portable / "state" / "last-known-good.json").read_text(encoding="utf-8"))
        final_prev = json.loads((isolated_portable / "state" / "previous.json").read_text(encoding="utf-8"))
        if final_current.get("releaseId") != target_release_id:
            raise AssertionError(f"current.json releaseId mismatch: {final_current}")
        if final_lkg.get("releaseId") != target_release_id:
            raise AssertionError(f"last-known-good.json releaseId mismatch: {final_lkg}")
        if final_prev.get("releaseId") != baseline_release_id:
            raise AssertionError(f"previous.json releaseId mismatch: {final_prev}")
        for pkg_id, remote_pkg in manifest["packages"].items():
            installed_ver = (final_current.get("packages") or {}).get(pkg_id, {}).get("version")
            if installed_ver != remote_pkg["version"]:
                raise AssertionError(f"Package {pkg_id} version = {installed_ver}, want {remote_pkg['version']}")
        print(f"[online-acceptance] Candidate commit verified: {baseline_release_id} -> {target_release_id}")
    except Exception:
        logs_dir = isolated_portable / "data" / "logs"
        if logs_dir.exists():
            for pattern in ("launcher_*.log", "electron_*.log"):
                files = sorted(logs_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
                if files:
                    tail = files[0].read_text(encoding="utf-8", errors="ignore").splitlines()[-25:]
                    print(f"[online-acceptance] Tail of {files[0].name}:\n" + "\n".join(tail), file=sys.stderr)
        raise
    finally:
        kill_processes_under_root(isolated_portable)
        server.shutdown()
        server.server_close()
        if not keep_work_root and created_temp and work_root.exists():
            shutil.rmtree(work_root, ignore_errors=True)

    # 6. 后置基线纯净性断言
    purity_after = compute_purity_fingerprint(baseline_portable)
    if purity_after != purity_before:
        raise AssertionError(f"Baseline portable root was modified during acceptance test: {baseline_portable}")
    print("[online-acceptance] Baseline purity verified: 0 changes.")

    # 7. 写入门禁凭证
    gate_record = {
        "schemaVersion": 1,
        "status": "passed",
        "baselineReleaseId": baseline_release_id,
        "targetReleaseId": target_release_id,
        "snapshotSha256": compute_snapshot_digest(snapshot_root),
        "passedAt": datetime.now(timezone.utc).isoformat(),
    }
    (snapshot_root / ACCEPTANCE_FILENAME).write_text(
        json.dumps(gate_record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"[online-acceptance] Wrote acceptance gate: {snapshot_root / ACCEPTANCE_FILENAME}")
    return gate_record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run isolated local online-update acceptance test")
    parser.add_argument("--snapshot", type=Path, required=True, help="Path to prepared online/ snapshot")
    parser.add_argument("--baseline-portable", type=Path, default=None, help="Path to baseline NeoTTS-Portable-* root")
    parser.add_argument("--work-root", type=Path, default=None)
    parser.add_argument("--timeout-seconds", type=int, default=240)
    parser.add_argument("--keep-work-root", action="store_true")
    args = parser.parse_args(argv)

    baseline = args.baseline_portable
    if baseline is None:
        diff_report_path = args.snapshot / "diff-report.json"
        if diff_report_path.exists():
            report = json.loads(diff_report_path.read_text(encoding="utf-8"))
            if report.get("baselinePortableRoot"):
                baseline = Path(report["baselinePortableRoot"])
    if baseline is None:
        raise ValueError("Pass --baseline-portable or ensure snapshot contains diff-report.json")

    run_acceptance(
        baseline_portable=baseline,
        snapshot_root=args.snapshot,
        work_root=args.work_root,
        timeout_seconds=args.timeout_seconds,
        keep_work_root=args.keep_work_root,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
