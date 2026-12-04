"""Declarative create/delete: scheduling, capacity ledger, lifecycle effects and idempotency."""

import asyncio
import json
from datetime import datetime, timedelta, UTC
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text

from app.agent import agent_pb2 as pb
from app.core.errors import BizError
from app.domain.catalog import build_registry
from app.domain.operations import Actor
from app.persistence import lifecycle as placement
from app.schemas.instances import InstanceSpecIn
from app.services.instances import InstanceService
from tests.agent_reference import AgentError
from tests.test_worker_e2e import drive, raw_url, world  # noqa: F401


TENANTS: list = []


@pytest.fixture(autouse=True)
def _retire_operations():
    yield
    if not TENANTS:
        return
    with psycopg.connect(raw_url()) as conn:
        while TENANTS:
            tenant = TENANTS.pop()
            conn.execute("DELETE FROM t_operation_fence WHERE tenant_id=%s", (tenant,))
            conn.execute("DELETE FROM t_operation WHERE tenant_id=%s", (tenant,))
        conn.commit()


def spec(name="vm1", vcpu=2) -> InstanceSpecIn:
    return InstanceSpecIn(name=name, vcpu=vcpu, memory_mb=1024, disk_gb=10, image="debian-12")


def query(sql: str, *args):
    with psycopg.connect(raw_url()) as conn:
        return conn.execute(sql, args).fetchall()


async def seed(w, role="OPERATOR", capacity=None):
    capacity = capacity or {"vcpu": 4, "memory_mb": 8192, "disk_gb": 100}
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_node SET capacity=%s::jsonb, "
            'capabilities=\'{"ready":true,"operations":["INSTANCE_CREATE"]}\'::jsonb WHERE id=%s',
            (json.dumps(capacity), w.node_id),
        )
        conn.execute("UPDATE t_node SET status='OFFLINE' WHERE id<>%s", (w.node_id,))
        conn.commit()
    TENANTS.append(w.actor.tenant_id)
    user, session_id, project = uuid4(), uuid4(), uuid4()
    async with w.tenants.transaction(w.actor.tenant_id) as session:
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:p,:t,:n)"),
            {"p": project, "t": w.actor.tenant_id, "n": project.hex},
        )
        await session.execute(
            text(
                "INSERT INTO t_user_account(id,tenant_id,username,password_hash) "
                "VALUES (:u,:t,:n,'x')"
            ),
            {"u": user, "t": w.actor.tenant_id, "n": user.hex},
        )
        await session.execute(
            text(
                "INSERT INTO t_user_session(id,tenant_id,user_id,refresh_hash,expires_at) "
                "VALUES (:s,:t,:u,'h',:e)"
            ),
            {
                "s": session_id,
                "t": w.actor.tenant_id,
                "u": user,
                "e": datetime.now(UTC) + timedelta(hours=1),
            },
        )
        await session.execute(
            text(
                "INSERT INTO t_project_membership(tenant_id,user_id,project_id,role) "
                "VALUES (:t,:u,:p,:r)"
            ),
            {"t": w.actor.tenant_id, "u": user, "p": project, "r": role},
        )
    w.service = InstanceService(w.tenants, build_registry())
    w.user = Actor(w.actor.tenant_id, str(user), uuid4())
    w.session_id, w.project = session_id, project


async def seed_viewer_on(w, instance):
    user, session_id = uuid4(), uuid4()
    async with w.tenants.transaction(w.actor.tenant_id) as session:
        for sql, params in (
            (
                "INSERT INTO t_user_account(id,tenant_id,username,password_hash) VALUES (:u,:t,:n,'x')",
                {"u": user, "t": w.actor.tenant_id, "n": user.hex},
            ),
            (
                "INSERT INTO t_user_session(id,tenant_id,user_id,refresh_hash,expires_at) "
                "VALUES (:s,:t,:u,'h',:e)",
                {
                    "s": session_id,
                    "t": w.actor.tenant_id,
                    "u": user,
                    "e": datetime.now(UTC) + timedelta(hours=1),
                },
            ),
            (
                "INSERT INTO t_project_membership(tenant_id,user_id,project_id,role) "
                "VALUES (:t,:u,:p,'VIEWER')",
                {"t": w.actor.tenant_id, "u": user, "p": w.project},
            ),
        ):
            await session.execute(text(sql), params)
    return Actor(w.actor.tenant_id, str(user), uuid4()), session_id


