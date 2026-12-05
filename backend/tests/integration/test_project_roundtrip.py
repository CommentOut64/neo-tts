from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
import wave

from backend.app.inference.editable_types import build_boundary_asset_id
from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.schemas.edit_session import (
    ActiveDocumentState,
    CheckpointState,
    DocumentSnapshot,
    EditableEdge,
    EditableSegment,
    ReferenceBindingOverride,
    RenderProfile,
    VoiceBinding,
)
from backend.app.services.edit_asset_store import EditAssetStore
from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import ProjectStore, sha256_bytes
from backend.app.services.session_reference_asset_service import SessionReferenceAssetService
from backend.tests.unit.test_project_store import payload


def _make_pcm16_wav(sample_rate: int = 24000, channels: int = 1, frames: int = 2400) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(b"\x01\x00" * frames * channels)
    return buf.getvalue()


def test_project_roundtrip_across_workspace(tmp_path):
    source = ProjectSessionService(user_data_root=tmp_path / "source")
    source_root = source.create_workspace(project_id="project-1", workspace_id="workspace-1")
    assert source.save(payload("project-1")) == 1

    target = ProjectSessionService(user_data_root=tmp_path / "target")
    restored = target.open_project(source_root / "project-1.neo")

    assert restored["project"]["project_id"] == "project-1"
    assert restored["project"]["save_revision"] == 1
    assert restored["project"]["workspace_id"] == target.workspace_id
    assert restored["snapshots"][0]["segments"][0]["segment_id"] == "seg1"
    assert (target.workspace_path / "workspace.json").is_file()
    assert target.target_path == (source_root / "project-1.neo").resolve()


