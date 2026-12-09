import threading
import shutil
import time

import numpy as np
import pytest
import torch

from backend.app.schemas.edit_session import AppendSegmentsRequest, CheckpointState
from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.inference.types import InferenceCancelledError
from backend.app.inference.editable_types import (
    BoundaryAssetPayload,
    ReferenceContext,
    ResolvedRenderContext,
    SegmentRenderAssetPayload,
    build_boundary_asset_id,
)
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ReferenceBindingOverride,
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    InitializeEditSessionRequest,
    PreviewRequest,
    RenderProfile,
    ReorderSegmentsRequest,
    StandardizationPreviewRequest,
    SwapSegmentsRequest,
    UpdateEdgeRequest,
    UpdateSegmentRequest,
    VoiceBinding,
)
from backend.app.services.block_planner import BlockPlanner
from backend.app.schemas.voice import VoiceDefaults, VoiceProfile
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.edit_session_service import EditSessionService
from backend.app.services.render_job_service import RenderJobService, RenderPlan
from backend.app.services.reference_binding import build_binding_key
from runtime.gsv import RuntimeFailure
from runtime.gsv.errors import error_info


class _FakeVoiceService:
    def get_voice(self, voice_name: str) -> VoiceProfile:
        return VoiceProfile(
            name=voice_name,
            gpt_path="fake.ckpt",
            sovits_path="fake.pth",
            ref_audio="fake.wav",
            ref_text="参考文本",
            ref_lang="zh",
            defaults=VoiceDefaults(),
        )


class _FakeEditableBackend:
    def __init__(
        self,
        *,
        fail_render: bool = False,
        fail_boundary: bool = False,
        gate: threading.Event | None = None,
    ) -> None:
        self.fail_render = fail_render
        self.fail_boundary = fail_boundary
        self.gate = gate

    def build_reference_context(
        self,
        resolved_context: ResolvedRenderContext,
        *,
        progress_callback=None,
        should_cancel=None,
    ) -> ReferenceContext:
        if callable(progress_callback):
            progress_callback(
                {
                    "status": "preparing",
                    "progress": 0.5,
                    "message": "参考上下文准备中",
                }
            )
        return ReferenceContext(
            reference_context_id="ctx-1",
            voice_id=resolved_context.voice_id,
            model_id=resolved_context.model_key,
            reference_audio_path=resolved_context.reference_audio_path or "fake.wav",
            reference_text=resolved_context.reference_text or "参考文本。",
            reference_language=resolved_context.reference_language or "zh",
            reference_semantic_tokens=np.asarray([1, 2, 3], dtype=np.int64),
            reference_spectrogram=torch.ones((1, 3, 3), dtype=torch.float32),
            reference_speaker_embedding=torch.ones((1, 4), dtype=torch.float32),
            inference_config_fingerprint="fingerprint",
            inference_config={"margin_frame_count": 0, "speed": resolved_context.speed},
        )

    def render_segment_base(self, segment, context, *, progress_callback=None, should_cancel=None) -> SegmentRenderAssetPayload:
        if callable(progress_callback):
            progress_callback(
                {
                    "status": "inferencing",
                    "progress": 0.5,
                    "message": f"正在推理段 {segment.order_key}",
                    "current_segment": 0,
                    "total_segments": 1,
                }
            )
        if self.gate is not None:
            self.gate.wait(timeout=2)
        if self.fail_render:
            raise RuntimeError("segment render failed")
        sample_count = 2 if context.inference_config.get("speed", 1.0) < 1.0 else 1
        base = np.asarray([segment.order_key / 10] * sample_count, dtype=np.float32)
        return SegmentRenderAssetPayload(
            render_asset_id=f"render-{segment.segment_id}",
            segment_id=segment.segment_id,
            render_version=1,
            semantic_tokens=[1, 2],
            phone_ids=[11, 12],
            decoder_frame_count=1,
            audio_sample_count=sample_count,
            left_margin_sample_count=0,
            core_sample_count=sample_count,
            right_margin_sample_count=0,
            left_margin_audio=np.zeros(0, dtype=np.float32),
            core_audio=base,
            right_margin_audio=np.zeros(0, dtype=np.float32),
            trace=None,
        )

    def render_boundary_asset(self, left_asset, right_asset, edge, context, *, should_cancel=None) -> BoundaryAssetPayload:
        del context
        if self.fail_boundary:
            raise RuntimeError("boundary render failed")
        return BoundaryAssetPayload(
            boundary_asset_id=build_boundary_asset_id(
                left_segment_id=left_asset.segment_id,
                left_render_version=left_asset.render_version,
                right_segment_id=right_asset.segment_id,
                right_render_version=right_asset.render_version,
                edge_version=edge.edge_version,
                boundary_strategy=edge.boundary_strategy,
            ),
            left_segment_id=left_asset.segment_id,
            left_render_version=left_asset.render_version,
            right_segment_id=right_asset.segment_id,
            right_render_version=right_asset.render_version,
            edge_version=edge.edge_version,
            boundary_strategy=edge.boundary_strategy,
            boundary_sample_count=1,
            boundary_audio=np.asarray([0.9], dtype=np.float32),
            trace=None,
        )


def _build_service(
    tmp_path,
    *,
    fail_render: bool = False,
    fail_boundary: bool = False,
    run_jobs_in_background: bool = False,
    gate=None,
    block_planner: BlockPlanner | None = None,
) -> RenderJobService:
    repository = EditSessionRepository(project_root=tmp_path, db_file=tmp_path / "session.db")
    repository.initialize_schema()
    asset_store = EditAssetStore(
        project_root=tmp_path,
        assets_dir=tmp_path / "assets",
        export_root=tmp_path / "exports",
        staging_ttl_seconds=60,
    )
    runtime = EditSessionRuntime()
    session_service = EditSessionService(
        repository=repository,
        asset_store=asset_store,
        runtime=runtime,
        voice_service=_FakeVoiceService(),
    )
    gateway = EditableInferenceGateway(
        _FakeEditableBackend(fail_render=fail_render, fail_boundary=fail_boundary, gate=gate)
    )
    return RenderJobService(
        repository=repository,
        asset_store=asset_store,
        runtime=runtime,
        session_service=session_service,
        gateway=gateway,
        block_planner=block_planner,
        run_jobs_in_background=run_jobs_in_background,
    )


