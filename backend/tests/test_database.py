"""Real PostgreSQL integration; make check-db requires a disposable migrated database."""

import os
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.persistence.database import TenantDatabase


@pytest.fixture
async def database():
    url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("KVM_TEST_DATABASE_URL is required for the database gate")
        pytest.skip("PostgreSQL integration runs through make check-db")
    db = TenantDatabase(url, pool_size=1)
    yield db
    await db.close()


async def test_rls_and_pool_transaction_cleanup(database):
    a, b = uuid4(), uuid4()
    async with database.transaction(a) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"), {"id": a, "name": str(a)}
        )
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'first')"),
            {"id": uuid4(), "tenant": a},
        )
    async with database.transaction(b) as session:
        assert (await session.execute(text("SELECT id FROM t_tenant"))).all() == []
        assert (await session.execute(text("SELECT id FROM t_project"))).all() == []
        assert (
            await session.execute(
                text("UPDATE t_project SET name='stolen' WHERE tenant_id=:id RETURNING id"),
                {"id": a},
            )
        ).all() == []
    with pytest.raises(DBAPIError, match="row-level security"):
        async with database.transaction(b) as session:
            await session.execute(
                text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'illegal')"),
                {"id": uuid4(), "tenant": a},
            )
    async with database.transaction(a) as session:
        assert (await session.execute(text("SELECT name FROM t_project"))).scalar_one() == "first"
    raw_url = os.environ["KVM_TEST_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    async with await psycopg.AsyncConnection.connect(raw_url) as conn:
        await conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(a),))
        await conn.commit()
        rows = await (await conn.execute("SELECT id FROM t_project")).fetchall()
        assert rows == []
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            await conn.execute("INSERT INTO t_tenant(id,name) VALUES (%s,'no-context')", (uuid4(),))


async def test_exception_rolls_back_and_invalid_identity_rejected(database):
    tenant = uuid4()

    async def aborted_transaction():
        async with database.transaction(tenant) as session:
            await session.execute(
                text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"),
                {"id": tenant, "name": str(tenant)},
            )
            raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        await aborted_transaction()
    async with database.transaction(tenant) as session:
        assert (await session.execute(text("SELECT id FROM t_tenant"))).all() == []
    with pytest.raises(TypeError, match="UUID"):
        async with database.transaction("bad"):
            pytest.fail("invalid identity reached body")


async def test_topology_constraints(database):
    with pytest.raises(DBAPIError, match="permission denied"):
        async with database.transaction(uuid4()) as session:
            await session.execute(
                text("INSERT INTO t_region(id,code,name) VALUES (:id,'x','x')"), {"id": uuid4()}
            )


def test_schema_and_topology_invariants():
    url = os.environ.get("KVM_MIGRATION_DATABASE_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("KVM_MIGRATION_DATABASE_URL is required")
        pytest.skip("migration credentials required")
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine
    from app.persistence.models import Base

    engine = create_engine(url)
    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
        assert differences == []
        for statement, parameters in (
            (
                "INSERT INTO t_site(id,region_id,code) VALUES (:id,:region,'orphan')",
                {"id": uuid4(), "region": uuid4()},
            ),
            (
                "INSERT INTO t_node(id,site_id,agent_endpoint,status) VALUES (:id,:site,'invalid','BOGUS')",
                {"id": uuid4(), "site": uuid4()},
            ),
        ):
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.execute(text(statement), parameters)
    engine.dispose()


async def test_privileged_connection_rejected():
    url = os.environ.get("KVM_MIGRATION_DATABASE_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("migration URL required")
        pytest.skip("migration credentials required")
    db = TenantDatabase(url)
    try:
        with pytest.raises(PermissionError, match="SUPERUSER"):
            async with db.transaction(uuid4()):
                pytest.fail("privileged connection entered tenant scope")
    finally:
        await db.close()
