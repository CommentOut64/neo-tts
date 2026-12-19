"""Export the backend error catalog into the frontend's checked-in manifest.

Usage:
    uv run python backend/scripts/export_error_catalog.py
    uv run python backend/scripts/export_error_catalog.py --check
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.app.core.error_catalog import export_error_catalog

DEFAULT_OUTPUT = Path("frontend/src/generated/backend-error-codes.json")


def build_payload() -> dict:
    return {
        "schema_version": 1,
        "errors": export_error_catalog(),
    }


def render_payload(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    output = args.output
    expected = render_payload(build_payload())
    if args.check:
        if not output.is_file():
            raise SystemExit(f"missing generated error catalog: {output}")
        actual = output.read_text(encoding="utf-8")
        if actual != expected:
            raise SystemExit(f"generated error catalog is stale: {output}")
        return 0

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(expected, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
