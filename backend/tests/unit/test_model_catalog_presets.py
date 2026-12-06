from __future__ import annotations

import io
import json
import wave
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.app.schemas.model_catalog import (
    PresetCreateRequest,
    PresetPatchRequest,
)
from backend.app.services.model_catalog import (
    CatalogConflictError,
    CatalogMismatchError,
    CatalogValidationError,
    ModelCatalogService,
    compute_preset_revision,
)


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


def _register_test_model(catalog: ModelCatalogService, tmp_path: Path, model_id: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ("sovits_v2",)))
    gpt = tmp_path / f"{model_id}.ckpt"
    sovits = tmp_path / f"{model_id}.pth"
    gpt.write_bytes(f"gpt-{model_id}".encode())
    sovits.write_bytes(f"sovits-{model_id}".encode())
    model = catalog.register_builtin(model_id=model_id, gpt_path=gpt, sovits_path=sovits)
    return model.model_revision


def test_preset_triplet_and_audio_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    catalog = ModelCatalogService(user_data_root=tmp_path, max_preset_audio_bytes=1024 * 1024)
    _register_test_model(catalog, tmp_path, "m1", monkeypatch)

    valid_wav = tmp_path / "valid.wav"
    valid_wav.write_bytes(_wav_bytes(duration_ms=600))

    # 1. 缺失音频文件
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_preset(
            "m1",
            PresetCreateRequest(
                preset_id="missing-audio",
                speaker_reference_audio_path=str(tmp_path / "nope.wav"),
                speaker_reference_text="你好世界",
                speaker_reference_language="zh",
            ),
        )
    assert exc_info.value.code == "PRESET_AUDIO_INVALID"

    # 2. 空参考文本
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_preset(
            "m1",
            PresetCreateRequest(
                preset_id="empty-text",
                speaker_reference_audio_path=str(valid_wav),
                speaker_reference_text="   ",
                speaker_reference_language="zh",
            ),
        )
    assert exc_info.value.code == "PRESET_INVALID_TRIPLET"

    # 3. 无效参考语言
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_preset(
            "m1",
            PresetCreateRequest(
                preset_id="bad-lang",
                speaker_reference_audio_path=str(valid_wav),
                speaker_reference_text="你好",
                speaker_reference_language="klingon",
            ),
        )
    assert exc_info.value.code == "PRESET_INVALID_TRIPLET"

    # 4. 损坏的音频字节
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_managed_preset(
            "m1",
            audio_filename="corrupt.wav",
            audio_bytes=b"not-a-valid-wav-file",
            speaker_reference_text="你好",
            speaker_reference_language="zh",
        )
    assert exc_info.value.code == "PRESET_AUDIO_INVALID"

    # 5. 0 帧 WAV
    zero_buf = io.BytesIO()
    with wave.open(zero_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"")
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_managed_preset(
            "m1",
            audio_filename="zero.wav",
            audio_bytes=zero_buf.getvalue(),
            speaker_reference_text="你好",
            speaker_reference_language="zh",
        )
    assert exc_info.value.code == "PRESET_AUDIO_INVALID"

    # 6. 超长音频 (>60s)
    too_long = _wav_bytes(duration_ms=61_000, sample_rate=8000)
    with pytest.raises(CatalogValidationError) as exc_info:
        catalog.create_managed_preset(
            "m1",
            audio_filename="long.wav",
            audio_bytes=too_long,
            speaker_reference_text="你好",
            speaker_reference_language="zh",
        )
    assert exc_info.value.code == "PRESET_AUDIO_INVALID"

    # 7. style_reference_* 写入入口已彻底拒绝
    with pytest.raises(ValidationError):
        PresetCreateRequest.model_validate(
            {
                "speaker_reference_audio_path": str(valid_wav),
                "speaker_reference_text": "你好",
                "speaker_reference_language": "zh",
                "style_reference_audio_path": str(valid_wav),
            }
        )
    with pytest.raises(ValidationError):
        PresetPatchRequest.model_validate({"style_reference_text": "nope"})


