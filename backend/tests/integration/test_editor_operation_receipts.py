import asyncio
import threading
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.main import create_app
from backend.app.schemas.edit_session import EditorOperationReceipt
from backend.tests.integration.test_edit_session_router import FakeEditableInferenceBackend


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Condition not met before timeout.")


def test_operation_receipt_replay_conflict_and_resolve_seal(test_app_settings):
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(FakeEditableInferenceBackend())
    with TestClient(app) as client:
        # 1. 空会话也可查询不存在的回执 -> 404
        missing_id = uuid4().hex
        assert client.get(f"/v1/edit-session/operations/{missing_id}").status_code == 404

        # 2. 初始化带回执并检查修订递增
        init_req_id = uuid4().hex
        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。", "voice_id": "demo"},
            headers={
                "X-Client-Request-Id": init_req_id,
                "X-Expected-State-Revision": "0",
            },
        )
        assert init.status_code == 202
        assert init.headers.get("X-Client-Request-Id") == init_req_id
        rev_after_init = int(init.headers["X-State-Revision"])
        assert rev_after_init >= 1
        job_id = init.json()["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")

        # 回执在作业终态自动收敛为 finished
        init_receipt = client.get(f"/v1/edit-session/operations/{init_req_id}").json()
        assert init_receipt["status"] == "finished"
        assert init_receipt["outcome"] == "completed"
        assert init_receipt["committed"] is True
        assert init_receipt["job_id"] == job_id

        state = client.get("/v1/edit-session/editor-state").json()
        assert state["state_revision"] == rev_after_init
        doc_id = state["document_id"]
        doc_ver = state["document_version"]
        seg1_id = state["segments"][0]["segment_id"]

        # 3. apply-changes 插入新段：持久化精确 id_mapping，同 ID 同正文重放不重复执行
        apply_req_id = uuid4().hex
        apply_body = {
            "document_id": doc_id,
            "base_document_version": doc_ver,
            "segment_ops": [
                {
                    "op": "insert",
                    "local_id": "local-new-1",
                    "after_id": seg1_id,
                    "text": "插入的中间句。",
                    "text_language": "zh",
                }
            ],
            "trigger_render": True,
        }
        headers = {
            "X-Client-Request-Id": apply_req_id,
            "X-Expected-State-Revision": str(rev_after_init),
        }
        first_apply = client.post("/v1/edit-session/apply-changes", json=apply_body, headers=headers)
        assert first_apply.status_code == 200
        first_body = first_apply.json()
        assert "local-new-1" in first_body["id_mapping"]
        apply_job_id = first_body["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{apply_job_id}").json()["status"] == "completed")

        # 回执保存精确 id_mapping
        apply_receipt = client.get(f"/v1/edit-session/operations/{apply_req_id}").json()
        assert apply_receipt["status"] == "finished"
        assert apply_receipt["outcome"] == "completed"
        assert apply_receipt["id_mapping"] == first_body["id_mapping"]

        # 同 ID 同正文重放（即使文档版本已推进），返回原结果而不报错也不新建作业
        replay_apply = client.post("/v1/edit-session/apply-changes", json=apply_body, headers=headers)
        assert replay_apply.status_code == 200
        assert replay_apply.json()["id_mapping"] == first_body["id_mapping"]
        assert replay_apply.json()["job"]["job_id"] == apply_job_id

        # 同 ID 不同正文 -> 409 REQUEST_ID_CONFLICT
        conflict_body = {**apply_body, "history_label": "tampered"}
        conflict_resp = client.post("/v1/edit-session/apply-changes", json=conflict_body, headers=headers)
        assert conflict_resp.status_code == 409
        assert conflict_resp.json().get("code") == "REQUEST_ID_CONFLICT"

        # 原 POST 先到，resolve 返回已登记回执（绝不改写为 not_applied）
        resolved_existing = client.post(
            f"/v1/edit-session/operations/{apply_req_id}/resolve",
            json={
                "action": "apply_changes",
                "fingerprint": "any",
                "expected_state_revision": rev_after_init,
            },
        )
        assert resolved_existing.status_code == 200
        assert resolved_existing.json()["outcome"] == "completed"

        # 4. resolve 先到封口未登记请求，迟到 POST 必须被永久阻断
        sealed_req_id = uuid4().hex
        seal_resp = client.post(
            f"/v1/edit-session/operations/{sealed_req_id}/resolve",
            json={
                "action": "undo",
                "fingerprint": "placeholder-fp",
                "expected_state_revision": rev_after_init,
            },
        )
        assert seal_resp.status_code == 200
        assert seal_resp.json()["status"] == "finished"
        assert seal_resp.json()["outcome"] == "not_applied"
        assert seal_resp.json()["committed"] is False

        late_undo = client.post(
            "/v1/edit-session/undo",
            headers={
                "X-Client-Request-Id": sealed_req_id,
                "X-Expected-State-Revision": str(rev_after_init),
            },
        )
        assert late_undo.status_code == 409
        assert late_undo.json().get("code") in {"REQUEST_ALREADY_SEALED", "REQUEST_ID_CONFLICT"}


