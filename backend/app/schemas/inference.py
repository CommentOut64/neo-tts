from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class InferenceParamsCacheUpsertRequest(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict, description="要写入缓存的推理参数字典。")


class InferenceParamsCacheResponse(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict, description="当前缓存中的推理参数。")
    updated_at: datetime | None = Field(default=None, description="缓存最后更新时间；若从未写入则为 null。")
