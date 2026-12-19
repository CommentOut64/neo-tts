"""Focused controller safety checks; no model or source-package writes."""
import importlib.util
import ast
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.parse
import wave

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/portable-runtime-audit.py"
spec = importlib.util.spec_from_file_location("portable_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = audit
spec.loader.exec_module(audit)


def worker_audit_hook():
    """Load only the hook body; never import torch or start the backend worker."""
    worker = SCRIPT.with_name("portable_runtime_audit_worker.py")
    tree = ast.parse(worker.read_text(encoding="utf-8"))
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    hook = next(node for node in main.body if isinstance(node, ast.FunctionDef) and node.name == "audit")
    namespace = {}
    exec(compile(ast.Module(body=[hook], type_ignores=[]), str(worker), "exec"),
         {"urllib": urllib, "os": os, "Path": Path}, namespace)
    return namespace["audit"]


class AuditSafetyTests(unittest.TestCase):
    def test_copy_has_independent_identity_and_matching_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            (source / "model.bin").write_bytes(b"immutable payload")
            reference = audit.inventory(source)
            audit.copy_independent(source, root / "copy", reference)
            self.assertNotEqual((source / "model.bin").stat().st_ino, (root / "copy/model.bin").stat().st_ino)
            audit.verify_inventory(root / "copy", reference)

    def test_partial_quarantine_failure_restores_already_moved_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            candidate = root / "candidate"
            candidate.mkdir()
            (candidate / "first.lib").write_bytes(b"first")
            (candidate / "second.lib").write_bytes(b"second")
            entries = audit.inventory(candidate)["files"]
            entries[1]["sha256"] = "wrong"
            with self.assertRaises(audit.AuditFailure):
                audit.quarantine(candidate, root / "quarantine", entries)
            self.assertEqual((candidate / "first.lib").read_bytes(), b"first")
            self.assertEqual((candidate / "second.lib").read_bytes(), b"second")
            self.assertEqual(list((root / "quarantine").rglob("*.lib")), [])

    def test_restore_does_not_overwrite_a_new_candidate_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            candidate = root / "candidate"
            candidate.mkdir()
            original = candidate / "library.lib"
            original.write_bytes(b"original")
            entries = audit.inventory(candidate)["files"]
            quarantine = root / "quarantine"
            audit.quarantine(candidate, quarantine, entries)
            original.write_bytes(b"unexpected replacement")
            with self.assertRaises(audit.AuditFailure):
                audit.restore(candidate, quarantine, entries)
            self.assertEqual(original.read_bytes(), b"unexpected replacement")
            self.assertEqual((quarantine / "library.lib").read_bytes(), b"original")

    def test_escape_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(audit.AuditFailure):
                audit.within(root / "../outside", root)

    def test_reparse_ancestor_is_rejected_before_path_resolution(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ancestor = root / "junction"
            ancestor.mkdir()
            (ancestor / "file.lib").write_bytes(b"payload")
            original = audit.reject_link

            def reject_simulated_junction(path):
                if path == ancestor:
                    raise audit.AuditFailure("reparse ancestor")
                return original(path)

            with patch.object(audit, "reject_link", side_effect=reject_simulated_junction):
                with self.assertRaisesRegex(audit.AuditFailure, "reparse ancestor"):
                    audit.within(ancestor / "file.lib", root)

    @unittest.skipUnless(os.name == "nt", "NTFS junction behavior is Windows-specific")
    def test_real_windows_directory_reparse_point_is_rejected(self):
        import ctypes

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "target"
            target.mkdir()
            junction = root / "junction"
            # Native directory symbolic links require no shell command and are
            # reparse points just like the junctions guarded by the controller.
            create = ctypes.WinDLL("kernel32", use_last_error=True).CreateSymbolicLinkW
            create.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
            create.restype = ctypes.c_ubyte
            if not create(str(junction), str(target), 0x1 | 0x2):
                self.skipTest(f"Directory symlink unavailable: WinError {ctypes.get_last_error()}")
            try:
                with self.assertRaises(audit.AuditFailure):
                    audit.within(junction / "future.lib", root)
            finally:
                junction.unlink()

    def test_pcm8_silence_rejected(self):
        payload = io.BytesIO()
        with wave.open(payload, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(1)
            audio.setframerate(32000)
            audio.writeframes(b"\x80" * 100)
        with self.assertRaises(audit.AuditFailure):
            audit.check_wav(payload.getvalue())

    def test_valid_pcm16_audio_is_accepted(self):
        payload = io.BytesIO()
        with wave.open(payload, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(32000)
            audio.writeframes(b"\x01\x00\xff\xff" * 100)
        result = audit.check_wav(payload.getvalue())
        self.assertEqual(result["frames"], 200)
        self.assertEqual(result["peak"], 1)

    def test_corrupt_audio_is_rejected(self):
        with self.assertRaises((audit.AuditFailure, wave.Error, EOFError)):
            audit.check_wav(b"not a WAV")

    def test_warning_and_structured_runtime_failure_block(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "stderr.log").write_text("UserWarning: G2PW failed, selecting fallback\n", encoding="utf8")
            error_dir = run / "runtime-exceptions"
            error_dir.mkdir()
            (error_dir / "runtime.jsonl").write_text('{"code":"TEXT_FRONTEND_FAILED","message":"language resource missing"}\n', encoding="utf8")
            self.assertEqual(len(audit.log_errors(run)), 2)

    def test_info_from_uvicorn_error_logger_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "backend.log").write_text(
                "23:59:12.521 [INFO] [uvicorn.error] Started server process [24868]\n",
                encoding="utf8",
            )
            self.assertEqual(audit.log_errors(run), [])

    def test_guard_blocked_operation_and_nonzero_exit_cannot_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "stdout.log").write_text(
                "AUDIT_CHILD_PROCESS_BLOCKED ('lscpu',)\n"
                "AUDIT_EXTERNAL_CONNECTION_BLOCKED ('example.com', 443)\n",
                encoding="utf8",
            )
            audit.append_json(run / "lifecycle.jsonl", {"error": "nonzero backend exit", "exit_code": 1})
            findings = audit.log_errors(run)
            self.assertEqual(len(findings), 3)
            self.assertTrue(any(item["file"] == "lifecycle.jsonl" for item in findings))

    def test_trial_without_green_baseline_does_not_move_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            experiment = root / "experiment"
            experiment.mkdir()
            audit.write_json(experiment / "experiment.json", {"baseline_pass": False})
            candidate = experiment / "candidate"
            candidate.mkdir()
            source = candidate / "dnnl.lib"
            source.write_bytes(b"must stay present")
            arguments = [str(SCRIPT), "trial", "--workspace", str(experiment), "--group", "G01"]
            with patch.object(audit, "EXPERIMENT_ROOT", root), patch.object(sys, "argv", arguments):
                with patch("sys.stderr", new_callable=io.StringIO) as errors:
                    self.assertEqual(audit.main(), 1)
                    self.assertIn("Deletion locked", errors.getvalue())
            self.assertEqual(source.read_bytes(), b"must stay present")
            self.assertFalse((experiment / "quarantine").exists())

    def test_probe_rejects_foreign_runtime_library(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "package"
            package.mkdir()
            probe = {key: str(package / key) for key in
                     ("python", "torch_file", "torchaudio_file", "runtime_file")}
            probe["loaded_modules"] = [str(root / "development-cuda/cublas64_12.dll")]
            with self.assertRaises(audit.AuditFailure):
                audit.verify_probe(probe, package)

    def test_probe_allows_only_audit_worker_as_mp_main(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "package"
            package.mkdir()
            probe = {key: str(package / key) for key in
                     ("python", "torch_file", "torchaudio_file", "runtime_file")}
            probe["loaded_modules"] = []
            worker = SCRIPT.with_name("portable_runtime_audit_worker.py").resolve()
            probe["python_modules"] = {"__mp_main__": str(worker)}
            audit.verify_probe(probe, package)
            probe["python_modules"]["__mp_main__"] = str(Path(folder) / "foreign.py")
            with self.assertRaises(audit.AuditFailure):
                audit.verify_probe(probe, package)

    def test_probe_allows_only_torch_virtual_modules_with_packaged_backing_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "package"
            torch = package / "runtime/python/Lib/site-packages/torch"
            torch.mkdir(parents=True)
            (torch / "__init__.py").write_text("", encoding="utf8")
            (torch / "_ops.py").write_text("", encoding="utf8")
            (torch / "_classes.py").write_text("", encoding="utf8")
            probe = {key: str(package / key) for key in
                     ("python", "torchaudio_file", "runtime_file")}
            probe.update(torch_file=str(torch / "__init__.py"), loaded_modules=[],
                         python_modules={"torch.ops": "_ops.py", "torch.classes": "_classes.py"})
            audit.verify_probe(probe, package)
            probe["python_modules"]["torch.ops"] = "other.py"
            with self.assertRaises(audit.AuditFailure):
                audit.verify_probe(probe, package)
            probe["python_modules"] = {"foreign.module": "_ops.py"}
            with self.assertRaises(audit.AuditFailure):
                audit.verify_probe(probe, package)
            probe["python_modules"] = {"torch.ops": "_ops.py"}
            (torch / "_ops.py").unlink()
            with self.assertRaises(audit.AuditFailure):
                audit.verify_probe(probe, package)

    def test_cuda_runtime_cannot_be_borrowed_from_system_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "package"
            package.mkdir()
            system = root / "Windows"
            (system / "System32").mkdir(parents=True)
            probe = {key: str(package / key) for key in
                     ("python", "torch_file", "torchaudio_file", "runtime_file")}
            probe["loaded_modules"] = [str(system / "System32/cublas64_12.dll")]
            with patch.dict(os.environ, {"SystemRoot": str(system)}):
                with self.assertRaises(audit.AuditFailure):
                    audit.verify_probe(probe, package)

    def test_integrity_failure_keeps_original_failure_in_ledger(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            audit.write_json(workspace / "experiment.json", {"source": str(workspace / "source")})
            audit.write_json(workspace / "inventory/source.json", {"files": []})
            verification = [None, None, None, audit.AuditFailure("baseline changed")]
            with patch.object(audit, "verify_inventory", side_effect=verification):
                with patch.object(audit, "Backend") as backend:
                    backend.return_value.start.side_effect = audit.AuditFailure("initial startup failure")
                    result = audit.baseline(workspace, timeout=1)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["error"], "initial startup failure")
            self.assertEqual(result["integrity"]["source"]["status"], "pass")
            self.assertEqual(result["integrity"]["baseline"]["status"], "fail")
            ledger = (workspace / "reports/ledger.jsonl").read_text(encoding="utf8").splitlines()
            self.assertEqual(len(ledger), 1)
            saved = json.loads(ledger[0])
            self.assertEqual(saved["error"], "initial startup failure")
            self.assertEqual(saved["integrity"]["baseline"]["error"], "baseline changed")

    def test_url_target_is_blocked_even_when_proxy_is_loopback(self):
        hook = worker_audit_hook()
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7890"}):
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaises(PermissionError):
                    hook("urllib.Request", ("https://github.com/example/dictionary.tar.gz", None, {}, "GET"))
            self.assertIn("AUDIT_EXTERNAL_CONNECTION_BLOCKED", output.getvalue())

    def test_deceptive_loopback_url_does_not_escape_target_guard(self):
        hook = worker_audit_hook()
        for url in ("https://127.0.0.1.evil.example/file", "https://127.0.0.1@evil.example/file"):
            with self.subTest(url=url), patch("sys.stdout", new_callable=io.StringIO):
                with self.assertRaises(PermissionError):
                    hook("urllib.Request", (url, None, {}, "GET"))

    def test_real_loopback_url_is_allowed_by_target_guard(self):
        hook = worker_audit_hook()
        for host in ("127.0.0.1", "localhost", "[::1]"):
            with self.subTest(host=host):
                hook("urllib.Request", (f"http://{host}:18600/health", None, {}, "GET"))

    def test_augment_never_overwrites_existing_workspace_or_old_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "old"
            old.mkdir()
            evidence = old / "blocked-report.json"
            evidence.write_bytes(b"historical failed evidence")
            with patch.object(audit, "EXPERIMENT_ROOT", root):
                with self.assertRaises(audit.AuditFailure):
                    audit.prepare_augmented(old, old, root / "dictionary")
            self.assertEqual(evidence.read_bytes(), b"historical failed evidence")

    def test_augment_rejects_source_workspace_outside_experiment_root(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            allowed = root / "experiments"
            allowed.mkdir()
            outside = root / "outside"
            outside.mkdir()
            with patch.object(audit, "EXPERIMENT_ROOT", allowed):
                with self.assertRaises(audit.AuditFailure):
                    audit.prepare_augmented(outside, allowed / "new", root / "dictionary")

    def test_augment_rejects_reparse_source_workspace_and_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            target = root / "target"
            target.mkdir()
            link = root / "source-link"
            try:
                link.symlink_to(source, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"directory symlinks are unavailable: {error}")
            with patch.object(audit, "EXPERIMENT_ROOT", root):
                with self.assertRaises(audit.AuditFailure):
                    audit.prepare_augmented(link, root / "new", root / "dictionary")

            clean = source / "candidate"
            clean.symlink_to(target, target_is_directory=True)
            with patch.object(audit, "EXPERIMENT_ROOT", root):
                with self.assertRaises(audit.AuditFailure):
                    audit.prepare_augmented(source, root / "new", root / "dictionary")

    def test_augmentation_freezes_separate_manifest_and_independent_resource_copies(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "old"
            clean = old / "candidate"
            clean.mkdir(parents=True)
            (clean / "original.bin").write_bytes(b"original product")
            reference = audit.inventory(clean)
            audit.write_json(old / "inventory/source.json", reference)
            historical = (old / "inventory/source.json").read_bytes()
            (old / "reports").mkdir()
            (old / "reports/blocked.json").write_bytes(b"keep failed report")
            dictionary = root / "dictionary"
            dictionary.mkdir()
            names = ("COPYING", "char.bin", "left-id.def", "matrix.bin", "pos-id.def",
                     "rewrite.def", "right-id.def", "sys.dic", "unk.dic")
            for name in names:
                (dictionary / name).write_text("Redistribution and use" if name == "COPYING" else name)
            actual_inventory = audit.inventory

            def fixture_inventory(path):
                result = actual_inventory(path)
                # The fixture exercises resource separation and byte hashes,
                # without allocating the fixed production 9 GB volume.
                if path == dictionary:
                    result["bytes"] = 107304813
                elif path.name == "baseline":
                    result.update(bytes=9142191703, count=28675)
                return result

            new = root / "new"
            with patch.object(audit, "EXPERIMENT_ROOT", root), patch.object(audit, "inventory", side_effect=fixture_inventory):
                manifest = audit.prepare_augmented(old, new, dictionary)
            self.assertEqual(manifest["baseline_inventory"], "inventory/baseline.json")
            self.assertFalse(manifest["baseline_pass"])
            self.assertEqual((old / "inventory/source.json").read_bytes(), historical)
            self.assertEqual((old / "reports/blocked.json").read_bytes(), b"keep failed report")
            self.assertEqual(audit.read_json(new / "inventory/source.json"), reference)
            frozen = audit.read_json(new / "inventory/baseline.json")
            self.assertEqual(len(frozen["files"]), 10)
            resource = Path("packages/runtime/py311-cu128-v1/runtime/python/Lib/site-packages/pyopenjtalk/open_jtalk_dic_utf_8-1.11")
            paths = [dictionary / "sys.dic", new / "baseline" / resource / "sys.dic", new / "candidate" / resource / "sys.dic"]
            self.assertEqual(len({(path.stat().st_dev, path.stat().st_ino) for path in paths}), 3)
            audit.verify_inventory(new / "candidate", frozen)

    def test_augmented_baseline_uses_new_manifest_but_original_source_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            original = {"files": [], "name": "original source"}
            augmented = {"files": [], "name": "augmented baseline"}
            audit.write_json(workspace / "experiment.json", {
                "source": str(workspace / "source"), "baseline_inventory": "inventory/baseline.json"})
            audit.write_json(workspace / "inventory/source.json", original)
            audit.write_json(workspace / "inventory/baseline.json", augmented)
            with patch.object(audit, "verify_inventory") as verify:
                with patch.object(audit, "Backend") as backend:
                    backend.return_value.start.side_effect = audit.AuditFailure("stop before model process")
                    result = audit.baseline(workspace, timeout=1)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual([call.args[1] for call in verify.call_args_list],
                             [original, augmented, original, augmented])

    def test_files_raises_on_os_walk_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake_walk(path, followlinks=False, onerror=None):
                del path, followlinks
                onerror(PermissionError("unreadable directory"))
                return iter(())

            with patch.object(audit.os, "walk", side_effect=fake_walk):
                with self.assertRaises(PermissionError):
                    list(audit.files(root))

    def test_prepare_checks_source_and_ancestors_for_reparse_before_resolve(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "target"
            target.mkdir()
            link = root / "source-link"
            try:
                link.symlink_to(target, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"directory symlinks are unavailable: {error}")
            with patch.object(audit, "EXPERIMENT_ROOT", root):
                with self.assertRaises(audit.AuditFailure):
                    audit.prepare(link, root / "workspace")

    def test_check_wav_and_wave_info_reject_truncated_and_silent_audio(self):
        import portable_runtime_audit_scenarios as scenarios

        header_only = io.BytesIO()
        with wave.open(header_only, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(32000)
            audio.writeframes(b"\x01\x00" * 10)
        # 截断尾部采样字节，使 declared frames 与实际字节长度不符
        truncated = header_only.getvalue()[:-4]
        with self.assertRaises(audit.AuditFailure):
            audit.check_wav(truncated)
        with self.assertRaises(audit.AuditFailure):
            scenarios.wave_info(truncated)

        silent = io.BytesIO()
        with wave.open(silent, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(32000)
            audio.writeframes(b"\x00\x00" * 10)
        with self.assertRaises(audit.AuditFailure):
            scenarios.wave_info(silent.getvalue())

    def test_same_origin_redirect_handler_blocks_cross_origin_and_allows_same_origin(self):
        import urllib.request

        handler = audit._SameOriginRedirectHandler("http://127.0.0.1:18600")
        req = urllib.request.Request("http://127.0.0.1:18600/start")
        for bad in ("https://127.0.0.1:18600/next", "http://localhost:18600/next", "http://127.0.0.1:19999/next"):
            with self.subTest(bad=bad):
                with self.assertRaises(audit.AuditFailure):
                    handler.redirect_request(req, None, 302, "Found", {}, bad)
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "/same-origin")
        self.assertEqual(redirected.full_url, "http://127.0.0.1:18600/same-origin")

    def test_backend_stop_terminates_reaps_and_closes_streams_when_marker_write_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            backend = audit.Backend(run, run, "cpu", timeout=1)
            backend.evidence_path = run / "probe-01.json"

            class _FakeStream:
                def __init__(self):
                    self.closed = False

                def close(self):
                    self.closed = True

            class _FakeProcess:
                def __init__(self):
                    self.terminated = False
                    self.waited = False
                    self.returncode = -15

                def poll(self):
                    return None

                def terminate(self):
                    self.terminated = True

                def wait(self, timeout=None):
                    del timeout
                    self.waited = True
                    return self.returncode

            stream = _FakeStream()
            proc = _FakeProcess()
            backend.streams = [stream]
            backend.process = proc
            # 把 .stop 建为目录使 write_text 抛出 IsADirectoryError/PermissionError
            (run / "probe-01.stop").mkdir()
            with self.assertRaises(OSError):
                backend.stop()
            self.assertTrue(proc.terminated)
            self.assertTrue(proc.waited)
            self.assertTrue(stream.closed)

    def test_quick_languages_unique_run_dir_preserves_startup_error_and_checks_model_device(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            (workspace / "baseline").mkdir()
            with patch.object(audit, "Backend") as mock_backend:
                mock_backend.return_value.start.side_effect = audit.AuditFailure("startup boom")
                first = audit.quick_languages(workspace, timeout=1, device="cuda")
                second = audit.quick_languages(workspace, timeout=1, device="cuda")
            self.assertEqual(first["status"], "blocked")
            self.assertEqual(first["error"], "startup boom")
            self.assertNotEqual(first["run"], second["run"])

        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            package = run / "package"
            package.mkdir()
            backend = audit.Backend(package, run, "cuda", timeout=1)
            backend.evidence_path = run / "probe-01.json"
            audit.write_json(
                backend.evidence_path,
                {
                    "python": str(package / "python.exe"),
                    "torch_file": str(package / "torch.py"),
                    "torchaudio_file": str(package / "torchaudio.py"),
                    "runtime_file": str(package / "runtime.py"),
                    "torch_device": "cuda",
                    "models": [{"resident_device": "cpu", "models": {"t2s_model": {"device": "cpu", "dtype": "float32"}}}],
                    "loaded_modules": [],
                    "python_modules": {},
                },
            )
            with self.assertRaisesRegex(audit.AuditFailure, "model device evidence"):
                backend.verify_provenance(require_models=True, timeout=0.0)

    def test_worker_audit_hook_requires_autorun_disable_flag_for_cmd_ver(self):
        hook = worker_audit_hook()
        system_cmd = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "system32/cmd.exe")
        with patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(PermissionError):
                hook("subprocess.Popen", (system_cmd, f'{system_cmd} /c "ver"'))
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            hook("subprocess.Popen", (system_cmd, f'{system_cmd} /d /c "ver"'))
            self.assertIn("AUDIT_READONLY_SYSTEM_PROBE", out.getvalue())

    def test_worker_loaded_modules_resizes_buffer_or_fails_instead_of_partial(self):
        if os.name != "nt":
            self.skipTest("EnumProcessModules retry is Windows-specific")
        worker_path = SCRIPT.with_name("portable_runtime_audit_worker.py")
        spec_w = importlib.util.spec_from_file_location("portable_worker", worker_path)
        worker_mod = importlib.util.module_from_spec(spec_w)
        spec_w.loader.exec_module(worker_mod)
        import ctypes
        from ctypes import wintypes

        modules = worker_mod.loaded_modules()
        self.assertTrue(modules)

        class _FakeKernel:
            class _GetProc:
                restype = None

                def __call__(self):
                    return 1

            GetCurrentProcess = _GetProc()

        class _AlwaysTooSmallPsapi:
            class _Enum:
                argtypes = None

                def __call__(self, process, buf, buf_size, needed_ptr):
                    del process, buf
                    needed_ptr._obj.value = buf_size + ctypes.sizeof(wintypes.HMODULE)
                    return 1

            class _GetName:
                argtypes = None

                def __call__(self, *args):
                    return 0

            EnumProcessModules = _Enum()
            GetModuleFileNameExW = _GetName()

        with patch.object(ctypes, "WinDLL", side_effect=[_FakeKernel(), _AlwaysTooSmallPsapi()]):
            with self.assertRaisesRegex(RuntimeError, "buffer remained too small"):
                worker_mod.loaded_modules()

    def test_scenarios_s04_s08_and_per_generation_provenance_checks(self):
        import portable_runtime_audit_scenarios as scenarios

        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(32000)
            audio.writeframes(b"\x01\x00\xff\xff" * 40)
        wav_bytes = wav_buf.getvalue()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "package"
            ref = package / "packages/models/builtin-v1/models/builtin/neuro2/audio1.wav"
            ref.parent.mkdir(parents=True)
            ref.write_bytes(wav_bytes)
            repo_root = Path(__file__).resolve().parents[2]
            hutao_meta = json.loads((repo_root / "storage/managed_voices/hutao1/voice.json").read_text(encoding="utf-8-sig"))
            for key in ("gpt_path", "sovits_path", "ref_audio"):
                p = Path(hutao_meta[key])
                if not p.is_absolute():
                    p = repo_root / p
                if not p.is_file():
                    self.skipTest(f"Real fixture absent: {p}")

            class _FakeBackend:
                def __init__(self):
                    self.package = package
                    self.run = root / "run"
                    self.run.mkdir()
                    self.timeout = 5
                    self.generation = 1
                    self.evidence_path = self.run / "probe-01.json"
                    self.evidence_path.write_text('{"preset_prewarm_supported": true}', encoding="utf-8")
                    self.last_response_headers = {}
                    self.params_cache = {"speed": 1.0}
                    self.provenance_calls = []
                    self._last_action = ""
                    self._segments = [
                        {"segment_id": "s1", "render_asset_id": "a1"},
                        {"segment_id": "s2", "render_asset_id": "a2"},
                    ]
                    self.process = type("P", (), {"returncode": 0})()

                def start(self, *, restart=False):
                    del restart
                    self.generation += 1
                    self.evidence_path = self.run / f"probe-{self.generation:02}.json"
                    self.evidence_path.write_text('{"preset_prewarm_supported": true}', encoding="utf-8")

                def stop(self):
                    pass

                def verify_provenance(self, *, after=None, require_models=False, timeout=5.0):
                    del after, timeout
                    self.provenance_calls.append((self.generation, self.evidence_path.name, require_models))
                    return {}

                def request(self, method, path, body=None, *, timeout=None, expected=(200,), headers=None):
                    del timeout, expected
                    self.last_response_headers = {}
                    if path == "/v1/edit-session/reference-audio":
                        return {"reference_asset_id": "ref-1"}
                    if path == "/v1/audio/inference/params-cache":
                        if method == "GET":
                            return {"payload": dict(self.params_cache), "updated_at": "2026-01-01T00:00:00Z"}
                        if method == "PUT":
                            self.params_cache = dict(body["payload"])
                            return {"payload": dict(self.params_cache), "updated_at": "2026-01-01T00:00:01Z"}
                    if path == "/v1/audio/speech":
                        self.last_response_headers = {"content-type": "audio/wav"}
                        return wav_bytes
                    if path == "/v1/edit-session/segments/split":
                        self._segments = [
                            {"segment_id": "s1", "render_asset_id": "a1"},
                            {"segment_id": "s2", "render_asset_id": "a2"},
                            {"segment_id": "s3", "render_asset_id": "a3"},
                        ]
                        return {"job": {"job_id": "job-1"}}
                    if path == "/v1/edit-session/snapshot":
                        return {
                            "session_status": "ready",
                            "document_id": "doc-1",
                            "document_version": 1,
                            "segments": list(self._segments),
                            "edges": [{"edge_id": "e1"}],
                        }
                    if path == "/v1/edit-session/playback-map":
                        return {"playable_sample_span": [0, 80]}
                    if path == "/v1/edit-session/composition":
                        return {"audio_delivery": {"audio_url": "/comp.wav"}}
                    if path == "/comp.wav":
                        if headers and headers.get("Range") == "bytes=0-43":
                            self.last_response_headers = {"content-range": f"bytes 0-43/{len(wav_bytes)}"}
                            return wav_bytes[:44]
                        return wav_bytes
                    if path.endswith("/events"):
                        return b"event: job_state_changed\ndata: {}\n\n"
                    if path in ("/v1/edit-session/initialize", "/v1/projects/new") or path.endswith("/resume"):
                        return {"job": {"job_id": "job-1"}}
                    if path.startswith("/v1/edit-session/render-jobs/"):
                        status = "paused" if "pause" in getattr(self, "_last_action", "") else "completed"
                        if path.endswith("/pause"):
                            self._last_action = "pause"
                            return {}
                        if path.endswith("/cancel"):
                            self._last_action = "cancel"
                            return {}
                        if self._last_action == "cancel":
                            self._last_action = ""
                            return {"status": "cancelled_partial"}
                        self._last_action = ""
                        return {"status": status}
                    if path == "/v1/edit-session/checkpoints/current":
                        return {"checkpoint": {"id": "cp-1"}}
                    if path.startswith("/v1/edit-session/exports/"):
                        if method == "POST":
                            return {"job": {"export_job_id": "exp-1"}}
                        return {"status": "completed"}
                    if path == "/v1/models/audit-hutao/presets/audit-hutao:default/prewarm":
                        return {"status": "prewarmed"}
                    if path == "/v1/projects/save":
                        (self.run / "exports").mkdir(exist_ok=True)
                        Path(body["target"]).write_bytes(b"project")
                        return {}
                    if path == "/v1/projects/state":
                        return {"target_path": str(self.run / "exports/审计 工程.neo")}
                    return {}

            backend = _FakeBackend()
            coverage = {f"S{i:02d}": {"status": "not-run"} for i in range(4, 15)}
            scenarios.run_remaining(backend, coverage)
            self.assertEqual(coverage["S04"]["formats_checked"], ["wav"])
            self.assertEqual(backend.params_cache, {"speed": 1.0})
            self.assertEqual(
                backend.provenance_calls,
                [
                    (1, "probe-01.json", True),
                    (2, "probe-02.json", False),
                    (2, "probe-02.json", True),
                    (3, "probe-03.json", False),
                ],
            )


if __name__ == "__main__":
    unittest.main()
