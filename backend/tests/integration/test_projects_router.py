from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.schemas.edit_session import RenderJobResponse
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore, sha256_bytes


def _payload(project_id: str = "p1") -> dict:
    blob = b"router-audio"
    digest = sha256_bytes(blob)
    return {
        "project": {"project_id": project_id, "workspace_id": "w1", "head_snapshot_id": "s1"},
        "blobs": [{"sha256": digest, "data": blob.decode()}],
        "assets": [{"asset_id": "a1", "kind": "formal", "blob_sha256": digest, "byte_count": len(blob), "ready": 1}],
        "snapshots": [{"snapshot_id": "s1", "kind": "head", "segments": [{"segment_id": "seg1", "text": {"value": "hello"}}]}],
        "references": [],
        "asset_refs": [{"owner_type": "snapshot", "owner_id": "s1", "asset_id": "a1", "purpose": "formal"}],
    }


def test_project_router_new_save_state(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        created = client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        assert created.status_code == 201
        assert created.json()["project_id"] == "p1"
        saved = client.post("/v1/projects/save", json={"payload": _payload()})
        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 1
        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["dirty"] is False


def test_project_router_first_save_initializes_workspace(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        saved = client.post("/v1/projects/save", json={"payload": _payload()})

        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 1
        assert saved.json()["project_id"] == "p1"
        assert saved.json()["workspace_id"]


def test_project_router_first_save_as_initializes_workspace(test_app_settings, tmp_path):
    application = create_app(settings=test_app_settings)
    target = tmp_path / "p1-copy.neo"
    with TestClient(application) as client:
        saved = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload(), "target": str(target)},
        )

        assert saved.status_code == 200
        assert saved.json()["save_revision"] == 0
        assert target.is_file()


