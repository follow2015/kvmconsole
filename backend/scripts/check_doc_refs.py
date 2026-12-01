#!/usr/bin/env python3
"""校验 Markdown/配置文件里引用的仓库内路径是否存在（ipip check_doc_refs.py 极简版）。"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFIXES = ("docs/", "backend/", "app/", "kvm-agent/", "tests/", "scripts/", "frontend/")
EXTS = (".md", ".html", ".py", ".json", ".toml", ".proto", ".sh", ".yaml", ".yml")
CHECK_FILES = ["README.md", "ARCHITECTURE.md", "CONTRIBUTING.md", "docs/README.md"]


def main() -> int:
    broken: list[str] = []
    for rel in CHECK_FILES:
        path = ROOT / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"`([^`\s]+\.(?:md|html|py|json|toml|proto|sh|yaml|yml))`", text):
            ref = m.group(1)
            if not ref.startswith(PREFIXES):
                continue
            ref_path = ref.split(":")[0]
            if "*" in ref_path or "NNN" in ref_path:
                continue
            candidates = [ROOT / ref_path, ROOT / "backend" / ref_path]
            if not any(p.exists() for p in candidates):
                broken.append(f"{rel}: {ref}")
    if broken:
        print("broken doc refs:", file=sys.stderr)
        for item in broken:
            print(f"  {item}", file=sys.stderr)
        return 1
    print("doc refs: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
