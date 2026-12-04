"""Real PostgreSQL: placement, desired-set sync, observation rules and system-role confinement."""

import os
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.domain.operations import Actor, Conflict
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.instances import InstanceRepository
from app.persistence.node_sync import NodeSyncRepository
from app.schemas.node_sync import Observation


def raw_url():
    return os.environ["KVM_MIGRATION_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")


@pytest.fixture
async def world():
    system_url = os.environ.get("KVM_SYSTEM_TEST_URL")
    tenant_url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not system_url or not tenant_url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("system and tenant test URLs required")
        pytest.skip("real PostgreSQL system role required")
    tenants = TenantDatabase(tenant_url, pool_size=4)
    system = SystemDatabase(system_url, role=os.environ.get("KVM_SYSTEM_TEST_ROLE"))
    instances = InstanceRepository()
    region, site = uuid4(), uuid4()
    nodes = (uuid4(), uuid4(), uuid4())
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute(
            "INSERT INTO t_region(id,code,name) VALUES (%s,%s,'sync-tests')", (region, str(region))
        )
        await conn.execute(
            "INSERT INTO t_site(id,region_id,code) VALUES (%s,%s,'sync')", (site, region)
        )
        for node, status in zip(nodes, ("ONLINE", "ONLINE", "DRAINING"), strict=True):
            await conn.execute(
                "INSERT INTO t_node(id,site_id,agent_endpoint,status) VALUES (%s,%s,%s,%s)",
                (node, site, f"https://{node}:9443", status),
            )
        await conn.commit()
    actors = [Actor(uuid4(), "sync-test", uuid4()) for _ in range(2)]
    placed = []
    for actor in actors:
        async with tenants.transaction(actor.tenant_id) as session:
            project = uuid4()
            await session.execute(
                text("INSERT INTO t_tenant(id,name) VALUES (:id, CAST(:id AS text))"),
                {"id": actor.tenant_id},
            )
            await session.execute(
                text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'p')"),
                {"id": project, "tenant": actor.tenant_id},
            )
            ids = [await instances.create(session, actor, project, {"n": i}) for i in range(2)]
            placed.append(ids)
    yield tenants, system, instances, actors, placed, nodes
    await tenants.close()
    await system.close()


async def place(tenants, instances, actor, instance, node):
    async with tenants.transaction(actor.tenant_id) as session:
        await instances.place(session, actor, instance, node)


async def test_placement_rules(world):
    tenants, _, instances, actors, ids, nodes = world
    await place(tenants, instances, actors[0], ids[0][0], nodes[0])
    with pytest.raises(Conflict):
        await place(tenants, instances, actors[0], ids[0][0], nodes[1])
    with pytest.raises(LookupError):
        await place(tenants, instances, actors[0], ids[0][1], nodes[2])
    with pytest.raises(LookupError):
        await place(tenants, instances, actors[0], ids[1][0], nodes[0])
    with pytest.raises(LookupError):
        await place(tenants, instances, actors[0], ids[0][1], uuid4())
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        for sql in (
            "UPDATE t_instance_placement SET node_id = %s WHERE instance_id = %s",
            "DELETE FROM t_instance_placement WHERE instance_id = %s AND %s IS NOT NULL",
        ):
            with pytest.raises(psycopg.errors.CheckViolation):
                await conn.execute(
                    sql,
                    (nodes[1], ids[0][0]) if sql.startswith("UPDATE") else (ids[0][0], nodes[1]),
                )
            await conn.rollback()


async def test_desired_set_is_node_scoped_and_etag_driven(world):
    tenants, system, instances, actors, ids, nodes = world
    sync = NodeSyncRepository(system)
    await place(tenants, instances, actors[0], ids[0][0], nodes[0])
    await place(tenants, instances, actors[1], ids[1][0], nodes[0])
    await place(tenants, instances, actors[1], ids[1][1], nodes[1])
    first = await sync.sync(nodes[0], None, [])
    assert first["changed"]
    assert {i["instance_id"] for i in first["instances"]} == {str(ids[0][0]), str(ids[1][0])}
    again = await sync.sync(nodes[0], first["etag"], [])
    assert (again["changed"], again["instances"], again["etag"]) == (False, [], first["etag"])
    other = await sync.sync(nodes[1], None, [])
    assert [i["instance_id"] for i in other["instances"]] == [str(ids[1][1])]
    async with tenants.transaction(actors[0].tenant_id) as session:
        version = await session.scalar(
            text("SELECT resource_version FROM t_instance WHERE id = :id"), {"id": ids[0][0]}
        )
        await instances.update_spec(session, actors[0], ids[0][0], version, {"n": 99})
    changed = await sync.sync(nodes[0], first["etag"], [])
    assert changed["changed"]
    assert changed["etag"] != first["etag"]
    assert {i["spec"]["n"] for i in changed["instances"] if i["instance_id"] == str(ids[0][0])} == {
        99
    }


