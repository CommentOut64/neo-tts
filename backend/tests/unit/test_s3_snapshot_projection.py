from copy import deepcopy

from backend.app.schemas.edit_session import DocumentSnapshot, EditableEdge, EditableSegment, SegmentGroup, VoiceBinding
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore


def snapshot():
    return DocumentSnapshot(
        snapshot_id="head", document_id="doc", snapshot_kind="head", document_version=7,
        playback_map_version=3, default_voice_binding_id="default",
        voice_bindings=[VoiceBinding(voice_binding_id="default", scope="session", voice_id="voice", model_key="model",
                                    model_id="model", model_revision="r1", preset_id="preset", preset_revision="pr1")],
        groups=[SegmentGroup(group_id="g", segment_ids=["one", "two"])],
        segments=[
            EditableSegment(segment_id="one", document_id="doc", order_key=10, next_segment_id="two", group_id="g",
                            stem="第一句", text_language="auto", terminal_raw="！", terminal_closer_suffix="”", terminal_source="original",
                            detected_language="zh", inference_exclusion_reason="none", render_version=3, render_asset_id="a1",
                            effective_duration_samples=1200, assembled_audio_span=(0, 1200), risk_flags=["review"],
                            inference_override={"speed": 1.2}, segment_revision=4),
            EditableSegment(segment_id="two", document_id="doc", order_key=30, previous_segment_id="one", group_id="g",
                            stem="English", text_language="en", detected_language="en", inference_exclusion_reason="other_language_segment",
                            render_version=2, render_asset_id="a2", effective_duration_samples=800, assembled_audio_span=(1500, 2300)),
        ],
        edges=[EditableEdge(edge_id="edge", document_id="doc", left_segment_id="one", right_segment_id="two",
                            boundary_strategy_locked=True, pause_sample_count=300, boundary_sample_count=100, edge_version=2)],
    )


def test_snapshot_projection_preserves_all_segment_edge_and_snapshot_fields_through_neo(tmp_path):
    original = snapshot()
    projected = ProjectSessionService._snapshot_to_payload(original)
    store = ProjectStore(tmp_path / "roundtrip.neo")
    store.save({"project": {"project_id": "doc", "head_snapshot_id": "head"}, "snapshots": [projected],
                "assets": projected.pop("_assets"), "asset_refs": projected.pop("_asset_refs")})
    restored = ProjectSessionService._to_document_snapshot(store.load_metadata()["snapshots"][0], "doc")
    assert restored.model_dump(mode="json") == original.model_dump(mode="json")
    assert [s.voice_binding_id for s in restored.segments] == [None, None]


def test_old_projection_without_new_metadata_still_loads_with_original_defaults():
    projected = deepcopy(ProjectSessionService._snapshot_to_payload(snapshot()))
    for segment in projected["segments"]:
        for key in ("order_key", "previous_segment_id", "next_segment_id", "segment_kind", "detected_language", "inference_exclusion_reason"):
            segment["text"].pop(key)
        for key in ("effective_duration_samples", "assembled_audio_span"):
            segment["status"].pop(key)
    projected["config"].pop("playback_map_version")
    projected.pop("created_at")
    restored = ProjectSessionService._to_document_snapshot(projected, "doc")
    assert [s.order_key for s in restored.segments] == [0, 1]
    assert restored.segments[0].detected_language == "unknown"
    assert restored.segments[0].inference_exclusion_reason == "language_unresolved"
    assert restored.segments[0].effective_duration_samples is None
    assert restored.segments[0].assembled_audio_span is None
    assert restored.segments[0].previous_segment_id is None
    assert restored.segments[0].next_segment_id is None
    assert restored.segments[0].terminal_raw == "！"
    assert restored.segments[0].voice_binding_id is None