def test_run_transaction_executes_prepare_render_compose_commit_in_order(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    steps: list[str] = []
    plan = object()

    monkeypatch.setattr(service, "_prepare", lambda value: steps.append(f"prepare:{id(value)}"))
    monkeypatch.setattr(service, "_render", lambda value: steps.append(f"render:{id(value)}"))
    monkeypatch.setattr(service, "_compose", lambda value: steps.append(f"compose:{id(value)}"))
    monkeypatch.setattr(service, "_commit", lambda value: steps.append(f"commit:{id(value)}"))

    service._run_transaction(plan)

    assert steps == [f"prepare:{id(plan)}", f"render:{id(plan)}", f"compose:{id(plan)}", f"commit:{id(plan)}"]


def test_run_initialize_job_commits_ready_session_and_snapshots(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()

    assert snapshot.session_status == "ready"
    assert snapshot.document_version == 1
    assert snapshot.total_segment_count == 2
    assert snapshot.total_edge_count == 1
    assert snapshot.ready_block_count == 1
    assert snapshot.composition_manifest_id is None


def test_run_initialize_job_single_segment_commits_formal_assets_timeline_and_changed_blocks(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)

    snapshot = service.get_head_snapshot()
    timeline = service._asset_store.load_timeline_manifest(snapshot.timeline_manifest_id)  # noqa: SLF001
    job = service.get_job(accepted.job.job_id)

    assert len(snapshot.segments) == 1
    assert snapshot.segments[0].render_asset_id is not None
    assert service._asset_store.segment_asset_path(snapshot.segments[0].render_asset_id).exists()  # noqa: SLF001
    assert len(timeline.segment_entries) == 1
    assert len(timeline.block_entries) == 1
    assert job is not None
    assert job.changed_block_asset_ids == [timeline.block_entries[0].block_asset_id]
    assert service._asset_store.block_asset_path(job.changed_block_asset_ids[0]).exists()  # noqa: SLF001


def test_build_default_configuration_writes_custom_reference_into_binding_override_map():
    render_profile, voice_binding = RenderJobService._build_default_configuration(  # noqa: SLF001
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
            model_id="model-a",
            reference_source="custom",
            reference_audio_path="custom.wav",
            reference_text="自定义参考",
            reference_language="ja",
        )
    )

    binding_key = build_binding_key(voice_id=voice_binding.voice_id, model_key=voice_binding.model_key)

    assert render_profile.reference_overrides_by_binding[binding_key].reference_audio_path == "custom.wav"
    assert render_profile.reference_audio_path is None
    assert render_profile.reference_text is None
    assert render_profile.reference_language is None


def test_initialize_request_noise_scale_enters_new_render_context():
    request = InitializeEditSessionRequest(
        raw_text="第一句。",
        voice_id="demo",
        noise_scale=0.48,
    )

    render_profile, _ = RenderJobService._build_default_configuration(request)  # noqa: SLF001
    resolved_context = RenderJobService._build_resolved_context_from_request(request)  # noqa: SLF001

    assert render_profile.noise_scale == 0.48
    assert resolved_context.noise_scale == 0.48


def test_get_segment_context_prefers_voice_preset_over_initialize_request_fallback(tmp_path):
    service = _build_service(tmp_path)
    snapshot = DocumentSnapshot(
        snapshot_id="head-1",
        document_id="doc-1",
        snapshot_kind="head",
        document_version=1,
        segments=[
            EditableSegment(
                segment_id="seg-1",
                document_id="doc-1",
                order_key=1,
                stem="第一句",
                text_language="zh",
                terminal_raw="。",
                terminal_closer_suffix="",
                terminal_source="original",
            )
        ],
        edges=[],
        groups=[],
        render_profiles=[
            RenderProfile(
                render_profile_id="profile-session",
                scope="session",
                name="session",
                reference_overrides_by_binding={},
            )
        ],
        voice_bindings=[
            VoiceBinding(
                voice_binding_id="binding-session",
                scope="session",
                voice_id="demo",
                model_key="gpt-sovits-v2",
            )
        ],
        default_render_profile_id="profile-session",
        default_voice_binding_id="binding-session",
    )
    plan = RenderPlan(
        job_id="job-1",
        job_kind="initialize",
        document_id="doc-1",
        request=InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
            reference_source="preset",
            reference_audio_path="request.wav",
            reference_text="请求参考",
            reference_language="en",
        ),
    )

    context = service._get_segment_context(  # noqa: SLF001
        plan=plan,
        snapshot=snapshot,
        segment=snapshot.segments[0],
    )

    assert context.reference_audio_path == "fake.wav"
    assert context.reference_text == "参考文本"
    assert context.reference_language == "zh"


def test_edit_prepare_uses_snapshot_reference_instead_of_rehydrated_request(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(raw_text="第一句。", voice_id="demo")
    )
    service.run_initialize_job(accepted.job.job_id)
    active_session = service._session_service.require_active_session()  # noqa: SLF001
    service._repository.upsert_active_session(  # noqa: SLF001
        active_session.model_copy(
            update={
                "initialize_request": InitializeEditSessionRequest(
                    raw_text="第一句。",
                    voice_id="demo",
                    reference_source="preset",
                )
            }
        )
    )
    captured_reference_paths: list[str] = []
    original_build = service._gateway.build_reference_context  # noqa: SLF001

    def capture_context(resolved_context, **kwargs):
        captured_reference_paths.append(resolved_context.reference_audio_path)
        return original_build(resolved_context, **kwargs)

    monkeypatch.setattr(service._gateway, "build_reference_context", capture_context)  # noqa: SLF001
    segment_id = service.get_head_snapshot().segments[0].segment_id
    edit_job = service.create_update_segment_job(
        segment_id,
        UpdateSegmentRequest(
            text_patch={
                "stem": "第一句修改后",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
                "terminal_source": "original",
            }
        ),
    )

    service.run_edit_job(edit_job.job.job_id)

    assert captured_reference_paths[0] == "fake.wav"
    assert service.get_job(edit_job.job.job_id).status == "completed"