def test_roundtrip_preserves_timeline_block_ids_baseline_checkpoint_binding_reference(tmp_path):
    src_store = EditAssetStore(
        project_root=tmp_path / "src",
        assets_dir=tmp_path / "src" / "assets",
        export_root=tmp_path / "src" / "exports",
        staging_ttl_seconds=60,
    )
    src_repo = EditSessionRepository(
        project_root=tmp_path / "src",
        db_file=tmp_path / "src" / "edit.db",
    )
    src_repo.initialize_schema()

    wav_bytes = _make_pcm16_wav()
    for asset_dir in (
        src_store.segment_asset_path("seg-audio-1"),
        src_store.segment_asset_path("seg-audio-2"),
        src_store.block_asset_path("block-1"),
    ):
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "audio.wav").write_bytes(wav_bytes)

    boundary_id = build_boundary_asset_id(
        left_segment_id="seg1",
        left_render_version=1,
        right_segment_id="seg2",
        right_render_version=1,
        edge_version=1,
        boundary_strategy="crossfade_only",
    )
    boundary_dir = src_store.boundary_asset_path(boundary_id)
    boundary_dir.mkdir(parents=True, exist_ok=True)
    (boundary_dir / "audio.wav").write_bytes(wav_bytes)

    tl_dir = src_store.timeline_manifest_path("tl-1")
    tl_dir.mkdir(parents=True, exist_ok=True)
    (tl_dir / "manifest.json").write_text(
        json.dumps({"timeline_manifest_id": "tl-1", "block_entries": [{"block_asset_id": "block-1"}]}),
        encoding="utf-8",
    )

    ref_service = SessionReferenceAssetService(assets_root=src_store.assets_root)
    ref_asset = ref_service.create_asset(
        session_id="p1",
        filename="ref.wav",
        payload=wav_bytes,
        binding_key="v1:m1",
        reference_text="测试参考",
        reference_language="zh",
    )

    binding = VoiceBinding(
        voice_binding_id="vb-1",
        scope="session",
        voice_id="v1",
        model_key="m1",
        model_id="m1",
        model_revision="mr1",
        preset_id="preset-1",
        preset_revision="pr1",
    )
    profile = RenderProfile(
        render_profile_id="rp-1",
        scope="session",
        name="default",
        reference_overrides_by_binding={
            "v1:m1": ReferenceBindingOverride(
                session_reference_asset_id=ref_asset.reference_asset_id,
                reference_identity=f"p1:{ref_asset.reference_asset_id}",
                reference_audio_fingerprint=ref_asset.audio_fingerprint,
                reference_audio_path=ref_asset.audio_path,
                reference_text="测试参考",
                reference_text_fingerprint=ref_asset.reference_text_fingerprint,
                reference_language="zh",
            )
        },
    )
    baseline = DocumentSnapshot(
        snapshot_id="baseline-1",
        document_id="p1",
        snapshot_kind="baseline",
        document_version=1,
        render_profiles=[profile],
        voice_bindings=[binding],
        default_render_profile_id="rp-1",
        default_voice_binding_id="vb-1",
        segments=[
            EditableSegment(
                segment_id="seg1",
                document_id="p1",
                order_key=0,
                stem="基线句",
                text_language="zh",
                voice_binding_id="vb-1",
                render_profile_id="rp-1",
            )
        ],
    )
    head = DocumentSnapshot(
        snapshot_id="head-2",
        document_id="p1",
        snapshot_kind="head",
        document_version=2,
        block_ids=["block-1"],
        composition_manifest_id="comp-1",
        timeline_manifest_id="tl-1",
        render_profiles=[profile],
        voice_bindings=[binding],
        default_render_profile_id="rp-1",
        default_voice_binding_id="vb-1",
        segments=[
            EditableSegment(
                segment_id="seg1",
                document_id="p1",
                order_key=0,
                stem="第一句",
                text_language="zh",
                render_version=1,
                render_asset_id="seg-audio-1",
                voice_binding_id="vb-1",
                render_profile_id="rp-1",
            ),
            EditableSegment(
                segment_id="seg2",
                document_id="p1",
                order_key=1,
                stem="第二句",
                text_language="zh",
                render_version=1,
                render_asset_id="seg-audio-2",
                voice_binding_id="vb-1",
                render_profile_id="rp-1",
            ),
        ],
        edges=[
            EditableEdge(
                edge_id="edge-1",
                document_id="p1",
                left_segment_id="seg1",
                right_segment_id="seg2",
                boundary_strategy="latent_overlap_then_equal_power_crossfade",
                effective_boundary_strategy="crossfade_only",
                edge_version=1,
            )
        ],
    )
    checkpoint = CheckpointState(
        checkpoint_id="cp-1",
        job_id="job-1",
        document_id="p1",
        document_version=2,
        head_snapshot_id="head-2",
        working_snapshot_id="head-2",
        timeline_manifest_id="tl-1",
        next_segment_cursor=1,
        completed_segment_ids=["seg1"],
        remaining_segment_ids=["seg2"],
        status="paused",
        resume_token="resume-token-1",
    )
    src_repo.save_snapshot(baseline)
    src_repo.save_snapshot(head)
    src_repo.save_checkpoint(checkpoint)
    src_repo.upsert_active_session(
        ActiveDocumentState(
            document_id="p1",
            session_status="ready",
            baseline_snapshot_id="baseline-1",
            head_snapshot_id="head-2",
        )
    )

    source = ProjectSessionService(
        user_data_root=tmp_path / "src",
        asset_store=src_store,
        edit_session_repository=src_repo,
    )
    neo_path = tmp_path / "out" / "roundtrip.neo"
    client_capture = payload("p1")
    client_capture["assets"] = [
        {"asset_id": "tl-1", "kind": "timeline", "role": "timeline", "ready": 0}
    ]
    client_capture["asset_refs"] = []
    assert source.save(client_capture, target=neo_path) == 1

    dst_store = EditAssetStore(
        project_root=tmp_path / "dst",
        assets_dir=tmp_path / "dst" / "assets",
        export_root=tmp_path / "dst" / "exports",
        staging_ttl_seconds=60,
    )
    dst_repo = EditSessionRepository(
        project_root=tmp_path / "dst",
        db_file=tmp_path / "dst" / "edit.db",
    )
    dst_repo.initialize_schema()
    target = ProjectSessionService(
        user_data_root=tmp_path / "dst",
        asset_store=dst_store,
        edit_session_repository=dst_repo,
    )
    target.open_project(neo_path)

    active = dst_repo.get_active_session()
    assert active is not None
    assert active.head_snapshot_id == "head-2"
    assert active.baseline_snapshot_id == "baseline-1"
    restored_head = dst_repo.get_snapshot("head-2")
    assert restored_head is not None
    assert restored_head.block_ids == ["block-1"]
    assert restored_head.composition_manifest_id == "comp-1"
    assert restored_head.timeline_manifest_id == "tl-1"

    restored_cp = dst_repo.get_latest_checkpoint("p1")
    assert restored_cp is not None
    assert restored_cp.checkpoint_id == "cp-1"
    assert restored_cp.next_segment_cursor == 1
    assert restored_cp.completed_segment_ids == ["seg1"]
    assert restored_cp.remaining_segment_ids == ["seg2"]
    assert restored_cp.status == "paused"
    assert restored_cp.resume_token == "resume-token-1"

    # Simulate periodic maintenance GC (300s loop): restored block & boundary audio must survive.
    graph = dst_repo.collect_referenced_asset_ids()
    assert "block-1" in graph.block_ids
    assert boundary_id in graph.boundary_asset_ids
    referenced = {
        *(f"segments/{aid}" for aid in graph.segment_asset_ids),
        *(f"boundaries/{aid}" for aid in graph.boundary_asset_ids),
        *(f"blocks/{aid}" for aid in graph.block_ids),
        *(f"compositions/{aid}" for aid in graph.composition_manifest_ids),
        *(f"timelines/{aid}" for aid in graph.timeline_manifest_ids),
    }
    target.collect_unreferenced_formal_assets(referenced, asset_store=dst_store)
    assert (dst_store.block_asset_path("block-1") / "audio.wav").is_file()
    assert (dst_store.boundary_asset_path(boundary_id) / "audio.wav").is_file()


