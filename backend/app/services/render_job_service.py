from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
import threading
from threading import RLock
import time
import wave
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

import numpy as np

from backend.app.core.logging import get_logger
from backend.app.core.exceptions import (
    ActiveRenderJobConflictError,
    AssetNotFoundError,
    EditSessionNotFoundError,
    SnapshotStateError,
    ProjectReadOnlyError,
)
from backend.app.inference.audio_processing import build_wav_bytes, float_audio_chunk_to_pcm16_bytes
from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.inference.editable_types import (
    BlockCompositionAssetPayload,
    BoundaryAssetPayload,
    DocumentCompositionManifestPayload,
    PreviewPayload,
    ReferenceContext,
    RenderBlock,
    ResolvedRenderContext,
    ResolvedVoiceBinding,
    SegmentRenderAssetPayload,
    TextFrontendArtifact,
    build_boundary_asset_id,
)
from backend.app.inference.types import InferenceCancelledError
from backend.app.inference.runtime_errors import map_runtime_error, record_cancellation, runtime_job_diagnostics
from runtime.gsv.diagnostics import cleanup_operation
from runtime.gsv.errors import error_info, report_failure
from runtime.gsv import RuntimeFailure
from backend.app.text.text_pipeline import split_text
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    AppendSegmentsRequest,
    ApplyChangesRequest,
    ApplyChangesResponse,
    CheckpointState,
    ConfigurationCommitResponse,
    CompositionResponse,
    CreateSegmentRequest,
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    GroupListResponse,
    InitializeEditSessionRequest,
    ReferenceBindingOverride,
    MergeSegmentsRequest,
    MoveSegmentRangeRequest,
    PlaybackMapResponse,
    PreviewRequest,
    PreviewResponse,
    ReorderSegmentsRequest,
    RenderJobPhase,
    RenderProfile,
    RenderProfilePatchRequest,
    RenderProfileListResponse,
    SegmentAssetResponse,
    StandardizationPreviewRequest,
    StandardizationPreviewResponse,
    StandardizationPreviewSegment,
    SegmentBatchRenderProfilePatchRequest,
    SegmentBatchVoiceBindingPatchRequest,
    SegmentGroup,
    SplitSegmentRequest,
    BoundaryAssetResponse,
    RenderJobAcceptedResponse,
    RenderJobRecord,
    RenderJobResponse,
    SwapSegmentsRequest,
    TimelineManifest,
    UpdateEdgeRequest,
    UpdateSegmentRequest,
    VoiceBinding,
    VoiceBindingListResponse,
    VoiceBindingPatchRequest,
)
from backend.app.services.block_planner import BlockPlanner
from backend.app.services.composition_builder import CompositionBuilder
from backend.app.services.edge_service import EdgeService
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.audio_delivery_service import AudioDeliveryService
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.edit_session_service import EditSessionService
from backend.app.services.playback_map_service import PlaybackMapService
from backend.app.services.render_planner import RenderPlanner, TargetedRenderPlan
from backend.app.services.render_job_progress_policy import (
    PREPARE_END_PROGRESS,
    PREPARE_START_PROGRESS,
    build_inference_progress,
    build_prepare_progress,
    build_prepare_progress_from_local,
    build_render_segment_progress,
)
from backend.app.services.checkpoint_service import CheckpointService
from backend.app.services.segment_service import SegmentService
from backend.app.services.segment_group_service import SegmentGroupService
from backend.app.services.render_config_resolver import FrozenPresetSnapshot, RenderConfigResolver
from backend.app.services.timeline_manifest_service import TimelineManifestService
from backend.app.services.reference_binding import build_binding_key
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.text.segment_standardizer import (
    build_standardization_preview,
    standardize_segment_text,
    standardize_segment_texts,
)

render_job_logger = get_logger("render_job_service")


class _CancelledJobError(RuntimeError):
    pass


class _PartialRenderCommitted(RuntimeError):
    def __init__(self, *, checkpoint: CheckpointState, status: str, message: str) -> None:
        super().__init__(message)
        self.checkpoint = checkpoint
        self.status = status
        self.message = message


@dataclass
class RenderPlan:
    job_id: str
    job_kind: str
    document_id: str
    request: InitializeEditSessionRequest
    snapshot: DocumentSnapshot | None = None
    document_version: int = 1
    context: ReferenceContext | None = None
    segments: list[EditableSegment] = field(default_factory=list)
    edges: list[EditableEdge] = field(default_factory=list)
    groups: list[SegmentGroup] = field(default_factory=list)
    render_profiles: list[RenderProfile] = field(default_factory=list)
    voice_bindings: list[VoiceBinding] = field(default_factory=list)
    default_render_profile_id: str | None = None
    default_voice_binding_id: str | None = None
    segment_assets: dict[str, SegmentRenderAssetPayload] = field(default_factory=dict)
    boundary_assets: dict[str, BoundaryAssetPayload] = field(default_factory=dict)
    blocks: list[RenderBlock] = field(default_factory=list)
    block_assets: list[BlockCompositionAssetPayload] = field(default_factory=list)
    composition_manifest: DocumentCompositionManifestPayload | None = None
    timeline_manifest: TimelineManifest | None = None
    context_cache: dict[str, ReferenceContext] = field(default_factory=dict)
    target_segment_ids: set[str] = field(default_factory=set)
    target_edge_ids: set[str] = field(default_factory=set)
    target_block_ids: set[str] = field(default_factory=set)
    compose_only: bool = False
    earliest_changed_order_key: int | None = None
    timeline_reflow_required: bool = False
    change_reason: str | None = None
    skip_render: bool = False
    skip_compose: bool = False
    history_label: str = "编辑更新"
    emitted_block_ids: set[str] = field(default_factory=set)
    changed_block_asset_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class QueuedEditJob:
    job_kind: str
    request: InitializeEditSessionRequest
    snapshot: DocumentSnapshot
    target_segment_ids: set[str]
    target_edge_ids: set[str]
    target_block_ids: set[str]
    compose_only: bool = False
    earliest_changed_order_key: int | None = None
    timeline_reflow_required: bool = False
    change_reason: str | None = None
    skip_render: bool = False
    skip_compose: bool = False
    history_label: str = "编辑更新"


