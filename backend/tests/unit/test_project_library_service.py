from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from backend.app.services.project_library_service import ProjectLibraryService
from backend.app.services.project_store import (
    ProjectLibraryDirInvalidError,
    ProjectLibraryDirNotFoundError,
    ProjectStore,
    RecentProjectNotFoundError,
    sha256_bytes,
)


def _sample_payload(
    project_id: str = "p-demo",
    *,
    segments: list[dict] | None = None,
    model_id: str = "neuro2",
    preset_id: str = "default",
) -> dict:
    blob = b"sample-audio-bytes"
    digest = sha256_bytes(blob)
    seg_list = segments if segments is not None else [
        {
            "segment_id": "seg-1",
            "text": {
                "stem": "欢迎收听本期节目",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
            },
        }
    ]
    return {
        "project": {
            "project_id": project_id,
            "workspace_id": "ws-demo",
            "head_snapshot_id": "snap-head",
            "model_identity": {"model_id": model_id, "preset_id": preset_id},
        },
        "blobs": [{"sha256": digest, "data": blob}],
        "assets": [
            {
                "asset_id": "asset-1",
                "kind": "formal",
                "blob_sha256": digest,
                "byte_count": len(blob),
                "ready": 1,
            }
        ],
        "snapshots": [
            {
                "snapshot_id": "snap-head",
                "kind": "head",
                "segments": seg_list,
            }
        ],
        "references": [],
        "asset_refs": [
            {
                "owner_type": "snapshot",
                "owner_id": "snap-head",
                "asset_id": "asset-1",
                "purpose": "formal",
            }
        ],
    }


def test_inspect_summary_reads_metadata_without_touching_blobs(tmp_path: Path):
    neo_path = tmp_path / "第一集 测试.neo"
    ProjectStore(neo_path).save(
        _sample_payload(
            segments=[
                {
                    "segment_id": "s1",
                    "text": {"stem": "第一句", "terminal_raw": "，", "terminal_closer_suffix": "”"},
                },
                {
                    "segment_id": "s2",
                    "text": {"stem": "第二句内容", "terminal_raw": "。", "terminal_closer_suffix": ""},
                },
            ]
        )
    )
    # 故意篡改 blobs 表内容为不匹配的垃圾字节；若 inspect_summary 触碰或校验 blobs 必定失败。
    with sqlite3.connect(neo_path) as conn:
        conn.execute("UPDATE blobs SET data = ?", (b"x",))
        conn.commit()

    summary = ProjectStore.inspect_summary(neo_path)

    assert summary["exists"] is True
    assert summary["health"] == "ok"
    assert summary["name"] == "第一集 测试"
    assert summary["file_name"] == "第一集 测试.neo"
    assert summary["project_id"] == "p-demo"
    assert summary["save_revision"] == 1
    assert summary["segment_count"] == 2
    assert summary["text_preview"] == "第一句，” 第二句内容。"
    assert summary["model_id"] == "neuro2"
    assert summary["preset_id"] == "default"
    assert summary["model_resolution_status"] == "exact"
    assert summary["file_size_bytes"] > 0
    assert summary["file_modified_at"] is not None


def test_inspect_summary_truncates_preview_and_supports_value_fallback(tmp_path: Path):
    long_text = "甲" * 70
    neo_path = tmp_path / "long.neo"
    ProjectStore(neo_path).save(
        _sample_payload(
            segments=[{"segment_id": "s1", "text": {"value": f"  {long_text}  "}}]
        )
    )

    summary = ProjectStore.inspect_summary(neo_path)

    assert summary["health"] == "ok"
    assert summary["text_preview"] == ("甲" * 60) + "…"


