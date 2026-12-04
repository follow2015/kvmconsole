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
    assert "/usr/local/go/bin/go build -o bin/kvm-agent ./cmd/kvm-agent" in text
    assert 'export KVM_GO_AGENT="$(realpath ../agent/bin/kvm-agent)"' in text
    assert "/usr/local/go/bin/go vet ./..." in text
    assert "/usr/local/go/bin/go test -race -count=1 ./..." in text
    assert "test -x ../agent/bin/kvm-agent" in text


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


def test_go_agent_wire_test_fails_closed_when_binary_required() -> None:
    source = (Path(__file__).resolve().parent / "test_report_listener.py").read_text(
        encoding="utf-8"
    )
    assert "KVM_GATE_SCOPE" in source, "wire 测试缺少 full 门禁感知"
    assert "pytest.fail" in source, "wire 测试在二进制缺失时没有 fail-closed 分支"
    assert "KVM_GO_AGENT" in source, "wire 测试未从环境读取 agent 路径"


@pytest.mark.skipif(
    not dev_ci_workflow(),
    reason="自建 Gitea CI 工作流不在公开发布快照中（公开仓用 publish/ci.yml）",
)
def test_ci_builds_go_agent_before_db_gate() -> None:
    workflow = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    build_at = text.find("go build -o bin/kvm-agent")
    guard_at = text.find("test -x ../agent/bin/kvm-agent")
    export_at = text.find("export KVM_GO_AGENT")
    assert build_at > 0
    assert guard_at > 0
    assert export_at > 0
    assert build_at < guard_at < export_at, "必须先编译、再校验、最后注入 agent 路径"