async def test_observation_rules(world):
    tenants, system, instances, actors, ids, nodes = world
    sync = NodeSyncRepository(system)
    await place(tenants, instances, actors[0], ids[0][0], nodes[0])
    await place(tenants, instances, actors[1], ids[1][0], nodes[1])
    mine, foreign, unplaced = ids[0][0], ids[1][0], ids[0][1]

    def obs(instance, generation, state="RUNNING"):
        return Observation(
            instance_id=instance, observed_generation=generation, observed_state=state
        )

    result = await sync.sync(
        nodes[0], None, [obs(mine, 1), obs(foreign, 1), obs(unplaced, 1), obs(mine, 5)]
    )
    assert (result["accepted"], result["rejected"]) == (1, 3)
    async with tenants.transaction(actors[0].tenant_id) as session:
        row = (
            await session.execute(
                text(
                    "SELECT observed_generation, observed_state FROM t_instance_status"
                    " WHERE instance_id = :id"
                ),
                {"id": mine},
            )
        ).one()
        assert tuple(row) == (1, "RUNNING")
    async with tenants.transaction(actors[1].tenant_id) as session:
        assert (
            await session.scalar(
                text("SELECT observed_generation FROM t_instance_status WHERE instance_id = :id"),
                {"id": foreign},
            )
            == 0
        )
    async with tenants.transaction(actors[0].tenant_id) as session:
        version = await session.scalar(
            text("SELECT resource_version FROM t_instance WHERE id = :id"), {"id": mine}
        )
        await instances.update_spec(session, actors[0], mine, version, {"n": 2})
    assert (await sync.sync(nodes[0], None, [obs(mine, 2, "STOPPED")]))["accepted"] == 1
    assert (await sync.sync(nodes[0], None, [obs(mine, 1)]))["rejected"] == 1


async def test_only_admitted_nodes_sync(world):
    _, system, _, _, _, nodes = world
    sync = NodeSyncRepository(system)
    await sync.sync(nodes[2], None, [])
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute("UPDATE t_node SET status='QUARANTINED' WHERE id=%s", (nodes[1],))
        await conn.commit()
    with pytest.raises(PermissionError):
        await sync.sync(nodes[1], None, [])
    with pytest.raises(PermissionError):
        await sync.sync(uuid4(), None, [])


async def test_system_role_is_confined(world):
    tenants, system, instances, actors, ids, nodes = world
    await place(tenants, instances, actors[0], ids[0][0], nodes[0])
    async with system.transaction("probe", uuid4()) as session:
        assert await session.scalar(text("SELECT count(*) FROM t_instance")) >= 2
        for sql in (
            "SELECT count(*) FROM t_project",
            "UPDATE t_instance_spec SET generation = generation",
            "UPDATE t_instance SET generation = generation",
            "INSERT INTO t_instance_placement(instance_id,tenant_id,node_id)"
            " SELECT gen_random_uuid(), gen_random_uuid(), id FROM t_node LIMIT 1",
        ):
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(text(sql))
    async with tenants.transaction(actors[0].tenant_id) as session:
        version = await session.scalar(
            text("SELECT resource_version FROM t_instance WHERE id = :id"), {"id": ids[0][1]}
        )
        assert version == 1
    async with system.transaction("probe", uuid4()) as session:
        states = set((await session.scalars(text("SELECT DISTINCT state FROM t_operation"))).all())
        assert states <= {"ACCEPTED", "RETRY_WAIT", "UNKNOWN", "RUNNING", "NEEDS_RECONCILE"}


async def test_system_database_refuses_tenant_role():
    url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("real PostgreSQL gate")
    refused = SystemDatabase(url)
    try:
        with pytest.raises(PermissionError):
            async with refused.transaction("x", uuid4()):
                pass
    finally:
        await refused.close()