def test_inspect_summary_isolates_missing_corrupt_version_locked_and_symlink(tmp_path: Path):
    missing = ProjectStore.inspect_summary(tmp_path / "not_exists.neo")
    assert missing["exists"] is False
    assert missing["health"] == "missing"

    empty_file = tmp_path / "empty.neo"
    empty_file.write_bytes(b"")
    assert ProjectStore.inspect_summary(empty_file)["health"] == "corrupt"

    garbage = tmp_path / "garbage.neo"
    garbage.write_bytes(b"not-a-sqlite-file")
    assert ProjectStore.inspect_summary(garbage)["health"] == "corrupt"

    future = tmp_path / "future.neo"
    ProjectStore(future).initialize(project_id="p-future")
    with sqlite3.connect(future) as conn:
        conn.execute("PRAGMA user_version=99")
    assert ProjectStore.inspect_summary(future)["health"] == "unsupported_version"

    locked = tmp_path / "locked.neo"
    ProjectStore(locked).save(_sample_payload("p-locked"))
    lock_conn = sqlite3.connect(locked)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        assert ProjectStore.inspect_summary(locked, busy_timeout_ms=20)["health"] == "locked"
    finally:
        lock_conn.rollback()
        lock_conn.close()

    link_path = tmp_path / "link.neo"
    try:
        os.symlink(locked, link_path)
    except (OSError, NotImplementedError):
        pass
    else:
        assert ProjectStore.inspect_summary(link_path)["health"] == "invalid"


def test_recent_dedup_sorting_pinned_retention_and_corrupt_recovery(tmp_path: Path):
    user_data = tmp_path / "user-data"
    library = ProjectLibraryService(user_data_root=user_data, max_recent_items=3)

    p1 = tmp_path / "projects" / "ep1.neo"
    p2 = tmp_path / "projects" / "ep2.neo"
    p3 = tmp_path / "projects" / "ep3.neo"
    p4 = tmp_path / "projects" / "ep4.neo"
    for idx, p in enumerate((p1, p2, p3, p4), start=1):
        ProjectStore(p).save(_sample_payload(f"p-{idx}"))

    library.record_recent(p1, last_action="open")
    library.set_pinned(str(p1), True)
    library.record_recent(p2, last_action="save")
    library.record_recent(p3, last_action="save_as")
    # Windows 路径大小写变体去重，且不能丢失已有 pinned 状态
    alt_case_p1 = str(p1).upper() if os.name == "nt" else str(p1)
    library.record_recent(alt_case_p1, last_action="save")
    library.record_recent(p4, last_action="open")

    listed = library.list_recent()
    assert listed["total"] == 3
    names = [item["name"] for item in listed["items"]]
    assert names[0] == "ep1"
    assert listed["items"][0]["pinned"] is True
    assert listed["items"][0]["last_action"] == "save"
    # 淘汰最旧的非置顶 ep2，保留最新 ep4 与 ep3
    assert set(names) == {"ep1", "ep3", "ep4"}

    # recent_projects.json 损坏时安全降级为空列表
    library.recent_file.write_text("{corrupt-json", encoding="utf-8")
    degraded = library.list_recent()
    assert degraded["items"] == []
    assert degraded["total"] == 0


def test_remove_recent_and_clear_missing_do_not_delete_disk_files(tmp_path: Path):
    user_data = tmp_path / "user-data"
    library = ProjectLibraryService(user_data_root=user_data)

    keep_file = tmp_path / "keep.neo"
    gone_file = tmp_path / "gone.neo"
    ProjectStore(keep_file).save(_sample_payload("p-keep"))
    ProjectStore(gone_file).save(_sample_payload("p-gone"))

    library.record_recent(keep_file, last_action="open")
    library.record_recent(gone_file, last_action="open")
    gone_file.unlink()

    res = library.list_recent()
    assert res["missing_count"] == 1
    assert library.list_recent(include_missing=False)["total"] == 1

    cleared = library.remove_recent(remove_missing=True)
    assert cleared["removed_count"] == 1
    assert library.list_recent()["missing_count"] == 0

    removed_single = library.remove_recent(path=str(keep_file))
    assert removed_single["removed_count"] == 1
    assert keep_file.is_file()

    with pytest.raises(RecentProjectNotFoundError):
        library.remove_recent(path=str(keep_file))

    with pytest.raises(RecentProjectNotFoundError):
        library.set_pinned(str(tmp_path / "missing-nonexistent.neo"), True)


