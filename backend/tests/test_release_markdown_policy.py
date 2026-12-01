"""公开发布：md 文档默认不外发，只有逐项白名单的 README 例外。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "sync_to_deploy.py"


def _load():
    spec = importlib.util.spec_from_file_location("sync_to_deploy", SCRIPT)
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_markdown_opt_in() -> None:
    mod = _load()
    assert frozenset({"README.md"}) == mod.ALLOWED_MARKDOWN
    assert not [name for name in mod.WHITELIST_FILES if name.lower().endswith(".md")]
    assert "docs/design" not in mod.WHITELIST_DIRS
    assert all(
        dest in mod.ALLOWED_MARKDOWN
        for dest in mod.GENERATED.values()
        if dest.lower().endswith(".md")
    )
    assert not mod._is_public_path("docs/design/kvm-console-final-design.md")
    assert not mod._is_public_path("backend/README.md")
    assert mod._is_public_path("README.md")


def test_collect_skips_unlisted_markdown() -> None:
    mod = _load()
    picked = mod.collect(ROOT)
    assert "backend/app/main.py" in picked
    assert [name for name in picked if name.lower().endswith(".md")] == []
    assert "README.md" not in picked
