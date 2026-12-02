from pathlib import Path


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