def test_get_snapshot_source_text_prefers_initialize_request_raw_text(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。\n第二句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()

    assert snapshot.session_status == "ready"
    assert snapshot.source_text == "第一句。\n第二句。"


def test_collect_changed_segment_ids_detects_session_reference_asset_switch(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    head_snapshot = service._session_service.get_head_snapshot()  # noqa: SLF001
    binding_key = build_binding_key(voice_id="demo", model_key="gpt-sovits-v2")
    asset_a = service._session_service.create_session_reference_asset(  # noqa: SLF001
        filename="custom-a.wav",
        payload=b"RIFFcustom-a",
        binding_key=binding_key,
        reference_text="会话覆盖",
        reference_language="zh",
    )
    asset_b = service._session_service.create_session_reference_asset(  # noqa: SLF001
        filename="custom-b.wav",
        payload=b"RIFFcustom-b",
        binding_key=binding_key,
        reference_text="会话覆盖",
        reference_language="zh",
    )
    before_snapshot = head_snapshot.model_copy(
        deep=True,
        update={
            "render_profiles": [
                head_snapshot.render_profiles[0].model_copy(
                    deep=True,
                    update={
                        "reference_overrides_by_binding": {
                            binding_key: ReferenceBindingOverride(
                                session_reference_asset_id=asset_a.reference_asset_id,
                                reference_audio_path=asset_a.audio_path,
                                reference_text="会话覆盖",
                                reference_language="zh",
                            )
                        }
                    },
                )
            ]
        },
    )
    after_snapshot = before_snapshot.model_copy(
        deep=True,
        update={
            "render_profiles": [
                before_snapshot.render_profiles[0].model_copy(
                    deep=True,
                    update={
                        "reference_overrides_by_binding": {
                            binding_key: ReferenceBindingOverride(
                                session_reference_asset_id=asset_b.reference_asset_id,
                                reference_audio_path=asset_b.audio_path,
                                reference_text="会话覆盖",
                                reference_language="zh",
                            )
                        }
                    },
                )
            ]
        },
    )

    changed_segment_ids = service._collect_changed_segment_ids(  # noqa: SLF001
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
    )

    assert changed_segment_ids == {before_snapshot.segments[0].segment_id}


def test_run_initialize_job_supports_zh_period_segment_boundary_mode(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text=(
                "他急忙冲到马路对面，回到办公室，厉声吩咐秘书不要来打扰他，然后抓起话筒，刚要拨通家里的电话，临时又变了卦。"
                "他放下话筒，摸着胡须，琢磨起来。"
                "不，他太愚蠢了。"
                "波特并不是一个稀有的姓，肯定有许多人姓波特，而且有儿子叫哈利。"
                "想到这里，他甚至连自己的外甥是不是哈利波特都拿不定了。"
            ),
            voice_id="demo",
            text_language="zh",
            segment_boundary_mode="zh_period",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()

    assert snapshot.session_status == "ready"
    assert [segment.display_text for segment in snapshot.segments] == [
        "他急忙冲到马路对面，回到办公室，厉声吩咐秘书不要来打扰他，然后抓起话筒，刚要拨通家里的电话，临时又变了卦。",
        "他放下话筒，摸着胡须，琢磨起来。",
        "不，他太愚蠢了。",
        "波特并不是一个稀有的姓，肯定有许多人姓波特，而且有儿子叫哈利。",
        "想到这里，他甚至连自己的外甥是不是哈利波特都拿不定了。",
    ]
    assert snapshot.total_segment_count == 5
    assert snapshot.total_edge_count == 4


def test_run_initialize_job_supports_english_period_in_zh_period_segment_boundary_mode(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="Hello world.\nNext line.",
            voice_id="demo",
            text_language="en",
            segment_boundary_mode="zh_period",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()

    assert snapshot.session_status == "ready"
    assert [segment.display_text for segment in snapshot.segments] == [
        "Hello world.",
        "Next line.",
    ]
    assert snapshot.total_segment_count == 2
    assert snapshot.total_edge_count == 1


def test_run_initialize_job_segments_initialized_event_includes_flattened_text_fields(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text='第一句？！\n第二句”',
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    events = service._runtime._events[accepted.job.job_id]  # noqa: SLF001
    payload = next(event["data"] for event in events if event["event"] == "segments_initialized")

    assert payload["segments"] == [
        {
            "segment_id": payload["segments"][0]["segment_id"],
            "order_key": 1,
            "text": "第一句？！",
            "display_text": "第一句？！",
            "text_language": "auto",
            "detected_language": "zh",
            "inference_exclusion_reason": "none",
            "render_status": "pending",
        },
        {
            "segment_id": payload["segments"][1]["segment_id"],
            "order_key": 2,
            "text": '第二句”',
            "display_text": '第二句”',
            "text_language": "auto",
            "detected_language": "zh",
            "inference_exclusion_reason": "none",
            "render_status": "pending",
        },
    ]


def test_get_standardization_preview_response_paginates_and_returns_flattened_preview_fields(tmp_path):
    service = _build_service(tmp_path)

    response = service.get_standardization_preview_response(
        StandardizationPreviewRequest(
            raw_text='第一句？！\nSecond sentence!\n第三句”',
            text_language="auto",
            segment_limit=2,
        )
    )

    assert response.analysis_stage == "complete"
    assert response.total_segments == 3
    assert response.next_cursor == 2
    assert response.resolved_document_language == "mixed"
    assert response.language_detection_source == "auto"
    assert [segment.order_key for segment in response.segments] == [1, 2]
    assert response.segments[0].text == "第一句？！"
    assert response.segments[0].detected_language == "zh"
    assert response.segments[0].inference_exclusion_reason == "none"
    assert response.segments[1].text == "Second sentence!"
    assert response.segments[1].detected_language == "en"
    assert response.segments[1].inference_exclusion_reason == "none"
    assert not hasattr(response.segments[0], "canonical_text")


def test_get_standardization_preview_response_light_stage_keeps_text_without_language_meta(tmp_path):
    service = _build_service(tmp_path)

    response = service.get_standardization_preview_response(
        StandardizationPreviewRequest(
            raw_text='第一句？！\n第三句”',
            text_language="auto",
            include_language_analysis=False,
        )
    )

    assert response.analysis_stage == "light"
    assert response.segments[0].text == "第一句？！"
    assert response.segments[0].detected_language is None
    assert response.segments[0].inference_exclusion_reason is None
    assert response.segments[1].text == '第三句”'


def test_run_initialize_job_marks_job_failed_when_render_raises(tmp_path):
    service = _build_service(tmp_path, fail_render=True)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()
    job = service.get_job(accepted.job.job_id)

    assert snapshot.session_status == "failed"
    assert job is not None
    assert job.status == "failed"
    assert job.error_code == "UNEXPECTED_RUNTIME_ERROR"
    assert job.runtime_error is not None
    assert job.runtime_error["code"] == "UNEXPECTED_RUNTIME_ERROR"


def test_run_initialize_job_logs_traceback_when_render_raises(tmp_path, monkeypatch):
    logged: list[tuple[str, tuple]] = []

    class _FakeLogger:
        def debug(self, message, *args):
            return None

        def info(self, message, *args):
            return None

        def warning(self, message, *args):
            return None

        def error(self, message, *args):
            logged.append((message, args))

    monkeypatch.setattr("backend.app.services.render_job_service.render_job_logger", _FakeLogger())
    service = _build_service(tmp_path, fail_render=True)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)

    assert any(
        "event=job.unexpected_error" in msg and args[:4] == ("initialize", accepted.job.job_id, accepted.job.document_id, "run_initialize_job")
        for msg, args in logged
    )


def test_run_edit_job_logs_traceback_when_render_raises(tmp_path, monkeypatch):
    logged: list[tuple[str, tuple]] = []

    class _FakeLogger:
        def debug(self, message, *args):
            return None

        def info(self, message, *args):
            return None

        def warning(self, message, *args):
            return None

        def error(self, message, *args):
            logged.append((message, args))

    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()
    assert snapshot is not None
    rerender = service.create_rerender_segment_job(snapshot.segments[0].segment_id)

    def _raise_render_error(*args, **kwargs):
        raise RuntimeError("edit render failed")

    monkeypatch.setattr("backend.app.services.render_job_service.render_job_logger", _FakeLogger())
    monkeypatch.setattr(service._gateway, "render_segment_base", _raise_render_error)

    service.run_edit_job(rerender.job.job_id)

    assert any(
        "event=job.unexpected_error" in msg and args[:4] == ("segment_rerender", rerender.job.job_id, rerender.job.document_id, "run_edit_job")
        for msg, args in logged
    )


def test_prepare_updates_job_progress_from_reference_context_callback(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    plan = RenderPlan(
        job_id=accepted.job.job_id,
        job_kind="initialize",
        document_id=accepted.job.document_id,
        request=InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        ),
    )

    service._prepare(plan)  # noqa: SLF001

    job = service.get_job(accepted.job.job_id)
    assert job is not None
    assert job.status == "preparing"
    # 新协议：准备阶段不再伪造总进度，模型/参考 stage 各自完成。
    assert job.progress == 0.0
    assert job.stages.model.state == "skipped"
    assert job.stages.reference.state == "completed"
    assert job.stages.text_frontend.state == "pending"
    assert job.message == "文本切分完成，共 2 段。"


def test_prepare_progress_callback_preserves_progress_when_heartbeat_has_no_progress(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )
    callback = service._build_prepare_progress_callback(  # noqa: SLF001
        job_id=accepted.job.job_id,
        default_message="正在准备参考上下文。",
    )
    service._runtime.update_job(accepted.job.job_id, progress=0.13, message="初始消息")  # noqa: SLF001

    callback(
        {
            "status": "preparing",
            "message": "仍在准备参考上下文。",
        }
    )

    job = service.get_job(accepted.job.job_id)
    assert job is not None
    assert job.progress == 0.13
    assert job.message == "仍在准备参考上下文。"


def test_run_initialize_job_rolls_back_staging_when_boundary_render_fails(tmp_path):
    service = _build_service(tmp_path, fail_boundary=True)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)

    assert not (tmp_path / "assets" / "staging" / accepted.job.job_id).exists()
    assert any((tmp_path / "assets" / "formal" / "segments").rglob("audio.wav"))
    assert not any((tmp_path / "assets" / "formal" / "boundaries").rglob("audio.wav"))
    assert not any((tmp_path / "assets" / "formal" / "compositions").rglob("*.wav"))


def test_build_fallback_boundary_asset_crossfades_segment_margins_without_model_rerender(tmp_path):
    service = _build_service(tmp_path)
    left_asset = SegmentRenderAssetPayload(
        render_asset_id="render-left",
        segment_id="seg-left",
        render_version=3,
        semantic_tokens=[1],
        phone_ids=[11],
        decoder_frame_count=2,
        audio_sample_count=4,
        left_margin_sample_count=0,
        core_sample_count=2,
        right_margin_sample_count=2,
        left_margin_audio=np.zeros(0, dtype=np.float32),
        core_audio=np.asarray([0.2, 0.3], dtype=np.float32),
        right_margin_audio=np.asarray([1.0, 1.0], dtype=np.float32),
        trace=None,
    )
    right_asset = SegmentRenderAssetPayload(
        render_asset_id="render-right",
        segment_id="seg-right",
        render_version=5,
        semantic_tokens=[2],
        phone_ids=[12],
        decoder_frame_count=2,
        audio_sample_count=4,
        left_margin_sample_count=2,
        core_sample_count=2,
        right_margin_sample_count=0,
        left_margin_audio=np.asarray([0.0, 0.0], dtype=np.float32),
        core_audio=np.asarray([0.4, 0.5], dtype=np.float32),
        right_margin_audio=np.zeros(0, dtype=np.float32),
        trace=None,
    )
    edge = EditableEdge(
        edge_id="edge-seg-left-seg-right",
        document_id="doc-1",
        left_segment_id="seg-left",
        right_segment_id="seg-right",
        edge_version=2,
    )

    boundary = service._build_fallback_boundary_asset(left_asset, right_asset, edge)

    assert boundary.left_render_version == 3
    assert boundary.right_render_version == 5
    assert boundary.boundary_sample_count == 2
    assert boundary.trace == {"boundary_kind": "fallback_equal_power_crossfade"}
    assert np.allclose(boundary.boundary_audio, np.asarray([1.0, 0.0], dtype=np.float32), atol=1e-6)

    from dataclasses import replace

    high_left = replace(left_asset, right_margin_audio=np.full(8, 0.8, dtype=np.float32))
    high_right = replace(right_asset, left_margin_audio=np.full(8, 0.8, dtype=np.float32))
    high_boundary = service._build_fallback_boundary_asset(high_left, high_right, edge)
    assert float(np.max(np.abs(high_boundary.boundary_audio))) <= 1.0 + 1e-6


def test_edit_job_only_recomposes_target_blocks(tmp_path, monkeypatch):
    service = _build_service(
        tmp_path,
        block_planner=BlockPlanner(
            sample_rate=1,
            min_block_seconds=100,
            max_block_seconds=1000,
            max_segment_count=2,
        ),
    )
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    initial_snapshot = service.get_head_snapshot()
    target_segment_id = initial_snapshot.segments[0].segment_id
    untouched_block_id = initial_snapshot.block_ids[1]
    initial_render_asset_ids = {segment.segment_id: segment.render_asset_id for segment in initial_snapshot.segments}
    composed_block_ids: list[str] = []
    original_compose_block = service._composition_builder.compose_block

    def _record_compose_block(*args, **kwargs):
        composed_block_ids.append(kwargs["block_id"])
        return original_compose_block(*args, **kwargs)

    monkeypatch.setattr(service._composition_builder, "compose_block", _record_compose_block)

    edit_job = service.create_update_segment_job(
        target_segment_id,
        UpdateSegmentRequest(
            text_patch={
                "stem": "第一句已修改",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
                "terminal_source": "original",
            }
        ),
    )
    service.run_edit_job(edit_job.job.job_id)
    updated_snapshot = service.get_head_snapshot()

    assert len(composed_block_ids) == 1
    assert untouched_block_id not in composed_block_ids
    assert updated_snapshot.segments[0].render_asset_id == initial_render_asset_ids[updated_snapshot.segments[0].segment_id]
    assert updated_snapshot.segments[1].render_asset_id == initial_render_asset_ids[updated_snapshot.segments[1].segment_id]
    assert updated_snapshot.segments[2].render_asset_id == initial_render_asset_ids[updated_snapshot.segments[2].segment_id]


def test_edge_pause_update_timeline_commit_only_reports_newly_composed_block_assets(tmp_path):
    service = _build_service(
        tmp_path,
        block_planner=BlockPlanner(
            sample_rate=1,
            min_block_seconds=100,
            max_block_seconds=1000,
            max_segment_count=2,
        ),
    )
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    initial_snapshot = service.get_head_snapshot()
    edge_id = initial_snapshot.edges[0].edge_id

    assert len(initial_snapshot.block_ids) == 2

    edit_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(pause_duration_seconds=0.8),
    )
    service.run_edit_job(edit_job.job.job_id)

    updated_snapshot = service.get_head_snapshot()
    timeline_committed = next(
        event["data"]
        for event in service._runtime._events[edit_job.job.job_id]  # noqa: SLF001
        if event["event"] == "timeline_committed"
    )

    assert updated_snapshot.block_ids[0] != initial_snapshot.block_ids[0]
    assert updated_snapshot.block_ids[1] == initial_snapshot.block_ids[1]
    assert timeline_committed["changed_block_asset_ids"] == [updated_snapshot.block_ids[0]]


def test_edge_pause_update_skips_segment_rerender_and_updates_timeline_sample_span(tmp_path, monkeypatch):
    service = _build_service(
        tmp_path,
        block_planner=BlockPlanner(
            sample_rate=1,
            min_block_seconds=100,
            max_block_seconds=1000,
            max_segment_count=2,
        ),
    )
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    initial_snapshot = service.get_head_snapshot()
    initial_timeline = service._asset_store.load_timeline_manifest(initial_snapshot.timeline_manifest_id)  # noqa: SLF001
    initial_render_asset_ids = {segment.segment_id: segment.render_asset_id for segment in initial_snapshot.segments}
    edge_id = initial_snapshot.edges[0].edge_id

    def _unexpected_segment_render(*args, **kwargs):
        raise AssertionError("edge pause update should not rerender segment assets")

    monkeypatch.setattr(service._gateway, "render_segment_base", _unexpected_segment_render)

    edit_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(pause_duration_seconds=0.8),
    )
    service.run_edit_job(edit_job.job.job_id)

    updated_snapshot = service.get_head_snapshot()
    updated_timeline = service._asset_store.load_timeline_manifest(updated_snapshot.timeline_manifest_id)  # noqa: SLF001

    assert [segment.render_asset_id for segment in updated_snapshot.segments] == [
        initial_render_asset_ids[segment.segment_id] for segment in updated_snapshot.segments
    ]
    assert updated_timeline.playable_sample_span[1] > initial_timeline.playable_sample_span[1]


def test_cross_block_edge_preserves_pause_in_timeline_and_document_composition(tmp_path):
    service = _build_service(
        tmp_path,
        block_planner=BlockPlanner(
            sample_rate=10,
            min_block_seconds=100,
            max_block_seconds=1000,
            max_segment_count=2,
        ),
    )
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
            pause_duration_seconds=0.5,
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()
    timeline = service._asset_store.load_timeline_manifest(snapshot.timeline_manifest_id)  # noqa: SLF001

    assert len(snapshot.block_ids) == 2
    assert len(timeline.edge_entries) == 2
    cross_block_edge = timeline.edge_entries[1]
    assert cross_block_edge.left_segment_id == snapshot.segments[1].segment_id
    assert cross_block_edge.right_segment_id == snapshot.segments[2].segment_id
    assert cross_block_edge.pause_end_sample - cross_block_edge.pause_start_sample == 16000
    assert timeline.segment_entries[2].start_sample == cross_block_edge.pause_end_sample


def test_long_zero_pause_document_over_100_segments_preserves_cross_block_boundary(tmp_path, monkeypatch):
    service = _build_service(tmp_path)

    def _render_with_margins(segment, context, *, progress_callback=None, should_cancel=None):
        del context, progress_callback, should_cancel
        return SegmentRenderAssetPayload(
            render_asset_id=f"render-{segment.segment_id}",
            segment_id=segment.segment_id,
            render_version=1,
            semantic_tokens=[1, 2],
            phone_ids=[11, 12],
            decoder_frame_count=3,
            audio_sample_count=7,
            left_margin_sample_count=2,
            core_sample_count=3,
            right_margin_sample_count=2,
            left_margin_audio=np.asarray([0.1, 0.2], dtype=np.float32),
            core_audio=np.asarray([0.3, 0.4, 0.5], dtype=np.float32),
            right_margin_audio=np.asarray([0.6, 0.7], dtype=np.float32),
            trace=None,
        )

    monkeypatch.setattr(service._gateway._backend, "render_segment_base", _render_with_margins)
    raw_text = "".join(f"第{i}句。" for i in range(1, 102))
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text=raw_text,
            voice_id="demo",
            pause_duration_seconds=0.0,
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()
    timeline = service._asset_store.load_timeline_manifest(snapshot.timeline_manifest_id)  # noqa: SLF001

    assert len(snapshot.segments) == 101
    assert len(snapshot.block_ids) >= 3
    assert len(timeline.edge_entries) == 100
    # 默认 max_segment_count=50，第 50/51 段及第 100/101 段跨越 block 边界，仍须保留 boundary 音频且无空隙
    for edge_index in (49, 99):
        edge_entry = timeline.edge_entries[edge_index]
        assert edge_entry.boundary_end_sample > edge_entry.boundary_start_sample
        assert timeline.segment_entries[edge_index].end_sample == edge_entry.boundary_start_sample
        assert timeline.segment_entries[edge_index + 1].start_sample == edge_entry.boundary_end_sample
    block_2 = service._asset_store.load_block_asset(snapshot.block_ids[1])  # noqa: SLF001
    block_3 = service._asset_store.load_block_asset(snapshot.block_ids[2])  # noqa: SLF001
    seg_100 = service._asset_store.load_segment_asset(snapshot.segments[99].render_asset_id)  # noqa: SLF001
    seg_101 = service._asset_store.load_segment_asset(snapshot.segments[100].render_asset_id)  # noqa: SLF001
    assert seg_100.right_margin_sample_count > 0
    assert seg_101.left_margin_sample_count > 0
    # block_3 仅含第 101 段且前置零停顿 boundary，应去掉 left_margin_audio 仅保留 core + right_margin
    assert block_3.segment_entries[0].audio_sample_span == (0, seg_101.core_sample_count + seg_101.right_margin_sample_count)
    assert block_2.edge_entries[-1].boundary_sample_span[1] - block_2.edge_entries[-1].boundary_sample_span[0] > 0


def test_edge_pause_update_persists_committed_metadata_into_render_job_state(tmp_path):
    service = _build_service(
        tmp_path,
        block_planner=BlockPlanner(
            sample_rate=1,
            min_block_seconds=100,
            max_block_seconds=1000,
            max_segment_count=2,
        ),
    )
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    initial_snapshot = service.get_head_snapshot()
    edge_id = initial_snapshot.edges[0].edge_id

    edit_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(pause_duration_seconds=0.8),
    )
    service.run_edit_job(edit_job.job.job_id)

    updated_snapshot = service.get_head_snapshot()
    job = service.get_job(edit_job.job.job_id)
    stored_job = service._repository.get_render_job(edit_job.job.job_id)  # noqa: SLF001

    assert job is not None
    assert stored_job is not None
    assert job.committed_document_version == updated_snapshot.document_version
    assert job.committed_timeline_manifest_id == updated_snapshot.timeline_manifest_id
    assert job.changed_block_asset_ids == [updated_snapshot.block_ids[0]]
    assert stored_job.committed_document_version == updated_snapshot.document_version
    assert stored_job.committed_timeline_manifest_id == updated_snapshot.timeline_manifest_id
    assert stored_job.changed_block_asset_ids == [updated_snapshot.block_ids[0]]