def test_deterministic_preset_revision_stability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    catalog = ModelCatalogService(user_data_root=tmp_path)
    model_rev = _register_test_model(catalog, tmp_path, "m1", monkeypatch)

    wav1 = _wav_bytes(duration_ms=500, amplitude=3)
    created = catalog.create_managed_preset(
        "m1",
        preset_id="m1:default",
        audio_filename="ref1.wav",
        audio_bytes=wav1,
        speaker_reference_text="  这是参考文本  ",
        speaker_reference_language="ZH",
        name="默认",
        emotion_label="neutral",
        defaults={"speed": 1.0, "top_k": 15},
    )
    assert len(created.preset_revision) == 64
    assert created.metadata_revision == 1
    assert created.speaker_reference_language == "zh"
    assert created.speaker_reference_text == "这是参考文本"
    assert created.speaker_audio_duration_ms == 500
    assert created.speaker_audio_sample_rate == 16000
    assert created.speaker_audio_channels == 1
    assert created.preset_revision == compute_preset_revision(
        model_revision=model_rev,
        speaker_audio_sha256=created.speaker_reference_audio_sha256,
        speaker_reference_text="这是参考文本",
        speaker_reference_language="zh",
    )

    # 修改展示元数据（名称、情感标签、默认采样参数）不应改变 preset_revision
    meta_updated = catalog.update_preset(
        "m1",
        "m1:default",
        PresetPatchRequest(name="温柔", emotion_label="gentle", defaults={"speed": 1.15}),
    )
    assert meta_updated.preset_revision == created.preset_revision
    assert meta_updated.metadata_revision == 2
    assert meta_updated.name == "温柔"
    assert meta_updated.emotion_label == "gentle"

    # 修改参考文本必变 preset_revision
    text_updated = catalog.update_preset(
        "m1",
        "m1:default",
        PresetPatchRequest(speaker_reference_text="另一句参考文本"),
    )
    assert text_updated.preset_revision != created.preset_revision
    assert text_updated.metadata_revision == 3

    # 修改参考语言必变 preset_revision
    lang_updated = catalog.update_preset(
        "m1",
        "m1:default",
        PresetPatchRequest(speaker_reference_language="ja"),
    )
    assert lang_updated.preset_revision != text_updated.preset_revision
    assert lang_updated.metadata_revision == 4

    # 替换参考音频字节必变 preset_revision
    wav2 = _wav_bytes(duration_ms=700, amplitude=9)
    audio_updated = catalog.update_preset(
        "m1",
        "m1:default",
        PresetPatchRequest(),
        audio_filename="ref2.wav",
        audio_bytes=wav2,
    )
    assert audio_updated.preset_revision != lang_updated.preset_revision
    assert audio_updated.speaker_reference_audio_sha256 != created.speaker_reference_audio_sha256
    assert audio_updated.speaker_audio_duration_ms == 700


