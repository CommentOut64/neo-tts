"""Real HTTP scenarios against the frozen portable backend, never TestClient."""
import array
import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
import time
import uuid
import wave


class AuditFailure(RuntimeError):
    pass


def check_wav(payload: bytes) -> dict:
    with wave.open(io.BytesIO(payload), "rb") as audio:
        frames = audio.readframes(audio.getnframes())
        result = {"frames": audio.getnframes(), "rate": audio.getframerate(),
                  "channels": audio.getnchannels(), "width": audio.getsampwidth()}
    expected_bytes = result["frames"] * result["channels"] * result["width"]
    if len(frames) != expected_bytes:
        raise AuditFailure(f"Truncated WAV data: expected {expected_bytes} bytes, got {len(frames)}")
    if result["width"] == 1:
        samples = [value - 128 for value in frames]
    elif result["width"] in (2, 4):
        values = array.array("h" if result["width"] == 2 else "i")
        values.frombytes(frames)
        if sys.byteorder != "little":
            values.byteswap()
        samples = values
    elif result["width"] == 3:
        samples = [int.from_bytes(frames[index:index + 3], "little", signed=True) for index in range(0, len(frames), 3)]
    else:
        raise AuditFailure(f"Unsupported PCM sample width: {result['width']}")
    if not result["frames"] or not samples or not any(value != 0 for value in samples):
        raise AuditFailure("Empty or silent WAV")
    if result["rate"] not in (16000, 22050, 24000, 32000, 44100, 48000):
        raise AuditFailure(f"Unexpected sample rate: {result}")
    result["sha256"] = hashlib.sha256(payload).hexdigest()
    result["peak"] = max(abs(value) for value in samples)
    return result


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_job(backend, payload, *, terminal="completed", export=False):
    job = payload["job"]
    identifier = job["export_job_id" if export else "job_id"]
    prefix = "/v1/edit-session/exports/" if export else "/v1/edit-session/render-jobs/"
    deadline = time.monotonic() + backend.timeout
    while time.monotonic() < deadline:
        status = backend.request("GET", prefix + identifier)
        if status["status"] in ("completed", "failed", "cancelled", "cancelled_partial", "paused"):
            require(status["status"] == terminal, f"Job unexpectedly terminated: {status}")
            return status
        time.sleep(0.25)
    raise RuntimeError(f"Job timed out: {identifier}")


def operation(backend, path, body=None, method="POST"):
    result = backend.request(method, path, body, expected=(200, 201, 202))
    if isinstance(result, dict) and "job" in result:
        wait_job(backend, result)
    return result


def snapshot(backend):
    value = backend.request("GET", "/v1/edit-session/snapshot")
    require(value["session_status"] == "ready", f"Session is not ready: {value['session_status']}")
    return value


def multipart(fields, name, filename, content, content_type="audio/wav"):
    boundary = "audit-" + uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'.encode())
    parts.extend((content, f"\r\n--{boundary}--\r\n".encode()))
    return b"".join(parts), {"Content-Type": "multipart/form-data; boundary=" + boundary}


def wave_info(payload):
    info = check_wav(payload)
    return info["frames"], info["rate"]