def test_edge_pause_update_does_not_build_reference_context_again(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    edge_id = service.get_head_snapshot().edges[0].edge_id
    build_context_calls = 0
    original_build_reference_context = service._gateway.build_reference_context

    def _count_build_reference_context(*args, **kwargs):
        nonlocal build_context_calls
        build_context_calls += 1
        return original_build_reference_context(*args, **kwargs)

    monkeypatch.setattr(
        service._gateway,
        "build_reference_context",
        _count_build_reference_context,
    )

    edit_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(pause_duration_seconds=0.8),
    )
    service.run_edit_job(edit_job.job.job_id)

    assert build_context_calls == 0


def test_segment_swap_does_not_build_reference_context_again(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()
    build_context_calls = 0
    original_build_reference_context = service._gateway.build_reference_context

    def _count_build_reference_context(*args, **kwargs):
        nonlocal build_context_calls
        build_context_calls += 1
        return original_build_reference_context(*args, **kwargs)

    monkeypatch.setattr(
        service._gateway,
        "build_reference_context",
        _count_build_reference_context,
    )

    edit_job = service.create_swap_segments_job(
        SwapSegmentsRequest(
            first_segment_id=snapshot.segments[0].segment_id,
            second_segment_id=snapshot.segments[2].segment_id,
        )
    )
    service.run_edit_job(edit_job.job.job_id)

    assert build_context_calls == 0


def test_segment_reorder_does_not_build_reference_context_again(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()
    build_context_calls = 0
    original_build_reference_context = service._gateway.build_reference_context

    def _count_build_reference_context(*args, **kwargs):
        nonlocal build_context_calls
        build_context_calls += 1
        return original_build_reference_context(*args, **kwargs)

    monkeypatch.setattr(
        service._gateway,
        "build_reference_context",
        _count_build_reference_context,
    )

    edit_job = service.create_reorder_segments_job(
        ReorderSegmentsRequest(
            base_document_version=snapshot.document_version,
            ordered_segment_ids=[
                snapshot.segments[2].segment_id,
                snapshot.segments[0].segment_id,
                snapshot.segments[1].segment_id,
            ],
        )
    )
    service.run_edit_job(edit_job.job.job_id)

    assert build_context_calls == 0


def test_edge_pause_update_rebuilds_missing_boundary_asset_for_current_snapshot(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    edge_id = service.get_head_snapshot().edges[0].edge_id

    strategy_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(boundary_strategy="crossfade_only"),
    )
    service.run_edit_job(strategy_job.job.job_id)

    strategy_snapshot = service.get_head_snapshot()
    left_segment = strategy_snapshot.segments[0]
    right_segment = strategy_snapshot.segments[1]
    edge = strategy_snapshot.edges[0]
    boundary_asset_id = build_boundary_asset_id(
        left_segment_id=edge.left_segment_id,
        left_render_version=left_segment.render_version,
        right_segment_id=edge.right_segment_id,
        right_render_version=right_segment.render_version,
        edge_version=edge.edge_version,
        boundary_strategy=edge.effective_boundary_strategy or edge.boundary_strategy,
    )
    boundary_dir = tmp_path / "assets" / "formal" / "boundaries" / boundary_asset_id
    assert boundary_dir.exists()
    shutil.rmtree(boundary_dir)
    assert not boundary_dir.exists()

    pause_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(pause_duration_seconds=0.8),
    )

    service.run_edit_job(pause_job.job.job_id)

    updated_snapshot = service.get_head_snapshot()
    assert updated_snapshot.edges[0].pause_duration_seconds == 0.8
    assert boundary_dir.exists()


def test_create_update_segment_job_preserves_planner_metadata_for_queued_edit_job(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()

    edit_job = service.create_update_segment_job(
        snapshot.segments[0].segment_id,
        UpdateSegmentRequest(
            text_patch={
                "stem": "第一句已修改",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
                "terminal_source": "original",
            }
        ),
    )
    queued_job = service._queued_edit_jobs[edit_job.job.job_id]  # noqa: SLF001

    assert queued_job.earliest_changed_order_key == 1
    assert queued_job.timeline_reflow_required is True
    assert queued_job.change_reason == "segment_update"


def test_run_initialize_job_persists_flattened_segment_text_without_legacy_raw_or_normalized_text(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text='第一句？！第二句”',
            voice_id="demo",
        )
    )

    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()

    assert [segment.text for segment in snapshot.segments] == ["第一句？！", "第二句”"]
    assert [segment.display_text for segment in snapshot.segments] == ["第一句？！", "第二句”"]
    assert not hasattr(snapshot.segments[0], "raw_text")
    assert not hasattr(snapshot.segments[0], "normalized_text")


def test_run_edit_job_restores_planner_metadata_into_render_plan(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()
    captured: dict[str, object] = {}

    def _capture_plan(plan):
        captured["earliest_changed_order_key"] = plan.earliest_changed_order_key
        captured["timeline_reflow_required"] = plan.timeline_reflow_required
        captured["change_reason"] = plan.change_reason

    monkeypatch.setattr(service, "_run_transaction", _capture_plan)

    edit_job = service.create_update_segment_job(
        snapshot.segments[0].segment_id,
        UpdateSegmentRequest(
            text_patch={
                "stem": "第一句已修改",
                "terminal_raw": "。",
                "terminal_closer_suffix": "",
                "terminal_source": "original",
            }
        ),
    )
    service.run_edit_job(edit_job.job.job_id)

    assert captured == {
        "earliest_changed_order_key": 1,
        "timeline_reflow_required": True,
        "change_reason": "segment_update",
    }


def test_build_preview_selects_segment_edge_and_block_after_commit(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_snapshot()
    segment_id = snapshot.segments[0].segment_id
    edge_id = snapshot.edges[0].edge_id
    block_id = service.get_head_snapshot().block_ids[0]

    segment_preview = service.build_preview(PreviewRequest(segment_id=segment_id))
    edge_preview = service.build_preview(PreviewRequest(edge_id=edge_id))
    block_preview = service.build_preview(PreviewRequest(block_id=block_id))

    assert segment_preview.preview_kind == "segment"
    assert edge_preview.preview_kind == "edge"
    assert block_preview.preview_kind == "block"
    assert segment_preview.audio.size > 0
    assert edge_preview.audio.size > 0
    assert block_preview.audio.size > 0


def test_runtime_failure_emits_one_safe_event_and_persists_error_code(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(InitializeEditSessionRequest(
        raw_text="第一句。", voice_id="voice-demo", text_language="zh",
        reference_audio_path="ref.wav", reference_text="参考文本。", reference_language="zh",
    ))

    def fail_render(*args, **kwargs):
        raise RuntimeFailure(
            error_info("ACOUSTIC_FAILED", checkpoint="acoustic.decode", message="Audio generation failed."),
            RuntimeError("private-resource-path"),
        )

    monkeypatch.setattr(service._gateway._backend, "render_segment_base", fail_render)
    service.run_initialize_job(accepted.job.job_id)
    job = service.get_job(accepted.job.job_id)
    assert job.status == "failed"
    assert job.error_code == "ACOUSTIC_FAILED"
    assert job.runtime_error["job_id"] == accepted.job.job_id
    record = service._repository.get_render_job(job.job_id)
    assert record.runtime_error == job.runtime_error
    queue = service._runtime.subscribe(job.job_id)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    service._runtime.unsubscribe(job.job_id, queue)
    error_events = [event for event in events if event["event"] == "runtime_error"]
    assert len(error_events) == 1
    assert "private-resource-path" not in str(error_events)
    failed_events = [event for event in events if event["event"] == "job_failed"]
    assert len(failed_events) == 1


@pytest.mark.parametrize("stage", ["build_reference_context", "render_segment_base", "render_boundary_asset"])
@pytest.mark.parametrize("job_kind", ["initialize", "edit"])
def test_runtime_stage_cancellation_preserves_completed_audio(tmp_path, monkeypatch, stage, job_kind):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            text_language="zh",
            voice_id="voice-demo",
            reference_audio_path="ref.wav",
            reference_text="参考文本。",
            reference_language="zh",
        )
    )
    if job_kind == "edit":
        service.run_initialize_job(accepted.job.job_id)
        snapshot = service.get_head_snapshot()
        accepted = service.create_rerender_segment_job(snapshot.segments[0].segment_id)

    calls = []

    def cancel_stage(*args, should_cancel=None, **kwargs):
        calls.append(stage)
        assert service.cancel_job(accepted.job.job_id)
        assert should_cancel is not None and should_cancel()
        raise InferenceCancelledError("cancelled at runtime checkpoint")

    monkeypatch.setattr(service._gateway._backend, stage, cancel_stage)
    runner = service.run_initialize_job if job_kind == "initialize" else service.run_edit_job
    runner(accepted.job.job_id)

    job = service.get_job(accepted.job.job_id)
    assert calls == [stage]
    assert job.status == "cancelled_partial"
    assert job.checkpoint_id is not None
    checkpoint = service._checkpoint_service.get_current_checkpoint(accepted.job.document_id)
    assert checkpoint.status == "cancelled_partial"
    if job_kind == "initialize" and stage != "render_boundary_asset":
        assert service.get_head_snapshot().segments == []
        assert len(checkpoint.remaining_segment_ids) == 3


def test_cancel_job_requests_runtime_cancel(tmp_path):
    gate = threading.Event()
    service = _build_service(tmp_path, run_jobs_in_background=False, gate=gate)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )

    cancelled = service.cancel_job(accepted.job.job_id)
    job = service.get_job(accepted.job.job_id)

    assert cancelled is True
    assert job is not None
    assert job.cancel_requested is True
    assert job.status == "cancel_requested"


def test_initialize_job_cancel_during_compose_becomes_cancelled_partial(tmp_path, monkeypatch):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )

    original_compose = service._compose  # noqa: SLF001

    def _cancel_then_compose(plan):
        cancelled = service.cancel_job(plan.job_id)
        assert cancelled is True
        return original_compose(plan)

    monkeypatch.setattr(service, "_compose", _cancel_then_compose)

    service.run_initialize_job(accepted.job.job_id)

    job = service.get_job(accepted.job.job_id)
    checkpoint = service._checkpoint_service.get_current_checkpoint(accepted.job.document_id)  # noqa: SLF001

    assert job is not None
    assert job.status == "cancelled_partial"
    assert checkpoint is not None
    assert checkpoint.status == "cancelled_partial"


