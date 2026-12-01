#!/usr/bin/env python3
"""导出 OpenAPI 规范快照（对齐 ipip scripts/export_openapi_spec.py）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.main import app  # noqa: E402

_METHOD_ORDER = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
_VALUE_ARRAY_KEYS = frozenset({"default", "example", "const"})


def canonicalize(obj, key: str | None = None):
    if isinstance(obj, dict):
        return {k: canonicalize(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [canonicalize(v, key) for v in obj]
        if key in _VALUE_ARRAY_KEYS:
            return items
        if items and all(isinstance(i, (str, int, float, bool, type(None))) for i in items):
            return sorted(items, key=lambda v: (type(v).__name__, str(v)))
        return items
    return obj


def export_spec() -> dict:
    spec = app.openapi()
    spec.pop("servers", None)
    for operations in spec.get("paths", {}).values():
        if not isinstance(operations, dict):
            continue
        methods = [m for m in operations if isinstance(operations[m], dict)]
        methods.sort(
            key=lambda m: (_METHOD_ORDER.index(m) if m in _METHOD_ORDER else len(_METHOD_ORDER), m)
        )
        for m in methods:
            operations[m] = operations.pop(m)
    return canonicalize(spec)


def main() -> None:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "openapi.json"
    spec = export_spec()
    target.write_text(
        json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    paths = len(spec.get("paths", {}))
    schemas = len(spec.get("components", {}).get("schemas", {}))
    print(f"exported {target.relative_to(ROOT)}: {paths} paths, {schemas} schemas")


if __name__ == "__main__":
    main()