def test_discover_depth_filters_cache_invalidation_and_truncation(tmp_path: Path):
    user_data = tmp_path / "user-data"
    projects_dir = user_data / "projects"
    library = ProjectLibraryService(
        user_data_root=user_data,
        default_projects_dir=projects_dir,
        max_discover_items=2,
    )

    root_neo = projects_dir / "alpha.neo"
    partial_neo = projects_dir / "alpha.neo.partial"
    hidden_neo = projects_dir / ".hidden" / "secret.neo"
    depth2_neo = projects_dir / "series" / "beta.neo"
    depth3_neo = projects_dir / "series" / "nested" / "gamma.neo"

    ProjectStore(root_neo).save(_sample_payload("p-a", segments=[{"segment_id": "1", "text": {"stem": "第一集", "terminal_raw": "。"}}]))
    ProjectStore(partial_neo).save(_sample_payload("p-partial"))
    ProjectStore(hidden_neo).save(_sample_payload("p-hidden"))
    ProjectStore(depth2_neo).save(_sample_payload("p-b", segments=[{"segment_id": "1", "text": {"stem": "第二集", "terminal_raw": "。"}}]))
    ProjectStore(depth3_neo).save(_sample_payload("p-c"))

    library.record_recent(root_neo, last_action="save")

    # 深度 1 仅看到 alpha.neo，跳过 .partial 和子目录
    d1 = library.discover_projects(depth=1)
    assert [item["name"] for item in d1["items"]] == ["alpha"]
    assert d1["items"][0]["source"] == "both"
    assert d1["truncated"] is False

    # 深度 2 可发现 beta.neo，仍忽略深度 3 和隐藏目录
    d2 = library.discover_projects(depth=2, active_target_path=depth2_neo)
    assert [item["name"] for item in d2["items"]] == ["beta", "alpha"]
    assert d2["items"][0]["is_active"] is True
    assert d2["items"][0]["source"] == "discovered"

    # query 过滤
    filtered = library.discover_projects(depth=2, query="第二集")
    assert [item["name"] for item in filtered["items"]] == ["beta"]

    # 多段正文全文搜索（超出前两段预览范围）
    fulltext_neo = projects_dir / "fulltext.neo"
    ProjectStore(fulltext_neo).save(
        _sample_payload(
            "p-fulltext",
            segments=[
                {"segment_id": "s1", "text": {"stem": "第一句春天来了", "terminal_raw": "。"}},
                {"segment_id": "s2", "text": {"stem": "第二句夏天到了", "terminal_raw": "。"}},
                {"segment_id": "s3", "text": {"stem": "第三句秋天叶落", "terminal_raw": "。"}},
                {"segment_id": "s4", "text": {"stem": "第四句冬雪纷飞", "terminal_raw": "。"}},
                {"segment_id": "s5", "text": {"stem": "第五句四季轮回", "terminal_raw": "。"}},
            ],
        )
    )
    library._max_discover_items = 10
    fulltext_hits = library.discover_projects(depth=2, query="四季轮回")
    assert [item["name"] for item in fulltext_hits["items"]] == ["fulltext"]
    assert "四季轮回" not in (fulltext_hits["items"][0]["text_preview"] or "")
    assert "四季轮回" in (fulltext_hits["items"][0]["search_text"] or "")
    library._max_discover_items = 2

    # 超过 max_discover_items=2 时截断并标记 truncated=True
    extra_neo = projects_dir / "zeta.neo"
    ProjectStore(extra_neo).save(_sample_payload("p-z"))
    truncated_res = library.discover_projects(depth=2)
    assert len(truncated_res["items"]) == 2
    assert truncated_res["truncated"] is True

    # 更新内容（文件变化）后缓存自动失效，读取到新 save_revision
    ProjectStore(root_neo).save(_sample_payload("p-a"), expected_save_revision=1)
    refreshed = library.discover_projects(depth=1)
    alpha_item = next(item for item in refreshed["items"] if item["name"] == "alpha")
    assert alpha_item["save_revision"] == 2


