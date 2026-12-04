"""Instance creation is gated on image state and placement, and images in use cannot be deleted."""

# ruff: noqa: F811  (pytest fixtures are imported and requested by name)
import importlib.util
from pathlib import Path

import psycopg
import pytest


from app.agent import agent_pb2 as pb

from app.core.errors import BizError
from app.domain.operations import Conflict
from app.persistence.instances import InstanceRepository
from app.services.instances import InstanceService
from tests.agent_reference import AgentError
from tests.test_images import admin_world, args, upload
from tests.test_instance_lifecycle import create, query, used
from tests.test_worker_e2e import drive, raw_url, world  # noqa: F401

pytestmark = pytest.mark.smoke


def sql(statement, *params):
    with psycopg.connect(raw_url()) as conn:
        conn.execute(statement, params)
        conn.commit()


def instances(world):
    return query("SELECT count(*) FROM t_instance WHERE tenant_id=%s", world.actor.tenant_id)[0][0]


def use_count(name="debian-12"):
    rows = query("SELECT use_count FROM t_image_use WHERE image_name=%s", name)
    return rows[0][0] if rows else 0


def place(image_id, key, present=True, state="PRESENT"):
    sql(
        "INSERT INTO t_image_replica(image_id,pool_key,present,state) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT (image_id,pool_key) DO UPDATE SET present=%s, state=%s",
        image_id,
        key,
        present,
        state,
        present,
        state,
    )


async def refused(world, code):
    with pytest.raises(BizError) as caught:
        await create(world)
    assert caught.value.code == code
    return caught.value


async def test_unregistered_image_passes_unless_strict(world, tmp_path):
    await admin_world(world, tmp_path)
    accepted = await create(world)
    assert accepted["instance_id"]
    assert use_count() == 1
    world.service = InstanceService(world.tenants, world.service.operations.registry, True)
    err = await refused(world, 3025)
    assert err.http_status == 409
    assert use_count() == 1


async def test_registered_image_must_be_present_on_a_node_pool(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    before = instances(world)
    await refused(world, 3026)
    assert instances(world) == before
    assert use_count() == 0
    place(image["id"], "node:somewhere-else")
    await refused(world, 3026)
    place(image["id"], f"node:{world.node_id}", present=False, state="PENDING")
    await refused(world, 3026)
    place(image["id"], f"node:{world.node_id}", present=True, state="CORRUPT")
    await refused(world, 3026)
    place(image["id"], f"node:{world.node_id}")
    accepted = await create(world)
    assert use_count() == 1
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    assert used(world) == (2, 1024, 10)


async def test_shared_pool_membership_counts(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    sql("UPDATE t_node SET image_pool='shared' WHERE id=%s", world.node_id)
    try:
        place(image["id"], "shared")
        accepted = await create(world)
        await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    finally:
        sql("UPDATE t_node SET image_pool=NULL WHERE id=%s", world.node_id)


async def test_image_not_ready_is_refused(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    place(image["id"], f"node:{world.node_id}")
    sql("UPDATE t_image SET status='CORRUPT' WHERE id=%s", image["id"])
    await refused(world, 3025)
    assert use_count() == 0


async def test_image_in_use_cannot_be_deleted_until_instances_are_gone(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    place(image["id"], f"node:{world.node_id}")
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    with pytest.raises(BizError) as caught:
        await world.images.delete(*args(world), image["id"])
    assert caught.value.code == 3027
    deleted = await world.service.delete(
        world.user, world.session_id, "del-" + accepted["instance_id"], accepted["instance_id"]
    )
    await drive(world, deleted["operation_id"], {"SUCCEEDED"})
    assert use_count() == 0
    with pytest.raises(BizError) as caught:
        await world.images.delete(*args(world), image["id"])
    assert caught.value.code != 3027
    sql("DELETE FROM t_image_replica WHERE image_id=%s", image["id"])
    await world.images.delete(*args(world), image["id"])


async def test_failed_create_releases_the_image_reference(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    place(image["id"], f"node:{world.node_id}")

    async def refuse(request, hypervisor):
        raise AgentError(pb.ERROR_CLASS_PERMANENT, "no such image")

    world.host.agent.behaviors["INSTANCE_CREATE"] = refuse
    accepted = await create(world)
    assert use_count() == 1
    await drive(world, accepted["operation_id"], {"FAILED"})
    assert use_count() == 0


def backfill_sql():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0011_image_use.py"
    module_spec = importlib.util.spec_from_file_location("migration_0011", path)
    assert module_spec
    assert module_spec.loader
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    assert module.BACKFILL_SQL in module.STATEMENTS
    return module.BACKFILL_SQL


async def test_backfill_counts_instances_created_before_counter_table(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    place(image["id"], f"node:{world.node_id}")
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    expected = query(
        "SELECT count(*) FROM t_instance_spec AS spec "
        "JOIN t_instance AS instance "
        "ON instance.tenant_id=spec.tenant_id AND instance.id=spec.instance_id "
        "WHERE instance.lifecycle<>'DELETED' AND spec.payload->>'image'=%s",
        "debian-12",
    )[0][0]
    assert expected >= 1

    sql("DELETE FROM t_image_use")
    assert use_count() == 0
    sql(backfill_sql())
    assert use_count() == expected


async def test_image_cannot_be_changed_after_reservation(world, tmp_path):
    await admin_world(world, tmp_path)
    _, image = await upload(world)
    place(image["id"], f"node:{world.node_id}")
    accepted = await create(world)
    await drive(world, accepted["operation_id"], {"SUCCEEDED"})
    assert use_count() == 1
    version = query("SELECT resource_version FROM t_instance WHERE id=%s", accepted["instance_id"])[
        0
    ][0]

    repository = InstanceRepository()
    changed = {
        "name": "vm1",
        "vcpu": 2,
        "memory_mb": 1024,
        "disk_gb": 10,
        "image": "other-image",
    }
    with pytest.raises(Conflict) as caught:
        async with world.tenants.transaction(world.actor.tenant_id) as session:
            await repository.update_spec(
                session, world.actor, accepted["instance_id"], version, changed
            )
    assert "image is immutable" in str(caught.value)
    assert use_count() == 1
