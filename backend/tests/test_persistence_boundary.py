"""No runtime connections outside the transaction boundary, including aliases."""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke
ROOT = Path(__file__).resolve().parents[1]


def violations(source):
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bad.extend(a.name for a in node.names if a.name.split(".")[0] in {"psycopg", "asyncpg"})
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in {"psycopg", "asyncpg"}:
                bad.append(node.module)
            if node.module.startswith("sqlalchemy"):
                bad.extend(
                    a.name
                    for a in node.names
                    if a.name
                    in {
                        "create_engine",
                        "create_async_engine",
                        "Session",
                        "AsyncSession",
                        "sessionmaker",
                        "async_sessionmaker",
                    }
                )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr
            in {
                "create_engine",
                "create_async_engine",
                "sessionmaker",
                "async_sessionmaker",
                "Session",
                "AsyncSession",
            }
        ):
            bad.append(node.func.attr)
    return bad


def test_connection_boundary():
    for path in (ROOT / "app").rglob("*.py"):
        if path == ROOT / "app/persistence/database.py":
            continue
        assert not violations(path.read_text()), path


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy.ext.asyncio import create_async_engine as factory",
        "import psycopg as driver",
        "from psycopg import connect as factory",
        'import sqlalchemy as sa\nsa.create_engine("url")',
    ],
)
def test_detector_rejects_bypasses(source):
    assert violations(source)