class RenderJobService:
    def __init__(
        self,
        *,
        repository: EditSessionRepository,
        asset_store: EditAssetStore,
        runtime: EditSessionRuntime,
        session_service: EditSessionService,
        gateway: EditableInferenceGateway,
        block_planner: BlockPlanner | None = None,
        composition_builder: CompositionBuilder | None = None,
        playback_map_service: PlaybackMapService | None = None,
        timeline_manifest_service: TimelineManifestService | None = None,
        segment_service: SegmentService | None = None,
        edge_service: EdgeService | None = None,
        segment_group_service: SegmentGroupService | None = None,
        render_planner: RenderPlanner | None = None,
        audio_delivery_service: AudioDeliveryService | None = None,
        checkpoint_service: CheckpointService | None = None,
        asset_pinner: Callable[[Iterable[str]], object] | None = None,
        model_catalog: ModelCatalogService | None = None,
        initialize_identity_resolver: Callable[[InitializeEditSessionRequest], InitializeEditSessionRequest] | None = None,
        voice_binding_identity_resolver: Callable[[VoiceBinding, VoiceBindingPatchRequest], VoiceBindingPatchRequest] | None = None,
        stored_voice_binding_validator: Callable[[VoiceBinding], None] | None = None,
        preset_snapshot_resolver: Callable[[str], FrozenPresetSnapshot | None] | None = None,
        capability_provider: Callable[[], dict[str, bool]] | None = None,
        run_jobs_in_background: bool = True,
        preview_ttl_seconds: int = 600,
        text_frontend_cache_max_bytes: int = 128 * 1024 * 1024,
    ) -> None:
        self._repository = repository
        self._asset_store = asset_store
        self._runtime = runtime
        self._session_service = session_service
        self._gateway = gateway
        self._block_planner = block_planner or BlockPlanner()
        self._composition_builder = composition_builder or CompositionBuilder()
        self._playback_map_service = playback_map_service or PlaybackMapService()
        self._timeline_manifest_service = timeline_manifest_service or TimelineManifestService()
        self._edge_service = edge_service or EdgeService(repository=repository)
        self._segment_service = segment_service or SegmentService(
            repository=repository,
            edge_service=self._edge_service,
        )
        self._segment_group_service = segment_group_service or SegmentGroupService(binding_identity_resolver=voice_binding_identity_resolver)
        self._model_catalog = model_catalog
        self._initialize_identity_resolver = initialize_identity_resolver
        self._stored_voice_binding_validator = stored_voice_binding_validator
        self._capability_provider = capability_provider
        self._render_planner = render_planner or RenderPlanner(block_planner=self._block_planner)
        self._render_config_resolver = RenderConfigResolver(
            voice_service=session_service,
            model_catalog=model_catalog,
            preset_snapshot_resolver=preset_snapshot_resolver,
        )
        self._audio_delivery_service = audio_delivery_service or AudioDeliveryService()
        self._checkpoint_service = checkpoint_service or CheckpointService(
            repository=repository,
            asset_store=asset_store,
            gateway=gateway,
            block_planner=self._block_planner,
            composition_builder=self._composition_builder,
            timeline_manifest_service=self._timeline_manifest_service,
            asset_pinner=asset_pinner,
        )
        self._run_jobs_in_background = run_jobs_in_background
        self._preview_ttl_seconds = preview_ttl_seconds
        self._queued_requests: dict[str, InitializeEditSessionRequest] = {}
        self._queued_edit_jobs: dict[str, QueuedEditJob] = {}
        # Process-local CPU text-frontend cache. Key includes model/processing revision
        # so a model switch can never reuse stale G2P/BERT output.
        self._text_frontend_cache: OrderedDict[tuple[Any, ...], TextFrontendArtifact] = OrderedDict()
        self._text_frontend_cache_sizes: dict[tuple[Any, ...], int] = {}
        self._text_frontend_cache_bytes: int = 0
        self._text_frontend_cache_max_bytes: int = max(0, int(text_frontend_cache_max_bytes))
        self._text_frontend_cache_lock = RLock()

    def _assert_can_commit_configuration(self) -> None:
        if self._capability_provider is not None and not self._capability_provider().get("edit", True):
            raise ProjectReadOnlyError("Project is read-only degraded; editing is unavailable.")
        try:
            self._runtime.assert_can_start()
        except RuntimeError as exc:
            raise ActiveRenderJobConflictError(str(exc)) from exc

    def create_initialize_job(self, request: InitializeEditSessionRequest) -> RenderJobAcceptedResponse:
        with self._runtime.lifecycle_lock:
            return self._create_initialize_job_locked(request)

    def _create_initialize_job_locked(self, request: InitializeEditSessionRequest) -> RenderJobAcceptedResponse:
        self._assert_can_commit_configuration()
        try:
            self._runtime.assert_can_start()
        except RuntimeError as exc:
            raise ActiveRenderJobConflictError(str(exc)) from exc

        prepared_request = self._session_service.prepare_initialize_request(request)
        if self._initialize_identity_resolver is not None:
            prepared_request = self._initialize_identity_resolver(prepared_request)
        render_job_logger.info(
            "event=job.initialize.prepared voice_id={} model_id={} text_language={} segment_boundary_mode={} reference_language={} reference_text_len={}",
            prepared_request.voice_id,
            prepared_request.model_id,
            prepared_request.text_language,
            prepared_request.segment_boundary_mode,
            prepared_request.reference_language,
            len(prepared_request.reference_text or ""),
        )
        session, job = self._session_service.initialize_document(prepared_request)
        self._queued_requests[job.job_id] = prepared_request
        job_record = RenderJobRecord(
            job_id=job.job_id,
            document_id=session.document_id,
            job_kind="initialize",
            status=job.status,
            snapshot_id=None,
            target_segment_ids=[],
            target_edge_ids=[],
            target_block_ids=[],
            progress=job.progress,
            message=job.message,
            cancel_requested=job.cancel_requested,
            pause_requested=job.pause_requested,
            result_document_version=None,
            updated_at=job.updated_at,
        )
        self._repository.save_render_job(job_record)
        self._runtime.start_job(job)
        self._persist_runtime_job(job.job_id)

        if self._run_jobs_in_background:
            worker = threading.Thread(target=self.run_initialize_job, args=(job.job_id,), daemon=True)
            worker.start()
        # 返回受理瞬间的 preparing/model 快照，而不是后台线程已经跑到的参考阶段；
        # 让前端先稳定显示“模型加载中...”，再由后续 SSE 推进阶段。
        accepted_job = job.model_copy(
            deep=True,
            update={
                "status": "preparing" if job.status == "queued" else job.status,
                "phase": "queued",
                "current_stage": "model",
            },
        )
        return RenderJobAcceptedResponse(job=accepted_job)

    def create_insert_segment_job(self, body: CreateSegmentRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.insert_segment(
            after_segment_id=body.after_segment_id,
            raw_text=body.raw_text,
            text_language=body.text_language,
            inference_override=body.inference_override,
            snapshot=before_snapshot,
        )
        assert mutation.segment is not None
        impact = self._render_planner.for_segment_insert(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            segment_id=mutation.segment.segment_id,
        )
        return self._enqueue_edit_job(
            job_kind="segment_insert",
            message=f"已创建插段作业，目标段 {mutation.segment.segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_append_job(self, body: AppendSegmentsRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        after_segment_id = body.after_segment_id
        if after_segment_id is None and before_snapshot.segments:
            after_segment_id = before_snapshot.segments[-1].segment_id

        working_snapshot = before_snapshot
        group_id: str | None = body.target_group_id
        existing_group_segment_ids: set[str] = set()
        if group_id is None and (body.group_render_profile is not None or body.group_voice_binding is not None):
            group_mutation = self._segment_group_service.ensure_group(
                snapshot=working_snapshot,
                target_group_id=None,
                created_by="append",
            )
            working_snapshot = group_mutation.snapshot
            group_id = group_mutation.group.group_id
        elif group_id is not None:
            group_mutation = self._segment_group_service.ensure_group(
                snapshot=working_snapshot,
                target_group_id=group_id,
                created_by="append",
            )
            working_snapshot = group_mutation.snapshot
            existing_group_segment_ids = set(group_mutation.group.segment_ids)

        group_config_changed = body.group_render_profile is not None or body.group_voice_binding is not None
        if group_id is not None and body.group_render_profile is not None:
            working_snapshot = self._segment_group_service.update_group_render_profile(
                group_id,
                body.group_render_profile,
                snapshot=working_snapshot,
            ).snapshot
        if group_id is not None and body.group_voice_binding is not None:
            working_snapshot = self._segment_group_service.update_group_voice_binding(
                group_id,
                body.group_voice_binding,
                snapshot=working_snapshot,
            ).snapshot

        raw_segments = self._split_raw_segments(body.raw_text, segment_boundary_mode=body.segment_boundary_mode)
        mutation = self._segment_service.append_segments(
            after_segment_id=after_segment_id,
            raw_segments=raw_segments,
            text_language=body.text_language,
            group_id=group_id,
            snapshot=working_snapshot,
        )
        if group_id is not None:
            mutation_snapshot = self._segment_group_service.attach_segments(
                snapshot=mutation.snapshot,
                group_id=group_id,
                segment_ids=[segment.segment_id for segment in mutation.segments],
            ).snapshot
        else:
            mutation_snapshot = mutation.snapshot
        self._preserve_custom_reference_bindings(before_snapshot, mutation_snapshot)
        rerender_existing_segment_ids = existing_group_segment_ids if group_config_changed else set()
        marked_snapshot = self._mark_segments_for_rerender(
            snapshot=mutation_snapshot,
            segment_ids=rerender_existing_segment_ids,
        )
        changed_segment_ids = {segment.segment_id for segment in mutation.segments} | rerender_existing_segment_ids
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=marked_snapshot,
            changed_segment_ids=changed_segment_ids,
            change_reason="append",
        )
        return self._enqueue_edit_job(
            job_kind="append",
            message=f"已创建追加作业，新增 {len(mutation.segments)} 个目标段。",
            snapshot=marked_snapshot,
            impact=impact,
        )

    def create_update_segment_job(self, segment_id: str, patch: UpdateSegmentRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.update_segment(segment_id, patch, snapshot=before_snapshot)
        impact = self._render_planner.for_segment_update(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            segment_id=segment_id,
        )
        return self._enqueue_edit_job(
            job_kind="segment_update",
            message=f"已创建改段作业，目标段 {segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_delete_segment_job(self, segment_id: str) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.delete_segment(segment_id, snapshot=before_snapshot)
        impact = self._render_planner.for_segment_delete(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            segment_id=segment_id,
        )
        return self._enqueue_edit_job(
            job_kind="segment_delete",
            message=f"已创建删段作业，目标段 {segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_swap_segments_job(self, body: SwapSegmentsRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.swap_segments(
            body.first_segment_id,
            body.second_segment_id,
            snapshot=before_snapshot,
        )
        impact = self._render_planner.for_segment_swap(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            swapped_segment_ids={body.first_segment_id, body.second_segment_id},
        )
        return self._enqueue_edit_job(
            job_kind="segment_swap",
            message=f"已创建换段作业，目标段 {body.first_segment_id} 与 {body.second_segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_move_range_job(self, body: MoveSegmentRangeRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.move_range(
            body.segment_ids,
            after_segment_id=body.after_segment_id,
            snapshot=before_snapshot,
        )
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            changed_segment_ids=set(body.segment_ids),
            change_reason="segment_move_range",
        )
        return self._enqueue_edit_job(
            job_kind="segment_move_range",
            message=f"已创建移段作业，目标段 {len(body.segment_ids)} 个。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_reorder_segments_job(self, body: ReorderSegmentsRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        self._assert_document_version_matches(
            expected_version=body.base_document_version,
            actual_version=before_snapshot.document_version,
        )
        mutation = self._segment_service.reorder_segments(
            body.ordered_segment_ids,
            snapshot=before_snapshot,
        )
        impact = self._render_planner.for_segment_reorder(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            reordered_segment_ids=set(body.ordered_segment_ids),
        )
        return self._enqueue_edit_job(
            job_kind="segment_reorder",
            message=f"已创建重排作业，目标段 {len(body.ordered_segment_ids)} 个。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_split_segment_job(self, body: SplitSegmentRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.split_segment(
            body.segment_id,
            left_text=body.left_text,
            right_text=body.right_text,
            text_language=body.text_language,
            snapshot=before_snapshot,
        )
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            changed_segment_ids={segment.segment_id for segment in mutation.segments},
            change_reason="segment_split",
        )
        return self._enqueue_edit_job(
            job_kind="segment_split",
            message=f"已创建拆段作业，目标段 {body.segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_merge_segments_job(self, body: MergeSegmentsRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._segment_service.merge_segments(
            body.left_segment_id,
            body.right_segment_id,
            snapshot=before_snapshot,
        )
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            changed_segment_ids={mutation.segment.segment_id} if mutation.segment is not None else set(),
            change_reason="segment_merge",
        )
        return self._enqueue_edit_job(
            job_kind="segment_merge",
            message=f"已创建合段作业，目标段 {body.left_segment_id} 与 {body.right_segment_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_update_edge_job(self, edge_id: str, patch: UpdateEdgeRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        mutation = self._edge_service.update_edge(edge_id, patch, snapshot=before_snapshot)
        impact = self._render_planner.for_edge_update(
            before_snapshot=before_snapshot,
            after_snapshot=mutation.snapshot,
            edge_id=edge_id,
            pause_only=mutation.pause_only,
        )
        return self._enqueue_edit_job(
            job_kind="edge_update",
            message=f"已创建边更新作业，目标边 {edge_id}。",
            snapshot=mutation.snapshot,
            impact=impact,
        )

    def create_patch_session_render_profile_job(self, patch: RenderProfilePatchRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        patch = self._prepare_render_profile_patch(patch)
        after_snapshot = self._segment_group_service.update_session_render_profile(patch, snapshot=before_snapshot)
        return self._enqueue_configuration_job(
            job_kind="session_render_profile_patch",
            message="已创建会话级渲染参数更新作业。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="session_render_profile_patch",
        )

    def create_patch_group_render_profile_job(
        self,
        group_id: str,
        patch: RenderProfilePatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        patch = self._prepare_render_profile_patch(patch)
        after_snapshot = self._segment_group_service.update_group_render_profile(
            group_id,
            patch,
            snapshot=before_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="group_render_profile_patch",
            message=f"已创建分组渲染参数更新作业，目标分组 {group_id}。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="group_render_profile_patch",
        )

    def create_patch_segment_render_profile_job(
        self,
        segment_id: str,
        patch: RenderProfilePatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        patch = self._prepare_render_profile_patch(patch)
        working_snapshot, profile = self._segment_group_service.create_render_profile(
            snapshot=before_snapshot,
            scope="segment",
            patch=patch,
            base_profile_id=self._resolve_segment_assigned_render_profile_id(before_snapshot, segment_id),
        )
        after_snapshot = self._segment_service.update_segment_render_profile(
            segment_id,
            profile.render_profile_id,
            snapshot=working_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="segment_render_profile_patch",
            message=f"已创建段级渲染参数更新作业，目标段 {segment_id}。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="segment_render_profile_patch",
        )

    def create_patch_session_voice_binding_job(self, patch: VoiceBindingPatchRequest) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        after_snapshot = self._segment_group_service.update_session_voice_binding(patch, snapshot=before_snapshot)
        return self._enqueue_configuration_job(
            job_kind="session_voice_binding_patch",
            message="已创建会话级 voice/model 绑定更新作业。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="session_voice_binding_patch",
        )

    def create_patch_group_voice_binding_job(
        self,
        group_id: str,
        patch: VoiceBindingPatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        after_snapshot = self._segment_group_service.update_group_voice_binding(
            group_id,
            patch,
            snapshot=before_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="group_voice_binding_patch",
            message=f"已创建分组 voice/model 绑定更新作业，目标分组 {group_id}。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="group_voice_binding_patch",
        )

    def create_patch_segment_voice_binding_job(
        self,
        segment_id: str,
        patch: VoiceBindingPatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        working_snapshot, binding = self._segment_group_service.create_voice_binding(
            snapshot=before_snapshot,
            scope="segment",
            patch=patch,
            base_binding_id=self._resolve_segment_assigned_voice_binding_id(before_snapshot, segment_id),
        )
        after_snapshot = self._segment_service.update_segment_voice_binding(
            segment_id,
            binding.voice_binding_id,
            snapshot=working_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="segment_voice_binding_patch",
            message=f"已创建段级 voice/model 绑定更新作业，目标段 {segment_id}。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="segment_voice_binding_patch",
        )

    def create_patch_segments_render_profile_batch_job(
        self,
        body: SegmentBatchRenderProfilePatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        prepared_patch = self._prepare_render_profile_patch(body.patch)
        working_snapshot, profile = self._segment_group_service.create_render_profile(
            snapshot=before_snapshot,
            scope="segment",
            patch=prepared_patch,
            base_profile_id=before_snapshot.default_render_profile_id,
        )
        after_snapshot = self._segment_service.update_segments_render_profile(
            body.segment_ids,
            profile.render_profile_id,
            snapshot=working_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="segment_render_profile_batch_patch",
            message=f"已创建段级批量渲染参数更新作业，目标段 {len(body.segment_ids)} 个。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="segment_render_profile_batch_patch",
        )

    def create_patch_segments_voice_binding_batch_job(
        self,
        body: SegmentBatchVoiceBindingPatchRequest,
    ) -> RenderJobAcceptedResponse:
        before_snapshot = self._session_service.get_head_snapshot()
        working_snapshot, binding = self._segment_group_service.create_voice_binding(
            snapshot=before_snapshot,
            scope="segment",
            patch=body.patch,
            base_binding_id=before_snapshot.default_voice_binding_id,
        )
        after_snapshot = self._segment_service.update_segments_voice_binding(
            body.segment_ids,
            binding.voice_binding_id,
            snapshot=working_snapshot,
        ).snapshot
        return self._enqueue_configuration_job(
            job_kind="segment_voice_binding_batch_patch",
            message=f"已创建段级批量 voice/model 绑定更新作业，目标段 {len(body.segment_ids)} 个。",
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            change_reason="segment_voice_binding_batch_patch",
        )

    def create_restore_baseline_job(self) -> RenderJobAcceptedResponse:
        self._assert_can_commit_configuration()
        try:
            self._runtime.assert_can_start()
        except RuntimeError as exc:
            raise ActiveRenderJobConflictError(str(exc)) from exc

        active_session = self._session_service.require_active_session()
        if active_session.baseline_snapshot_id is None:
            raise EditSessionNotFoundError("Baseline snapshot not found.")
        baseline_snapshot = self._repository.get_snapshot(active_session.baseline_snapshot_id)
        if baseline_snapshot is None:
            raise EditSessionNotFoundError("Baseline snapshot not found.")
        current_snapshot = self._session_service.get_head_snapshot()
        restored_snapshot = baseline_snapshot.model_copy(
            deep=True,
            update={
                "snapshot_kind": "head",
                "document_version": current_snapshot.document_version + 1,
            },
        )
        return self._enqueue_edit_job(
            job_kind="restore_baseline",
            message="已创建恢复基线作业。",
            snapshot=restored_snapshot,
            impact=TargetedRenderPlan(),
            skip_render=True,
            skip_compose=True,
            history_label="恢复基线",
        )

    def undo(self):
        return self._step_history(direction="undo")

    def redo(self):
        return self._step_history(direction="redo")

    def _step_history(self, *, direction: str):
        with self._runtime.lifecycle_lock:
            self._assert_can_commit_configuration()
            try:
                self._runtime.assert_can_start()
            except RuntimeError as exc:
                raise ActiveRenderJobConflictError(str(exc)) from exc

            active_session = self._session_service.require_active_session()
            if direction == "undo":
                entry = self._repository.resolve_undo_entry(
                    active_session.document_id,
                    active_session.history_cursor,
                )
                if entry is None:
                    raise SnapshotStateError("Nothing to undo.")
            else:
                entry = self._repository.resolve_redo_entry(
                    active_session.document_id,
                    active_session.history_cursor,
                )
                if entry is None:
                    raise SnapshotStateError("Nothing to redo.")

            target_snapshot = self._repository.get_snapshot(entry.snapshot_id)
            if target_snapshot is None:
                raise EditSessionNotFoundError(f"History snapshot '{entry.snapshot_id}' not found.")

            with self._repository.transaction():
                self._checkpoint_service.clear_document_checkpoint(active_session.document_id)
                self._repository.upsert_active_session(
                    active_session.model_copy(
                        update={
                            "session_status": "ready",
                            "head_snapshot_id": target_snapshot.snapshot_id,
                            "history_cursor": entry.seq,
                            "active_job_id": None,
                            "updated_at": datetime.now(timezone.utc),
                        }
                    )
                )
            return self._session_service.get_snapshot()

    def apply_changes(self, request: ApplyChangesRequest) -> ApplyChangesResponse:
        with self._runtime.lifecycle_lock:
            return self._apply_changes_locked(request)

    def _apply_changes_locked(self, request: ApplyChangesRequest) -> ApplyChangesResponse:
        self._assert_can_commit_configuration()
        try:
            self._runtime.assert_can_start()
        except RuntimeError as exc:
            raise ActiveRenderJobConflictError(str(exc)) from exc

        active_session = self._session_service.require_active_session()
        before_snapshot = self._session_service.get_head_snapshot()
        self._assert_document_version_matches(
            expected_version=request.base_document_version,
            actual_version=before_snapshot.document_version,
        )

        working = before_snapshot.model_copy(
            deep=True,
            update={
                "snapshot_id": f"head-{uuid4().hex}",
                "snapshot_kind": "head",
                "document_version": before_snapshot.document_version + 1,
                "block_ids": [],
                "composition_manifest_id": None,
                "playback_map_version": None,
            },
        )

        id_mapping: dict[str, str] = {}
        dirty_text_or_new_ids: set[str] = set()
        modified_existing_ids: set[str] = set()
        delete_happened = False
        has_any_mutation = bool(
            request.default_config_patch is not None
            or request.apply_default_to_all
            or request.segment_ops
            or request.ordered_ids is not None
            or request.edge_patches
        )

        # 1. 项目默认配置与可选“应用到全部段”
        if request.default_config_patch is not None:
            if request.default_config_patch.render_profile is not None:
                prepared_patch = self._prepare_render_profile_patch(request.default_config_patch.render_profile)
                working = self._segment_group_service.update_session_render_profile(
                    prepared_patch,
                    snapshot=working,
                )
            if request.default_config_patch.voice_binding is not None:
                working = self._segment_group_service.update_session_voice_binding(
                    request.default_config_patch.voice_binding,
                    snapshot=working,
                )

        if request.apply_default_to_all:
            working.segments = [
                segment.model_copy(
                    deep=True,
                    update={
                        "render_profile_id": None,
                        "voice_binding_id": None,
                    },
                )
                for segment in working.segments
            ]

        # 2. 确定性段操作顺序：delete -> insert -> update
        delete_ops = [op for op in request.segment_ops if op.op == "delete"]
        insert_ops = [op for op in request.segment_ops if op.op == "insert"]
        update_ops = [op for op in request.segment_ops if op.op == "update"]

        for op in delete_ops:
            target_id = op.segment_id
            next_segments = [item for item in working.segments if item.segment_id != target_id]
            if len(next_segments) == len(working.segments):
                raise EditSessionNotFoundError(f"Segment '{target_id}' not found.")
            working.segments = next_segments
            delete_happened = True

        default_lang = (
            active_session.initialize_request.text_language
            if active_session.initialize_request is not None
            else "auto"
        )
        for op in insert_ops:
            assert op.local_id is not None and op.text is not None
            if op.local_id in id_mapping:
                raise ValueError(f"Duplicate local_id '{op.local_id}' in apply-changes.")
            insert_index = 0
            if op.after_id is not None:
                anchor_id = id_mapping.get(op.after_id, op.after_id)
                insert_index = next(
                    (idx + 1 for idx, item in enumerate(working.segments) if item.segment_id == anchor_id),
                    -1,
                )
                if insert_index < 0:
                    raise EditSessionNotFoundError(f"Segment '{op.after_id}' not found.")

            seg_lang = op.text_language or default_lang
            standardized = standardize_segment_text(op.text, seg_lang)
            profile_id: str | None = None
            binding_id: str | None = None
            if op.render_profile is not None:
                prepared_patch = self._prepare_render_profile_patch(op.render_profile)
                working, created_profile = self._segment_group_service.create_render_profile(
                    snapshot=working,
                    scope="segment",
                    patch=prepared_patch,
                    base_profile_id=working.default_render_profile_id,
                )
                profile_id = created_profile.render_profile_id
            if op.binding is not None:
                working, created_binding = self._segment_group_service.create_voice_binding(
                    snapshot=working,
                    scope="segment",
                    patch=op.binding,
                    base_binding_id=working.default_voice_binding_id,
                )
                binding_id = created_binding.voice_binding_id

            new_segment = self._segment_service._build_editable_segment(
                document_id=working.document_id,
                text_language=seg_lang,
                standardized=standardized,
                render_profile_id=profile_id,
                voice_binding_id=binding_id,
            )
            working.segments.insert(insert_index, new_segment)
            id_mapping[op.local_id] = new_segment.segment_id
            dirty_text_or_new_ids.add(new_segment.segment_id)

        if not working.segments:
            raise ValueError("Document must retain at least one segment.")

        for op in update_ops:
            assert op.segment_id is not None
            target_id = id_mapping.get(op.segment_id, op.segment_id)
            target_index = next(
                (idx for idx, item in enumerate(working.segments) if item.segment_id == target_id),
                None,
            )
            if target_index is None:
                raise EditSessionNotFoundError(f"Segment '{op.segment_id}' not found.")

            current_seg = working.segments[target_index]
            updated_seg = current_seg.model_copy(deep=True)
            if op.text is not None or op.text_language is not None:
                next_lang = op.text_language or current_seg.text_language
                next_text = op.text if op.text is not None else current_seg.text
                standardized = standardize_segment_text(next_text, next_lang)
                if any(
                    (
                        standardized.text != current_seg.text,
                        next_lang != current_seg.text_language,
                        standardized.detected_language != current_seg.detected_language,
                        standardized.inference_exclusion_reason != current_seg.inference_exclusion_reason,
                        standardized.risk_flags != current_seg.risk_flags,
                    )
                ):
                    updated_seg.text = standardized.text
                    updated_seg.text_language = next_lang
                    updated_seg.detected_language = standardized.detected_language
                    updated_seg.inference_exclusion_reason = standardized.inference_exclusion_reason
                    updated_seg.risk_flags = standardized.risk_flags
                    dirty_text_or_new_ids.add(target_id)
                    modified_existing_ids.add(target_id)

            if op.clear_render_profile_override:
                updated_seg.render_profile_id = None
            elif op.render_profile is not None:
                prepared_patch = self._prepare_render_profile_patch(op.render_profile)
                working, created_profile = self._segment_group_service.create_render_profile(
                    snapshot=working,
                    scope="segment",
                    patch=prepared_patch,
                    base_profile_id=self._resolve_segment_assigned_render_profile_id(working, target_id),
                )
                updated_seg.render_profile_id = created_profile.render_profile_id

            if op.clear_binding_override:
                updated_seg.voice_binding_id = None
            elif op.binding is not None:
                working, created_binding = self._segment_group_service.create_voice_binding(
                    snapshot=working,
                    scope="segment",
                    patch=op.binding,
                    base_binding_id=self._resolve_segment_assigned_voice_binding_id(working, target_id),
                )
                updated_seg.voice_binding_id = created_binding.voice_binding_id

            working.segments[target_index] = updated_seg

        # 3. 重排
        order_changed = False
        if request.ordered_ids is not None:
            mapped_order = [id_mapping.get(item, item) for item in request.ordered_ids]
            if len(set(mapped_order)) != len(mapped_order):
                raise ValueError("ordered_ids must be unique.")
            segment_by_id = {segment.segment_id: segment for segment in working.segments}
            if len(mapped_order) != len(segment_by_id) or set(mapped_order) != set(segment_by_id):
                raise ValueError("ordered_ids must match surviving segments exactly.")
            if [segment.segment_id for segment in working.segments] != mapped_order:
                order_changed = True
                working.segments = [segment_by_id[segment_id] for segment_id in mapped_order]

        working.segments = self._segment_service._normalize_segment_order(working.segments)

        # 4. 重建邻接边并应用 edge_patches
        before_pairs = {(edge.left_segment_id, edge.right_segment_id) for edge in before_snapshot.edges}
        working.edges = self._edge_service.rebuild_neighbor_edges(
            working.segments,
            existing_edges=before_snapshot.edges,
            default_pause_duration_seconds=self._segment_service._default_pause_duration_seconds(),
            default_boundary_strategy="crossfade_only" if order_changed else "latent_overlap_then_equal_power_crossfade",
            lock_new_boundary_strategy=order_changed,
        )
        new_neighbor_edge_ids = {
            edge.edge_id
            for edge in working.edges
            if (edge.left_segment_id, edge.right_segment_id) not in before_pairs
        }
        changed_edge_ids: set[str] = set()
        pause_changed = False
        edge_index_by_pair = {
            (edge.left_segment_id, edge.right_segment_id): idx
            for idx, edge in enumerate(working.edges)
        }
        for edge_patch in request.edge_patches:
            left_id = id_mapping.get(edge_patch.left_id, edge_patch.left_id)
            right_id = id_mapping.get(edge_patch.right_id, edge_patch.right_id)
            edge_idx = edge_index_by_pair.get((left_id, right_id))
            if edge_idx is None:
                raise EditSessionNotFoundError(
                    f"Edge between '{edge_patch.left_id}' and '{edge_patch.right_id}' not found."
                )
            current_edge = working.edges[edge_idx]
            next_edge = current_edge.model_copy(deep=True)
            if (
                edge_patch.pause_duration_seconds is not None
                and edge_patch.pause_duration_seconds != current_edge.pause_duration_seconds
            ):
                next_edge.pause_duration_seconds = edge_patch.pause_duration_seconds
                pause_changed = True
            if edge_patch.boundary_strategy is not None:
                if (
                    current_edge.boundary_strategy_locked
                    and edge_patch.boundary_strategy != current_edge.boundary_strategy
                ):
                    raise ValueError("该拼接边界策略已锁定，暂不支持修改。")
                if edge_patch.boundary_strategy != current_edge.boundary_strategy:
                    next_edge.boundary_strategy = edge_patch.boundary_strategy
                    next_edge.edge_version = current_edge.edge_version + 1
                    changed_edge_ids.add(next_edge.edge_id)
            working.edges[edge_idx] = next_edge

        # 5. 计算配置指纹变更导致的受影响段
        config_changed_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=working,
        )
        inserted_ids_set = set(id_mapping.values())
        dirty_all_ids = dirty_text_or_new_ids | config_changed_ids
        existing_bump_ids = (dirty_all_ids - inserted_ids_set) | modified_existing_ids

        if request.target_segment_ids:
            surviving_ids = {segment.segment_id for segment in working.segments}
            explicit_targets: set[str] = set()
            for raw_id in request.target_segment_ids:
                mapped_id = id_mapping.get(raw_id, raw_id)
                if mapped_id not in surviving_ids:
                    raise EditSessionNotFoundError(f"Segment '{raw_id}' not found.")
                explicit_targets.add(mapped_id)
            dirty_all_ids |= explicit_targets
            existing_bump_ids |= explicit_targets - inserted_ids_set

        if existing_bump_ids:
            working = self._mark_segments_for_rerender(
                snapshot=working,
                segment_ids=existing_bump_ids,
            )

        working.segment_ids = [segment.segment_id for segment in working.segments]
        working.edge_ids = [edge.edge_id for edge in working.edges]

        history_label = request.history_label or "批编辑更新"

        # 6. 非触发渲染分支：直接单事务保存草稿态快照并记入历史
        if not request.trigger_render:
            if not has_any_mutation:
                summary = self._repository.get_history_summary(
                    active_session.document_id,
                    active_session.history_cursor,
                )
                return ApplyChangesResponse(
                    document_version=before_snapshot.document_version,
                    id_mapping=id_mapping,
                    job=None,
                    snapshot=self._session_service.get_snapshot(),
                    history=summary,
                )
            if working.timeline_manifest_id is not None:
                current_timeline = self._asset_store.load_timeline_manifest(working.timeline_manifest_id)
                next_timeline = self._session_service._build_committed_timeline_manifest(  # noqa: SLF001
                    current_timeline=current_timeline,
                    snapshot=working,
                    document_version=working.document_version,
                )
                self._asset_store.write_formal_json_atomic(
                    f"timelines/{next_timeline.timeline_manifest_id}/manifest.json",
                    next_timeline.model_dump(mode="json"),
                )
                working = working.model_copy(
                    deep=True,
                    update={
                        "timeline_manifest_id": next_timeline.timeline_manifest_id,
                        "block_ids": [entry.block_asset_id for entry in next_timeline.block_entries],
                        "playback_map_version": working.document_version,
                    },
                )
            with self._repository.transaction():
                self._repository.save_snapshot(working)
                self._checkpoint_service.clear_document_checkpoint(active_session.document_id)
                history_cursor, summary = self._repository.push_history_entry(
                    active_session.document_id,
                    working.snapshot_id,
                    history_label,
                    current_cursor=active_session.history_cursor,
                )
                self._repository.upsert_active_session(
                    active_session.model_copy(
                        update={
                            "session_status": "ready",
                            "head_snapshot_id": working.snapshot_id,
                            "history_cursor": history_cursor,
                            "active_job_id": None,
                            "updated_at": datetime.now(timezone.utc),
                        }
                    )
                )
            return ApplyChangesResponse(
                document_version=working.document_version,
                id_mapping=id_mapping,
                job=None,
                snapshot=self._session_service.get_snapshot(),
                history=summary,
            )

        # 7. 触发渲染分支：合并所有 pending/未产出段与受影响边并原子入队渲染
        pending_segment_ids = {
            segment.segment_id
            for segment in working.segments
            if segment.render_status != "ready" or not segment.render_asset_id
        }
        render_target_ids = dirty_all_ids | pending_segment_ids
        touching_edges = {
            edge.edge_id
            for edge in working.edges
            if edge.left_segment_id in render_target_ids or edge.right_segment_id in render_target_ids
        }
        target_edge_ids = touching_edges | changed_edge_ids | new_neighbor_edge_ids

        if not render_target_ids and not target_edge_ids and not pause_changed and not order_changed and not delete_happened:
            summary = self._repository.get_history_summary(
                active_session.document_id,
                active_session.history_cursor,
            )
            return ApplyChangesResponse(
                document_version=before_snapshot.document_version,
                id_mapping=id_mapping,
                job=None,
                snapshot=self._session_service.get_snapshot(),
                history=summary,
            )

        compose_only = len(render_target_ids) == 0 and len(target_edge_ids) == 0
        affected_for_blocks = render_target_ids | {
            seg_id
            for edge in working.edges
            if edge.edge_id in target_edge_ids or pause_changed
            for seg_id in (edge.left_segment_id, edge.right_segment_id)
        }
        if delete_happened or order_changed or not affected_for_blocks:
            affected_for_blocks = {segment.segment_id for segment in working.segments}

        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=working,
            changed_segment_ids=render_target_ids,
            change_reason="apply_changes",
            compose_only=compose_only,
            target_edge_ids=target_edge_ids,
        )
        impact = TargetedRenderPlan(
            target_segment_ids=impact.target_segment_ids,
            target_edge_ids=impact.target_edge_ids,
            target_block_ids=self._render_planner._collect_block_ids(working, affected_for_blocks),
            compose_only=compose_only,
            earliest_changed_order_key=min(
                (segment.order_key for segment in working.segments if segment.segment_id in affected_for_blocks),
                default=1,
            ),
            timeline_reflow_required=True,
            change_reason="apply_changes",
        )
        accepted = self._enqueue_edit_job_locked(
            job_kind="apply_changes",
            message="已创建批变更渲染作业。",
            snapshot=working,
            impact=impact,
            history_label=history_label,
        )
        summary = self._repository.get_history_summary(
            active_session.document_id,
            active_session.history_cursor,
        )
        return ApplyChangesResponse(
            document_version=working.document_version,
            id_mapping=id_mapping,
            job=accepted.job,
            snapshot=None,
            history=summary,
        )

    def commit_update_edge(self, edge_id: str, patch: UpdateEdgeRequest) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        after_snapshot = self._edge_service.update_edge(edge_id, patch, snapshot=before_snapshot).snapshot
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )

    def commit_patch_session_render_profile(self, patch: RenderProfilePatchRequest) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        patch = self._prepare_render_profile_patch(patch)
        after_snapshot = self._segment_group_service.update_session_render_profile(patch, snapshot=before_snapshot)
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def commit_patch_session_voice_binding(self, patch: VoiceBindingPatchRequest) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        after_snapshot = self._segment_group_service.update_session_voice_binding(patch, snapshot=before_snapshot)
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def commit_patch_segment_render_profile(
        self,
        segment_id: str,
        patch: RenderProfilePatchRequest,
    ) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        patch = self._prepare_render_profile_patch(patch)
        working_snapshot, profile = self._segment_group_service.create_render_profile(
            snapshot=before_snapshot,
            scope="segment",
            patch=patch,
            base_profile_id=self._resolve_segment_assigned_render_profile_id(before_snapshot, segment_id),
        )
        after_snapshot = self._segment_service.update_segment_render_profile(
            segment_id,
            profile.render_profile_id,
            snapshot=working_snapshot,
        ).snapshot
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def commit_patch_segment_voice_binding(
        self,
        segment_id: str,
        patch: VoiceBindingPatchRequest,
    ) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        working_snapshot, binding = self._segment_group_service.create_voice_binding(
            snapshot=before_snapshot,
            scope="segment",
            patch=patch,
            base_binding_id=self._resolve_segment_assigned_voice_binding_id(before_snapshot, segment_id),
        )
        after_snapshot = self._segment_service.update_segment_voice_binding(
            segment_id,
            binding.voice_binding_id,
            snapshot=working_snapshot,
        ).snapshot
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def commit_patch_segments_render_profile_batch(
        self,
        body: SegmentBatchRenderProfilePatchRequest,
    ) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        prepared_patch = self._prepare_render_profile_patch(body.patch)
        working_snapshot, profile = self._segment_group_service.create_render_profile(
            snapshot=before_snapshot,
            scope="segment",
            patch=prepared_patch,
            base_profile_id=before_snapshot.default_render_profile_id,
        )
        after_snapshot = self._segment_service.update_segments_render_profile(
            body.segment_ids,
            profile.render_profile_id,
            snapshot=working_snapshot,
        ).snapshot
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def commit_patch_segments_voice_binding_batch(
        self,
        body: SegmentBatchVoiceBindingPatchRequest,
    ) -> ConfigurationCommitResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        working_snapshot, binding = self._segment_group_service.create_voice_binding(
            snapshot=before_snapshot,
            scope="segment",
            patch=body.patch,
            base_binding_id=before_snapshot.default_voice_binding_id,
        )
        after_snapshot = self._segment_service.update_segments_voice_binding(
            body.segment_ids,
            binding.voice_binding_id,
            snapshot=working_snapshot,
        ).snapshot
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        return self._session_service.commit_configuration_snapshot(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            pending_segment_ids=changed_segment_ids,
        )

    def create_rerender_segment_job(self, segment_id: str) -> RenderJobAcceptedResponse:
        self._assert_can_commit_configuration()
        before_snapshot = self._session_service.get_head_snapshot()
        target_segment = next(
            (segment for segment in before_snapshot.segments if segment.segment_id == segment_id),
            None,
        )
        if target_segment is None:
            raise EditSessionNotFoundError(f"Segment '{segment_id}' not found.")
        after_snapshot = self._mark_segments_for_rerender(
            snapshot=before_snapshot,
            segment_ids={segment_id},
        ).model_copy(
            deep=True,
            update={"document_version": before_snapshot.document_version + 1},
        )
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
            changed_segment_ids={segment_id},
            change_reason="segment_rerender",
        )
        return self._enqueue_edit_job(
            job_kind="segment_rerender",
            message=f"已创建段重推理作业，目标段 {segment_id}。",
            snapshot=after_snapshot,
            impact=impact,
        )

    @runtime_job_diagnostics
    def run_initialize_job(self, job_id: str) -> None:
        request = self._queued_requests.get(job_id)
        job = self.get_job(job_id)
        if request is None or job is None:
            raise EditSessionNotFoundError(f"Render job '{job_id}' not found.")

        plan = RenderPlan(
            job_id=job_id,
            job_kind="initialize",
            document_id=job.document_id,
            request=request,
            history_label="初始化生成",
        )
        try:
            self._run_transaction(plan)
            completed_job = self._runtime.get_job(job_id)
            if completed_job is not None and completed_job.status != "completed":
                self._publish_terminal_job_state(
                    job_id,
                    status="completed",
                    phase="completed",
                    progress_mode="determinate",
                    progress=1.0,
                    message="初始化渲染完成。",
                    result_document_version=1,
                    completed_segments=len(plan.segments),
                    total_segments=len(plan.segments),
                    current_segment_id=None,
                    current_segment_index=len(plan.segments),
                    total_segment_count=len(plan.segments),
                    current_block_index=len(plan.blocks),
                    total_block_count=len(plan.blocks),
                )
        except _PartialRenderCommitted:
            self._persist_runtime_job(job_id)
        except (_CancelledJobError, InferenceCancelledError) as exc:
            record_cancellation(exc)
            try:
                self._commit_partial_after_segment(plan, status="cancelled_partial")
            except _PartialRenderCommitted:
                self._persist_runtime_job(job_id)
            except Exception as exc:
                self._log_background_job_failure(
                    job_kind=plan.job_kind,
                    job_id=job_id,
                    document_id=job.document_id,
                    phase="run_initialize_job",
                    exc=exc,
                )
                self._handle_unexpected_failure(plan, "run_initialize_job", exc)
                self._mark_session_failed(job.document_id)
        except RuntimeFailure as exc:
            self._handle_runtime_failure(plan, exc)
            self._mark_session_failed(job.document_id)
        except Exception as exc:
            self._log_background_job_failure(
                job_kind=plan.job_kind,
                job_id=job_id,
                document_id=job.document_id,
                phase="run_initialize_job",
                exc=exc,
            )
            self._handle_unexpected_failure(plan, "run_initialize_job", exc)
            self._mark_session_failed(job.document_id)
        finally:
            self._queued_requests.pop(job_id, None)

    @runtime_job_diagnostics
    def run_edit_job(self, job_id: str) -> None:
        queued_job = self._queued_edit_jobs.get(job_id)
        job = self.get_job(job_id)
        if queued_job is None or job is None:
            raise EditSessionNotFoundError(f"Render job '{job_id}' not found.")

        plan = RenderPlan(
            job_id=job_id,
            job_kind=queued_job.job_kind,
            document_id=queued_job.snapshot.document_id,
            request=queued_job.request,
            snapshot=queued_job.snapshot.model_copy(deep=True),
            document_version=queued_job.snapshot.document_version,
            segments=[segment.model_copy(deep=True) for segment in queued_job.snapshot.segments],
            edges=[edge.model_copy(deep=True) for edge in queued_job.snapshot.edges],
            groups=[group.model_copy(deep=True) for group in queued_job.snapshot.groups],
            render_profiles=[profile.model_copy(deep=True) for profile in queued_job.snapshot.render_profiles],
            voice_bindings=[binding.model_copy(deep=True) for binding in queued_job.snapshot.voice_bindings],
            default_render_profile_id=queued_job.snapshot.default_render_profile_id,
            default_voice_binding_id=queued_job.snapshot.default_voice_binding_id,
            target_segment_ids=set(queued_job.target_segment_ids),
            target_edge_ids=set(queued_job.target_edge_ids),
            target_block_ids=set(queued_job.target_block_ids),
            compose_only=queued_job.compose_only,
            earliest_changed_order_key=queued_job.earliest_changed_order_key,
            timeline_reflow_required=queued_job.timeline_reflow_required,
            change_reason=queued_job.change_reason,
            skip_render=queued_job.skip_render,
            skip_compose=queued_job.skip_compose,
            history_label=queued_job.history_label,
        )
        try:
            self._run_transaction(plan)
            completed_job = self._runtime.get_job(job_id)
            if completed_job is not None and completed_job.status != "completed":
                completed_count = self._edit_inference_target_count(plan)
                self._publish_terminal_job_state(
                    job_id,
                    status="completed",
                    phase="completed",
                    progress_mode="determinate",
                    progress=1.0,
                    message="编辑作业已完成。",
                    result_document_version=plan.document_version,
                    completed_segments=completed_count,
                    total_segments=completed_count,
                    current_segment_id=None,
                    current_segment_index=completed_count,
                    total_segment_count=completed_count,
                    document_segment_count=len(plan.segments),
                    current_block_index=len(plan.blocks),
                    total_block_count=len(plan.blocks),
                )
        except _PartialRenderCommitted:
            self._persist_runtime_job(job_id)
        except (_CancelledJobError, InferenceCancelledError) as exc:
            record_cancellation(exc)
            try:
                self._commit_partial_after_segment(plan, status="cancelled_partial")
            except _PartialRenderCommitted:
                self._persist_runtime_job(job_id)
            except Exception as exc:
                self._log_background_job_failure(
                    job_kind=plan.job_kind,
                    job_id=job_id,
                    document_id=job.document_id,
                    phase="run_edit_job",
                    exc=exc,
                )
                self._handle_unexpected_failure(plan, "run_edit_job", exc)
        except RuntimeFailure as exc:
            self._handle_runtime_failure(plan, exc)
        except Exception as exc:
            self._log_background_job_failure(
                job_kind=plan.job_kind,
                job_id=job_id,
                document_id=job.document_id,
                phase="run_edit_job",
                exc=exc,
            )
            self._handle_unexpected_failure(plan, "run_edit_job", exc)
        finally:
            self._queued_edit_jobs.pop(job_id, None)

    def cancel_job(self, job_id: str) -> bool:
        accepted = self._runtime.request_cancel(job_id)
        if accepted:
            self._persist_runtime_job(job_id)
        return accepted

    def pause_job(self, job_id: str) -> bool:
        accepted = self._runtime.request_pause(job_id)
        if accepted:
            self._persist_runtime_job(job_id)
        return accepted

    def create_resume_job(self, job_id: str) -> RenderJobAcceptedResponse:
        with self._runtime.lifecycle_lock:
            return self._create_resume_job_locked(job_id)

    def _create_resume_job_locked(self, job_id: str) -> RenderJobAcceptedResponse:
        self._assert_can_commit_configuration()
        active_session = self._session_service.require_active_session()
        checkpoint = self._checkpoint_service.get_current_checkpoint(active_session.document_id)
        if checkpoint is None or checkpoint.job_id != job_id or checkpoint.status not in {"paused", "resumable"}:
            raise EditSessionNotFoundError(f"Resumable checkpoint for job '{job_id}' not found.")
        # A portable project persists checkpoint roots, not the old runtime's
        # job history.  The current document/checkpoint is the recovery authority.
        if active_session.head_snapshot_id != checkpoint.head_snapshot_id:
            raise SnapshotStateError("Checkpoint no longer matches the current document head.")
        head_snapshot = self._repository.get_snapshot(checkpoint.head_snapshot_id)
        working_snapshot = self._repository.get_snapshot(checkpoint.working_snapshot_id)
        if working_snapshot is None:
            raise EditSessionNotFoundError(f"Checkpoint working snapshot for job '{job_id}' not found.")
        if (
            head_snapshot is None
            or head_snapshot.document_id != active_session.document_id
            or working_snapshot.document_id != active_session.document_id
            or head_snapshot.document_version != checkpoint.document_version
            or working_snapshot.document_version != checkpoint.document_version
            or head_snapshot.timeline_manifest_id != checkpoint.timeline_manifest_id
        ):
            raise SnapshotStateError("Checkpoint snapshots do not match the current recovery state.")
        ordered_segments = sorted(working_snapshot.segments, key=lambda item: item.order_key)
        ordered_ids = [segment.segment_id for segment in ordered_segments]
        completed = checkpoint.completed_segment_ids
        remaining = checkpoint.remaining_segment_ids
        cursor = checkpoint.next_segment_cursor
        if (
            len(set(ordered_ids)) != len(ordered_ids)
            or not remaining
            or cursor != len(completed)
            or not 0 <= cursor <= len(ordered_ids)
            or ordered_ids[:cursor] != completed
            or ordered_ids[cursor:] != remaining
            or [segment.segment_id for segment in sorted(head_snapshot.segments, key=lambda item: item.order_key)] != completed
        ):
            raise SnapshotStateError("Checkpoint segment partition is invalid.")
        head_by_id = {segment.segment_id: segment for segment in head_snapshot.segments}
        for segment in ordered_segments[:cursor]:
            committed = head_by_id[segment.segment_id]
            if (
                segment.render_status != "ready"
                or not segment.render_asset_id
                or committed.render_asset_id != segment.render_asset_id
                or committed.render_version != segment.render_version
            ):
                raise SnapshotStateError("Checkpoint completed segment is not committed.")
            try:
                asset = self._asset_store.load_segment_asset(segment.render_asset_id)
            except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error) as exc:
                raise SnapshotStateError("Checkpoint completed segment material is unavailable.") from exc
            if (
                asset.render_asset_id != segment.render_asset_id
                or asset.segment_id != segment.segment_id
                or asset.render_version != segment.render_version
            ):
                raise SnapshotStateError("Checkpoint completed segment material does not match its identity.")
        try:
            timeline = self._asset_store.load_timeline_manifest(checkpoint.timeline_manifest_id)
            if timeline.document_id != active_session.document_id or timeline.document_version != checkpoint.document_version:
                raise SnapshotStateError("Checkpoint timeline does not match its document.")
            for block in timeline.block_entries:
                material = self._asset_store.load_block_asset(block.block_asset_id)
                if (
                    material.block_asset_id != block.block_asset_id
                    or material.segment_ids != block.segment_ids
                    or material.sample_rate != timeline.sample_rate
                    or material.audio_sample_count != material.audio.size
                    or material.audio_sample_count != block.audio_sample_count
                ):
                    raise SnapshotStateError("Checkpoint playback material does not match its timeline.")
        except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error) as exc:
            raise SnapshotStateError("Checkpoint playback material is unavailable.") from exc
        resumed_snapshot = working_snapshot.model_copy(
            deep=True,
            update={"document_version": checkpoint.document_version + 1},
        )
        remaining_segment_ids = set(checkpoint.remaining_segment_ids)
        first_remaining_order_key = next(
            (
                segment.order_key
                for segment in sorted(resumed_snapshot.segments, key=lambda item: item.order_key)
                if segment.segment_id in remaining_segment_ids
            ),
            None,
        )
        impact = TargetedRenderPlan(
            target_segment_ids=remaining_segment_ids,
            target_edge_ids={
                edge.edge_id
                for edge in resumed_snapshot.edges
                if edge.left_segment_id in remaining_segment_ids or edge.right_segment_id in remaining_segment_ids
            },
            target_block_ids=set(),
            compose_only=False,
            earliest_changed_order_key=first_remaining_order_key,
            timeline_reflow_required=True,
            change_reason="resume",
        )
        accepted = self._enqueue_edit_job(
            job_kind="resume",
            message=f"已创建恢复作业，继续渲染 {len(remaining_segment_ids)} 个剩余段。",
            snapshot=resumed_snapshot,
            impact=impact,
        )
        resumed_job = self.get_job(accepted.job.job_id)
        if resumed_job is not None:
            self._runtime.emit_event(
                resumed_job.job_id,
                "job_resumed",
                {
                    "source_job_id": job_id,
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "remaining_segment_ids": checkpoint.remaining_segment_ids,
                },
            )
        return accepted

    def get_job(self, job_id: str) -> RenderJobResponse | None:
        runtime_job = self._runtime.get_job(job_id)
        if runtime_job is not None:
            return runtime_job
        record = self._repository.get_render_job(job_id)
        if record is None:
            return None
        return RenderJobResponse.model_validate(record.model_dump())

    def get_snapshot(self):
        return self._session_service.get_snapshot()

    def get_head_snapshot(self) -> DocumentSnapshot:
        return self._session_service.get_head_snapshot()

    def list_segments(self, *, limit: int, cursor: int | None):
        return self._segment_service.list_segments(limit=limit, cursor=cursor)

    def list_edges(self, *, limit: int, cursor: int | None):
        return self._edge_service.list_edges(limit=limit, cursor=cursor)

    def list_groups(self) -> GroupListResponse:
        return self._session_service.get_groups()

    def list_render_profiles(self) -> RenderProfileListResponse:
        return self._session_service.get_render_profiles()

    def list_voice_bindings(self) -> VoiceBindingListResponse:
        return self._session_service.get_voice_bindings()

    def get_composition_response(self) -> CompositionResponse:
        snapshot = self._session_service.get_head_snapshot()
        export_job = self._repository.get_latest_completed_export_job(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            export_kind="composition",
        )
        if export_job is None or export_job.output_manifest is None or export_job.output_manifest.composition_manifest_id is None:
            raise EditSessionNotFoundError("Composition export not found for current document version.")
        asset_id = export_job.output_manifest.composition_manifest_id
        sample_rate = self._load_sample_rate(self._asset_store.composition_asset_path(asset_id), asset_id=asset_id)
        return CompositionResponse(
            composition_manifest_id=asset_id,
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            materialized_audio_available=True,
            audio_delivery=self._audio_delivery_service.build_descriptor(
                asset_id=asset_id,
                audio_url=f"/v1/edit-session/assets/compositions/{asset_id}/audio",
                asset_path=self._asset_store.composition_asset_path(asset_id),
                sample_rate=sample_rate,
            ),
        )

    def get_playback_map_response(self) -> PlaybackMapResponse:
        snapshot = self._session_service.get_head_snapshot()
        composition_manifest_id = self._get_available_composition_manifest_id(snapshot)
        if snapshot.timeline_manifest_id is not None:
            timeline = self._asset_store.load_timeline_manifest(snapshot.timeline_manifest_id)
            return self._playback_map_service.rebuild(manifest=timeline).model_copy(
                update={"composition_manifest_id": composition_manifest_id}
            )
        playable_sample_span = (
            (0, max(segment.assembled_audio_span[1] for segment in snapshot.segments if segment.assembled_audio_span is not None))
            if any(segment.assembled_audio_span is not None for segment in snapshot.segments)
            else None
        )
        return PlaybackMapResponse(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            composition_manifest_id=composition_manifest_id,
            playable_sample_span=playable_sample_span,
            entries=[
                {
                    "segment_id": segment.segment_id,
                    "order_key": segment.order_key,
                    "audio_sample_span": segment.assembled_audio_span,
                }
                for segment in sorted(snapshot.segments, key=lambda item: item.order_key)
                if segment.assembled_audio_span is not None
            ],
        )

    def build_preview(self, request: PreviewRequest) -> PreviewPayload:
        snapshot = self._session_service.get_head_snapshot()
        if request.segment_id is not None:
            segment = next((item for item in snapshot.segments if item.segment_id == request.segment_id), None)
            if segment is None or segment.render_asset_id is None:
                raise EditSessionNotFoundError(f"Segment '{request.segment_id}' preview target not found.")
            sample_rate, audio = self._asset_store.load_wav_asset(
                self._asset_store.segment_asset_path(segment.render_asset_id)
            )
            return PreviewPayload(
                preview_asset_id=f"preview-segment-{segment.render_asset_id}",
                preview_kind="segment",
                sample_rate=sample_rate,
                audio=audio,
            )

        if request.edge_id is not None:
            edge = next((item for item in snapshot.edges if item.edge_id == request.edge_id), None)
            if edge is None:
                raise EditSessionNotFoundError(f"Edge '{request.edge_id}' preview target not found.")
            segments_by_id = {segment.segment_id: segment for segment in snapshot.segments}
            left_segment = segments_by_id.get(edge.left_segment_id)
            right_segment = segments_by_id.get(edge.right_segment_id)
            if left_segment is None or right_segment is None:
                raise EditSessionNotFoundError(f"Edge '{request.edge_id}' preview target not found.")
            boundary_asset_id = build_boundary_asset_id(
                left_segment_id=edge.left_segment_id,
                left_render_version=left_segment.render_version,
                right_segment_id=edge.right_segment_id,
                right_render_version=right_segment.render_version,
                edge_version=edge.edge_version,
                boundary_strategy=edge.boundary_strategy,
            )
            sample_rate, audio = self._asset_store.load_wav_asset(
                self._asset_store.boundary_asset_path(boundary_asset_id)
            )
            return PreviewPayload(
                preview_asset_id=f"preview-edge-{boundary_asset_id}",
                preview_kind="edge",
                sample_rate=sample_rate,
                audio=audio,
            )

        assert request.block_id is not None
        if request.block_id not in snapshot.block_ids:
            raise EditSessionNotFoundError(f"Block '{request.block_id}' preview target not found.")
        sample_rate, audio = self._asset_store.load_wav_asset(self._asset_store.block_asset_path(request.block_id))
        return PreviewPayload(
            preview_asset_id=f"preview-block-{request.block_id}",
            preview_kind="block",
            sample_rate=sample_rate,
            audio=audio,
        )

    def get_preview_response(self, request: PreviewRequest) -> PreviewResponse:
        payload = self.build_preview(request)
        wav_bytes = build_wav_bytes(
            payload.sample_rate,
            float_audio_chunk_to_pcm16_bytes(payload.audio.astype(np.float32, copy=False)),
        )
        preview_record = self._asset_store.create_preview_asset(
            job_id=payload.preview_asset_id,
            preview_asset_id=payload.preview_asset_id,
            preview_kind=payload.preview_kind,
            payload=wav_bytes,
            ttl_seconds=self._preview_ttl_seconds,
        )
        return PreviewResponse(
            preview_asset_id=payload.preview_asset_id,
            preview_kind=payload.preview_kind,
            audio_delivery=self._audio_delivery_service.build_descriptor(
                asset_id=payload.preview_asset_id,
                audio_url=f"/v1/edit-session/assets/previews/{payload.preview_asset_id}/audio",
                asset_path=preview_record.asset_path,
                sample_rate=payload.sample_rate,
                expires_at=preview_record.expires_at,
            ),
        )

    def get_standardization_preview_response(
        self,
        request: StandardizationPreviewRequest,
    ) -> StandardizationPreviewResponse:
        preview = build_standardization_preview(
            raw_text=request.raw_text,
            text_language=request.text_language,
            segment_limit=request.segment_limit,
            cursor=request.cursor,
            include_language_analysis=request.include_language_analysis,
        )
        return StandardizationPreviewResponse(
            analysis_stage=preview.analysis_stage,
            document_char_count=preview.document_char_count,
            total_segments=preview.total_segments,
            next_cursor=preview.next_cursor,
            resolved_document_language=preview.resolved_document_language,
            language_detection_source=preview.language_detection_source,
            warnings=preview.warnings,
            segments=[
                StandardizationPreviewSegment(
                    order_key=segment.order_key,
                    text=segment.text,
                    detected_language=segment.detected_language,
                    inference_exclusion_reason=segment.inference_exclusion_reason,
                    warnings=segment.warnings,
                )
                for segment in preview.segments
            ],
        )

    def get_segment_asset_response(self, render_asset_id: str) -> SegmentAssetResponse:
        asset = self._load_segment_asset_or_404(render_asset_id)
        sample_rate = self._load_sample_rate(self._asset_store.segment_asset_path(render_asset_id), asset_id=render_asset_id)
        return SegmentAssetResponse(
            render_asset_id=asset.render_asset_id,
            segment_id=asset.segment_id,
            render_version=asset.render_version,
            audio_delivery=self._audio_delivery_service.build_descriptor(
                asset_id=asset.render_asset_id,
                audio_url=f"/v1/edit-session/assets/segments/{asset.render_asset_id}/audio",
                asset_path=self._asset_store.segment_asset_path(render_asset_id),
                sample_rate=sample_rate,
            ),
        )

    def get_boundary_asset_response(self, boundary_asset_id: str) -> BoundaryAssetResponse:
        asset = self._load_boundary_asset_or_404(boundary_asset_id)
        sample_rate = self._load_sample_rate(
            self._asset_store.boundary_asset_path(boundary_asset_id),
            asset_id=boundary_asset_id,
        )
        return BoundaryAssetResponse(
            boundary_asset_id=asset.boundary_asset_id,
            left_segment_id=asset.left_segment_id,
            right_segment_id=asset.right_segment_id,
            edge_version=asset.edge_version,
            audio_delivery=self._audio_delivery_service.build_descriptor(
                asset_id=asset.boundary_asset_id,
                audio_url=f"/v1/edit-session/assets/boundaries/{asset.boundary_asset_id}/audio",
                asset_path=self._asset_store.boundary_asset_path(boundary_asset_id),
                sample_rate=sample_rate,
            ),
        )

    def _run_transaction(self, plan: RenderPlan) -> None:
        if getattr(plan, "job_kind", "initialize") == "initialize":
            self._prepare(plan)
            self._render(plan)
            self._compose(plan)
            self._commit(plan)
            return
        self._prepare_edit(plan)
        self._render_edit(plan)
        self._compose(plan)
        self._commit_edit(plan)

    def _update_stage(self, job_id: str, stage: str, **changes: Any) -> None:
        self._runtime.update_stage(job_id, stage, **changes)

    def _enter_stage(
        self,
        job_id: str,
        *,
        phase: str,
        current_stage: str,
        stage: str,
        total: int,
        message: str,
        progress_mode: str = "indeterminate",
    ) -> None:
        self._update_stage(
            job_id,
            stage,
            state="running",
            completed=0,
            total=max(0, total),
            progress=0.0,
            current_checkpoint=None,
            current_id=None,
            message=message,
        )
        self._runtime.update_job(
            job_id,
            phase=phase,
            current_stage=current_stage,
            progress_mode=progress_mode,
            message=message,
        )

    def _complete_stage(self, job_id: str, stage: str, *, total: int, message: str = "") -> None:
        self._update_stage(
            job_id,
            stage,
            state="completed",
            completed=total,
            total=total,
            progress=1.0,
            current_id=None,
            current_checkpoint=None,
            message=message,
        )

    def _skip_stage(self, job_id: str, stage: str, *, message: str = "本作业无需执行该阶段。") -> None:
        self._update_stage(
            job_id,
            stage,
            state="skipped",
            completed=0,
            total=0,
            progress=0.0,
            current_id=None,
            current_checkpoint=None,
            message=message,
        )

    @staticmethod
    def _text_frontend_cache_key(segment, context: ReferenceContext) -> tuple[Any, ...]:
        return (
            context.runtime_model_revision or context.model_revision,
            context.runtime_processing_revision,
            context.backend_cache_key,
            context.reference_language,
            segment.text,
            getattr(segment, "text_language", "auto"),
            getattr(segment, "detected_language", "unknown"),
        )

    @classmethod
    def _estimate_artifact_bytes(cls, value: Any, *, _seen: set[int] | None = None) -> int:
        if value is None:
            return 0
        if _seen is None:
            _seen = set()
        object_id = id(value)
        if object_id in _seen:
            return 0
        if isinstance(value, (int, float, bool)):
            return 8
        if isinstance(value, str):
            return len(value.encode("utf-8", errors="ignore"))
        if isinstance(value, (bytes, bytearray, memoryview)):
            return len(value)
        _seen.add(object_id)
        numel = getattr(value, "numel", None)
        element_size = getattr(value, "element_size", None)
        if callable(numel) and callable(element_size):
            return int(numel()) * int(element_size())
        if isinstance(value, np.ndarray):
            return int(value.nbytes)
        if isinstance(value, Mapping):
            return sum(
                cls._estimate_artifact_bytes(k, _seen=_seen) + cls._estimate_artifact_bytes(v, _seen=_seen)
                for k, v in value.items()
            )
        if isinstance(value, (tuple, list, set, frozenset)):
            return sum(cls._estimate_artifact_bytes(item, _seen=_seen) for item in value)
        if is_dataclass(value):
            return sum(
                cls._estimate_artifact_bytes(getattr(value, item.name), _seen=_seen)
                for item in fields(value)
            )
        if hasattr(value, "__dict__"):
            return sum(cls._estimate_artifact_bytes(item, _seen=_seen) for item in vars(value).values())
        return 0

    def _get_cached_text_artifact(self, key: tuple[Any, ...]) -> TextFrontendArtifact | None:
        with self._text_frontend_cache_lock:
            artifact = self._text_frontend_cache.get(key)
            if artifact is not None:
                self._text_frontend_cache.move_to_end(key)
            return artifact

    def _put_cached_text_artifact(self, key: tuple[Any, ...], artifact: TextFrontendArtifact) -> None:
        size = max(1, self._estimate_artifact_bytes(artifact))
        with self._text_frontend_cache_lock:
            self._text_frontend_cache_bytes -= self._text_frontend_cache_sizes.pop(key, 0)
            self._text_frontend_cache.pop(key, None)
            # 单条超过总预算时不保留，确保缓存字节占用始终不越界。
            if self._text_frontend_cache_max_bytes <= 0 or size > self._text_frontend_cache_max_bytes:
                return
            self._text_frontend_cache[key] = artifact
            self._text_frontend_cache.move_to_end(key)
            self._text_frontend_cache_sizes[key] = size
            self._text_frontend_cache_bytes += size
            while self._text_frontend_cache and self._text_frontend_cache_bytes > self._text_frontend_cache_max_bytes:
                evicted_key, _ = self._text_frontend_cache.popitem(last=False)
                self._text_frontend_cache_bytes -= self._text_frontend_cache_sizes.pop(evicted_key, 0)

    def _get_all_cached_text_artifacts(
        self,
        entries: Iterable[tuple[Any, ReferenceContext]],
    ) -> dict[str, TextFrontendArtifact] | None:
        resolved: dict[str, TextFrontendArtifact] = {}
        with self._text_frontend_cache_lock:
            for segment, context in entries:
                key = self._text_frontend_cache_key(segment, context)
                artifact = self._text_frontend_cache.get(key)
                if artifact is None:
                    return None
                self._text_frontend_cache.move_to_end(key)
                resolved[segment.segment_id] = artifact
        return resolved if resolved else None

    def _prepare_text_artifact(
        self,
        *,
        plan: RenderPlan,
        segment,
        context: ReferenceContext,
    ) -> TextFrontendArtifact | None:
        key = self._text_frontend_cache_key(segment, context)
        cached = self._get_cached_text_artifact(key)
        if cached is not None:
            return cached
        artifact = self._gateway.prepare_segment_text(
            segment,
            context,
            progress_callback=self._build_segment_stage_callback(plan.job_id, "text_frontend"),
            should_cancel=self._build_cancel_checker(plan),
        )
        if artifact is not None:
            self._put_cached_text_artifact(key, artifact)
        return artifact

    def _ensure_model_ready_stage(self, job_id: str, resolved_context: ResolvedRenderContext) -> None:
        readiness = self._gateway.ensure_model_ready(resolved_context)
        if isinstance(readiness, dict) and readiness.get("ready"):
            self._complete_stage(job_id, "model", total=1, message="模型已就绪。")
        else:
            self._skip_stage(job_id, "model", message="当前后端未启用独立模型加载阶段。")

    @staticmethod
    def _edit_inference_target_count(plan: RenderPlan) -> int:
        if plan.skip_render or plan.compose_only:
            return 0
        return sum(1 for segment in plan.segments if segment.segment_id in plan.target_segment_ids)

    def _prepare(self, plan: RenderPlan) -> None:
        self._enter_stage(
            plan.job_id,
            phase="loading_model",
            current_stage="model",
            stage="model",
            total=1,
            message="模型加载中...",
        )
        default_render_profile, default_voice_binding = self._build_default_configuration(plan.request)
        plan.render_profiles = [default_render_profile]
        plan.voice_bindings = [default_voice_binding]
        plan.default_render_profile_id = default_render_profile.render_profile_id
        plan.default_voice_binding_id = default_voice_binding.voice_binding_id
        split_started = time.perf_counter()
        render_job_logger.info(
            "initialize segment split start job_id={} segment_boundary_mode={} raw_text_length={}",
            plan.job_id,
            plan.request.segment_boundary_mode,
            len(plan.request.raw_text),
        )
        segments = self._split_raw_segments(
            plan.request.raw_text,
            segment_boundary_mode=plan.request.segment_boundary_mode,
            soft_max_chars=plan.request.split_soft_max_chars,
            hard_max_chars=plan.request.split_hard_max_chars,
            merge_short_within_line=plan.request.split_merge_short_within_line,
        )
        render_job_logger.info(
            "initialize segment split completed job_id={} segment_count={} elapsed_ms={:.2f}",
            plan.job_id,
            len(segments),
            (time.perf_counter() - split_started) * 1000,
        )
        if not segments:
            raise ValueError("请输入有效文本")
        build_segments_started = time.perf_counter()
        render_job_logger.info(
            "initialize build segments start job_id={} segment_count={} text_language={}",
            plan.job_id,
            len(segments),
            plan.request.text_language,
        )
        plan.segments = self._build_segments(plan.document_id, segments, plan.request.text_language)
        detected_language_summary: dict[str, int] = {}
        exclusion_reason_summary: dict[str, int] = {}
        for segment in plan.segments:
            detected_language_summary[segment.detected_language] = (
                detected_language_summary.get(segment.detected_language, 0) + 1
            )
            exclusion_reason_summary[segment.inference_exclusion_reason] = (
                exclusion_reason_summary.get(segment.inference_exclusion_reason, 0) + 1
            )
        render_job_logger.info(
            "initialize build segments completed job_id={} segment_count={} elapsed_ms={:.2f} detected_language_summary={} exclusion_reason_summary={}",
            plan.job_id,
            len(plan.segments),
            (time.perf_counter() - build_segments_started) * 1000,
            detected_language_summary,
            exclusion_reason_summary,
        )
        build_edges_started = time.perf_counter()
        plan.edges = self._build_edges(plan.document_id, plan.segments, plan.request.pause_duration_seconds)
        render_job_logger.info(
            "initialize build edges completed job_id={} edge_count={} elapsed_ms={:.2f}",
            plan.job_id,
            len(plan.edges),
            (time.perf_counter() - build_edges_started) * 1000,
        )
        self._ensure_not_cancelled(plan.job_id)
        resolved_context = self._build_resolved_context_from_request(plan.request)
        render_job_logger.debug(
            "event=job.initialize.context_resolved voice_id={} model_key={} reference_language={} speed={} top_k={} top_p={} temperature={} noise_scale={}",
            resolved_context.voice_id,
            resolved_context.model_key,
            resolved_context.reference_language,
            resolved_context.speed,
            resolved_context.top_k,
            resolved_context.top_p,
            resolved_context.temperature,
            resolved_context.noise_scale,
        )
        self._ensure_model_ready_stage(plan.job_id, resolved_context)
        self._enter_stage(
            plan.job_id,
            phase="preparing_reference",
            current_stage="reference",
            stage="reference",
            total=1,
            message="准备参考中...",
        )
        context_started = time.perf_counter()
        plan.context = self._gateway.build_reference_context(
            resolved_context,
            progress_callback=self._build_reference_progress_callback(plan.job_id),
            should_cancel=self._build_cancel_checker(plan),
        )
        self._complete_stage(plan.job_id, "reference", total=1, message="参考准备完成。")
        render_job_logger.info(
            "initialize reference context built voice_id={} reference_context_id={} elapsed_ms={:.2f}",
            resolved_context.voice_id,
            plan.context.reference_context_id,
            (time.perf_counter() - context_started) * 1000,
        )
        render_job_logger.info(
            "initialize runtime sync start job_id={} total_segments={}",
            plan.job_id,
            len(plan.segments),
        )
        if self._repository is not None and hasattr(self._repository, "save_snapshot") and plan.segments:
            render_profile, voice_binding = self._build_default_configuration(plan.request)
            init_working_snapshot = DocumentSnapshot(
                snapshot_id=f"working-init-{plan.job_id}",
                document_id=plan.document_id,
                snapshot_kind="staging",
                document_version=plan.document_version,
                groups=list(plan.groups),
                render_profiles=list(plan.render_profiles) if plan.render_profiles else [render_profile],
                voice_bindings=list(plan.voice_bindings) if plan.voice_bindings else [voice_binding],
                default_render_profile_id=plan.default_render_profile_id or render_profile.render_profile_id,
                default_voice_binding_id=plan.default_voice_binding_id or voice_binding.voice_binding_id,
                segments=list(plan.segments),
                edges=list(plan.edges),
            )
            self._repository.save_snapshot(init_working_snapshot)
        self._runtime.update_job(
            plan.job_id,
            total_segments=len(plan.segments),
            total_segment_count=len(plan.segments),
            document_segment_count=len(plan.segments),
            message=f"文本切分完成，共 {len(plan.segments)} 段。",
        )
        self._runtime.emit_event(
            plan.job_id,
            "segments_initialized",
            {
                "document_id": plan.document_id,
                "document_version": plan.document_version,
                "segments": [
                    {
                        "segment_id": segment.segment_id,
                        "order_key": segment.order_key,
                        "text": segment.text,
                        "display_text": segment.text,
                        "text_language": segment.text_language,
                        "detected_language": segment.detected_language,
                        "inference_exclusion_reason": segment.inference_exclusion_reason,
                        "render_status": segment.render_status,
                    }
                    for segment in plan.segments
                ],
            },
        )
        render_job_logger.info("initialize runtime sync completed job_id={}", plan.job_id)
        persist_started = time.perf_counter()
        self._persist_runtime_job(plan.job_id)
        render_job_logger.info(
            "initialize prepare persisted job_id={} elapsed_ms={:.2f}",
            plan.job_id,
            (time.perf_counter() - persist_started) * 1000,
        )

    def _prepare_edit(self, plan: RenderPlan) -> None:
        self._ensure_not_cancelled(plan.job_id)
        needs_reference = self._should_prepare_edit_reference_context(plan)
        target_total = self._edit_inference_target_count(plan)
        self._runtime.update_job(
            plan.job_id,
            status="preparing",
            phase="queued",
            progress_mode="indeterminate",
            total_segments=target_total,
            total_segment_count=target_total,
            document_segment_count=len(plan.segments),
            progress=0.0,
            message="正在准备编辑作业。",
        )
        if plan.skip_render or plan.compose_only:
            for stage in ("model", "reference", "text_frontend", "inference"):
                self._skip_stage(plan.job_id, stage)
            self._runtime.update_job(
                plan.job_id,
                phase="composing_audio",
                current_stage="compose",
                progress_mode="determinate",
                message="正在准备合成。",
            )
        else:
            self._enter_stage(
                plan.job_id,
                phase="loading_model",
                current_stage="model",
                stage="model",
                total=1,
                message="模型加载中...",
            )
            snapshot = plan.snapshot
            if snapshot is None or not plan.segments:
                raise SnapshotStateError("Edit job snapshot is missing its segment configuration.")
            target_segment_ids = plan.target_segment_ids or {segment.segment_id for segment in plan.segments}
            target_segment = next(
                (segment for segment in plan.segments if segment.segment_id in target_segment_ids),
                plan.segments[0],
            )
            resolved_context, _ = self._build_resolved_context_from_segment(
                snapshot=snapshot,
                segment=target_segment,
            )
            self._ensure_model_ready_stage(plan.job_id, resolved_context)
            if needs_reference:
                self._enter_stage(
                    plan.job_id,
                    phase="preparing_reference",
                    current_stage="reference",
                    stage="reference",
                    total=1,
                    message="准备参考中...",
                )
                plan.context = self._gateway.build_reference_context(
                    resolved_context,
                    progress_callback=self._build_reference_progress_callback(plan.job_id),
                    should_cancel=self._build_cancel_checker(plan),
                )
                self._complete_stage(plan.job_id, "reference", total=1, message="参考准备完成。")
            else:
                self._skip_stage(plan.job_id, "reference", message="本作业复用已有参考。")
        self._runtime.update_job(
            plan.job_id,
            total_segments=target_total,
            total_segment_count=target_total,
            document_segment_count=len(plan.segments),
            message=f"编辑快照准备完成，版本将更新为 {plan.document_version}。",
        )
        self._persist_runtime_job(plan.job_id)

    def _build_reference_progress_callback(self, job_id: str) -> Callable[[dict], None]:
        def _progress_callback(event: dict) -> None:
            checkpoint = event.get("checkpoint")
            message = event.get("message") or "准备参考中..."
            self._runtime.update_job(
                job_id,
                phase="preparing_reference",
                current_stage="reference",
                progress_mode="indeterminate",
                current_checkpoint=str(checkpoint) if checkpoint else None,
                message=message,
            )

        return _progress_callback

    def _build_prepare_progress_callback(
        self,
        *,
        job_id: str,
        default_message: str,
    ) -> Callable[[dict], None]:
        def _progress_callback(event: dict) -> None:
            raw_progress = event.get("progress")
            raw_phase = event.get("phase") or event.get("stage")
            raw_message = event.get("message")
            phase: RenderJobPhase = "preparing_reference"
            if isinstance(raw_phase, str) and ("model" in raw_phase.lower() or "load" in raw_phase.lower()):
                phase = "loading_model"
            elif isinstance(raw_message, str) and ("加载模型" in raw_message or "model" in raw_message.lower()):
                phase = "loading_model"
            update_payload: dict[str, object] = {
                "status": "preparing",
                "phase": phase,
                "progress_mode": "indeterminate",
            }
            if isinstance(raw_progress, (int, float)):
                update_payload["progress"] = build_prepare_progress_from_local(local_progress=float(raw_progress))

            update_payload["message"] = raw_message if isinstance(raw_message, str) else default_message
            self._runtime.update_job(job_id, **update_payload)

        return _progress_callback

    @staticmethod
    def _should_prepare_edit_reference_context(plan: RenderPlan) -> bool:
        if getattr(plan, "job_kind", None) in {"segment_swap", "segment_reorder"}:
            return False
        if plan.compose_only and not plan.target_segment_ids and not plan.target_edge_ids:
            return False
        return True

    @staticmethod
    def _split_raw_segments(
        raw_text: str,
        *,
        segment_boundary_mode: str,
        soft_max_chars: int | None = None,
        hard_max_chars: int | None = None,
        merge_short_within_line: bool | None = None,
    ) -> list[str]:
        if segment_boundary_mode in {"raw_strong_punctuation", "zh_period", "default"}:
            kwargs: dict[str, object] = {}
            if soft_max_chars is not None:
                kwargs["soft_max_chars"] = soft_max_chars
            if hard_max_chars is not None:
                kwargs["hard_max_chars"] = hard_max_chars
            if merge_short_within_line is not None:
                kwargs["merge_short_within_line"] = merge_short_within_line
            return split_text(raw_text, **kwargs)
        raise ValueError(f"Unsupported segment_boundary_mode '{segment_boundary_mode}'.")

    def _build_segment_stage_callback(self, job_id: str, stage: str) -> Callable[[dict], None]:
        def _progress_callback(event: dict) -> None:
            raw_phase = str(event.get("phase") or "")
            if stage == "text_frontend":
                current_stage = "text_frontend"
                coarse_phase = "rendering"
                mode = "indeterminate"
            else:
                current_stage = "inference" if raw_phase in {"semantic", "acoustic"} else "inference"
                coarse_phase = "rendering"
                mode = "determinate"
            checkpoint = event.get("checkpoint")
            message = event.get("message")
            update_payload: dict[str, Any] = {
                "phase": coarse_phase,
                "current_stage": current_stage,
                "progress_mode": mode,
                "current_checkpoint": str(checkpoint) if checkpoint else None,
            }
            # 推理阶段保留段落级稳定文案，不被 semantic/acoustic 子检查点反复覆盖。
            if stage == "text_frontend" and isinstance(message, str) and message:
                update_payload["message"] = message
            self._runtime.update_job(job_id, **update_payload)

        return _progress_callback

    def _render(self, plan: RenderPlan) -> None:
        assert plan.context is not None
        total_segments = len(plan.segments)
        text_artifacts: dict[str, TextFrontendArtifact | None] = {}
        cached_artifacts = (
            self._get_all_cached_text_artifacts((segment, plan.context) for segment in plan.segments)
            if plan.segments
            else None
        )
        all_text_cached = cached_artifacts is not None
        if all_text_cached and cached_artifacts is not None:
            text_artifacts.update(cached_artifacts)
            self._skip_stage(plan.job_id, "text_frontend", message="语言前端缓存命中，跳过语言处理。")
            self._runtime.update_job(
                plan.job_id,
                status="rendering",
                phase="rendering",
                current_stage="inference",
                progress_mode="determinate",
                completed_segments=0,
                total_segments=total_segments,
                current_segment_id=None,
                progress=0.0,
                message="正在推理...",
            )
        else:
            self._enter_stage(
                plan.job_id,
                phase="rendering",
                current_stage="text_frontend",
                stage="text_frontend",
                total=total_segments,
                message="语言处理中...",
                progress_mode="indeterminate",
            )
            self._runtime.update_job(
                plan.job_id,
                status="rendering",
                completed_segments=0,
                total_segments=total_segments,
                current_segment_id=None,
                progress=0.0,
                message="语言处理中...",
            )
        try:
            if not all_text_cached:
                for index, segment in enumerate(plan.segments, start=1):
                    self._runtime.update_job(
                        plan.job_id,
                        current_segment_id=segment.segment_id,
                        current_segment_order_key=segment.order_key,
                    )
                    text_started = time.perf_counter()
                    text_artifacts[segment.segment_id] = self._prepare_text_artifact(
                        plan=plan,
                        segment=segment,
                        context=plan.context,
                    )
                    self._update_stage(
                        plan.job_id,
                        "text_frontend",
                        state="running",
                        completed=index,
                        total=total_segments,
                        progress=index / total_segments if total_segments else 1.0,
                        current_id=segment.segment_id,
                        current_checkpoint=None,
                        message=f"语言处理中（{index}/{total_segments}）",
                    )
                    render_job_logger.info(
                        "initialize text frontend completed segment_id={} index={}/{} elapsed_ms={:.2f}",
                        segment.segment_id,
                        index,
                        total_segments,
                        (time.perf_counter() - text_started) * 1000,
                    )
                self._complete_stage(plan.job_id, "text_frontend", total=total_segments, message="语言处理完成。")

            self._enter_stage(
                plan.job_id,
                phase="rendering",
                current_stage="inference",
                stage="inference",
                total=total_segments,
                message="正在推理...",
                progress_mode="determinate",
            )
            for index, segment in enumerate(plan.segments, start=1):
                self._runtime.update_job(
                    plan.job_id,
                    current_segment_id=segment.segment_id,
                    current_segment_order_key=segment.order_key,
                )
                segment_started = time.perf_counter()
                kwargs = {
                    "progress_callback": self._build_segment_stage_callback(plan.job_id, "inference"),
                    "should_cancel": self._build_cancel_checker(plan),
                }
                text_frontend = text_artifacts.get(segment.segment_id)
                if text_frontend is not None:
                    kwargs["text_frontend"] = text_frontend
                asset = self._gateway.render_segment_base(segment, plan.context, **kwargs)
                render_elapsed_ms = (time.perf_counter() - segment_started) * 1000
                plan.segment_assets[segment.segment_id] = asset
                segment.render_asset_id = asset.render_asset_id
                segment.assembled_audio_span = (0, asset.audio_sample_count)
                segment.render_status = "ready"
                segment.effective_duration_samples = asset.audio_sample_count
                write_started = time.perf_counter()
                self._write_segment_asset(plan.job_id, asset)
                write_elapsed_ms = (time.perf_counter() - write_started) * 1000
                render_job_logger.info(
                    "initialize segment completed segment_id={} index={}/{} render_ms={:.2f} write_ms={:.2f} total_ms={:.2f}",
                    segment.segment_id,
                    index,
                    total_segments,
                    render_elapsed_ms,
                    write_elapsed_ms,
                    (time.perf_counter() - segment_started) * 1000,
                )
                progress = build_inference_progress(
                    completed_segments=index,
                    total_segments=total_segments,
                )
                self._update_stage(
                    plan.job_id,
                    "inference",
                    state="running",
                    completed=index,
                    total=total_segments,
                    progress=progress,
                    current_id=segment.segment_id,
                    current_checkpoint=None,
                    message=f"正在推理 {index}/{total_segments} 段...",
                )
                self._runtime.update_job(
                    plan.job_id,
                    completed_segments=index,
                    total_segments=total_segments,
                    current_segment_id=segment.segment_id,
                    current_segment_index=index,
                    total_segment_count=total_segments,
                    progress=progress,
                    message=f"正在推理 {index}/{total_segments} 段...",
                )
                job = self._runtime.get_job(plan.job_id)
                self._runtime.emit_event(
                    plan.job_id,
                    "segment_completed",
                    {
                        "segment_id": segment.segment_id,
                        "order_key": segment.order_key,
                        "render_asset_id": asset.render_asset_id,
                        "render_status": segment.render_status,
                        "effective_duration_samples": segment.effective_duration_samples,
                        "progress_seq": job.progress_seq if job is not None else None,
                    },
                )
                control_action = self._get_control_action(plan.job_id)
                if control_action is not None:
                    self._commit_partial_after_segment(plan, status=control_action)
            self._complete_stage(plan.job_id, "inference", total=total_segments, message="推理完成。")
        except _PartialRenderCommitted:
            raise
        except InferenceCancelledError as exc:
            raise _CancelledJobError(str(exc)) from exc

        self._runtime.update_job(
            plan.job_id,
            status="composing",
            phase="composing_audio",
            current_stage="compose",
            progress_mode="indeterminate",
            message="正在合成音频...",
        )
        config_snapshot = self._build_temporary_snapshot(plan)
        for edge in plan.edges:
            self._ensure_not_cancelled(plan.job_id)
            left_asset = plan.segment_assets[edge.left_segment_id]
            right_asset = plan.segment_assets[edge.right_segment_id]
            resolved_edge = self._render_config_resolver.resolve_edge(snapshot=config_snapshot, edge_id=edge.edge_id)
            boundary_asset = self._gateway.render_boundary_asset(
                left_asset,
                right_asset,
                edge.model_copy(update={"boundary_strategy": resolved_edge.effective_boundary_strategy}),
                plan.context,
                should_cancel=self._build_cancel_checker(plan),
            )
            plan.boundary_assets[edge.edge_id] = boundary_asset
            edge.effective_boundary_strategy = resolved_edge.effective_boundary_strategy
            edge.boundary_sample_count = boundary_asset.boundary_sample_count
            edge.pause_sample_count = int(self._composition_builder._sample_rate * edge.pause_duration_seconds)
            self._write_boundary_asset(plan.job_id, boundary_asset)
        self._persist_runtime_job(plan.job_id)

    def _render_edit(self, plan: RenderPlan) -> None:
        if plan.skip_render:
            return

        target_segments = [
            segment for segment in plan.segments
            if segment.segment_id in plan.target_segment_ids
        ]
        total_targets = len(target_segments)
        config_snapshot = self._build_temporary_snapshot(plan)
        text_artifacts: dict[str, TextFrontendArtifact | None] = {}
        target_contexts = {
            segment.segment_id: self._get_segment_context(plan=plan, snapshot=config_snapshot, segment=segment)
            for segment in target_segments
        } if target_segments else {}
        cached_artifacts = (
            self._get_all_cached_text_artifacts(
                (segment, target_contexts[segment.segment_id]) for segment in target_segments
            )
            if target_segments
            else None
        )
        all_text_cached = cached_artifacts is not None
        if not plan.compose_only and total_targets > 0:
            if all_text_cached and cached_artifacts is not None:
                text_artifacts.update(cached_artifacts)
                self._skip_stage(plan.job_id, "text_frontend", message="语言前端缓存命中，跳过语言处理。")
                self._runtime.update_job(
                    plan.job_id,
                    status="rendering",
                    phase="rendering",
                    current_stage="inference",
                    progress_mode="determinate",
                    completed_segments=0,
                    total_segments=total_targets,
                    current_segment_id=None,
                    progress=0.0,
                    message="正在推理...",
                )
            else:
                self._enter_stage(
                    plan.job_id,
                    phase="rendering",
                    current_stage="text_frontend",
                    stage="text_frontend",
                    total=total_targets,
                    message="语言处理中...",
                    progress_mode="indeterminate",
                )
                self._runtime.update_job(
                    plan.job_id,
                    status="rendering",
                    completed_segments=0,
                    total_segments=total_targets,
                    current_segment_id=None,
                    progress=0.0,
                    message="语言处理中...",
                )
        try:
            if not plan.compose_only:
                if not all_text_cached:
                    for index, segment in enumerate(target_segments, start=1):
                        context = target_contexts[segment.segment_id]
                        self._runtime.update_job(
                            plan.job_id,
                            current_segment_id=segment.segment_id,
                            current_segment_order_key=segment.order_key,
                        )
                        text_artifacts[segment.segment_id] = self._prepare_text_artifact(
                            plan=plan,
                            segment=segment,
                            context=context,
                        )
                        self._update_stage(
                            plan.job_id,
                            "text_frontend",
                            state="running",
                            completed=index,
                            total=total_targets,
                            progress=index / total_targets if total_targets else 1.0,
                            current_id=segment.segment_id,
                            current_checkpoint=None,
                            message=f"语言处理中（{index}/{total_targets}）",
                        )
                    self._complete_stage(plan.job_id, "text_frontend", total=total_targets, message="语言处理完成。")

                self._enter_stage(
                    plan.job_id,
                    phase="rendering",
                    current_stage="inference",
                    stage="inference",
                    total=total_targets,
                    message="正在推理...",
                    progress_mode="determinate",
                )
                for index, segment in enumerate(target_segments, start=1):
                    context = target_contexts[segment.segment_id]
                    self._runtime.update_job(
                        plan.job_id,
                        current_segment_id=segment.segment_id,
                        current_segment_order_key=segment.order_key,
                    )
                    kwargs = {
                        "progress_callback": self._build_segment_stage_callback(plan.job_id, "inference"),
                        "should_cancel": self._build_cancel_checker(plan),
                    }
                    text_frontend = text_artifacts.get(segment.segment_id)
                    if text_frontend is not None:
                        kwargs["text_frontend"] = text_frontend
                    asset = self._gateway.render_segment_base(segment, context, **kwargs)
                    segment.render_asset_id = asset.render_asset_id
                    segment.assembled_audio_span = (0, asset.audio_sample_count)
                    segment.render_status = "ready"
                    segment.effective_duration_samples = asset.audio_sample_count
                    self._write_segment_asset(plan.job_id, asset)
                    plan.segment_assets[segment.segment_id] = asset
                    progress = build_inference_progress(
                        completed_segments=index,
                        total_segments=total_targets,
                    )
                    self._update_stage(
                        plan.job_id,
                        "inference",
                        state="running",
                        completed=index,
                        total=total_targets,
                        progress=progress,
                        current_id=segment.segment_id,
                        current_checkpoint=None,
                        message=f"已完成 {index}/{total_targets} 段推理。",
                    )
                    self._runtime.update_job(
                        plan.job_id,
                        completed_segments=index,
                        total_segments=total_targets,
                        current_segment_id=segment.segment_id,
                        current_segment_index=index,
                        total_segment_count=total_targets,
                        progress=progress,
                        message=f"正在推理 {index}/{total_targets} 个目标段...",
                    )
                    job = self._runtime.get_job(plan.job_id)
                    self._runtime.emit_event(
                        plan.job_id,
                        "segment_completed",
                        {
                            "segment_id": segment.segment_id,
                            "order_key": segment.order_key,
                            "render_asset_id": asset.render_asset_id,
                            "render_status": segment.render_status,
                            "effective_duration_samples": segment.effective_duration_samples,
                            "progress_seq": job.progress_seq if job is not None else None,
                        },
                    )
                    control_action = self._get_control_action(plan.job_id)
                    if control_action is not None:
                        self._commit_partial_after_segment(plan, status=control_action)
                self._complete_stage(plan.job_id, "inference", total=total_targets, message="推理完成。")

            for segment in plan.segments:
                if segment.segment_id in plan.target_segment_ids:
                    continue
                if segment.render_asset_id is None:
                    raise EditSessionNotFoundError(f"Segment '{segment.segment_id}' asset is missing.")
                asset = self._asset_store.load_segment_asset(segment.render_asset_id)
                plan.segment_assets[segment.segment_id] = asset
                segment.assembled_audio_span = (0, asset.audio_sample_count)
                segment.effective_duration_samples = asset.audio_sample_count
        except _PartialRenderCommitted:
            raise
        except InferenceCancelledError as exc:
            raise _CancelledJobError(str(exc)) from exc

        self._runtime.update_job(
            plan.job_id,
            status="composing",
            phase="composing_audio",
            current_stage="compose",
            progress_mode="indeterminate",
            message="正在合成音频...",
        )

        for edge in plan.edges:
            self._ensure_not_cancelled(plan.job_id)
            left_asset = plan.segment_assets[edge.left_segment_id]
            right_asset = plan.segment_assets[edge.right_segment_id]
            resolved_edge = self._render_config_resolver.resolve_edge(snapshot=config_snapshot, edge_id=edge.edge_id)
            effective_boundary_strategy = resolved_edge.effective_boundary_strategy
            if edge.edge_id in plan.target_edge_ids:
                if plan.job_kind in {"segment_swap", "segment_reorder"}:
                    boundary_asset = self._build_fallback_boundary_asset(
                        left_asset,
                        right_asset,
                        edge.model_copy(update={"boundary_strategy": effective_boundary_strategy}),
                    )
                else:
                    boundary_asset = self._render_boundary_asset_safe(
                        plan=plan,
                        snapshot=config_snapshot,
                        edge=edge,
                        left_asset=left_asset,
                        right_asset=right_asset,
                        effective_boundary_strategy=effective_boundary_strategy,
                    )
                self._write_boundary_asset(plan.job_id, boundary_asset)
            else:
                boundary_asset = self._load_or_rebuild_boundary_asset(
                    plan=plan,
                    snapshot=config_snapshot,
                    edge=edge,
                    left_asset=left_asset,
                    right_asset=right_asset,
                    effective_boundary_strategy=effective_boundary_strategy,
                )
            plan.boundary_assets[edge.edge_id] = boundary_asset
            edge.effective_boundary_strategy = effective_boundary_strategy
            edge.boundary_sample_count = boundary_asset.boundary_sample_count
            edge.pause_sample_count = int(self._composition_builder._sample_rate * edge.pause_duration_seconds)
        self._persist_runtime_job(plan.job_id)

    def _load_or_rebuild_boundary_asset(
        self,
        *,
        plan: RenderPlan,
        snapshot: DocumentSnapshot,
        edge: EditableEdge,
        left_asset: SegmentRenderAssetPayload,
        right_asset: SegmentRenderAssetPayload,
        effective_boundary_strategy: str,
    ) -> BoundaryAssetPayload:
        boundary_asset_id = build_boundary_asset_id(
            left_segment_id=edge.left_segment_id,
            left_render_version=left_asset.render_version,
            right_segment_id=edge.right_segment_id,
            right_render_version=right_asset.render_version,
            edge_version=edge.edge_version,
            boundary_strategy=effective_boundary_strategy,
        )
        try:
            return self._asset_store.load_boundary_asset(boundary_asset_id)
        except FileNotFoundError:
            render_job_logger.warning(
                "boundary asset missing; rebuilding boundary_asset_id={} edge_id={} left_render_version={} right_render_version={} edge_version={} strategy={}",
                boundary_asset_id,
                edge.edge_id,
                left_asset.render_version,
                right_asset.render_version,
                edge.edge_version,
                effective_boundary_strategy,
            )

        boundary_asset = self._render_boundary_asset_safe(
            plan=plan,
            snapshot=snapshot,
            edge=edge,
            left_asset=left_asset,
            right_asset=right_asset,
            effective_boundary_strategy=effective_boundary_strategy,
        )
        self._write_boundary_asset(plan.job_id, boundary_asset)
        return boundary_asset

    def _render_boundary_asset_safe(
        self,
        *,
        plan: RenderPlan,
        snapshot: DocumentSnapshot,
        edge: EditableEdge,
        left_asset: SegmentRenderAssetPayload,
        right_asset: SegmentRenderAssetPayload,
        effective_boundary_strategy: str,
    ) -> BoundaryAssetPayload:
        edge_with_strategy = edge.model_copy(update={"boundary_strategy": effective_boundary_strategy})
        boundary_context: ReferenceContext | None = None
        last_exc: Exception | None = None
        for seg_id in (edge.left_segment_id, edge.right_segment_id):
            seg = next(item for item in plan.segments if item.segment_id == seg_id)
            try:
                boundary_context = self._get_segment_context(
                    plan=plan,
                    snapshot=snapshot,
                    segment=seg,
                )
                break
            except (LookupError, ValueError) as exc:
                last_exc = exc
                if effective_boundary_strategy != "crossfade_only":
                    raise
        if boundary_context is None:
            if effective_boundary_strategy == "crossfade_only":
                return self._build_fallback_boundary_asset(left_asset, right_asset, edge_with_strategy)
            assert last_exc is not None
            raise last_exc
        return self._gateway.render_boundary_asset(
            left_asset,
            right_asset,
            edge_with_strategy,
            boundary_context,
            should_cancel=self._build_cancel_checker(plan),
        )

    def _build_fallback_boundary_asset(
        self,
        left_asset: SegmentRenderAssetPayload,
        right_asset: SegmentRenderAssetPayload,
        edge: EditableEdge,
    ) -> BoundaryAssetPayload:
        left_margin = left_asset.right_margin_audio.astype(np.float32, copy=False)
        right_margin = right_asset.left_margin_audio.astype(np.float32, copy=False)
        if left_margin.size == 0:
            boundary_audio = right_margin.copy()
        elif right_margin.size == 0:
            boundary_audio = left_margin.copy()
        else:
            overlap = min(int(left_margin.size), int(right_margin.size))
            prefix = left_margin[:-overlap]
            suffix = right_margin[overlap:]
            theta = np.linspace(0.0, np.pi / 2.0, overlap, endpoint=True, dtype=np.float32)
            crossfaded = (np.cos(theta) * left_margin[-overlap:] + np.sin(theta) * right_margin[:overlap]).astype(
                np.float32,
                copy=False,
            )
            boundary_audio = np.concatenate([prefix, crossfaded, suffix]).astype(np.float32, copy=False)
        peak = float(np.max(np.abs(boundary_audio), initial=0.0))
        if peak > 1.0:
            boundary_audio = (boundary_audio / peak).astype(np.float32, copy=False)
        return BoundaryAssetPayload(
            boundary_asset_id=build_boundary_asset_id(
                left_segment_id=edge.left_segment_id,
                left_render_version=left_asset.render_version,
                right_segment_id=edge.right_segment_id,
                right_render_version=right_asset.render_version,
                edge_version=edge.edge_version,
                boundary_strategy=edge.boundary_strategy,
            ),
            left_segment_id=edge.left_segment_id,
            left_render_version=left_asset.render_version,
            right_segment_id=edge.right_segment_id,
            right_render_version=right_asset.render_version,
            edge_version=edge.edge_version,
            boundary_strategy=edge.boundary_strategy,
            boundary_sample_count=int(boundary_audio.size),
            boundary_audio=boundary_audio,
            trace={"boundary_kind": "fallback_equal_power_crossfade"},
        )

    def _compose(self, plan: RenderPlan) -> None:
        if plan.skip_compose:
            self._skip_stage(plan.job_id, "compose", message="本作业复用已有音频，无需重新合成。")
            return
        self._ensure_not_cancelled(plan.job_id)
        plan.changed_block_asset_ids.clear()
        compose_message = "正在装配 block 与文档音频。"
        if plan.timeline_reflow_required:
            if plan.earliest_changed_order_key is not None:
                compose_message = (
                    f"正在装配 block 与文档音频，将从第 {plan.earliest_changed_order_key} 段起"
                    f"按 {plan.change_reason or 'edit'} 重排时间线。"
                )
            else:
                compose_message = f"正在装配 block 与文档音频，按 {plan.change_reason or 'edit'} 重排时间线。"
        self._enter_stage(
            plan.job_id,
            phase="composing_audio",
            current_stage="compose",
            stage="compose",
            total=1,
            message=compose_message,
            progress_mode="indeterminate",
        )
        self._runtime.update_job(
            plan.job_id,
            status="composing",
            current_segment_id=None,
            message=compose_message,
        )
        plan.blocks = self._block_planner.build_blocks(plan.segments, edges=plan.edges)
        self._update_stage(plan.job_id, "compose", total=max(1, len(plan.blocks)))
        self._runtime.update_job(plan.job_id, total_block_count=len(plan.blocks))
        previous_timeline = self._load_previous_timeline(plan)
        edge_by_pair = {
            (edge.left_segment_id, edge.right_segment_id): edge
            for edge in plan.edges
        }
        prev_trailing_pause = False
        prev_trailing_has_boundary = False

        for index, block in enumerate(plan.blocks, start=1):
            block_segments = [plan.segment_assets[segment_id] for segment_id in block.segment_ids]
            block_edges = [
                edge
                for edge in plan.edges
                if edge.left_segment_id in block.segment_ids and edge.right_segment_id in block.segment_ids
            ]
            trailing_edge = (
                edge_by_pair.get((block.segment_ids[-1], plan.blocks[index].segment_ids[0]))
                if index < len(plan.blocks)
                else None
            )
            has_leading_pause = prev_trailing_pause
            has_leading_boundary = prev_trailing_has_boundary
            prev_trailing_pause = bool(trailing_edge is not None and trailing_edge.pause_duration_seconds > 0)
            expected_edges = block_edges + ([trailing_edge] if trailing_edge is not None else [])
            block_boundaries = [plan.boundary_assets[edge.edge_id] for edge in expected_edges if edge.edge_id in plan.boundary_assets]
            trailing_boundary = (
                plan.boundary_assets.get(trailing_edge.edge_id)
                if (trailing_edge is not None and trailing_edge.pause_duration_seconds <= 0)
                else None
            )
            prev_trailing_has_boundary = bool(
                trailing_boundary is not None and trailing_boundary.boundary_sample_count > 0
            )
            force_dirty = (
                plan.job_kind == "initialize"
                or block.block_id in plan.target_block_ids
                or bool(plan.target_segment_ids.intersection(block.segment_ids))
                or any(edge.edge_id in plan.target_edge_ids for edge in expected_edges)
            )
            reusable_block_asset_id = None
            if not force_dirty:
                reusable_block_asset_id = self._resolve_reusable_block_asset_id(
                    previous_timeline=previous_timeline,
                    block=block,
                    block_segments=block_segments,
                    block_edges=expected_edges,
                    block_boundaries=block_boundaries,
                    trailing_edge_id=trailing_edge.edge_id if trailing_edge is not None else None,
                )
            if reusable_block_asset_id is None:
                block_asset = self._composition_builder.compose_block(
                    segments=block_segments,
                    boundaries=block_boundaries,
                    edges=block_edges,
                    block_id=block.block_id,
                    trailing_edge=trailing_edge,
                    has_leading_pause=has_leading_pause,
                    has_leading_boundary=has_leading_boundary,
                )
                self._write_block_asset(plan.job_id, block_asset)
                plan.changed_block_asset_ids.add(block_asset.block_asset_id)
            else:
                block_asset = self._asset_store.load_block_asset(reusable_block_asset_id)
            plan.block_assets.append(block_asset)
            block_progress = index / max(1, len(plan.blocks))
            self._update_stage(
                plan.job_id,
                "compose",
                state="running",
                completed=index,
                total=max(1, len(plan.blocks)),
                progress=block_progress,
                current_id=block.block_id,
                message=f"正在合成 {index}/{len(plan.blocks)} 个 block...",
            )
            self._runtime.update_job(
                plan.job_id,
                current_block_index=index,
                total_block_count=len(plan.blocks),
                message=f"正在合成 {index}/{len(plan.blocks)} 个 block...",
            )
            self._runtime.emit_event(
                plan.job_id,
                "block_completed",
                {
                    "block_asset_id": block_asset.block_asset_id,
                    "segment_ids": list(block_asset.segment_ids),
                    "audio_sample_count": block_asset.audio_sample_count,
                },
            )

        self._complete_stage(plan.job_id, "compose", total=max(1, len(plan.blocks)), message="音频合成完成。")
        temporary_snapshot = self._build_temporary_snapshot(plan)
        plan.timeline_manifest, playback_map = self._timeline_manifest_service.build(
            snapshot=temporary_snapshot,
            blocks=plan.block_assets,
            sample_rate=self._composition_builder._sample_rate,
        )
        span_by_segment_id = {entry.segment_id: entry.audio_sample_span for entry in playback_map.entries}
        for segment in plan.segments:
            span = span_by_segment_id.get(segment.segment_id)
            segment.assembled_audio_span = span
            segment.effective_duration_samples = None if span is None else max(0, span[1] - span[0])
        self._persist_runtime_job(plan.job_id)

    def _commit(self, plan: RenderPlan) -> None:
        assert plan.timeline_manifest is not None
        self._ensure_not_cancelled(plan.job_id)
        self._enter_stage(
            plan.job_id,
            phase="committing",
            current_stage="commit",
            stage="commit",
            total=1,
            message="正在提交快照与资产。",
            progress_mode="indeterminate",
        )
        self._runtime.update_job(
            plan.job_id,
            status="committing",
            current_segment_id=None,
            message="正在提交快照与资产。",
        )
        staging_root = self._asset_store._staging_root / plan.job_id  # noqa: SLF001
        if staging_root.exists():
            self._asset_store.promote_staging_tree(plan.job_id, "formal")
        self._write_timeline_manifest(plan.timeline_manifest)

        snapshot_payload = {
            "document_id": plan.document_id,
            "document_version": plan.document_version,
            "segment_ids": [segment.segment_id for segment in plan.segments],
            "edge_ids": [edge.edge_id for edge in plan.edges],
            "block_ids": [entry.block_asset_id for entry in plan.timeline_manifest.block_entries],
            "groups": [group.model_copy(deep=True) for group in plan.groups],
            "render_profiles": [profile.model_copy(deep=True) for profile in plan.render_profiles],
            "voice_bindings": [binding.model_copy(deep=True) for binding in plan.voice_bindings],
            "default_render_profile_id": plan.default_render_profile_id,
            "default_voice_binding_id": plan.default_voice_binding_id,
            "composition_manifest_id": None,
            "playback_map_version": plan.document_version,
            "timeline_manifest_id": plan.timeline_manifest.timeline_manifest_id,
            "segments": plan.segments,
            "edges": plan.edges,
        }
        baseline_snapshot = DocumentSnapshot(
            snapshot_id=f"baseline-{uuid4().hex}",
            snapshot_kind="baseline",
            **snapshot_payload,
        )
        head_snapshot = DocumentSnapshot(
            snapshot_id=f"head-{uuid4().hex}",
            snapshot_kind="head",
            **snapshot_payload,
        )
        with self._repository.transaction():
            self._repository.save_snapshot(baseline_snapshot)
            self._repository.save_snapshot(head_snapshot)
            self._checkpoint_service.clear_document_checkpoint(plan.document_id)
            self._repository.clear_history(plan.document_id)
            history_cursor, _ = self._repository.push_history_entry(
                plan.document_id,
                head_snapshot.snapshot_id,
                plan.history_label or "初始化生成",
            )
            active_session = ActiveDocumentState(
                document_id=plan.document_id,
                session_status="ready",
                baseline_snapshot_id=baseline_snapshot.snapshot_id,
                head_snapshot_id=head_snapshot.snapshot_id,
                history_cursor=history_cursor,
                active_job_id=None,
                editable_mode="segment",
                initialize_request=plan.request,
                updated_at=datetime.now(timezone.utc),
            )
            self._repository.upsert_active_session(active_session)
        committed_block_asset_ids = self._update_job_committed_state(
            job_id=plan.job_id,
            document_version=plan.document_version,
            timeline=plan.timeline_manifest,
            changed_block_asset_ids=plan.changed_block_asset_ids,
        )
        self._runtime.emit_event(
            plan.job_id,
            "timeline_committed",
            {
                "document_version": plan.document_version,
                "timeline_version": plan.timeline_manifest.timeline_version,
                "timeline_manifest_id": plan.timeline_manifest.timeline_manifest_id,
                "playable_sample_span": list(plan.timeline_manifest.playable_sample_span),
                "changed_block_asset_ids": committed_block_asset_ids,
            },
        )
        self._complete_stage(plan.job_id, "commit", total=1, message="提交完成。")
        self._publish_terminal_job_state(
            plan.job_id,
            status="completed",
            phase="completed",
            progress_mode="determinate",
            progress=1.0,
            message="初始化渲染完成。",
            result_document_version=plan.document_version,
            completed_segments=len(plan.segments),
            total_segments=len(plan.segments),
            current_segment_id=None,
            current_segment_index=len(plan.segments),
            total_segment_count=len(plan.segments),
            current_block_index=len(plan.blocks),
            total_block_count=len(plan.blocks),
        )

    def _commit_edit(self, plan: RenderPlan) -> None:
        active_session = self._session_service.require_active_session()
        self._ensure_not_cancelled(plan.job_id)
        self._enter_stage(
            plan.job_id,
            phase="committing",
            current_stage="commit",
            stage="commit",
            total=1,
            message="正在提交编辑版本。",
            progress_mode="indeterminate",
        )
        self._runtime.update_job(
            plan.job_id,
            status="committing",
            current_segment_id=None,
            message="正在提交编辑版本。",
        )
        staging_root = self._asset_store._staging_root / plan.job_id  # noqa: SLF001
        if staging_root.exists():
            self._asset_store.promote_staging_tree(plan.job_id, "formal")

        if plan.skip_compose:
            baseline_snapshot = self._repository.get_snapshot(active_session.baseline_snapshot_id) if active_session.baseline_snapshot_id else None
            block_ids = baseline_snapshot.block_ids if baseline_snapshot is not None else []
            playback_map_version = baseline_snapshot.playback_map_version if baseline_snapshot is not None else None
            timeline_manifest_id = baseline_snapshot.timeline_manifest_id if baseline_snapshot is not None else None
        else:
            assert plan.timeline_manifest is not None
            self._write_timeline_manifest(plan.timeline_manifest)
            block_ids = [entry.block_asset_id for entry in plan.timeline_manifest.block_entries]
            playback_map_version = plan.document_version
            timeline_manifest_id = plan.timeline_manifest.timeline_manifest_id

        head_snapshot = DocumentSnapshot(
            snapshot_id=f"head-{uuid4().hex}",
            document_id=plan.document_id,
            snapshot_kind="head",
            document_version=plan.document_version,
            segment_ids=[segment.segment_id for segment in plan.segments],
            edge_ids=[edge.edge_id for edge in plan.edges],
            block_ids=block_ids,
            groups=[group.model_copy(deep=True) for group in plan.groups],
            render_profiles=[profile.model_copy(deep=True) for profile in plan.render_profiles],
            voice_bindings=[binding.model_copy(deep=True) for binding in plan.voice_bindings],
            default_render_profile_id=plan.default_render_profile_id,
            default_voice_binding_id=plan.default_voice_binding_id,
            composition_manifest_id=None,
            playback_map_version=playback_map_version,
            timeline_manifest_id=timeline_manifest_id,
            segments=plan.segments,
            edges=plan.edges,
        )
        with self._repository.transaction():
            self._repository.save_snapshot(head_snapshot)
            self._checkpoint_service.clear_document_checkpoint(plan.document_id)
            latest_session = self._repository.get_active_session() or active_session
            history_cursor, _ = self._repository.push_history_entry(
                plan.document_id,
                head_snapshot.snapshot_id,
                plan.history_label or "编辑更新",
                current_cursor=latest_session.history_cursor,
            )
            self._repository.upsert_active_session(
                latest_session.model_copy(
                    update={
                        "session_status": "ready",
                        "head_snapshot_id": head_snapshot.snapshot_id,
                        "history_cursor": history_cursor,
                        "active_job_id": None,
                        "updated_at": datetime.now(timezone.utc),
                    }
                )
            )
        if plan.timeline_manifest is not None:
            committed_block_asset_ids = self._update_job_committed_state(
                job_id=plan.job_id,
                document_version=plan.document_version,
                timeline=plan.timeline_manifest,
                changed_block_asset_ids=plan.changed_block_asset_ids,
            )
            self._runtime.emit_event(
                plan.job_id,
                "timeline_committed",
                {
                    "document_version": plan.document_version,
                    "timeline_version": plan.timeline_manifest.timeline_version,
                    "timeline_manifest_id": plan.timeline_manifest.timeline_manifest_id,
                    "playable_sample_span": list(plan.timeline_manifest.playable_sample_span),
                    "changed_block_asset_ids": committed_block_asset_ids,
                },
            )
        self._complete_stage(plan.job_id, "commit", total=1, message="提交完成。")
        self._persist_runtime_job(plan.job_id)

    def _build_temporary_snapshot(self, plan: RenderPlan) -> DocumentSnapshot:
        return DocumentSnapshot(
            snapshot_id=f"staging-{plan.job_id}",
            document_id=plan.document_id,
            snapshot_kind="staging",
            document_version=plan.document_version,
            segment_ids=[segment.segment_id for segment in plan.segments],
            edge_ids=[edge.edge_id for edge in plan.edges],
            groups=[group.model_copy(deep=True) for group in plan.groups],
            render_profiles=[profile.model_copy(deep=True) for profile in plan.render_profiles],
            voice_bindings=[binding.model_copy(deep=True) for binding in plan.voice_bindings],
            default_render_profile_id=plan.default_render_profile_id,
            default_voice_binding_id=plan.default_voice_binding_id,
            segments=[segment.model_copy(deep=True) for segment in plan.segments],
            edges=[edge.model_copy(deep=True) for edge in plan.edges],
        )

    def _load_previous_timeline(self, plan: RenderPlan) -> TimelineManifest | None:
        if plan.job_kind == "initialize":
            return None
        current_snapshot = self._session_service.get_head_snapshot()
        if current_snapshot.timeline_manifest_id is None:
            return None
        return self._asset_store.load_timeline_manifest(current_snapshot.timeline_manifest_id)

    def _resolve_reusable_block_asset_id(
        self,
        *,
        previous_timeline: TimelineManifest | None,
        block: RenderBlock,
        block_segments: list[SegmentRenderAssetPayload],
        block_edges: list[EditableEdge],
        block_boundaries: list[BoundaryAssetPayload],
        trailing_edge_id: str | None = None,
    ) -> str | None:
        if previous_timeline is None:
            return None
        segment_ids = list(block.segment_ids)
        previous_entry = next(
            (
                entry
                for entry in previous_timeline.block_entries
                if entry.segment_ids == segment_ids
            ),
            None,
        )
        if previous_entry is None:
            return None
        try:
            previous_asset = self._asset_store.load_block_asset(previous_entry.block_asset_id)
        except (FileNotFoundError, ValueError):
            return None
        if not self._block_matches_existing_asset(
            existing_asset=previous_asset,
            block_segments=block_segments,
            block_edges=block_edges,
            block_boundaries=block_boundaries,
            trailing_edge_id=trailing_edge_id,
        ):
            return None
        return previous_entry.block_asset_id

    @staticmethod
    def _collect_changed_block_asset_ids(
        *,
        timeline: TimelineManifest,
        changed_block_asset_ids: set[str],
    ) -> list[str]:
        ordered_block_asset_ids = [entry.block_asset_id for entry in timeline.block_entries]
        if not changed_block_asset_ids:
            return ordered_block_asset_ids
        return [block_asset_id for block_asset_id in ordered_block_asset_ids if block_asset_id in changed_block_asset_ids]

    def _update_job_committed_state(
        self,
        *,
        job_id: str,
        document_version: int,
        timeline: TimelineManifest,
        changed_block_asset_ids: set[str],
    ) -> list[str]:
        committed_block_asset_ids = self._collect_changed_block_asset_ids(
            timeline=timeline,
            changed_block_asset_ids=changed_block_asset_ids,
        )
        self._runtime.update_job(
            job_id,
            committed_document_version=document_version,
            committed_timeline_manifest_id=timeline.timeline_manifest_id,
            committed_playable_sample_span=timeline.playable_sample_span,
            changed_block_asset_ids=committed_block_asset_ids,
        )
        return committed_block_asset_ids

    def _block_matches_existing_asset(
        self,
        *,
        existing_asset: BlockCompositionAssetPayload,
        block_segments: list[SegmentRenderAssetPayload],
        block_edges: list[EditableEdge],
        block_boundaries: list[BoundaryAssetPayload],
        trailing_edge_id: str | None = None,
    ) -> bool:
        if existing_asset.segment_ids != [segment.segment_id for segment in block_segments]:
            return False
        existing_segment_keys = [
            (entry.segment_id, entry.render_asset_id)
            for entry in existing_asset.segment_entries
        ]
        current_segment_keys = [
            (segment.segment_id, segment.render_asset_id)
            for segment in block_segments
        ]
        if existing_segment_keys != current_segment_keys:
            return False

        boundary_by_pair = {
            (boundary.left_segment_id, boundary.right_segment_id): boundary for boundary in block_boundaries
        }
        existing_edge_keys = [
            (
                entry.edge_id,
                entry.left_segment_id,
                entry.right_segment_id,
                entry.boundary_strategy,
                entry.effective_boundary_strategy,
                entry.pause_duration_seconds,
                max(0, entry.boundary_sample_span[1] - entry.boundary_sample_span[0]),
                max(0, entry.pause_sample_span[1] - entry.pause_sample_span[0]),
            )
            for entry in existing_asset.edge_entries
        ]
        current_edge_keys = []
        del trailing_edge_id
        for edge in block_edges:
            boundary = boundary_by_pair.get((edge.left_segment_id, edge.right_segment_id))
            expected_boundary_samples = (
                0
                if (edge.pause_duration_seconds > 0 or boundary is None)
                else boundary.boundary_sample_count
            )
            current_edge_keys.append(
                (
                    edge.edge_id,
                    edge.left_segment_id,
                    edge.right_segment_id,
                    edge.boundary_strategy,
                    edge.effective_boundary_strategy or edge.boundary_strategy,
                    edge.pause_duration_seconds,
                    expected_boundary_samples,
                    int(self._composition_builder._sample_rate * edge.pause_duration_seconds),
                )
            )
        return existing_edge_keys == current_edge_keys

    def _build_segments(
        self,
        document_id: str,
        raw_segments: list[str],
        text_language: str,
    ) -> list[EditableSegment]:
        segments: list[EditableSegment] = []
        normalized_text_language = text_language.lower()
        if normalized_text_language == "auto":
            batch_started = time.perf_counter()
            render_job_logger.info(
                "initialize build segments auto standardization start segment_count={} text_language={}",
                len(raw_segments),
                text_language,
            )
            standardized_segments = standardize_segment_texts(raw_segments, text_language).segments
            render_job_logger.info(
                "initialize build segments auto standardization completed segment_count={} elapsed_ms={:.2f}",
                len(standardized_segments),
                (time.perf_counter() - batch_started) * 1000,
            )
        else:
            standardized_segments = []
            for index, raw_text in enumerate(raw_segments, start=1):
                item_started = time.perf_counter()
                standardized = standardize_segment_text(raw_text, text_language)
                render_job_logger.debug(
                    "event=segment.standardized index={}/{} elapsed_ms={:.2f} detected_language={} inference_exclusion_reason={} raw_len={} text_len={}",
                    index,
                    len(raw_segments),
                    (time.perf_counter() - item_started) * 1000,
                    standardized.detected_language,
                    standardized.inference_exclusion_reason,
                    len(raw_text),
                    len(standardized.text),
                )
                standardized_segments.append(standardized)
        for index, standardized in enumerate(standardized_segments, start=1):
            previous_segment_id = segments[-1].segment_id if segments else None
            segment_id = f"segment-{uuid4().hex}"
            segment = EditableSegment(
                segment_id=segment_id,
                document_id=document_id,
                order_key=index,
                previous_segment_id=previous_segment_id,
                text=standardized.text,
                text_language=text_language,
                detected_language=standardized.detected_language,
                inference_exclusion_reason=standardized.inference_exclusion_reason,
                render_version=1,
                risk_flags=standardized.risk_flags,
                render_status="pending",
            )
            if segments:
                segments[-1].next_segment_id = segment_id
            segments.append(segment)
        return segments

    @staticmethod
    def _build_edges(
        document_id: str,
        segments: list[EditableSegment],
        pause_duration_seconds: float,
    ) -> list[EditableEdge]:
        edges: list[EditableEdge] = []
        for left, right in zip(segments, segments[1:]):
            edges.append(
                EditableEdge(
                    edge_id=f"edge-{left.segment_id}-{right.segment_id}",
                    document_id=document_id,
                    left_segment_id=left.segment_id,
                    right_segment_id=right.segment_id,
                    pause_duration_seconds=pause_duration_seconds,
                )
            )
        return edges

    def _write_segment_asset(self, job_id: str, asset: SegmentRenderAssetPayload) -> None:
        del job_id
        audio = np.concatenate([asset.left_margin_audio, asset.core_audio, asset.right_margin_audio]).astype(
            np.float32,
            copy=False,
        )
        wav_bytes = build_wav_bytes(self._composition_builder._sample_rate, float_audio_chunk_to_pcm16_bytes(audio))
        self._asset_store.write_formal_bytes_atomic(f"segments/{asset.render_asset_id}/audio.wav", wav_bytes)
        render_job_logger.info(
            "segment asset persisted render_asset_id={} segment_id={} render_version={} sample_rate={} audio_sample_count={} core_sample_count={} left_margin_sample_count={} right_margin_sample_count={}",
            asset.render_asset_id,
            asset.segment_id,
            asset.render_version,
            self._composition_builder._sample_rate,
            asset.audio_sample_count,
            asset.core_sample_count,
            asset.left_margin_sample_count,
            asset.right_margin_sample_count,
        )
        metadata = {
            "render_asset_id": asset.render_asset_id,
            "segment_id": asset.segment_id,
            "render_version": asset.render_version,
            "semantic_tokens": asset.semantic_tokens,
            "phone_ids": asset.phone_ids,
            "decoder_frame_count": asset.decoder_frame_count,
            "audio_sample_count": asset.audio_sample_count,
            "left_margin_sample_count": asset.left_margin_sample_count,
            "core_sample_count": asset.core_sample_count,
            "right_margin_sample_count": asset.right_margin_sample_count,
            "trace": asset.trace,
            "edit_context": dict(asset.edit_context or {}),
        }
        self._asset_store.write_formal_json_atomic(f"segments/{asset.render_asset_id}/metadata.json", metadata)

    def _write_boundary_asset(self, job_id: str, asset: BoundaryAssetPayload) -> None:
        del job_id
        wav_bytes = build_wav_bytes(
            self._composition_builder._sample_rate,
            float_audio_chunk_to_pcm16_bytes(asset.boundary_audio.astype(np.float32, copy=False)),
        )
        self._asset_store.write_formal_bytes_atomic(f"boundaries/{asset.boundary_asset_id}/audio.wav", wav_bytes)
        metadata = {
            "boundary_asset_id": asset.boundary_asset_id,
            "left_segment_id": asset.left_segment_id,
            "left_render_version": asset.left_render_version,
            "right_segment_id": asset.right_segment_id,
            "right_render_version": asset.right_render_version,
            "edge_version": asset.edge_version,
            "boundary_strategy": asset.boundary_strategy,
            "boundary_sample_count": asset.boundary_sample_count,
            "trace": asset.trace,
        }
        self._asset_store.write_formal_json_atomic(f"boundaries/{asset.boundary_asset_id}/metadata.json", metadata)

    def _write_block_asset(self, job_id: str, asset: BlockCompositionAssetPayload) -> None:
        del job_id
        wav_bytes = build_wav_bytes(
            asset.sample_rate,
            float_audio_chunk_to_pcm16_bytes(asset.audio.astype(np.float32, copy=False)),
        )
        self._asset_store.write_formal_bytes_atomic(f"blocks/{asset.block_asset_id}/audio.wav", wav_bytes)
        render_job_logger.info(
            "block asset persisted block_asset_id={} block_id={} sample_rate={} audio_sample_count={} segment_ids={} edge_count={}",
            asset.block_asset_id,
            asset.block_id,
            asset.sample_rate,
            asset.audio_sample_count,
            list(asset.segment_ids),
            len(asset.edge_entries),
        )
        metadata = {
            "block_id": asset.block_id,
            "block_asset_id": asset.block_asset_id,
            "segment_ids": asset.segment_ids,
            "audio_sample_count": asset.audio_sample_count,
            "segment_entries": [
                {
                    "segment_id": entry.segment_id,
                    "audio_sample_span": list(entry.audio_sample_span),
                    "order_key": entry.order_key,
                    "render_asset_id": entry.render_asset_id,
                }
                for entry in asset.segment_entries
            ],
            "edge_entries": [
                {
                    "edge_id": entry.edge_id,
                    "left_segment_id": entry.left_segment_id,
                    "right_segment_id": entry.right_segment_id,
                    "boundary_strategy": entry.boundary_strategy,
                    "effective_boundary_strategy": entry.effective_boundary_strategy,
                    "pause_duration_seconds": entry.pause_duration_seconds,
                    "boundary_sample_span": list(entry.boundary_sample_span),
                    "pause_sample_span": list(entry.pause_sample_span),
                }
                for entry in asset.edge_entries
            ],
            "marker_entries": [
                {
                    "marker_type": entry.marker_type,
                    "sample": entry.sample,
                    "related_id": entry.related_id,
                }
                for entry in asset.marker_entries
            ],
        }
        self._asset_store.write_formal_json_atomic(f"blocks/{asset.block_asset_id}/metadata.json", metadata)

    def _write_composition_asset(self, job_id: str, manifest: DocumentCompositionManifestPayload) -> None:
        audio = manifest.audio if manifest.audio is not None else np.zeros(0, dtype=np.float32)
        wav_bytes = build_wav_bytes(
            manifest.sample_rate,
            float_audio_chunk_to_pcm16_bytes(audio.astype(np.float32, copy=False)),
        )
        self._asset_store.write_staging_bytes(
            job_id,
            f"compositions/{manifest.composition_manifest_id}/audio.wav",
            wav_bytes,
        )

    def _write_timeline_manifest(self, manifest: TimelineManifest) -> None:
        self._asset_store.write_formal_json_atomic(
            f"timelines/{manifest.timeline_manifest_id}/manifest.json",
            manifest.model_dump(mode="json"),
        )

    def _get_control_action(self, job_id: str) -> str | None:
        job = self._runtime.get_job(job_id)
        if job is None:
            return None
        if job.cancel_requested:
            return "cancelled_partial"
        if job.pause_requested:
            return "paused"
        return None

    def _build_cancel_checker(self, plan: RenderPlan) -> Callable[[], bool]:
        def _should_cancel() -> bool:
            job = self._runtime.get_job(plan.job_id)
            return job is not None and job.cancel_requested

        return _should_cancel

    def _commit_partial_after_segment(self, plan: RenderPlan, *, status: str) -> None:
        active_session = self._repository.get_active_session()
        if active_session is None:
            raise EditSessionNotFoundError("Active edit session not found.")
        for segment in plan.segments:
            if segment.render_status != "ready" or not segment.render_asset_id:
                break
            if segment.segment_id not in plan.segment_assets:
                plan.segment_assets[segment.segment_id] = self._asset_store.load_segment_asset(segment.render_asset_id)
        if status == "cancelled_partial":
            # Preserve completed audio without starting more model work after cancellation.
            for edge in plan.edges:
                left = plan.segment_assets.get(edge.left_segment_id)
                right = plan.segment_assets.get(edge.right_segment_id)
                if left is None or right is None or edge.edge_id in plan.boundary_assets:
                    continue
                asset = self._build_fallback_boundary_asset(left, right, edge)
                plan.boundary_assets[edge.edge_id] = asset
                edge.effective_boundary_strategy = asset.boundary_strategy
                edge.boundary_sample_count = asset.boundary_sample_count
                self._write_boundary_asset(plan.job_id, asset)
        working_snapshot = self._build_temporary_snapshot(plan)
        segments_by_id = {segment.segment_id: segment for segment in working_snapshot.segments}
        checkpoint, partial_snapshot = self._checkpoint_service.save_partial_head(
            document_id=plan.document_id,
            job_id=plan.job_id,
            active_session=active_session,
            full_snapshot=working_snapshot,
            resolve_boundary_context=lambda edge: self._get_segment_context(
                plan=plan,
                snapshot=working_snapshot,
                segment=segments_by_id[edge.left_segment_id],
            ),
            segment_assets=plan.segment_assets,
            boundary_assets=plan.boundary_assets,
            status=status,
        )
        with self._repository.transaction():
            latest_session = self._repository.get_active_session() or active_session
            partial_label = "部分完成（暂停）" if status == "paused" else "部分完成（取消）"
            history_cursor, _ = self._repository.push_history_entry(
                plan.document_id,
                partial_snapshot.snapshot_id,
                partial_label,
                current_cursor=latest_session.history_cursor,
            )
            self._repository.upsert_active_session(
                latest_session.model_copy(
                    update={
                        "session_status": "ready",
                        "baseline_snapshot_id": latest_session.baseline_snapshot_id or partial_snapshot.snapshot_id,
                        "head_snapshot_id": partial_snapshot.snapshot_id,
                        "history_cursor": history_cursor,
                        "active_job_id": None,
                        "updated_at": datetime.now(timezone.utc),
                    }
                )
            )
        self._runtime.emit_event(
            plan.job_id,
            "checkpoint_saved",
            checkpoint.model_dump(mode="json"),
        )
        timeline = self._asset_store.load_timeline_manifest(checkpoint.timeline_manifest_id)
        for entry in timeline.block_entries:
            if entry.block_asset_id in plan.emitted_block_ids:
                continue
            self._runtime.emit_event(
                plan.job_id,
                "block_completed",
                {
                    "block_asset_id": entry.block_asset_id,
                    "segment_ids": list(entry.segment_ids),
                    "audio_sample_count": entry.audio_sample_count,
                },
            )
            plan.emitted_block_ids.add(entry.block_asset_id)
        committed_block_asset_ids = self._update_job_committed_state(
            job_id=plan.job_id,
            document_version=checkpoint.document_version,
            timeline=timeline,
            changed_block_asset_ids=plan.changed_block_asset_ids,
        )
        self._runtime.emit_event(
            plan.job_id,
            "timeline_committed",
            {
                "document_version": checkpoint.document_version,
                "timeline_version": timeline.timeline_version,
                "timeline_manifest_id": timeline.timeline_manifest_id,
                "playable_sample_span": list(timeline.playable_sample_span),
                "changed_block_asset_ids": committed_block_asset_ids,
            },
        )
        terminal_message = "当前段已完成，作业已暂停并提交 partial head。" if status == "paused" else "当前段已完成，作业已取消并保留 partial head。"
        terminal_event = "job_paused" if status == "paused" else "job_cancelled_partial"
        self._publish_terminal_job_state(
            plan.job_id,
            status=status,
            message=terminal_message,
            result_document_version=checkpoint.document_version,
            checkpoint_id=checkpoint.checkpoint_id,
            resume_token=checkpoint.resume_token,
        )
        self._runtime.emit_event(
            plan.job_id,
            terminal_event,
            {
                "job_id": plan.job_id,
                "checkpoint_id": checkpoint.checkpoint_id,
                "document_version": checkpoint.document_version,
                "resume_token": checkpoint.resume_token,
            },
        )
        raise _PartialRenderCommitted(
            checkpoint=checkpoint,
            status=status,
            message=terminal_message,
        )

    def _ensure_not_cancelled(self, job_id: str) -> None:
        job = self._runtime.get_job(job_id)
        if job is not None and job.cancel_requested:
            raise _CancelledJobError("Render job cancelled.")

    def _persist_job_snapshot(self, job: RenderJobRecord | Any) -> None:
        existing = self._repository.get_render_job(job.job_id)
        record = RenderJobRecord(
            job_id=job.job_id,
            document_id=job.document_id,
            job_kind=existing.job_kind if existing is not None else "initialize",
            snapshot_id=existing.snapshot_id if existing is not None else None,
            target_segment_ids=existing.target_segment_ids if existing is not None else [],
            target_edge_ids=existing.target_edge_ids if existing is not None else [],
            target_block_ids=existing.target_block_ids if existing is not None else [],
            status=job.status,
            progress=job.progress,
            message=job.message,
            error_code=job.error_code,
            runtime_error=job.runtime_error,
            cancel_requested=job.cancel_requested,
            pause_requested=job.pause_requested,
            current_segment_index=job.current_segment_index,
            total_segment_count=job.total_segment_count,
            current_block_index=job.current_block_index,
            total_block_count=job.total_block_count,
            result_document_version=job.result_document_version,
            committed_document_version=job.committed_document_version,
            committed_timeline_manifest_id=job.committed_timeline_manifest_id,
            committed_playable_sample_span=job.committed_playable_sample_span,
            changed_block_asset_ids=list(job.changed_block_asset_ids),
            checkpoint_id=job.checkpoint_id,
            resume_token=job.resume_token,
            updated_at=job.updated_at,
        )
        with self._repository.transaction():
            self._repository.save_render_job(record)
            if job.status in {"completed", "paused", "cancelled_partial", "failed"}:
                receipt = self._repository.get_operation_receipt_by_job_id(job.job_id)
                if receipt is not None and receipt.status != "finished":
                    active_session = self._repository.get_active_session()
                    committed = bool(
                        job.committed_document_version is not None
                        or job.status in {"completed", "paused", "cancelled_partial"}
                    )
                    error_code = job.error_code
                    error_detail = job.message if job.status == "failed" else None
                    self._repository.upsert_operation_receipt(
                        receipt.model_copy(
                            update={
                                "status": "finished",
                                "outcome": job.status,
                                "committed": committed,
                                "result_document_id": job.document_id,
                                "result_document_version": job.committed_document_version or job.result_document_version,
                                "result_snapshot_id": (
                                    active_session.head_snapshot_id
                                    if active_session is not None and active_session.document_id == job.document_id
                                    else receipt.result_snapshot_id
                                ),
                                "result_checkpoint_id": job.checkpoint_id,
                                "result_state_revision": self._repository.get_state_revision(),
                                "error_code": error_code,
                                "error_detail": error_detail,
                                "updated_at": datetime.now(timezone.utc),
                            }
                        )
                    )

    def _persist_runtime_job(self, job_id: str) -> None:
        job = self._runtime.get_job(job_id)
        if job is None:
            return
        self._persist_job_snapshot(job)

    def _publish_terminal_job_state(self, job_id: str, **updates: Any) -> None:
        """先在同一事务中落盘作业终态与操作回执，再发布内存运行态，消除 completed/accepted 可观察窗口（F10）。"""
        job = self._runtime.get_job(job_id)
        if job is not None:
            terminal_snapshot = job.model_copy(
                update={**updates, "updated_at": datetime.now(timezone.utc)},
            )
            self._persist_job_snapshot(terminal_snapshot)
        self._runtime.update_job(job_id, **updates)

    def _mark_terminal(self, job_id: str, *, status: str, message: str) -> None:
        job = self._runtime.get_job(job_id)
        if job is not None and status != "completed":
            self._update_stage(
                job_id,
                job.current_stage,
                state="failed",
                current_checkpoint=job.current_checkpoint,
                message=message,
            )
        updates: dict[str, Any] = {
            "status": status,
            "phase": "failed" if status == "failed" else ("completed" if status == "completed" else job.phase if job else "queued"),
            "message": message,
        }
        if status == "completed":
            updates["progress"] = 1.0
        self._publish_terminal_job_state(job_id, **updates)

    def _handle_runtime_failure(self, plan: RenderPlan, exc: RuntimeFailure) -> None:
        report_failure(None, exc)
        if self._model_catalog is not None:
            catalog_models = {
                (binding.model_id, binding.model_revision)
                for binding in plan.voice_bindings
                if binding.model_id and binding.model_id != "gpt-sovits-v2" and binding.model_revision
            }
            for model_id, model_revision in catalog_models:
                self._model_catalog.mark_runtime_failure(model_id, model_revision, exc.info.error_code)
        _, payload = map_runtime_error(exc.info, job_id=plan.job_id)
        error = payload["error"]
        render_job_logger.error(
            "Runtime render failed job_id={} code={} phase={} checkpoint={}",
            plan.job_id, error["code"], error["phase"], error["checkpoint"],
        )
        self._rollback_uncommitted_assets(plan.job_id)
        self._runtime.update_job(plan.job_id, error_code=error["code"], runtime_error=error)
        self._mark_terminal(plan.job_id, status="failed", message=error["message"])
        self._runtime.emit_event(plan.job_id, "runtime_error", error)
        self._runtime.emit_event(
            plan.job_id,
            "job_failed",
            {
                "job_id": plan.job_id,
                "error_code": error["code"],
                "message": error["message"],
                "runtime_error": error,
            },
        )

    def _handle_unexpected_failure(self, plan: RenderPlan, phase: str, exc: Exception) -> None:
        """S4-A3: 将后台作业中未分类 Exception 统一包装为 UNEXPECTED_RUNTIME_ERROR envelope。"""
        wrapped = RuntimeFailure(
            error_info(
                "UNEXPECTED_RUNTIME_ERROR",
                checkpoint=f"render_job.{phase}",
                message="Background render job failed unexpectedly.",
            ),
            exc,
        )
        self._handle_runtime_failure(plan, wrapped)

    @staticmethod
    def _log_background_job_failure(
        *,
        job_kind: str,
        job_id: str,
        document_id: str,
        phase: str,
        exc: Exception,
    ) -> None:
        # S4-A4: 完整堆栈写入受限 .jsonl，主日志仅输出单行结构化定位
        render_job_logger.error(
            "event=job.unexpected_error job_kind={} job_id={} document_id={} phase={} error_type={}",
            job_kind,
            job_id,
            document_id,
            phase,
            type(exc).__name__,
        )

    def _mark_session_failed(self, document_id: str) -> None:
        session = self._repository.get_active_session()
        if session is None or session.document_id != document_id:
            return
        failed_session = session.model_copy(
            update={
                "session_status": "failed",
                "active_job_id": None,
                "updated_at": datetime.now(timezone.utc),
            }
        )
        self._repository.upsert_active_session(failed_session)

    def _get_available_composition_manifest_id(self, snapshot: DocumentSnapshot) -> str | None:
        if snapshot.composition_manifest_id is not None:
            return snapshot.composition_manifest_id
        export_job = self._repository.get_latest_completed_export_job(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            export_kind="composition",
        )
        if export_job is None or export_job.output_manifest is None:
            return None
        return export_job.output_manifest.composition_manifest_id

    def _rollback_uncommitted_assets(self, job_id: str) -> None:
        cleanup_operation("application.staging_cleanup", lambda: self._asset_store.cleanup_staging_job(job_id), wrap_failure=False)

    def _enqueue_edit_job(
        self,
        *,
        job_kind: str,
        message: str,
        snapshot: DocumentSnapshot,
        impact: TargetedRenderPlan,
        skip_render: bool = False,
        skip_compose: bool = False,
        history_label: str = "编辑更新",
    ) -> RenderJobAcceptedResponse:
        with self._runtime.lifecycle_lock:
            return self._enqueue_edit_job_locked(
                job_kind=job_kind, message=message, snapshot=snapshot, impact=impact,
                skip_render=skip_render, skip_compose=skip_compose, history_label=history_label,
            )

    def _enqueue_edit_job_locked(
        self,
        *,
        job_kind: str,
        message: str,
        snapshot: DocumentSnapshot,
        impact: TargetedRenderPlan,
        skip_render: bool = False,
        skip_compose: bool = False,
        history_label: str = "编辑更新",
    ) -> RenderJobAcceptedResponse:
        if self._capability_provider is not None and not self._capability_provider().get("edit", True):
            raise ProjectReadOnlyError("Project is read-only degraded; editing is unavailable.")
        try:
            self._runtime.assert_can_start()
        except RuntimeError as exc:
            raise ActiveRenderJobConflictError(str(exc)) from exc

        active_session = self._session_service.require_active_session()
        if snapshot.document_id != active_session.document_id:
            raise SnapshotStateError("The active document changed while the edit was being planned.")
        current_head = self._session_service.get_head_snapshot()
        if snapshot.document_version != current_head.document_version + 1:
            raise SnapshotStateError("The document head changed while the edit was being planned.")
        if self._stored_voice_binding_validator is not None:
            # 仅校验本次需渲染或尚无有效音频的段；保留旧音频且未重推理的段允许暂存 reference_missing 状态
            segments_to_validate = [
                segment
                for segment in snapshot.segments
                if (
                    segment.segment_id in impact.target_segment_ids
                    or (not skip_render and (segment.render_status != "ready" or not segment.render_asset_id))
                )
            ]
            for segment in segments_to_validate:
                binding = self._render_config_resolver._resolve_voice_binding(snapshot=snapshot, segment=segment)
                self._stored_voice_binding_validator(binding)
        request = self._require_initialize_request(active_session)
        now = datetime.now(timezone.utc)
        job = RenderJobResponse(
            job_id=uuid4().hex,
            document_id=snapshot.document_id,
            status="queued",
            progress=0.0,
            message=message,
            cancel_requested=False,
            pause_requested=False,
            updated_at=now,
        )
        self._queued_edit_jobs[job.job_id] = QueuedEditJob(
            job_kind=job_kind,
            request=request,
            snapshot=snapshot,
            target_segment_ids=set(impact.target_segment_ids),
            target_edge_ids=set(impact.target_edge_ids),
            target_block_ids=set(impact.target_block_ids),
            compose_only=impact.compose_only,
            earliest_changed_order_key=impact.earliest_changed_order_key,
            timeline_reflow_required=impact.timeline_reflow_required,
            change_reason=impact.change_reason,
            skip_render=skip_render,
            skip_compose=skip_compose,
            history_label=history_label,
        )
        self._repository.upsert_active_session(
            active_session.model_copy(
                update={
                    "active_job_id": job.job_id,
                    "updated_at": now,
                }
            )
        )
        self._repository.save_render_job(
            RenderJobRecord(
                job_id=job.job_id,
                document_id=job.document_id,
                job_kind=job_kind,
                snapshot_id=None,
                target_segment_ids=sorted(impact.target_segment_ids),
                target_edge_ids=sorted(impact.target_edge_ids),
                target_block_ids=sorted(impact.target_block_ids),
                status=job.status,
                progress=job.progress,
                message=job.message,
                cancel_requested=job.cancel_requested,
                pause_requested=job.pause_requested,
                result_document_version=None,
                updated_at=job.updated_at,
            )
        )
        self._runtime.start_job(job)
        self._persist_runtime_job(job.job_id)
        if self._run_jobs_in_background:
            worker = threading.Thread(target=self.run_edit_job, args=(job.job_id,), daemon=True)
            worker.start()
        accepted_job = job.model_copy(
            deep=True,
            update={
                "status": "preparing" if job.status == "queued" else job.status,
                "phase": "queued",
                "current_stage": "model",
            },
        )
        return RenderJobAcceptedResponse(job=accepted_job)

    def _enqueue_configuration_job(
        self,
        *,
        job_kind: str,
        message: str,
        before_snapshot: DocumentSnapshot,
        after_snapshot: DocumentSnapshot,
        change_reason: str,
    ) -> RenderJobAcceptedResponse:
        if self._capability_provider is not None and not self._capability_provider().get("edit", True):
            raise ProjectReadOnlyError("Project is read-only degraded; editing is unavailable.")
        if after_snapshot.document_version <= before_snapshot.document_version:
            after_snapshot = after_snapshot.model_copy(
                deep=True,
                update={"document_version": before_snapshot.document_version + 1},
            )
        changed_segment_ids = self._collect_changed_segment_ids(
            before_snapshot=before_snapshot,
            after_snapshot=after_snapshot,
        )
        marked_snapshot = self._mark_segments_for_rerender(
            snapshot=after_snapshot,
            segment_ids=changed_segment_ids,
        )
        impact = self._render_planner.for_snapshot_change(
            before_snapshot=before_snapshot,
            after_snapshot=marked_snapshot,
            changed_segment_ids=changed_segment_ids,
            change_reason=change_reason,
        )
        return self._enqueue_edit_job(
            job_kind=job_kind,
            message=message,
            snapshot=marked_snapshot,
            impact=impact,
        )

    @staticmethod
    def _segment_raw_config_key(
        resolver: RenderConfigResolver,
        snapshot: DocumentSnapshot,
        segment: EditableSegment,
    ) -> tuple[dict[str, object], dict[str, object]]:
        profile = resolver._resolve_render_profile(snapshot=snapshot, segment=segment)
        binding = resolver._resolve_voice_binding(snapshot=snapshot, segment=segment)
        return (
            profile.model_dump(mode="json", exclude={"render_profile_id", "scope"}),
            binding.model_dump(mode="json", exclude={"voice_binding_id", "scope"}),
        )

    def _collect_changed_segment_ids(
        self,
        *,
        before_snapshot: DocumentSnapshot,
        after_snapshot: DocumentSnapshot,
    ) -> set[str]:
        self._preserve_custom_reference_bindings(before_snapshot, after_snapshot)
        before_by_id = {segment.segment_id: segment for segment in before_snapshot.segments}
        changed_segment_ids: set[str] = set()
        for segment in after_snapshot.segments:
            before_seg = before_by_id.get(segment.segment_id)
            if before_seg is None:
                changed_segment_ids.add(segment.segment_id)
                continue
            try:
                after_resolved = self._render_config_resolver.resolve_segment(
                    snapshot=after_snapshot,
                    segment_id=segment.segment_id,
                )
            except EditSessionNotFoundError:
                raise
            except (LookupError, ValueError):
                # 旧/新预设均缺失时，若该段配置未变且已有就绪音频则保留现状，避免误标或阻断其他段
                if (
                    segment.render_status == "ready"
                    and segment.render_asset_id
                    and self._segment_raw_config_key(self._render_config_resolver, before_snapshot, before_seg)
                    == self._segment_raw_config_key(self._render_config_resolver, after_snapshot, segment)
                ):
                    continue
                changed_segment_ids.add(segment.segment_id)
                continue
            try:
                before_resolved = self._render_config_resolver.resolve_segment(
                    snapshot=before_snapshot,
                    segment_id=segment.segment_id,
                )
            except EditSessionNotFoundError:
                raise
            except (LookupError, ValueError):
                # before_snapshot 引用的旧预设已删或失效，而 after_snapshot 已解析为有效预设，判定为配置变更
                changed_segment_ids.add(segment.segment_id)
                continue
            if before_resolved.render_context_fingerprint != after_resolved.render_context_fingerprint:
                changed_segment_ids.add(segment.segment_id)
                continue
            if before_resolved.model_cache_key != after_resolved.model_cache_key:
                changed_segment_ids.add(segment.segment_id)
        return changed_segment_ids

    def _preserve_custom_reference_bindings(self, before: DocumentSnapshot, after: DocumentSnapshot) -> None:
        """Give changed segments an isolated profile when their custom binding key moves."""
        old_segments = {segment.segment_id: segment for segment in before.segments}
        before_groups = {group.group_id for group in before.groups}
        profiles = list(after.render_profiles)
        migrated: dict[tuple[str, str, str], RenderProfile] = {}
        segments = []
        for segment in after.segments:
            previous = old_segments.get(segment.segment_id)
            if previous is None:
                previous = segment.model_copy(update={
                    "group_id": segment.group_id if segment.group_id in before_groups else None,
                    "voice_binding_id": None, "render_profile_id": None,
                })
            old_binding = self._render_config_resolver._resolve_voice_binding(snapshot=before, segment=previous)
            new_binding = self._render_config_resolver._resolve_voice_binding(snapshot=after, segment=segment)
            old_key = build_binding_key(voice_id=old_binding.voice_id, model_key=old_binding.model_id or old_binding.model_key)
            new_key = build_binding_key(voice_id=new_binding.voice_id, model_key=new_binding.model_id or new_binding.model_key)
            if old_key == new_key:
                segments.append(segment)
                continue
            old_profile = self._render_config_resolver._resolve_render_profile(snapshot=before, segment=previous)
            override = old_profile.reference_overrides_by_binding.get(old_key)
            if override is None:
                override = self._render_config_resolver._resolve_legacy_binding_fallback(old_profile)
            profile = self._render_config_resolver._resolve_render_profile(snapshot=after, segment=segment)
            if (override is None and new_key not in profile.reference_overrides_by_binding) or (
                override is not None and profile.reference_overrides_by_binding.get(new_key) == override
            ):
                segments.append(segment)
                continue
            key = (profile.render_profile_id, old_key, new_key)
            clone = migrated.get(key)
            if clone is None:
                overrides = dict(profile.reference_overrides_by_binding)
                if override is None:
                    # Preset is the current selection; historical custom values
                    # for the destination voice must not become active again.
                    overrides.pop(new_key, None)
                else:
                    overrides[new_key] = override.model_copy(deep=True)
                clone = profile.model_copy(deep=True, update={
                    "render_profile_id": f"profile-segment-{uuid4().hex}", "scope": "segment",
                    "reference_overrides_by_binding": overrides,
                })
                migrated[key] = clone
                profiles.append(clone)
            segments.append(segment.model_copy(update={"render_profile_id": clone.render_profile_id}))
        after.render_profiles = profiles
        after.segments = segments

    @staticmethod
    def _mark_segments_for_rerender(*, snapshot: DocumentSnapshot, segment_ids: set[str]) -> DocumentSnapshot:
        if not segment_ids:
            return snapshot
        next_segments: list[EditableSegment] = []
        for segment in snapshot.segments:
            if segment.segment_id not in segment_ids:
                next_segments.append(segment.model_copy(deep=True))
                continue
            next_segments.append(
                segment.model_copy(
                    deep=True,
                    update={
                        "render_version": segment.render_version + 1,
                        "render_asset_id": None,
                        "assembled_audio_span": None,
                        "effective_duration_samples": None,
                        "render_status": "pending",
                    },
                )
            )
        return snapshot.model_copy(deep=True, update={"segments": next_segments})

    def _resolve_segment_assigned_render_profile_id(self, snapshot: DocumentSnapshot, segment_id: str) -> str | None:
        segment = next((item for item in snapshot.segments if item.segment_id == segment_id), None)
        if segment is None:
            raise EditSessionNotFoundError(f"Segment '{segment_id}' not found.")
        return self._render_config_resolver._resolve_render_profile(
            snapshot=snapshot,
            segment=segment,
        ).render_profile_id

    def _prepare_render_profile_patch(self, patch: RenderProfilePatchRequest) -> RenderProfilePatchRequest:
        reference_override = patch.reference_override
        if (
            reference_override is None
            or reference_override.operation != "upsert"
            or not reference_override.session_reference_asset_id
        ):
            return patch
        asset = self._session_service.update_session_reference_asset(
            reference_asset_id=reference_override.session_reference_asset_id,
            binding_key=reference_override.binding_key,
            reference_text=reference_override.reference_text,
            reference_language=reference_override.reference_language,
        )
        return patch.model_copy(
            update={
                "reference_override": reference_override.model_copy(
                    update={
                        "reference_identity": f"{asset.session_id}:{asset.reference_asset_id}",
                        "reference_audio_fingerprint": asset.audio_fingerprint,
                        "reference_audio_path": asset.audio_path,
                        "reference_text_fingerprint": asset.reference_text_fingerprint,
                    }
                )
            }
        )

    def _resolve_segment_assigned_voice_binding_id(self, snapshot: DocumentSnapshot, segment_id: str) -> str | None:
        segment = next((item for item in snapshot.segments if item.segment_id == segment_id), None)
        if segment is None:
            raise EditSessionNotFoundError(f"Segment '{segment_id}' not found.")
        return self._render_config_resolver._resolve_voice_binding(
            snapshot=snapshot,
            segment=segment,
        ).voice_binding_id

    @staticmethod
    def _build_default_configuration(request: InitializeEditSessionRequest) -> tuple[RenderProfile, VoiceBinding]:
        voice_binding = VoiceBinding(
            voice_binding_id=f"binding-session-{uuid4().hex}",
            scope="session",
            voice_id=request.voice_id or request.model_id,
            model_key=request.model_id,
            model_id=request.model_id,
            model_revision=request.model_revision,
            preset_id=request.preset_id or request.voice_id,
            preset_revision=request.preset_revision,
        )
        reference_overrides_by_binding: dict[str, ReferenceBindingOverride] = {}
        if request.reference_source == "custom":
            reference_overrides_by_binding[
                build_binding_key(voice_id=voice_binding.voice_id, model_key=voice_binding.model_key)
            ] = ReferenceBindingOverride(
                session_reference_asset_id=None,
                reference_audio_path=request.reference_audio_path,
                reference_text=request.reference_text,
                reference_language=request.reference_language,
            )
        render_profile = RenderProfile(
            render_profile_id=f"profile-session-{uuid4().hex}",
            scope="session",
            name="session-default",
            speed=request.speed,
            top_k=request.top_k,
            top_p=request.top_p,
            temperature=request.temperature,
            noise_scale=request.noise_scale,
            reference_overrides_by_binding=reference_overrides_by_binding,
        )
        return render_profile, voice_binding

    def _get_segment_context(
        self,
        *,
        plan: RenderPlan,
        snapshot: DocumentSnapshot,
        segment: EditableSegment,
    ) -> ReferenceContext:
        resolved_context, cache_key = self._build_resolved_context_from_segment(
            snapshot=snapshot,
            segment=segment,
        )
        context = plan.context_cache.get(cache_key)
        if context is not None:
            return context
        context = self._gateway.build_reference_context(
            resolved_context,
            should_cancel=self._build_cancel_checker(plan),
        )
        plan.context_cache[cache_key] = context
        return context

    def _build_resolved_context_from_segment(
        self,
        *,
        snapshot: DocumentSnapshot,
        segment: EditableSegment,
    ) -> tuple[ResolvedRenderContext, str]:
        resolved = self._render_config_resolver.resolve_segment(snapshot=snapshot, segment_id=segment.segment_id)
        resolved_reference = resolved.resolved_reference
        resolved_context = ResolvedRenderContext(
            voice_id=resolved.voice_binding.voice_id,
            model_key=resolved.voice_binding.model_key,
            model_id=resolved.voice_binding.model_id or resolved.voice_binding.model_key,
            model_revision=resolved.voice_binding.model_revision,
            preset_id=resolved.voice_binding.preset_id or resolved.voice_binding.voice_id,
            preset_revision=resolved.voice_binding.preset_revision,
            style_reference_audio_path=(
                resolved_reference.style_reference_audio_path
                if resolved_reference is not None
                else None
            ),
            style_reference_text=(
                resolved_reference.style_reference_text
                if resolved_reference is not None
                else None
            ),
            style_reference_language=(
                resolved_reference.style_reference_language
                if resolved_reference is not None
                else None
            ),
            reference_audio_path=(
                resolved_reference.reference_audio_path
                if resolved_reference is not None
                else (resolved.render_profile.reference_audio_path or "")
            ),
            reference_text=(
                resolved_reference.reference_text
                if resolved_reference is not None
                else (resolved.render_profile.reference_text or "")
            ),
            reference_language=(
                resolved_reference.reference_language
                if resolved_reference is not None
                else (resolved.render_profile.reference_language or "")
            ),
            reference_scope=(
                resolved_reference.reference_scope
                if resolved_reference is not None
                else "voice_preset"
            ),
            reference_identity=(
                resolved_reference.reference_identity
                if resolved_reference is not None
                else f"{resolved.voice_binding.voice_id}:preset"
            ),
            reference_audio_fingerprint=(
                resolved_reference.reference_audio_fingerprint
                if resolved_reference is not None
                else ""
            ),
            reference_text_fingerprint=(
                resolved_reference.reference_text_fingerprint
                if resolved_reference is not None
                else ""
            ),
            speed=resolved.render_profile.speed,
            top_k=resolved.render_profile.top_k,
            top_p=resolved.render_profile.top_p,
            temperature=resolved.render_profile.temperature,
            noise_scale=resolved.render_profile.noise_scale,
            resolved_voice_binding=ResolvedVoiceBinding(
                voice_binding_id=resolved.voice_binding.voice_binding_id,
                voice_id=resolved.voice_binding.voice_id,
                model_key=resolved.voice_binding.model_key,
                gpt_path=resolved.voice_binding.gpt_path,
                sovits_path=resolved.voice_binding.sovits_path,
                speaker_meta=dict(resolved.voice_binding.speaker_meta),
                model_id=resolved.voice_binding.model_id or resolved.voice_binding.model_key,
                model_revision=resolved.voice_binding.model_revision,
                preset_id=resolved.voice_binding.preset_id or resolved.voice_binding.voice_id,
                preset_revision=resolved.voice_binding.preset_revision,
            ),
            render_profile_id=resolved.render_profile.render_profile_id,
            render_profile_fingerprint=resolved.render_context_fingerprint,
            extra_overrides=dict(getattr(resolved.render_profile, "extra_overrides", None) or {}),
        )
        render_job_logger.debug(
            "event=segment.context.resolved segment_id={} voice_id={} model_key={} reference_language={} speed={} top_k={} top_p={} temperature={} noise_scale={} render_profile_id={} voice_binding_id={}",
            segment.segment_id,
            resolved_context.voice_id,
            resolved_context.model_key,
            resolved_context.reference_language,
            resolved_context.speed,
            resolved_context.top_k,
            resolved_context.top_p,
            resolved_context.temperature,
            resolved_context.noise_scale,
            resolved_context.render_profile_id,
            resolved_context.resolved_voice_binding.voice_binding_id,
        )
        return resolved_context, f"{resolved.model_cache_key}:{resolved.render_context_fingerprint}"

    @staticmethod
    def _build_resolved_context_from_request(request: InitializeEditSessionRequest) -> ResolvedRenderContext:
        return ResolvedRenderContext(
            voice_id=request.voice_id,
            model_key=request.model_id,
            model_id=request.model_id,
            model_revision=request.model_revision,
            preset_id=request.preset_id or request.voice_id,
            preset_revision=request.preset_revision,
            reference_audio_path=request.reference_audio_path or "",
            reference_text=request.reference_text or "",
            reference_language=request.reference_language or "",
            style_reference_audio_path=request.style_reference_audio_path,
            style_reference_text=request.style_reference_text,
            style_reference_language=request.style_reference_language,
            reference_scope="session_override" if request.reference_source == "custom" else "voice_preset",
            reference_identity=(
                f"{request.voice_id}:{request.model_id}"
                if request.reference_source == "custom"
                else f"{request.voice_id}:preset"
            ),
            speed=request.speed,
            top_k=request.top_k,
            top_p=request.top_p,
            temperature=request.temperature,
            noise_scale=request.noise_scale,
            resolved_voice_binding=ResolvedVoiceBinding(
                voice_binding_id="binding-session-default",
                voice_id=request.voice_id,
                model_key=request.model_id,
                model_id=request.model_id,
                model_revision=request.model_revision,
                preset_id=request.preset_id or request.voice_id,
                preset_revision=request.preset_revision,
            ),
            render_profile_id="profile-session-default",
        )

    @staticmethod
    def _require_initialize_request(active_session: ActiveDocumentState) -> InitializeEditSessionRequest:
        if active_session.initialize_request is None:
            raise SnapshotStateError("Active session initialize request is missing.")
        return active_session.initialize_request

    @staticmethod
    def _assert_document_version_matches(*, expected_version: int, actual_version: int) -> None:
        if expected_version != actual_version:
            raise SnapshotStateError(
                f"Base document version {expected_version} does not match current head document version {actual_version}."
            )

    def _load_sample_rate(self, asset_path, *, asset_id: str) -> int:
        try:
            sample_rate, _ = self._asset_store.load_wav_asset(asset_path)
        except FileNotFoundError as exc:
            raise AssetNotFoundError(f"Audio asset '{asset_id}' not found.") from exc
        return sample_rate

    def _load_segment_asset_or_404(self, render_asset_id: str) -> SegmentRenderAssetPayload:
        try:
            return self._asset_store.load_segment_asset(render_asset_id)
        except FileNotFoundError as exc:
            raise AssetNotFoundError(f"Segment asset '{render_asset_id}' not found.") from exc

    def _load_boundary_asset_or_404(self, boundary_asset_id: str) -> BoundaryAssetPayload:
        try:
            return self._asset_store.load_boundary_asset(boundary_asset_id)
        except FileNotFoundError as exc:
            raise AssetNotFoundError(f"Boundary asset '{boundary_asset_id}' not found.") from exc
