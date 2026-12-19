import asyncio
import json
import threading
import time

from fastapi.testclient import TestClient

from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.main import create_app
from backend.app.repositories.edit_session_repository import DEFAULT_HISTORY_MAX_DEPTH
from backend.app.services.edit_session_maintenance_service import EditSessionMaintenanceService
from backend.tests.integration.test_edit_session_router import FakeEditableInferenceBackend


class PhasedFakeBackend(FakeEditableInferenceBackend):
    def build_reference_context(
        self,
        resolved_context,
        *,
        progress_callback=None,
        should_cancel=None,
    ):
        if progress_callback is not None:
            progress_callback({"progress": 0.05, "phase": "loading_model", "message": "loading model weights"})
            progress_callback({"progress": 0.15, "phase": "preparing_reference", "message": "preparing reference audio"})
        return super().build_reference_context(
            resolved_context,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
        )


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("Condition not met before timeout.")


def _wait_job_completed(client: TestClient, job_id: str) -> dict:
    _wait_until(lambda: client.get(f"/v1/edit-session/render-jobs/{job_id}").json()["status"] == "completed")
    return client.get(f"/v1/edit-session/render-jobs/{job_id}").json()


def _init_ready(client: TestClient, raw_text: str = "第一句。第二句。") -> dict:
    resp = client.post(
        "/v1/edit-session/initialize",
        json={"raw_text": raw_text, "voice_id": "demo"},
    )
    assert resp.status_code == 202
    _wait_job_completed(client, resp.json()["job"]["job_id"])
    return client.get("/v1/edit-session/snapshot").json()


def _parse_sse_events(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    event_type = None
    data_lines: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            if event_type is not None and data_lines:
                events.append((event_type, json.loads("\n".join(data_lines))))
            event_type = None
            data_lines = []
            continue
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    if event_type is not None and data_lines:
        events.append((event_type, json.loads("\n".join(data_lines))))
    return events


def test_apply_changes_atomic_batch_and_local_id_mapping(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    backend = PhasedFakeBackend(gate=gate)
    app.state.editable_inference_gateway = EditableInferenceGateway(backend)

    with TestClient(app) as client:
        gate.set()
        snap = _init_ready(client)
        seg1_id = snap["segments"][0]["segment_id"]
        seg2_id = snap["segments"][1]["segment_id"]
        initial_calls = len(backend.segment_calls)
        assert initial_calls == 2

        resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": snap["document_version"],
                "segment_ops": [
                    {"op": "update", "segment_id": seg1_id, "text": "修改后的第一句。"},
                    {"op": "delete", "segment_id": seg2_id},
                    {
                        "op": "insert",
                        "local_id": "local-seg-new",
                        "after_id": seg1_id,
                        "text": "新增的第三句。",
                        "text_language": "zh",
                    },
                ],
                "ordered_ids": ["local-seg-new", seg1_id],
                "edge_patches": [
                    {
                        "left_id": "local-seg-new",
                        "right_id": seg1_id,
                        "pause_duration_seconds": 0.65,
                    }
                ],
                "default_config_patch": {
                    "render_profile": {"temperature": 0.9},
                },
                "trigger_render": True,
                "history_label": "批编辑重组",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["job"] is not None
        assert "local-seg-new" in body["id_mapping"]
        new_server_id = body["id_mapping"]["local-seg-new"]
        assert new_server_id != "local-seg-new"

        _wait_job_completed(client, body["job"]["job_id"])
        after = client.get("/v1/edit-session/snapshot").json()
        assert after["document_version"] == snap["document_version"] + 1
        assert [seg["segment_id"] for seg in after["segments"]] == [new_server_id, seg1_id]
        assert after["segments"][0]["text"] == "新增的第三句。"
        assert after["segments"][1]["text"] == "修改后的第一句。"
        assert len(after["edges"]) == 1
        assert after["edges"][0]["pause_duration_seconds"] == 0.65


def test_apply_changes_pause_only_commits_synchronously_without_segment_tts(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    backend = PhasedFakeBackend(gate=gate)
    app.state.editable_inference_gateway = EditableInferenceGateway(backend)

    with TestClient(app) as client:
        gate.set()
        snap = _init_ready(client)
        calls_before = len(backend.segment_calls)
        seg1_id = snap["segments"][0]["segment_id"]
        seg2_id = snap["segments"][1]["segment_id"]

        # 不触发渲染时直接单事务落盘返回 snapshot
        resp_sync = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": snap["document_version"],
                "edge_patches": [
                    {"left_id": seg1_id, "right_id": seg2_id, "pause_duration_seconds": 0.85}
                ],
                "trigger_render": False,
            },
        )
        assert resp_sync.status_code == 200
        body_sync = resp_sync.json()
        assert body_sync["job"] is None
        assert body_sync["snapshot"] is not None
        assert body_sync["snapshot"]["document_version"] == snap["document_version"] + 1
        assert body_sync["snapshot"]["edges"][0]["pause_duration_seconds"] == 0.85
        assert len(backend.segment_calls) == calls_before

        # 触发渲染时走 compose_only，不重推任何段音频
        resp_compose = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": body_sync["snapshot"]["document_version"],
                "edge_patches": [
                    {"left_id": seg1_id, "right_id": seg2_id, "pause_duration_seconds": 0.55}
                ],
                "trigger_render": True,
            },
        )
        assert resp_compose.status_code == 200
        if resp_compose.json()["job"] is not None:
            _wait_job_completed(client, resp_compose.json()["job"]["job_id"])
        after_compose = client.get("/v1/edit-session/snapshot").json()
        assert after_compose["edges"][0]["pause_duration_seconds"] == 0.55
        assert len(backend.segment_calls) == calls_before


