import threading
import time

from fastapi.testclient import TestClient

from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.main import create_app
from backend.tests.integration.test_edit_session_router import FakeEditableInferenceBackend


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Condition not met before timeout.")


def test_editor_state_empty_session(test_app_settings):
    app = create_app(settings=test_app_settings)
    with TestClient(app) as client:
        resp = client.get("/v1/edit-session/editor-state")
        assert resp.status_code == 200
        body = resp.json()
        assert body["session_status"] == "empty"
        assert body["document_id"] is None
        assert body["document_version"] is None
        assert body["head_snapshot_id"] is None
        assert body["segments"] == []
        assert body["edges"] == []
        assert body["timeline"] is None
        assert body["checkpoint"] is None
        assert body["checkpoint_working_snapshot"] is None
        assert body["playback_coverage"] == "none"


def test_editor_state_ready_session_preserves_source_text_and_does_not_mutate_version(test_app_settings):
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(FakeEditableInferenceBackend())
    with TestClient(app) as client:
        raw_text = "第一段第一句。\n\n第二段第一句。第二段第二句。"
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": raw_text, "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")

        first = client.get("/v1/edit-session/editor-state")
        assert first.status_code == 200
        body = first.json()
        assert body["session_status"] == "ready"
        assert body["document_id"] is not None
        assert body["document_version"] == 1
        assert body["head_snapshot_id"] is not None
        assert body["snapshot"]["source_text"] == raw_text
        assert len(body["segments"]) == 3
        assert len(body["edges"]) == 2
        assert len(body["render_profiles"]) >= 1
        assert len(body["voice_bindings"]) >= 1
        assert body["timeline"] is not None
        assert body["timeline"]["document_version"] == body["document_version"]
        assert body["timeline"]["document_id"] == body["document_id"]
        assert body["checkpoint"] is None
        assert body["checkpoint_working_snapshot"] is None
        assert body["playback_coverage"] == "complete"

        # 重复读取不推进版本、不产生历史
        second = client.get("/v1/edit-session/editor-state").json()
        assert second["document_version"] == body["document_version"]
        assert second["history"] == body["history"]


def test_editor_state_returns_full_working_snapshot_for_paused_and_cancelled_partial(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(
        FakeEditableInferenceBackend(gate=gate, wait_timeout=None)
    )
    with TestClient(app) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。第三句。", "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        assert client.post(f"/v1/edit-session/render-jobs/{job_id}/pause").status_code == 200
        gate.set()
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "paused")

        resp = client.get("/v1/edit-session/editor-state")
        assert resp.status_code == 200
        body = resp.json()
        assert body["session_status"] == "ready"
        assert body["playback_coverage"] == "partial"
        assert len(body["segments"]) == 1  # 正式 head 仅含已完成前缀
        assert body["checkpoint"] is not None
        assert body["checkpoint"]["status"] == "paused"
        assert len(body["checkpoint"]["completed_segment_ids"]) == 1
        assert len(body["checkpoint"]["remaining_segment_ids"]) == 2

        working = body["checkpoint_working_snapshot"]
        assert working is not None
        assert working["snapshot_id"] == body["checkpoint"]["working_snapshot_id"]
        assert working["document_id"] == body["document_id"]
        assert working["document_version"] == body["document_version"]
        assert len(working["segments"]) == 3
        assert len(working["edges"]) == 2
        assert len(working["render_profiles"]) >= 1
        assert len(working["voice_bindings"]) >= 1
        assert [s["segment_id"] for s in working["segments"]] == (
            body["checkpoint"]["completed_segment_ids"] + body["checkpoint"]["remaining_segment_ids"]
        )


def test_editor_state_rejects_corrupt_checkpoint_working_snapshot(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(
        FakeEditableInferenceBackend(gate=gate, wait_timeout=None)
    )
    with TestClient(app) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。第三句。", "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        assert client.post(f"/v1/edit-session/render-jobs/{job_id}/pause").status_code == 200
        gate.set()
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "paused")

        # 人为破坏 checkpoint 的 working_snapshot_id，验证不会悄悄只返回前缀
        repo = app.state.edit_session_repository
        active = repo.get_active_session()
        assert active is not None
        cp = repo.get_latest_checkpoint(active.document_id)
        assert cp is not None
        broken_cp = cp.model_copy(update={"working_snapshot_id": "missing-working-snapshot"})
        repo.save_checkpoint(broken_cp)

        resp = client.get("/v1/edit-session/editor-state")
        assert resp.status_code == 409
        payload = resp.json()
        assert payload.get("code") == "CHECKPOINT_CORRUPT"