def test_project_router_invalid_first_save_returns_validation_error(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        response = client.post("/v1/projects/save", json={"payload": {}})

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "PROJECT_INVALID_REQUEST"
        assert response.json()["workspace_id"] is None


def test_project_router_missing_required_fields_returns_stable_error_envelope(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        created = client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        assert created.status_code == 201

        response = client.post("/v1/projects/open", json={})

    assert response.status_code == 400
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == body["detail"]
    assert body["error"]["code"] == "PROJECT_INVALID_REQUEST"
    assert body["error"]["phase"] == "validation"
    assert body["error"]["retryable"] is False
    assert body["error"]["action"] == "fix_request"
    assert body["error"]["request_id"]


def test_project_router_invalid_capture_token_does_not_return_500(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        response = client.post(
            "/v1/projects/save",
            json={"payload": _payload(), "token": {"workspace_id": "w1"}},
            headers={"X-Request-ID": "test-project-request"},
        )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "PROJECT_INVALID_REQUEST"
    assert error["request_id"] == "test-project-request"


def test_project_router_nonzero_token_on_first_save_is_write_busy_not_storage_error(test_app_settings):
    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        response = client.post(
            "/v1/projects/save",
            json={
                "payload": _payload(),
                "token": {
                    "workspace_id": "stale-workspace",
                    "project_id": "p1",
                    "expected_save_revision": 3,
                },
            },
        )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "NEO_WRITE_BUSY"
    assert error["retryable"] is True
    assert error["action"] == "retry"


def test_save_survives_restart_same_file(tmp_path):
    user_data = tmp_path / "user-data"
    target = tmp_path / "visible" / "my-project.neo"

    first = ProjectSessionService(user_data_root=user_data)
    assert first.save(_payload(), target=target) == 1
    assert target.is_file()
    first_wid = first.workspace_id

    restarted = ProjectSessionService(user_data_root=user_data)
    assert restarted.workspace_id == first_wid
    assert restarted.target_path == target.resolve()
    token = restarted.capture_token({"project": {"project_id": "p1", "save_revision": 1}})
    assert restarted.save(_payload(), token) == 2

    assert ProjectStore(target).read_save_revision() == 2
    assert len(list((user_data / "workspaces").iterdir())) == 1


def test_readonly_save_rejected_423_and_capability_not_overwritten(test_app_settings, tmp_path):
    neo_path = tmp_path / "ro-project.neo"
    ro_payload = _payload()
    ro_payload["project"]["model_identity"] = {"model_id": "m1", "model_revision": "r1"}
    ProjectStore(neo_path).save(ro_payload)

    class MissingCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("missing model")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        application.state.model_catalog = MissingCatalog()
        opened = client.post("/v1/projects/open", json={"path": str(neo_path)})
        assert opened.status_code == 200
        assert opened.json()["capability"]["edit"] is False
        assert opened.json()["model_resolution_status"] == "read_only_degraded"

        tampered = _payload()
        tampered["project"]["model_resolution_status"] = "exact"
        rejected = client.post("/v1/projects/save", json={"payload": tampered})

        assert rejected.status_code == 423
        body = rejected.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "READ_ONLY_DEGRADED"
        assert body["capability"]["edit"] is False
        assert body["model_resolution_status"] == "read_only_degraded"
        assert application.state.project_session_service.current_capability["edit"] is False
        assert ProjectStore(neo_path).read_save_revision() == 1


def test_close_resets_readonly_capability(test_app_settings, tmp_path):
    neo_path = tmp_path / "ro-close.neo"
    ro_payload = _payload()
    ro_payload["project"]["model_identity"] = {"model_id": "m1", "model_revision": "r1"}
    ProjectStore(neo_path).save(ro_payload)

    class MissingCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("missing model")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        application.state.model_catalog = MissingCatalog()
        opened = client.post("/v1/projects/open", json={"path": str(neo_path)})
        assert opened.status_code == 200
        assert opened.json()["capability"]["edit"] is False

        closed = client.post("/v1/projects/close")
        assert closed.status_code == 200
        assert closed.json()["workspace_id"] is None
        assert closed.json()["target_path"] is None
        assert closed.json()["capability"]["edit"] is True
        assert closed.json()["model_resolution_status"] == "exact"

        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["workspace_id"] is None
        assert state.json()["capability"]["edit"] is True

    restarted = ProjectSessionService(user_data_root=test_app_settings.user_data_root)
    assert restarted.workspace_id is None


def test_open_rejects_active_job_and_rolls_back_on_error(test_app_settings, tmp_path):
    good_neo = tmp_path / "good.neo"
    ProjectStore(good_neo).save(_payload("good"))
    bad_neo = tmp_path / "bad.neo"
    bad_neo.write_bytes(b"not-a-sqlite-neo-file")

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        opened = client.post("/v1/projects/open", json={"path": str(good_neo)})
        assert opened.status_code == 200
        prev_wid = opened.json()["workspace_id"]
        prev_target = opened.json()["target_path"]

        runtime = application.state.edit_session_runtime
        runtime.start_job(RenderJobResponse(job_id="job-1", document_id="good", status="rendering"))
        blocked = client.post("/v1/projects/open", json={"path": str(good_neo)})
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "ACTIVE_JOB_CONFLICT"
        assert blocked.json()["workspace_id"] == prev_wid

        runtime.update_job("job-1", status="completed")
        failed = client.post("/v1/projects/open", json={"path": str(bad_neo)})
        assert failed.status_code == 422
        assert failed.json()["workspace_id"] == prev_wid
        assert failed.json()["target_path"] == prev_target

        repo = application.state.edit_session_repository
        active = repo.get_active_session()
        assert active is not None
        assert active.document_id == "good"
        assert len(list((test_app_settings.user_data_root / "workspaces").iterdir())) == 1


def test_save_as_overwriting_existing_target_increments_target_revision(test_app_settings, tmp_path):
    existing = tmp_path / "existing.neo"
    ProjectStore(existing).save(_payload("old"))
    assert ProjectStore(existing).read_save_revision() == 1

    application = create_app(settings=test_app_settings)
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        client.post("/v1/projects/save", json={"payload": _payload("p1")})
        saved_as = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload("p1"), "target": str(existing)},
        )
        assert saved_as.status_code == 200

    assert ProjectStore(existing).read_save_revision() == 2


def test_project_library_endpoints_end_to_end(test_app_settings, tmp_path):
    application = create_app(settings=test_app_settings)
    proj_a = test_app_settings.projects_dir / "ep-a.neo"
    proj_b = tmp_path / "outside" / "ep-b.neo"

    with TestClient(application) as client:
        # 1. GET /state 返回扩展字段
        initial_state = client.get("/v1/projects/state")
        assert initial_state.status_code == 200
        state_json = initial_state.json()
        assert state_json["display_name"] is None
        assert state_json["default_projects_dir"] == str(test_app_settings.projects_dir)
        assert state_json["show_welcome_on_clean_start"] is True

        # 2. save 与 save-as 自动记入 recent
        client.post("/v1/projects/new", json={"project_id": "p-a", "workspace_id": "w-a"})
        saved_a = client.post("/v1/projects/save", json={"payload": _payload("p-a"), "target": str(proj_a)})
        assert saved_a.status_code == 200
        assert saved_a.json()["display_name"] == "ep-a"

        saved_as_b = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload("p-a"), "target": str(proj_b)},
        )
        assert saved_as_b.status_code == 200

        recent_resp = client.get("/v1/projects/recent")
        assert recent_resp.status_code == 200
        recent_items = recent_resp.json()["items"]
        assert len(recent_items) == 2
        by_name = {item["name"]: item for item in recent_items}
        assert by_name["ep-a"]["is_active"] is True
        assert by_name["ep-a"]["source"] == "both"
        assert by_name["ep-a"]["last_action"] == "save"
        assert by_name["ep-b"]["is_active"] is False
        assert by_name["ep-b"]["source"] == "recent"
        assert by_name["ep-b"]["last_action"] == "save_as"

        # 3. close_project 不删除 recent 记录
        closed = client.post("/v1/projects/close")
        assert closed.status_code == 200
        assert closed.json()["display_name"] is None
        assert client.get("/v1/projects/recent").json()["total"] == 2

        # 4. open_project 自动刷新 recent 且 is_active 切换
        opened_b = client.post("/v1/projects/open", json={"path": str(proj_b)})
        assert opened_b.status_code == 200
        assert opened_b.json()["display_name"] == "ep-b"
        after_open = {item["name"]: item for item in client.get("/v1/projects/recent").json()["items"]}
        assert after_open["ep-b"]["is_active"] is True
        assert after_open["ep-b"]["last_action"] == "open"
        assert after_open["ep-a"]["is_active"] is False

        # 5. pin 与 discover 联动
        pinned = client.patch("/v1/projects/recent/pin", json={"path": str(proj_a), "pinned": True})
        assert pinned.status_code == 200
        assert pinned.json()["pinned"] is True

        discovered = client.get("/v1/projects/discover")
        assert discovered.status_code == 200
        disc_json = discovered.json()
        assert disc_json["truncated"] is False
        assert [item["name"] for item in disc_json["items"]] == ["ep-a"]
        assert disc_json["items"][0]["pinned"] is True
        assert disc_json["items"][0]["source"] == "both"

        # 6. PUT /library-config 局部更新并生效
        extra_dir = tmp_path / "extra-projects"
        extra_dir.mkdir()
        updated_cfg = client.put(
            "/v1/projects/library-config",
            json={
                "scan_dirs": [str(extra_dir)],
                "scan_depth": 2,
                "show_welcome_on_clean_start": False,
            },
        )
        assert updated_cfg.status_code == 200
        assert updated_cfg.json()["scan_depth"] == 2
        assert updated_cfg.json()["show_welcome_on_clean_start"] is False
        assert str(extra_dir.resolve()) in updated_cfg.json()["scan_dirs"]
        assert client.get("/v1/projects/state").json()["show_welcome_on_clean_start"] is False

        # 7. DELETE /recent 支持移除单条，且不删磁盘文件
        removed = client.request("DELETE", "/v1/projects/recent", json={"path": str(proj_a)})
        assert removed.status_code == 200
        assert removed.json()["removed_count"] == 1
        assert proj_a.is_file()


