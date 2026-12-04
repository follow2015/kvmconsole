"""Database concurrency and recovery invariants; no mocked PostgreSQL semantics."""

import asyncio
import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.domain.operations import (
    Actor,
    Conflict,
    ErrorClass,
    OperationContract,
    OperationRegistry,
    RecoveryPolicy,
)
from app.persistence.database import TenantDatabase
from app.persistence.instances import InstanceRepository
from app.persistence.models import (
    AuditEvent,
    Instance,
    InstanceSpec,
    InstanceStatus,
    IdempotencyRequest,
    Operation,
    OperationFence,
)
from app.persistence.operations import OperationRepository


@pytest.fixture
async def kernel():
    url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("KVM_TEST_DATABASE_URL required")
        pytest.skip("real PostgreSQL gate: make check-db")
    db = TenantDatabase(url, pool_size=4)
    actor = Actor(uuid4(), "test-identity", uuid4())
    project = uuid4()
    instances = InstanceRepository()
    registry = OperationRegistry(
        (
            OperationContract(
                "TEST_REBOOT", 1, "test.probe", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)
            ),
            OperationContract(
                "TEST_RESET", 1, "test.confirm", RecoveryPolicy.CONFIRM_ONLY, ("INSTANCE",)
            ),
        )
    )
    operations = OperationRepository(registry)
    async with db.transaction(actor.tenant_id) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"),
            {"id": actor.tenant_id, "name": str(actor.tenant_id)},
        )
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'default')"),
            {"id": project, "tenant": actor.tenant_id},
        )
        ids = tuple(
            [
                await instances.create(session, actor, project, {"desired_power": "STOPPED"})
                for _ in range(3)
            ]
        )
    yield db, actor, instances, operations, ids
    await db.close()


async def submit(db, actor, operations, ids, key=None, operation_type="TEST_REBOOT", payload=None):
    async with db.transaction(actor.tenant_id) as session:
        return await operations.submit(
            session, actor, key or str(uuid4()), operation_type, ids, payload or {}
        )


async def test_idempotency_concurrent_replay_and_conflict(kernel):
    db, actor, _, operations, ids = kernel
    key = str(uuid4())
    replies = await asyncio.gather(*(submit(db, actor, operations, ids[:1], key) for _ in range(3)))
    assert replies[0] == replies[1] == replies[2]
    with pytest.raises(Conflict, match="different request"):
        await submit(db, actor, operations, ids[:1], key, payload={"different": True})
    async with db.transaction(actor.tenant_id) as session:
        assert len((await session.scalars(select(Operation))).all()) == 1
        assert (
            len(
                (
                    await session.scalars(
                        select(AuditEvent).where(AuditEvent.action == "OPERATION_ACCEPTED")
                    )
                ).all()
            )
            == 1
        )


async def test_committed_incomplete_idempotency_key_fails_closed(kernel):
    db, actor, _, operations, ids = kernel
    key = uuid4().hex
    async with db.transaction(actor.tenant_id) as session:
        assert await operations.replay(session, actor, key, "TEST_REBOOT", ids[:1], {}) is None
    with pytest.raises(Conflict, match="no committed response"):
        await submit(db, actor, operations, ids[:1], key)
    async with db.transaction(actor.tenant_id) as session:
        assert (await session.scalars(select(Operation))).all() == []
        request = await session.get(IdempotencyRequest, (actor.tenant_id, key))
        assert request is not None
        assert request.response is None


async def test_incomplete_key_cannot_be_reused_by_a_later_transaction_on_same_session(kernel):
    db, actor, _, operations, ids = kernel
    key = uuid4().hex
    async with db.transaction(actor.tenant_id) as session:
        assert await operations.replay(session, actor, key, "TEST_REBOOT", ids[:1], {}) is None
    try:
        async with session.begin():
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(actor.tenant_id)},
            )
            with pytest.raises(Conflict, match="no committed response"):
                await operations.submit(session, actor, key, "TEST_REBOOT", ids[:1], {})
    finally:
        await session.close()


async def test_overlapping_multiresource_admission_serializes(kernel):
    db, actor, instances, operations, ids = kernel
    results = await asyncio.gather(
        submit(db, actor, operations, ids[:2]),
        submit(db, actor, operations, tuple(reversed(ids[1:]))),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conflict) for result in results) == 1
    assert sum(isinstance(result, dict) for result in results) == 1
    async with db.transaction(actor.tenant_id) as session:
        fences = (await session.scalars(select(OperationFence))).all()
        assert len(fences) == 2
        fenced = fences[0].resource_id
    with pytest.raises(Conflict, match="unresolved"):
        async with db.transaction(actor.tenant_id) as session:
            await instances.update_spec(session, actor, fenced, 1, {})


