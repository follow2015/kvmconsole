import json
from pathlib import Path

import pytest

from app.main import app
from tests.release_assets import has


@pytest.mark.skipif(
    not (has("backend/README.md") and has("docs/plan") and has("agent")),
    reason="开发侧文档/Go scaffold 不在公开发布快照中",
)
def test_active_docs_do_not_carry_pre_p1_stale_markers() -> None:
    root = Path(__file__).resolve().parents[2]
    files = [root / "backend" / "README.md"]
    files.extend((root / "docs" / "plan").glob("*.md"))
    files.extend((root / "agent").rglob("*.go"))
    stale = (
        "NOT COMPILED",
        "Agent gRPC/protobuf 仍待接入",
        "mTLS enrollment、Worker/Provider/Agent 接入",
        "证书身份服务尚未实现",
        "尚无实例 API、数据库、身份服务或 Agent",
    )
    for path in files:
        text = path.read_text(encoding="utf-8")
        for marker in stale:
            assert marker not in text, f"{path}: {marker}"


def test_api_version_matches_release_version() -> None:
    root = Path(__file__).resolve().parents[2]
    openapi = json.loads((root / "backend" / "openapi.json").read_text(encoding="utf-8"))

    assert app.version == "0.1.0"
    assert openapi["info"]["version"] == "0.1.0"
