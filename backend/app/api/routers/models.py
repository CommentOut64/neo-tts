from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from backend.app.core.path_resolution import resolve_runtime_path
from backend.app.repositories.voice_repository import VoiceRepository
from backend.app.schemas.model_catalog import ExternalModelImportRequest, PresetCreateRequest, PresetPatchRequest
from backend.app.services.audio_delivery_service import AudioDeliveryService
from backend.app.services.model_catalog import (
    CatalogError,
    CatalogNotFoundError,
    ModelCatalogService,
    _sha256,
)

router = APIRouter(prefix="/v1", tags=["model-catalog"])

_AUDIO_MEDIA_TYPES = {
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
}


def _service(request: Request) -> ModelCatalogService:
    existing = getattr(request.app.state, "model_catalog", None)
    if existing is not None:
        return existing
    settings = request.app.state.settings
    try:
        legacy = VoiceRepository(config_path=settings.voices_config_path, settings=settings).list_voices()
    except Exception:
        legacy = []
    catalog = ModelCatalogService(
        user_data_root=settings.user_data_root,
        builtin_voices=legacy,
        resolve_path=lambda value: resolve_runtime_path(
            value,
            project_root=settings.project_root,
            user_data_root=settings.user_data_root,
            resources_root=settings.resources_root,
            managed_voices_dir=settings.managed_voices_dir,
        ),
        max_preset_audio_bytes=getattr(settings, "max_preset_audio_bytes", 20 * 1024 * 1024),
    )
    request.app.state.model_catalog = catalog
    return catalog


def _catalog_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, CatalogNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"detail": str(exc), "error": {"code": exc.code, "message": str(exc)}},
        )
    if isinstance(exc, CatalogError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), "error": {"code": exc.code, "message": str(exc)}},
        )
    if isinstance(exc, ValidationError):
        return JSONResponse(
            status_code=422,
            content={"detail": exc.errors(), "error": {"code": "PRESET_INVALID_TRIPLET", "message": str(exc)}},
        )
    if isinstance(exc, LookupError):
        return JSONResponse(
            status_code=404,
            content={"detail": str(exc), "error": {"code": "NOT_FOUND", "message": str(exc)}},
        )
    if isinstance(exc, FileNotFoundError):
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "error": {"code": "PRESET_AUDIO_INVALID", "message": str(exc)}},
        )
    if isinstance(exc, json.JSONDecodeError):
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "error": {"code": "INVALID_JSON", "message": str(exc)}},
        )
    if isinstance(exc, ValueError):
        return JSONResponse(
            status_code=400,
            content={"detail": str(exc), "error": {"code": "INVALID_REQUEST", "message": str(exc)}},
        )
    raise exc