def test_incremental_save_skips_unchanged_blobs(tmp_path, monkeypatch):
    store = EditAssetStore(
        project_root=tmp_path,
        assets_dir=tmp_path / "assets",
        export_root=tmp_path / "exports",
        staging_ttl_seconds=60,
    )
    seg_dir = store.segment_asset_path("a1")
    seg_dir.mkdir(parents=True)
    audio_file = seg_dir / "audio.wav"
    audio_bytes = _make_pcm16_wav()
    audio_file.write_bytes(audio_bytes)

    service = ProjectSessionService(user_data_root=tmp_path, asset_store=store)
    neo_path = tmp_path / "inc.neo"
    first_payload = payload("p1")
    first_payload["blobs"] = []
    first_payload["assets"] = [
        {"asset_id": "a1", "kind": "formal", "role": "segment", "ready": 0}
    ]
    assert service.save(first_payload, target=neo_path) == 1

    monkeypatch.setattr(
        ProjectStore,
        "load",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("incremental save must not call ProjectStore.load()")),
    )
    read_calls: list[Path] = []
    original_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        if self == audio_file:
            read_calls.append(self)
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    token = service.capture_token({"project": {"project_id": "p1", "save_revision": 1}})
    second_payload = payload("p1")
    second_payload["blobs"] = []
    second_payload["assets"] = [
        {"asset_id": "a1", "kind": "formal", "role": "segment", "ready": 0}
    ]
    assert service.save(second_payload, token) == 2
    assert read_calls == []


