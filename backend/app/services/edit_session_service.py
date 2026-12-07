from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from backend.app.core.exceptions import EditSessionNotFoundError, ProjectReadOnlyError
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    BaselineSnapshotResponse,
    ConfigurationCommitResponse,
    CurrentCheckpointResponse,
    DocumentSnapshot,
    EditSessionSnapshotResponse,
    EditableEdgeResponse,
    EditableSegmentResponse,
    GroupListResponse,
    InitializeEditSessionRequest,
    RenderProfileListResponse,
    RenderJobResponse,
    TimelineManifest,
    VoiceBindingListResponse,
)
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
        inline_entities = should_inline_segment_summary(total_segment_count)
        segments = (
            [EditableSegmentResponse.model_validate(segment.model_dump()) for segment in current_snapshot.segments]
            if current_snapshot is not None and inline_entities
            else []
        )
        edges = (
            [EditableEdgeResponse.model_validate(edge.model_dump()) for edge in current_snapshot.edges]
            if current_snapshot is not None and inline_entities
            else []
        )
        snapshot_resolver = self._preset_snapshot_resolver or self._default_preset_snapshot_resolver
        preset_resolution_map = (
            {
                binding.voice_binding_id: classify_preset_resolution(
                    model_id=binding.model_id or binding.model_key,
                    model_revision=binding.model_revision,
                    preset_id=binding.preset_id,
                    preset_revision=binding.preset_revision,
                    model_catalog=self._model_catalog,
                    preset_snapshot_resolver=snapshot_resolver,
                )
                for binding in current_snapshot.voice_bindings
            }
            if current_snapshot is not None
            else {}
        )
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
            history=self._repository.get_history_summary(
                active_session.document_id,
                active_session.history_cursor,
            ),
            preset_resolution_map=preset_resolution_map,
            segments=segments,
            edges=edges,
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

    def delete_session(self) -> None:
        active_session = self._repository.get_active_session()
        active_job_id = active_session.active_job_id if active_session is not None else None
        if active_job_id is not None:
            self._runtime.request_cancel(active_job_id)
            self._runtime.wait_for_job_terminal(active_job_id)
        self._repository.clear()
        self._asset_store.clear_all()
        self._runtime.reset()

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
