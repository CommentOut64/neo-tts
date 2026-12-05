from copy import deepcopy
from types import SimpleNamespace

from backend.app.services.project_session_service import ProjectSessionService
from backend.app.services.project_store import sha256_bytes
from backend.app.services.render_config_resolver import RenderConfigResolver
from backend.app.services.reference_binding import build_binding_key


def identity(model_id="m1", revision="r1", preset="preset", preset_revision="pr1"):
    return dict(model_id=model_id, model_revision=revision, preset_id=preset, preset_revision=preset_revision)


def payload():
    default = dict(voice_binding_id="default", scope="session", voice_id="voice", model_key="m1", **identity())
    group = dict(voice_binding_id="group-binding", scope="group", voice_id="voice2", model_key="m2", **identity("m2", "r2"))
    return {"project": {"project_id": "doc", "model_identity": identity()}, "assets": [{"kind": "formal", "asset_id": "audio"}],
            "snapshots": [{"snapshot_id": "head", "kind": "head", "config": {
                "default_voice_binding_id": "default", "voice_bindings": [default, group],
                "groups": [{"group_id": "g", "voice_binding_id": "group-binding"}]},
                "segments": [{"segment_id": "one", "text": {"stem": "one"}, "binding": {}},
                             {"segment_id": "two", "group_id": "g", "text": {"stem": "two"}, "binding": {}}]}]}


class Catalog:
    def resolve(self, **kwargs):
        if kwargs["model_id"] != "m1":
            raise LookupError("missing second model")
        return SimpleNamespace(model_id="m1", model_revision="r1"), SimpleNamespace(preset_id="preset", preset_revision="pr1")


def test_all_effective_group_bindings_must_resolve(tmp_path):
    service = ProjectSessionService(user_data_root=tmp_path, model_catalog=Catalog())
    result = service._apply_model_resolution(payload())
    assert result["project"]["model_resolution_status"] == "read_only_degraded"
    assert result["project"]["diagnostics_json"]["binding_failures"][0]["binding_id"] == "group-binding"
    assert service.current_capability["edit"] is False


def test_legacy_segment_identity_cannot_hide_behind_exact_default(tmp_path):
    data = payload()
    data["snapshots"][0]["config"]["voice_bindings"][1].update(model_id="gpt-sovits-v2", model_revision="", preset_revision="")
    service = ProjectSessionService(user_data_root=tmp_path, model_catalog=Catalog())
    result = service._apply_model_resolution(data)
    assert result["project"]["diagnostics_json"]["code"] == "MODEL_IDENTITY_UNVERIFIED"
    assert service.current_capability == {"play": True, "export": True, "edit": False, "render": False, "boundary": False}


def test_segment_override_in_working_snapshot_is_checked(tmp_path):
    data = payload()
    data["snapshots"][0]["config"]["groups"] = []
    data["snapshots"][0]["segments"] = data["snapshots"][0]["segments"][:1]
    working = deepcopy(data["snapshots"][0])
    working.update(snapshot_id="working", kind="working")
    working["segments"][0]["binding"] = {"voice_binding_id": "group-binding"}
    data["snapshots"].append(working)
    service = ProjectSessionService(user_data_root=tmp_path, model_catalog=Catalog())
    result = service._apply_model_resolution(data)
    failures = result["project"]["diagnostics_json"]["binding_failures"]
    assert failures[0]["snapshot_id"] == "working"
    assert failures[0]["binding_id"] == "group-binding"


def test_empty_group_binding_is_also_verified(tmp_path):
    data = payload()
    data["snapshots"][0]["segments"] = data["snapshots"][0]["segments"][:1]
    service = ProjectSessionService(user_data_root=tmp_path, model_catalog=Catalog())
    result = service._apply_model_resolution(data)
    assert result["project"]["model_resolution_status"] == "read_only_degraded"


def relocated_catalog(tmp_path, *, preset_id="preset", preset_revision="pr1"):
    gpt, sovits = tmp_path / "m.ckpt", tmp_path / "m.pth"
    gpt.write_bytes(b"gpt")
    sovits.write_bytes(b"sovits")
    revision = f"{sha256_bytes(b'gpt')}:{sha256_bytes(b'sovits')}"
    model = SimpleNamespace(model_id="moved", model_revision=revision, version_status="supported",
                            gpt_content_sha256=sha256_bytes(b"gpt"), sovits_content_sha256=sha256_bytes(b"sovits"),
                            gpt_path_hint=str(gpt), sovits_path_hint=str(sovits))
    preset = SimpleNamespace(preset_id=preset_id, preset_revision=preset_revision, model_revision=revision)

    class MovedCatalog:
        def resolve(self, **kwargs):
            if kwargs["model_id"] != "moved":
                raise LookupError("old id gone")
            assert kwargs["preset_id"] == preset.preset_id
            assert kwargs["preset_revision"] == preset.preset_revision
            return model, preset

        def list_tree(self):
            return [SimpleNamespace(model=model, presets=[preset])]

    return MovedCatalog(), revision


