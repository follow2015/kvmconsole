from pathlib import Path

import pytest

from tests.release_assets import dev_ci_workflow


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中（公开仓用 publish/ci.yml）",
)
def test_ci_workflow_uses_no_unavailable_marketplace_actions() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")

    assert "uses: actions/" not in text
    assert "git -c http.extraheader" in text
    assert 'clone "${GITHUB_SERVER_URL}' in text
    assert "GITHUB_SERVER_URL" in text
    assert "GITHUB_REPOSITORY" in text
    assert "GITHUB_TOKEN" in text
    assert "python3.14" in text
    assert "deadsnakes" in text
    assert (
        "GRANT SELECT,INSERT,UPDATE,DELETE ON t_instance,t_instance_spec,"
        "t_instance_placement,t_instance_status" in text
    )
    assert "go1.27.4.linux-amd64.tar.gz" in text
    assert "libvirt-dev" in text
    assert "/usr/local/go/bin/go mod verify" in text
    assert "/usr/local/go/bin/go build ./..." in text
    assert "/usr/local/go/bin/go vet ./..." in text
    assert "/usr/local/go/bin/go test -race -count=1 ./..." in text


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中（公开仓用 publish/ci.yml）",
)
def test_ci_workflow_grants_image_tables_and_pool_column() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    grant_lines = " ".join(
        line.strip()
        for line in text.splitlines()
        if "psql -d kvm_ci -v ON_ERROR_STOP=1 -c" in line and "GRANT " in line
    )
    normalized = " ".join(grant_lines.split())

    assert "GRANT SELECT,INSERT,UPDATE ON t_node_allocation,t_image_use TO kvm_ci_app" in normalized
    assert (
        "GRANT SELECT,INSERT,UPDATE,DELETE ON t_image,t_system_setting,t_image_replica "
        "TO kvm_ci_app" in normalized
    )
    assert "GRANT UPDATE (image_pool) ON t_node TO kvm_ci_app" in normalized
    assert "GRANT SELECT,UPDATE ON t_image TO kvm_ci_system" in normalized
    assert "GRANT SELECT,INSERT,UPDATE,DELETE ON t_image_replica TO kvm_ci_system" in normalized
    assert "GRANT SELECT ON t_system_setting TO kvm_ci_system" in normalized


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中（公开仓用 publish/ci.yml）",
)
def test_ci_workflow_downloads_go_directly_with_retry_and_checksum() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")

    assert "curl --fail --location --silent --show-error" in text
    assert "--retry 5" in text
    assert "--connect-timeout 15" in text
    assert "--max-time 300" in text
    assert "GOPROXY=https://goproxy.cn,direct" in text
    assert "https://dl.google.com/go/go1.27.4.linux-amd64.tar.gz" in text
    assert "go1.27.4.linux-amd64.tar.gz -o /tmp/go1.27.4.linux-amd64.tar.gz" in text
    assert "sha256sum --check" in text
    assert "7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840" in text


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中（公开仓用 publish/ci.yml）",
)
def test_ci_workflow_drops_database_outside_transaction_block() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")

    assert 'psql -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS kvm_ci WITH (FORCE)"' in text
    assert "DROP DATABASE IF EXISTS kvm_ci WITH (FORCE);" not in text
