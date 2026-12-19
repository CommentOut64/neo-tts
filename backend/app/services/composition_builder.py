from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import numpy as np

from backend.app.inference.editable_types import (
    BlockCompositionAssetPayload,
    BlockMarkerEntry,
    BoundaryAssetPayload,
    DocumentCompositionManifestPayload,
    EdgeCompositionEntry,
    PreviewPayload,
    SegmentCompositionEntry,
    SegmentRenderAssetPayload,
)
from backend.app.schemas.edit_session import EditableEdge


class CompositionBuilder:
    def __init__(self, *, sample_rate: int = 32000) -> None:
        self._sample_rate = sample_rate

    def compose_block(
        self,
        segments: list[SegmentRenderAssetPayload],
        boundaries: list[BoundaryAssetPayload],
        edges: list[EditableEdge],
        *,
        block_id: str | None = None,
        block_asset_id: str | None = None,
        trailing_edge: EditableEdge | None = None,
        has_leading_pause: bool = False,
        has_leading_boundary: bool = False,
    ) -> BlockCompositionAssetPayload:
        if not segments:
            raise ValueError("compose_block requires at least one segment asset.")

        logical_block_id = block_id or f"block-{uuid4().hex}"
        boundary_map = {(boundary.left_segment_id, boundary.right_segment_id): boundary for boundary in boundaries}
        edge_by_pair = {(edge.left_segment_id, edge.right_segment_id): edge for edge in edges}
        audio_parts: list[np.ndarray] = []
        segment_entries: list[SegmentCompositionEntry] = []
        edge_entries: list[EdgeCompositionEntry] = []
        marker_entries: list[BlockMarkerEntry] = [
            BlockMarkerEntry(marker_type="block_start", sample=0, related_id=logical_block_id)
        ]
        cursor = 0
        segment_count = len(segments)

        for index, segment in enumerate(segments):
            prev_edge = (
                edge_by_pair.get((segments[index - 1].segment_id, segment.segment_id))
                if index > 0
                else None
            )
            next_edge = (
                edge_by_pair.get((segment.segment_id, segments[index + 1].segment_id))
                if index < segment_count - 1
                else trailing_edge
            )

            next_is_paused = next_edge is not None and next_edge.pause_duration_seconds > 0
            next_boundary = (
                boundary_map.get((next_edge.left_segment_id, next_edge.right_segment_id))
                if (next_edge is not None and not next_is_paused)
                else None
            )
            has_next_boundary = next_boundary is not None and next_boundary.boundary_audio.size > 0

            keep_left_margin = (index == 0 and not has_leading_boundary) or (
                prev_edge is not None and prev_edge.pause_duration_seconds > 0
            )
            keep_right_margin = (index == segment_count - 1 and not has_next_boundary) or next_is_paused
            fade_in = (index == 0 and has_leading_pause) or (
                prev_edge is not None and prev_edge.pause_duration_seconds > 0
            )
            fade_out = next_is_paused

            owned_parts: list[np.ndarray] = []
            if keep_left_margin and segment.left_margin_audio.size > 0:
                owned_parts.append(segment.left_margin_audio)
            if segment.core_audio.size > 0:
                owned_parts.append(segment.core_audio)
            if keep_right_margin and segment.right_margin_audio.size > 0:
                owned_parts.append(segment.right_margin_audio)
            owned_audio = (
                np.concatenate(owned_parts).astype(np.float32, copy=False)
                if owned_parts
                else np.zeros(0, dtype=np.float32)
            )
            owned_audio = self._apply_edge_micro_fade(owned_audio, fade_in=fade_in, fade_out=fade_out)

            seg_start = cursor
            if owned_audio.size > 0:
                audio_parts.append(owned_audio)
                cursor += int(owned_audio.size)
            seg_end = cursor

            marker_entries.append(
                BlockMarkerEntry(marker_type="segment_start", sample=seg_start, related_id=segment.segment_id)
            )
            segment_entries.append(
                SegmentCompositionEntry(
                    segment_id=segment.segment_id,
                    audio_sample_span=(seg_start, seg_end),
                    render_asset_id=segment.render_asset_id,
                )
            )
            marker_entries.append(
                BlockMarkerEntry(marker_type="segment_end", sample=seg_end, related_id=segment.segment_id)
            )

            if next_edge is None:
                continue

            boundary_audio = next_boundary.boundary_audio if next_boundary is not None else None
            pause_audio = self._pause_audio(next_edge.pause_duration_seconds)

            boundary_start = cursor
            if boundary_audio is not None and boundary_audio.size > 0:
                audio_parts.append(boundary_audio.astype(np.float32, copy=False))
                cursor += int(boundary_audio.size)
            boundary_end = cursor

            pause_start = cursor
            if pause_audio.size > 0:
                audio_parts.append(pause_audio)
                cursor += int(pause_audio.size)
            pause_end = cursor

            edge_entries.append(
                EdgeCompositionEntry(
                    edge_id=next_edge.edge_id,
                    left_segment_id=next_edge.left_segment_id,
                    right_segment_id=next_edge.right_segment_id,
                    boundary_strategy=next_edge.boundary_strategy,
                    effective_boundary_strategy=next_edge.effective_boundary_strategy or next_edge.boundary_strategy,
                    pause_duration_seconds=next_edge.pause_duration_seconds,
                    boundary_sample_span=(boundary_start, boundary_end),
                    pause_sample_span=(pause_start, pause_end),
                )
            )
            if pause_end > pause_start:
                marker_entries.append(
                    BlockMarkerEntry(marker_type="edge_gap_start", sample=pause_start, related_id=next_edge.edge_id)
                )
                marker_entries.append(
                    BlockMarkerEntry(marker_type="edge_gap_end", sample=pause_end, related_id=next_edge.edge_id)
                )

        audio = np.concatenate(audio_parts) if audio_parts else np.zeros(0, dtype=np.float32)
        marker_entries.append(
            BlockMarkerEntry(marker_type="block_end", sample=int(audio.size), related_id=logical_block_id)
        )
        return BlockCompositionAssetPayload(
            block_id=logical_block_id,
            block_asset_id=block_asset_id
            or self._build_block_asset_id(
                block_id=logical_block_id,
                segments=segment_entries,
                edges=edge_entries,
                sample_rate=self._sample_rate,
            ),
            segment_ids=[segment.segment_id for segment in segments],
            sample_rate=self._sample_rate,
            audio=audio.astype(np.float32, copy=False),
            audio_sample_count=int(audio.size),
            segment_entries=segment_entries,
            edge_entries=edge_entries,
            marker_entries=marker_entries,
        )

    def compose_document(
        self,
        *,
        document_id: str,
        document_version: int,
        blocks: list[BlockCompositionAssetPayload],
    ) -> DocumentCompositionManifestPayload:
        block_spans: dict[str, tuple[int, int]] = {}
        segment_entries: list[SegmentCompositionEntry] = []
        audio_parts: list[np.ndarray] = []
        cursor = 0

        for block in blocks:
            block_start = cursor
            if block.audio.size > 0:
                audio_parts.append(block.audio.astype(np.float32, copy=False))
                cursor += int(block.audio.size)
            block_spans[block.block_asset_id] = (block_start, cursor)
            for entry in block.segment_entries:
                segment_entries.append(
                    SegmentCompositionEntry(
                        segment_id=entry.segment_id,
                        order_key=entry.order_key,
                        audio_sample_span=(
                            block_start + entry.audio_sample_span[0],
                            block_start + entry.audio_sample_span[1],
                        ),
                        render_asset_id=entry.render_asset_id,
                    )
                )

        audio = np.concatenate(audio_parts) if audio_parts else np.zeros(0, dtype=np.float32)
        return DocumentCompositionManifestPayload(
            composition_manifest_id=f"composition-{uuid4().hex}",
            document_id=document_id,
            document_version=document_version,
            sample_rate=self._sample_rate,
            audio_sample_count=int(audio.size),
            playable_sample_span=(0, int(audio.size)),
            block_ids=[block.block_asset_id for block in blocks],
            block_spans=block_spans,
            segment_entries=segment_entries,
            audio=audio.astype(np.float32, copy=False),
        )

    def build_preview(
        self,
        *,
        segment_asset: SegmentRenderAssetPayload | None = None,
        boundary_asset: BoundaryAssetPayload | None = None,
        block_asset: BlockCompositionAssetPayload | None = None,
    ) -> PreviewPayload:
        chosen = [segment_asset, boundary_asset, block_asset]
        if sum(item is not None for item in chosen) != 1:
            raise ValueError("Exactly one preview target must be provided.")

        if segment_asset is not None:
            return PreviewPayload(
                preview_asset_id=f"preview-segment-{segment_asset.render_asset_id}",
                preview_kind="segment",
                sample_rate=self._sample_rate,
                audio=self._full_segment_audio(segment_asset),
            )
        if boundary_asset is not None:
            return PreviewPayload(
                preview_asset_id=f"preview-edge-{boundary_asset.boundary_asset_id}",
                preview_kind="edge",
                sample_rate=self._sample_rate,
                audio=boundary_asset.boundary_audio.astype(np.float32, copy=False),
            )
        assert block_asset is not None
        return PreviewPayload(
            preview_asset_id=f"preview-block-{block_asset.block_asset_id}",
            preview_kind="block",
            sample_rate=self._sample_rate,
            audio=block_asset.audio.astype(np.float32, copy=False),
        )

    def _full_segment_audio(self, segment: SegmentRenderAssetPayload) -> np.ndarray:
        return np.concatenate([segment.left_margin_audio, segment.core_audio, segment.right_margin_audio]).astype(
            np.float32,
            copy=False,
        )

    def _apply_edge_micro_fade(
        self,
        audio: np.ndarray,
        *,
        fade_in: bool,
        fade_out: bool,
    ) -> np.ndarray:
        fade_samples = int(self._sample_rate * 0.005)
        if fade_samples < 2 or audio.size < 4 or (not fade_in and not fade_out):
            return audio
        n = min(fade_samples, int(audio.size) // 4)
        if n < 2:
            return audio
        faded = audio.astype(np.float32, copy=True)
        t = np.linspace(0.0, 1.0, n, endpoint=True, dtype=np.float32)
        ramp = 0.5 * (1.0 - np.cos(np.pi * t))
        if fade_in:
            faded[:n] *= ramp
        if fade_out:
            faded[-n:] *= ramp[::-1]
        return faded

    def _pause_audio(self, pause_duration_seconds: float) -> np.ndarray:
        if pause_duration_seconds <= 0:
            return np.zeros(0, dtype=np.float32)
        return np.zeros(int(self._sample_rate * pause_duration_seconds), dtype=np.float32)

    @staticmethod
    def _build_block_asset_id(
        *,
        block_id: str,
        segments: list[SegmentCompositionEntry],
        edges: list[EdgeCompositionEntry],
        sample_rate: int,
    ) -> str:
        payload = {
            "block_id": block_id,
            "sample_rate": sample_rate,
            "segments": [
                {
                    "segment_id": entry.segment_id,
                    "audio_sample_span": list(entry.audio_sample_span),
                    "render_asset_id": entry.render_asset_id,
                }
                for entry in segments
            ],
            "edges": [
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
                for entry in edges
            ],
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha1(encoded.encode("utf-8")).hexdigest()[:16]
        return f"{block_id}-{digest}"
