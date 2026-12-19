from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Protocol

NEO_EXTENSION = ".neo"
NEO_PROG_ID = "NeoTTS.Project"
NEO_FRIENDLY_NAME = "NeoTTS 语音合成工程"
NEO_CONTENT_TYPE = "application/x-neotts-project"
NEO_PERCEIVED_TYPE = "document"
NEO_ICON_FILENAME = "neo-file.ico"

CLASSES_EXT_SUBKEY = r"Software\Classes\.neo"
CLASSES_PROG_ID_SUBKEY = r"Software\Classes\NeoTTS.Project"
CLASSES_DEFAULT_ICON_SUBKEY = r"Software\Classes\NeoTTS.Project\DefaultIcon"
USER_CHOICE_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.neo\UserChoice"

_SHCNE_ASSOCCHANGED = 0x08000000
_SHCNF_IDLIST = 0x0000
_ICON_INDEX_SUFFIX_RE = re.compile(r",\s*-?\d+\s*$")


@dataclass(frozen=True)
class FileAssociationResult:
    status: str
    icon_path: Path | None = None
    detail: str | None = None


class RegistryBackend(Protocol):
    def get_value(self, subkey: str, name: str = "") -> str | None:
        ...

    def set_value(self, subkey: str, name: str, value: str) -> None:
        ...

    def notify_assoc_changed(self) -> None:
        ...


class WinRegBackend:
    """基于 Python 标准库 winreg / ctypes 的 HKCU 注册表读写实现。"""

    def get_value(self, subkey: str, name: str = "") -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                value, value_type = winreg.QueryValueEx(key, name)
        except (FileNotFoundError, OSError):
            return None
        if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
            return value
        return None

    def set_value(self, subkey: str, name: str, value: str) -> None:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)

    def notify_assoc_changed(self) -> None:
        import ctypes

        ctypes.windll.shell32.SHChangeNotify(_SHCNE_ASSOCCHANGED, _SHCNF_IDLIST, None, None)


def find_source_neo_icon(
    *,
    app_core_root: Path | None,
    project_root: Path | None,
) -> Path | None:
    """按发行包 / 便携包 / 开发环境顺序定位源 neo-file.ico 文件。"""
    candidates: list[Path] = []
    if app_core_root is not None:
        candidates.extend(
            [
                app_core_root / "frontend-dist" / NEO_ICON_FILENAME,
                app_core_root / "frontend" / "public" / NEO_ICON_FILENAME,
                app_core_root / "frontend" / "dist" / NEO_ICON_FILENAME,
            ]
        )
    if project_root is not None:
        candidates.extend(
            [
                project_root / "frontend" / "public" / NEO_ICON_FILENAME,
                project_root / "frontend" / "dist" / NEO_ICON_FILENAME,
                project_root / NEO_ICON_FILENAME,
            ]
        )

    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            return resolved
    return None


def _extract_icon_file_path(raw_default_icon: str | None) -> Path | None:
    if not raw_default_icon:
        return None
    cleaned = _ICON_INDEX_SUFFIX_RE.sub("", raw_default_icon.strip()).strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1].strip()
    cleaned = _ICON_INDEX_SUFFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return None
    return Path(cleaned)


def _files_have_same_bytes(left: Path, right: Path) -> bool:
    try:
        if left.stat().st_size != right.stat().st_size:
            return False
        return left.read_bytes() == right.read_bytes()
    except OSError:
        return False


def sync_stable_icon(source_icon: Path, user_data_root: Path) -> tuple[Path, bool]:
    """将图标原子同步到稳定的用户数据目录，避免随 app-core 版本目录或移动失效。"""
    target = (user_data_root / "icons" / NEO_ICON_FILENAME).resolve()
    if target.is_file() and _files_have_same_bytes(target, source_icon):
        return target, False

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = source_icon.read_bytes()
    fd, tmp_name = tempfile.mkstemp(prefix=".neo-icon-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise
    return target, True


def ensure_neo_file_icon_registered(
    *,
    app_core_root: Path | None,
    project_root: Path | None,
    user_data_root: Path,
    platform_name: str = sys.platform,
    registry: RegistryBackend | None = None,
) -> FileAssociationResult:
    """幂等确保 HKCU 下 `.neo` 文件图标指向有效 `.ico`，且不劫持用户或第三方已绑定的关联。"""
    if platform_name != "win32":
        return FileAssociationResult(status="skipped_non_windows", detail=f"platform={platform_name}")

    source_icon = find_source_neo_icon(app_core_root=app_core_root, project_root=project_root)
    if source_icon is None:
        return FileAssociationResult(status="skipped_icon_missing", detail="source neo-file.ico not found")

    reg = registry or WinRegBackend()

    # 若用户在 Explorer 手动选定了其他默认程序，不覆盖其 UserChoice 偏好
    user_choice_prog_id = (reg.get_value(USER_CHOICE_SUBKEY, "ProgId") or "").strip()
    if user_choice_prog_id and user_choice_prog_id != NEO_PROG_ID:
        return FileAssociationResult(
            status="skipped_user_choice",
            detail=f"UserChoice={user_choice_prog_id}",
        )

    # 若 `.neo` 已被其他非 NeoTTS 程序显式占用，不强行劫持
    existing_ext_prog_id = (reg.get_value(CLASSES_EXT_SUBKEY, "") or "").strip()
    if existing_ext_prog_id and existing_ext_prog_id != NEO_PROG_ID:
        return FileAssociationResult(
            status="skipped_owned_by_other",
            detail=f"ProgId={existing_ext_prog_id}",
        )

    existing_icon_path = _extract_icon_file_path(reg.get_value(CLASSES_DEFAULT_ICON_SUBKEY, ""))
    already_valid = (
        existing_ext_prog_id == NEO_PROG_ID
        and reg.get_value(CLASSES_EXT_SUBKEY, "Content Type") == NEO_CONTENT_TYPE
        and reg.get_value(CLASSES_EXT_SUBKEY, "PerceivedType") == NEO_PERCEIVED_TYPE
        and reg.get_value(CLASSES_PROG_ID_SUBKEY, "") == NEO_FRIENDLY_NAME
        and existing_icon_path is not None
        and existing_icon_path.is_file()
        and _files_have_same_bytes(existing_icon_path, source_icon)
    )
    if already_valid and existing_icon_path is not None:
        return FileAssociationResult(status="already_registered", icon_path=existing_icon_path.resolve())

    stable_icon, icon_updated = sync_stable_icon(source_icon, user_data_root)
    expected_icon_value = f"{stable_icon},0"
    desired_entries = (
        (CLASSES_EXT_SUBKEY, "", NEO_PROG_ID),
        (CLASSES_EXT_SUBKEY, "Content Type", NEO_CONTENT_TYPE),
        (CLASSES_EXT_SUBKEY, "PerceivedType", NEO_PERCEIVED_TYPE),
        (CLASSES_PROG_ID_SUBKEY, "", NEO_FRIENDLY_NAME),
        (CLASSES_DEFAULT_ICON_SUBKEY, "", expected_icon_value),
    )

    registry_updated = False
    for subkey, name, value in desired_entries:
        if reg.get_value(subkey, name) != value:
            reg.set_value(subkey, name, value)
            registry_updated = True

    if registry_updated or icon_updated:
        reg.notify_assoc_changed()

    return FileAssociationResult(status="registered", icon_path=stable_icon)
