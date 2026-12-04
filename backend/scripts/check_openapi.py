#!/usr/bin/env python3
"""契约门禁：校验 openapi.json 快照与当前代码导出的契约一致（ipip check_openapi_snapshot 同构）。"""

from __future__ import annotations

import difflib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.export_openapi import export_spec  # noqa: E402

MAX_DIFF_LINES = 80
MIN_PATHS = 10
MIN_SCHEMAS = 15


def shape_errors(spec: dict) -> list[str]:
    errors: list[str] = []
    paths = len(spec.get("paths", {}))
    schemas = len(spec.get("components", {}).get("schemas", {}))
    if paths < MIN_PATHS:
        errors.append(f"paths={paths} < {MIN_PATHS}")
    if schemas < MIN_SCHEMAS:
        errors.append(f"schemas={schemas} < {MIN_SCHEMAS}")
    return errors


def lines(obj: dict) -> list[str]:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).splitlines()


def main() -> int:
    snapshot_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "openapi.json"
    if not snapshot_path.exists():
        print(f"snapshot missing: {snapshot_path}", file=sys.stderr)
        return 2
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read snapshot: {exc}", file=sys.stderr)
        return 2

    actual = export_spec()
    errors = shape_errors(actual)
    if errors:
        print(f"openapi contract: NARROWED ({', '.join(errors)})", file=sys.stderr)
        return 1
    if snapshot == actual:
        print("openapi contract: OK")
        return 0

    diff = list(
        difflib.unified_diff(
            lines(snapshot),
            lines(actual),
            fromfile="openapi.json (snapshot)",
            tofile="code (actual)",
            lineterm="",
        )
    )
    print("openapi contract: DRIFT", file=sys.stderr)
    print("\n".join(diff[:MAX_DIFF_LINES]), file=sys.stderr)
    if len(diff) > MAX_DIFF_LINES:
        print(f"... ({len(diff) - MAX_DIFF_LINES} more lines)", file=sys.stderr)
    print("fix: uv run python scripts/export_openapi.py", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
