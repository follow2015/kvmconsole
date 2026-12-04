"""NEEDS_RECONCILE visibility, alerting and audited manual resolution against real PostgreSQL."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import text

from app.agent.client import AgentClient
from app.agent.directory import NodeDirectory
from app.domain.catalog import build_registry
from app.domain.operations import Actor, Conflict, ErrorClass
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.instances import InstanceRepository
from app.persistence.operations import OperationRepository
from app.worker.operation_worker import OperationWorker

ROOT = Path(__file__).resolve().parents[1]


def raw_url() -> str:
    return os.environ["KVM_MIGRATION_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")


@pytest.fixture
async def stuck():
    system_url = os.environ.get("KVM_SYSTEM_TEST_URL")
    tenant_url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not system_url or not tenant_url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("system and tenant test URLs required")
        pytest.skip("real PostgreSQL system role required")
    tenants = TenantDatabase(tenant_url, pool_size=4)
    system = SystemDatabase(system_url, role=os.environ.get("KVM_SYSTEM_TEST_ROLE"))
    operations = OperationRepository(build_registry())
    actor = Actor(uuid4(), "reconcile-test", uuid4())
    owner = uuid4()
    project = uuid4()
    async with tenants.transaction(actor.tenant_id) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id, CAST(:id AS text))"),
            {"id": actor.tenant_id},
        )
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'p')"),
            {"id": project, "tenant": actor.tenant_id},
        )
        instance = await InstanceRepository().create(session, actor, project, {"vcpu": 1})
    async with tenants.transaction(actor.tenant_id) as session:
        op_id = (
            await operations.submit(session, actor, uuid4().hex, "INSTANCE_REBOOT", (instance,), {})
        )["operation_id"]
    async with tenants.transaction(actor.tenant_id) as session:
        claimed = await operations.claim(session, actor, owner, 30)
        assert str(claimed.id) == op_id
        epoch = claimed.lease_epoch
    async with tenants.transaction(actor.tenant_id) as session:
        await operations.finish(
            session, actor, claimed.id, owner, epoch, {"error": "lost"}, ErrorClass.RESULT_UNKNOWN
        )
    async with tenants.transaction(actor.tenant_id) as session:
        await operations.reconcile(
            session, actor, claimed.id, "agent indeterminate", "INDETERMINATE"
        )
    worker = OperationWorker(
        tenants, system, operations, NodeDirectory(system), AgentClient(b"", b"")
    )
    yield tenants, system, operations, actor, claimed.id, instance, worker
    await tenants.close()
    await system.close()


def state_row(op_id):
    with psycopg.connect(raw_url()) as conn:
        return conn.execute(
            "SELECT state, state_changed_at FROM t_operation WHERE id=%s", (op_id,)
        ).fetchone()


async def test_stuck_operation_is_visible_and_alerts(stuck, caplog):
    tenants, _, operations, actor, op_id, _, worker = stuck
    assert state_row(op_id)[0] == "NEEDS_RECONCILE"
    seen = await worker.stuck_operations(0)
    assert (actor.tenant_id, op_id) in {(t, o) for t, o, _ in seen}
    assert op_id not in {o for _, o, _ in await worker.stuck_operations(3600)}
    worker.stuck_alert_seconds = 0
    with caplog.at_level("ERROR"):
        assert await worker.alert_stuck() >= 1
    assert any(str(op_id) in record.getMessage() for record in caplog.records)
    async with tenants.transaction(actor.tenant_id) as session:
        listed = await operations.pending_reconcile(session, actor, 0)
    entry = next(item for item in listed if item["operation_id"] == str(op_id))
    assert entry["state"] == "NEEDS_RECONCILE"
    assert entry["age_seconds"] >= 0


async def test_state_age_restarts_on_transition_only(stuck):
    _, _, _, _, op_id, _, _ = stuck
    before = state_row(op_id)[1]
    await asyncio.sleep(0.05)
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_operation SET attempt = attempt WHERE id=%s", (op_id,))
        conn.commit()
    assert state_row(op_id)[1] == before
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_operation SET state = 'FAILED' WHERE id=%s", (op_id,))
        conn.commit()
    assert state_row(op_id)[1] > before


async def test_manual_resolution_is_audited_and_releases_fences(stuck):
    tenants, system, operations, actor, op_id, instance, worker = stuck
    with pytest.raises(ValueError, match="explicit"):
        async with tenants.transaction(actor.tenant_id) as session:
            await operations.reconcile(session, actor, op_id, "  ", "MANUAL_FAILED")
    async with tenants.transaction(actor.tenant_id) as session:
        state = await operations.reconcile(
            session,
            Actor(actor.tenant_id, "operator-alice", uuid4()),
            op_id,
            "virsh domstate shows shut off; journal has no record",
            "MANUAL_FAILED",
        )
    assert state == "FAILED"
    with psycopg.connect(raw_url()) as conn:
        fences = conn.execute(
            "SELECT count(*) FROM t_operation_fence WHERE operation_id=%s", (op_id,)
        ).fetchone()[0]
        audit = conn.execute(
            "SELECT actor FROM t_audit_event WHERE resource_id=%s AND action='OPERATION_RECONCILED'"
            " ORDER BY created_at DESC LIMIT 1",
            (op_id,),
        ).fetchone()
    assert fences == 0
    assert audit == ("operator-alice",)
    assert op_id not in {o for _, o, _ in await worker.stuck_operations(0)}
    with pytest.raises(Conflict):
        async with tenants.transaction(actor.tenant_id) as session:
            await operations.reconcile(session, actor, op_id, "again", "MANUAL_SUCCEEDED")


async def test_cli_lists_and_resolves(stuck):
    _, _, _, actor, op_id, _, _ = stuck
    env = {
        **os.environ,
        "KVM_DATABASE_URL": os.environ["KVM_TEST_DATABASE_URL"],
        "KVM_SYSTEM_DATABASE_URL": os.environ["KVM_SYSTEM_TEST_URL"],
    }
    base = [sys.executable, "-m", "scripts.reconcile_operations"]

    def call(*arguments):
        return subprocess.run(
            [*base, *arguments], env=env, cwd=ROOT, capture_output=True, text=True, check=False
        )

    listing = await asyncio.to_thread(call, "list")
    assert listing.returncode == 0, listing.stderr
    assert str(op_id) in listing.stdout
    refused = await asyncio.to_thread(
        call,
        "resolve",
        "--tenant",
        str(actor.tenant_id),
        "--operation",
        str(op_id),
        "--decision",
        "MANUAL_SUCCEEDED",
        "--evidence",
        " ",
        "--operator",
        "bob",
    )
    assert refused.returncode == 2
    resolved = await asyncio.to_thread(
        call,
        "resolve",
        "--tenant",
        str(actor.tenant_id),
        "--operation",
        str(op_id),
        "--decision",
        "MANUAL_SUCCEEDED",
        "--evidence",
        "libvirt shows running; journal succeeded",
        "--operator",
        "bob",
    )
    assert resolved.returncode == 0, resolved.stderr
    assert '"state": "SUCCEEDED"' in resolved.stdout
