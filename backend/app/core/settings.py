from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path


@dataclass(frozen=True)
class AppSettings:
    project_root: Path
    voices_config_path: Path
    app_version: str = "0.0.1"
    display_version: str = "0.0.1"
    owner_control_origin: str | None = None
    owner_control_token: str | None = None
    owner_session_id: str | None = None
    distribution_kind: str = "development"
    resources_root: Path | None = None
    app_core_root: Path | None = None
    runtime_root: Path | None = None
    models_root: Path | None = None
    pretrained_models_root: Path | None = None
    user_data_root: Path | None = None
    projects_dir: Path | None = None
    logs_dir: Path | None = None
    builtin_voices_config_path: Path | None = None
    user_models_dir: Path | None = None
    managed_voices_dir: Path = Path("storage/managed_voices")
    synthesis_results_dir: Path = Path("storage/synthesis_results")
    inference_params_cache_file: Path = Path("storage/inference/params_cache.json")
    edit_session_db_file: Path = Path("storage/edit_session/session.db")
    edit_session_assets_dir: Path = Path("storage/edit_session/assets")
    edit_session_exports_dir: Path = Path("storage/edit_session/exports")
    edit_session_staging_ttl_seconds: int = 3600
    cnhubert_base_path: Path = Path("pretrained_models/chinese-hubert-base")
    bert_path: Path = Path("pretrained_models/chinese-roberta-wwm-ext-large")
    preload_on_start: bool = False
    preload_voice_ids: tuple[str, ...] = ()
    gpu_offload_enabled: bool = True
    gpu_min_free_mb: int = 2048
    gpu_reserve_mb_for_load: int = 4096
    max_preset_audio_bytes: int = 20 * 1024 * 1024
    inference_device: str = "auto"
    inference_dtype: str = "auto"
    allow_tf32: bool = False

    def __post_init__(self) -> None:
        if self.inference_device not in {"auto", "cpu", "cuda"}:
            raise ValueError("inference_device must be auto, cpu, or cuda")
        if self.inference_dtype not in {"auto", "float32", "float16", "bfloat16"}:
            raise ValueError("inference_dtype must be auto, float32, float16, or bfloat16")
        resolved_project_root = self.project_root.resolve()
        distribution_kind = _normalize_distribution_kind(self.distribution_kind)
        app_core_root = (
            self.app_core_root.resolve()
            if self.app_core_root is not None
            else (
                self.resources_root.resolve()
                if self.resources_root is not None
                else resolved_project_root
            )
        )
        resources_root = app_core_root
        runtime_root = (
            self.runtime_root.resolve()
            if self.runtime_root is not None
            else app_core_root
        )
        models_root = (
            self.models_root.resolve()
            if self.models_root is not None
            else app_core_root
        )
        pretrained_models_root = (
            self.pretrained_models_root.resolve()
            if self.pretrained_models_root is not None
            else app_core_root
        )
        user_data_root = (
            self.user_data_root.resolve()
            if self.user_data_root is not None
            else (resolved_project_root / "storage").resolve()
        )
        default_logs_dir = (
            (resolved_project_root / "logs").resolve()
            if distribution_kind == "development"
            else (user_data_root / "logs").resolve()
        )
        logs_dir = self.logs_dir.resolve() if self.logs_dir is not None else default_logs_dir
        builtin_voices_config_path = (
            self.builtin_voices_config_path.resolve()
            if self.builtin_voices_config_path is not None
            else self.voices_config_path.resolve()
        )
        user_models_dir = (
            self.user_models_dir.resolve()
            if self.user_models_dir is not None
            else (user_data_root / "models").resolve()
        )

        object.__setattr__(self, "project_root", resolved_project_root)
        object.__setattr__(self, "distribution_kind", distribution_kind)
        object.__setattr__(self, "app_version", _normalize_app_version(self.app_version, project_root=resolved_project_root))
        object.__setattr__(self, "display_version", _normalize_display_version(self.display_version, self.app_version))
        object.__setattr__(self, "app_core_root", app_core_root)
        object.__setattr__(self, "runtime_root", runtime_root)
        object.__setattr__(self, "models_root", models_root)
        object.__setattr__(self, "pretrained_models_root", pretrained_models_root)
        object.__setattr__(self, "resources_root", resources_root)
        projects_dir = (
            self.projects_dir.resolve()
            if self.projects_dir is not None
            else (user_data_root / "projects").resolve()
        )
        object.__setattr__(self, "user_data_root", user_data_root)
        object.__setattr__(self, "projects_dir", projects_dir)
        object.__setattr__(self, "logs_dir", logs_dir)
        object.__setattr__(self, "builtin_voices_config_path", builtin_voices_config_path)
        object.__setattr__(self, "user_models_dir", user_models_dir)
        object.__setattr__(self, "voices_config_path", _resolve_path(self.voices_config_path, base=resolved_project_root))
        object.__setattr__(self, "managed_voices_dir", _resolve_path(self.managed_voices_dir, base=resolved_project_root))
        object.__setattr__(
            self,
            "synthesis_results_dir",
            _resolve_path(self.synthesis_results_dir, base=resolved_project_root),
        )
        object.__setattr__(
            self,
            "inference_params_cache_file",
            _resolve_path(self.inference_params_cache_file, base=resolved_project_root),
        )
        object.__setattr__(self, "edit_session_db_file", _resolve_path(self.edit_session_db_file, base=resolved_project_root))
        object.__setattr__(
            self,
            "edit_session_assets_dir",
            _resolve_path(self.edit_session_assets_dir, base=resolved_project_root),
        )
        object.__setattr__(
            self,
            "edit_session_exports_dir",
            _resolve_path(self.edit_session_exports_dir, base=resolved_project_root),
        )
        object.__setattr__(self, "cnhubert_base_path", _resolve_path(self.cnhubert_base_path, base=resources_root))
        object.__setattr__(self, "bert_path", _resolve_path(self.bert_path, base=resources_root))