def run_remaining(backend, coverage):
    def case(identifier, callback):
        started = time.perf_counter()
        try:
            callback()
            coverage[identifier].update(status="pass", elapsed=time.perf_counter() - started)
        except Exception as error:
            coverage[identifier].update(status="fail", error=str(error), elapsed=time.perf_counter() - started)
            raise

    reference = backend.package / "packages/models/builtin-v1/models/builtin/neuro2/audio1.wav"
    saved = {}

    def reference_and_params():
        payload, headers = multipart({"reference_text": "Hello.", "reference_language": "en"},
                                     "ref_audio_file", "reference.wav", reference.read_bytes())
        upload = backend.request("POST", "/v1/edit-session/reference-audio", payload,
                                 headers=headers, expected=(200, 201))
        require(upload.get("reference_audio_path") or upload.get("reference_asset_id"), "Reference upload lacks identity")
        current = backend.request("GET", "/v1/audio/inference/params-cache")
        original_payload = current.get("payload") if isinstance(current.get("payload"), dict) else {}
        distinct_speed = 1.15 if original_payload.get("speed") != 1.15 else 1.05
        probe_payload = {**original_payload, "speed": distinct_speed}
        try:
            backend.request("PUT", "/v1/audio/inference/params-cache", {"payload": probe_payload})
            updated = backend.request("GET", "/v1/audio/inference/params-cache")
            require(updated.get("payload") == probe_payload, f"Params cache PUT did not persist: {updated}")
        finally:
            backend.request("PUT", "/v1/audio/inference/params-cache", {"payload": original_payload})
            restored = backend.request("GET", "/v1/audio/inference/params-cache")
            require(restored.get("payload") == original_payload, f"Params cache restore failed: {restored}")
        audio = backend.request("POST", "/v1/audio/speech", {
            "input": "A second audio test.",
            "voice": "neuro2",
            "text_lang": "en",
            "response_format": "wav",
            "speed": 1.1,
            "pause_length": 0.2,
        })
        content_type = getattr(backend, "last_response_headers", {}).get("content-type", "")
        require(content_type.startswith("audio/wav"), f"Unexpected speech content-type: {content_type!r}")
        wave_info(audio)
        coverage["S04"]["formats_checked"] = ["wav"]
        saved["reference_upload"] = upload

    case("S04", reference_and_params)

    def import_and_switch():
        repo = Path(__file__).resolve().parents[2]
        meta = json.loads((repo / "storage/managed_voices/hutao1/voice.json").read_text(encoding="utf-8-sig"))
        fixture = backend.run / "fixtures/hutao1"
        fixture.mkdir(parents=True)
        local = {}
        for key in ("gpt_path", "sovits_path", "ref_audio"):
            source = Path(meta[key])
            if not source.is_absolute():
                source = repo / source
            require(source.is_file(), f"Required real fixture is absent: {source}")
            target = fixture / source.name
            shutil.copyfile(source, target)
            require(hashlib.sha256(source.read_bytes()).digest() == hashlib.sha256(target.read_bytes()).digest(), "Fixture copy mismatch")
            local[key] = str(target)
        model = backend.request("POST", "/v1/models/import", {"model_id": "audit-hutao", "gpt_path": local["gpt_path"],
                                                              "sovits_path": local["sovits_path"]}, expected=(201,))
        preset = backend.request("POST", "/v1/models/audit-hutao/presets", {
            "preset_id": "audit-hutao:default", "speaker_reference_audio_path": local["ref_audio"],
            "speaker_reference_text": meta["ref_text"], "speaker_reference_language": meta["ref_lang"],
            "name": "audit", "is_default": True}, expected=(201,))
        for name in ("audit edited", "audit"):
            backend.request("PATCH", "/v1/models/audit-hutao/presets/audit-hutao:default", {"name": name})
        prewarm = backend.request("POST", "/v1/models/audit-hutao/presets/audit-hutao:default/prewarm")
        probe = json.loads(backend.evidence_path.read_text(encoding="utf8"))
        require(prewarm["status"] == "prewarmed" or
                (prewarm["status"] == "skipped" and probe.get("preset_prewarm_supported") is False),
                f"Supported preset prewarm silently skipped: {prewarm}")
        for selected in ("neuro2", "audit-hutao", "neuro2"):
            request = {"input": "你好。", "voice": "neuro2", "text_lang": "zh"}
            if selected != "neuro2":
                request.update(model_id=selected, preset_id="audit-hutao:default")
            wave_info(backend.request("POST", "/v1/audio/speech", request))
        saved.update(imported_model=model, imported_preset=preset)

    case("S05", import_and_switch)

    def initialize():
        backend.request("POST", "/v1/projects/new", {}, expected=(201,))
        accepted = operation(backend, "/v1/edit-session/initialize", {
            "raw_text": "今天的天气很好。我们一起去公园散步。", "voice_id": "neuro2", "text_language": "zh",
            "segment_boundary_mode": "raw_strong_punctuation"})
        current = snapshot(backend)
        require(len(current["segments"]) == 2 and len(current["edges"]) == 1, "Initialization lost text segments")
        backend.request("GET", "/v1/edit-session/editor-state")
        backend.request("GET", "/v1/edit-session/timeline")
        job_id = accepted["job"]["job_id"]
        stream = backend.request("GET", f"/v1/edit-session/render-jobs/{job_id}/events")
        require(b"data:" in stream, "Render SSE has no data")
        saved["initial"] = current

    case("S06", initialize)

    def edits():
        current = snapshot(backend)
        first = current["segments"][0]["segment_id"]
        operation(backend, f"/v1/edit-session/segments/{first}", {"text": "今天的天气非常好。", "text_language": "zh"}, method="PATCH")
        operation(backend, f"/v1/edit-session/segments/{first}/rerender")
        backend.request("PATCH", f"/v1/edit-session/segments/{first}/render-profile/config", {"speed": 1.05})
        operation(backend, f"/v1/edit-session/segments/{first}/rerender")
        operation(backend, "/v1/edit-session/segments", {"after_segment_id": first, "raw_text": "我们慢慢走。", "text_language": "zh"})
        current = snapshot(backend)
        inserted = current["segments"][1]["segment_id"]
        operation(backend, "/v1/edit-session/segments/split", {"segment_id": inserted, "left_text": "我们", "right_text": "慢慢走。", "text_language": "zh"})
        current = snapshot(backend)
        operation(backend, "/v1/edit-session/segments/merge", {"left_segment_id": current["segments"][1]["segment_id"], "right_segment_id": current["segments"][2]["segment_id"]})
        current = snapshot(backend)
        operation(backend, "/v1/edit-session/segments/reorder", {"base_document_version": current["document_version"], "ordered_segment_ids": [s["segment_id"] for s in reversed(current["segments"])]})
        operation(backend, "/v1/edit-session/undo")
        operation(backend, "/v1/edit-session/redo")
        current = snapshot(backend)
        operation(backend, "/v1/edit-session/segments/" + current["segments"][1]["segment_id"], method="DELETE")

    case("S07", edits)

    def boundaries_and_exports():
        current = snapshot(backend)
        edge = current["edges"][0]["edge_id"]
        operation(backend, "/v1/edit-session/edges/" + edge,
                  {"boundary_strategy": "crossfade_only", "pause_duration_seconds": 0.4}, method="PATCH")
        current = snapshot(backend)
        for kind in ("segments", "composition"):
            export = backend.request("POST", "/v1/edit-session/exports/" + kind, {
                "document_version": current["document_version"], "target_dir": str(backend.run / "exports" / kind),
                "overwrite_policy": "replace"}, expected=(202,))
            wait_job(backend, export, export=True)
        mapping = backend.request("GET", "/v1/edit-session/playback-map")
        composition = backend.request("GET", "/v1/edit-session/composition")
        url = composition["audio_delivery"]["audio_url"]
        full_wav = backend.request("GET", url)
        frames, rate = wave_info(full_wav)
        require(frames == mapping["playable_sample_span"][1], "Composition/playback sample counts differ")
        partial = backend.request("GET", url, headers={"Range": "bytes=0-43"}, expected=(206,))
        require(partial == full_wav[:44], "Audio byte range does not match full WAV prefix")
        content_range = getattr(backend, "last_response_headers", {}).get("content-range")
        expected_range = f"bytes 0-43/{len(full_wav)}"
        require(content_range == expected_range, f"Unexpected Content-Range header: {content_range!r} != {expected_range!r}")
        saved["composition"] = {"frames": frames, "rate": rate}

    case("S08", boundaries_and_exports)

    def pause_resume():
        # Separate long real job; never skip a missed pause window.
        operation(backend, "/v1/projects/new", {})
        accepted = backend.request("POST", "/v1/edit-session/initialize", {
            "raw_text": "今天我们在公园里慢慢散步，大家都觉得非常开心。" * 8,
            "voice_id": "neuro2", "text_language": "zh"}, expected=(202,))
        identifier = accepted["job"]["job_id"]
        backend.request("POST", f"/v1/edit-session/render-jobs/{identifier}/pause", expected=(200, 202))
        wait_job(backend, accepted, terminal="paused")
        checkpoint = backend.request("GET", "/v1/edit-session/checkpoints/current")
        require(checkpoint.get("checkpoint"), "Paused job has no durable checkpoint")
        resumed = backend.request("POST", f"/v1/edit-session/render-jobs/{identifier}/resume", expected=(202,))
        wait_job(backend, resumed)
        saved["checkpoint"] = checkpoint

    case("S09", pause_resume)

    def cancel_rerun():
        operation(backend, "/v1/projects/new", {})
        accepted = backend.request("POST", "/v1/edit-session/initialize", {
            "raw_text": "我们一起去公园散步，然后回家休息。" * 8, "voice_id": "neuro2", "text_language": "zh"}, expected=(202,))
        identifier = accepted["job"]["job_id"]
        backend.request("POST", f"/v1/edit-session/render-jobs/{identifier}/cancel", expected=(200, 202))
        wait_job(backend, accepted, terminal="cancelled_partial")
        backend.request("POST", "/v1/audio/inference/cleanup-residuals")
        wave_info(backend.request("POST", "/v1/audio/speech", {"input": "你好。", "voice": "neuro2", "text_lang": "zh"}))
        operation(backend, "/v1/projects/new", {})
        operation(backend, "/v1/edit-session/initialize", {"raw_text": "我们回家休息。", "voice_id": "neuro2", "text_language": "zh"})

    case("S10", cancel_rerun)

    def project_roundtrip():
        current = snapshot(backend)
        path = backend.run / "exports/审计 工程.neo"
        payload = {"project": {"project_id": current["document_id"]}}
        backend.request("POST", "/v1/projects/save", {"target": str(path), "payload": payload})
        before = [s["render_asset_id"] for s in current["segments"]]
        backend.request("POST", "/v1/projects/close", {})
        backend.request("POST", "/v1/projects/open", {"path": str(path)})
        require([s["render_asset_id"] for s in snapshot(backend)["segments"]] == before, "Saved assets changed after reopen")
        backend.request("POST", "/v1/projects/rename", {"name": "审计 重命名", "expected_target_path": str(path)})
        saved["project_state"] = backend.request("GET", "/v1/projects/state")
        saved["asset_ids"] = before

    case("S11", project_roundtrip)

    def restart_recovery():
        target = saved["project_state"]["target_path"]
        require(Path(target).is_file(), "Saved project is absent")
        project_hash = hashlib.sha256(Path(target).read_bytes()).hexdigest()
        # 停止第 1 代 worker 前先校验 S04-S11 完整工作负载的来源与设备证据。
        backend.verify_provenance(after=time.time(), require_models=True)
        backend.stop()
        backend.start(restart=True)
        backend.request("POST", "/v1/projects/open", {"path": target})
        require([s["render_asset_id"] for s in snapshot(backend)["segments"]] == saved["asset_ids"], "Restart lost audio asset identities")
        require(hashlib.sha256(Path(target).read_bytes()).hexdigest() == project_hash, "Restart rewrote source project")
        backend.verify_provenance(after=time.time())

    case("S12", restart_recovery)

    def lifecycle():
        backend.request("POST", "/v1/audio/inference/cleanup-residuals")
        wave_info(backend.request("POST", "/v1/audio/speech", {"input": "Hello again.", "voice": "neuro2", "text_lang": "en"}))
        after_speech = time.time()
        backend.request("POST", "/v1/system/prepare-exit")
        backend.verify_provenance(after=after_speech, require_models=True)
        backend.stop()
        require(backend.process.returncode == 0, "Backend exited abnormally")
        backend.start(restart=True)
        backend.request("GET", "/health")

    case("S13", lifecycle)

    def invalid_input():
        before = snapshot(backend)
        backend.request("POST", "/v1/edit-session/segments/split", {"segment_id": "absent", "left_text": "a", "right_text": "b"}, expected=(400, 404, 409, 422))
        after = snapshot(backend)
        require(before["document_version"] == after["document_version"], "Rejected edit changed document")
        backend.verify_provenance(after=time.time())

    case("S14", invalid_input)