def test_same_hash_relocation_installs_executable_binding_without_changing_assets(tmp_path):
    catalog, revision = relocated_catalog(tmp_path)
    data = payload()
    config = data["snapshots"][0]["config"]
    config["voice_bindings"] = config["voice_bindings"][:1]
    config["groups"] = []
    data["snapshots"][0]["segments"] = data["snapshots"][0]["segments"][:1]
    original = identity("old", revision)
    data["project"]["model_identity"] = {**original, "gpt_content_sha256": revision.split(":")[0], "sovits_content_sha256": revision.split(":")[1]}
    config["voice_bindings"][0].update(original)
    old_key = build_binding_key(voice_id="voice", model_key="old")
    triple = {"reference_audio_path": "frozen.wav", "reference_text": "frozen text", "reference_language": "zh"}
    config["render_profiles"] = [{"render_profile_id": "rp", "scope": "session", "reference_overrides_by_binding": {old_key: triple}}]
    assets_before = deepcopy(data["assets"])
    project_identity_before = deepcopy(data["project"]["model_identity"])
    service = ProjectSessionService(user_data_root=tmp_path / "user", model_catalog=catalog)
    result = service._apply_model_resolution(data)
    assert result["project"]["model_resolution_status"] == "exact"
    assert result["project"]["model_identity"] == project_identity_before
    assert result["assets"] == assets_before
    binding = config["voice_bindings"][0]
    assert binding["model_id"] == "moved"
    assert result["snapshots"][0]["segments"][0]["binding"]["model_id"] == "moved"
    snapshot = service._to_document_snapshot(result["snapshots"][0], "doc")
    resolved = RenderConfigResolver(model_catalog=catalog)._resolve_catalog_binding(snapshot.voice_bindings[0])
    assert resolved.model_id == "moved"
    assert resolved.gpt_path == binding["gpt_path"]
    new_key = build_binding_key(voice_id="voice", model_key="moved")
    assert config["render_profiles"][0]["reference_overrides_by_binding"] == {new_key: triple}
    recorded = result["project"]["diagnostics_json"]["binding_relocations"][0]["original_identity"]
    assert {k: recorded[k] for k in original} == original


def test_same_weights_do_not_make_another_preset_compatible(tmp_path):
    catalog, revision = relocated_catalog(tmp_path, preset_id="other-preset")
    service = ProjectSessionService(user_data_root=tmp_path / "user", model_catalog=catalog)
    original = {**identity("old", revision), "gpt_content_sha256": revision.split(":")[0], "sovits_content_sha256": revision.split(":")[1]}
    assert service._try_relocate_model_by_hashes(catalog, original) is None
    catalog2, _ = relocated_catalog(tmp_path, preset_revision="different-revision")
    assert service._try_relocate_model_by_hashes(catalog2, original) is None


def test_stale_old_catalog_entry_can_relocate_to_verified_same_content(tmp_path):
    catalog, revision = relocated_catalog(tmp_path)
    original_resolve = catalog.resolve

    def resolve(**kwargs):
        if kwargs["model_id"] == "old":
            raise ValueError("stale path")
        return original_resolve(**kwargs)

    catalog.resolve = resolve
    catalog.get_model = lambda model_id: SimpleNamespace(version_status="stale")
    service = ProjectSessionService(user_data_root=tmp_path / "user", model_catalog=catalog)
    original = {**identity("old", revision), "gpt_content_sha256": revision.split(":")[0], "sovits_content_sha256": revision.split(":")[1]}
    result = service._resolve_project_model_identity({"project": {"model_identity": original}})
    assert result["project"]["model_resolution_status"] == "exact"
    assert result["project"]["diagnostics_json"]["code"] == "MODEL_RELOCATED"


def test_unverified_archive_does_not_unlock_when_current_model_happens_to_resolve(tmp_path):
    data = payload()
    data["project"].update(model_resolution_status="read_only_degraded", diagnostics_json={"code": "MODEL_IDENTITY_UNVERIFIED"})
    data["snapshots"] = []
    service = ProjectSessionService(user_data_root=tmp_path, model_catalog=Catalog())
    result = service._apply_model_resolution(data)
    assert result["project"]["model_resolution_status"] == "read_only_degraded"
    assert service.current_capability["edit"] is False
