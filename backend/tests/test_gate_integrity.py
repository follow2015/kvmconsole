"""元守卫：关键门禁不能被删空、摘 smoke、改窄覆盖面或断开接线。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests import repo_source

DEV_MARKER = Path(__file__).resolve().parents[2] / "scripts" / "sync_to_deploy.py"
pytestmark = [
    pytest.mark.smoke,
    pytest.mark.skipif(not DEV_MARKER.is_file(), reason="开发树专属门禁：公开快照缺少发布脚本"),
]

ROOT = Path(__file__).resolve().parents[1]

CRITICAL_GATES: list[tuple[str, str]] = [
    ("tests/test_architecture.py", "def test_api_permission_coverage"),
    ("tests/test_code_safety.py", "def test_no_duplicate_api_routes"),
    ("tests/test_foundation_boundary.py", "def test_guardrail_transition_is_explicit"),
    ("tests/test_gate_integrity.py", "def test_critical_gates_exist_and_wired"),
    ("tests/test_permission_fail_open_guard.py", "def test_auth_resolution_never_fails_open"),
    ("tests/test_logging_guard.py", "def test_no_print_in_app"),
    ("tests/test_logging_errors.py", "def test_json_formatter_includes_context_and_redacts"),
    (
        "tests/test_pytest_entry_guard.py",
        "def test_bare_pytest_is_rejected_with_dedicated_exit_code",
    ),
    ("tests/test_persistence_boundary.py", "def test_connection_boundary"),
    ("tests/test_tokens.py", "def test_token_validation_and_secret_strength"),
    ("tests/test_operation_contracts.py", "def test_incomplete_contract_rejected"),
    (
        "tests/test_node_certificates.py",
        "def test_csr_extensions_never_control_identity_or_ca_capability",
    ),
    (
        "tests/test_auth_boundary.py",
        "def test_only_auth_lifecycle_is_public_and_resource_routes_have_dependency",
    ),
    ("tests/test_agent_proto_drift.py", "def test_generated_stubs_are_current"),
]


def test_critical_gates_exist_and_wired() -> None:
    assert len(CRITICAL_GATES) >= 14, "关键门禁登记表被改窄（下界 14）"
    for rel, signature in CRITICAL_GATES:
        path = ROOT / rel
        assert path.exists(), f"关键门禁缺失：{rel}"
        text = path.read_text(encoding="utf-8")
        assert text.strip(), f"关键门禁被清空：{rel}"
        assert signature in text, f"关键门禁判据被移除：{rel}（缺少 {signature}）"
        assert "pytest.mark.smoke" in text, f"关键门禁未接入 smoke 快层：{rel}"


def test_repo_source_coverage_and_cache() -> None:
    listed = repo_source.source_files("app")
    raw = tuple(
        sorted(path for path in (ROOT / "app").rglob("*.py") if "__pycache__" not in path.parts)
    )
    assert listed == raw, "repo_source 覆盖面与裸 rglob 不一致"

    repo_source.clear_cache()
    rel = "app/main.py"
    first = repo_source.read(rel)
    assert repo_source.read(rel) is first, "repo_source 读盘缓存失效"
    repo_source.clear_cache()
    assert repo_source.read(rel) is not first, "clear_cache 未真正清缓存"


def test_makefile_and_hook_wiring() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    for target in (
        "test:",
        "test-fast:",
        "check-contract:",
        "check-docs:",
        "check-secrets:",
        "check-coverage:",
        "check-all:",
        "lint:",
        "check-fmt:",
        "check-types:",
        "migrate:",
        "seed:",
        "check-db:",
        "gen-api:",
        "gen-proto:",
    ):
        assert target in makefile, f"Makefile 缺少目标 {target}"

    lines = makefile.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("check-all:"))
    recipe: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line)
    check_all = "\n".join(recipe)
    for gate in (
        "test",
        "check-contract",
        "check-secrets",
        "lint",
        "check-fmt",
        "check-types",
        "check-coverage",
    ):
        assert gate in check_all, f"check-all 未串入 {gate}（门禁可被绕过）"
    assert "export KVM_GATE_SCOPE ?= full" in makefile, "Makefile 缺少全量作用域兜底"

    hook = (ROOT.parent / ".gitea" / "hooks" / "pre-commit").read_text(encoding="utf-8")
    assert "make check-all" in hook, "Gitea pre-commit hook 未跑全量门禁"

    precommit = (ROOT.parent / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    for hook_id in ("ruff-lint", "ruff-format", "secrets-scan", "eslint-front", "typecheck-front"):
        assert f"id: {hook_id}" in precommit, f"本地 pre-commit 缺少 {hook_id}"


def test_guardrail_manifest_not_narrowed() -> None:
    manifest = json.loads((ROOT / "guardrails.json").read_text(encoding="utf-8"))
    active = set(manifest["active_tests"])
    actual = {path.name for path in (ROOT / "tests").glob("test_*.py")}
    assert active == actual, (
        f"active_tests 与实际门禁漂移：缺 {sorted(actual - active)}，多 {sorted(active - actual)}"
    )
    assert len(manifest["pending"]) >= 1, "pending 清单被清空（应保留未接回组件的明确登记）"
    for item in manifest["pending"]:
        assert item["reconnect_phase"]
        assert item["reason"]
        assert (ROOT.parent / item["path"]).is_file(), f"pending 指向的归档不存在：{item['path']}"


def test_ruff_f_rules_still_active() -> None:
    config = (ROOT.parent / ".ruff.toml").read_text(encoding="utf-8")
    assert '"F",' in config, "ruff 未启用 F 规则（F821 会静默漏检）"
    assert "ignore = []" in config, "ruff 全局 ignore 不再为空，需重新审视 F821 覆盖面"


def test_secret_scanner_self_test() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/scan_secrets.py", "--self-test"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"凭证扫描器自检失败：{result.stderr}"
