import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "publish_online_update", Path(__file__).parents[1] / "scripts/publish-online-update.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def snapshot(root, version="v0.2.4"):
    relative = f"releases/{version}/packages/shell/{version}.zip"
    archive = root / relative
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"verified package")
    manifest = {
        "releaseId": version, "updateKind": "application",
        "packages": {"shell": {"version": version, "url": relative,
                               "sha256": module.digest(archive)}},
    }
    manifest_path = root / f"releases/{version}/manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    latest_path = root / "channels/stable/latest.json"
    latest_path.parent.mkdir(parents=True)
    latest_path.write_text(json.dumps({
        "releaseId": version, "channel": "stable",
        "manifestUrl": f"releases/{version}/manifest.json",
        "manifestSha256": module.digest(manifest_path),
    }), encoding="utf-8")
    return archive, latest_path


def test_publish_installs_verified_release_then_pointer_and_refuses_overwrite(tmp_path):
    source, destination = tmp_path / "snapshot", tmp_path / "web"
    archive, latest = snapshot(source)
    module.publish(source, destination)
    assert (destination / "channels/stable/latest.json").read_bytes() == latest.read_bytes()
    assert (destination / archive.relative_to(source)).read_bytes() == archive.read_bytes()
    with pytest.raises(FileExistsError):
        module.publish(source, destination)


def test_bad_package_preserves_previous_entry_point(tmp_path):
    source, destination = tmp_path / "snapshot", tmp_path / "web"
    archive, _ = snapshot(source)
    pointer = destination / "channels/stable/latest.json"
    pointer.parent.mkdir(parents=True)
    pointer.write_bytes(b"previous pointer")
    archive.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="checksum"):
        module.publish(source, destination)
    assert pointer.read_bytes() == b"previous pointer"
    assert not (destination / "releases/v0.2.4").exists()


def test_publisher_lock_preserves_entry_point(tmp_path):
    source, destination = tmp_path / "snapshot", tmp_path / "web"
    snapshot(source)
    destination.mkdir()
    (destination / ".publish.lock").write_text("another publisher")
    with pytest.raises(FileExistsError):
        module.publish(source, destination)
    assert not (destination / "channels/stable/latest.json").exists()
    assert (destination / ".publish.lock").read_text() == "another publisher"
