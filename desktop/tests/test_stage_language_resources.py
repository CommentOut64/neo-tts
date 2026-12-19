import importlib.util
import json
from pathlib import Path
import subprocess
import os

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "stage-language-resources.py"
SPEC = importlib.util.spec_from_file_location("stage_language_resources", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


def test_stage_dictionary_extracts_pinned_files_and_reuses_verified_directory(tmp_path):
    python_root = tmp_path / "runtime" / "python"
    target = MODULE.stage_dictionary(python_root)
    metadata = json.loads((MODULE.RESOURCE_ROOT / "open-jtalk-dictionary.json").read_text(encoding="utf-8"))
    assert (target / "COPYING").is_file()
    MODULE.verify_dictionary(target, metadata)
    assert MODULE.stage_dictionary(python_root) == target


def test_verify_only_rejects_missing_dictionary(tmp_path):
    target = MODULE.stage_dictionary(tmp_path / "runtime" / "python")
    (target / "COPYING").unlink()
    with pytest.raises(ValueError, match="file set differs"):
        MODULE.stage_dictionary(tmp_path / "runtime" / "python", verify_only=True)


def test_corrupted_cached_dictionary_is_rejected_then_repaired(tmp_path):
    python_root = tmp_path / "runtime" / "python"
    target = MODULE.stage_dictionary(python_root)
    resource = target / "COPYING"
    original = resource.read_bytes()
    resource.write_bytes(bytes([original[0] ^ 1]) + original[1:])

    with pytest.raises(ValueError, match="dictionary checksum mismatch"):
        MODULE.stage_dictionary(python_root, verify_only=True)

    assert MODULE.stage_dictionary(python_root) == target
    assert resource.read_bytes() == original
    MODULE.stage_dictionary(python_root, verify_only=True)


def test_staging_metadata_partition_identity_isolated_by_two_stage_roots(tmp_path):
    if os.name != "nt":
        pytest.skip("PowerShell staging metadata behavior requires Windows")
    script = tmp_path / "metadata-test.ps1"
    script.write_text(r'''
$ErrorActionPreference = 'Stop'
$source = Join-Path $env:TEST_PROJECT_ROOT 'desktop/scripts/stage-runtime.ps1'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($source, [ref]$null, [ref]$null)
foreach ($statement in $ast.EndBlock.Statements) {
    if ($statement -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
        . ([scriptblock]::Create($statement.Extent.Text))
    }
}
$first = Join-Path $env:TEST_TEMP_ROOT 'first'
$second = Join-Path $env:TEST_TEMP_ROOT 'second'
$cache = Join-Path $env:TEST_TEMP_ROOT 'cache'
$a = Get-StagingMetadataRoot -CacheRoot $cache -CudaRuntime cu128 -StageRoot $first
$b = Get-StagingMetadataRoot -CacheRoot $cache -CudaRuntime cu128 -StageRoot $second
if ($a -eq $b) { throw 'Stage roots share metadata' }
Ensure-Directory -Path $first
Ensure-Directory -Path $second
Write-PartitionMetadata -MetadataRoot $a -PartitionName resources -InputFingerprint same -OutputPaths @($first)
if (-not (Test-PartitionReusable -MetadataRoot $a -PartitionName resources -InputFingerprint same -RequiredPaths @($first))) { throw 'First root cache not reusable' }
if (Test-PartitionReusable -MetadataRoot $b -PartitionName resources -InputFingerprint same -RequiredPaths @($second)) { throw 'Second root reused first cache' }
Write-PartitionMetadata -MetadataRoot $b -PartitionName resources -InputFingerprint same -OutputPaths @($second)
if ((Get-PartitionMetadata -MetadataRoot $a -PartitionName resources).outputPaths[0] -ne $first) { throw 'Second root changed first metadata' }
Write-Output 'independent staging cache roots verified'
''', encoding="utf-8")
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env={**os.environ, "TEST_PROJECT_ROOT": str(SCRIPT.parents[2]), "TEST_TEMP_ROOT": str(tmp_path)},
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_source_archive_hash_is_checked_before_staging(tmp_path, monkeypatch):
    resource_root = tmp_path / "resources"
    resource_root.mkdir()
    (resource_root / "archive.tar.gz").write_bytes(b"corrupted archive")
    (resource_root / "open-jtalk-dictionary.json").write_text(json.dumps({"archive": "archive.tar.gz", "sha256": "0" * 64}))
    monkeypatch.setattr(MODULE, "RESOURCE_ROOT", resource_root)
    with pytest.raises(ValueError, match="source archive checksum mismatch"):
        MODULE.stage_dictionary(tmp_path / "python")


def test_app_core_requires_g2pw_in_shared_pretrained_models(tmp_path):
    app_root = tmp_path / "app-core"
    model = app_root / "pretrained_models" / "g2pw" / "G2PWModel"
    model.mkdir(parents=True)
    for name in MODULE.G2PW_FILES:
        (model / name).write_bytes(b"resource")
    MODULE.verify_g2pw(app_root)
    (model / "g2pW.safetensors").unlink()
    with pytest.raises(FileNotFoundError, match="Required G2PW resource"):
        MODULE.verify_g2pw(app_root)
