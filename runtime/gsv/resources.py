"""Resource preparation is independent of text processing and voice checkpoints."""

from __future__ import annotations

import os
from pathlib import Path

from .errors import RuntimePhase, runtime_checkpoint
from .language import resolve_pretrained_models_dir


def acquire_frontends(config, device, dtype):
    with runtime_checkpoint(
        None, RuntimePhase.RESOURCE, "resources.prepare", "RESOURCE_INVALID"
    ):
        return _acquire_frontends(config, device, dtype)


def _acquire_frontends(config, device, dtype):
    from .native import _ensure_gpt_path

    _ensure_gpt_path()
    pool_key = None
    import torch
    from transformers import AutoModelForMaskedLM, AutoTokenizer

    from GPT_SoVITS.feature_extractor import cnhubert
    from GPT_SoVITS.sv import SV

    pretrained_dir = resolve_pretrained_models_dir(config.resources_root)
    hubert_path = (
        Path(config.cnhubert_path)
        if config.cnhubert_path
        else pretrained_dir / "chinese-hubert-base"
    )
    bert_path = (
        Path(config.bert_path)
        if config.bert_path
        else pretrained_dir / "chinese-roberta-wwm-ext-large"
    )
    sv_override = os.environ.get("SV_MODEL_PATH", "").strip()
    sv_path = (
        Path(sv_override)
        if sv_override
        else pretrained_dir / "sv" / "pretrained_eres2netv2w24s4ep4.ckpt"
    )
    for path in (hubert_path, bert_path, sv_path):
        if not path.exists():
            raise FileNotFoundError(str(path))

    def build_frontends():
        with runtime_checkpoint(
            None, RuntimePhase.RESOURCE, "resources.cnhubert", "RESOURCE_INVALID"
        ):
            ssl_model = cnhubert.CNHubert(base_path=str(hubert_path)).to(device).eval()
        with runtime_checkpoint(
            None, RuntimePhase.RESOURCE, "resources.bert", "RESOURCE_INVALID"
        ):
            tokenizer = AutoTokenizer.from_pretrained(
                str(bert_path), local_files_only=True
            )
            bert_model = (
                AutoModelForMaskedLM.from_pretrained(
                    str(bert_path), local_files_only=True
                )
                .to(device)
                .eval()
            )
        with runtime_checkpoint(
            None, RuntimePhase.RESOURCE, "resources.sv", "RESOURCE_INVALID"
        ):
            sv_model = SV(device, dtype == torch.float16, model_path=str(sv_path))
        return {
            "ssl_model": ssl_model,
            "tokenizer": tokenizer,
            "bert_model": bert_model,
            "sv_model": sv_model,
        }

    if config.frontend_pool is None:
        resources = build_frontends()
        from .frontend_pool import content_revision

        revisions = (
            content_revision(hubert_path),
            content_revision(bert_path),
            content_revision(sv_path),
        )
    else:
        pool_key, resources = config.frontend_pool.acquire(
            cnhubert_path=hubert_path,
            bert_path=bert_path,
            sv_path=sv_path,
            device=device,
            dtype=str(dtype),
            factory=build_frontends,
        )
        revisions = pool_key[:3]
    return pool_key, resources, revisions