def test_create_resume_job_accepts_resumable_checkpoint(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。第三句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    snapshot = service.get_head_snapshot()

    edit_job = service.create_append_job(
        AppendSegmentsRequest(
            raw_text="第四句。第五句。",
            text_language="auto",
        )
    )
    service.pause_job(edit_job.job.job_id)
    service.run_edit_job(edit_job.job.job_id)

    checkpoint = service._checkpoint_service.get_current_checkpoint(snapshot.document_id)  # noqa: SLF001
    assert checkpoint is not None
    service._repository.save_checkpoint(  # noqa: SLF001
        CheckpointState(
            checkpoint_id=checkpoint.checkpoint_id,
            document_id=checkpoint.document_id,
            job_id=checkpoint.job_id,
            document_version=checkpoint.document_version,
            head_snapshot_id=checkpoint.head_snapshot_id,
            timeline_manifest_id=checkpoint.timeline_manifest_id,
            working_snapshot_id=checkpoint.working_snapshot_id,
            next_segment_cursor=checkpoint.next_segment_cursor,
            completed_segment_ids=list(checkpoint.completed_segment_ids),
            remaining_segment_ids=list(checkpoint.remaining_segment_ids),
            status="resumable",
            resume_token=checkpoint.resume_token,
            updated_at=checkpoint.updated_at,
        )
    )

    resumed = service.create_resume_job(edit_job.job.job_id)

    assert resumed.job.job_id != edit_job.job.job_id
    assert service._queued_edit_jobs[resumed.job.job_id].job_kind == "resume"  # noqa: SLF001


def test_prepare_completes_model_stage_only_when_gateway_reports_ready(tmp_path):
    class _ReadyBackend(_FakeEditableBackend):
        def ensure_model_ready(self, resolved_context, *, progress_callback=None):
            del resolved_context, progress_callback
            return {"ready": True}

    service = _build_service(tmp_path)
    service._gateway = EditableInferenceGateway(_ReadyBackend())  # noqa: SLF001
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)

    job = service.get_job(accepted.job.job_id)
    assert job is not None
    assert job.stages.model.state == "completed"
    assert job.stages.model.message == "模型已就绪。"


