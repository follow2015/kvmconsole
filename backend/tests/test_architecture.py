"""架构边界门禁：service/API 零直查、仓储名唯一、资源路由鉴权覆盖。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests import repo_source

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_QUERY_CALLS = {"select", "execute", "query"}
SESSION_NAMES = {"db", "session", "conn"}
SESSION_METHODS = {"get", "add", "delete", "commit", "refresh", "flush", "merge", "rollback"}
EXEMPT_ENDPOINTS = {"routes.py::login", "routes.py::refresh", "routes.py::image_blob"}
AUTH_DEPENDENCIES = {"current_identity"}
IDENTITY_ALIASES = {"Identity"}


def _direct_query_hits(tree: ast.Module) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "select" for alias in node.names):
            hits.append(f"L{node.lineno}: import select")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in FORBIDDEN_QUERY_CALLS:
            hits.append(f"L{node.lineno}: {func.id}()")
        if isinstance(func, ast.Attribute):
            is_session = isinstance(func.value, ast.Name) and func.value.id in SESSION_NAMES
            if func.attr in FORBIDDEN_QUERY_CALLS or (is_session and func.attr in SESSION_METHODS):
                prefix = f"{func.value.id}." if is_session else "."
                hits.append(f"L{node.lineno}: {prefix}{func.attr}()")
    return hits


def test_direct_query_detector_self_check() -> None:
    bad = ast.parse(
        "async def f(db):\n"
        "    await db.get(Node, 1)\n"
        "    db.add(node)\n"
        "    await db.commit()\n"
        "    return await db.execute(select(Node))\n"
    )
    hits = _direct_query_hits(bad)
    for needle in ("db.get()", "db.add()", "db.commit()", "db.execute()", "select()"):
        assert any(needle in hit for hit in hits), f"直查检测器漏判 {needle}"

    ok = ast.parse(
        "@router.get('/x')\nasync def f(db):\n    return await NodeRepository(db).get(1)\n"
    )
    assert not _direct_query_hits(ok), "直查检测器误报仓储方法"


@pytest.mark.parametrize("layer", ["services", "api"])
def test_no_direct_query_outside_persistence(layer: str) -> None:
    violations: dict[str, list[str]] = {}
    for path in repo_source.source_files(f"app/{layer}"):
        rel = path.relative_to(ROOT).as_posix()
        hits = _direct_query_hits(ast.parse(repo_source.read(rel), filename=rel))
        if hits:
            violations[rel] = hits
    assert not violations, f"{layer} 层出现直查（查询只允许在 persistence/）：{violations}"


def test_repository_names_unique() -> None:
    names: dict[str, str] = {}
    for path in repo_source.source_files("app/persistence"):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(repo_source.read(rel), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Repository"):
                assert node.name not in names, f"仓储类名重复：{names[node.name]} 与 {rel}"
                names[node.name] = rel
    assert len(names) >= 5, "仓储类名扫描面被改窄"


def _expr_has_identity(expr: ast.AST | None) -> bool:
    if expr is None:
        return False
    if isinstance(expr, ast.Name) and expr.id in IDENTITY_ALIASES:
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "Depends"
        and expr.args
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in AUTH_DEPENDENCIES
    ):
        return True
    if (
        isinstance(expr, ast.Subscript)
        and isinstance(expr.value, ast.Name)
        and expr.value.id == "Annotated"
    ):
        meta = expr.slice
        elements = meta.elts if isinstance(meta, ast.Tuple) else [meta]
        return any(_expr_has_identity(element) for element in elements)
    return False


def _has_identity(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    args = node.args
    parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg:
        parameters.append(args.vararg)
    if args.kwarg:
        parameters.append(args.kwarg)
    if any(_expr_has_identity(arg.annotation) for arg in parameters):
        return True
    defaults = [*args.defaults, *[d for d in args.kw_defaults if d is not None]]
    return any(_expr_has_identity(default) for default in defaults)


def test_auth_dependency_detector_self_check() -> None:
    fake = ast.parse(
        "async def fake():\n    '''current_identity Identity 只是文档字符串'''\n    return 1\n"
    ).body[0]
    assert not _has_identity(fake), "文档字符串被误判为鉴权依赖"

    real = ast.parse(
        "async def real(user: Annotated[tuple, Depends(current_identity)]):\n    return 1\n"
    ).body[0]
    assert _has_identity(real), "Depends(current_identity) 未被识别"

    alias = ast.parse("async def real(identity: Identity):\n    return 1\n").body[0]
    assert _has_identity(alias), "Identity 别名未被识别"

    body_only = ast.parse(
        "async def fake():\n    identity: Identity\n    return Depends(current_identity)\n"
    ).body[0]
    assert not _has_identity(body_only), "函数体中的鉴权标识符被误判为签名依赖"


def test_api_permission_coverage() -> None:
    missing: list[str] = []
    route_count = 0
    for path in repo_source.source_files("app/api"):
        rel = path.relative_to(ROOT).as_posix()
        if path.stem == "__init__":
            continue
        tree = ast.parse(repo_source.read(rel), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            is_route = any(
                isinstance(deco, ast.Call)
                and isinstance(deco.func, ast.Attribute)
                and deco.func.attr in {"get", "post", "put", "patch", "delete"}
                for deco in node.decorator_list
            )
            if not is_route:
                continue
            route_count += 1
            key = f"{Path(rel).name}::{node.name}"
            if key in EXEMPT_ENDPOINTS:
                continue
            if not _has_identity(node):
                missing.append(key)
    assert route_count >= 10, f"路由扫描面被改窄：仅 {route_count} 条"
    assert not missing, f"资源级路由缺少鉴权依赖：{missing}"
