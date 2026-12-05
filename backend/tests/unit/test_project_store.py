from __future__ import annotations

import sqlite3

import pytest

from backend.app.services.project_store import (
    NeoClosureError,
    NeoHashMismatchError,
    NeoStorageError,
    NeoUnsupportedVersionError,
    ProjectStore,
    sha256_bytes,
)


def payload(project_id: str = "p1") -> dict:
    blob = b"formal-audio"
    digest = sha256_bytes(blob)
    return {
        "project": {
            "project_id": project_id,
            "workspace_id": "w1",
            "head_snapshot_id": "s1",
            "draft_payload": {"draft_revision": 2},
            "model_identity": {"model_id": "m1", "model_revision": "r1", "preset_id": "m1:default", "preset_revision": "p1"},
        },
        "blobs": [{"sha256": digest, "data": blob}],
        "assets": [
            {
                "asset_id": "a1",
                "kind": "formal",
                "blob_sha256": digest,
                "byte_count": len(blob),
                "ready": 1,
            }
        ],
        "snapshots": [
            {
                "snapshot_id": "s1",
                "kind": "head",
                "config": {"default_voice_binding_id": "vb1", "voice_bindings": [{
                    "voice_binding_id": "vb1", "scope": "session", "voice_id": "v1", "model_key": "m1",
                    "model_id": "m1", "model_revision": "r1", "preset_id": "m1:default", "preset_revision": "p1",
                }]},
                "segments": [{"segment_id": "seg1", "text": {"value": "hello"}, "binding": {
                    "model_id": "m1", "model_revision": "r1", "preset_id": "m1:default", "preset_revision": "p1",
                }}],
            }
        ],
        "references": [],
        "asset_refs": [
            {
                "owner_type": "snapshot",
                "owner_id": "s1",
                "asset_id": "a1",
                "purpose": "formal",
            }
        ],
    }


def test_project_store_roundtrip_and_revision(tmp_path):
    store = ProjectStore(tmp_path / "sample.neo")
    revision = store.save(payload())
    assert revision == 1
    loaded = store.load()
    assert loaded["project"]["save_revision"] == 1
    assert loaded["project"]["head_snapshot_id"] == "s1"
    assert loaded["snapshots"][0]["segments"][0]["segment_id"] == "seg1"
    assert store.get_blob(loaded["blobs"][0]["sha256"]) == b"formal-audio"


def test_incremental_save_reuses_unchanged_blob_not_present_in_capture_delta(tmp_path):
    store = ProjectStore(tmp_path / "sample.neo")
    first = payload()
    assert store.save(first) == 1
    second = payload()
    second["project"]["draft_payload"] = {"draft_revision": 3}
    second["blobs"] = []

    assert store.save(second, expected_save_revision=1) == 2
    assert store.get_blob(first["assets"][0]["blob_sha256"]) == b"formal-audio"


def test_project_store_rejects_hash_mismatch(tmp_path):
    bad = payload()
    bad["blobs"][0]["sha256"] = "0" * 64
    with pytest.raises(NeoHashMismatchError):
        ProjectStore(tmp_path / "sample.neo").save(bad)


def test_project_store_rejects_ready_asset_without_blob(tmp_path):
    bad = payload()
    bad["assets"][0]["blob_sha256"] = "1" * 64
    with pytest.raises(NeoClosureError):
        ProjectStore(tmp_path / "sample.neo").save(bad)


def test_project_store_rejects_unknown_version(tmp_path):
    path = tmp_path / "sample.neo"
    ProjectStore(path).initialize(project_id="p1")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=99")
    with pytest.raises(NeoUnsupportedVersionError):
        ProjectStore(path)


def test_project_store_locks_delete_journal_mode(tmp_path):
    path = tmp_path / "delete-only.neo"
    store = ProjectStore(path)
    store.initialize(project_id="p1")
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    store.save(payload())
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    assert not path.with_name(f"{path.name}-wal").exists()
    assert not path.with_name(f"{path.name}-shm").exists()


def test_incremental_save_updates_project_id_for_project_owned_asset_refs(tmp_path):
    store = ProjectStore(tmp_path / "sample.neo")
    first = payload(project_id="workspace-temp")
    assert store.save(first) == 1

    second = payload(project_id="a25698ecfc8d49a9bf670533e3a1702c")
    second["asset_refs"].append(
        {
            "owner_type": "project",
            "owner_id": "a25698ecfc8d49a9bf670533e3a1702c",
            "asset_id": "a1",
            "purpose": "timeline",
        }
    )

    assert store.save(second, expected_save_revision=1) == 2
    loaded = store.load()
    assert loaded["project"]["project_id"] == "a25698ecfc8d49a9bf670533e3a1702c"
    assert ProjectStore.inspect_summary(tmp_path / "sample.neo")["project_id"] == "a25698ecfc8d49a9bf670533e3a1702c"


def test_inspect_summary_collects_full_search_text_beyond_first_two_segments(tmp_path):
    store = ProjectStore(tmp_path / "multi-seg.neo")
    multi_payload = payload()
    multi_payload["snapshots"][0]["segments"] = [
        {"segment_id": f"seg-{i}", "text": {"stem": f"第{i}段正文内容", "terminal_raw": "。"}}
        for i in range(1, 6)
    ]
    multi_payload["snapshots"][0]["segments"][4]["text"]["stem"] = "四季轮回尾段关键词"
    store.save(multi_payload)

    summary = ProjectStore.inspect_summary(tmp_path / "multi-seg.neo")

    assert summary["text_preview"] == "第1段正文内容。 第2段正文内容。"
    assert "四季轮回尾段关键词" in (summary["search_text"] or "")


def test_connection_creation_failure_is_classified(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "unopened.neo")

    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    with pytest.raises(NeoStorageError) as error:
        store.initialize(project_id="p1")
    assert isinstance(error.value.__cause__, sqlite3.OperationalError)


def test_save_constraint_failure_keeps_closure_error_and_existing_revision(tmp_path):
    store = ProjectStore(tmp_path / "constraint.neo")
    store.save(payload())
    with sqlite3.connect(store.path) as connection:
        connection.execute("""
            CREATE TRIGGER reject_project_update BEFORE UPDATE ON project
            BEGIN SELECT RAISE(ABORT, 'injected constraint failure'); END
        """)

    with pytest.raises(NeoClosureError, match="injected constraint failure"):
        store.save(payload(), expected_save_revision=1)

    assert store.read_save_revision() == 1
