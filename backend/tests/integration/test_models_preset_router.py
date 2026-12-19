from __future__ import annotations

import io
import json
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.core.settings import AppSettings
from backend.app.main import create_app
from backend.app.services.model_catalog import ModelCatalogService


def _wav_bytes(*, duration_ms: int = 400, sample_rate: int = 16000, amplitude: int = 1) -> bytes:
    frames = int(sample_rate * duration_ms / 1000)
    sample = int(amplitude & 0x7F).to_bytes(2, "little", signed=True)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(sample * frames)
    return buf.getvalue()


def _settings(tmp_path: Path) -> AppSettings:
    config = tmp_path / "config" / "voices.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{}", encoding="utf-8")
    return AppSettings(
        project_root=tmp_path,
        voices_config_path=config,
        user_data_root=tmp_path / "user_data",
        managed_voices_dir=tmp_path / "storage" / "managed_voices",
    )


def test_preset_router_crud_upload_audio_range_and_error_handling(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ("sovits_v2",)))
    settings = _settings(tmp_path)

    with TestClient(create_app(settings=settings)) as client:
        # 导入两个托管模型
        for model_id in ("model-a", "model-b"):
            resp = client.post(
                "/v1/models/import-managed",
                data={"model_id": model_id},
                files={
                    "gpt_file": (f"{model_id}.ckpt", f"gpt-{model_id}".encode()),
                    "sovits_file": (f"{model_id}.pth", f"sovits-{model_id}".encode()),
                },
            )
            assert resp.status_code == 201, resp.text

        # 1. Multipart 创建默认预设
        wav_a = _wav_bytes(duration_ms=500, amplitude=2)
        create_a = client.post(
            "/v1/models/model-a/presets",
            data={
                "preset_id": "model-a:default",
                "name": "默认",
                "speaker_reference_text": "你好，这是默认预设。",
                "speaker_reference_language": "zh",
                "emotion_label": "neutral",
                "defaults_json": json.dumps({"speed": 1.0, "top_k": 15}),
                "is_default": "true",
            },
            files={"audio_file": ("ref_a.wav", wav_a, "audio/wav")},
        )
        assert create_a.status_code == 201, create_a.text
        preset_a = create_a.json()
        assert preset_a["preset_id"] == "model-a:default"
        assert preset_a["source"] == "managed"
        assert preset_a["is_default"] is True
        assert preset_a["speaker_audio_duration_ms"] == 500
        assert preset_a["speaker_audio_url"] == "/v1/models/model-a/presets/model-a%3Adefault/audio"

        # 2. JSON 方式传本地路径创建第二个预设（自动复制到托管目录）
        local_wav = tmp_path / "local_happy.wav"
        local_wav.write_bytes(_wav_bytes(duration_ms=600, amplitude=5))
        create_happy = client.post(
            "/v1/models/model-a/presets",
            json={
                "preset_id": "happy",
                "name": "开心",
                "emotion_label": "happy",
                "speaker_reference_audio_path": str(local_wav),
                "speaker_reference_text": "今天真开心！",
                "speaker_reference_language": "zh",
            },
        )
        assert create_happy.status_code == 201, create_happy.text
        happy = create_happy.json()
        assert happy["source"] == "managed"
        assert happy["speaker_reference_audio_path"] != str(local_wav)
        assert Path(happy["speaker_reference_audio_path"]).is_file()

        # 3. 树接口与列表/详情接口
        tree = client.get("/v1/model-catalog/tree").json()
        model_a_node = next(item for item in tree if item["model"]["model_id"] == "model-a")
        assert [p["preset_id"] for p in model_a_node["presets"]] == ["model-a:default", "happy"]

        list_a = client.get("/v1/models/model-a/presets")
        assert list_a.status_code == 200
        assert len(list_a.json()) == 2

        detail_happy = client.get("/v1/models/model-a/presets/happy")
        assert detail_happy.status_code == 200
        assert detail_happy.json()["preset_revision"] == happy["preset_revision"]

        # 4. 音频流、Range 与 ETag / 304
        audio_full = client.get(happy["speaker_audio_url"])
        assert audio_full.status_code == 200
        assert audio_full.headers["accept-ranges"] == "bytes"
        assert audio_full.content == local_wav.read_bytes()
        etag = audio_full.headers["etag"]

        audio_range = client.get(happy["speaker_audio_url"], headers={"Range": "bytes=0-15"})
        assert audio_range.status_code == 206
        assert audio_range.headers["content-range"].startswith("bytes 0-15/")
        assert len(audio_range.content) == 16

        audio_304 = client.get(happy["speaker_audio_url"], headers={"If-None-Match": etag})
        assert audio_304.status_code == 304

        # 5. PATCH 仅改元数据保持 preset_revision 不变
        patch_meta = client.patch(
            "/v1/models/model-a/presets/happy",
            json={"name": "超开心", "emotion_label": "excited", "defaults": {"speed": 1.2}},
        )
        assert patch_meta.status_code == 200, patch_meta.text
        assert patch_meta.json()["preset_revision"] == happy["preset_revision"]
        assert patch_meta.json()["metadata_revision"] == 2

        # 6. PATCH multipart 替换音频更新 preset_revision
        wav_happy_v2 = _wav_bytes(duration_ms=750, amplitude=9)
        patch_audio = client.patch(
            "/v1/models/model-a/presets/happy",
            data={"speaker_reference_text": "新文本内容"},
            files={"audio_file": ("happy_v2.wav", wav_happy_v2, "audio/wav")},
        )
        assert patch_audio.status_code == 200, patch_audio.text
        assert patch_audio.json()["preset_revision"] != happy["preset_revision"]
        assert patch_audio.json()["speaker_audio_duration_ms"] == 750

        # 7. PATCH / POST 非法输入返回 422/400，绝不 500
        bad_patch_text = client.patch(
            "/v1/models/model-a/presets/happy",
            json={"speaker_reference_text": "   "},
        )
        assert bad_patch_text.status_code == 422

        bad_patch_style = client.patch(
            "/v1/models/model-a/presets/happy",
            json={"style_reference_text": "forbidden"},
        )
        assert bad_patch_style.status_code == 422

        bad_post_audio = client.post(
            "/v1/models/model-a/presets",
            data={
                "name": "坏音频",
                "speaker_reference_text": "文本",
                "speaker_reference_language": "zh",
            },
            files={"audio_file": ("bad.wav", b"not-audio", "audio/wav")},
        )
        assert bad_post_audio.status_code == 422

        # 8. 跨模型误传预设 ID 返回 400 (PRESET_MODEL_MISMATCH)
        cross_detail = client.get("/v1/models/model-b/presets/happy")
        assert cross_detail.status_code == 400
        assert cross_detail.json()["error"]["code"] == "PRESET_MODEL_MISMATCH"

        cross_patch = client.patch("/v1/models/model-b/presets/happy", json={"name": "越权"})
        assert cross_patch.status_code == 400

        # 9. prewarm 端点安全可执行
        prewarm = client.post("/v1/models/model-a/presets/happy/prewarm")
        assert prewarm.status_code == 200
        assert prewarm.json()["preset_id"] == "happy"

        # 10. 默认预设保护 & 音频文件缺失 404 PRESET_AUDIO_MISSING
        del_default = client.delete("/v1/models/model-a/presets/model-a:default")
        assert del_default.status_code == 409
        assert del_default.json()["error"]["code"] == "PRESET_DEFAULT_PROTECTED"

        happy_path = Path(patch_audio.json()["speaker_reference_audio_path"])
        happy_path.unlink()
        missing_audio_resp = client.get(happy["speaker_audio_url"])
        assert missing_audio_resp.status_code == 404
        assert missing_audio_resp.json()["error"]["code"] == "PRESET_AUDIO_MISSING"

        del_happy = client.delete("/v1/models/model-a/presets/happy")
        assert del_happy.status_code == 200
        assert [p["preset_id"] for p in client.get("/v1/models/model-a/presets").json()] == ["model-a:default"]
