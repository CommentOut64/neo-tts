import importlib
import weakref
from types import SimpleNamespace

import pytest
import torch

from runtime.gsv import RuntimeConfig, RuntimeDiagnosticCollector, RuntimeFailure
from runtime.gsv.native import NativeInferenceBackend, _ensure_gpt_path


def _backend(root, device="cpu", bert_path=None):
    class Module:
        def to(self, **kwargs):
            return self

    return NativeInferenceBackend(
        t2s_model=Module(), vq_model=Module(),
        hps=SimpleNamespace(data=SimpleNamespace(sampling_rate=32000)),
        device=device, dtype=torch.float32, resources_root=str(root), bert_path=bert_path,
    )


def test_g2pw_uses_explicit_resources_and_releases_session_on_device_change(tmp_path, monkeypatch):
    _ensure_gpt_path()
    g2pw = importlib.import_module("text.g2pw")
    calls = []
    closed = []

    class Converter:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(g2pw, "G2PWPinyin", Converter)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    resources = tmp_path / "resources"
    bert = tmp_path / "custom-tokenizer"
    backend = _backend(resources, bert_path=str(bert))
    first = weakref.ref(backend._get_g2pw())
    assert backend._get_g2pw() is first()
    assert len(calls) == 1
    assert calls[0]["model_dir"] == str(resources / "pretrained_models" / "g2pw" / "G2PWModel")
    assert calls[0]["model_source"] == str(bert)
    assert calls[0]["local_files_only"] is True
    assert calls[0]["device"] == "cpu"
    assert calls[0]["dtype"] == "float32"

    backend.move_to("cuda", torch.float16)
    assert first() is None
    assert len(closed) == 1
    second = weakref.ref(backend._get_g2pw())
    assert calls[1]["device"] == "cuda"
    assert calls[1]["dtype"] == "float32"
    backend.close()
    assert second() is None
    assert len(closed) == 2


def test_missing_g2pw_resource_fails_without_downloading_or_pypinyin(tmp_path, monkeypatch):
    _ensure_gpt_path()
    onnx_api = importlib.import_module("text.g2pw.onnx_api")

    def unexpected_download(*args, **kwargs):
        raise AssertionError("Runtime must never download missing language resources")

    monkeypatch.setattr(onnx_api, "download_and_decompress", unexpected_download)
    monkeypatch.chdir(tmp_path)
    backend = _backend(tmp_path)
    observer = RuntimeDiagnosticCollector()
    with pytest.raises(RuntimeFailure) as failure:
        backend._get_g2pw(observer=observer)
    assert failure.value.info.error_code == "LANGUAGE_RESOURCE_MISSING"
    assert failure.value.info.checkpoint == "resources.g2pw"
    assert observer.last_error() == failure.value.info
    assert isinstance(failure.value.__cause__, FileNotFoundError)
    assert backend._g2pw is None
    assert not (tmp_path / "GPT_SoVITS").exists()


@pytest.fixture
def g2pw_resources(tmp_path):
    root = tmp_path / "g2pw"
    root.mkdir()
    files = {
        "g2pW.onnx": "fixture",
        "config.py": "use_char_phoneme = False\n",
        "POLYPHONIC_CHARS.txt": "重\tㄓㄨㄥ4\n",
        "MONOPHONIC_CHARS.txt": "中\tㄓㄨㄥ1\n",
        "bopomofo_to_pinyin_wo_tune_dict.json": "{}",
        "char_bopomofo_dict.json": "{}",
    }
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    return root


