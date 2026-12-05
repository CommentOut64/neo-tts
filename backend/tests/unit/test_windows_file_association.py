from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from backend.app.core import lifespan
from backend.app.services import windows_file_association as wfa


class FakeRegistryBackend:
    def __init__(self, initial: dict[tuple[str, str], str] | None = None) -> None:
        self.values: dict[tuple[str, str], str] = dict(initial or {})
        self.set_calls: list[tuple[str, str, str]] = []
        self.notify_count = 0

    def get_value(self, subkey: str, name: str = "") -> str | None:
        return self.values.get((subkey, name))

    def set_value(self, subkey: str, name: str, value: str) -> None:
        self.values[(subkey, name)] = value
        self.set_calls.append((subkey, name, value))

    def notify_assoc_changed(self) -> None:
        self.notify_count += 1


def _write_icon(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_registers_neo_icon_on_clean_machine_and_copies_to_user_data(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    project_root = tmp_path / "repo"
    user_data = tmp_path / "user-data"
    source_icon = _write_icon(app_core / "frontend-dist" / "neo-file.ico", b"ico-v1")
    reg = FakeRegistryBackend()

    result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=project_root,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )

    expected_stable = (user_data / "icons" / "neo-file.ico").resolve()
    assert result.status == "registered"
    assert result.icon_path == expected_stable
    assert expected_stable.read_bytes() == source_icon.read_bytes()
    assert reg.notify_count == 1
    assert reg.values[(wfa.CLASSES_EXT_SUBKEY, "")] == wfa.NEO_PROG_ID
    assert reg.values[(wfa.CLASSES_EXT_SUBKEY, "Content Type")] == wfa.NEO_CONTENT_TYPE
    assert reg.values[(wfa.CLASSES_EXT_SUBKEY, "PerceivedType")] == wfa.NEO_PERCEIVED_TYPE
    assert reg.values[(wfa.CLASSES_PROG_ID_SUBKEY, "")] == wfa.NEO_FRIENDLY_NAME
    assert reg.values[(wfa.CLASSES_DEFAULT_ICON_SUBKEY, "")] == f"{expected_stable},0"


def test_is_idempotent_when_already_registered_with_same_icon(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    user_data = tmp_path / "user-data"
    _write_icon(app_core / "frontend-dist" / "neo-file.ico", b"ico-v1")
    reg = FakeRegistryBackend()

    first = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )
    assert first.status == "registered"

    reg.set_calls.clear()
    reg.notify_count = 0

    second = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )
    assert second.status == "already_registered"
    assert second.icon_path == first.icon_path
    assert reg.set_calls == []
    assert reg.notify_count == 0


def test_keeps_existing_valid_installer_icon_path_untouched(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    install_dir = tmp_path / "ProgramFilesNeoTTS"
    user_data = tmp_path / "user-data"
    _write_icon(app_core / "frontend-dist" / "neo-file.ico", b"ico-v1")
    installer_icon = _write_icon(install_dir / "neo-file.ico", b"ico-v1")

    reg = FakeRegistryBackend(
        {
            (wfa.CLASSES_EXT_SUBKEY, ""): wfa.NEO_PROG_ID,
            (wfa.CLASSES_EXT_SUBKEY, "Content Type"): wfa.NEO_CONTENT_TYPE,
            (wfa.CLASSES_EXT_SUBKEY, "PerceivedType"): wfa.NEO_PERCEIVED_TYPE,
            (wfa.CLASSES_PROG_ID_SUBKEY, ""): wfa.NEO_FRIENDLY_NAME,
            (wfa.CLASSES_DEFAULT_ICON_SUBKEY, ""): f'"{installer_icon}",0',
        }
    )

    result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )

    assert result.status == "already_registered"
    assert result.icon_path == installer_icon.resolve()
    assert reg.set_calls == []
    assert reg.notify_count == 0
    assert not (user_data / "icons" / "neo-file.ico").exists()


def test_heals_broken_default_icon_path_after_directory_move(tmp_path: Path) -> None:
    app_core = tmp_path / "moved-app-core"
    user_data = tmp_path / "user-data"
    _write_icon(app_core / "frontend" / "public" / "neo-file.ico", b"ico-v1")
    missing_old_icon = tmp_path / "deleted-old-location" / "neo-file.ico"

    reg = FakeRegistryBackend(
        {
            (wfa.CLASSES_EXT_SUBKEY, ""): wfa.NEO_PROG_ID,
            (wfa.CLASSES_EXT_SUBKEY, "Content Type"): wfa.NEO_CONTENT_TYPE,
            (wfa.CLASSES_EXT_SUBKEY, "PerceivedType"): wfa.NEO_PERCEIVED_TYPE,
            (wfa.CLASSES_PROG_ID_SUBKEY, ""): wfa.NEO_FRIENDLY_NAME,
            (wfa.CLASSES_DEFAULT_ICON_SUBKEY, ""): f"{missing_old_icon},0",
        }
    )

    result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )

    expected_stable = (user_data / "icons" / "neo-file.ico").resolve()
    assert result.status == "registered"
    assert result.icon_path == expected_stable
    assert expected_stable.read_bytes() == b"ico-v1"
    assert reg.values[(wfa.CLASSES_DEFAULT_ICON_SUBKEY, "")] == f"{expected_stable},0"
    assert reg.notify_count == 1


