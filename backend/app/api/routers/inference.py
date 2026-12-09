from __future__ import annotations

from fastapi import APIRouter, Request

from backend.app.schemas.inference import (
    InferenceParamsCacheResponse,
    InferenceParamsCacheUpsertRequest,
)
from backend.app.services.inference_params_cache import InferenceParamsCacheStore


router = APIRouter(prefix="/v1/audio", tags=["inference"])


def _build_params_cache_store(request: Request) -> InferenceParamsCacheStore:
    existing = getattr(request.app.state, "inference_params_cache_store", None)
    if existing is not None:
        return existing
    settings = request.app.state.settings
    store = InferenceParamsCacheStore(
        project_root=settings.project_root,
        cache_file=settings.inference_params_cache_file,
    )
    request.app.state.inference_params_cache_store = store
    return store


@router.get(
    "/inference/params-cache",
    response_model=InferenceParamsCacheResponse,
    summary="读取推理参数缓存",
    description="返回当前保存的推理参数缓存，用于前端恢复上次使用的表单状态。",
)
def get_inference_params_cache(request: Request) -> InferenceParamsCacheResponse:
    store = _build_params_cache_store(request)
    cached = store.load()
    if cached is None:
        return InferenceParamsCacheResponse(payload={}, updated_at=None)
    payload, updated_at = cached
    return InferenceParamsCacheResponse(payload=payload, updated_at=updated_at)


@router.put(
    "/inference/params-cache",
    response_model=InferenceParamsCacheResponse,
    summary="写入推理参数缓存",
    description="覆盖保存当前推理参数缓存，供前端下次进入页面时恢复使用。",
)
def put_inference_params_cache(
    request: Request,
    body: InferenceParamsCacheUpsertRequest,
) -> InferenceParamsCacheResponse:
    store = _build_params_cache_store(request)
    updated_at = store.save(body.payload)
    return InferenceParamsCacheResponse(payload=body.payload, updated_at=updated_at)
