from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Callable
from uuid import uuid4

from backend.app.core.exceptions import (
    ActiveRenderJobConflictError,
    EditSessionNotFoundError,
    ProjectReadOnlyError,
    SnapshotStateError,
)
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    BaselineSnapshotResponse,
    CheckpointState,
    CheckpointWorkingSnapshotProjection,
    ConfigurationCommitResponse,
    CurrentCheckpointResponse,
    DocumentSnapshot,
    EditHistorySummary,
    EditSessionSnapshotResponse,
    EditableEdgeResponse,
    EditableSegmentResponse,
    EditorOperationReceipt,
    EditorStateResponse,
    GroupListResponse,
    InitializeEditSessionRequest,
    MaterializeCheckpointRequest,
    MaterializeCheckpointResponse,
    RenderProfileListResponse,
    RenderJobResponse,
    ResolveOperationRequest,
    TimelineManifest,
    VoiceBindingListResponse,
)
from backend.app.services.checkpoint_service import CheckpointService, validate_checkpoint_snapshots
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.model_catalog import ModelCatalogService
from backend.app.services.render_config_resolver import (
    FrozenPresetSnapshot,
    classify_preset_resolution,
    load_workspace_preset_snapshot,
)
from backend.app.services.session_reference_asset_service import (
    SessionReferenceAsset,
    SessionReferenceAssetService,
)
from backend.app.services.voice_service import VoiceService


def should_inline_segment_summary(total_segment_count: int) -> bool:
    return total_segment_count < 1000


