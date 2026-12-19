from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    DocumentSnapshot,
    EditableSegment,
    InitializeEditSessionRequest,
    VoiceBinding,
)
from backend.app.services.project_session_service import ProjectSessionService


class _FakeCatalog:
    def __init__(self, models: dict[str, object], presets: dict[tuple[str, str], object] | None = None) -> None:
        self._models = models
        self._presets = presets or {}

    def get_model(self, model_id: str) -> object:
        if model_id not in self._models:
            raise LookupError(model_id)
        return self._models[model_id]

    def get_preset(self, model_id: str, preset_id: str) -> object:
        if (model_id, preset_id) not in self._presets:
            raise LookupError((model_id, preset_id))
        return self._presets[(model_id, preset_id)]

    def list_presets(self, model_id: str) -> list[object]:
        return [preset for (mid, _), preset in self._presets.items() if mid == model_id]


def _setup_workspace_with_active_doc(tmp_path: Path, *, original_gpt_sha: str, original_sovits_sha: str):
    service = ProjectSessionService(user_data_root=tmp_path)
    root = service.create_workspace(project_id="proj-reassign", workspace_id="ws-reassign")
    repo = EditSessionRepository(project_root=root, db_file=root / "session.db")
    repo.initialize_schema()
    service.set_edit_session_repository(repo)

    original_rev = f"{original_gpt_sha}:{original_sovits_sha}"
    seg = EditableSegment(
        segment_id="seg-1",
        document_id="doc-reassign",
        order_key=0,
        text="你好。",
        text_language="zh",
        render_status="ready",
        render_asset_id="asset-seg-1",
    )
    binding = VoiceBinding(
        voice_binding_id="vb-default",
        scope="session",
        voice_id="preset-orig",
        model_key="model-orig",
        model_id="model-orig",
        model_revision=original_rev,
        preset_id="preset-orig",
        preset_revision="prev-1",
        sovits_path="/orig/s.pth",
        gpt_path="/orig/g.ckpt",
    )
    head = DocumentSnapshot(
        snapshot_id="snap-head",
        document_id="doc-reassign",
        snapshot_kind="head",
        document_version=1,
        segment_ids=[seg.segment_id],
        edge_ids=[],
        voice_bindings=[binding],
        default_voice_binding_id="vb-default",
        segments=[seg],
        edges=[],
    )
    baseline = head.model_copy(update={"snapshot_id": "snap-base", "snapshot_kind": "baseline"})
    repo.save_snapshot(baseline)
    repo.save_snapshot(head)
    repo.upsert_active_session(
        ActiveDocumentState(
            document_id="doc-reassign",
            session_status="ready",
            head_snapshot_id="snap-head",
            baseline_snapshot_id="snap-base",
            initialize_request=InitializeEditSessionRequest(
                raw_text="你好。",
                voice_id="preset-orig",
                model_id="model-orig",
                model_revision=original_rev,
                preset_id="preset-orig",
                preset_revision="prev-1",
            ),
        )
    )
    return service, repo