def used(w):
    return query(
        "SELECT vcpu_used, memory_mb_used, disk_gb_used FROM t_node_allocation WHERE node_id=%s",
        w.node_id,
    )[0]


def lifecycle(instance_id) -> str:
    return query("SELECT lifecycle FROM t_instance WHERE id=%s", instance_id)[0][0]


async def create(w, key=None, **kw):
    return await w.service.create(
        w.user,
        w.session_id,
        key or uuid4().hex,
        w.project,
        kw.get("spec", spec()),
        site_id=kw.get("site_id", query("SELECT site_id FROM t_node WHERE id=%s", w.node_id)[0][0]),
        node_id=kw.get("node_id"),
    )


async def test_create_runs_to_active_and_reserves_capacity(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    instance = accepted["instance_id"]
    assert lifecycle(instance) == "PENDING"
    assert used(world) == (2, 1024, 10)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    assert lifecycle(instance) == "ACTIVE"
    assert str(instance) in world.hypervisor.provisioned
    assert used(world) == (2, 1024, 10)


async def test_idempotent_replay_and_conflict(world):  # noqa: F811
    await seed(world)
    first = await create(world, key="same")
    again = await create(world, key="same")
    assert again == first
    assert query("SELECT count(*) FROM t_instance WHERE id=%s", first["instance_id"])[0][0] == 1
    assert used(world) == (2, 1024, 10)
    with pytest.raises(BizError) as caught:
        await create(world, key="same", spec=spec(vcpu=3))
    assert caught.value.code == 2003


async def test_concurrent_same_key_create_replays_once(world):  # noqa: F811
    await seed(world)
    before = query("SELECT use_count FROM t_image_use WHERE image_name='debian-12'")
    count = before[0][0] if before else 0
    replies = await asyncio.gather(*(create(world, key="concurrent") for _ in range(6)))
    assert all(reply == replies[0] for reply in replies)
    assert used(world) == (2, 1024, 10)
    assert (
        query("SELECT use_count FROM t_image_use WHERE image_name='debian-12'")[0][0] == count + 1
    )
    instance = replies[0]["instance_id"]
    assert query("SELECT count(*) FROM t_instance WHERE id=%s", instance)[0][0] == 1
    assert (
        query(
            "SELECT count(*) FROM t_audit_event WHERE tenant_id=%s AND resource_id=%s "
            "AND action='INSTANCE_CREATE'",
            world.actor.tenant_id,
            instance,
        )[0][0]
        == 1
    )
    assert (
        query("SELECT count(*) FROM t_operation WHERE tenant_id=%s", world.actor.tenant_id)[0][0]
        == 1
    )


async def test_concurrent_same_key_different_create_payload_conflicts(world):  # noqa: F811
    await seed(world)
    replies = await asyncio.gather(
        create(world, key="competing", spec=spec(vcpu=1)),
        create(world, key="competing", spec=spec(vcpu=3)),
        return_exceptions=True,
    )
    accepted = [reply for reply in replies if isinstance(reply, dict)]
    refused = [reply for reply in replies if isinstance(reply, BizError)]
    assert len(accepted) == len(refused) == 1
    assert refused[0].code == 2003
    assert refused[0].http_status == 409
    reserved = 1 if isinstance(replies[0], dict) else 3
    assert used(world) == (reserved, 1024, 10)


async def test_rejected_create_rolls_back_key_for_retry(world):  # noqa: F811
    await seed(world, capacity={"vcpu": 1, "memory_mb": 8192, "disk_gb": 100})
    with pytest.raises(BizError) as caught:
        await create(world, key="retry-after-capacity")
    assert caught.value.code == 4002
    assert (
        query(
            "SELECT count(*) FROM t_idempotency_request WHERE tenant_id=%s AND key=%s",
            world.actor.tenant_id,
            "retry-after-capacity",
        )[0][0]
        == 0
    )
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_node SET capacity=%s::jsonb WHERE id=%s",
            (json.dumps({"vcpu": 4, "memory_mb": 8192, "disk_gb": 100}), world.node_id),
        )
        conn.commit()
    accepted = await create(world, key="retry-after-capacity")
    assert accepted["instance_id"]
    assert used(world) == (2, 1024, 10)