def test_model_resolution_incompatible_and_same_hash_relocation(tmp_path):
    gpt_file = tmp_path / "moved" / "model.ckpt"
    sovits_file = tmp_path / "moved" / "model.pth"
    gpt_file.parent.mkdir(parents=True)
    gpt_file.write_bytes(b"gpt-weights")
    sovits_file.write_bytes(b"sovits-weights")
    gpt_hash = sha256_bytes(b"gpt-weights")
    sovits_hash = sha256_bytes(b"sovits-weights")

    incompat_neo = tmp_path / "v4.neo"
    incompat_payload = payload("p-v4")
    incompat_payload["project"]["model_identity"] = {"model_id": "m-v4", "model_revision": "r1", "preset_id": "p", "preset_revision": "pr1"}
    ProjectStore(incompat_neo).save(incompat_payload)

    class IncompatibleCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise ValueError("incompatible model family")

        def get_model(self, model_id: str):
            return SimpleNamespace(model_id=model_id, version_status="incompatible")

    svc1 = ProjectSessionService(user_data_root=tmp_path / "u1", model_catalog=IncompatibleCatalog())
    opened_incompat = svc1.open_project(incompat_neo)
    assert opened_incompat["project"]["model_resolution_status"] == "incompatible"
    assert svc1.current_model_resolution_status == "incompatible"
    assert svc1.current_capability["edit"] is False

    reloc_neo = tmp_path / "reloc.neo"
    reloc_payload = payload("p-reloc")
    reloc_payload["project"]["model_identity"] = {
        "model_id": "m-old",
        "model_revision": f"{gpt_hash}:{sovits_hash}",
        "preset_id": "m-old:default",
        "preset_revision": "pr2",
        "gpt_content_sha256": gpt_hash,
        "sovits_content_sha256": sovits_hash,
    }
    reloc_payload["snapshots"][0]["config"]["voice_bindings"][0].update(reloc_payload["project"]["model_identity"])
    reloc_payload["snapshots"][0]["segments"][0]["binding"].update(reloc_payload["project"]["model_identity"])
    ProjectStore(reloc_neo).save(reloc_payload)

    class RelocatedCatalog:
        def resolve(self, **kwargs):
            del kwargs
            raise LookupError("old model id missing")

        def list_tree(self):
            return [
                SimpleNamespace(
                    model=SimpleNamespace(
                        model_id="m-moved",
                        model_revision=f"{gpt_hash}:{sovits_hash}",
                        version_status="active",
                        gpt_content_sha256=gpt_hash,
                        sovits_content_sha256=sovits_hash,
                        gpt_path_hint=str(gpt_file),
                        sovits_path_hint=str(sovits_file),
                        capabilities=("cpu",),
                    ),
                    presets=[SimpleNamespace(preset_id="m-old:default", preset_revision="pr2", model_revision=f"{gpt_hash}:{sovits_hash}")],
                )
            ]

    svc2 = ProjectSessionService(user_data_root=tmp_path / "u2", model_catalog=RelocatedCatalog())
    opened_reloc = svc2.open_project(reloc_neo)
    assert opened_reloc["project"]["model_resolution_status"] == "exact"
    assert svc2.current_capability["edit"] is True
    assert opened_reloc["project"]["diagnostics_json"]["code"] == "MODEL_RELOCATED"
    assert opened_reloc["project"]["diagnostics_json"]["path_hint"]["gpt"] == str(gpt_file)
    assert opened_reloc["project"]["model_identity_json"]["model_id"] == "m-old"


def test_stale_capture_detects_live_session_mutation_during_save(tmp_path, monkeypatch):
    repo = EditSessionRepository(project_root=tmp_path, db_file=tmp_path / "edit.db")
    repo.initialize_schema()
    snap1 = DocumentSnapshot(
        snapshot_id="head-1",
        document_id="p1",
        snapshot_kind="head",
        document_version=1,
        segments=[EditableSegment(segment_id="seg1", document_id="p1", order_key=0, stem="v1", text_language="zh")],
    )
    snap2 = snap1.model_copy(deep=True, update={"snapshot_id": "head-2", "document_version": 2})
    repo.save_snapshot(snap1)
    repo.save_snapshot(snap2)
    repo.upsert_active_session(ActiveDocumentState(document_id="p1", session_status="ready", head_snapshot_id="head-1"))

    service = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=repo)
    service.create_workspace(project_id="p1", workspace_id="w1")

    original_save = ProjectStore.save

    def mutate_during_save(self_store, data, **kwargs):
        result = original_save(self_store, data, **kwargs)
        repo.upsert_active_session(ActiveDocumentState(document_id="p1", session_status="ready", head_snapshot_id="head-2"))
        return result

    monkeypatch.setattr(ProjectStore, "save", mutate_during_save)
    assert service.save(payload("p1")) == 1
    assert service.last_save_stale is True
    assert json.loads((service.workspace_path / "workspace.json").read_text(encoding="utf-8"))["dirty"] is True


