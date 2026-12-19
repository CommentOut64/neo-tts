"""工程库目录配置、最近打开记录与零 BLOB 目录扫描服务。"""

from __future__ import annotations

from datetime import datetime, timezone
import ctypes
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Callable
from uuid import uuid4

from backend.app.services.project_store import (
    NeoStorageError,
    NeoWriteBusyError,
    ProjectLibraryDirInvalidError,
    ProjectLibraryDirNotFoundError,
    ProjectStore,
    RecentProjectNotFoundError,
)


logger = logging.getLogger(__name__)

RECENT_SCHEMA_VERSION = 1
LIBRARY_CONFIG_SCHEMA_VERSION = 1
DEFAULT_MAX_RECENT_ITEMS = 30
MAX_SCAN_DIRS = 10
MAX_SCAN_DEPTH = 2
DEFAULT_MAX_DISCOVER_ITEMS = 500
MAX_SUMMARY_CACHE_ENTRIES = 2000
IGNORED_DIR_NAMES = frozenset({"__pycache__", ".git", ".hg", ".svn", "node_modules"})
VALID_LAST_ACTIONS = frozenset({"open", "save", "save_as"})

_UNSET = object()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_project_path(path: str | Path) -> str:
    """规范化路径用于跨平台去重（Windows 上忽略盘符与路径大小写差异）。"""
    return os.path.normcase(str(Path(path).resolve()))


def _has_symlink_in_path(candidate: Path) -> bool:
    """检查目标路径及其已存在祖先目录是否包含符号链接。"""
    for part in (candidate, *candidate.parents):
        try:
            if part.is_symlink():
                return True
        except OSError:
            return True
    return False


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp.{uuid4().hex}")
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _move_file_to_recycle_bin(target: Path) -> bool:
    """将指定本地文件移入系统回收站（Windows 使用 SHFileOperationW，其余平台直接删除）。"""
    if os.name != "nt":
        target.unlink()
        return False

    from ctypes import wintypes

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    # Win32 SHFileOperationW 要求 pFrom 以双 NUL 结尾
    double_null_path = f"{str(target)}\0\0"
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = double_null_path
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None

    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int
    code = shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0 or op.fAnyOperationsAborted:
        # 32: ERROR_SHARING_VIOLATION, 33: ERROR_LOCK_VIOLATION, 5: ERROR_ACCESS_DENIED
        if code in {5, 32, 33}:
            raise NeoWriteBusyError(f"工程文件正在被占用，无法移入回收站: {target}")
        raise NeoStorageError(f"移入回收站失败 (code={code}): {target}")
    if target.exists():
        raise NeoWriteBusyError(f"工程文件未能移入回收站，可能仍被占用: {target}")
    return True


def _is_path_discoverable_in_dirs(
    target_path: Path,
    scan_dirs: list[Path],
    scan_depth: int,
) -> bool:
    """判断路径是否处于配置扫描目录与深度范围内，用于标记 source='both'。"""
    norm_target = Path(normalize_project_path(target_path))
    for scan_dir in scan_dirs:
        norm_dir = Path(normalize_project_path(scan_dir))
        try:
            rel = norm_target.relative_to(norm_dir)
        except ValueError:
            continue
        if not (1 <= len(rel.parts) <= scan_depth):
            continue
        if any(part.startswith(".") or part in IGNORED_DIR_NAMES for part in rel.parts[:-1]):
            continue
        if rel.name.startswith("."):
            continue
        return True
    return False


