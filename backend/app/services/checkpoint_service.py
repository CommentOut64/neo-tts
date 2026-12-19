from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Callable, Iterable
from uuid import uuid4
import wave

import numpy as np

from backend.app.core.exceptions import EditSessionNotFoundError, SnapshotStateError
from backend.app.inference.audio_processing import build_wav_bytes, float_audio_chunk_to_pcm16_bytes
from backend.app.inference.editable_gateway import EditableInferenceGateway
from backend.app.inference.editable_types import BoundaryAssetPayload, ReferenceContext, SegmentRenderAssetPayload
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    CheckpointState,
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    MaterializeCheckpointRequest,
    MaterializeCheckpointResponse,
    RenderProfile,
    SegmentGroup,
    TimelineManifest,
    VoiceBinding,
)
from backend.app.services.block_planner import BlockPlanner
from backend.app.services.composition_builder import CompositionBuilder
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.render_config_resolver import RenderConfigResolver
from backend.app.services.timeline_manifest_service import TimelineManifestService


def validate_checkpoint_snapshots(
    *,
    active_session: ActiveDocumentState,
    checkpoint: CheckpointState,
    head_snapshot: DocumentSnapshot | None,
    working_snapshot: DocumentSnapshot | None,
    require_resumable: bool = False,
) -> list[EditableSegment]:
    """纯校验 checkpoint 与 head/working 快照及有序分区一致性，返回排序后的工作段列表。"""
    if checkpoint.document_id != active_session.document_id:
        raise SnapshotStateError(
            "Checkpoint does not belong to the active document.",
            code="CHECKPOINT_CONFLICT",
        )
    if require_resumable and checkpoint.status not in {"paused", "resumable"}:
        raise SnapshotStateError(
            f"Checkpoint '{checkpoint.checkpoint_id}' is not resumable (status={checkpoint.status}).",
            code="CHECKPOINT_CONFLICT",
        )
    if active_session.head_snapshot_id != checkpoint.head_snapshot_id:
        raise SnapshotStateError(
            "Checkpoint no longer matches the current document head.",
            code="CHECKPOINT_CONFLICT",
        )
    if working_snapshot is None:
        raise SnapshotStateError(
            f"Checkpoint working snapshot '{checkpoint.working_snapshot_id}' is missing.",
            code="CHECKPOINT_CORRUPT",
        )
    if (
        head_snapshot is None
        or head_snapshot.document_id != active_session.document_id
        or working_snapshot.document_id != active_session.document_id
        or head_snapshot.document_version != checkpoint.document_version
        or working_snapshot.document_version != checkpoint.document_version
        or head_snapshot.timeline_manifest_id != checkpoint.timeline_manifest_id
    ):
        raise SnapshotStateError(
            "Checkpoint snapshots do not match the current recovery state.",
            code="CHECKPOINT_CORRUPT",
        )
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
        raise SnapshotStateError(
            "Checkpoint segment partition is invalid.",
            code="CHECKPOINT_CORRUPT",
        )
    head_by_id = {segment.segment_id: segment for segment in head_snapshot.segments}
    for segment in ordered_segments[:cursor]:
        committed = head_by_id[segment.segment_id]
        if (
            segment.render_status != "ready"
            or not segment.render_asset_id
            or committed.render_asset_id != segment.render_asset_id
            or committed.render_version != segment.render_version
        ):
            raise SnapshotStateError(
                "Checkpoint completed segment is not committed.",
                code="CHECKPOINT_CORRUPT",
            )
    return ordered_segments