def _parse_bool_env(raw_value: str | None, *, default: bool) -> bool:
    if raw_value is None:
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_csv_env(raw_value: str | None, *, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw_value is None:
        return default
    values = [item.strip() for item in raw_value.split(",")]
    return tuple(item for item in values if item)


def _read_persisted_runtime_preferences(user_data_root: Path) -> dict:
    """Read restart-scoped runtime preferences saved from the settings center."""
    path = Path(user_data_root) / "app_preferences.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    runtime = payload.get("runtime") if isinstance(payload, dict) else None
    return runtime if isinstance(runtime, dict) else {}


def _preference_or_env(
    *,
    persisted: dict,
    key: str,
    env_name: str,
    default: object,
    cast: object,
) -> object:
    raw_env = os.environ.get(env_name)
    if raw_env is not None:
        return cast(raw_env)
    if key in persisted:
        try:
            return cast(persisted[key])
        except (TypeError, ValueError):
            return default
    return default


def _normalize_distribution_kind(raw_value: str | None) -> str:
    normalized = (raw_value or "development").strip().lower()
    if normalized in {"development", "installed", "portable"}:
        return normalized
    raise ValueError(f"Unsupported NEO_TTS_DISTRIBUTION_KIND '{raw_value}'.")


def _resolve_path(raw_value: Path | None, *, base: Path) -> Path:
    candidate = raw_value if raw_value is not None else Path(".")
    if candidate.is_absolute():
        return candidate.resolve()
    return (base / candidate).resolve()


def _resolve_from_env(raw_value: str | None, *, default: Path) -> Path:
    if raw_value:
        return Path(raw_value).resolve()
    return default.resolve()


def _read_desktop_package_version(project_root: Path) -> str | None:
    package_json_path = project_root / "desktop" / "package.json"
    if not package_json_path.is_file():
        return None
    try:
        payload = json.loads(package_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw_version = payload.get("version")
    if isinstance(raw_version, str) and raw_version.strip():
        return raw_version.strip()
    return None


def _normalize_app_version(raw_value: str | None, *, project_root: Path) -> str:
    normalized = (raw_value or "").strip()
    if normalized:
        return normalized
    discovered = _read_desktop_package_version(project_root)
    if discovered:
        return discovered
    return "0.0.1"


def _normalize_display_version(raw_value: str | None, app_version: str) -> str:
    normalized = (raw_value or "").strip().replace("v", "", 1) if raw_value else ""
    if normalized:
        return normalized
    base_version = app_version.strip().removeprefix("v").split("-", 1)[0].strip()
    return base_version or "0.0.1"


def get_settings() -> AppSettings:
    default_project_root = Path(__file__).resolve().parents[3]
    distribution_kind = _normalize_distribution_kind(os.environ.get("NEO_TTS_DISTRIBUTION_KIND"))
    project_root_env = os.environ.get("NEO_TTS_PROJECT_ROOT")
    resources_root_env = os.environ.get("NEO_TTS_RESOURCES_ROOT")
    app_core_root_env = os.environ.get("NEO_TTS_APP_CORE_ROOT")
    runtime_root_env = os.environ.get("NEO_TTS_RUNTIME_ROOT")
    models_root_env = os.environ.get("NEO_TTS_MODELS_ROOT")
    pretrained_models_root_env = os.environ.get("NEO_TTS_PRETRAINED_MODELS_ROOT")
    user_data_root_env = os.environ.get("NEO_TTS_USER_DATA_ROOT")
    projects_dir_env = os.environ.get("NEO_TTS_PROJECTS_DIR")
    exports_root_env = os.environ.get("NEO_TTS_EXPORTS_ROOT")
    logs_root_env = os.environ.get("NEO_TTS_LOGS_ROOT")
    voices_config_env = os.environ.get("GPT_SOVITS_VOICES_CONFIG")
    managed_voices_dir_env = os.environ.get("GPT_SOVITS_MANAGED_VOICES_DIR")
    synthesis_results_dir_env = os.environ.get("GPT_SOVITS_SYNTHESIS_RESULTS_DIR")
    inference_params_cache_file_env = os.environ.get("GPT_SOVITS_INFERENCE_PARAMS_CACHE_FILE")
    edit_session_db_file_env = os.environ.get("GPT_SOVITS_EDIT_SESSION_DB_FILE")
    edit_session_assets_dir_env = os.environ.get("GPT_SOVITS_EDIT_SESSION_ASSETS_DIR")
    edit_session_exports_dir_env = os.environ.get("GPT_SOVITS_EDIT_SESSION_EXPORTS_DIR")
    edit_session_staging_ttl_env = os.environ.get("GPT_SOVITS_EDIT_SESSION_STAGING_TTL_SECONDS")
    cnhubert_path_env = os.environ.get("CNHUBERT_PATH") or os.environ.get("GPT_SOVITS_CNHUBERT_PATH")
    bert_path_env = os.environ.get("BERT_PATH") or os.environ.get("GPT_SOVITS_BERT_PATH")
    preload_on_start_env = os.environ.get("GPT_SOVITS_PRELOAD_ON_START")
    preload_voices_env = os.environ.get("GPT_SOVITS_PRELOAD_VOICES")
    gpu_offload_enabled_env = os.environ.get("GPT_SOVITS_GPU_OFFLOAD_ENABLED")
    gpu_min_free_mb_env = os.environ.get("GPT_SOVITS_GPU_MIN_FREE_MB")
    gpu_reserve_mb_for_load_env = os.environ.get("GPT_SOVITS_GPU_RESERVE_MB_FOR_LOAD")
    app_version_env = os.environ.get("NEO_TTS_APP_VERSION")
    display_version_env = os.environ.get("NEO_TTS_DISPLAY_VERSION")
    owner_control_origin = os.environ.get("NEO_TTS_OWNER_CONTROL_ORIGIN")
    owner_control_token = os.environ.get("NEO_TTS_OWNER_CONTROL_TOKEN")
    owner_session_id = os.environ.get("NEO_TTS_OWNER_SESSION_ID")
    project_root = _resolve_from_env(project_root_env, default=default_project_root)
    app_version = _normalize_app_version(app_version_env, project_root=project_root)
    display_version = _normalize_display_version(display_version_env, app_version)

    if distribution_kind == "development":
        app_core_root = _resolve_from_env(app_core_root_env or resources_root_env, default=project_root)
        resources_root = app_core_root
        runtime_root = _resolve_from_env(runtime_root_env, default=project_root)
        models_root = _resolve_from_env(models_root_env, default=project_root)
        pretrained_models_root = _resolve_from_env(pretrained_models_root_env, default=project_root)
        user_data_root = _resolve_from_env(user_data_root_env, default=project_root / "storage")
        logs_dir = _resolve_from_env(logs_root_env, default=project_root / "logs")
        builtin_voices_config_path = app_core_root / "config" / "voices.json"
        voices_config_path = Path(voices_config_env) if voices_config_env else project_root / "config" / "voices.json"
        managed_voices_dir = Path(managed_voices_dir_env) if managed_voices_dir_env else project_root / "storage" / "managed_voices"
        synthesis_results_dir = (
            Path(synthesis_results_dir_env) if synthesis_results_dir_env else project_root / "storage" / "synthesis_results"
        )
        inference_params_cache_file = (
            Path(inference_params_cache_file_env)
            if inference_params_cache_file_env
            else project_root / "storage" / "inference" / "params_cache.json"
        )
        edit_session_db_file = (
            Path(edit_session_db_file_env)
            if edit_session_db_file_env
            else project_root / "storage" / "edit_session" / "session.db"
        )
        edit_session_assets_dir = (
            Path(edit_session_assets_dir_env)
            if edit_session_assets_dir_env
            else project_root / "storage" / "edit_session" / "assets"
        )
        exports_root = _resolve_from_env(
            exports_root_env,
            default=project_root / "storage" / "edit_session" / "exports",
        )
        edit_session_exports_dir = Path(edit_session_exports_dir_env) if edit_session_exports_dir_env else exports_root
        user_models_dir = user_data_root / "models"
        cnhubert_base_path = (
            Path(cnhubert_path_env)
            if cnhubert_path_env
            else project_root / "pretrained_models" / "chinese-hubert-base"
        )
        bert_path = (
            Path(bert_path_env)
            if bert_path_env
            else project_root / "pretrained_models" / "chinese-roberta-wwm-ext-large"
        )
    else:
        app_core_root = _resolve_from_env(
            app_core_root_env or resources_root_env,
            default=project_root / "resources" / "app-runtime",
        )
        resources_root = app_core_root
        runtime_root = _resolve_from_env(runtime_root_env, default=app_core_root)
        models_root = _resolve_from_env(models_root_env, default=app_core_root)
        pretrained_models_root = _resolve_from_env(
            pretrained_models_root_env,
            default=app_core_root,
        )
        user_data_root = _resolve_from_env(user_data_root_env, default=project_root / "data")
        logs_dir = _resolve_from_env(logs_root_env, default=user_data_root / "logs")
        builtin_voices_config_path = app_core_root / "config" / "voices.json"
        voices_config_path = (
            Path(voices_config_env) if voices_config_env else user_data_root / "config" / "voices.json"
        )
        managed_voices_dir = (
            Path(managed_voices_dir_env) if managed_voices_dir_env else user_data_root / "managed_voices"
        )
        synthesis_results_dir = (
            Path(synthesis_results_dir_env) if synthesis_results_dir_env else user_data_root / "synthesis_results"
        )
        inference_params_cache_file = (
            Path(inference_params_cache_file_env)
            if inference_params_cache_file_env
            else user_data_root / "inference" / "params_cache.json"
        )
        edit_session_db_file = (
            Path(edit_session_db_file_env) if edit_session_db_file_env else user_data_root / "edit_session" / "session.db"
        )
        edit_session_assets_dir = (
            Path(edit_session_assets_dir_env) if edit_session_assets_dir_env else user_data_root / "edit_session" / "assets"
        )
        exports_root = _resolve_from_env(exports_root_env, default=project_root / "exports")
        edit_session_exports_dir = Path(edit_session_exports_dir_env) if edit_session_exports_dir_env else exports_root
        user_models_dir = user_data_root / "models"
        cnhubert_base_path = (
            Path(cnhubert_path_env)
            if cnhubert_path_env
            else models_root / "models" / "builtin" / "chinese-hubert-base"
        )
        bert_path = (
            Path(bert_path_env)
            if bert_path_env
            else models_root / "models" / "builtin" / "chinese-roberta-wwm-ext-large"
        )

    edit_session_staging_ttl_seconds = int(edit_session_staging_ttl_env or 3600)
    # Resource/model preparation starts after application startup in a worker.
    preload_on_start = _parse_bool_env(preload_on_start_env, default=True)
    # Empty means last used, then neuro2; a configured list explicitly overrides it.
    preload_voice_ids = _parse_csv_env(preload_voices_env, default=())
    persisted_runtime = _read_persisted_runtime_preferences(user_data_root)
    gpu_offload_enabled = bool(
        _preference_or_env(
            persisted=persisted_runtime,
            key="gpu_offload_enabled",
            env_name="GPT_SOVITS_GPU_OFFLOAD_ENABLED",
            default=True,
            cast=lambda value: str(value).strip().lower() in {"1", "true", "yes", "on"},
        )
    )
    gpu_min_free_mb = int(
        _preference_or_env(
            persisted=persisted_runtime,
            key="gpu_min_free_mb",
            env_name="GPT_SOVITS_GPU_MIN_FREE_MB",
            default=2048,
            cast=int,
        )
    )
    gpu_reserve_mb_for_load = int(
        _preference_or_env(
            persisted=persisted_runtime,
            key="gpu_reserve_mb_for_load",
            env_name="GPT_SOVITS_GPU_RESERVE_MB_FOR_LOAD",
            default=4096,
            cast=int,
        )
    )
    inference_device = str(
        _preference_or_env(
            persisted=persisted_runtime,
            key="inference_device",
            env_name="NEO_TTS_DEVICE",
            default="auto",
            cast=lambda value: str(value).strip().lower(),
        )
    )
    inference_dtype = str(
        _preference_or_env(
            persisted=persisted_runtime,
            key="inference_dtype",
            env_name="NEO_TTS_DTYPE",
            default="auto",
            cast=lambda value: str(value).strip().lower(),
        )
    )
    allow_tf32 = bool(
        _preference_or_env(
            persisted=persisted_runtime,
            key="allow_tf32",
            env_name="NEO_TTS_ALLOW_TF32",
            default=False,
            cast=lambda value: str(value).strip().lower() in {"1", "true", "yes", "on"},
        )
    )
    return AppSettings(
        project_root=project_root,
        voices_config_path=voices_config_path,
        app_version=app_version,
        display_version=display_version,
        owner_control_origin=owner_control_origin,
        owner_control_token=owner_control_token,
        owner_session_id=owner_session_id,
        distribution_kind=distribution_kind,
        resources_root=resources_root,
        app_core_root=app_core_root,
        runtime_root=runtime_root,
        models_root=models_root,
        pretrained_models_root=pretrained_models_root,
        user_data_root=user_data_root,
        projects_dir=_resolve_from_env(projects_dir_env, default=user_data_root / "projects"),
        logs_dir=logs_dir,
        builtin_voices_config_path=builtin_voices_config_path,
        user_models_dir=user_models_dir,
        managed_voices_dir=managed_voices_dir,
        synthesis_results_dir=synthesis_results_dir,
        inference_params_cache_file=inference_params_cache_file,
        edit_session_db_file=edit_session_db_file,
        edit_session_assets_dir=edit_session_assets_dir,
        edit_session_exports_dir=edit_session_exports_dir,
        edit_session_staging_ttl_seconds=edit_session_staging_ttl_seconds,
        cnhubert_base_path=cnhubert_base_path,
        bert_path=bert_path,
        preload_on_start=preload_on_start,
        preload_voice_ids=preload_voice_ids,
        gpu_offload_enabled=gpu_offload_enabled,
        gpu_min_free_mb=gpu_min_free_mb,
        gpu_reserve_mb_for_load=gpu_reserve_mb_for_load,
        inference_device=inference_device,
        inference_dtype=inference_dtype,
        allow_tf32=allow_tf32,
    )
