import json
import sqlite3

import pytest

from backend.app.core.exceptions import (
    ActiveRenderJobConflictError,
    EditSessionNotFoundError,
    ProjectReadOnlyError,
    SnapshotStateError,
)
from backend.app.schemas.edit_session import InitializeEditSessionRequest
from backend.app.services.render_planner import TargetedRenderPlan
from backend.tests.unit.test_render_job_service import _build_service


def _paused_service(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(raw_text="第一句。第二句。第三句。", voice_id="demo")
    )
    assert service.pause_job(accepted.job.job_id)
    service.run_initialize_job(accepted.job.job_id)
    checkpoint = service._checkpoint_service.get_current_checkpoint(accepted.job.document_id)
    assert checkpoint is not None and checkpoint.status == "paused"
    assert len(checkpoint.completed_segment_ids) == 1
    service._runtime.reset()
    with sqlite3.connect(tmp_path / "session.db") as connection:
        connection.execute("DELETE FROM render_jobs")
    return service, checkpoint


def test_resume_uses_portable_checkpoint_without_historical_job_and_preserves_completed_asset(tmp_path):
    service, checkpoint = _paused_service(tmp_path)
    before = service.get_head_snapshot().segments[0]
    assert service.get_job(checkpoint.job_id) is None

    accepted = service.create_resume_job(checkpoint.job_id)
    assert accepted.job.job_id != checkpoint.job_id
    with pytest.raises(ActiveRenderJobConflictError):
        service.create_resume_job(checkpoint.job_id)
    service.run_edit_job(accepted.job.job_id)

    assert service.get_job(accepted.job.job_id).status == "completed"
    head = service.get_head_snapshot()
    assert len(head.segments) == 3
    assert head.segments[0].render_asset_id == before.render_asset_id
    assert head.segments[0].render_version == before.render_version


@pytest.mark.parametrize("invalid", ["head", "version", "partition", "cursor", "asset", "corrupt_wav", "timeline", "block"])
def test_invalid_restored_checkpoint_is_rejected_without_starting_job(tmp_path, invalid):
    service, checkpoint = _paused_service(tmp_path)
    updates = {}
    if invalid == "head":
        updates["head_snapshot_id"] = "stale-head"
    elif invalid == "version":
        updates["document_version"] = checkpoint.document_version + 1
    elif invalid == "partition":
        updates["remaining_segment_ids"] = [checkpoint.completed_segment_ids[0]]
    elif invalid == "cursor":
        updates["next_segment_cursor"] = 0
    elif invalid in {"asset", "corrupt_wav"}:
        asset_dir = service._asset_store.segment_asset_path(service.get_head_snapshot().segments[0].render_asset_id)
        if invalid == "asset":
            (asset_dir / "audio.wav").unlink()
        else:
            (asset_dir / "audio.wav").write_bytes(b"invalid wav")
    elif invalid == "timeline":
        timeline_path = service._asset_store.timeline_manifest_path(checkpoint.timeline_manifest_id) / "manifest.json"
        payload = json.loads(timeline_path.read_text(encoding="utf-8"))
        payload["document_id"] = "foreign-document"
        timeline_path.write_text(json.dumps(payload), encoding="utf-8")
    elif invalid == "block":
        timeline = service._asset_store.load_timeline_manifest(checkpoint.timeline_manifest_id)
        block_path = service._asset_store.block_asset_path(timeline.block_entries[0].block_asset_id) / "metadata.json"
        payload = json.loads(block_path.read_text(encoding="utf-8"))
        payload["segment_ids"] = ["foreign-segment"]
        block_path.write_text(json.dumps(payload), encoding="utf-8")
    service._repository.save_checkpoint(checkpoint.model_copy(update=updates))

    with pytest.raises(SnapshotStateError):
        service.create_resume_job(checkpoint.job_id)
    assert not service._runtime.has_active_job()
    assert service._checkpoint_service.get_current_checkpoint(checkpoint.document_id) is not None


def test_read_only_checkpoint_does_not_unlock_resume(tmp_path):
    service, checkpoint = _paused_service(tmp_path)
    service._capability_provider = lambda: {"edit": False}
    with pytest.raises(ProjectReadOnlyError):
        service.create_resume_job(checkpoint.job_id)
    assert not service._runtime.has_active_job()


def test_cancelled_partial_does_not_unlock_resume(tmp_path):
    service, checkpoint = _paused_service(tmp_path)
    service._repository.save_checkpoint(checkpoint.model_copy(update={"status": "cancelled_partial", "resume_token": None}))
    with pytest.raises(EditSessionNotFoundError):
        service.create_resume_job(checkpoint.job_id)
    assert not service._runtime.has_active_job()


@pytest.mark.parametrize("invalid", ["foreign_document", "stale_version"])
def test_edit_planned_before_document_switch_or_head_change_is_not_enqueued(tmp_path, invalid):
    service, _ = _paused_service(tmp_path)
    head = service.get_head_snapshot()
    planned = head.model_copy(update={"document_version": head.document_version + 1})
    if invalid == "foreign_document":
        planned = planned.model_copy(update={"document_id": "previous-document"})
    else:
        planned = planned.model_copy(update={"document_version": head.document_version})
    with pytest.raises(SnapshotStateError):
        service._enqueue_edit_job(
            job_kind="segment_update", message="stale plan", snapshot=planned, impact=TargetedRenderPlan(),
        )
    assert not service._runtime.has_active_job()
    assert not service._queued_edit_jobs
