"""入口守卫的判据：裸跑 pytest 必须被拦（退出码 5），走 make 必须放行。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.release_assets import dev_only_tree

pytestmark = pytest.mark.smoke

ROOT = Path(__file__).resolve().parents[1]

_TARGET = "tests/test_logging_errors.py::test_context_isolation"

EXPECTED_RC = 5


def _run_child(env_overrides: dict[str, str]) -> tuple[int, str]:
    env = os.environ.copy()
    env.pop("KVM_TEST_ENTRY", None)
    env.pop("KVM_PYTEST_DIRECT", None)
    env.update(env_overrides)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", _TARGET],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def test_bare_pytest_is_rejected_with_dedicated_exit_code():
    rc, out = _run_child({})
    assert rc == EXPECTED_RC, (
        f"裸跑 pytest 应被入口守卫拦下（rc={EXPECTED_RC}），实得 rc={rc}。\n"
        f"若这里是 0：**守卫失效且是静默的** —— 前置门禁全丢，症状却长得像正常。\n"
        f"输出尾部：\n{out[-800:]}"
    )


def test_rejection_message_tells_what_to_do():
    _rc, out = _run_child({})
    assert "make test-one" in out, (
        f"拦截信息里应给出 `make test-one F=...` 这条出路，实际输出：\n{out[-800:]}"
    )
    assert "[entry-guard]" in out


def test_make_entry_is_allowed():
    rc, out = _run_child({"KVM_TEST_ENTRY": "make"})
    assert rc == 0, f"走 make 入口应放行，实得 rc={rc}\n{out[-800:]}"


def test_ci_entry_is_allowed():
    rc, out = _run_child({"KVM_TEST_ENTRY": "ci"})
    assert rc == 0, f"CI 声明入口后应放行，实得 rc={rc}\n{out[-800:]}"


def test_explicit_direct_opt_in_is_allowed():
    rc, out = _run_child({"KVM_PYTEST_DIRECT": "1"})
    assert rc == 0, f"显式声明直调应放行，实得 rc={rc}\n{out[-800:]}"


def test_makefile_exports_the_sentinel():
    mk = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "export KVM_TEST_ENTRY ?= make" in mk, (
        "Makefile 顶部没有 `export KVM_TEST_ENTRY ?= make`；\n"
        "逐个 target 补会漏掉间接入口，那些入口一旦漏掉就会在推送时被拦下，\n"
        "而症状看起来像'测试文件坏了'。"
    )


@pytest.mark.skipif(not dev_only_tree(), reason="Gitea pre-commit hook 不在公开快照中")
def test_hook_declares_entry():
    hook = (ROOT.parent / ".gitea" / "hooks" / "pre-commit").read_text(encoding="utf-8")
    assert "make check-all" in hook, (
        "pre-commit 直接调 pytest 却未声明入口哨兵，会被守卫以退出码 5 拦下。"
    )