def test_materialize_checkpoint_commits_pending_head_clears_checkpoint_and_preserves_history_and_gc(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(
        FakeEditableInferenceBackend(gate=gate, wait_timeout=None)
    )
    with TestClient(app) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。第三句。", "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        assert client.post(f"/v1/edit-session/render-jobs/{job_id}/pause").status_code == 200
        gate.set()
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "paused")

        before_state = client.get("/v1/edit-session/editor-state").json()
        cp = before_state["checkpoint"]
        working = before_state["checkpoint_working_snapshot"]
        assert cp is not None and working is not None
        expected_seg_ids = [s["segment_id"] for s in working["segments"]]
        expected_profile_ids = [s["render_profile_id"] for s in working["segments"]]
        expected_binding_ids = [s["voice_binding_id"] for s in working["segments"]]
        completed_id = cp["completed_segment_ids"][0]
        completed_asset_id = before_state["segments"][0]["render_asset_id"]

        # 执行物化
        mat = client.post(
            f"/v1/edit-session/checkpoints/{cp['checkpoint_id']}/materialize",
            json={
                "document_id": cp["document_id"],
                "base_document_version": cp["document_version"],
                "working_snapshot_id": cp["working_snapshot_id"],
            },
        )
        assert mat.status_code == 200
        mat_body = mat.json()
        assert mat_body["document_id"] == cp["document_id"]
        assert mat_body["document_version"] == cp["document_version"] + 1
        assert mat_body["playback_coverage"] == "partial"
        assert mat_body["ready_segment_count"] == 1
        assert mat_body["pending_segment_count"] == 2
        assert mat_body["history"]["can_undo"] is True

        # 物化后一致读取：checkpoint 已清除，全部 3 段保留原 ID/顺序/配置引用
        after_state = client.get("/v1/edit-session/editor-state").json()
        assert after_state["checkpoint"] is None
        assert after_state["checkpoint_working_snapshot"] is None
        assert after_state["document_version"] == mat_body["document_version"]
        assert after_state["playback_coverage"] == "partial"
        assert after_state["timeline"] is not None
        assert after_state["timeline"]["document_version"] == mat_body["document_version"]
        assert len(after_state["timeline"]["segment_entries"]) == 1
        assert [s["segment_id"] for s in after_state["segments"]] == expected_seg_ids
        assert [s["render_profile_id"] for s in after_state["segments"]] == expected_profile_ids
        assert [s["voice_binding_id"] for s in after_state["segments"]] == expected_binding_ids
        assert after_state["segments"][0]["segment_id"] == completed_id
        assert after_state["segments"][0]["render_status"] == "ready"
        assert after_state["segments"][0]["render_asset_id"] == completed_asset_id
        assert after_state["segments"][1]["render_status"] == "pending"
        assert after_state["segments"][1]["render_asset_id"] is None
        assert after_state["segments"][2]["render_status"] == "pending"
        assert after_state["segments"][2]["render_asset_id"] is None

        # 重复物化必须被拒绝（checkpoint 已清除）
        dup = client.post(
            f"/v1/edit-session/checkpoints/{cp['checkpoint_id']}/materialize",
            json={
                "document_id": cp["document_id"],
                "base_document_version": cp["document_version"],
                "working_snapshot_id": cp["working_snapshot_id"],
            },
        )
        assert dup.status_code == 404

        # GC 根保护已完成音频资产
        refs = app.state.edit_session_repository.collect_referenced_asset_ids()
        assert completed_asset_id in refs.segment_asset_ids

        # Undo 再 Redo 不复活已删除的 checkpoint，且恢复 pending 状态与 partial timeline 一致
        undo_resp = client.post("/v1/edit-session/undo")
        assert undo_resp.status_code == 200
        undo_state = client.get("/v1/edit-session/editor-state").json()
        assert undo_state["checkpoint"] is None
        assert len(undo_state["segments"]) == 1

        redo_resp = client.post("/v1/edit-session/redo")
        assert redo_resp.status_code == 200
        redo_state = client.get("/v1/edit-session/editor-state").json()
        assert redo_state["checkpoint"] is None
        assert len(redo_state["segments"]) == 3
        assert redo_state["segments"][0]["render_status"] == "ready"
        assert redo_state["segments"][1]["render_status"] == "pending"
        assert redo_state["playback_coverage"] == "partial"