def compute_operation_fingerprint(
    *,
    method: str,
    route: str,
    target: dict[str, Any] | None = None,
    body: Any = None,
) -> str:
    """计算规范化业务请求指纹（不含日志 request_id）。"""
    canonical = json.dumps(
        {
            "method": method.upper(),
            "route": route,
            "target": target or {},
            "body": body,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class EditSessionService:
    def __init__(
        self,
        *,
        repository: EditSessionRepository,
        asset_store: EditAssetStore,
        runtime: EditSessionRuntime,
        voice_service: VoiceService,
        session_reference_asset_service: SessionReferenceAssetService | None = None,
        capability_provider: Callable[[], dict[str, bool]] | None = None,
        model_catalog: ModelCatalogService | None = None,
        preset_snapshot_resolver: Callable[[str], FrozenPresetSnapshot | None] | None = None,
        project_identity_provider: Callable[[], tuple[str | None, str | None]] | None = None,
        state_revision_provider: Callable[[], int] | None = None,
    ) -> None:
        self._repository = repository
        self._asset_store = asset_store
        self._runtime = runtime
        self._voice_service = voice_service
        self._session_reference_asset_service = session_reference_asset_service or SessionReferenceAssetService(
            assets_root=asset_store.assets_root
        )
        self._capability_provider = capability_provider
        self._model_catalog = model_catalog
        self._preset_snapshot_resolver = preset_snapshot_resolver
        self._project_identity_provider = project_identity_provider
        self._state_revision_provider = state_revision_provider

    def _default_preset_snapshot_resolver(self, preset_revision: str) -> FrozenPresetSnapshot | None:
        assets_root = getattr(self._asset_store, "assets_root", None)
        if assets_root is None:
            return None
        return load_workspace_preset_snapshot(assets_root, preset_revision)

    def _assert_editable(self) -> None:
        if self._capability_provider is not None and not self._capability_provider().get("edit", True):
            raise ProjectReadOnlyError("Project is read-only degraded; editing is unavailable.")

    def prepare_initialize_request(self, request: InitializeEditSessionRequest) -> InitializeEditSessionRequest:
        if request.model_id and request.model_id != "gpt-sovits-v2":
            if self._model_catalog is not None:
                model, preset = self._model_catalog.resolve(
                    model_id=request.model_id,
                    model_revision=request.model_revision,
                    preset_id=request.preset_id,
                    preset_revision=request.preset_revision,
                )
                updates: dict[str, str] = {
                    "voice_id": request.voice_id or model.model_id,
                    "model_id": model.model_id,
                    "model_revision": model.model_revision,
                    "preset_id": preset.preset_id,
                    "preset_revision": preset.preset_revision,
                }
                if request.reference_source == "preset":
                    updates.update(
                        reference_audio_path=preset.speaker_reference_audio_path,
                        reference_text=preset.speaker_reference_text,
                        reference_language=preset.speaker_reference_language,
                    )
                else:
                    updates.update(
                        reference_audio_path=request.reference_audio_path or preset.speaker_reference_audio_path,
                        reference_text=request.reference_text or preset.speaker_reference_text,
                        reference_language=request.reference_language or preset.speaker_reference_language,
                    )
                return request.model_copy(update=updates)
            if request.reference_audio_path and request.reference_text and request.reference_language:
                return request.model_copy(update={"voice_id": request.voice_id or request.model_id})
        voice = self._voice_service.get_voice(request.voice_id or request.model_id)
        return request.model_copy(
            update={
                "voice_id": request.voice_id or voice.name,
                "reference_audio_path": request.reference_audio_path or voice.ref_audio,
                "reference_text": request.reference_text or voice.ref_text,
                "reference_language": request.reference_language or voice.ref_lang,
            }
        )

    def get_voice_profile(self, voice_id: str):
        return self._voice_service.get_voice(voice_id)

    def create_session_reference_asset(
        self,
        *,
        filename: str,
        payload: bytes,
        binding_key: str | None = None,
        reference_text: str = "",
        reference_language: str = "",
    ) -> SessionReferenceAsset:
        self._assert_editable()
        active_session = self.require_active_session()
        return self._session_reference_asset_service.create_asset(
            session_id=active_session.document_id,
            filename=filename,
            payload=payload,
            binding_key=binding_key,
            reference_text=reference_text,
            reference_language=reference_language,
        )

    def get_session_reference_asset(self, reference_asset_id: str) -> SessionReferenceAsset:
        active_session = self.require_active_session()
        return self._session_reference_asset_service.get_asset(
            session_id=active_session.document_id,
            reference_asset_id=reference_asset_id,
        )

    def update_session_reference_asset(
        self,
        *,
        reference_asset_id: str,
        binding_key: str | None = None,
        reference_text: str | None = None,
        reference_language: str | None = None,
    ) -> SessionReferenceAsset:
        self._assert_editable()
        active_session = self.require_active_session()
        return self._session_reference_asset_service.update_asset(
            session_id=active_session.document_id,
            reference_asset_id=reference_asset_id,
            binding_key=binding_key,
            reference_text=reference_text,
            reference_language=reference_language,
        )

    def initialize_document(self, request: InitializeEditSessionRequest) -> tuple[ActiveDocumentState, RenderJobResponse]:
        self._assert_editable()
        now = datetime.now(timezone.utc)
        document_id = uuid4().hex
        job_id = uuid4().hex
        session = ActiveDocumentState(
            document_id=document_id,
            session_status="initializing",
            baseline_snapshot_id=None,
            head_snapshot_id=None,
            active_job_id=job_id,
            editable_mode="segment",
            initialize_request=request,
            created_at=now,
            updated_at=now,
        )
        job = RenderJobResponse(
            job_id=job_id,
            document_id=document_id,
            status="queued",
            progress=0.0,
            message=f"初始化任务已创建，voice={request.voice_id}。",
            cancel_requested=False,
            pause_requested=False,
            updated_at=now,
        )
        self._repository.upsert_active_session(session)
        return session, job

    def _build_preset_resolution_map(self, snapshot: DocumentSnapshot | None) -> dict[str, dict[str, object]]:
        if snapshot is None:
            return {}
        snapshot_resolver = self._preset_snapshot_resolver or self._default_preset_snapshot_resolver
        return {
            binding.voice_binding_id: classify_preset_resolution(
                model_id=binding.model_id or binding.model_key,
                model_revision=binding.model_revision,
                preset_id=binding.preset_id,
                preset_revision=binding.preset_revision,
                model_catalog=self._model_catalog,
                preset_snapshot_resolver=snapshot_resolver,
            )
            for binding in snapshot.voice_bindings
        }

    def _build_snapshot_response(
        self,
        *,
        active_session: ActiveDocumentState,
        baseline_snapshot: DocumentSnapshot | None,
        head_snapshot: DocumentSnapshot | None,
        timeline: TimelineManifest | None,
        active_job: RenderJobResponse | None,
        composition_manifest_id: str | None,
        history: EditHistorySummary,
        inline_entities: bool | None = None,
    ) -> EditSessionSnapshotResponse:
        current_snapshot = head_snapshot or baseline_snapshot
        composition_audio_url = (
            f"/v1/edit-session/assets/compositions/{composition_manifest_id}/audio"
            if composition_manifest_id is not None
            else None
        )
        source_text = None
        if active_session.initialize_request is not None:
            source_text = active_session.initialize_request.raw_text
        elif current_snapshot is not None:
            source_text = self._build_snapshot_source_text(current_snapshot)
        total_segment_count = len(current_snapshot.segments) if current_snapshot is not None else 0
        should_inline = should_inline_segment_summary(total_segment_count) if inline_entities is None else inline_entities
        segments = (
            [EditableSegmentResponse.model_validate(segment.model_dump()) for segment in current_snapshot.segments]
            if current_snapshot is not None and should_inline
            else []
        )
        edges = (
            [EditableEdgeResponse.model_validate(edge.model_dump()) for edge in current_snapshot.edges]
            if current_snapshot is not None and should_inline
            else []
        )
        preset_resolution_map = self._build_preset_resolution_map(current_snapshot)
        return EditSessionSnapshotResponse(
            session_status=active_session.session_status,
            document_id=active_session.document_id,
            document_version=current_snapshot.document_version if current_snapshot is not None else None,
            source_text=source_text,
            default_render_profile_id=current_snapshot.default_render_profile_id if current_snapshot is not None else None,
            default_voice_binding_id=current_snapshot.default_voice_binding_id if current_snapshot is not None else None,
            baseline_version=baseline_snapshot.document_version if baseline_snapshot is not None else None,
            head_version=head_snapshot.document_version if head_snapshot is not None else None,
            total_segment_count=total_segment_count,
            total_edge_count=len(current_snapshot.edges) if current_snapshot is not None else 0,
            ready_segment_count=(
                sum(segment.render_asset_id is not None for segment in current_snapshot.segments)
                if current_snapshot is not None
                else 0
            ),
            ready_block_count=len(timeline.block_entries) if timeline is not None else (len(current_snapshot.block_ids) if current_snapshot is not None else 0),
            timeline_manifest_id=current_snapshot.timeline_manifest_id if current_snapshot is not None else None,
            composition_manifest_id=composition_manifest_id,
            composition_audio_url=composition_audio_url,
            playable_sample_span=timeline.playable_sample_span if timeline is not None else (
                (
                    0,
                    max(
                        entry.assembled_audio_span[1]
                        for entry in current_snapshot.segments
                        if entry.assembled_audio_span is not None
                    ),
                )
                if current_snapshot is not None
                and any(entry.assembled_audio_span is not None for entry in current_snapshot.segments)
                else None
            ),
            active_job=active_job,
            history=history,
            preset_resolution_map=preset_resolution_map,
            segments=segments,
            edges=edges,
        )

    def get_snapshot(self) -> EditSessionSnapshotResponse:
        active_session = self._repository.get_active_session()
        if active_session is None:
            return EditSessionSnapshotResponse(session_status="empty")

        baseline_snapshot = (
            self._repository.get_snapshot(active_session.baseline_snapshot_id)
            if active_session.baseline_snapshot_id
            else None
        )
        head_snapshot = (
            self._repository.get_snapshot(active_session.head_snapshot_id)
            if active_session.head_snapshot_id
            else None
        )
        current_snapshot = head_snapshot or baseline_snapshot
        timeline = self._load_timeline(current_snapshot)
        active_job = (
            self._runtime.get_job(active_session.active_job_id)
            if active_session.active_job_id is not None
            else None
        )
        composition_manifest_id = self._get_available_composition_manifest_id(current_snapshot)
        history = self._repository.get_history_summary(
            active_session.document_id,
            active_session.history_cursor,
        )
        return self._build_snapshot_response(
            active_session=active_session,
            baseline_snapshot=baseline_snapshot,
            head_snapshot=head_snapshot,
            timeline=timeline,
            active_job=active_job,
            composition_manifest_id=composition_manifest_id,
            history=history,
        )

    def get_editor_state(self) -> EditorStateResponse:
        """单次一致性读取编辑区所需的全部正式资源、时间线与完整 checkpoint 投影。"""
        with self._runtime.lifecycle_lock:
            project_id, workspace_id = (
                self._project_identity_provider()
                if self._project_identity_provider is not None
                else (None, None)
            )
            state_revision = (
                int(self._state_revision_provider())
                if self._state_revision_provider is not None
                else 0
            )
            with self._repository.transaction():
                active_session = self._repository.get_active_session()
                if active_session is None:
                    return EditorStateResponse(
                        state_revision=state_revision,
                        project_id=project_id,
                        workspace_id=workspace_id,
                        session_status="empty",
                        snapshot=EditSessionSnapshotResponse(session_status="empty"),
                        playback_coverage="none",
                    )
                baseline_snapshot = (
                    self._repository.get_snapshot(active_session.baseline_snapshot_id)
                    if active_session.baseline_snapshot_id
                    else None
                )
                head_snapshot = (
                    self._repository.get_snapshot(active_session.head_snapshot_id)
                    if active_session.head_snapshot_id
                    else None
                )
                current_snapshot = head_snapshot or baseline_snapshot
                checkpoint: CheckpointState | None = self._repository.get_latest_checkpoint(
                    active_session.document_id
                )
                working_snapshot: DocumentSnapshot | None = (
                    self._repository.get_snapshot(checkpoint.working_snapshot_id)
                    if checkpoint is not None and checkpoint.working_snapshot_id
                    else None
                )
                history = self._repository.get_history_summary(
                    active_session.document_id,
                    active_session.history_cursor,
                )
                composition_manifest_id = self._get_available_composition_manifest_id(current_snapshot)
                active_job = (
                    self._runtime.get_job(active_session.active_job_id)
                    if active_session.active_job_id is not None
                    else None
                )

        # 锁外执行文件解析与投影，避免慢磁盘读取阻塞生命周期锁
        timeline = self._load_timeline(current_snapshot)
        if (
            timeline is not None
            and current_snapshot is not None
            and (
                timeline.document_id != current_snapshot.document_id
                or timeline.document_version != current_snapshot.document_version
            )
        ):
            raise SnapshotStateError(
                "Timeline manifest version does not match the current head snapshot.",
                code="TIMELINE_VERSION_CONFLICT",
            )

        checkpoint_projection: CheckpointWorkingSnapshotProjection | None = None
        if checkpoint is not None:
            ordered_working_segments = validate_checkpoint_snapshots(
                active_session=active_session,
                checkpoint=checkpoint,
                head_snapshot=head_snapshot,
                working_snapshot=working_snapshot,
                require_resumable=False,
            )
            assert working_snapshot is not None
            checkpoint_projection = CheckpointWorkingSnapshotProjection(
                snapshot_id=working_snapshot.snapshot_id,
                document_id=working_snapshot.document_id,
                document_version=working_snapshot.document_version,
                default_render_profile_id=working_snapshot.default_render_profile_id,
                default_voice_binding_id=working_snapshot.default_voice_binding_id,
                segments=[
                    EditableSegmentResponse.model_validate(segment.model_dump())
                    for segment in ordered_working_segments
                ],
                edges=[
                    EditableEdgeResponse.model_validate(edge.model_dump())
                    for edge in working_snapshot.edges
                ],
                groups=[group.model_copy(deep=True) for group in working_snapshot.groups],
                render_profiles=[profile.model_copy(deep=True) for profile in working_snapshot.render_profiles],
                voice_bindings=[binding.model_copy(deep=True) for binding in working_snapshot.voice_bindings],
                preset_resolution_map=self._build_preset_resolution_map(working_snapshot),
            )

        snapshot_response = self._build_snapshot_response(
            active_session=active_session,
            baseline_snapshot=baseline_snapshot,
            head_snapshot=head_snapshot,
            timeline=timeline,
            active_job=active_job,
            composition_manifest_id=composition_manifest_id,
            history=history,
        )

        ordered_head_segments = (
            sorted(current_snapshot.segments, key=lambda item: item.order_key)
            if current_snapshot is not None
            else []
        )
        segments_list = [
            EditableSegmentResponse.model_validate(segment.model_dump())
            for segment in ordered_head_segments
        ]
        edges_list = (
            [EditableEdgeResponse.model_validate(edge.model_dump()) for edge in current_snapshot.edges]
            if current_snapshot is not None
            else []
        )
        groups_list = (
            [group.model_copy(deep=True) for group in current_snapshot.groups]
            if current_snapshot is not None
            else []
        )
        profiles_list = (
            [profile.model_copy(deep=True) for profile in current_snapshot.render_profiles]
            if current_snapshot is not None
            else []
        )
        bindings_list = (
            [binding.model_copy(deep=True) for binding in current_snapshot.voice_bindings]
            if current_snapshot is not None
            else []
        )

        playback_coverage: str = "none"
        if (
            current_snapshot is not None
            and len(ordered_head_segments) > 0
            and timeline is not None
            and len(timeline.segment_entries) > 0
        ):
            all_ready = all(
                seg.render_status == "ready" and seg.render_asset_id is not None
                for seg in ordered_head_segments
            )
            has_remaining_checkpoint = bool(
                checkpoint is not None and len(checkpoint.remaining_segment_ids) > 0
            )
            if all_ready and not has_remaining_checkpoint and len(timeline.segment_entries) >= len(ordered_head_segments):
                playback_coverage = "complete"
            else:
                playback_coverage = "partial"

        return EditorStateResponse(
            state_revision=state_revision,
            project_id=project_id,
            workspace_id=workspace_id,
            session_status=active_session.session_status,
            document_id=active_session.document_id,
            document_version=current_snapshot.document_version if current_snapshot is not None else None,
            head_snapshot_id=active_session.head_snapshot_id,
            snapshot=snapshot_response,
            segments=segments_list,
            edges=edges_list,
            groups=groups_list,
            render_profiles=profiles_list,
            voice_bindings=bindings_list,
            timeline=timeline,
            history=history,
            active_job=active_job,
            checkpoint=checkpoint,
            checkpoint_working_snapshot=checkpoint_projection,
            playback_coverage=playback_coverage,  # type: ignore[arg-type]
        )

    def commit_configuration_snapshot(
        self,
        *,
        before_snapshot: DocumentSnapshot,
        after_snapshot: DocumentSnapshot,
        pending_segment_ids: set[str] | None = None,
    ) -> ConfigurationCommitResponse:
        self._assert_editable()
        active_session = self.require_active_session()
        next_document_version = max(before_snapshot.document_version, after_snapshot.document_version)
        if next_document_version <= before_snapshot.document_version:
            next_document_version = before_snapshot.document_version + 1

        next_snapshot = (
            self._mark_segments_pending(after_snapshot, pending_segment_ids)
            if pending_segment_ids
            else after_snapshot
        )

        next_timeline_manifest_id = next_snapshot.timeline_manifest_id
        next_playback_map_version = next_snapshot.playback_map_version
        if next_snapshot.timeline_manifest_id is not None:
            current_timeline = self._asset_store.load_timeline_manifest(next_snapshot.timeline_manifest_id)
            next_timeline = self._build_committed_timeline_manifest(
                current_timeline=current_timeline,
                snapshot=next_snapshot,
                document_version=next_document_version,
            )
            self._asset_store.write_formal_json_atomic(
                f"timelines/{next_timeline.timeline_manifest_id}/manifest.json",
                next_timeline.model_dump(mode="json"),
            )
            next_timeline_manifest_id = next_timeline.timeline_manifest_id
            next_playback_map_version = next_document_version

        head_snapshot = next_snapshot.model_copy(
            deep=True,
            update={
                "snapshot_id": f"head-{uuid4().hex}",
                "snapshot_kind": "head",
                "document_version": next_document_version,
                "timeline_manifest_id": next_timeline_manifest_id,
                "playback_map_version": next_playback_map_version,
            },
        )
        self._repository.save_snapshot(head_snapshot)
        self._repository.upsert_active_session(
            active_session.model_copy(
                update={
                    "session_status": "ready",
                    "head_snapshot_id": head_snapshot.snapshot_id,
                    "active_job_id": None,
                    "updated_at": datetime.now(timezone.utc),
                }
            )
        )
        return ConfigurationCommitResponse(
            document_id=head_snapshot.document_id,
            document_version=head_snapshot.document_version,
            head_snapshot_id=head_snapshot.snapshot_id,
        )

    def _build_committed_timeline_manifest(
        self,
        *,
        current_timeline: TimelineManifest,
        snapshot: DocumentSnapshot,
        document_version: int,
    ) -> TimelineManifest:
        segments_by_id = {segment.segment_id: segment for segment in snapshot.segments}
        edges_by_id = {edge.edge_id: edge for edge in snapshot.edges}
        return current_timeline.model_copy(
            deep=True,
            update={
                "timeline_manifest_id": f"timeline-{uuid4().hex}",
                "document_version": document_version,
                "timeline_version": document_version,
                "segment_entries": [
                    entry.model_copy(
                        update={
                            "render_status": segments_by_id.get(entry.segment_id).render_status
                            if entry.segment_id in segments_by_id
                            else entry.render_status,
                            "group_id": segments_by_id.get(entry.segment_id).group_id
                            if entry.segment_id in segments_by_id
                            else entry.group_id,
                            "render_profile_id": segments_by_id.get(entry.segment_id).render_profile_id
                            if entry.segment_id in segments_by_id
                            else entry.render_profile_id,
                            "voice_binding_id": segments_by_id.get(entry.segment_id).voice_binding_id
                            if entry.segment_id in segments_by_id
                            else entry.voice_binding_id,
                        }
                    )
                    for entry in current_timeline.segment_entries
                ],
                "edge_entries": [
                    entry.model_copy(
                        update={
                            "pause_duration_seconds": edges_by_id.get(entry.edge_id).pause_duration_seconds
                            if entry.edge_id in edges_by_id
                            else entry.pause_duration_seconds,
                            "boundary_strategy": edges_by_id.get(entry.edge_id).boundary_strategy
                            if entry.edge_id in edges_by_id
                            else entry.boundary_strategy,
                            "effective_boundary_strategy": edges_by_id.get(entry.edge_id).effective_boundary_strategy
                            if entry.edge_id in edges_by_id and edges_by_id.get(entry.edge_id).effective_boundary_strategy
                            else entry.effective_boundary_strategy,
                        }
                    )
                    for entry in current_timeline.edge_entries
                ],
            },
        )

    @staticmethod
    def _mark_segments_pending(
        snapshot: DocumentSnapshot,
        pending_segment_ids: set[str],
    ) -> DocumentSnapshot:
        if not pending_segment_ids:
            return snapshot
        return snapshot.model_copy(
            deep=True,
            update={
                "segments": [
                    segment.model_copy(
                        update={
                            "render_status": "pending",
                        }
                    )
                    if segment.segment_id in pending_segment_ids
                    else segment.model_copy(deep=True)
                    for segment in snapshot.segments
                ]
            },
        )

    def delete_session(
        self,
        *,
        client_request_id: str | None = None,
        expected_state_revision: int | None = None,
        expected_document_id: str | None = None,
        expected_document_version: int | None = None,
        fingerprint: str | None = None,
    ) -> int:
        """带围栏与回执边界的结束会话：拒绝活动作业，先原子提交 DB 撤销与修订递增，再安全清理资产。"""
        with self._runtime.lifecycle_lock:
            now = datetime.now(timezone.utc)
            if client_request_id is not None:
                existing = self._repository.get_operation_receipt(client_request_id)
                if existing is not None:
                    if fingerprint is not None and existing.fingerprint != fingerprint:
                        raise SnapshotStateError(
                            "Request ID reused with a different payload.",
                            code="REQUEST_ID_CONFLICT",
                        )
                    if existing.outcome == "not_applied":
                        raise SnapshotStateError(
                            "Request was already sealed as not_applied.",
                            code="REQUEST_ALREADY_SEALED",
                        )
                    return existing.result_state_revision or self._repository.get_state_revision()

                current_rev = self._repository.get_state_revision()
                if expected_state_revision is not None and expected_state_revision != current_rev:
                    raise SnapshotStateError(
                        f"State revision mismatch: expected={expected_state_revision}, actual={current_rev}.",
                        code="STATE_REVISION_CONFLICT",
                    )

            active_session = self._repository.get_active_session()
            if expected_document_id is not None:
                if active_session is None or active_session.document_id != expected_document_id:
                    raise SnapshotStateError(
                        "Target document_id does not match active session.",
                        code="DOCUMENT_TARGET_CONFLICT",
                    )
            if expected_document_version is not None and active_session is not None:
                head = (
                    self._repository.get_snapshot(active_session.head_snapshot_id)
                    if active_session.head_snapshot_id
                    else None
                )
                if head is None or head.document_version != expected_document_version:
                    raise SnapshotStateError(
                        "Target document_version does not match active head.",
                        code="DOCUMENT_TARGET_CONFLICT",
                    )

            active_job_id = active_session.active_job_id if active_session is not None else None
            if active_job_id is not None:
                active_job = self._runtime.get_job(active_job_id)
                if active_job is not None and active_job.status not in {
                    "completed",
                    "failed",
                    "paused",
                    "cancelled_partial",
                }:
                    if client_request_id is not None:
                        raise ActiveRenderJobConflictError(
                            "Cannot end session while a render job is active."
                        )
                    # 兼容无回执旧路径
                    self._runtime.request_cancel(active_job_id)
                    self._runtime.wait_for_job_terminal(active_job_id)

            prev_doc_id = active_session.document_id if active_session is not None else None
            with self._repository.transaction():
                self._repository.clear()
                new_revision = self._repository.increment_state_revision()
                if client_request_id is not None:
                    self._repository.upsert_operation_receipt(
                        EditorOperationReceipt(
                            client_request_id=client_request_id,
                            action="delete_session",
                            fingerprint=fingerprint or "",
                            expected_state_revision=expected_state_revision,
                            expected_document_id=expected_document_id or prev_doc_id,
                            expected_document_version=expected_document_version,
                            status="finished",
                            outcome="applied",
                            result_state_revision=new_revision,
                            result_document_id=None,
                            committed=True,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            try:
                self._asset_store.clear_all()
            except Exception:
                # 资产清理失败不把已提交的会话结束伪报为未结束
                pass
            self._runtime.reset()
            return new_revision

    def get_operation_receipt(self, client_request_id: str) -> EditorOperationReceipt:
        receipt = self._repository.get_operation_receipt(client_request_id)
        if receipt is None:
            raise EditSessionNotFoundError(f"Operation receipt '{client_request_id}' not found.")
        return receipt

    def resolve_operation(
        self,
        client_request_id: str,
        request: ResolveOperationRequest,
    ) -> EditorOperationReceipt:
        """仅封口未登记请求；已登记则原样返回当前回执，绝不重放或取消业务。"""
        with self._runtime.lifecycle_lock:
            with self._repository.transaction():
                existing = self._repository.get_operation_receipt(client_request_id)
                if existing is not None:
                    return existing
                now = datetime.now(timezone.utc)
                sealed = EditorOperationReceipt(
                    client_request_id=client_request_id,
                    action=request.action,
                    fingerprint=request.fingerprint,
                    expected_state_revision=request.expected_state_revision,
                    status="finished",
                    outcome="not_applied",
                    result_state_revision=self._repository.get_state_revision(),
                    committed=False,
                    created_at=now,
                    updated_at=now,
                )
                self._repository.upsert_operation_receipt(sealed)
                return sealed

    def begin_fenced_operation(
        self,
        *,
        client_request_id: str,
        action: str,
        fingerprint: str,
        expected_state_revision: int | None,
        expected_document_id: str | None = None,
        expected_document_version: int | None = None,
        expected_project_id: str | None = None,
        expected_workspace_id: str | None = None,
        check_project_identity: bool = False,
    ) -> EditorOperationReceipt | None:
        """在调用方已持有锁的边界内执行回执查重、指纹校验、修订/目标围栏校验与 registered 登记。
        返回已有回执（表示应直接重放），或 None（表示新登记成功，可以执行业务）。
        """
        existing = self._repository.get_operation_receipt(client_request_id)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise SnapshotStateError(
                    "Request ID reused with a different payload.",
                    code="REQUEST_ID_CONFLICT",
                )
            if existing.outcome == "not_applied":
                raise SnapshotStateError(
                    "Request was already sealed as not_applied.",
                    code="REQUEST_ALREADY_SEALED",
                )
            return existing

        current_rev = self._repository.get_state_revision()
        if expected_state_revision is not None and expected_state_revision != current_rev:
            raise SnapshotStateError(
                f"State revision mismatch: expected={expected_state_revision}, actual={current_rev}.",
                code="STATE_REVISION_CONFLICT",
            )

        if check_project_identity and self._project_identity_provider is not None:
            actual_project_id, actual_workspace_id = self._project_identity_provider()
            if expected_project_id != actual_project_id or expected_workspace_id != actual_workspace_id:
                raise SnapshotStateError(
                    "Project/workspace identity mismatch.",
                    code="STATE_REVISION_CONFLICT",
                )

        if expected_document_id is not None or expected_document_version is not None:
            active_session = self._repository.get_active_session()
            if expected_document_id is not None:
                if active_session is None or active_session.document_id != expected_document_id:
                    raise SnapshotStateError(
                        "Target document_id does not match active session.",
                        code="DOCUMENT_TARGET_CONFLICT",
                    )
            if expected_document_version is not None:
                head = (
                    self._repository.get_snapshot(active_session.head_snapshot_id)
                    if active_session is not None and active_session.head_snapshot_id
                    else None
                )
                if head is None or head.document_version != expected_document_version:
                    raise SnapshotStateError(
                        "Target document_version does not match active head.",
                        code="DOCUMENT_TARGET_CONFLICT",
                    )

        now = datetime.now(timezone.utc)
        self._repository.upsert_operation_receipt(
            EditorOperationReceipt(
                client_request_id=client_request_id,
                action=action,
                fingerprint=fingerprint,
                expected_state_revision=expected_state_revision,
                expected_document_id=expected_document_id,
                expected_document_version=expected_document_version,
                expected_project_id=expected_project_id,
                expected_workspace_id=expected_workspace_id,
                status="registered",
                result_state_revision=current_rev,
                created_at=now,
                updated_at=now,
            )
        )
        return None

    def get_baseline(self) -> BaselineSnapshotResponse:
        active_session = self._repository.get_active_session()
        if active_session is None or active_session.baseline_snapshot_id is None:
            return BaselineSnapshotResponse(baseline_snapshot=None)
        baseline_snapshot = self._repository.get_snapshot(active_session.baseline_snapshot_id)
        return BaselineSnapshotResponse(baseline_snapshot=baseline_snapshot)

    def get_head_snapshot(self) -> DocumentSnapshot:
        active_session = self.require_active_session()
        if active_session.head_snapshot_id is None:
            raise EditSessionNotFoundError("Head snapshot not found.")
        snapshot = self._repository.get_snapshot(active_session.head_snapshot_id)
        if snapshot is None:
            raise EditSessionNotFoundError("Head snapshot not found.")
        return snapshot

    def get_timeline(self) -> TimelineManifest:
        snapshot = self.get_head_snapshot()
        timeline = self._load_timeline(snapshot)
        if timeline is None:
            raise EditSessionNotFoundError("Timeline manifest not found.")
        return timeline

    def get_current_checkpoint(self) -> CurrentCheckpointResponse:
        active_session = self._repository.get_active_session()
        if active_session is None:
            return CurrentCheckpointResponse(checkpoint=None)
        return CurrentCheckpointResponse(
            checkpoint=self._repository.get_latest_checkpoint(active_session.document_id),
        )

    def materialize_checkpoint(
        self,
        checkpoint_id: str,
        request: MaterializeCheckpointRequest,
    ) -> MaterializeCheckpointResponse:
        """在生命周期锁内互斥校验活动作业与编辑权限，将 checkpoint 物化为可编辑正式态。"""
        with self._runtime.lifecycle_lock:
            self._assert_editable()
            active_session = self.require_active_session()
            if active_session.active_job_id is not None:
                active_job = self._runtime.get_job(active_session.active_job_id)
                if active_job is not None and active_job.status not in {
                    "completed",
                    "failed",
                    "paused",
                    "cancelled_partial",
                }:
                    raise ActiveRenderJobConflictError(
                        "Cannot materialize checkpoint while a render job is active."
                    )
            checkpoint_service = CheckpointService(
                repository=self._repository,
                asset_store=self._asset_store,
                gateway=None,
            )
            return checkpoint_service.materialize_checkpoint(
                checkpoint_id=checkpoint_id,
                active_session=active_session,
                request=request,
            )

    def get_groups(self) -> GroupListResponse:
        snapshot = self.get_head_snapshot()
        return GroupListResponse(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            items=[group.model_copy(deep=True) for group in snapshot.groups],
        )

    def get_render_profiles(self) -> RenderProfileListResponse:
        snapshot = self.get_head_snapshot()
        return RenderProfileListResponse(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            items=[profile.model_copy(deep=True) for profile in snapshot.render_profiles],
        )

    def get_voice_bindings(self) -> VoiceBindingListResponse:
        snapshot = self.get_head_snapshot()
        return VoiceBindingListResponse(
            document_id=snapshot.document_id,
            document_version=snapshot.document_version,
            items=[binding.model_copy(deep=True) for binding in snapshot.voice_bindings],
        )

    def require_active_session(self) -> ActiveDocumentState:
        active_session = self._repository.get_active_session()
        if active_session is None:
            raise EditSessionNotFoundError("Active edit session not found.")
        return active_session

    def _get_available_composition_manifest_id(self, snapshot: DocumentSnapshot | None) -> str | None:
        if snapshot is None:
            return None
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

    def _load_timeline(self, snapshot: DocumentSnapshot | None) -> TimelineManifest | None:
        if snapshot is None or snapshot.timeline_manifest_id is None:
            return None
        return self._asset_store.load_timeline_manifest(snapshot.timeline_manifest_id)

    @staticmethod
    def _build_snapshot_source_text(snapshot: DocumentSnapshot) -> str:
        return "".join(segment.display_text for segment in snapshot.segments)