async def test_create_and_power_compete_for_one_tenant_key(world):  # noqa: F811
    await seed(world)
    original = await create(world)
    await drive(world, original["operation_id"], {"SUCCEEDED"})
    replies = await asyncio.gather(
        create(world, key="cross-operation"),
        world.service.operate(
            world.user,
            world.session_id,
            "cross-operation",
            original["instance_id"],
            "INSTANCE_STOP",
        ),
        return_exceptions=True,
    )
    accepted = [reply for reply in replies if isinstance(reply, dict)]
    refused = [reply for reply in replies if isinstance(reply, BizError)]
    assert len(accepted) == len(refused) == 1
    assert refused[0].code == 2003
    assert used(world) == ((4, 2048, 20) if isinstance(replies[0], dict) else (2, 1024, 10))


async def test_concurrent_creates_never_overcommit(world):  # noqa: F811
    await seed(world)
    results = await asyncio.gather(
        *(create(world, spec=spec(name=f"vm{i}")) for i in range(4)), return_exceptions=True
    )
    accepted = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, BizError)]
    assert len(accepted) == 2
    assert len(refused) == 2
    assert {r.code for r in refused} == {4002}
    assert used(world)[0] == 4
    assert (
        query(
            "SELECT count(*) FROM t_instance WHERE tenant_id=%s AND lifecycle='PENDING'",
            world.actor.tenant_id,
        )[0][0]
        == 2
    )


async def test_failed_create_releases_capacity(world):  # noqa: F811
    await seed(world)

    async def refuse(request, hypervisor):
        raise AgentError(pb.ERROR_CLASS_PERMANENT, "no such image")

    world.host.agent.behaviors["INSTANCE_CREATE"] = refuse
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"FAILED"})
    assert lifecycle(accepted["instance_id"]) == "DELETED"
    assert used(world) == (0, 0, 0)


async def test_unknown_create_keeps_the_reservation(world):  # noqa: F811
    await seed(world)

    async def explode(request, hypervisor):
        raise RuntimeError("agent lost the hypervisor mid-call")

    world.host.agent.behaviors["INSTANCE_CREATE"] = explode
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"UNKNOWN", "NEEDS_RECONCILE"})
    assert lifecycle(accepted["instance_id"]) == "PENDING"
    assert used(world) == (2, 1024, 10)


async def test_delete_releases_capacity_and_leaves_desired_set(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    instance = accepted["instance_id"]
    removal = await world.service.delete(world.user, world.session_id, uuid4().hex, instance)
    assert lifecycle(instance) == "DELETING"
    await drive(world, removal["operation_id"], {"SUCCEEDED"})
    assert lifecycle(instance) == "DELETED"
    assert str(instance) not in world.hypervisor.provisioned
    assert used(world) == (0, 0, 0)
    with pytest.raises(BizError) as caught:
        await world.service.delete(world.user, world.session_id, uuid4().hex, instance)
    assert caught.value.code == 3002


async def test_failed_delete_returns_to_active(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})

    async def refuse(request, hypervisor):
        raise AgentError(pb.ERROR_CLASS_PERMANENT, "volume busy")

    world.host.agent.behaviors["INSTANCE_DELETE"] = refuse
    removal = await world.service.delete(
        world.user, world.session_id, uuid4().hex, accepted["instance_id"]
    )
    await drive(world, removal["operation_id"], {"FAILED"})
    assert lifecycle(accepted["instance_id"]) == "ACTIVE"
    assert used(world) == (2, 1024, 10)