def test_wav_metadata_probe_and_no_absolute_paths_in_neo(tmp_path):
    store = EditAssetStore(
        project_root=tmp_path,
        assets_dir=tmp_path / "assets",
        export_root=tmp_path / "exports",
        staging_ttl_seconds=60,
    )
    seg_dir = store.segment_asset_path("seg-wav")
    seg_dir.mkdir(parents=True)
    (seg_dir / "audio.wav").write_bytes(_make_pcm16_wav(sample_rate=24000, channels=1, frames=2400))

    service = ProjectSessionService(user_data_root=tmp_path, asset_store=store)
    neo_path = tmp_path / "probed.neo"
    data = payload("p1")
    data["blobs"] = []
    data["assets"] = [
        {
            "asset_id": "seg-wav",
            "kind": "formal",
            "role": "segment",
            "ready": 0,
            "metadata": {"legacy_path": "C:/secret/legacy/seg.wav", "audio_path": "C:/secret/audio.wav"},
        }
    ]
    data["asset_refs"] = [
        {"owner_type": "snapshot", "owner_id": "s1", "asset_id": "seg-wav", "purpose": "formal"}
    ]
    data["snapshots"][0]["config"] = {
        "voice_bindings": [{"voice_binding_id": "vb1", "gpt_path": "C:/secret/g.ckpt", "sovits_path": "C:/secret/s.pth"}],
        "render_profiles": [
            {
                "render_profile_id": "rp1",
                "reference_audio_path": "C:/secret/ref.wav",
                "reference_overrides_by_binding": {"v:m": {"reference_audio_path": "C:/secret/override.wav"}},
            }
        ],
    }
    data["snapshots"][0]["segments"][0]["binding"] = {
        "gpt_path": "C:/secret/seg_g.ckpt",
        "sovits_path": "C:/secret/seg_s.pth",
    }

    assert service.save(data, target=neo_path) == 1
    loaded = ProjectStore(neo_path).load()
    asset_row = loaded["assets"][0]
    assert asset_row["sample_rate"] == 24000
    assert asset_row["channels"] == 1
    assert asset_row["duration_ms"] == 100
    assert asset_row["codec"] == "pcm_s16le"
    assert asset_row["media_type"] == "audio/wav"

    dumped = json.dumps(
        {
            "snapshots": loaded["snapshots"],
            "assets": loaded["assets"],
        },
        ensure_ascii=False,
    )
    assert "C:/secret/" not in dumped


def test_open_initial_only_project_keeps_edit_session_empty(tmp_path):
    neo_path = tmp_path / "initial_only.neo"
    ProjectStore(neo_path).initialize(project_id="p-init", initial_snapshot_id="initial-p-init")

    repo = EditSessionRepository(project_root=tmp_path, db_file=tmp_path / "edit.db")
    repo.initialize_schema()
    repo.upsert_active_session(
        ActiveDocumentState(document_id="old-doc", session_status="ready", head_snapshot_id="old-head")
    )

    service = ProjectSessionService(user_data_root=tmp_path, edit_session_repository=repo)
    service.open_project(neo_path)
    assert repo.get_active_session() is None


