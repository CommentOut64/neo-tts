from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    DocumentSnapshot,
    EditableSegment,
    InitializeEditSessionRequest,
)


def test_export_blocked_when_any_segment_is_pending_or_missing_asset(test_app_settings):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        repository = app.state.edit_session_repository
        pending_seg = EditableSegment(
            segment_id="seg-pending",
            document_id="doc-pending",
            order_key=1,
            text="未渲染段。",
            text_language="zh",
            render_status="pending",
            render_asset_id=None,
        )
        ready_seg = EditableSegment(
            segment_id="seg-ready",
            document_id="doc-pending",
            order_key=0,
            text="已渲染段。",
            text_language="zh",
            render_status="ready",
            render_asset_id="asset-ready-1",
        )
        snapshot = DocumentSnapshot(
            snapshot_id="snap-pending",
            document_id="doc-pending",
            snapshot_kind="head",
            document_version=2,
            timeline_manifest_id="timeline-2",
            segment_ids=[ready_seg.segment_id, pending_seg.segment_id],
            edge_ids=[],
            segments=[ready_seg, pending_seg],
            edges=[],
        )
        repository.save_snapshot(snapshot)
        repository.upsert_active_session(
            ActiveDocumentState(
                document_id="doc-pending",
                session_status="ready",
                head_snapshot_id="snap-pending",
                baseline_snapshot_id="snap-pending",
                initialize_request=InitializeEditSessionRequest(raw_text="已渲染段。未渲染段。", voice_id="demo"),
            )
        )

        export_dir = test_app_settings.edit_session_exports_dir / "blocked_export"
        resp = client.post(
            "/v1/edit-session/exports",
            json={
                "document_version": 2,
                "target_dir": str(export_dir),
                "audio": {"kind": "composition", "overwrite_policy": "fail"},
                "subtitle": {"enabled": False},
            },
        )
        assert resp.status_code == 409
        payload = resp.json()
        assert payload["code"] == "EXPORT_BLOCKED_PENDING_RENDER"
        assert payload["pending_segment_count"] == 1