def _parse_bool_form(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    normalized = str(raw).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean form value: {raw!r}")


def _parse_defaults_form(raw: Any) -> dict[str, float | int]:
    if raw is None or str(raw).strip() == "":
        return {}
    parsed = json.loads(str(raw))
    if not isinstance(parsed, dict):
        raise ValueError("defaults_json must be a JSON object.")
    return parsed


@router.get("/model-catalog/tree")
def model_catalog_tree(request: Request):
    catalog = _service(request)
    settings = request.app.state.settings
    try:
        voices = VoiceRepository(config_path=settings.voices_config_path, settings=settings).list_voices()
    except Exception:
        voices = []
    catalog.sync_legacy_voices(voices)
    return catalog.list_tree()


@router.get("/models/{model_id}")
def get_model(model_id: str, request: Request):
    try:
        return _service(request).get_model(model_id)
    except Exception as exc:
        return _catalog_error_response(exc)


@router.post("/models/import", status_code=status.HTTP_201_CREATED)
def import_external_model(body: ExternalModelImportRequest, request: Request):
    try:
        return _service(request).import_external(body)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/models/import-managed", status_code=status.HTTP_201_CREATED)
async def import_managed_model(
    request: Request,
    model_id: str = Form(...),
    gpt_file: UploadFile = File(...),
    sovits_file: UploadFile = File(...),
):
    try:
        return _service(request).import_managed(
            model_id=model_id,
            gpt_name=gpt_file.filename or "",
            gpt_bytes=await gpt_file.read(),
            sovits_name=sovits_file.filename or "",
            sovits_bytes=await sovits_file.read(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/models/{model_id}")
def delete_model(model_id: str, request: Request):
    try:
        cache = getattr(request.app.state, "model_cache", None)
        pending = _service(request).delete_model(
            model_id,
            retire=getattr(cache, "retire_revision", None),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "retiring" if pending else "deleted", "model_id": model_id}


@router.patch("/models/{model_id}")
def relocate_external_model(model_id: str, body: ExternalModelImportRequest, request: Request):
    if body.model_id != model_id:
        raise HTTPException(status_code=400, detail="model_id must match the route parameter.")
    return import_external_model(body, request)


@router.get("/models/{model_id}/presets")
def list_presets(model_id: str, request: Request):
    try:
        return _service(request).list_presets(model_id)
    except Exception as exc:
        return _catalog_error_response(exc)


@router.get("/models/{model_id}/presets/{preset_id}")
def get_preset(model_id: str, preset_id: str, request: Request):
    try:
        return _service(request).get_preset(model_id, preset_id)
    except Exception as exc:
        return _catalog_error_response(exc)


@router.get("/models/{model_id}/presets/{preset_id}/audio")
def stream_preset_audio(model_id: str, preset_id: str, request: Request):
    catalog = _service(request)
    try:
        preset = catalog.get_preset(model_id, preset_id)
    except Exception as exc:
        return _catalog_error_response(exc)

    raw_path = Path(preset.speaker_reference_audio_path) if preset.speaker_reference_audio_path else None
    audio_path = (
        raw_path if (raw_path is not None and raw_path.is_absolute())
        else (catalog._resolve_path(preset.speaker_reference_audio_path) if preset.speaker_reference_audio_path else None)
    )
    if audio_path is None or not audio_path.is_file():
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"Reference audio for preset '{preset_id}' is missing.",
                "error": {"code": "PRESET_AUDIO_MISSING", "message": f"Reference audio for preset '{preset_id}' is missing."},
            },
        )
    digest = preset.speaker_reference_audio_sha256 or _sha256(audio_path)
    etag = f'"{digest}"'
    if_none_match = request.headers.get("if-none-match", "").strip()
    if if_none_match and if_none_match in {etag, digest}:
        return Response(status_code=304, headers={"ETag": etag})

    media_type = _AUDIO_MEDIA_TYPES.get(audio_path.suffix.lower(), "application/octet-stream")
    return AudioDeliveryService().build_streaming_response(
        request=request,
        asset_path=audio_path,
        content_type=media_type,
        etag=etag,
    )


@router.post("/models/{model_id}/presets", status_code=status.HTTP_201_CREATED)
async def create_preset(model_id: str, request: Request):
    catalog = _service(request)
    content_type = request.headers.get("content-type", "").lower()
    try:
        if "multipart/form-data" in content_type:
            form = await request.form()
            audio_file = form.get("audio_file")
            raw_audio_path = form.get("speaker_reference_audio_path")
            name = str(form.get("name") or "default")
            ref_text = str(form.get("speaker_reference_text") or "")
            ref_lang = str(form.get("speaker_reference_language") or "")
            emotion_label = form.get("emotion_label")
            preset_id = form.get("preset_id")
            defaults = _parse_defaults_form(form.get("defaults_json"))
            is_default = bool(_parse_bool_form(form.get("is_default")) or False)

            if hasattr(audio_file, "read"):
                audio_bytes = await audio_file.read()
                return catalog.create_managed_preset(
                    model_id,
                    audio_filename=getattr(audio_file, "filename", None) or "",
                    audio_bytes=audio_bytes,
                    speaker_reference_text=ref_text,
                    speaker_reference_language=ref_lang,
                    name=name,
                    emotion_label=str(emotion_label) if emotion_label is not None else None,
                    defaults=defaults,
                    is_default=is_default,
                    preset_id=str(preset_id) if preset_id is not None else None,
                )
            if raw_audio_path is not None:
                body = PresetCreateRequest(
                    preset_id=str(preset_id) if preset_id is not None else None,
                    speaker_reference_audio_path=str(raw_audio_path),
                    speaker_reference_text=ref_text,
                    speaker_reference_language=ref_lang,
                    defaults=defaults,
                    name=name,
                    emotion_label=str(emotion_label) if emotion_label is not None else None,
                    is_default=is_default,
                )
                return catalog.create_preset(model_id, body, copy_to_managed=True)
            raise ValueError("audio_file or speaker_reference_audio_path is required.")

        raw_json = await request.json()
        body = PresetCreateRequest.model_validate(raw_json)
        return catalog.create_preset(model_id, body, copy_to_managed=True)
    except Exception as exc:
        return _catalog_error_response(exc)


@router.delete("/models/{model_id}/presets/{preset_id}")
def delete_preset(model_id: str, preset_id: str, request: Request):
    try:
        _service(request).delete_preset(model_id, preset_id)
    except Exception as exc:
        return _catalog_error_response(exc)
    return {"status": "deleted", "preset_id": preset_id}


@router.patch("/models/{model_id}/presets/{preset_id}")
async def update_preset(model_id: str, preset_id: str, request: Request):
    catalog = _service(request)
    content_type = request.headers.get("content-type", "").lower()
    try:
        if "multipart/form-data" in content_type:
            form = await request.form()
            audio_file = form.get("audio_file")
            audio_bytes: bytes | None = None
            audio_filename: str | None = None
            if hasattr(audio_file, "read"):
                audio_bytes = await audio_file.read()
                audio_filename = getattr(audio_file, "filename", None) or "speaker.wav"

            allowed_form_keys = {
                "audio_file",
                "speaker_reference_audio_path",
                "speaker_reference_text",
                "speaker_reference_language",
                "name",
                "emotion_label",
                "defaults_json",
                "is_default",
            }
            unknown_keys = [k for k in form.keys() if k not in allowed_form_keys]
            if unknown_keys:
                raise CatalogError(
                    "PRESET_INVALID_TRIPLET",
                    f"Unsupported preset patch fields: {', '.join(sorted(unknown_keys))}",
                    status_code=422,
                )

            patch_payload: dict[str, Any] = {}
            for key in ("speaker_reference_audio_path", "speaker_reference_text", "speaker_reference_language", "name", "emotion_label"):
                if key in form:
                    patch_payload[key] = str(form.get(key))
            if "defaults_json" in form:
                patch_payload["defaults"] = _parse_defaults_form(form.get("defaults_json"))
            if "is_default" in form:
                patch_payload["is_default"] = _parse_bool_form(form.get("is_default"))

            body = PresetPatchRequest.model_validate(patch_payload)
            return catalog.update_preset(
                model_id,
                preset_id,
                body,
                audio_filename=audio_filename,
                audio_bytes=audio_bytes,
                copy_path_to_managed=bool(body.speaker_reference_audio_path),
            )

        raw_json = await request.json()
        body = PresetPatchRequest.model_validate(raw_json)
        return catalog.update_preset(
            model_id,
            preset_id,
            body,
            copy_path_to_managed=bool(body.speaker_reference_audio_path),
        )
    except Exception as exc:
        return _catalog_error_response(exc)


@router.post("/models/{model_id}/presets/{preset_id}/prewarm")
def prewarm_preset(model_id: str, preset_id: str, request: Request):
    catalog = _service(request)
    try:
        model, preset = catalog.resolve(model_id=model_id, preset_id=preset_id)
    except Exception as exc:
        return _catalog_error_response(exc)

    cache = getattr(request.app.state, "model_cache", None)
    status_value = "skipped"
    if cache is not None and hasattr(cache, "prepare_reference"):
        try:
            cache.prepare_reference(
                model_revision=model.model_revision,
                audio_path=preset.speaker_reference_audio_path,
                audio_sha256=preset.speaker_reference_audio_sha256,
                reference_text=preset.speaker_reference_text,
                reference_language=preset.speaker_reference_language,
            )
            status_value = "prewarmed"
        except Exception:
            status_value = "skipped"
    return {
        "status": status_value,
        "model_id": model.model_id,
        "preset_id": preset.preset_id,
        "preset_revision": preset.preset_revision,
    }
