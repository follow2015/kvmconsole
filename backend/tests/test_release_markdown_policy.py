"""公开发布：md 文档默认不外发，只有逐项白名单的 README 例外。"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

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


def test_go_agent_source_is_in_snapshot_without_markdown() -> None:
    mod = _load()
    picked = mod.collect(ROOT)
    assert "agent/cmd/kvm-agent/main.go" in picked
    assert "agent/internal/libvirtprovider/provider.go" in picked
    assert "agent/go.mod" in picked
    assert "agent/go.sum" in picked
    assert "agent/README.md" not in picked


def test_proto_and_shell_scripts_are_in_snapshot() -> None:
    mod = _load()
    picked = mod.collect(ROOT)
    assert "proto/agent/v1/agent.proto" in picked
    assert "backend/scripts/gen_proto.sh" in picked
    assert "backend/scripts/check_db_local.sh" in picked


@pytest.mark.skipif(os.name == "nt", reason="NTFS 不保存 Unix 执行位，mode 断言仅在 POSIX 有效")
def test_stage_preserves_shell_script_exec_bit() -> None:
    import shutil
    import stat as stat_mod
    import tempfile

    mod = _load()
    names = ["backend/scripts/gen_proto.sh", "backend/scripts/check_db_local.sh"]
    with tempfile.TemporaryDirectory() as td:
        tree = Path(td) / "tree"
        staged = Path(td) / "staged"
        tree.mkdir()
        staged.mkdir()
        for name in names + ["publish/README.md", "publish/ci.yml"]:
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        mod.stage(tree, staged, names)
        for name in names:
            assert (staged / name).stat().st_mode & stat_mod.S_IXUSR, name
