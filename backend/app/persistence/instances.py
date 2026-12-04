"""Instance ledger with row-locked writes and distinct desired/observed versions."""

from uuid import UUID, uuid4

from sqlalchemy import select

from app.domain.operations import Actor, Conflict
from app.persistence.database import AsyncSession
from app.persistence.models import (
    AuditEvent,
    Instance,
    InstancePlacement,
    InstanceSpec,
    InstanceStatus,
    Node,
    OperationFence,
)


def authorize(session: AsyncSession, actor: Actor) -> None:
    if session.info.get("tenant_id") != actor.tenant_id:
        raise PermissionError("actor does not match the bound tenant transaction")


def audit(
    session: AsyncSession, actor: Actor, action: str, resource_id: UUID, detail: dict
) -> None:
    session.add(
        AuditEvent(
            tenant_id=actor.tenant_id,
            actor=actor.subject,
            action=action,
            trace_id=actor.trace_id,
            resource_id=resource_id,
            detail=detail,
        )
    )


async def lock_instances(
    session: AsyncSession, tenant_id: UUID, ids: tuple[UUID, ...]
) -> list[Instance]:
    ordered = sorted(set(ids))
    if not ordered:
        raise ValueError("at least one instance is required")
    rows = list(
        (
            await session.scalars(
                select(Instance)
                .where(Instance.tenant_id == tenant_id, Instance.id.in_(ordered))
                .order_by(Instance.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    if len(rows) != len(ordered):
        raise LookupError("instance not found in tenant")
    return rows


async def ensure_unfenced(session: AsyncSession, ids: tuple[UUID, ...]) -> None:
    if await session.scalar(
        select(OperationFence.resource_id).where(OperationFence.resource_id.in_(ids)).limit(1)
    ):
        raise Conflict("resource has an unresolved operation")


class InstanceRepository:
    async def fetch(self, session: AsyncSession, instance_id: UUID) -> Instance | None:
        return await session.get(Instance, instance_id)

    async def create(
        self,
        session: AsyncSession,
        actor: Actor,
        project_id: UUID,
        spec: dict,
        instance_id: UUID | None = None,
        lifecycle: str = "ACTIVE",
    ) -> UUID:
        authorize(session, actor)
        instance_id = instance_id or uuid4()
        session.add(
            Instance(
                id=instance_id,
                tenant_id=actor.tenant_id,
                project_id=project_id,
                lifecycle=lifecycle,
            )
        )
        await session.flush()
        session.add_all(
            [
                InstanceSpec(instance_id=instance_id, tenant_id=actor.tenant_id, payload=spec),
                InstanceStatus(instance_id=instance_id, tenant_id=actor.tenant_id),
            ]
        )
        audit(session, actor, "INSTANCE_CREATE", instance_id, {"generation": 1})
        await session.flush()
        return instance_id

    async def update_spec(
        self,
        session: AsyncSession,
        actor: Actor,
        instance_id: UUID,
        expected_version: int,
        spec: dict,
    ) -> int:
        authorize(session, actor)
        instance = (await lock_instances(session, actor.tenant_id, (instance_id,)))[0]
        await ensure_unfenced(session, (instance_id,))
        if instance.resource_version != expected_version:
            raise Conflict("resource_version is stale")
        record = await session.get(InstanceSpec, instance_id)
        if record is None:
            raise LookupError("instance spec missing")
        if record.payload.get("image") != spec.get("image"):
            raise Conflict("image is immutable")
        instance.resource_version += 1
        instance.generation += 1
        record.generation = instance.generation
        record.payload = spec
        audit(
            session, actor, "INSTANCE_SPEC_UPDATE", instance_id, {"generation": instance.generation}
        )
        await session.flush()
        return instance.resource_version

    async def observe(
        self,
        session: AsyncSession,
        actor: Actor,
        instance_id: UUID,
        expected_version: int,
        generation: int,
        state: str,
        conditions: list,
    ) -> int:
        authorize(session, actor)
        instance = (await lock_instances(session, actor.tenant_id, (instance_id,)))[0]
        record = await session.get(InstanceStatus, instance_id)
        if record is None:
            raise LookupError("instance status missing")
        if (
            instance.resource_version != expected_version
            or not record.observed_generation <= generation <= instance.generation
        ):
            raise Conflict("stale or future observation")
        record.observed_generation = generation
        record.observed_state = state
        record.conditions = conditions
        instance.resource_version += 1
        await session.flush()
        return instance.resource_version

    async def place(
        self, session: AsyncSession, actor: Actor, instance_id: UUID, node_id: UUID
    ) -> None:
        authorize(session, actor)
        await lock_instances(session, actor.tenant_id, (instance_id,))
        if await session.get(InstancePlacement, instance_id) is not None:
            raise Conflict("instance is already placed")
        node = await session.get(Node, node_id)
        if node is None or node.status in {"DRAINING", "QUARANTINED"}:
            raise LookupError("node is not available for placement")
        session.add(
            InstancePlacement(instance_id=instance_id, tenant_id=actor.tenant_id, node_id=node_id)
        )
        audit(session, actor, "INSTANCE_PLACED", instance_id, {"node_id": str(node_id)})
        await session.flush()
