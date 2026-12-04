"""重写边界门禁：归档隔离、依赖完整和 Python 基线。"""

import ast
import importlib
import json
import sys
from pathlib import Path
import pytest
from tests import repo_source
from tests.release_assets import dev_only_tree

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]


def test_python_baseline():
    assert sys.version_info[:2] == (3, 14)


def test_all_active_modules_import():
    for path in repo_source.source_files("app"):
        parts = path.relative_to(ROOT).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        importlib.import_module(".".join(parts))


def test_archive_is_not_runtime_dependency():
    forbidden = {"archive", "celery", "redis"}
    for path in repo_source.source_files("app"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not any(n.split(".")[0] in forbidden for n in names), path


@pytest.mark.skipif(not dev_only_tree(), reason="pending 门禁引用的归档不在公开快照中")
def test_guardrail_transition_is_explicit():
    manifest = json.loads((ROOT / "guardrails.json").read_text())
    for item in manifest["pending"]:
        assert item["reconnect_phase"]
        assert item["reason"]
        assert (ROOT.parent / item["path"]).is_file()
    active = {p.name for p in (ROOT / "tests").glob("test_*.py")}
    assert active == set(manifest["active_tests"])


@pytest.mark.skipif(
    not dev_only_tree(), reason="发布树 OpenAPI 剥离了注释与描述，逐字节比对只适用于开发仓"
)
def test_contract_snapshot_matches_code():
    from scripts.export_openapi import export_spec

    assert json.loads((ROOT / "openapi.json").read_text()) == export_spec()


def test_contract_shape_lower_bounds():
    from scripts.check_openapi import shape_errors

    empty = {"paths": {}, "components": {"schemas": {}}}
    assert shape_errors(empty), "空契约未被防缩水下界拦住"

    boundary = {
        "paths": {f"/p{i}": {} for i in range(10)},
        "components": {"schemas": {f"S{i}": {} for i in range(15)}},
    }
    assert not shape_errors(boundary), "边界值被误判为缩水"

    narrow_paths = {
        "paths": {f"/p{i}": {} for i in range(9)},
        "components": {"schemas": {f"S{i}": {} for i in range(15)}},
    }
    assert shape_errors(narrow_paths), "paths 少于 10 未被拦住"

    narrow_schemas = {
        "paths": {f"/p{i}": {} for i in range(10)},
        "components": {"schemas": {f"S{i}": {} for i in range(14)}},
    }
    assert shape_errors(narrow_schemas), "schemas 少于 15 未被拦住"

    assert not shape_errors(json.loads((ROOT / "openapi.json").read_text())), "当前快照未达下界"