def test_reassign_model_incompatible_exact_and_compatible_smoke_flow(tmp_path: Path):
    gpt_orig = tmp_path / "orig.ckpt"
    sov_orig = tmp_path / "orig.pth"
    gpt_alt = tmp_path / "alt.ckpt"
    sov_alt = tmp_path / "alt.pth"
    for p, content in ((gpt_orig, b"g1"), (sov_orig, b"s1"), (gpt_alt, b"g2"), (sov_alt, b"s2")):
        p.write_bytes(content)

    orig_g_sha = "a" * 64
    orig_s_sha = "b" * 64
    alt_g_sha = "c" * 64
    alt_s_sha = "d" * 64

    service, repo = _setup_workspace_with_active_doc(
        tmp_path, original_gpt_sha=orig_g_sha, original_sovits_sha=orig_s_sha
    )
    catalog = _FakeCatalog(
        models={
            "model-v3": SimpleNamespace(
                model_id="model-v3",
                version_status="incompatible",
                model_version="v3",
                gpt_path_hint=str(gpt_alt),
                sovits_path_hint=str(sov_alt),
            ),
            "model-same-hash": SimpleNamespace(
                model_id="model-same-hash",
                version_status="supported",
                model_version="v2",
                model_revision=f"{orig_g_sha}:{orig_s_sha}",
                gpt_content_sha256=orig_g_sha,
                sovits_content_sha256=orig_s_sha,
                gpt_path_hint=str(gpt_orig),
                sovits_path_hint=str(sov_orig),
            ),
            "model-alt-v2": SimpleNamespace(
                model_id="model-alt-v2",
                version_status="supported",
                model_version="v2",
                model_revision=f"{alt_g_sha}:{alt_s_sha}",
                gpt_content_sha256=alt_g_sha,
                sovits_content_sha256=alt_s_sha,
                gpt_path_hint=str(gpt_alt),
                sovits_path_hint=str(sov_alt),
            ),
        },
        presets={
            ("model-same-hash", "preset-same"): SimpleNamespace(
                preset_id="preset-same", preset_revision="ps-1"
            ),
            ("model-alt-v2", "preset-alt"): SimpleNamespace(
                preset_id="preset-alt", preset_revision="pa-1"
            ),
        },
    )
    service.set_model_catalog(catalog)

    # 1. v3/v4 不兼容模型 -> 拒绝解锁，保持只读
    bad = service.reassign_model(model_id="model-v3")
    assert bad["ok"] is False
    assert bad["model_resolution_status"] == "incompatible"
    assert bad["capability"]["edit"] is False

    # 2. 同权重等价模型 -> exact 解锁，保持 ready
    exact = service.reassign_model(model_id="model-same-hash", preset_id="preset-same")
    assert exact["ok"] is True
    assert exact["model_resolution_status"] == "exact"
    assert exact["capability"]["edit"] is True
    assert exact["smoke_status"] == "not_required"
    head_exact = repo.get_snapshot("snap-head")
    assert head_exact.segments[0].render_status == "ready"

    # 3. 异哈希同构 v2 替换 -> replacement_compatible + 尝试性解锁 + pending + 保留旧基线/资产
    compat = service.reassign_model(model_id="model-alt-v2", preset_id="preset-alt")
    assert compat["ok"] is True
    assert compat["model_resolution_status"] == "replacement_compatible"
    assert compat["capability"]["edit"] is True
    assert compat["smoke_status"] == "pending"
    head_compat = repo.get_snapshot("snap-head")
    assert head_compat.segments[0].render_status == "pending"
    assert head_compat.segments[0].render_asset_id == "asset-seg-1"
    assert head_compat.voice_bindings[0].model_id == "model-alt-v2"
    assert head_compat.voice_bindings[0].model_revision == f"{alt_g_sha}:{alt_s_sha}"
    assert service.capability_for_status("replacement_compatible")["edit"] is False

    # 4. 冒烟验证成功 -> passed
    passed = service.verify_replacement_smoke()
    assert passed["ok"] is True
    assert passed["smoke_status"] == "passed"
    assert passed["capability"]["edit"] is True

    # 5. 冒烟验证失败 -> 回锁为 read_only_degraded 且诊断脱敏
    def _boom():
        raise RuntimeError("secret C:\\host\\internal\\stack")

    failed = service.verify_replacement_smoke(smoke_runner=_boom)
    assert failed["ok"] is False
    assert failed["model_resolution_status"] == "read_only_degraded"
    assert failed["smoke_status"] == "failed"
    assert failed["capability"]["edit"] is False
    assert "stack" not in failed["diagnostics"]["message"]


def test_reassign_model_http_routes(test_app_settings, tmp_path: Path):
    gpt = tmp_path / "m.ckpt"
    sov = tmp_path / "m.pth"
    gpt.write_bytes(b"ckpt")
    sov.write_bytes(b"pth")

    app = create_app(settings=test_app_settings)
    catalog = _FakeCatalog(
        models={
            "v2-demo": SimpleNamespace(
                model_id="v2-demo",
                version_status="supported",
                model_version="v2",
                model_revision=f"{'1' * 64}:{'2' * 64}",
                gpt_content_sha256="1" * 64,
                sovits_content_sha256="2" * 64,
                gpt_path_hint=str(gpt),
                sovits_path_hint=str(sov),
            )
        },
        presets={
            ("v2-demo", "p1"): SimpleNamespace(preset_id="p1", preset_revision="rev-p1"),
        },
    )
    with TestClient(app) as client:
        app.state.model_catalog = catalog
        resp = client.post(
            "/v1/projects/reassign-model",
            json={"model_id": "v2-demo", "preset_id": "p1"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["model_resolution_status"] == "replacement_compatible"

        smoke = client.post("/v1/projects/reassign-model/smoke")
        assert smoke.status_code == 200
        assert smoke.json()["smoke_status"] == "passed"