def test_state_revision_fencing_blocks_stale_requests_after_delete_and_project_switch(test_app_settings):
    app = create_app(settings=test_app_settings)
    app.state.editable_inference_gateway = EditableInferenceGateway(FakeEditableInferenceBackend())
    with TestClient(app) as client:
        # 新建工程并初始化会话
        new_proj_id = uuid4().hex
        p1 = client.post(
            "/v1/projects/new",
            json={},
            headers={"X-Client-Request-Id": new_proj_id, "X-Expected-State-Revision": "0"},
        )
        assert p1.status_code == 201
        rev1 = int(p1.headers["X-State-Revision"])
        assert rev1 >= 1

        # 同 ID 重放工程新建 -> 不推进修订
        p1_replay = client.post(
            "/v1/projects/new",
            json={},
            headers={"X-Client-Request-Id": new_proj_id, "X-Expected-State-Revision": "0"},
        )
        assert p1_replay.status_code == 201
        assert int(p1_replay.headers["X-State-Revision"]) == rev1

        init = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。", "voice_id": "demo"},
            headers={"X-Client-Request-Id": uuid4().hex, "X-Expected-State-Revision": str(rev1)},
        )
        assert init.status_code == 202
        rev2 = int(init.headers["X-State-Revision"])
        job_id = init.json()["job"]["job_id"]
        _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")
        state_before = client.get("/v1/edit-session/editor-state").json()

        # 结束会话推进修订，并保留回执元数据（clear 不清 editor_operations）
        del_req_id = uuid4().hex
        del_resp = client.delete(
            "/v1/edit-session",
            params={
                "document_id": state_before["document_id"],
                "base_document_version": state_before["document_version"],
            },
            headers={"X-Client-Request-Id": del_req_id, "X-Expected-State-Revision": str(rev2)},
        )
        assert del_resp.status_code == 204
        rev3 = int(del_resp.headers["X-State-Revision"])
        assert rev3 > rev2

        del_receipt = client.get(f"/v1/edit-session/operations/{del_req_id}").json()
        assert del_receipt["status"] == "finished"
        assert del_receipt["outcome"] == "applied"
        assert del_receipt["committed"] is True

        # 旧修订的迟到写请求必须被 409 STATE_REVISION_CONFLICT 阻断
        stale_apply = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "document_id": state_before["document_id"],
                "base_document_version": state_before["document_version"],
                "segment_ops": [],
            },
            headers={"X-Client-Request-Id": uuid4().hex, "X-Expected-State-Revision": str(rev2)},
        )
        assert stale_apply.status_code == 409
        assert stale_apply.json().get("code") == "STATE_REVISION_CONFLICT"


def test_startup_maintenance_reconciles_pending_operation_receipts(test_app_settings):
    app = create_app(settings=test_app_settings)
    with TestClient(app):
        repo = app.state.edit_session_repository
        orphan_id = uuid4().hex
        repo.upsert_operation_receipt(
            EditorOperationReceipt(
                client_request_id=orphan_id,
                action="apply_changes",
                fingerprint="orphan-fp",
                expected_state_revision=0,
                status="registered",
            )
        )
        asyncio.run(app.state.edit_session_maintenance_service.reconcile_on_startup())
        reconciled = repo.get_operation_receipt(orphan_id)
        assert reconciled is not None
        assert reconciled.status == "finished"
        assert reconciled.outcome == "not_applied"
        assert reconciled.committed is False