class CheckpointService:
    def __init__(
        self,
        *,
        repository: EditSessionRepository,
        asset_store: EditAssetStore,
        gateway: EditableInferenceGateway | None = None,
        block_planner: BlockPlanner | None = None,
        composition_builder: CompositionBuilder | None = None,
        timeline_manifest_service: TimelineManifestService | None = None,
        asset_pinner: Callable[[Iterable[str]], object] | None = None,
    ) -> None:
        self._repository = repository
        self._asset_store = asset_store
        self._gateway = gateway
        self._block_planner = block_planner or BlockPlanner()
        self._composition_builder = composition_builder or CompositionBuilder()
        self._timeline_manifest_service = timeline_manifest_service or TimelineManifestService()
        self._render_config_resolver = RenderConfigResolver()
        self._asset_pinner = asset_pinner

    def get_current_checkpoint(self, document_id: str) -> CheckpointState | None:
        return self._repository.get_latest_checkpoint(document_id)

    def clear_document_checkpoint(self, document_id: str) -> None:
        self._repository.delete_checkpoints_for_document(document_id)

    def materialize_checkpoint(
        self,
        *,
        checkpoint_id: str,
        active_session: ActiveDocumentState,
        request: MaterializeCheckpointRequest,
    ) -> MaterializeCheckpointResponse:
        """将当前文档的 checkpoint 完整工作快照原子提交为可编辑、剩余段 pending 的正式 head，并清除 checkpoint。"""
        if active_session.document_id != request.document_id:
            raise SnapshotStateError(
                "Target document_id does not match the active edit session.",
                code="DOCUMENT_TARGET_CONFLICT",
            )
        checkpoint = self._repository.get_latest_checkpoint(active_session.document_id)
        if checkpoint is None or checkpoint.checkpoint_id != checkpoint_id:
            raise EditSessionNotFoundError(f"Checkpoint '{checkpoint_id}' not found.")
        if checkpoint.status not in {"paused", "resumable", "cancelled_partial"}:
            raise SnapshotStateError(
                f"Checkpoint '{checkpoint_id}' cannot be materialized (status={checkpoint.status}).",
                code="CHECKPOINT_CONFLICT",
            )
        if checkpoint.document_version != request.base_document_version:
            raise SnapshotStateError(
                "Checkpoint base_document_version does not match current document version.",
                code="CHECKPOINT_CONFLICT",
            )
        if checkpoint.working_snapshot_id != request.working_snapshot_id:
            raise SnapshotStateError(
                "Checkpoint working_snapshot_id does not match current checkpoint.",
                code="CHECKPOINT_CONFLICT",
            )

        head_snapshot = (
            self._repository.get_snapshot(checkpoint.head_snapshot_id)
            if checkpoint.head_snapshot_id
            else None
        )
        working_snapshot = self._repository.get_snapshot(checkpoint.working_snapshot_id)
        ordered_working_segments = validate_checkpoint_snapshots(
            active_session=active_session,
            checkpoint=checkpoint,
            head_snapshot=head_snapshot,
            working_snapshot=working_snapshot,
            require_resumable=False,
        )
        assert head_snapshot is not None
        assert working_snapshot is not None

        completed_ids = list(checkpoint.completed_segment_ids)
        completed_set = set(completed_ids)
        remaining_set = set(checkpoint.remaining_segment_ids)

        # 校验已完成前缀资产存在且身份匹配
        for segment in ordered_working_segments[: len(completed_ids)]:
            assert segment.render_asset_id is not None
            try:
                asset = self._asset_store.load_segment_asset(segment.render_asset_id)
            except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error) as exc:
                raise SnapshotStateError(
                    "Checkpoint completed segment material is unavailable.",
                    code="CHECKPOINT_CORRUPT",
                ) from exc
            if (
                asset.render_asset_id != segment.render_asset_id
                or asset.segment_id != segment.segment_id
                or asset.render_version != segment.render_version
            ):
                raise SnapshotStateError(
                    "Checkpoint completed segment material does not match its identity.",
                    code="CHECKPOINT_CORRUPT",
                )

        # 校验前缀 timeline 资产（已完成前缀非空时）
        old_timeline: TimelineManifest | None = None
        if checkpoint.timeline_manifest_id:
            try:
                old_timeline = self._asset_store.load_timeline_manifest(checkpoint.timeline_manifest_id)
                if (
                    old_timeline.document_id != active_session.document_id
                    or old_timeline.document_version != checkpoint.document_version
                ):
                    raise SnapshotStateError(
                        "Checkpoint timeline does not match its document.",
                        code="CHECKPOINT_CORRUPT",
                    )
                for block in old_timeline.block_entries:
                    material = self._asset_store.load_block_asset(block.block_asset_id)
                    if (
                        material.block_asset_id != block.block_asset_id
                        or material.segment_ids != block.segment_ids
                        or material.sample_rate != old_timeline.sample_rate
                        or material.audio_sample_count != material.audio.size
                        or material.audio_sample_count != block.audio_sample_count
                    ):
                        raise SnapshotStateError(
                            "Checkpoint playback material does not match its timeline.",
                            code="CHECKPOINT_CORRUPT",
                        )
            except SnapshotStateError:
                raise
            except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error) as exc:
                raise SnapshotStateError(
                    "Checkpoint playback material is unavailable.",
                    code="CHECKPOINT_CORRUPT",
                ) from exc

        next_version = head_snapshot.document_version + 1
        head_by_id = {segment.segment_id: segment for segment in head_snapshot.segments}

        materialized_segments: list[EditableSegment] = []
        for segment in ordered_working_segments:
            if segment.segment_id in completed_set:
                committed = head_by_id[segment.segment_id]
                # 保留已完成前缀的 ready 状态与资产，同时完整保留工作快照的组/配置引用
                materialized_segments.append(
                    segment.model_copy(
                        deep=True,
                        update={
                            "render_status": "ready",
                            "render_asset_id": committed.render_asset_id,
                            "render_version": committed.render_version,
                            "effective_duration_samples": committed.effective_duration_samples,
                            "assembled_audio_span": committed.assembled_audio_span,
                        },
                    )
                )
            else:
                # 剩余段显式置 pending 并剥离未提交 staging 资产关联，不拍平继承配置
                materialized_segments.append(
                    segment.model_copy(
                        deep=True,
                        update={
                            "render_status": "pending",
                            "render_asset_id": None,
                            "effective_duration_samples": None,
                            "assembled_audio_span": None,
                        },
                    )
                )

        head_edges_by_pair = {
            (edge.left_segment_id, edge.right_segment_id): edge
            for edge in head_snapshot.edges
        }
        materialized_edges: list[EditableEdge] = []
        for edge in working_snapshot.edges:
            if edge.left_segment_id in completed_set and edge.right_segment_id in completed_set:
                committed_edge = head_edges_by_pair.get((edge.left_segment_id, edge.right_segment_id))
                if committed_edge is not None:
                    materialized_edges.append(
                        edge.model_copy(
                            deep=True,
                            update={
                                "edge_status": committed_edge.edge_status,
                                "boundary_asset_id": committed_edge.boundary_asset_id,
                                "effective_boundary_strategy": committed_edge.effective_boundary_strategy,
                                "pause_sample_count": committed_edge.pause_sample_count,
                                "boundary_sample_count": committed_edge.boundary_sample_count,
                            },
                        )
                    )
                    continue
            materialized_edges.append(
                edge.model_copy(
                    deep=True,
                    update={
                        "edge_status": "pending",
                        "boundary_asset_id": None,
                    },
                )
            )

        # 重标新版本的 partial timeline（已完成前缀非空时），前缀为空则 timeline=None
        new_timeline_manifest_id: str | None = None
        new_block_ids: list[str] = []
        playback_coverage: str = "none"
        if completed_ids and old_timeline is not None and len(old_timeline.segment_entries) > 0:
            segments_by_id = {seg.segment_id: seg for seg in materialized_segments}
            edges_by_id = {e.edge_id: e for e in materialized_edges}
            new_timeline = old_timeline.model_copy(
                deep=True,
                update={
                    "timeline_manifest_id": f"timeline-{uuid4().hex}",
                    "document_version": next_version,
                    "timeline_version": next_version,
                    "segment_entries": [
                        entry.model_copy(
                            update={
                                "render_status": segments_by_id[entry.segment_id].render_status,
                                "group_id": segments_by_id[entry.segment_id].group_id,
                                "render_profile_id": segments_by_id[entry.segment_id].render_profile_id,
                                "voice_binding_id": segments_by_id[entry.segment_id].voice_binding_id,
                            }
                        )
                        if entry.segment_id in segments_by_id
                        else entry
                        for entry in old_timeline.segment_entries
                    ],
                    "edge_entries": [
                        entry.model_copy(
                            update={
                                "edge_status": edges_by_id[entry.edge_id].edge_status,
                                "pause_duration_seconds": edges_by_id[entry.edge_id].pause_duration_seconds,
                                "boundary_strategy": edges_by_id[entry.edge_id].boundary_strategy,
                                "effective_boundary_strategy": edges_by_id[entry.edge_id].effective_boundary_strategy,
                            }
                        )
                        if entry.edge_id in edges_by_id
                        else entry
                        for entry in old_timeline.edge_entries
                    ],
                },
            )
            self._asset_store.write_formal_json_atomic(
                f"timelines/{new_timeline.timeline_manifest_id}/manifest.json",
                new_timeline.model_dump(mode="json"),
            )
            new_timeline_manifest_id = new_timeline.timeline_manifest_id
            new_block_ids = [entry.block_asset_id for entry in new_timeline.block_entries]
            playback_coverage = "partial"

        new_head = working_snapshot.model_copy(
            deep=True,
            update={
                "snapshot_id": f"head-{uuid4().hex}",
                "snapshot_kind": "head",
                "document_version": next_version,
                "segments": materialized_segments,
                "edges": materialized_edges,
                "block_ids": new_block_ids,
                "timeline_manifest_id": new_timeline_manifest_id,
                "playback_map_version": next_version,
                "composition_manifest_id": None,
            },
        )

        now = datetime.now(timezone.utc)
        with self._repository.transaction():
            self._repository.save_snapshot(new_head)
            existing_history = self._repository.list_history_entries(active_session.document_id)
            history_cursor = active_session.history_cursor
            if not existing_history and history_cursor is None:
                history_cursor, _ = self._repository.push_history_entry(
                    active_session.document_id,
                    head_snapshot.snapshot_id,
                    "暂停前状态",
                    current_cursor=None,
                )
            next_cursor, history_summary = self._repository.push_history_entry(
                active_session.document_id,
                new_head.snapshot_id,
                "放弃续跑并继续编辑",
                current_cursor=history_cursor,
            )
            updated_session = active_session.model_copy(
                update={
                    "session_status": "ready",
                    "baseline_snapshot_id": active_session.baseline_snapshot_id or head_snapshot.snapshot_id,
                    "head_snapshot_id": new_head.snapshot_id,
                    "active_job_id": None,
                    "history_cursor": next_cursor,
                    "updated_at": now,
                }
            )
            self._repository.upsert_active_session(updated_session)
            self._repository.delete_checkpoints_for_document(active_session.document_id)

        return MaterializeCheckpointResponse(
            document_id=new_head.document_id,
            document_version=new_head.document_version,
            head_snapshot_id=new_head.snapshot_id,
            timeline_manifest_id=new_timeline_manifest_id,
            playback_coverage=playback_coverage,  # type: ignore[arg-type]
            ready_segment_count=len(completed_ids),
            pending_segment_count=len(remaining_set),
            history=history_summary,
        )

    def save_partial_head(
        self,
        *,
        document_id: str,
        job_id: str,
        active_session: ActiveDocumentState,
        full_snapshot: DocumentSnapshot,
        resolve_boundary_context: Callable[[EditableEdge], ReferenceContext],
        segment_assets: dict[str, SegmentRenderAssetPayload],
        boundary_assets: dict[str, BoundaryAssetPayload],
        status: str,
    ) -> tuple[CheckpointState, DocumentSnapshot]:
        asset_ids = {
            segment.render_asset_id
            for segment in full_snapshot.segments
            if segment.render_asset_id
        }
        asset_ids.update(full_snapshot.block_ids)
        asset_ids.update(
            getattr(asset, "boundary_asset_id", "")
            for asset in boundary_assets.values()
            if getattr(asset, "boundary_asset_id", None)
        )
        asset_ids.update(
            getattr(asset, "render_asset_id", "")
            for asset in segment_assets.values()
            if getattr(asset, "render_asset_id", None)
        )
        pin_context = self._asset_pinner(asset_ids) if self._asset_pinner else nullcontext()
        with pin_context:
            return self._save_partial_head_impl(
                document_id=document_id,
                job_id=job_id,
                active_session=active_session,
                full_snapshot=full_snapshot,
                resolve_boundary_context=resolve_boundary_context,
                segment_assets=segment_assets,
                boundary_assets=boundary_assets,
                status=status,
            )

    def _save_partial_head_impl(
        self,
        *,
        document_id: str,
        job_id: str,
        active_session: ActiveDocumentState,
        full_snapshot: DocumentSnapshot,
        resolve_boundary_context: Callable[[EditableEdge], ReferenceContext],
        segment_assets: dict[str, SegmentRenderAssetPayload],
        boundary_assets: dict[str, BoundaryAssetPayload],
        status: str,
    ) -> tuple[CheckpointState, DocumentSnapshot]:
        completed_segments = self._collect_completed_prefix(full_snapshot.segments)
        completed_segment_ids = [segment.segment_id for segment in completed_segments]
        remaining_segment_ids = [
            segment.segment_id for segment in sorted(full_snapshot.segments, key=lambda item: item.order_key)
            if segment.segment_id not in set(completed_segment_ids)
        ]
        partial_edges = [
            edge.model_copy(deep=True)
            for edge in full_snapshot.edges
            if edge.left_segment_id in set(completed_segment_ids) and edge.right_segment_id in set(completed_segment_ids)
        ]

        partial_boundaries = self._ensure_partial_boundaries(
            full_snapshot=full_snapshot,
            edges=partial_edges,
            resolve_boundary_context=resolve_boundary_context,
            segment_assets=segment_assets,
            boundary_assets=boundary_assets,
        )
        blocks = self._block_planner.build_blocks(completed_segments, edges=partial_edges)
        edge_by_pair = {
            (edge.left_segment_id, edge.right_segment_id): edge
            for edge in partial_edges
        }
        prev_trailing_pause = False
        prev_trailing_has_boundary = False
        block_assets = []
        for index, block in enumerate(blocks, start=1):
            block_segments = [segment_assets[segment_id] for segment_id in block.segment_ids]
            block_edges = [
                edge
                for edge in partial_edges
                if edge.left_segment_id in block.segment_ids and edge.right_segment_id in block.segment_ids
            ]
            trailing_edge = (
                edge_by_pair.get((block.segment_ids[-1], blocks[index].segment_ids[0]))
                if index < len(blocks)
                else None
            )
            has_leading_pause = prev_trailing_pause
            has_leading_boundary = prev_trailing_has_boundary
            prev_trailing_pause = bool(trailing_edge is not None and trailing_edge.pause_duration_seconds > 0)
            expected_edges = block_edges + ([trailing_edge] if trailing_edge is not None else [])
            block_boundaries = [
                partial_boundaries[edge.edge_id]
                for edge in expected_edges
                if edge.edge_id in partial_boundaries
            ]
            trailing_boundary = (
                partial_boundaries.get(trailing_edge.edge_id)
                if (trailing_edge is not None and trailing_edge.pause_duration_seconds <= 0)
                else None
            )
            prev_trailing_has_boundary = bool(
                trailing_boundary is not None and trailing_boundary.boundary_sample_count > 0
            )
            block_asset = self._composition_builder.compose_block(
                segments=block_segments,
                boundaries=block_boundaries,
                edges=block_edges,
                block_id=block.block_id,
                trailing_edge=trailing_edge,
                has_leading_pause=has_leading_pause,
                has_leading_boundary=has_leading_boundary,
            )
            self._write_block_asset(block_asset)
            block_assets.append(block_asset)

        next_document_version = self._resolve_next_document_version(
            active_session=active_session,
            snapshot=full_snapshot,
        )
        partial_snapshot = self._build_partial_snapshot(
            document_id=document_id,
            document_version=next_document_version,
            segments=completed_segments,
            edges=partial_edges,
            groups=full_snapshot.groups,
            render_profiles=full_snapshot.render_profiles,
            voice_bindings=full_snapshot.voice_bindings,
            default_render_profile_id=full_snapshot.default_render_profile_id,
            default_voice_binding_id=full_snapshot.default_voice_binding_id,
        )
        timeline_manifest, _ = self._timeline_manifest_service.build(
            snapshot=partial_snapshot,
            blocks=block_assets,
            sample_rate=self._composition_builder._sample_rate,  # noqa: SLF001
        )
        self._asset_store.write_formal_json_atomic(
            f"timelines/{timeline_manifest.timeline_manifest_id}/manifest.json",
            timeline_manifest.model_dump(mode="json"),
        )
        partial_snapshot = partial_snapshot.model_copy(
            deep=True,
            update={
                "block_ids": [entry.block_asset_id for entry in timeline_manifest.block_entries],
                "timeline_manifest_id": timeline_manifest.timeline_manifest_id,
            },
        )

        working_snapshot = full_snapshot.model_copy(
            deep=True,
            update={
                "snapshot_id": f"checkpoint-working-{uuid4().hex}",
                "snapshot_kind": "staging",
                "document_version": next_document_version,
            },
        )
        self._repository.save_snapshot(partial_snapshot)
        self._repository.save_snapshot(working_snapshot)

        checkpoint = CheckpointState(
            checkpoint_id=f"checkpoint-{uuid4().hex}",
            document_id=document_id,
            job_id=job_id,
            document_version=partial_snapshot.document_version,
            head_snapshot_id=partial_snapshot.snapshot_id,
            timeline_manifest_id=timeline_manifest.timeline_manifest_id,
            working_snapshot_id=working_snapshot.snapshot_id,
            next_segment_cursor=len(completed_segment_ids),
            completed_segment_ids=completed_segment_ids,
            remaining_segment_ids=remaining_segment_ids,
            status=status,
            resume_token=(f"resume-{uuid4().hex}" if status == "paused" else None),
            updated_at=datetime.now(timezone.utc),
        )
        self._repository.save_checkpoint(checkpoint)
        return checkpoint, partial_snapshot

    @staticmethod
    def _collect_completed_prefix(segments: list[EditableSegment]) -> list[EditableSegment]:
        prefix: list[EditableSegment] = []
        for segment in sorted(segments, key=lambda item: item.order_key):
            if segment.render_asset_id is None or segment.render_status != "ready":
                break
            prefix.append(segment.model_copy(deep=True))
        return prefix

    def _ensure_partial_boundaries(
        self,
        *,
        full_snapshot: DocumentSnapshot,
        edges: list[EditableEdge],
        resolve_boundary_context: Callable[[EditableEdge], ReferenceContext],
        segment_assets: dict[str, SegmentRenderAssetPayload],
        boundary_assets: dict[str, BoundaryAssetPayload],
    ) -> dict[str, BoundaryAssetPayload]:
        snapshot = full_snapshot.model_copy(deep=True)
        ensured: dict[str, BoundaryAssetPayload] = {}
        for edge in edges:
            existing = boundary_assets.get(edge.edge_id)
            if existing is not None:
                ensured[edge.edge_id] = existing
                continue
            resolved_edge = self._render_config_resolver.resolve_edge(snapshot=snapshot, edge_id=edge.edge_id)
            boundary_asset = self._gateway.render_boundary_asset(
                segment_assets[edge.left_segment_id],
                segment_assets[edge.right_segment_id],
                edge.model_copy(update={"boundary_strategy": resolved_edge.effective_boundary_strategy}),
                resolve_boundary_context(edge),
            )
            updated_edge = edge.model_copy(
                update={
                    "effective_boundary_strategy": resolved_edge.effective_boundary_strategy,
                    "boundary_sample_count": boundary_asset.boundary_sample_count,
                    "pause_sample_count": int(self._composition_builder._sample_rate * edge.pause_duration_seconds),  # noqa: SLF001
                },
            )
            edge.effective_boundary_strategy = updated_edge.effective_boundary_strategy
            edge.boundary_sample_count = updated_edge.boundary_sample_count
            edge.pause_sample_count = updated_edge.pause_sample_count
            ensured[edge.edge_id] = boundary_asset
            self._write_boundary_asset(boundary_asset)
        return ensured

    @staticmethod
    def _resolve_next_document_version(*, active_session: ActiveDocumentState, snapshot: DocumentSnapshot) -> int:
        current_version = 0
        if active_session.head_snapshot_id is not None:
            current_version = snapshot.document_version - 1
        return max(snapshot.document_version, current_version + 1)

    def _build_partial_snapshot(
        self,
        *,
        document_id: str,
        document_version: int,
        segments: list[EditableSegment],
        edges: list[EditableEdge],
        groups: list[SegmentGroup],
        render_profiles: list[RenderProfile],
        voice_bindings: list[VoiceBinding],
        default_render_profile_id: str | None,
        default_voice_binding_id: str | None,
    ) -> DocumentSnapshot:
        return DocumentSnapshot(
            snapshot_id=f"head-{uuid4().hex}",
            document_id=document_id,
            snapshot_kind="head",
            document_version=document_version,
            segment_ids=[segment.segment_id for segment in segments],
            edge_ids=[edge.edge_id for edge in edges],
            block_ids=[],
            groups=[group.model_copy(deep=True) for group in groups],
            render_profiles=[profile.model_copy(deep=True) for profile in render_profiles],
            voice_bindings=[binding.model_copy(deep=True) for binding in voice_bindings],
            default_render_profile_id=default_render_profile_id,
            default_voice_binding_id=default_voice_binding_id,
            timeline_manifest_id=None,
            segments=[segment.model_copy(deep=True) for segment in segments],
            edges=[edge.model_copy(deep=True) for edge in edges],
        )

    def _write_boundary_asset(self, asset: BoundaryAssetPayload) -> None:
        wav_bytes = build_wav_bytes(
            self._composition_builder._sample_rate,  # noqa: SLF001
            float_audio_chunk_to_pcm16_bytes(asset.boundary_audio.astype(np.float32, copy=False)),
        )
        self._asset_store.write_formal_bytes_atomic(f"boundaries/{asset.boundary_asset_id}/audio.wav", wav_bytes)
        self._asset_store.write_formal_json_atomic(
            f"boundaries/{asset.boundary_asset_id}/metadata.json",
            {
                "boundary_asset_id": asset.boundary_asset_id,
                "left_segment_id": asset.left_segment_id,
                "left_render_version": asset.left_render_version,
                "right_segment_id": asset.right_segment_id,
                "right_render_version": asset.right_render_version,
                "edge_version": asset.edge_version,
                "boundary_strategy": asset.boundary_strategy,
                "boundary_sample_count": asset.boundary_sample_count,
                "trace": asset.trace,
            },
        )

    def _write_block_asset(self, asset) -> None:
        wav_bytes = build_wav_bytes(
            asset.sample_rate,
            float_audio_chunk_to_pcm16_bytes(asset.audio.astype(np.float32, copy=False)),
        )
        self._asset_store.write_formal_bytes_atomic(f"blocks/{asset.block_asset_id}/audio.wav", wav_bytes)
        self._asset_store.write_formal_json_atomic(
            f"blocks/{asset.block_asset_id}/metadata.json",
            {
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
            },
        )
