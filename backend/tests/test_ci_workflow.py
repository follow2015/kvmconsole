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
