from pathlib import Path

import pytest

from tests.release_assets import dev_ci_workflow, has


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中",
)
def test_ci_and_remote_gates_use_least_privilege_roles() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".gitea" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    remote = (root / "backend" / "scripts" / "check_db_remote.sh").read_text(encoding="utf-8")

    assert "LOGIN SUPERUSER" not in workflow
    assert "CREATE ROLE kvm_ci_migrate" in workflow
    assert "createdb -O kvm_ci_migrate kvm_ci" in workflow
    assert "options=-c%20role%3Dkvm_ci_migrate" in workflow
    for text in (workflow, remote):
        assert "GRANT SELECT,INSERT,UPDATE ON t_tenant,t_project TO kvm_ci_app" in text or (
            "GRANT SELECT,INSERT,UPDATE ON t_tenant,t_project TO ${TASK_ID}_app" in text
        )
        assert "GRANT SELECT,INSERT,UPDATE,DELETE ON t_tenant,t_project" not in text


@pytest.mark.skipif(
    not has("docs/ops/p1-scope.md"),
    reason="docs/ops 开发侧文档不在公开发布快照中",
)
def test_p1_scope_declares_unexposed_capabilities() -> None:
    scope = (Path(__file__).resolve().parents[2] / "docs" / "ops" / "p1-scope.md").read_text(
        encoding="utf-8"
    )

    assert "DISK" in scope
    assert "NODE" in scope
    assert "MANUAL_" in scope
    assert "202" in scope
    assert "fail-closed" in scope
    assert "allow-domain-override" in scope