async def test_skip_locked_claims_are_distinct_and_owner_checked(kernel):
    db, actor, _, operations, ids = kernel
    for instance in ids[:2]:
        await submit(db, actor, operations, (instance,))
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as first:
        claimed = await operations.claim(first, actor, owner)
        assert claimed is not None
        async with db.transaction(actor.tenant_id) as second:
            other = await operations.claim(second, actor, uuid4())
            assert other is not None
            assert other.id != claimed.id
        operation_id, epoch = claimed.id, claimed.lease_epoch
    with pytest.raises(Conflict, match="owner/epoch"):
        async with db.transaction(actor.tenant_id) as session:
            await operations.finish(session, actor, operation_id, uuid4(), epoch, {})
    async with db.transaction(actor.tenant_id) as session:
        await operations.renew(session, actor, operation_id, owner, epoch)
        assert (
            await operations.finish(session, actor, operation_id, owner, epoch, {"ok": True})
            == "SUCCEEDED"
        )
    with pytest.raises(Conflict):
        async with db.transaction(actor.tenant_id) as session:
            await operations.finish(session, actor, operation_id, owner, epoch, {})


async def test_expired_lease_unknown_keeps_fences_and_rejects_stale_result(kernel):
    db, actor, _, operations, ids = kernel
    response = await submit(db, actor, operations, ids[:2])
    operation_id = UUID(response["operation_id"])
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claimed = await operations.claim(session, actor, owner)
        assert claimed is not None
        epoch = claimed.lease_epoch
        await session.execute(
            text(
                "UPDATE t_operation SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=:id"
            ),
            {"id": operation_id},
        )
    with pytest.raises(Conflict):
        async with db.transaction(actor.tenant_id) as session:
            await operations.finish(session, actor, operation_id, owner, epoch, {})
    async with db.transaction(actor.tenant_id) as session:
        assert await operations.expire(session, actor) == [operation_id]
        assert await operations.claim(session, actor, uuid4()) is None
        assert len((await session.scalars(select(OperationFence))).all()) == 2
        assert (await session.get(Operation, operation_id)).state == "UNKNOWN"
    with pytest.raises(Conflict):
        await submit(db, actor, operations, ids[1:])


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ErrorClass.TRANSIENT_NO_EFFECT, "RETRY_WAIT"),
        (ErrorClass.RESULT_UNKNOWN, "UNKNOWN"),
        (ErrorClass.POSTPROCESS_FAILED, "NEEDS_RECONCILE"),
        (ErrorClass.PERMANENT, "FAILED"),
        (None, "SUCCEEDED"),
    ],
)
async def test_error_classification_and_fences(kernel, error, expected):
    db, actor, _, operations, ids = kernel
    response = await submit(db, actor, operations, ids[:1])
    operation_id = UUID(response["operation_id"])
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        assert claim is not None
        assert (
            await operations.finish(
                session, actor, operation_id, owner, claim.lease_epoch, {}, error
            )
            == expected
        )
        fences = (await session.scalars(select(OperationFence))).all()
        assert bool(fences) == (expected not in {"SUCCEEDED", "FAILED"})


async def test_retry_same_row_increments_epoch_and_cancel(kernel):
    db, actor, _, operations, ids = kernel
    response = await submit(db, actor, operations, ids[:1])
    operation_id = UUID(response["operation_id"])
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        epoch = claim.lease_epoch
        await operations.finish(
            session, actor, operation_id, owner, epoch, {}, ErrorClass.TRANSIENT_NO_EFFECT
        )
        assert await operations.claim(session, actor, owner) is None
        await session.execute(
            text(
                "UPDATE t_operation SET next_attempt_at=clock_timestamp()-interval '1 second' WHERE id=:id"
            ),
            {"id": operation_id},
        )
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        assert claim.id == operation_id
        assert claim.lease_epoch == epoch + 1
        assert claim.attempt == 2
        assert (await session.scalar(select(OperationFence.epoch))) == epoch + 1
        await operations.finish(
            session,
            actor,
            operation_id,
            owner,
            claim.lease_epoch,
            {},
            ErrorClass.TRANSIENT_NO_EFFECT,
        )
        await operations.cancel(session, actor, operation_id)
        assert (await session.get(Operation, operation_id)).state == "REVOKED"
        assert (await session.scalars(select(OperationFence))).all() == []


async def test_confirm_only_never_automatically_replays(kernel):
    db, actor, _, operations, ids = kernel
    await submit(db, actor, operations, ids[:1], operation_type="TEST_RESET")
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        assert (
            await operations.finish(
                session,
                actor,
                claim.id,
                owner,
                claim.lease_epoch,
                {},
                ErrorClass.TRANSIENT_NO_EFFECT,
            )
            == "FAILED"
        )


async def test_transaction_crash_rollback_and_missing_notification_poll(kernel):
    db, actor, _, operations, ids = kernel
    key = str(uuid4())

    async def crash():
        async with db.transaction(actor.tenant_id) as session:
            await operations.submit(session, actor, key, "TEST_REBOOT", ids[:1], {})
            raise RuntimeError("crash before commit")

    with pytest.raises(RuntimeError, match="crash"):
        await crash()
    async with db.transaction(actor.tenant_id) as session:
        assert (await session.scalars(select(Operation))).all() == []
        assert (await session.scalars(select(OperationFence))).all() == []
    await submit(db, actor, operations, ids[:1], key)
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, uuid4())
        assert claim is not None
        assert claim.attempt == 1