@pytest.mark.parametrize("actual_providers", [["CPUExecutionProvider"], ["CUDAExecutionProvider", "CPUExecutionProvider"]])
def test_cpu_onnx_session_is_local_and_cannot_silently_activate_cuda(g2pw_resources, monkeypatch, actual_providers):
    _ensure_gpt_path()
    onnx_api = importlib.import_module("text.g2pw.onnx_api")
    sessions = []
    tokenizer_calls = []

    class Session:
        def __init__(self, model, **kwargs):
            sessions.append((model, kwargs))
            self.fallback_disabled = False

        def get_providers(self):
            return actual_providers

        def disable_fallback(self):
            self.fallback_disabled = True

    def unexpected_download(*args, **kwargs):
        raise AssertionError("Local CPU setup must not download or preload CUDA DLLs")

    def tokenizer(path, **kwargs):
        tokenizer_calls.append((path, kwargs))
        return object()

    monkeypatch.setattr(onnx_api, "download_and_decompress", unexpected_download)
    monkeypatch.setattr(onnx_api.onnxruntime, "preload_dlls", unexpected_download)
    monkeypatch.setattr(onnx_api.onnxruntime, "get_available_providers", lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setattr(onnx_api.onnxruntime, "InferenceSession", Session)
    monkeypatch.setattr(onnx_api.AutoTokenizer, "from_pretrained", tokenizer)
    kwargs = {
        "model_dir": str(g2pw_resources), "model_source": str(g2pw_resources),
        "providers": ["CPUExecutionProvider"], "local_files_only": True,
    }
    if actual_providers != ["CPUExecutionProvider"]:
        with pytest.raises(RuntimeError, match="did not activate"):
            onnx_api.G2PWOnnxConverter(**kwargs)
        assert not tokenizer_calls
    else:
        converter = onnx_api.G2PWOnnxConverter(**kwargs)
        assert converter.session_g2pW.fallback_disabled
        assert tokenizer_calls == [(str(g2pw_resources), {"local_files_only": True})]
    assert sessions[0][0] == str(g2pw_resources / "g2pW.onnx")
    assert sessions[0][1]["providers"] == ["CPUExecutionProvider"]


def test_unknown_g2p_provider_is_not_silently_ignored(tmp_path):
    with pytest.raises(ValueError, match="official G2P"):
        RuntimeConfig(str(tmp_path), g2p_provider="pypinyin")


def test_g2pw_default_resource_path_uses_pretrained_root_not_cwd(tmp_path, monkeypatch):
    from GPT_SoVITS.text.g2pw.paths import default_g2pw_model_dir

    custom_root = tmp_path / "安装 路径" / "pretrained_models"
    monkeypatch.setenv("NEO_TTS_PRETRAINED_MODELS_ROOT", str(custom_root))
    monkeypatch.chdir(tmp_path)
    assert default_g2pw_model_dir() == custom_root / "g2pw" / "G2PWModel"


def test_g2pw_shared_frontend_pool_reuses_and_closes_on_last_release(tmp_path):
    from runtime.gsv.frontend_pool import SharedFrontendPool

    g2pw_dir = tmp_path / "pretrained_models" / "g2pw" / "G2PWModel"
    bert_dir = tmp_path / "bert"
    g2pw_dir.mkdir(parents=True)
    bert_dir.mkdir()
    (g2pw_dir / "g2pW.safetensors").write_bytes(b"weights")
    (bert_dir / "tokenizer.json").write_bytes(b"{}")

    pool = SharedFrontendPool()
    created = []
    closed = []

    class FakeG2PW:
        def close(self):
            closed.append(self)

    def factory():
        inst = FakeG2PW()
        created.append(inst)
        return inst

    key1, inst1 = pool.acquire_g2pw(g2pw_dir=g2pw_dir, bert_path=bert_dir, device="cpu", dtype="float32", factory=factory)
    key2, inst2 = pool.acquire_g2pw(g2pw_dir=g2pw_dir, bert_path=bert_dir, device="cpu", dtype="float32", factory=factory)
    assert key1 == key2
    assert inst1 is inst2
    assert len(created) == 1

    pool.release_g2pw(key1)
    assert len(closed) == 0
    pool.release_g2pw(key2)
    assert len(closed) == 1


def test_non_chinese_text_never_loads_g2pw():
    from runtime.gsv.text import run_text_frontend

    _ensure_gpt_path()
    called = {"count": 0}

    def fail_if_called():
        called["count"] += 1
        raise AssertionError("G2PW must not be loaded for non-Chinese text")

    out_en = run_text_frontend(
        "Hello world.", "en", version="v2", tokenizer=None, bert_model=None,
        device="cpu", dtype=torch.float32, g2pw_factory=fail_if_called,
    )
    assert len(out_en.phones) > 0
    assert called["count"] == 0


def test_g2pw_torch_real_weights_chunk_32_equivalence():
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    model_dir = repo_root / "pretrained_models" / "g2pw" / "G2PWModel"
    bert_dir = repo_root / "pretrained_models" / "chinese-roberta-wwm-ext-large"
    if not (model_dir / "g2pW.safetensors").is_file() or not bert_dir.is_dir():
        pytest.skip("Real G2PW safetensors or BERT directory not present")

    _ensure_gpt_path()
    from GPT_SoVITS.text.g2pw.dataset import prepare_g2pw_input
    from GPT_SoVITS.text.g2pw.torch_model import G2PWTorchConverter

    conv = G2PWTorchConverter(
        model_dir=str(model_dir),
        style="pinyin",
        model_source=str(bert_dir),
        enable_non_tradional_chinese=True,
        device="cpu",
        batch_chunk_size=32,
        local_files_only=True,
    )
    try:
        long_sent = "银行行长重新称重音乐成长朝气差错觉得秘密倒下商量曾经干劲赶紧看病降落奇数畜牧折腾难解散步藏书提供宿舍倔强弹琴传记鲜花负责背诵教书奔跑盛满种子"
        t_long = conv.cc.convert(long_sent)
        texts, qids, _, _ = conv._prepare_data([t_long])
        assert len(texts) > 32
        inp = prepare_g2pw_input(
            tokenizer=conv.tokenizer,
            labels=conv.labels,
            char2phonemes=conv.char2phonemes,
            chars=conv.chars,
            texts=texts,
            query_ids=qids,
            use_mask=conv.config.use_mask,
            window_size=None,
        )
        conv.batch_chunk_size = 32
        probs_32 = conv.predict_probs(inp)
        conv.batch_chunk_size = 512
        probs_full = conv.predict_probs(inp)
        assert float((probs_32 - probs_full).abs().max().item()) < 1e-5
    finally:
        conv.close()