def test_boundary_only_edit_reports_zero_inference_targets_and_retains_document_segment_count(tmp_path):
    service = _build_service(tmp_path)
    accepted = service.create_initialize_job(
        InitializeEditSessionRequest(
            raw_text="第一句。第二句。",
            voice_id="demo",
        )
    )
    service.run_initialize_job(accepted.job.job_id)
    edge_id = service.get_head_snapshot().edges[0].edge_id

    captured_counts: list[tuple[int, int, int]] = []
    original_update_job = service._runtime.update_job  # noqa: SLF001

    def _spy_update_job(job_id: str, **changes):
        original_update_job(job_id, **changes)
        snapshot = service._runtime.get_job(job_id)  # noqa: SLF001
        if snapshot is not None and "total_segments" in changes:
            captured_counts.append(
                (snapshot.total_segments, snapshot.total_segment_count, snapshot.document_segment_count)
            )

    service._runtime.update_job = _spy_update_job  # noqa: SLF001

    edge_job = service.create_update_edge_job(
        edge_id,
        UpdateEdgeRequest(boundary_strategy="crossfade_only"),
    )
    service.run_edit_job(edge_job.job.job_id)

    terminal = service.get_job(edge_job.job.job_id)
    assert terminal is not None
    assert terminal.status == "completed"
    assert terminal.completed_segments == 0
    assert terminal.total_segments == 0
    assert terminal.total_segment_count == 0
    assert terminal.document_segment_count == 2
    assert captured_counts
    assert all(item == (0, 0, 2) for item in captured_counts)