async def test_pending_instance_cannot_be_deleted_and_viewer_cannot_create(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    with pytest.raises(BizError) as caught:
        await world.service.delete(
            world.user, world.session_id, uuid4().hex, accepted["instance_id"]
        )
    assert caught.value.code in {3002, 3014}
    await seed(world, role="VIEWER")
    with pytest.raises(BizError) as denied:
        await create(world)
    assert denied.value.code == 1003


async def test_no_online_node_is_refused(world):  # noqa: F811
    await seed(world, capacity={"vcpu": 1, "memory_mb": 512, "disk_gb": 5})
    with pytest.raises(BizError) as caught:
        await create(world)
    assert caught.value.code == 4002
    assert (
        query(
            "SELECT count(*) FROM t_instance WHERE tenant_id=%s AND lifecycle='PENDING'",
            world.actor.tenant_id,
        )[0][0]
        == 0
    )


async def test_creation_is_scoped_to_requested_site_and_node(world):  # noqa: F811
    await seed(world)
    site = query("SELECT site_id FROM t_node WHERE id=%s", world.node_id)[0][0]
    for target in ({"site_id": uuid4()}, {"site_id": site, "node_id": uuid4()}):
        with pytest.raises(BizError) as caught:
            await create(world, **target)
        assert caught.value.code == 4002
    accepted = await create(world, site_id=site, node_id=world.node_id)
    assert str(
        query(
            "SELECT node_id FROM t_instance_placement WHERE instance_id=%s", accepted["instance_id"]
        )[0][0]
    ) == str(world.node_id)


@pytest.mark.parametrize("disabled", ["site", "region"])
async def test_creation_rejects_disabled_topology(world, disabled):  # noqa: F811
    await seed(world)
    site, region = query(
        "SELECT s.id,s.region_id FROM t_site s JOIN t_node n ON n.site_id=s.id WHERE n.id=%s",
        world.node_id,
    )[0]
    table, identity = ("t_site", site) if disabled == "site" else ("t_region", region)
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute(
            sql.SQL("UPDATE {} SET status='DISABLED' WHERE id=%s").format(sql.Identifier(table)),
            (identity,),
        )
    with pytest.raises(BizError) as caught:
        await create(world, site_id=site)
    assert caught.value.code == 4002


async def test_idempotency_binds_site_and_node_selection(world):  # noqa: F811
    await seed(world)
    first = await create(world, key="placement")
    assert first == await create(world, key="placement")
    for change in ({"site_id": uuid4()}, {"node_id": world.node_id}):
        with pytest.raises(BizError) as caught:
            await create(world, key="placement", **change)
        assert caught.value.code == 2003


@pytest.mark.parametrize("status", ["DRAINING", "QUARANTINED", "OFFLINE", "ENROLLING"])
async def test_scheduler_rechecks_node_status_after_candidate_read(world, monkeypatch, status):  # noqa: F811
    await seed(world)
    original = placement._locked_node

    async def change_then_lock(session, node_id):
        async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
            await conn.execute("UPDATE t_node SET status=%s WHERE id=%s", (status, node_id))
        return await original(session, node_id)

    monkeypatch.setattr(placement, "_locked_node", change_then_lock)
    with pytest.raises(BizError) as caught:
        await create(world)
    assert caught.value.code == 4002
    assert (
        query(
            "SELECT count(*) FROM t_instance WHERE tenant_id=%s AND lifecycle='PENDING'",
            world.actor.tenant_id,
        )[0][0]
        == 0
    )
    assert (
        query("SELECT count(*) FROM t_node_allocation WHERE node_id=%s", world.node_id)[0][0] == 0
    )


async def test_scheduler_rechecks_topology_after_candidate_read(world, monkeypatch):  # noqa: F811
    await seed(world)
    site = query("SELECT site_id FROM t_node WHERE id=%s", world.node_id)[0][0]
    region = query("SELECT region_id FROM t_site WHERE id=%s", site)[0][0]

    original = placement._locked_node
    for table, identity in (("t_site", site), ("t_region", region)):

        async def change_then_lock(session, node_id, _table=table, _identity=identity):
            async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
                await conn.execute(
                    sql.SQL("UPDATE {} SET status='DISABLED' WHERE id=%s").format(
                        sql.Identifier(_table)
                    ),
                    (_identity,),
                )
            return await original(session, node_id)

        monkeypatch.setattr(placement, "_locked_node", change_then_lock)
        with pytest.raises(BizError) as caught:
            await create(world)
        assert caught.value.code == 4002
        assert (
            query(
                "SELECT count(*) FROM t_instance WHERE tenant_id=%s AND lifecycle='PENDING'",
                world.actor.tenant_id,
            )[0][0]
            == 0
        )
        async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
            await conn.execute(
                sql.SQL("UPDATE {} SET status='ACTIVE' WHERE id=%s").format(sql.Identifier(table)),
                (identity,),
            )
    monkeypatch.setattr(placement, "_locked_node", original)


async def test_scheduler_rechecks_capacity_after_candidate_read(world, monkeypatch):  # noqa: F811
    await seed(world)
    original = placement._locked_node

    async def shrink_then_lock(session, node_id):
        async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
            await conn.execute(
                "UPDATE t_node SET capacity=%s::jsonb WHERE id=%s",
                (json.dumps({"vcpu": 1, "memory_mb": 512, "disk_gb": 5}), node_id),
            )
        return await original(session, node_id)

    monkeypatch.setattr(placement, "_locked_node", shrink_then_lock)
    with pytest.raises(BizError) as caught:
        await create(world)
    assert caught.value.code == 4002
    assert (
        query("SELECT count(*) FROM t_node_allocation WHERE node_id=%s", world.node_id)[0][0] == 0
    )


async def test_node_admission_lock_blocks_admin_changes_until_commit(world, monkeypatch):  # noqa: F811
    await seed(world)
    original = placement._locked_allocation

    async def check_node_lock(session, node_id):
        async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
            await conn.execute("SET LOCAL lock_timeout='100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                await conn.execute("UPDATE t_node SET status='DRAINING' WHERE id=%s", (node_id,))
            await conn.rollback()
        return await original(session, node_id)

    monkeypatch.setattr(placement, "_locked_allocation", check_node_lock)
    accepted = await create(world)
    assert accepted["instance_id"]
    assert used(world) == (2, 1024, 10)
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute("SET LOCAL lock_timeout='1s'")
        await conn.execute("UPDATE t_node SET status='DRAINING' WHERE id=%s", (world.node_id,))


async def test_power_operations_run_on_active_instances_only(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    instance = accepted["instance_id"]
    with pytest.raises(BizError) as early:
        await world.service.operate(
            world.user, world.session_id, uuid4().hex, instance, "INSTANCE_STOP"
        )
    assert early.value.code in {3002, 3014}
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    for kind, power in (("INSTANCE_STOP", "stopped"), ("INSTANCE_START", "running")):
        key = uuid4().hex
        first = await world.service.operate(world.user, world.session_id, key, instance, kind)
        again = await world.service.operate(world.user, world.session_id, key, instance, kind)
        assert again == first
        _, _, result = await drive(world, first["operation_id"], {"SUCCEEDED"})
        assert result == {"power": power}
    assert lifecycle(instance) == "ACTIVE"
    assert used(world) == (2, 1024, 10)


async def test_power_operation_requires_operator_and_known_instance(world):  # noqa: F811
    await seed(world)
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    with pytest.raises(BizError) as missing:
        await world.service.operate(
            world.user, world.session_id, uuid4().hex, uuid4(), "INSTANCE_START"
        )
    assert missing.value.code == 3001
    instance = accepted["instance_id"]
    other = await seed_viewer_on(world, instance)
    with pytest.raises(BizError) as denied:
        await world.service.operate(*other, uuid4().hex, instance, "INSTANCE_REBOOT")
    assert denied.value.code == 1003