async def test_instance_version_and_observed_generation(kernel):
    db, actor, instances, _, ids = kernel
    async with db.transaction(actor.tenant_id) as session:
        assert (
            await instances.update_spec(session, actor, ids[0], 1, {"desired_power": "RUNNING"})
            == 2
        )
        status = await session.get(InstanceStatus, ids[0])
        assert status.observed_generation == 0
        assert await instances.observe(session, actor, ids[0], 2, 2, "RUNNING", []) == 3
        assert (await session.get(InstanceSpec, ids[0])).generation == 2
        assert (await session.get(Instance, ids[0])).generation == 2
    with pytest.raises(Conflict, match="stale"):
        async with db.transaction(actor.tenant_id) as session:
            await instances.update_spec(session, actor, ids[0], 2, {})
    with pytest.raises(Conflict, match="observation"):
        async with db.transaction(actor.tenant_id) as session:
            await instances.observe(session, actor, ids[0], 3, 1, "STOPPED", [])


async def test_cross_tenant_actor_and_resource_denied(kernel):
    db, actor, instances, operations, ids = kernel
    foreign = Actor(uuid4(), "other", uuid4())
    with pytest.raises(PermissionError):
        async with db.transaction(actor.tenant_id) as session:
            await instances.update_spec(session, foreign, ids[0], 1, {})
    async with db.transaction(foreign.tenant_id) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"),
            {"id": foreign.tenant_id, "name": str(foreign.tenant_id)},
        )
    with pytest.raises(LookupError):
        await submit(db, foreign, operations, ids[:1])
    async with db.transaction(foreign.tenant_id) as session:
        assert (await session.scalars(select(Instance))).all() == []
        assert (await session.scalars(select(AuditEvent))).all() == []


async def test_audit_and_terminal_state_immutable_in_sql(kernel):
    db, actor, _, operations, ids = kernel
    response = await submit(db, actor, operations, ids[:1])
    operation_id = UUID(response["operation_id"])
    async with db.transaction(actor.tenant_id) as session:
        await operations.cancel(session, actor, operation_id)
    for sql in (
        "UPDATE t_audit_event SET actor='forged'",
        "DELETE FROM t_audit_event",
        "UPDATE t_operation SET state='ACCEPTED' WHERE id=:id",
    ):
        with pytest.raises(DBAPIError):
            async with db.transaction(actor.tenant_id) as session:
                await session.execute(text(sql), {"id": operation_id})


async def test_probe_and_manual_reconciliation_require_evidence(kernel):
    db, actor, _, operations, ids = kernel
    await submit(db, actor, operations, ids[:1])
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        operation_id, epoch = claim.id, claim.lease_epoch
        await operations.finish(
            session, actor, operation_id, owner, epoch, {}, ErrorClass.RESULT_UNKNOWN
        )
    with pytest.raises(ValueError, match="evidence"):
        async with db.transaction(actor.tenant_id) as session:
            await operations.reconcile(session, actor, operation_id, "", "ACHIEVED")
    async with db.transaction(actor.tenant_id) as session:
        assert (
            await operations.reconcile(
                session, actor, operation_id, "probe unavailable", "INDETERMINATE"
            )
            == "NEEDS_RECONCILE"
        )
        assert len((await session.scalars(select(OperationFence))).all()) == 1
        assert (
            await operations.reconcile(
                session,
                actor,
                operation_id,
                "operator verified journal and host state",
                "MANUAL_FAILED",
            )
            == "FAILED"
        )
        assert (await session.scalars(select(OperationFence))).all() == []
        events = (
            await session.scalars(
                select(AuditEvent).where(AuditEvent.action == "OPERATION_RECONCILED")
            )
        ).all()
        assert len(events) == 2
        assert all(event.actor == actor.subject for event in events)


@pytest.mark.parametrize(
    ("decision", "expected"), [("ACHIEVED", "SUCCEEDED"), ("NO_EFFECT_STOPPED", "RETRY_WAIT")]
)
async def test_unknown_probe_definite_outcomes(kernel, decision, expected):
    db, actor, _, operations, ids = kernel
    await submit(db, actor, operations, ids[:1])
    owner = uuid4()
    async with db.transaction(actor.tenant_id) as session:
        claim = await operations.claim(session, actor, owner)
        await operations.finish(
            session, actor, claim.id, owner, claim.lease_epoch, {}, ErrorClass.RESULT_UNKNOWN
        )
        assert (
            await operations.reconcile(
                session, actor, claim.id, "verified test probe outcome", decision
            )
            == expected
        )


async def test_concurrent_spec_update_accepts_only_one_version(kernel):
    db, actor, instances, _, ids = kernel

    async def change(value):
        async with db.transaction(actor.tenant_id) as session:
            return await instances.update_spec(session, actor, ids[0], 1, {"test": value})

    results = await asyncio.gather(change(1), change(2), return_exceptions=True)
    assert sum(isinstance(result, Conflict) for result in results) == 1
    assert results.count(2) == 1
