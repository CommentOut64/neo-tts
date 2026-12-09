from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ModelHandle:
    cache_key: str
    gpt_path: str
    sovits_path: str
    engine: Any
    gpt_fingerprint: str = ""
    sovits_fingerprint: str = ""
    active_count: int = 0
    last_used_at: float = 0.0
    resident_device: str = "cuda"
    pinned: bool = False
    target_device: str = "auto"
    target_dtype: str = "float32"
    state: str = "hot"


@dataclass(frozen=True)
class ModelCacheIdentity:
    gpt_path: str
    sovits_path: str
    gpt_fingerprint: str = ""
    sovits_fingerprint: str = ""
    target_device: str = "auto"
    dtype: str = "float32"

    @property
    def cache_key(self) -> str:
        return "|".join(
            [
                self.gpt_fingerprint,
                self.sovits_fingerprint,
                self.target_device,
                self.dtype,
            ]
        )


class InferenceCancelledError(RuntimeError):
    """推理被外部强制中断时抛出的领域异常。"""
