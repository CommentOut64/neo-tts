"""Shared G2PW resource paths, independent of the working directory."""
import os
from pathlib import Path


def pretrained_models_dir() -> Path:
    configured = os.environ.get("NEO_TTS_PRETRAINED_MODELS_ROOT", "").strip()
    if configured:
        base = Path(configured).expanduser()
        return base if base.name == "pretrained_models" else base / "pretrained_models"
    return Path(__file__).resolve().parents[3] / "pretrained_models"


def default_g2pw_model_dir() -> Path:
    return pretrained_models_dir() / "g2pw" / "G2PWModel"
