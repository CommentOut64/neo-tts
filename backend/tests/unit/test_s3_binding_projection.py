import pytest

from backend.app.schemas.edit_session import DocumentSnapshot, EditableSegment, SegmentGroup, VoiceBinding
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import NeoStorageError, NeoWriteBusyError, _raise_sqlite_error
from backend.app.services.render_config_resolver import RenderConfigResolver


def test_inherited_binding_projection_matches_render_resolution():
    bindings = [VoiceBinding(voice_binding_id=key, scope="session", voice_id=key, model_key=key,
                             model_id=key, model_revision="a" * 64 + ":" + "b" * 64,
                             preset_id=f"{key}:default", preset_revision="pr1") for key in ("default", "group", "segment")]
    snapshot = DocumentSnapshot(
        snapshot_id="head", document_id="p", snapshot_kind="head", document_version=1,
        default_voice_binding_id="default", voice_bindings=bindings,
        groups=[SegmentGroup(group_id="g", document_id="p", voice_binding_id="group")],
        segments=[EditableSegment(segment_id=str(i), document_id="p", order_key=i, stem="正文", text_language="zh",
                                  group_id="g" if i else None, voice_binding_id="segment" if i == 2 else None)
                  for i in range(3)],
    )
    converted = ProjectSessionService._snapshot_to_payload(snapshot)
    resolver = RenderConfigResolver()
    assert [seg["binding"]["model_id"] for seg in converted["segments"]] == ["default", "group", "segment"]
    for segment, projected in zip(snapshot.segments, converted["segments"]):
        assert resolver._resolve_voice_binding(snapshot=snapshot, segment=segment).model_id == projected["binding"]["model_id"]
    assert snapshot.segments[0].voice_binding_id is None
    assert snapshot.segments[1].voice_binding_id is None
    assert converted["config"]["default_voice_binding_id"] == "default"
    restored = ProjectSessionService._to_document_snapshot(converted, "p")
    assert [s.voice_binding_id for s in restored.segments] == [None, None, "segment"]


@pytest.mark.parametrize("code,expected", [(5, NeoWriteBusyError), (6 | 256, NeoWriteBusyError), (10, NeoStorageError)])
def test_sqlite_extended_errors_use_stable_classification(code, expected):
    import sqlite3

    error = sqlite3.OperationalError("private host path")
    error.sqlite_errorcode = code
    with pytest.raises(expected):
        _raise_sqlite_error(error)
