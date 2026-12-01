"""Executable HTTP auth and SQL-layer boundaries, including detector counterexamples."""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]


def direct_sql(source):
    forbidden = {
        "select",
        "execute",
        "query",
        "scalar",
        "scalars",
        "add",
        "add_all",
        "get",
        "delete",
        "commit",
        "flush",
        "rollback",
        "refresh",
        "merge",
    }
    hits = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("sqlalchemy")
        ):
            hits.append(node.lineno)
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in {"session", "db", "conn"}
                and func.attr in forbidden
            ):
                hits.append(node.lineno)
    return hits


def test_routes_and_services_do_not_issue_sql():
    for folder in ("api", "services"):
        files = list((ROOT / "app" / folder).rglob("*.py"))
        assert len(files) >= 2
        for path in files:
            assert not direct_sql(path.read_text()), path


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy import select as query",
        "async def f(session):\n await session.execute(query)",
        "def f(db):\n db.add(record)",
    ],
)
def test_direct_sql_detector_self_check(source):
    assert direct_sql(source)


def test_only_auth_lifecycle_is_public_and_resource_routes_have_dependency():
    from app.main import app
    from app.api.routes import router
    from fastapi.routing import APIRoute

    public = {"/healthz", "/api/v1/auth/login", "/api/v1/auth/refresh"}
    resources = []
    for route in router.routes:
        if not isinstance(route, APIRoute) or route.path in public:
            continue
        assert route.path in app.openapi()["paths"]
        resources.append(route.path)
        calls = {
            dependency.call.__name__
            for dependency in route.dependant.dependencies
            if dependency.call is not None
        }
        assert "current_identity" in calls, route.path
    assert len(resources) >= 3
