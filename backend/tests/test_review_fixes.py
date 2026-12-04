from pathlib import Path

import pytest

from tests.release_assets import dev_ci_workflow


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.mark.skipif(not dev_ci_workflow(), reason="自建 Gitea CI 工作流不在公开快照中")
def test_ci_bootstrap_is_repeatable_and_privileged_enough() -> None:
    workflow = (_root() / ".gitea" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert "DROP DATABASE IF EXISTS kvm_ci" in workflow
    assert "DROP ROLE IF EXISTS kvm_ci_migrate" in workflow
    assert "CREATE ROLE kvm_ci_migrate LOGIN CREATEROLE BYPASSRLS NOSUPERUSER" in workflow
    assert "KVM_SYSTEM_TEST_ROLE='kvm_ci_system'" in workflow
    assert (
        "KVM_SYSTEM_TEST_URL='postgresql+psycopg:///kvm_ci?options=-c%20role%3Dkvm_ci_system'"
        in workflow
    )
    assert "GRANT kvm_system TO kvm_ci_system" in workflow


def test_db_grants_sql_drops_tenant_project_delete() -> None:
    grants = (_root() / "backend" / "scripts" / "db_grants.sql").read_text(encoding="utf-8")

    assert "GRANT SELECT, INSERT, UPDATE ON t_tenant, t_project" in grants
    assert "DELETE ON t_tenant, t_project" not in grants


def test_listener_entrypoints_handle_sigterm() -> None:
    scripts = _root() / "backend" / "scripts"
    for name in ("run_enrollment_listener.py", "run_report_listener.py"):
        text = (scripts / name).read_text(encoding="utf-8")
        assert "add_signal_handler" in text, name
        assert "signal.SIGTERM" in text, name