class ProjectLibraryService:
    """管理工程库配置、最近工程历史与 `.neo` 浅层目录发现。"""

    def __init__(
        self,
        *,
        user_data_root: str | Path,
        default_projects_dir: str | Path | None = None,
        max_recent_items: int = DEFAULT_MAX_RECENT_ITEMS,
        max_discover_items: int = DEFAULT_MAX_DISCOVER_ITEMS,
    ) -> None:
        self.user_data_root = Path(user_data_root).resolve()
        self.user_data_root.mkdir(parents=True, exist_ok=True)
        self.fallback_projects_dir = (
            Path(default_projects_dir).resolve()
            if default_projects_dir is not None
            else (self.user_data_root / "projects").resolve()
        )
        self.fallback_projects_dir.mkdir(parents=True, exist_ok=True)
        self.recent_file = self.user_data_root / "recent_projects.json"
        self.config_file = self.user_data_root / "project_library.json"
        self._max_recent_items = max(1, int(max_recent_items))
        self._max_discover_items = max(1, int(max_discover_items))
        self._lock = threading.RLock()
        self._summary_cache: dict[tuple[str, int, int], dict[str, Any]] = {}

    def _default_config(self) -> dict[str, Any]:
        default_dir = str(self.fallback_projects_dir)
        return {
            "schema_version": LIBRARY_CONFIG_SCHEMA_VERSION,
            "default_projects_dir": default_dir,
            "scan_dirs": [default_dir],
            "scan_depth": 1,
            "show_welcome_on_clean_start": True,
        }

    @staticmethod
    def _validate_dir_path(raw_path: Any, *, create_if_missing: bool) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ProjectLibraryDirInvalidError("目录路径不能为空")
        candidate = Path(raw_path.strip())
        if not candidate.is_absolute():
            raise ProjectLibraryDirInvalidError(f"目录路径必须为绝对路径: {raw_path}")
        if _has_symlink_in_path(candidate):
            raise ProjectLibraryDirInvalidError(f"不支持符号链接目录: {raw_path}")
        if candidate.exists():
            if not candidate.is_dir():
                raise ProjectLibraryDirInvalidError(f"目标路径不是目录: {raw_path}")
            return candidate.resolve()
        if create_if_missing:
            try:
                candidate.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ProjectLibraryDirInvalidError(f"无法创建目录 {raw_path}: {exc}") from exc
            if candidate.is_symlink() or not candidate.is_dir():
                raise ProjectLibraryDirInvalidError(f"目标路径不是有效目录: {raw_path}")
            return candidate.resolve()
        raise ProjectLibraryDirNotFoundError(f"目录不存在: {raw_path}")

    def _read_raw_config(self) -> dict[str, Any]:
        default_cfg = self._default_config()
        if not self.config_file.is_file():
            return default_cfg
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取工程库配置失败，已回退默认配置: %s", exc)
            return default_cfg
        if not isinstance(raw, dict) or raw.get("schema_version") != LIBRARY_CONFIG_SCHEMA_VERSION:
            logger.warning("工程库配置结构无效或版本不匹配，已回退默认配置")
            return default_cfg

        raw_default_dir = raw.get("default_projects_dir")
        try:
            resolved_default = self._validate_dir_path(raw_default_dir, create_if_missing=True)
        except ProjectLibraryDirInvalidError as exc:
            logger.warning("工程库默认目录无效，已回退默认目录: %s", exc)
            self.fallback_projects_dir.mkdir(parents=True, exist_ok=True)
            resolved_default = self.fallback_projects_dir

        raw_scan_dirs = raw.get("scan_dirs")
        scan_dirs: list[str] = []
        seen_norms: set[str] = set()
        if isinstance(raw_scan_dirs, list):
            for entry in raw_scan_dirs:
                if not isinstance(entry, str) or not entry.strip():
                    continue
                candidate = Path(entry.strip())
                if not candidate.is_absolute() or _has_symlink_in_path(candidate):
                    continue
                norm = normalize_project_path(candidate)
                if norm in seen_norms:
                    continue
                seen_norms.add(norm)
                scan_dirs.append(str(candidate.resolve()))
                if len(scan_dirs) >= MAX_SCAN_DIRS:
                    break

        default_norm = normalize_project_path(resolved_default)
        if default_norm not in seen_norms:
            if len(scan_dirs) >= MAX_SCAN_DIRS:
                scan_dirs = [str(resolved_default), *scan_dirs[: MAX_SCAN_DIRS - 1]]
            else:
                scan_dirs.insert(0, str(resolved_default))

        raw_depth = raw.get("scan_depth", 1)
        scan_depth = (
            raw_depth
            if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and raw_depth in {1, 2}
            else 1
        )
        raw_welcome = raw.get("show_welcome_on_clean_start", True)
        show_welcome = raw_welcome if isinstance(raw_welcome, bool) else True

        return {
            "schema_version": LIBRARY_CONFIG_SCHEMA_VERSION,
            "default_projects_dir": str(resolved_default),
            "scan_dirs": scan_dirs,
            "scan_depth": scan_depth,
            "show_welcome_on_clean_start": show_welcome,
        }

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._read_raw_config()
            return {
                "default_projects_dir": cfg["default_projects_dir"],
                "scan_dirs": list(cfg["scan_dirs"]),
                "scan_depth": cfg["scan_depth"],
                "show_welcome_on_clean_start": cfg["show_welcome_on_clean_start"],
            }

    def update_config(
        self,
        *,
        default_projects_dir: Any = _UNSET,
        scan_dirs: Any = _UNSET,
        scan_depth: Any = _UNSET,
        show_welcome_on_clean_start: Any = _UNSET,
    ) -> dict[str, Any]:
        with self._lock:
            current = self._read_raw_config()

            if scan_depth is not _UNSET:
                if (
                    not isinstance(scan_depth, int)
                    or isinstance(scan_depth, bool)
                    or scan_depth not in {1, 2}
                ):
                    raise ProjectLibraryDirInvalidError("scan_depth 仅支持 1 或 2")
                next_depth = scan_depth
            else:
                next_depth = current["scan_depth"]

            if show_welcome_on_clean_start is not _UNSET:
                if not isinstance(show_welcome_on_clean_start, bool):
                    raise ValueError("show_welcome_on_clean_start 必须为布尔值")
                next_welcome = show_welcome_on_clean_start
            else:
                next_welcome = current["show_welcome_on_clean_start"]

            if default_projects_dir is not _UNSET:
                next_default_path = self._validate_dir_path(
                    default_projects_dir, create_if_missing=True
                )
            else:
                next_default_path = self._validate_dir_path(
                    current["default_projects_dir"], create_if_missing=True
                )

            deduped_dirs: list[str] = []
            seen_norms: set[str] = set()

            if scan_dirs is not _UNSET:
                if not isinstance(scan_dirs, list):
                    raise ProjectLibraryDirInvalidError("scan_dirs 必须为目录路径列表")
                for raw_dir in scan_dirs:
                    resolved_dir = self._validate_dir_path(raw_dir, create_if_missing=False)
                    norm = normalize_project_path(resolved_dir)
                    if norm not in seen_norms:
                        seen_norms.add(norm)
                        deduped_dirs.append(str(resolved_dir))
            else:
                for existing_dir in current["scan_dirs"]:
                    candidate = Path(existing_dir)
                    if not candidate.is_dir() or _has_symlink_in_path(candidate):
                        continue
                    norm = normalize_project_path(candidate)
                    if norm not in seen_norms:
                        seen_norms.add(norm)
                        deduped_dirs.append(str(candidate.resolve()))

            default_norm = normalize_project_path(next_default_path)
            if default_norm not in seen_norms:
                deduped_dirs.insert(0, str(next_default_path))
                seen_norms.add(default_norm)

            if len(deduped_dirs) > MAX_SCAN_DIRS:
                raise ProjectLibraryDirInvalidError(f"扫描目录数量不能超过 {MAX_SCAN_DIRS} 个")

            next_payload = {
                "schema_version": LIBRARY_CONFIG_SCHEMA_VERSION,
                "default_projects_dir": str(next_default_path),
                "scan_dirs": deduped_dirs,
                "scan_depth": next_depth,
                "show_welcome_on_clean_start": next_welcome,
            }
            _atomic_write_json(self.config_file, next_payload)
            return {
                "default_projects_dir": next_payload["default_projects_dir"],
                "scan_dirs": list(next_payload["scan_dirs"]),
                "scan_depth": next_payload["scan_depth"],
                "show_welcome_on_clean_start": next_payload["show_welcome_on_clean_start"],
            }

    def _read_raw_recent(self) -> list[dict[str, Any]]:
        if not self.recent_file.is_file():
            return []
        try:
            raw = json.loads(self.recent_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取最近工程列表失败，已降级为空列表: %s", exc)
            return []
        if not isinstance(raw, dict) or raw.get("schema_version") != RECENT_SCHEMA_VERSION:
            logger.warning("最近工程列表结构无效或版本不匹配，已降级为空列表")
            return []
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            return []

        deduped: dict[str, dict[str, Any]] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            try:
                norm = normalize_project_path(raw_path)
            except OSError:
                continue
            resolved_path = str(Path(raw_path).resolve())
            entry = {
                "path": resolved_path,
                "normalized_path": norm,
                "name": str(item.get("name") or Path(resolved_path).stem),
                "project_id": item.get("project_id") if isinstance(item.get("project_id"), str) else None,
                "save_revision": item.get("save_revision") if isinstance(item.get("save_revision"), int) else None,
                "model_id": item.get("model_id") if isinstance(item.get("model_id"), str) else None,
                "preset_id": item.get("preset_id") if isinstance(item.get("preset_id"), str) else None,
                "segment_count": item.get("segment_count") if isinstance(item.get("segment_count"), int) else None,
                "text_preview": item.get("text_preview") if isinstance(item.get("text_preview"), str) else None,
                "last_opened_at": str(item.get("last_opened_at") or _now()),
                "last_action": (
                    item.get("last_action") if item.get("last_action") in VALID_LAST_ACTIONS else "open"
                ),
                "pinned": bool(item.get("pinned", False)),
            }
            existing = deduped.get(norm)
            if existing is None or (entry["pinned"], entry["last_opened_at"]) > (
                existing["pinned"],
                existing["last_opened_at"],
            ):
                deduped[norm] = entry
        return self._sort_and_trim_recent(list(deduped.values()))

    def _sort_and_trim_recent(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ordered = sorted(
            items,
            key=lambda item: (bool(item.get("pinned", False)), str(item.get("last_opened_at") or "")),
            reverse=True,
        )
        if len(ordered) <= self._max_recent_items:
            return ordered
        pinned_items = [item for item in ordered if item.get("pinned")]
        unpinned_items = [item for item in ordered if not item.get("pinned")]
        remaining_slots = max(0, self._max_recent_items - len(pinned_items))
        return [*pinned_items, *unpinned_items[:remaining_slots]]

    def _write_raw_recent(self, items: list[dict[str, Any]]) -> None:
        trimmed = self._sort_and_trim_recent(items)
        payload = {
            "schema_version": RECENT_SCHEMA_VERSION,
            "max_items": self._max_recent_items,
            "items": trimmed,
        }
        _atomic_write_json(self.recent_file, payload)

    def _inspect_cached(self, path: Path) -> dict[str, Any]:
        if path.is_symlink() or not path.exists() or not path.is_file() or path.suffix.lower() != ".neo":
            return ProjectStore.inspect_summary(path)
        try:
            st = path.resolve().stat()
            cache_key = (normalize_project_path(path), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return ProjectStore.inspect_summary(path)

        with self._lock:
            cached = self._summary_cache.get(cache_key)
            if cached is not None:
                return dict(cached)

        summary = ProjectStore.inspect_summary(path)
        with self._lock:
            if len(self._summary_cache) >= MAX_SUMMARY_CACHE_ENTRIES:
                self._summary_cache.clear()
            self._summary_cache[cache_key] = dict(summary)
        return summary

    def record_recent(
        self,
        path: str | Path,
        *,
        last_action: str = "open",
        project_id: str | None = None,
        save_revision: int | None = None,
        model_id: str | None = None,
        preset_id: str | None = None,
        segment_count: int | None = None,
        text_preview: str | None = None,
    ) -> dict[str, Any] | None:
        if last_action not in VALID_LAST_ACTIONS:
            raise ValueError(f"invalid last_action: {last_action}")
        raw_path = Path(path)
        if raw_path.is_symlink():
            return None
        resolved = raw_path.resolve()
        if resolved.suffix.lower() != ".neo" or not resolved.is_file():
            return None

        inspected = self._inspect_cached(resolved)
        norm = normalize_project_path(resolved)
        now = _now()

        with self._lock:
            items = self._read_raw_recent()
            existing = next((item for item in items if item["normalized_path"] == norm), None)
            pinned = bool(existing.get("pinned", False)) if existing is not None else False
            remaining = [item for item in items if item["normalized_path"] != norm]
            entry = {
                "path": str(resolved),
                "normalized_path": norm,
                "name": inspected["name"],
                "project_id": project_id or inspected.get("project_id"),
                "save_revision": (
                    save_revision
                    if save_revision is not None
                    else inspected.get("save_revision")
                ),
                "model_id": model_id if model_id is not None else inspected.get("model_id"),
                "preset_id": preset_id if preset_id is not None else inspected.get("preset_id"),
                "segment_count": (
                    segment_count
                    if segment_count is not None
                    else inspected.get("segment_count")
                ),
                "text_preview": (
                    text_preview
                    if text_preview is not None
                    else inspected.get("text_preview")
                ),
                "last_opened_at": now,
                "last_action": last_action,
                "pinned": pinned,
            }
            remaining.append(entry)
            self._write_raw_recent(remaining)
            return dict(entry)

    def _build_list_item(
        self,
        *,
        inspected: dict[str, Any],
        recent_entry: dict[str, Any] | None,
        active_norm: str | None,
        source: str,
    ) -> dict[str, Any]:
        norm = normalize_project_path(inspected["path"])
        health = inspected["health"]
        if health == "ok":
            project_id = inspected["project_id"]
            save_revision = inspected["save_revision"]
            segment_count = inspected["segment_count"]
            text_preview = inspected["text_preview"]
            model_id = inspected["model_id"]
            preset_id = inspected["preset_id"]
            model_resolution_status = inspected["model_resolution_status"]
        elif health == "missing" and recent_entry is not None:
            project_id = recent_entry.get("project_id")
            save_revision = recent_entry.get("save_revision")
            segment_count = recent_entry.get("segment_count")
            text_preview = recent_entry.get("text_preview")
            model_id = recent_entry.get("model_id")
            preset_id = recent_entry.get("preset_id")
            model_resolution_status = None
        else:
            project_id = inspected.get("project_id") or (
                recent_entry.get("project_id") if recent_entry else None
            )
            save_revision = (
                inspected.get("save_revision")
                if inspected.get("save_revision") is not None
                else (recent_entry.get("save_revision") if recent_entry else None)
            )
            segment_count = (
                inspected.get("segment_count")
                if inspected.get("segment_count") is not None
                else (recent_entry.get("segment_count") if recent_entry else None)
            )
            text_preview = inspected.get("text_preview") or (
                recent_entry.get("text_preview") if recent_entry else None
            )
            model_id = inspected.get("model_id") or (
                recent_entry.get("model_id") if recent_entry else None
            )
            preset_id = inspected.get("preset_id") or (
                recent_entry.get("preset_id") if recent_entry else None
            )
            model_resolution_status = inspected.get("model_resolution_status")

        return {
            "path": inspected["path"],
            "name": inspected["name"],
            "file_name": inspected["file_name"],
            "project_id": project_id,
            "exists": inspected["exists"],
            "health": health,
            "health_message": inspected["health_message"],
            "save_revision": save_revision,
            "segment_count": segment_count,
            "text_preview": text_preview,
            "search_text": inspected.get("search_text") if health == "ok" else None,
            "model_id": model_id,
            "preset_id": preset_id,
            "model_resolution_status": model_resolution_status,
            "file_size_bytes": inspected["file_size_bytes"],
            "file_modified_at": inspected["file_modified_at"],
            "last_opened_at": recent_entry.get("last_opened_at") if recent_entry else None,
            "last_action": recent_entry.get("last_action") if recent_entry else None,
            "pinned": bool(recent_entry.get("pinned", False)) if recent_entry else False,
            "is_active": active_norm is not None and norm == active_norm,
            "source": source,
        }

    def list_recent(
        self,
        *,
        active_target_path: str | Path | None = None,
        limit: int = 20,
        include_missing: bool = True,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("limit must be an integer")
        clamped_limit = max(1, min(self._max_recent_items, limit))
        active_norm = normalize_project_path(active_target_path) if active_target_path else None

        with self._lock:
            raw_recent = self._read_raw_recent()
            config = self._read_raw_config()

        scan_dirs = [Path(item) for item in config["scan_dirs"] if Path(item).is_dir()]
        scan_depth = int(config["scan_depth"])

        all_items: list[dict[str, Any]] = []
        missing_count = 0
        for entry in raw_recent:
            target = Path(entry["path"])
            inspected = self._inspect_cached(target)
            if not inspected["exists"]:
                missing_count += 1
            in_scan_dirs = inspected["exists"] and _is_path_discoverable_in_dirs(
                target, scan_dirs, scan_depth
            )
            source = "both" if in_scan_dirs else "recent"
            all_items.append(
                self._build_list_item(
                    inspected=inspected,
                    recent_entry=entry,
                    active_norm=active_norm,
                    source=source,
                )
            )

        filtered = all_items if include_missing else [item for item in all_items if item["exists"]]
        return {
            "ok": True,
            "items": filtered[:clamped_limit],
            "total": len(filtered),
            "missing_count": missing_count,
        }

    def remove_recent(
        self,
        *,
        path: str | None = None,
        remove_missing: bool = False,
    ) -> dict[str, Any]:
        has_path = isinstance(path, str) and bool(path.strip())
        if path is not None and not isinstance(path, str):
            raise ValueError("path must be a string")
        if not isinstance(remove_missing, bool):
            raise ValueError("remove_missing must be a boolean")
        if has_path == remove_missing:
            raise ValueError("必须二选一提供 path 或 remove_missing=true")

        with self._lock:
            items = self._read_raw_recent()
            if remove_missing:
                kept: list[dict[str, Any]] = []
                removed_count = 0
                for item in items:
                    target = Path(item["path"])
                    exists_ok = not target.is_symlink() and target.is_file()
                    if exists_ok:
                        kept.append(item)
                    else:
                        removed_count += 1
                if removed_count > 0:
                    self._write_raw_recent(kept)
                return {"ok": True, "removed_count": removed_count}

            target_norm = normalize_project_path(path.strip())
            kept = [item for item in items if item["normalized_path"] != target_norm]
            if len(kept) == len(items):
                raise RecentProjectNotFoundError(f"最近工程记录不存在: {path}")
            self._write_raw_recent(kept)
            return {"ok": True, "removed_count": 1}

    def clear_recent(self) -> dict[str, Any]:
        """Clear the recent-project list without deleting any .neo file."""
        with self._lock:
            items = self._read_raw_recent()
            if items:
                self._write_raw_recent([])
            return {"ok": True, "removed_count": len(items)}

    def delete_project_file(
        self,
        path: str,
        *,
        active_target_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """安全删除指定 `.neo` 工程文件（Windows 默认移入回收站），并同步清理最近记录与摘要缓存。"""
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path is required")
        raw_path = Path(path.strip())
        if not raw_path.is_absolute():
            raise ValueError("工程文件路径必须为绝对路径")
        if _has_symlink_in_path(raw_path):
            raise ValueError("不支持删除符号链接路径下的工程文件")
        if raw_path.suffix.lower() != ".neo":
            raise ValueError("仅允许删除 .neo 工程文件")
        if not raw_path.exists() or not raw_path.is_file():
            raise FileNotFoundError(f"工程文件不存在: {path}")

        resolved = raw_path.resolve()
        target_norm = normalize_project_path(resolved)
        if active_target_path is not None:
            active_norm = normalize_project_path(active_target_path)
            if target_norm == active_norm:
                raise NeoWriteBusyError("当前已打开的工程无法删除，请先关闭工程")

        with self._lock:
            try:
                recycled = _move_file_to_recycle_bin(resolved)
            except PermissionError as exc:
                raise NeoWriteBusyError(f"工程文件正在被占用，无法删除: {resolved}") from exc

            items = self._read_raw_recent()
            kept = [item for item in items if item["normalized_path"] != target_norm]
            removed_from_recent = len(kept) != len(items)
            if removed_from_recent:
                self._write_raw_recent(kept)

            stale_keys = [key for key in self._summary_cache if key[0] == target_norm]
            for key in stale_keys:
                self._summary_cache.pop(key, None)

            return {
                "ok": True,
                "path": str(resolved),
                "deleted": True,
                "recycled": recycled,
                "removed_from_recent": removed_from_recent,
            }

    def rename_recent(self, source: Path, target: Path, *, writer: Callable[[Path, bytes], None]) -> None:
        """Replace the old path, retaining its pin and history in one tracked write."""
        old_norm, new_norm = normalize_project_path(source), normalize_project_path(target)
        with self._lock:
            items = self._read_raw_recent()
            entry = next((item for item in items if item["normalized_path"] == old_norm), None)
            if entry is None:
                inspected = self._inspect_cached(target)
                entry = {"project_id": inspected.get("project_id"), "save_revision": inspected.get("save_revision"),
                         "last_opened_at": _now(), "last_action": "open", "pinned": False}
            entry = {**entry, "path": str(target), "normalized_path": new_norm, "name": target.stem}
            remaining = [item for item in items if item["normalized_path"] not in {old_norm, new_norm}]
            remaining.append(entry)
            payload = {"schema_version": RECENT_SCHEMA_VERSION, "items": self._sort_and_trim_recent(remaining)}
            writer(self.recent_file, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"))
            self._summary_cache.clear()

    def set_pinned(self, path: str, pinned: bool) -> dict[str, Any]:
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path is required")
        if not isinstance(pinned, bool):
            raise ValueError("pinned must be a boolean")

        target_raw = Path(path.strip())
        if target_raw.is_symlink():
            raise RecentProjectNotFoundError(f"最近工程记录不存在或路径无效: {path}")
        target_resolved = target_raw.resolve()
        target_norm = normalize_project_path(target_resolved)

        with self._lock:
            items = self._read_raw_recent()
            matched = next((item for item in items if item["normalized_path"] == target_norm), None)
            if matched is not None:
                matched["pinned"] = pinned
                self._write_raw_recent(items)
                return {"ok": True, "path": matched["path"], "pinned": pinned}

        # 不在 recent 中时，仅当磁盘上存在合法 .neo 文件时才顺便记入并设置置顶状态
        inspected = self._inspect_cached(target_resolved)
        if not inspected["exists"] or inspected["health"] in {"missing", "invalid"}:
            raise RecentProjectNotFoundError(f"最近工程记录不存在: {path}")

        with self._lock:
            items = self._read_raw_recent()
            matched = next((item for item in items if item["normalized_path"] == target_norm), None)
            if matched is None:
                matched = {
                    "path": str(target_resolved),
                    "normalized_path": target_norm,
                    "name": inspected["name"],
                    "project_id": inspected.get("project_id"),
                    "save_revision": inspected.get("save_revision"),
                    "model_id": inspected.get("model_id"),
                    "preset_id": inspected.get("preset_id"),
                    "segment_count": inspected.get("segment_count"),
                    "text_preview": inspected.get("text_preview"),
                    "last_opened_at": _now(),
                    "last_action": "open",
                    "pinned": pinned,
                }
                items.append(matched)
            else:
                matched["pinned"] = pinned
            self._write_raw_recent(items)
            return {"ok": True, "path": matched["path"], "pinned": pinned}

    def discover_projects(
        self,
        *,
        active_target_path: str | Path | None = None,
        directory: str | None = None,
        depth: int | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            config = self._read_raw_config()
            recent_items = self._read_raw_recent()

        recent_by_norm = {item["normalized_path"]: item for item in recent_items}

        if directory is not None:
            target_dir = self._validate_dir_path(directory, create_if_missing=False)
            target_dirs = [target_dir]
        else:
            target_dirs = []
            for raw_dir in config["scan_dirs"]:
                candidate = Path(raw_dir)
                if candidate.is_dir() and not _has_symlink_in_path(candidate):
                    target_dirs.append(candidate.resolve())

        if depth is not None:
            if isinstance(depth, bool) or not isinstance(depth, int):
                raise ProjectLibraryDirInvalidError("depth must be an integer")
            effective_depth = max(1, min(MAX_SCAN_DEPTH, depth))
        else:
            effective_depth = int(config["scan_depth"])

        discovered_paths: list[Path] = []
        seen_file_norms: set[str] = set()
        truncated = False

        for scan_root in target_dirs:
            queue: list[tuple[Path, int]] = [(scan_root, 1)]
            while queue:
                current_dir, current_depth = queue.pop(0)
                try:
                    with os.scandir(current_dir) as it:
                        entries = sorted(it, key=lambda item: item.name.lower())
                except OSError as exc:
                    logger.warning("扫描工程目录跳过不可读目录 %s: %s", current_dir, exc)
                    continue

                subdirs: list[Path] = []
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in IGNORED_DIR_NAMES:
                                continue
                            if current_depth < effective_depth:
                                subdirs.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue

                    if entry.name.endswith(".neo.partial"):
                        continue
                    if Path(entry.name).suffix.lower() != ".neo":
                        continue

                    file_path = Path(entry.path).resolve()
                    norm_file = normalize_project_path(file_path)
                    if norm_file in seen_file_norms:
                        continue
                    seen_file_norms.add(norm_file)
                    if len(discovered_paths) >= self._max_discover_items:
                        truncated = True
                        break
                    discovered_paths.append(file_path)

                if truncated:
                    break
                for subdir in subdirs:
                    queue.append((subdir, current_depth + 1))

            if truncated:
                break

        active_norm = normalize_project_path(active_target_path) if active_target_path else None
        normalized_query = query.strip().lower() if isinstance(query, str) and query.strip() else None

        items: list[dict[str, Any]] = []
        for file_path in discovered_paths:
            inspected = self._inspect_cached(file_path)
            norm = normalize_project_path(inspected["path"])
            recent_entry = recent_by_norm.get(norm)
            source = "both" if recent_entry is not None else "discovered"
            item = self._build_list_item(
                inspected=inspected,
                recent_entry=recent_entry,
                active_norm=active_norm,
                source=source,
            )
            if normalized_query is not None:
                haystack = " ".join(
                    [
                        item["name"],
                        item["file_name"],
                        item["text_preview"] or "",
                        item.get("search_text") or "",
                        item["path"],
                    ]
                ).lower()
                if normalized_query not in haystack:
                    continue
            items.append(item)

        items.sort(
            key=lambda item: (
                bool(item["is_active"]),
                bool(item["pinned"]),
                str(item["file_modified_at"] or ""),
            ),
            reverse=True,
        )
        return {
            "ok": True,
            "directories": [str(item) for item in target_dirs],
            "truncated": truncated,
            "scanned_at": _now(),
            "items": items,
        }