def test_apply_changes_conflicts_and_readonly_block(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    backend = FakeEditableInferenceBackend(gate=gate, wait_timeout=5.0)
    app.state.editable_inference_gateway = EditableInferenceGateway(backend)

    with TestClient(app) as client:
        gate.set()
        snap = _init_ready(client)

        # 版本冲突 -> 409
        stale = client.post(
            "/v1/edit-session/apply-changes",
            json={"base_document_version": snap["document_version"] + 99, "segment_ops": []},
        )
        assert stale.status_code == 409

        # 只读锁定 -> 423
        project_service = app.state.project_session_service
        original_cap = dict(project_service.current_capability)
        project_service.current_capability = {**original_cap, "edit": False, "render": False}
        locked = client.post(
            "/v1/edit-session/apply-changes",
            json={"base_document_version": snap["document_version"], "segment_ops": []},
        )
        assert locked.status_code == 423
        project_service.current_capability = original_cap

        # 活动作业互斥 -> 409
        gate.clear()
        seg1_id = snap["segments"][0]["segment_id"]
        job_resp = client.post(
            f"/v1/edit-session/segments/{seg1_id}/rerender",
        )
        assert job_resp.status_code == 202
        assert backend.render_started.wait(timeout=2.0)

        busy = client.post(
            "/v1/edit-session/apply-changes",
            json={"base_document_version": snap["document_version"], "segment_ops": []},
        )
        assert busy.status_code == 409
        gate.set()
        _wait_job_completed(client, job_resp.json()["job"]["job_id"])


def test_undo_redo_zero_rerender_truncation_fifo_gc_and_neo_exclusion(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    backend = PhasedFakeBackend(gate=gate)
    app.state.editable_inference_gateway = EditableInferenceGateway(backend)

    with TestClient(app) as client:
        gate.set()
        snap0 = _init_ready(client, raw_text="第一句。第二句。")
        seg1_id = snap0["segments"][0]["segment_id"]
        seg2_id = snap0["segments"][1]["segment_id"]
        seg2_asset_id = snap0["segments"][1]["render_asset_id"]
        assert snap0["history"]["can_undo"] is False
        assert snap0["history"]["depth"] == 1

        # 第 1 步修改：同步删除第二句，生成第 2 个历史节点
        del_resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": snap0["document_version"],
                "segment_ops": [{"op": "delete", "segment_id": seg2_id}],
                "trigger_render": False,
            },
        )
        assert del_resp.status_code == 200
        snap1 = client.get("/v1/edit-session/snapshot").json()
        assert len(snap1["segments"]) == 1
        assert snap1["history"]["can_undo"] is True
        assert snap1["history"]["can_redo"] is False

        calls_before_undo = len(backend.segment_calls)
        undo_resp = client.post("/v1/edit-session/undo")
        assert undo_resp.status_code == 200
        undone = undo_resp.json()
        assert len(undone["segments"]) == 2
        assert undone["segments"][1]["render_asset_id"] == seg2_asset_id
        assert undone["history"]["can_undo"] is False
        assert undone["history"]["can_redo"] is True
        # 零重推理保证
        assert len(backend.segment_calls) == calls_before_undo

        redo_resp = client.post("/v1/edit-session/redo")
        assert redo_resp.status_code == 200
        redone = redo_resp.json()
        assert len(redone["segments"]) == 1
        assert redone["history"]["can_undo"] is True
        assert redone["history"]["can_redo"] is False
        assert len(backend.segment_calls) == calls_before_undo

        # 先 undo 回到第 0 步，再新建一个停顿改动应截断 redo 分支
        assert client.post("/v1/edit-session/undo").status_code == 200
        cur = client.get("/v1/edit-session/snapshot").json()
        branch_resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": cur["document_version"],
                "edge_patches": [
                    {"left_id": seg1_id, "right_id": seg2_id, "pause_duration_seconds": 0.45}
                ],
                "trigger_render": False,
            },
        )
        assert branch_resp.status_code == 200
        branched = branch_resp.json()["snapshot"]
        assert branched["history"]["can_redo"] is False
        assert branched["history"]["depth"] == 2

        # 连续做 21 次修改让 history 达到 20 步上限 FIFO 淘汰
        version = branched["document_version"]
        for i in range(DEFAULT_HISTORY_MAX_DEPTH + 1):
            pause_val = round(0.30 + (i + 1) * 0.01, 2)
            step = client.post(
                "/v1/edit-session/apply-changes",
                json={
                    "base_document_version": version,
                    "edge_patches": [
                        {"left_id": seg1_id, "right_id": seg2_id, "pause_duration_seconds": pause_val}
                    ],
                    "trigger_render": False,
                },
            )
            assert step.status_code == 200
            version = step.json()["snapshot"]["document_version"]

        final_snap = client.get("/v1/edit-session/snapshot").json()
        assert final_snap["history"]["depth"] == DEFAULT_HISTORY_MAX_DEPTH
        repository = app.state.edit_session_repository
        referenced = repository.collect_referenced_asset_ids()
        assert final_snap["segments"][0]["render_asset_id"] in referenced.segment_asset_ids

        # GC sweep 不会删除仍在历史栈中的资产
        maintenance = EditSessionMaintenanceService(
            repository=repository,
            asset_store=app.state.edit_asset_store,
            runtime=app.state.edit_session_runtime,
        )
        protected_asset_id = final_snap["segments"][0]["render_asset_id"]
        report = asyncio.run(maintenance.reconcile_on_startup())
        assert not any(protected_asset_id in str(p) for p in report.formal_gc_report.deleted_asset_paths)

        # .neo 存档导出不应打包 edit_history_entries 及非 head/baseline 历史中间快照
        live_state = app.state.project_session_service._augment_payload_from_edit_session(
            {"project": {"project_id": final_snap["document_id"]}}
        )
        assert "edit_history_entries" not in live_state
        snapshot_ids_in_neo = {item["snapshot_id"] for item in live_state["snapshots"]}
        history_entries = repository.list_history_entries(final_snap["document_id"])
        assert len(history_entries) == DEFAULT_HISTORY_MAX_DEPTH
        assert not ({entry.snapshot_id for entry in history_entries} <= snapshot_ids_in_neo)


