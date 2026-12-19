from __future__ import annotations

from pathlib import Path

from backend.app.schemas.preferences import (
    AppPreferencesUpdate,
    ExportFileNamingRule,
    ExportNamingRules,
    ProjectNamingRule,
)
from backend.app.services.app_preferences_service import (
    AppPreferencesService,
    resolve_export_base_name,
    suggest_project_name,
)


def test_defaults_are_stable_and_persisted(tmp_path: Path) -> None:
    service = AppPreferencesService(user_data_root=tmp_path)
    doc = service.get()
    assert doc.text_defaults.soft_max_chars == 60
    assert doc.project_naming.mode == "source_text"
    assert doc.export_naming.wav.mode == "current"

    service = AppPreferencesService(user_data_root=tmp_path)
    assert service.get().text_defaults.hard_max_chars == 100


def test_update_text_and_naming_rules_round_trip(tmp_path: Path) -> None:
    service = AppPreferencesService(user_data_root=tmp_path)
    service.update(
        AppPreferencesUpdate(
            text_defaults={
                "text_language": "ja",
                "soft_max_chars": 42,
                "hard_max_chars": 88,
                "merge_short_within_line": True,
            },
            project_naming=ProjectNamingRule(
                mode="fixed_counter",
                fixed_name="旁白",
                counter_padding=2,
            ),
            export_naming=ExportNamingRules(
                wav=ExportFileNamingRule(
                    mode="fixed_counter",
                    fixed_name="音频",
                    counter_padding=2,
                ),
                srt=ExportFileNamingRule(
                    mode="fixed_counter",
                    fixed_name="字幕",
                    counter_padding=3,
                ),
            ),
        )
    )
    reloaded = AppPreferencesService(user_data_root=tmp_path).get()
    assert reloaded.text_defaults.text_language == "ja"
    assert reloaded.text_defaults.merge_short_within_line is True
    assert reloaded.project_naming.fixed_name == "旁白"
    assert reloaded.export_naming.srt.counter_padding == 3


def test_project_name_source_text_and_fixed_counter(tmp_path: Path) -> None:
    assert suggest_project_name(
        target_dir=str(tmp_path),
        source_text="\n  第一行：旁白 / 测试  \n第二行",
        rule=ProjectNamingRule(mode="source_text"),
    ) == "第一行：旁白 测试.neo"
    (tmp_path / "旁白-01.neo").write_text("x", encoding="utf-8")
    (tmp_path / "旁白-02.neo").write_text("x", encoding="utf-8")
    assert suggest_project_name(
        target_dir=str(tmp_path),
        source_text="忽略",
        rule=ProjectNamingRule(mode="fixed_counter", fixed_name="旁白"),
    ) == "旁白-03.neo"


def test_export_naming_independent_wav_srt(tmp_path: Path) -> None:
    (tmp_path / "配音-01.wav").write_text("x", encoding="utf-8")
    wav = resolve_export_base_name(
        target_dir=tmp_path,
        rule=ExportFileNamingRule(mode="fixed_counter", fixed_name="配音"),
        timestamp_name="neo-tts-export-20260101-000000-000",
        suffix=".wav",
    )
    srt = resolve_export_base_name(
        target_dir=tmp_path,
        rule=ExportFileNamingRule(mode="fixed_counter", fixed_name="字幕"),
        timestamp_name="neo-tts-export-20260101-000000-000",
        suffix=".srt",
    )
    assert wav == "配音-02"
    assert srt == "字幕-01"