def test_library_config_update_and_validation(tmp_path: Path):
    user_data = tmp_path / "user-data"
    library = ProjectLibraryService(user_data_root=user_data)

    initial = library.get_config()
    assert initial["scan_depth"] == 1
    assert initial["show_welcome_on_clean_start"] is True

    new_default = tmp_path / "custom-default"
    extra_dir = tmp_path / "extra-dir"
    extra_dir.mkdir()

    updated = library.update_config(
        default_projects_dir=str(new_default),
        scan_dirs=[str(extra_dir)],
        scan_depth=2,
        show_welcome_on_clean_start=False,
    )
    assert new_default.is_dir()
    assert updated["default_projects_dir"] == str(new_default.resolve())
    assert str(new_default.resolve()) in updated["scan_dirs"]
    assert str(extra_dir.resolve()) in updated["scan_dirs"]
    assert updated["scan_depth"] == 2
    assert updated["show_welcome_on_clean_start"] is False

    # 持久化检查
    raw = json.loads(library.config_file.read_text(encoding="utf-8"))
    assert raw["scan_depth"] == 2

    with pytest.raises(ProjectLibraryDirNotFoundError):
        library.update_config(scan_dirs=[str(tmp_path / "missing-dir")])

    file_not_dir = tmp_path / "file.txt"
    file_not_dir.write_text("hi", encoding="utf-8")
    with pytest.raises(ProjectLibraryDirInvalidError):
        library.update_config(default_projects_dir=str(file_not_dir))

    with pytest.raises(ProjectLibraryDirInvalidError):
        library.update_config(scan_depth=3)


def test_delete_project_file_recycles_file_and_clears_recent_and_discover(tmp_path: Path, monkeypatch):
    from backend.app.services import project_library_service as pls
    from backend.app.services.project_store import NeoWriteBusyError

    user_data = tmp_path / "user-data"
    projects_dir = user_data / "projects"
    library = ProjectLibraryService(user_data_root=user_data, default_projects_dir=projects_dir)

    target = projects_dir / "to-delete.neo"
    ProjectStore(target).save(_sample_payload("p-del"))
    library.record_recent(target, last_action="save")

    assert len(library.discover_projects(depth=1)["items"]) == 1
    assert len(library.list_recent()["items"]) == 1

    recycled_paths: list[Path] = []

    def _fake_recycle(path: Path) -> bool:
        recycled_paths.append(path)
        path.unlink()
        return True

    monkeypatch.setattr(pls, "_move_file_to_recycle_bin", _fake_recycle)

    # 正在打开的工程禁止删除
    with pytest.raises(NeoWriteBusyError):
        library.delete_project_file(str(target), active_target_path=target)
    assert target.is_file()

    # 关闭后可正常删除，并同步从 recent 和 discover 消失
    result = library.delete_project_file(str(target), active_target_path=None)
    assert result["ok"] is True
    assert result["deleted"] is True
    assert result["recycled"] is True
    assert result["removed_from_recent"] is True
    assert recycled_paths == [target.resolve()]
    assert not target.exists()
    assert library.discover_projects(depth=1)["items"] == []
    assert library.list_recent()["items"] == []

    # 再次删除不存在的文件抛 FileNotFoundError
    with pytest.raises(FileNotFoundError):
        library.delete_project_file(str(target))

    # 非 .neo 文件拒绝删除
    other = projects_dir / "note.txt"
    other.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError):
        library.delete_project_file(str(other))
    assert other.is_file()