def test_model_preset_isolation_default_protection_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    catalog = ModelCatalogService(user_data_root=tmp_path)
    _register_test_model(catalog, tmp_path, "model-a", monkeypatch)
    _register_test_model(catalog, tmp_path, "model-b", monkeypatch)

    p_a_default = catalog.create_managed_preset(
        "model-a",
        preset_id="model-a:default",
        audio_filename="a.wav",
        audio_bytes=_wav_bytes(amplitude=1),
        speaker_reference_text="模型A默认",
        speaker_reference_language="zh",
        name="默认",
    )
    p_a_happy = catalog.create_managed_preset(
        "model-a",
        preset_id="preset-only-a",
        audio_filename="a_happy.wav",
        audio_bytes=_wav_bytes(amplitude=2),
        speaker_reference_text="模型A开心",
        speaker_reference_language="zh",
        name="开心",
        emotion_label="happy",
    )
    p_b_default = catalog.create_managed_preset(
        "model-b",
        preset_id="model-b:default",
        audio_filename="b.wav",
        audio_bytes=_wav_bytes(amplitude=3),
        speaker_reference_text="模型B默认",
        speaker_reference_language="en",
        name="default",
    )

    # 托管音频按模型物理目录严格隔离，且 Windows 下 ':' 已安全编码
    assert Path(p_a_default.speaker_reference_audio_path).is_file()
    assert Path(p_a_happy.speaker_reference_audio_path).is_file()
    assert Path(p_b_default.speaker_reference_audio_path).is_file()
    assert "model-a" in p_a_happy.speaker_reference_audio_path
    assert "model-b" in p_b_default.speaker_reference_audio_path

    # 跨模型读取/解析/更新/删除一律拒绝
    with pytest.raises(CatalogMismatchError) as exc_info:
        catalog.get_preset("model-b", "preset-only-a")
    assert exc_info.value.code == "PRESET_MODEL_MISMATCH"

    with pytest.raises(CatalogMismatchError):
        catalog.resolve(model_id="model-b", preset_id="preset-only-a")

    with pytest.raises(CatalogMismatchError):
        catalog.update_preset("model-b", "preset-only-a", PresetPatchRequest(name="盗用"))

    with pytest.raises(CatalogMismatchError):
        catalog.delete_preset("model-b", "preset-only-a")

    # 保护默认预设与唯一预设
    with pytest.raises(CatalogConflictError) as exc_info:
        catalog.delete_preset("model-b", "model-b:default")
    assert exc_info.value.code == "PRESET_DEFAULT_PROTECTED"

    with pytest.raises(CatalogConflictError) as exc_info:
        catalog.delete_preset("model-a", "model-a:default")
    assert exc_info.value.code == "PRESET_DEFAULT_PROTECTED"

    # 删除非默认预设会清理其托管音频文件
    happy_audio_path = Path(p_a_happy.speaker_reference_audio_path)
    catalog.delete_preset("model-a", "preset-only-a")
    assert not happy_audio_path.exists()
    assert [p.preset_id for p in catalog.list_presets("model-a")] == ["model-a:default"]


def test_legacy_catalog_json_smooth_migration(tmp_path: Path):
    models_root = tmp_path / "models"
    models_root.mkdir(parents=True)
    gpt = tmp_path / "legacy.ckpt"
    sovits = tmp_path / "legacy.pth"
    ref = tmp_path / "legacy.wav"
    gpt.write_bytes(b"legacy-gpt")
    sovits.write_bytes(b"legacy-sovits")
    ref.write_bytes(_wav_bytes(duration_ms=450))

    legacy_manifest = {
        "schema_version": 1,
        "models": [
            {
                "model_id": "legacy-m",
                "model_revision": "rev-1",
                "source": "builtin",
                "gpt_path_hint": str(gpt),
                "sovits_path_hint": str(sovits),
                "gpt_content_sha256": "g" * 64,
                "sovits_content_sha256": "s" * 64,
                "version_status": "supported",
                "capabilities": ["sovits_v2"],
            }
        ],
        "presets": [
            {
                "preset_id": "legacy-m:default",
                "preset_revision": "legacy-preset-rev",
                "model_id": "legacy-m",
                "model_revision": "rev-1",
                "speaker_reference_audio_path": str(ref),
                "speaker_reference_text": "历史参考文本",
                "speaker_reference_language": "zh",
                "style_reference_audio_path": str(ref),
                "style_reference_text": "旧字段",
                "style_reference_language": "zh",
                "defaults": {"speed": 1.0},
                "name": "default",
            }
        ],
    }
    (models_root / "catalog.json").write_text(json.dumps(legacy_manifest), encoding="utf-8")

    catalog = ModelCatalogService(user_data_root=tmp_path)
    tree = catalog.list_tree()
    assert len(tree) == 1
    preset = tree[0].presets[0]
    assert preset.preset_revision == "legacy-preset-rev"
    assert preset.source == "builtin"
    assert preset.is_default is True
    assert preset.metadata_revision == 1
    assert preset.status == "ready"
    assert len(preset.speaker_reference_audio_sha256) == 64
    assert preset.speaker_audio_duration_ms == 450
    assert preset.speaker_audio_url == "/v1/models/legacy-m/presets/legacy-m%3Adefault/audio"

    model, resolved_preset = catalog.resolve(model_id="legacy-m")
    assert model.model_id == "legacy-m"
    assert resolved_preset.preset_id == "legacy-m:default"
