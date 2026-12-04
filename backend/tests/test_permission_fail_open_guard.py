"""鉴权故障路径不得静默放行：结构守卫 + 判据正反样本。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests import repo_source

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]
ROUTES = "app/api/routes.py"
AUTH_SERVICE = "app/services/auth.py"


def _function(tree: ast.AST, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _method(tree: ast.AST, class_name: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    cls = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )
    fn = _function(cls, name)
    assert fn is not None, f"{class_name}.{name} 缺失（判据失明）"
    return fn


def _returns_none(func: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(func)
        if isinstance(node, ast.Return)
        and (
            node.value is None or isinstance(node.value, ast.Constant) and node.value.value is None
        )
    ]


def _raises_unauthorized(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
            continue
        if isinstance(node.exc.func, ast.Name) and node.exc.func.id == "unauthorized":
            return True
    return False


def test_auth_resolution_never_fails_open() -> None:
    fn = _function(ast.parse(repo_source.read(ROUTES)), "current_identity")
    assert fn is not None, f"{ROUTES} 缺少 current_identity（判据失明）"
    assert not _returns_none(fn), f"current_identity 出现 return None：L{_returns_none(fn)}"
    assert _raises_unauthorized(fn), "current_identity 缺少显式拒绝路径"


def test_authentication_rejects_invalid_session() -> None:
    tree = ast.parse(repo_source.read(AUTH_SERVICE))
    authenticate = _method(tree, "AuthService", "authenticate")
    assert _raises_unauthorized(authenticate), "无效 session 未显式 raise unauthorized()"


def test_refresh_rejects_replay_after_commit() -> None:
    tree = ast.parse(repo_source.read(AUTH_SERVICE))
    refresh = _method(tree, "AuthService", "refresh")
    assert _raises_unauthorized(refresh), "refresh replay 未显式 raise unauthorized()"


def test_fail_open_predicates_have_teeth() -> None:
    bad = ast.parse("async def f():\n    return None\n")
    good = ast.parse("async def f():\n    raise unauthorized()\n")
    assert _returns_none(bad.body[0]), "return None 判据漏报"
    bare = ast.parse("async def f():\n    return\n")
    assert _returns_none(bare.body[0]), "裸 return 判据漏报"
    assert not _returns_none(good.body[0]), "显式拒绝被误判为 fail-open"
    assert _raises_unauthorized(good.body[0]), "raise unauthorized 判据漏报"
    assert not _raises_unauthorized(bad.body[0]), "return None 被误判为显式拒绝"