def test_project_library_router_errors_and_record_recent_isolation(test_app_settings, tmp_path, monkeypatch):
    application = create_app(settings=test_app_settings)
    proj = tmp_path / "isolated.neo"
    with TestClient(application) as client:
        # 错误码校验：404 LIBRARY_DIR_NOT_FOUND / 400 LIBRARY_DIR_INVALID / 404 RECENT_ITEM_NOT_FOUND
        missing_dir = client.get("/v1/projects/discover", params={"directory": str(tmp_path / "nope")})
        assert missing_dir.status_code == 404
        assert missing_dir.json()["ok"] is False
        assert missing_dir.json()["error"]["code"] == "LIBRARY_DIR_NOT_FOUND"

        invalid_depth = client.put("/v1/projects/library-config", json={"scan_depth": 9})
        assert invalid_depth.status_code == 400
        assert invalid_depth.json()["error"]["code"] == "LIBRARY_DIR_INVALID"

        missing_recent = client.request("DELETE", "/v1/projects/recent", json={"path": str(tmp_path / "absent.neo")})
        assert missing_recent.status_code == 404
        assert missing_recent.json()["error"]["code"] == "RECENT_ITEM_NOT_FOUND"

        # 模拟 record_recent 异常：save 与 open 必须依然成功返回 200 且不回滚
        def _boom(*args, **kwargs):
            raise RuntimeError("disk full for recent json")

        monkeypatch.setattr(application.state.project_library_service, "record_recent", _boom)

        saved = client.post("/v1/projects/save", json={"payload": _payload("p-iso"), "target": str(proj)})
        assert saved.status_code == 200
        assert ProjectStore(proj).read_save_revision() == 1

        opened = client.post("/v1/projects/open", json={"path": str(proj)})
        assert opened.status_code == 200
        assert opened.json()["project_id"] == "p-iso"


