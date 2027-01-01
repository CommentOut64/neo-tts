"""Push a locally verified online update snapshot to a hidden GitHub Draft Release
and trigger the GitHub Actions workflow that syncs it to Aliyun Hong Kong OSS.

Enforces the local acceptance gate (.acceptance-passed.json) before uploading.
Draft Releases are invisible to public visitors and create no Git tags; the
workflow deletes the temporary draft automatically after OSS sync succeeds.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


ACCEPTANCE_FILENAME = ".acceptance-passed.json"
WORKFLOW_FILENAME = "sync-online-update-oss.yml"


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_snapshot_digest(snapshot_root: Path) -> str:
    resolved = snapshot_root.resolve()
    entries: list[str] = []
    for path in sorted(resolved.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(resolved).as_posix()
        if rel in (ACCEPTANCE_FILENAME, "diff-report.json"):
            continue
        entries.append(f"{rel}|{path.stat().st_size}|{file_sha256(path)}")
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def validate_snapshot_and_gate(snapshot_root: Path, skip_acceptance_check: bool) -> tuple[dict, dict]:
    snapshot_root = snapshot_root.resolve()
    latest_path = snapshot_root / "channels" / "stable" / "latest.json"
    if not latest_path.exists():
        raise FileNotFoundError(f"Missing latest.json in {snapshot_root}")
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    release_id = str(latest.get("releaseId") or "")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release_id):
        raise ValueError(f"Invalid releaseId in latest.json: {release_id!r}")

    manifest_rel = f"releases/{release_id}/manifest.json"
    manifest_path = snapshot_root / manifest_rel
    if latest.get("manifestUrl") != manifest_rel or not manifest_path.exists():
        raise ValueError(f"Snapshot manifest missing or path mismatch: {manifest_rel}")
    if file_sha256(manifest_path) != latest.get("manifestSha256"):
        raise ValueError("Manifest SHA-256 mismatch against latest.json")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("updateKind") != "application":
        raise ValueError("Only application updates can be pushed online")
    packages = manifest.get("packages") or {}
    if not packages or "runtime" in packages:
        raise ValueError("Online snapshot must contain application packages only (no runtime)")
    for pkg_id, pkg in packages.items():
        pkg_path = snapshot_root / pkg["url"]
        if not pkg_path.exists():
            raise FileNotFoundError(f"Missing package archive: {pkg_path}")
        if file_sha256(pkg_path) != pkg["sha256"]:
            raise ValueError(f"Package SHA-256 mismatch for {pkg_id}")

    if not skip_acceptance_check:
        gate_path = snapshot_root / ACCEPTANCE_FILENAME
        if not gate_path.exists():
            raise RuntimeError(
                f"Local online acceptance gate missing ({gate_path}). "
                "Run 'npm run test:portable-online-update' first before pushing."
            )
        gate = json.loads(gate_path.read_text(encoding="utf-8"))
        if gate.get("status") != "passed" or gate.get("targetReleaseId") != release_id:
            raise RuntimeError(f"Acceptance gate does not match release {release_id}: {gate}")
        actual_digest = compute_snapshot_digest(snapshot_root)
        if gate.get("snapshotSha256") != actual_digest:
            raise RuntimeError(
                "Online snapshot was modified after local acceptance passed. "
                "Re-run local acceptance test before pushing."
            )

    return latest, manifest


def prepare_flat_assets(snapshot_root: Path, latest: dict, manifest: dict, staging_dir: Path) -> list[Path]:
    release_id = latest["releaseId"]
    assets: list[Path] = []

    def stage_file(src: Path, dst_name: str) -> None:
        dst = staging_dir / dst_name
        shutil.copy2(src, dst)
        assets.append(dst)

    stage_file(snapshot_root / "channels" / "stable" / "latest.json", "latest.json")
    stage_file(snapshot_root / "releases" / release_id / "manifest.json", "manifest.json")
    diff_report = snapshot_root / "diff-report.json"
    if diff_report.exists():
        stage_file(diff_report, "diff-report.json")

    notes_url = str(manifest.get("notesUrl") or "")
    if notes_url and not notes_url.startswith(("http://", "https://")):
        notes_src = snapshot_root / notes_url
        if notes_src.exists():
            stage_file(notes_src, f"release-notes__{release_id}.md")

    for pkg_id, pkg in manifest["packages"].items():
        version = pkg["version"]
        stage_file(snapshot_root / pkg["url"], f"pkg__{pkg_id}__{version}.zip")

    sums_lines = [f"{file_sha256(p)}  {p.name}" for p in sorted(assets, key=lambda x: x.name)]
    sums_path = staging_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8", newline="\n")
    assets.append(sums_path)
    return assets


def run_gh(args: list[str], capture_output: bool = False) -> subprocess.CompletedProcess:
    gh_exe = shutil.which("gh")
    if not gh_exe:
        raise FileNotFoundError("GitHub CLI (gh) not found in PATH. Install gh and run 'gh auth login'.")
    return subprocess.run(
        [gh_exe, *args],
        check=True,
        text=True,
        capture_output=capture_output,
    )


def find_draft_release_id(repo: str | None, tag_name: str) -> int:
    endpoint = f"repos/{repo}/releases" if repo else "repos/{owner}/{repo}/releases"
    proc = run_gh(["api", endpoint, "--paginate"], capture_output=True)
    releases = json.loads(proc.stdout)
    for item in releases:
        if item.get("draft") and item.get("tag_name") == tag_name:
            return int(item["id"])
    raise RuntimeError(f"Could not find created Draft Release for tag '{tag_name}'")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Push verified online update snapshot to GitHub Draft Release")
    parser.add_argument("--snapshot", type=Path, required=True, help="Path to prepared online/ snapshot")
    parser.add_argument("--repo", default=None, help="Optional GitHub repo owner/name (defaults to current git remote)")
    parser.add_argument("--keep-draft", action="store_true", help="Tell workflow to keep draft after OSS sync")
    parser.add_argument("--allow-overwrite", action="store_true", help="Allow workflow to overwrite existing OSS release")
    parser.add_argument("--skip-acceptance-check", action="store_true", help="Bypass .acceptance-passed.json gate (not recommended)")
    parser.add_argument("--dry-run", action="store_true", help="Validate snapshot and print actions without uploading")
    args = parser.parse_args(argv)

    latest, manifest = validate_snapshot_and_gate(args.snapshot, args.skip_acceptance_check)
    release_id = latest["releaseId"]
    draft_tag = f"online-update-{release_id}"

    staging_dir = Path(tempfile.mkdtemp(prefix="neotts-gh-draft-"))
    try:
        assets = prepare_flat_assets(args.snapshot.resolve(), latest, manifest, staging_dir)
        print(f"[push-online-update] Verified snapshot {release_id} with {len(assets)} flat assets:")
        for asset in assets:
            print(f"  - {asset.name} ({asset.stat().st_size / (1024 * 1024):.2f} MB)")

        if args.dry_run:
            print(f"[push-online-update] Dry-run complete. Would create Draft Release '{draft_tag}' and dispatch {WORKFLOW_FILENAME}.")
            return 0

        create_cmd = [
            "release", "create", draft_tag,
            "--draft",
            "--title", f"Online Update {release_id} (Hidden Draft Staging)",
            "--notes", f"Automated hidden staging draft for online update {release_id}. Will be synced to Aliyun HK OSS.",
        ]
        if args.repo:
            create_cmd.extend(["--repo", args.repo])
        create_cmd.extend(str(p) for p in assets)

        print(f"[push-online-update] Uploading hidden Draft Release '{draft_tag}'...")
        run_gh(create_cmd)

        draft_id = find_draft_release_id(args.repo, draft_tag)
        print(f"[push-online-update] Draft Release created (id={draft_id}). Dispatching {WORKFLOW_FILENAME}...")

        dispatch_cmd = [
            "workflow", "run", WORKFLOW_FILENAME,
            "-f", f"release_id={draft_id}",
            "-f", f"delete_draft_after_sync={'false' if args.keep_draft else 'true'}",
            "-f", f"allow_overwrite={'true' if args.allow_overwrite else 'false'}",
        ]
        if args.repo:
            dispatch_cmd.extend(["--repo", args.repo])
        run_gh(dispatch_cmd)
        print("[push-online-update] Workflow dispatched successfully.")
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