def test_job_progress_sse_emits_phased_indeterminate_and_determinate_events(test_app_settings):
    gate = threading.Event()
    app = create_app(settings=test_app_settings)
    backend = PhasedFakeBackend(gate=gate)
    app.state.editable_inference_gateway = EditableInferenceGateway(backend)

    with TestClient(app) as client:
        gate.set()
        init_resp = client.post(
            "/v1/edit-session/initialize",
            json={"raw_text": "第一句。第二句。第三句。", "voice_id": "demo"},
        )
        assert init_resp.status_code == 202
        init_job_id = init_resp.json()["job"]["job_id"]
        _wait_job_completed(client, init_job_id)

        sse_init = client.get(f"/v1/edit-session/render-jobs/{init_job_id}/events")
        assert sse_init.status_code == 200
        init_events = _parse_sse_events(sse_init.text)
        init_progress_payloads = [payload for etype, payload in init_events if etype == "job_state_changed"]
        assert init_progress_payloads
        assert init_progress_payloads[-1]["status"] == "completed"
        assert init_progress_payloads[-1]["total_segments"] == 3
        assert init_progress_payloads[-1]["completed_segments"] == 3
        assert init_progress_payloads[-1]["stages"]["inference"]["completed"] == 3
        assert not any(etype == "job_progress" for etype, _ in init_events)

        # 重推理（apply-changes 入队后台作业）同样通过 job_state_changed 推送完整阶段状态
        snap = client.get("/v1/edit-session/snapshot").json()
        seg1_id = snap["segments"][0]["segment_id"]
        edit_resp = client.post(
            "/v1/edit-session/apply-changes",
            json={
                "base_document_version": snap["document_version"],
                "segment_ops": [{"op": "update", "segment_id": seg1_id, "text": "重推理后的文本。"}],
                "trigger_render": True,
            },
        )
        assert edit_resp.status_code == 200
        edit_job = edit_resp.json()["job"]
        assert edit_job is not None
        edit_job_id = edit_job["job_id"]
        _wait_job_completed(client, edit_job_id)

        sse_edit = client.get(f"/v1/edit-session/render-jobs/{edit_job_id}/events")
        assert sse_edit.status_code == 200
        edit_events = _parse_sse_events(sse_edit.text)
        edit_progress_payloads = [payload for etype, payload in edit_events if etype == "job_state_changed"]
        assert edit_progress_payloads
        phases = {item["phase"] for item in edit_progress_payloads}
        modes = {item["progress_mode"] for item in edit_progress_payloads}
        assert "rendering" in phases or "completed" in phases
        assert "determinate" in modes
        assert any(
            item.get("stages", {}).get("inference", {}).get("completed", 0) >= 1
            for item in edit_progress_payloads
        )