def test_text_frontend_cache_key_separates_reference_language():
    from types import SimpleNamespace

    segment = SimpleNamespace(text="Hello", text_language="auto", detected_language="en")
    base_ctx = ReferenceContext(
        reference_context_id="ctx-zh",
        voice_id="demo",
        model_id="m1",
        reference_audio_path="a.wav",
        reference_text="参考",
        reference_language="zh",
        reference_semantic_tokens=None,
        reference_spectrogram=torch.zeros((1, 1)),
        reference_speaker_embedding=torch.zeros((1, 1)),
        inference_config_fingerprint="fp",
    )
    en_ctx = ReferenceContext(
        reference_context_id="ctx-en",
        voice_id="demo",
        model_id="m1",
        reference_audio_path="a.wav",
        reference_text="ref",
        reference_language="en",
        reference_semantic_tokens=None,
        reference_spectrogram=torch.zeros((1, 1)),
        reference_speaker_embedding=torch.zeros((1, 1)),
        inference_config_fingerprint="fp",
    )

    assert RenderJobService._text_frontend_cache_key(segment, base_ctx) != RenderJobService._text_frontend_cache_key(
        segment, en_ctx
    )


def test_text_frontend_cache_evicts_by_retained_byte_budget(tmp_path):
    from backend.app.inference.editable_types import TextFrontendArtifact
    from types import SimpleNamespace

    service = _build_service(tmp_path)
    service._text_frontend_cache_max_bytes = 300  # noqa: SLF001

    ctx = ReferenceContext(
        reference_context_id="ctx-1",
        voice_id="demo",
        model_id="m1",
        reference_audio_path="a.wav",
        reference_text="参考",
        reference_language="zh",
        reference_semantic_tokens=None,
        reference_spectrogram=torch.zeros((1, 1)),
        reference_speaker_embedding=torch.zeros((1, 1)),
        inference_config_fingerprint="fp",
    )

    def _make_artifact(seg_id: str, text: str) -> TextFrontendArtifact:
        return TextFrontendArtifact(
            segment_id=seg_id,
            text=text,
            language="zh",
            phones=(1, 2, 3),
            text_frontend=torch.ones((1, 25), dtype=torch.float32),
        )

    k1 = service._text_frontend_cache_key(SimpleNamespace(text="一", text_language="zh", detected_language="zh"), ctx)  # noqa: SLF001
    k2 = service._text_frontend_cache_key(SimpleNamespace(text="二", text_language="zh", detected_language="zh"), ctx)  # noqa: SLF001
    k3 = service._text_frontend_cache_key(SimpleNamespace(text="三", text_language="zh", detected_language="zh"), ctx)  # noqa: SLF001

    service._put_cached_text_artifact(k1, _make_artifact("s1", "一"))  # noqa: SLF001
    service._put_cached_text_artifact(k2, _make_artifact("s2", "二"))  # noqa: SLF001
    # 命中 k1 刷新 LRU，随后插入 k3 应淘汰最久未用的 k2。
    assert service._get_cached_text_artifact(k1) is not None  # noqa: SLF001
    service._put_cached_text_artifact(k3, _make_artifact("s3", "三"))  # noqa: SLF001

    assert service._text_frontend_cache_bytes <= 300  # noqa: SLF001
    assert k2 not in service._text_frontend_cache  # noqa: SLF001
    assert k1 in service._text_frontend_cache  # noqa: SLF001
    assert k3 in service._text_frontend_cache  # noqa: SLF001