def test_updates_stable_icon_when_source_bytes_change(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    user_data = tmp_path / "user-data"
    source_icon = _write_icon(app_core / "frontend-dist" / "neo-file.ico", b"ico-v1")
    reg = FakeRegistryBackend()

    wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )

    source_icon.write_bytes(b"ico-v2-updated")
    reg.set_calls.clear()
    reg.notify_count = 0

    result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )

    expected_stable = (user_data / "icons" / "neo-file.ico").resolve()
    assert result.status == "registered"
    assert expected_stable.read_bytes() == b"ico-v2-updated"
    assert reg.set_calls == []
    assert reg.notify_count == 1


def test_respects_existing_other_application_or_user_choice_without_hijack(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    user_data = tmp_path / "user-data"
    _write_icon(app_core / "frontend-dist" / "neo-file.ico", b"ico-v1")

    other_prog_reg = FakeRegistryBackend({(wfa.CLASSES_EXT_SUBKEY, ""): "OtherVendor.NeoFile"})
    other_result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=other_prog_reg,
    )
    assert other_result.status == "skipped_owned_by_other"
    assert other_prog_reg.set_calls == []
    assert other_prog_reg.notify_count == 0

    user_choice_reg = FakeRegistryBackend({(wfa.USER_CHOICE_SUBKEY, "ProgId"): "Applications\\notepad.exe"})
    user_choice_result = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=user_choice_reg,
    )
    assert user_choice_result.status == "skipped_user_choice"
    assert user_choice_reg.set_calls == []
    assert user_choice_reg.notify_count == 0


def test_skips_non_windows_or_when_source_icon_missing(tmp_path: Path) -> None:
    app_core = tmp_path / "app-core"
    user_data = tmp_path / "user-data"
    reg = FakeRegistryBackend()

    non_win = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="linux",
        registry=reg,
    )
    assert non_win.status == "skipped_non_windows"

    missing_icon = wfa.ensure_neo_file_icon_registered(
        app_core_root=app_core,
        project_root=tmp_path,
        user_data_root=user_data,
        platform_name="win32",
        registry=reg,
    )
    assert missing_icon.status == "skipped_icon_missing"
    assert reg.set_calls == []
    assert reg.notify_count == 0


def test_extract_icon_file_path_parses_quoted_and_indexed_values() -> None:
    assert wfa._extract_icon_file_path(r'"C:\Program Files\NeoTTS\neo-file.ico",0') == Path(
        r"C:\Program Files\NeoTTS\neo-file.ico"
    )
    assert wfa._extract_icon_file_path(r"F:\neo-tts\frontend\public\neo-file.ico,0") == Path(
        r"F:\neo-tts\frontend\public\neo-file.ico"
    )
    assert wfa._extract_icon_file_path(r"F:\neo-tts\neo-file.ico") == Path(r"F:\neo-tts\neo-file.ico")
    assert wfa._extract_icon_file_path("") is None


def test_lifespan_helper_guards_pytest_and_swallows_registry_errors(monkeypatch, tmp_path: Path) -> None:
    called = 0

    def fake_register(**_kwargs):
        nonlocal called
        called += 1
        raise RuntimeError("registry denied")

    monkeypatch.setattr(lifespan, "ensure_neo_file_icon_registered", fake_register)
    settings = SimpleNamespace(
        app_core_root=tmp_path,
        project_root=tmp_path,
        user_data_root=tmp_path,
    )

    # pytest 默认设置 PYTEST_CURRENT_TEST，应该跳过
    lifespan._ensure_windows_neo_file_association(settings)
    assert called == 0

    # 设置禁用变量时同样跳过
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("NEO_TTS_DISABLE_FILE_ASSOC", "1")
    lifespan._ensure_windows_neo_file_association(settings)
    assert called == 0

    # 显式解除保护后应触发且异常不阻塞启动
    monkeypatch.delenv("NEO_TTS_DISABLE_FILE_ASSOC", raising=False)
    lifespan._ensure_windows_neo_file_association(settings)
    assert called == 1


def test_find_source_neo_icon_prefers_packaged_dist_then_dev_public_over_stale_dist(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    stale_dist = _write_icon(repo_root / "frontend" / "dist" / "neo-file.ico", b"stale-dist")
    fresh_public = _write_icon(repo_root / "frontend" / "public" / "neo-file.ico", b"fresh-public")

    assert wfa.find_source_neo_icon(app_core_root=repo_root, project_root=repo_root) == fresh_public.resolve()
    assert stale_dist.exists()

    packaged_dist = _write_icon(repo_root / "frontend-dist" / "neo-file.ico", b"packaged-dist")
    assert wfa.find_source_neo_icon(app_core_root=repo_root, project_root=repo_root) == packaged_dist.resolve()