def test_incremental_save_preserves_segment_boundary_and_block_metadata_for_reload(tmp_path, monkeypatch):
    src_store = EditAssetStore(
        project_root=tmp_path / "src",
        assets_dir=tmp_path / "src" / "assets",
        export_root=tmp_path / "src" / "exports",
        staging_ttl_seconds=60,
    )
    wav_bytes = _make_pcm16_wav(sample_rate=24000, channels=1, frames=2400)

    seg_dir = src_store.segment_asset_path("seg-asset-1")
    seg_dir.mkdir(parents=True)
    seg_wav = seg_dir / "audio.wav"
    seg_wav.write_bytes(wav_bytes)
    (seg_dir / "metadata.json").write_text(
        json.dumps(
            {
                "render_asset_id": "seg-asset-1",
                "segment_id": "seg1",
                "render_version": 1,
                "semantic_tokens": [1, 2, 3],
                "phone_ids": [4, 5],
                "decoder_frame_count": 12,
                "audio_sample_count": 2400,
                "left_margin_sample_count": 200,
                "core_sample_count": 2000,
                "right_margin_sample_count": 200,
                "trace": None,
            }
        ),
        encoding="utf-8",
    )

    bnd_dir = src_store.boundary_asset_path("bnd-1")
    bnd_dir.mkdir(parents=True)
    bnd_wav = bnd_dir / "audio.wav"
    bnd_wav.write_bytes(wav_bytes)
    (bnd_dir / "metadata.json").write_text(
        json.dumps(
            {
                "boundary_asset_id": "bnd-1",
                "left_segment_id": "seg1",
                "left_render_version": 1,
                "right_segment_id": "seg2",
                "right_render_version": 1,
                "edge_version": 1,
                "boundary_strategy": "crossfade_only",
                "boundary_sample_count": 2400,
                "trace": None,
            }
        ),
        encoding="utf-8",
    )

    blk_dir = src_store.block_asset_path("blk-1")
    blk_dir.mkdir(parents=True)
    blk_wav = blk_dir / "audio.wav"
    blk_wav.write_bytes(wav_bytes)
    (blk_dir / "metadata.json").write_text(
        json.dumps(
            {
                "block_asset_id": "blk-1",
                "block_id": "block-1",
                "segment_ids": ["seg1"],
                "sample_rate": 24000,
                "audio_sample_count": 2400,
                "segment_entries": [
                    {
                        "segment_id": "seg1",
                        "audio_sample_span": [0, 2400],
                        "order_key": 0,
                        "render_asset_id": "seg-asset-1",
                    }
                ],
                "edge_entries": [],
                "marker_entries": [],
            }
        ),
        encoding="utf-8",
    )

    def _build_stub_payload():
        data = payload("p1")
        data["blobs"] = []
        data["assets"] = [
            {
                "asset_id": "seg-asset-1",
                "kind": "formal",
                "role": "segment",
                "ready": 0,
                "metadata": {"format_version": 1},
            },
            {
                "asset_id": "bnd-1",
                "kind": "boundary",
                "role": "boundary",
                "ready": 0,
                "metadata": {"format_version": 1},
            },
            {
                "asset_id": "blk-1",
                "kind": "formal",
                "role": "block",
                "ready": 0,
                "metadata": {"format_version": 1},
            },
        ]
        data["asset_refs"] = [
            {"owner_type": "snapshot", "owner_id": "s1", "asset_id": "seg-asset-1", "purpose": "formal"},
            {"owner_type": "snapshot", "owner_id": "s1", "asset_id": "bnd-1", "purpose": "boundary"},
            {"owner_type": "snapshot", "owner_id": "s1", "asset_id": "blk-1", "purpose": "block"},
        ]
        return data

    service = ProjectSessionService(user_data_root=tmp_path / "src_data", asset_store=src_store)
    neo_path = tmp_path / "metadata-roundtrip.neo"
    assert service.save(_build_stub_payload(), target=neo_path) == 1

    tracked_wavs = {seg_wav, bnd_wav, blk_wav}
    wav_read_calls: list[Path] = []
    original_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        if self in tracked_wavs:
            wav_read_calls.append(self)
        return original_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    token = service.capture_token({"project": {"project_id": "p1", "save_revision": 1}})
    assert service.save(_build_stub_payload(), token) == 2
    assert wav_read_calls == []

    dst_store = EditAssetStore(
        project_root=tmp_path / "dst",
        assets_dir=tmp_path / "dst" / "assets",
        export_root=tmp_path / "dst" / "exports",
        staging_ttl_seconds=60,
    )
    dst_service = ProjectSessionService(user_data_root=tmp_path / "dst_data", asset_store=dst_store)
    dst_service.open_project(neo_path)

    seg = dst_store.load_segment_asset("seg-asset-1")
    assert seg.left_margin_sample_count == 200
    assert seg.core_sample_count == 2000
    assert seg.right_margin_sample_count == 200
    assert seg.semantic_tokens == [1, 2, 3]
    assert seg.phone_ids == [4, 5]

    bnd = dst_store.load_boundary_asset("bnd-1")
    assert bnd.boundary_sample_count == 2400

    blk = dst_store.load_block_asset("blk-1")
    assert blk.block_id == "block-1"
    assert blk.audio_sample_count == 2400
