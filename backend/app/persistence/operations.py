"""Durable operation coordination. All methods run in caller-owned short transactions."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.domain.operations import (
    Actor,
    Conflict,
    ErrorClass,
    OperationRegistry,
    RecoveryPolicy,
    fingerprint,
)
from app.persistence.database import AsyncSession
from app.persistence import lifecycle
from app.persistence.instances import audit, authorize, ensure_unfenced, lock_instances
from app.persistence.models import IdempotencyRequest, Operation, OperationFence

TERMINAL = {"SUCCEEDED", "FAILED", "REVOKED"}


class OperationRepository:
    def __init__(self, registry: OperationRegistry):
        self.registry = registry

    async def _request(
        self,
        session: AsyncSession,
        actor: Actor,
        key: str,
        operation_type: str,
        resource_ids: tuple[UUID, ...],
        payload: dict,
    ) -> IdempotencyRequest:
        authorize(session, actor)
        self.registry.get(operation_type)
        if not key or len(key) > 200:
            raise ValueError("idempotency key must contain 1..200 characters")
        request_hash = fingerprint(
            {
                "type": operation_type,
                "resources": [str(i) for i in sorted(set(resource_ids))],
                "payload": payload,
            }
        )
        inserted = (
            await session.execute(
                insert(IdempotencyRequest)
                .values(tenant_id=actor.tenant_id, key=key, request_hash=request_hash)
                .on_conflict_do_nothing()
                .returning(IdempotencyRequest.key)
            )
        ).scalar_one_or_none()
        request = await session.get(
            IdempotencyRequest, (actor.tenant_id, key), populate_existing=True
        )
        if request is None:
            raise RuntimeError("idempotency insert did not resolve")
        if request.request_hash != request_hash:
            raise Conflict("idempotency key has a different request")
        transaction = session.get_transaction()
        reservations = session.info.setdefault("idempotency_reservations", {})
        identity = (actor.tenant_id, key)
        if inserted is not None:
            reservations[identity] = transaction
        elif request.response is None and reservations.get(identity) is not transaction:
            raise Conflict("idempotency request has no committed response")
        return request

    async def submit(
        self,
        session: AsyncSession,
        actor: Actor,
        key: str,
        operation_type: str,
        resource_ids: tuple[UUID, ...],
        payload: dict,
    ) -> dict:
        authorize(session, actor)
        contract = self.registry.get(operation_type)
        ids = tuple(sorted(set(resource_ids)))
        request = await self._request(session, actor, key, operation_type, ids, payload)
        if request.response is not None:
            return request.response
        await lock_instances(session, actor.tenant_id, ids)
        await ensure_unfenced(session, ids)
        await lifecycle.begin(session, actor.tenant_id, operation_type, ids)
        operation_id = uuid4()
        operation = Operation(
            id=operation_id,
            tenant_id=actor.tenant_id,
            type=operation_type,
            request_hash=request.request_hash,
            recovery_policy=contract.recovery_policy.value,
            contract_version=contract.version,
            probe=contract.probe,
            payload=payload,
        )
        session.add(operation)
        await session.flush()
        for resource_id in ids:
            session.add(
                OperationFence(
                    resource_kind="INSTANCE",
                    resource_id=resource_id,
                    tenant_id=actor.tenant_id,
                    operation_id=operation_id,
                )
            )
        response = {"operation_id": str(operation_id), "state": "ACCEPTED"}
        request.response = response
        audit(
            session,
            actor,
            "OPERATION_ACCEPTED",
            operation_id,
            {"type": operation_type, "resources": [str(i) for i in ids]},
        )
        await session.flush()
        await session.execute(
            text("SELECT pg_notify('kvm_operations', :tenant)"), {"tenant": str(actor.tenant_id)}
        )
        return response

    async def replay(
        self,
        session: AsyncSession,
        actor: Actor,
        key: str,
        operation_type: str,
        resource_ids: tuple[UUID, ...],
        payload: dict,
    ) -> dict | None:
        request = await self._request(session, actor, key, operation_type, resource_ids, payload)
        return request.response

    async def claim(
        self, session: AsyncSession, actor: Actor, owner: UUID, lease_seconds: int = 30
    ) -> Operation | None:
        authorize(session, actor)
        if not isinstance(owner, UUID) or not 1 <= lease_seconds <= 3600:
            raise ValueError("owner UUID and lease in 1..3600 seconds required")
        operation = await session.scalar(
            select(Operation)
            .where(
                Operation.tenant_id == actor.tenant_id,
                Operation.state.in_(("ACCEPTED", "RETRY_WAIT")),
                Operation.next_attempt_at <= func.clock_timestamp(),
            )
            .order_by(Operation.next_attempt_at, Operation.id)
            .with_for_update(skip_locked=True)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if operation is None:
            return None
        expires_at = (
            await session.execute(select(func.clock_timestamp() + timedelta(seconds=lease_seconds)))
        ).scalar_one()
        operation.lease_expires_at = expires_at
        operation.state = "RUNNING"
        operation.lease_owner = owner
        operation.lease_epoch += 1
        operation.attempt += 1
        await session.execute(
            update(OperationFence)
            .where(OperationFence.operation_id == operation.id)
            .values(epoch=operation.lease_epoch)
        )
        audit(
            session,
            actor,
            "OPERATION_CLAIMED",
            operation.id,
            {"owner": str(owner), "epoch": operation.lease_epoch},
        )
        await session.flush()
        return operation

    async def _owned(
        self, session: AsyncSession, operation_id: UUID, owner: UUID, epoch: int
    ) -> Operation:
        operation = await session.scalar(
            select(Operation)
            .where(
                Operation.id == operation_id,
                Operation.state == "RUNNING",
                Operation.lease_owner == owner,
                Operation.lease_epoch == epoch,
                Operation.lease_expires_at > func.clock_timestamp(),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation is None:
            raise Conflict("lease expired or owner/epoch is stale")
        return operation

    async def renew(
        self,
        session: AsyncSession,
        actor: Actor,
        operation_id: UUID,
        owner: UUID,
        epoch: int,
        lease_seconds: int = 30,
    ) -> None:
        authorize(session, actor)
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("lease in 1..3600 seconds required")
        operation = await self._owned(session, operation_id, owner, epoch)
        operation.lease_expires_at = await session.scalar(
            select(func.clock_timestamp() + timedelta(seconds=lease_seconds))
        )
        await session.flush()

    async def finish(
        self,
        session: AsyncSession,
        actor: Actor,
        operation_id: UUID,
        owner: UUID,
        epoch: int,
        result: dict,
        error: ErrorClass | None = None,
    ) -> str:
        authorize(session, actor)
        if error is not None and not isinstance(error, ErrorClass):
            raise ValueError("explicit error classification required")
        operation = await self._owned(session, operation_id, owner, epoch)
        if error is None:
            state = "SUCCEEDED"
        elif error == ErrorClass.PERMANENT:
            state = "FAILED"
        elif error == ErrorClass.RESULT_UNKNOWN:
            state = "UNKNOWN"
        elif error == ErrorClass.POSTPROCESS_FAILED:
            state = "NEEDS_RECONCILE"
        elif (
            operation.recovery_policy == RecoveryPolicy.REPLAYABLE
            and operation.attempt < operation.max_attempts
        ):
            state = "RETRY_WAIT"
            operation.next_attempt_at = (
                await session.execute(
                    select(
                        func.clock_timestamp() + timedelta(seconds=min(300, 2**operation.attempt))
                    )
                )
            ).scalar_one()
        else:
            state = "FAILED"
        operation.state = state
        operation.result = result
        operation.error_class = error.value if error else None
        operation.lease_expires_at = None
        if state in TERMINAL:
            await lifecycle.settle(session, actor.tenant_id, operation, state)
            await session.execute(
                delete(OperationFence).where(OperationFence.operation_id == operation.id)
            )
        audit(session, actor, "OPERATION_RESULT", operation.id, {"state": state, "epoch": epoch})
        await session.flush()
        return state

    async def expire(self, session: AsyncSession, actor: Actor) -> list[UUID]:
        authorize(session, actor)
        rows = list(
            (
                await session.scalars(
                    select(Operation)
                    .where(
                        Operation.state == "RUNNING",
                        Operation.lease_expires_at <= func.clock_timestamp(),
                    )
                    .order_by(Operation.id)
                    .with_for_update(skip_locked=True)
                )
            ).all()
        )
        for operation in rows:
            operation.state = "UNKNOWN"
            operation.error_class = ErrorClass.RESULT_UNKNOWN.value
            operation.lease_expires_at = None
            audit(
                session,
                actor,
                "OPERATION_LEASE_EXPIRED",
                operation.id,
                {"epoch": operation.lease_epoch},
            )
        await session.flush()
        return [operation.id for operation in rows]

    async def cancel(self, session: AsyncSession, actor: Actor, operation_id: UUID) -> None:
        authorize(session, actor)
        operation = await session.scalar(
            select(Operation)
            .where(Operation.id == operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation is None:
            raise LookupError("operation not found")
        if operation.state not in {"ACCEPTED", "RETRY_WAIT"}:
            raise Conflict("only unexecuted or proven no-effect operations can be cancelled")
        operation.state = "REVOKED"
        await lifecycle.settle(session, actor.tenant_id, operation, "REVOKED")
        await session.execute(
            delete(OperationFence).where(OperationFence.operation_id == operation.id)
        )
        audit(session, actor, "OPERATION_CANCELLED", operation.id, {})
        await session.flush()

    async def reconcile(
        self, session: AsyncSession, actor: Actor, operation_id: UUID, evidence: str, decision: str
    ) -> str:
        authorize(session, actor)
        if not evidence.strip() or decision not in {
            "ACHIEVED",
            "NO_EFFECT_STOPPED",
            "INDETERMINATE",
            "MANUAL_SUCCEEDED",
            "MANUAL_FAILED",
        }:
            raise ValueError("explicit reconciliation evidence and decision required")
        operation = await session.scalar(
            select(Operation)
            .where(Operation.id == operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if operation is None:
            raise LookupError("operation not found")
        if operation.state not in {"UNKNOWN", "NEEDS_RECONCILE"}:
            raise Conflict("operation is not pending reconciliation")
        if decision.startswith("MANUAL_"):
            if operation.state != "NEEDS_RECONCILE":
                raise Conflict("manual resolution requires NEEDS_RECONCILE")
            state = "SUCCEEDED" if decision == "MANUAL_SUCCEEDED" else "FAILED"
        elif decision == "ACHIEVED":
            state = "SUCCEEDED"
        elif (
            decision == "NO_EFFECT_STOPPED"
            and operation.state == "UNKNOWN"
            and operation.recovery_policy == RecoveryPolicy.REPLAYABLE
            and operation.attempt < operation.max_attempts
        ):
            state = "RETRY_WAIT"
            operation.next_attempt_at = (
                await session.execute(
                    select(
                        func.clock_timestamp() + timedelta(seconds=min(300, 2**operation.attempt))
                    )
                )
            ).scalar_one()
        else:
            state = "NEEDS_RECONCILE"
        operation.state = state
        operation.result = {"decision": decision, "evidence": evidence}
        if state == "SUCCEEDED":
            operation.error_class = None
        if state in TERMINAL:
            await lifecycle.settle(session, actor.tenant_id, operation, state)
            await session.execute(
                delete(OperationFence).where(OperationFence.operation_id == operation.id)
            )
        audit(
            session,
            actor,
            "OPERATION_RECONCILED",
            operation.id,
            {"decision": decision, "evidence": evidence, "state": state},
        )
        await session.flush()
        return state

    async def pending_reconcile(
        self, session: AsyncSession, actor: Actor, min_age_seconds: float = 0, limit: int = 100
    ) -> list[dict]:
        authorize(session, actor)
        if min_age_seconds < 0 or not 1 <= limit <= 1000:
            raise ValueError("bounded age and limit required")
        age = func.extract("epoch", func.clock_timestamp() - Operation.state_changed_at)
        rows = (
            await session.execute(
                select(Operation, age.label("age"))
                .where(
                    Operation.state.in_(("UNKNOWN", "NEEDS_RECONCILE")),
                    age >= min_age_seconds,
                )
                .order_by(Operation.state_changed_at, Operation.id)
                .limit(limit)
            )
        ).all()
        return [
            {
                "operation_id": str(operation.id),
                "type": operation.type,
                "state": operation.state,
                "attempt": operation.attempt,
                "recovery_policy": operation.recovery_policy,
                "age_seconds": float(seconds),
                "result": operation.result,
            }
            for operation, seconds in rows
        ]