def test_incremental_save_allows_project_id_transition_with_project_asset_ref(test_app_settings, tmp_path):
    application = create_app(settings=test_app_settings)
    proj = tmp_path / "transition.neo"
    with TestClient(application) as client:
        first_saved = client.post(
            "/v1/projects/save",
            json={"payload": _payload("workspace-temp"), "target": str(proj)},
        )
        assert first_saved.status_code == 200
        assert first_saved.json()["save_revision"] == 1

        next_payload = _payload("a25698ecfc8d49a9bf670533e3a1702c")
        next_payload["asset_refs"].append(
            {
                "owner_type": "project",
                "owner_id": "a25698ecfc8d49a9bf670533e3a1702c",
                "asset_id": "a1",
                "purpose": "timeline",
            }
        )
        second_saved = client.post(
            "/v1/projects/save",
            json={"payload": next_payload, "target": str(proj)},
        )
        assert second_saved.status_code == 200
        assert second_saved.json()["save_revision"] == 2

        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["project_id"] == "a25698ecfc8d49a9bf670533e3a1702c"
        assert ProjectStore(proj).load()["project"]["project_id"] == "a25698ecfc8d49a9bf670533e3a1702c"


def test_save_as_bind_target_switches_active_project_in_router(test_app_settings, tmp_path):
    application = create_app(settings=test_app_settings)
    alpha = tmp_path / "alpha.neo"
    beta = tmp_path / "用户命名工程.neo"
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p1", "workspace_id": "w1"})
        saved = client.post("/v1/projects/save", json={"payload": _payload("p1"), "target": str(alpha)})
        assert saved.status_code == 200
        assert saved.json()["display_name"] == "alpha"

        saved_as = client.post(
            "/v1/projects/save-as",
            json={"payload": _payload("p1"), "target": str(beta), "bind_target": True},
        )
        assert saved_as.status_code == 200
        assert saved_as.json()["target_path"] == str(beta.resolve())
        assert saved_as.json()["display_name"] == "用户命名工程"
        assert saved_as.json()["save_revision"] == 1

        state = client.get("/v1/projects/state")
        assert state.status_code == 200
        assert state.json()["display_name"] == "用户命名工程"
        assert state.json()["target_path"] == str(beta.resolve())

        saved_again = client.post("/v1/projects/save", json={"payload": _payload("p1")})
        assert saved_again.status_code == 200
        assert saved_again.json()["save_revision"] == 2
        assert ProjectStore(alpha).read_save_revision() == 1
        assert ProjectStore(beta).read_save_revision() == 2


def test_delete_project_file_endpoint_blocks_active_and_removes_closed_project(
    test_app_settings,
    tmp_path,
    monkeypatch,
):
    from backend.app.services import project_library_service as pls

    def _fake_recycle(path: Path) -> bool:
        path.unlink()
        return True

    monkeypatch.setattr(pls, "_move_file_to_recycle_bin", _fake_recycle)

    application = create_app(settings=test_app_settings)
    proj = test_app_settings.projects_dir / "removable.neo"
    with TestClient(application) as client:
        client.post("/v1/projects/new", json={"project_id": "p-rem", "workspace_id": "w-rem"})
        saved = client.post("/v1/projects/save", json={"payload": _payload("p-rem"), "target": str(proj)})
        assert saved.status_code == 200

        # 当前打开的工程禁止删除
        blocked = client.request("DELETE", "/v1/projects/file", json={"path": str(proj)})
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "NEO_WRITE_BUSY"
        assert proj.is_file()

        # 关闭后删除，discover 与 recent 立即不包含该项目，且不能再打开
        closed = client.post("/v1/projects/close")
        assert closed.status_code == 200

        deleted = client.request("DELETE", "/v1/projects/file", json={"path": str(proj)})
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert deleted.json()["recycled"] is True
        assert not proj.exists()

        discovered = client.get("/v1/projects/discover")
        assert discovered.status_code == 200
        assert [item["name"] for item in discovered.json()["items"]] == []

        recent = client.get("/v1/projects/recent")
        assert recent.status_code == 200
        assert [item["name"] for item in recent.json()["items"]] == []

        reopen = client.post("/v1/projects/open", json={"path": str(proj)})
        assert reopen.status_code in {400, 404}