def test_materialize_checkpoint_rejects_mismatched_version_or_working_snapshot(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(
        FakeEditableInferenceBackend(gate=gate, wait_timeout=None)
    )
    with TestClient(app) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。第三句。", "voice_id": "demo"},
        )
        job_id = init.json()["job"]["job_id"]
        client.post(f"/v1/edit-session/render-jobs/{job_id}/pause")
        gate.set()
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "paused")

        cp = client.get("/v1/edit-session/editor-state").json()["checkpoint"]
        bad_ver = client.post(
            f"/v1/edit-session/checkpoints/{cp['checkpoint_id']}/materialize",
            json={
                "document_id": cp["document_id"],
                "base_document_version": cp["document_version"] + 99,
                "working_snapshot_id": cp["working_snapshot_id"],
            },
        )
        assert bad_ver.status_code == 409
        assert bad_ver.json().get("code") == "CHECKPOINT_CONFLICT"

        bad_work = client.post(
            f"/v1/edit-session/checkpoints/{cp['checkpoint_id']}/materialize",
            json={
                "document_id": cp["document_id"],
                "base_document_version": cp["document_version"],
                "working_snapshot_id": "wrong-working-id",
            },
        )
        assert bad_work.status_code == 409
        assert bad_work.json().get("code") == "CHECKPOINT_CONFLICT"


def test_apply_changes_edge_pause_updates_timeline_and_editor_state_without_409(test_app_settings):
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(FakeEditableInferenceBackend())
    with TestClient(app) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。", "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")

        state1 = client.get("/v1/edit-session/editor-state").json()
        seg1 = state1["segments"][0]["segment_id"]
        seg2 = state1["segments"][1]["segment_id"]

        # 1. trigger_render=False 同步提交也必须重标 timeline 版本，不触发 editor-state 409
        sync_resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "document_id": state1["document_id"],
                "base_document_version": state1["document_version"],
                "edge_patches": [{"left_id": seg1, "right_id": seg2, "pause_duration_seconds": 0.6}],
                "trigger_render": False,
            },
        )
        assert sync_resp.status_code == 200
        state2 = client.get("/v1/edit-session/editor-state")
        assert state2.status_code == 200
        body2 = state2.json()
        assert body2["document_version"] == state1["document_version"] + 1
        assert body2["timeline"]["document_version"] == body2["document_version"]

        # 2. trigger_render=True 纯停顿修改走 compose_only 快速合成新 timeline
        compose_resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "document_id": body2["document_id"],
                "base_document_version": body2["document_version"],
                "edge_patches": [{"left_id": seg1, "right_id": seg2, "pause_duration_seconds": 0.9}],
                "trigger_render": True,
            },
        )
        assert compose_resp.status_code == 200
        compose_job = compose_resp.json()["job"]
        assert compose_job is not None
        _wait_until(
            lambda: client.get(f"/v1/edit-session/render-jobs/{compose_job['job_id']}").json()["status"]
            == "completed"
        )
        state3 = client.get("/v1/edit-session/editor-state")
        assert state3.status_code == 200
        body3 = state3.json()
        assert body3["edges"][0]["pause_duration_seconds"] == 0.9
        assert body3["timeline"]["document_version"] == body3["document_version"]


def test_sync_fenced_apply_and_receipt_rollback_atomically_on_receipt_fault(test_app_settings):
    """R4 故障注入：同步业务提交与操作回执落盘同事务，写回执异常时业务快照与回执一起回滚。"""
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(FakeEditableInferenceBackend())
    with TestClient(app, raise_server_exceptions=False) as client:
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。", "voice_id": "demo"},
        )
        assert init.status_code == 202
        job_id = init.json()["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")

        state1 = client.get("/v1/edit-session/editor-state").json()
        seg1 = state1["segments"][0]["segment_id"]
        seg2 = state1["segments"][1]["segment_id"]
        original_pause = state1["edges"][0]["pause_duration_seconds"]

        repo = app.state.edit_session_repository
        orig_upsert = repo.upsert_operation_receipt

        def faulty_upsert(receipt):
            if receipt.client_request_id == "req-r4-fault" and receipt.status == "finished":
                raise RuntimeError("injected crash during receipt commit")
            return orig_upsert(receipt)

        repo.upsert_operation_receipt = faulty_upsert
        try:
            resp = client.post(
                "/v1/edit-session/apply-changes",
                headers={
                    "X-Client-Request-Id": "req-r4-fault",
                    "X-Expected-State-Revision": str(state1["state_revision"]),
                },
                json={
                    "document_id": state1["document_id"],
                    "base_document_version": state1["document_version"],
                    "edge_patches": [{"left_id": seg1, "right_id": seg2, "pause_duration_seconds": 0.77}],
                    "trigger_render": False,
                },
            )
            assert resp.status_code == 500
        finally:
            repo.upsert_operation_receipt = orig_upsert

        # 业务快照与操作回执必须一起回滚，绝不存在“快照已提交但无回执”的撕裂态
        after_state = client.get("/v1/edit-session/editor-state").json()
        assert after_state["document_version"] == state1["document_version"]
        assert after_state["edges"][0]["pause_duration_seconds"] == original_pause

        receipt_resp = client.get("/v1/edit-session/operations/req-r4-fault")
        assert receipt_resp.status_code == 404
