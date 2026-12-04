"""Instance lifecycle transitions driven by operations, plus the node capacity ledger."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.domain.operations import Conflict
from app.persistence.database import AsyncSession
from app.persistence.instances import lock_instances
from app.persistence.models import (
    Instance,
    InstancePlacement,
    Node,
    NodeAllocation,
    OperationFence,
)

RESOURCES = ("vcpu", "memory_mb", "disk_gb")
USED = {"vcpu": "vcpu_used", "memory_mb": "memory_mb_used", "disk_gb": "disk_gb_used"}
CREATE, DELETE = "INSTANCE_CREATE", "INSTANCE_DELETE"


def demand(spec: dict) -> dict[str, int]:
    return {key: int(spec[key]) for key in RESOURCES}


async def _locked_allocation(session: AsyncSession, node_id: UUID) -> NodeAllocation:
    await session.execute(insert(NodeAllocation).values(node_id=node_id).on_conflict_do_nothing())
    row = await session.scalar(
        select(NodeAllocation)
        .where(NodeAllocation.node_id == node_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise RuntimeError("node allocation row missing")
    return row


def _fits(node: Node, allocation: NodeAllocation | None, need: dict[str, int]) -> bool:
    for key in RESOURCES:
        used = getattr(allocation, USED[key]) if allocation is not None else 0
        if used + need[key] > int(node.capacity.get(key, 0)):
            return False
    return True


async def reserve(
    session: AsyncSession, tenant_id: UUID, instance_id: UUID, need: dict[str, int]
) -> UUID:
    candidates = (
        await session.execute(
            select(Node, NodeAllocation)
            .outerjoin(NodeAllocation, NodeAllocation.node_id == Node.id)
            .where(Node.status == "ONLINE")
            .order_by(Node.id)
        )
    ).all()
    for node, allocation in candidates:
        if not _fits(node, allocation, need):
            continue
        locked = await _locked_allocation(session, node.id)
        if not _fits(node, locked, need):
            continue
        for key in RESOURCES:
            setattr(locked, USED[key], getattr(locked, USED[key]) + need[key])
        session.add(
            InstancePlacement(
                instance_id=instance_id, tenant_id=tenant_id, node_id=node.id, reserved=need
            )
        )
        await session.flush()
        return node.id
    raise LookupError("no node has capacity")


async def release(session: AsyncSession, instance_id: UUID) -> None:
    placement = await session.get(InstancePlacement, instance_id)
    if placement is None:
        return
    locked = await _locked_allocation(session, placement.node_id)
    for key in RESOURCES:
        setattr(
            locked, USED[key], max(0, getattr(locked, USED[key]) - int(placement.reserved[key]))
        )
    await session.flush()


async def begin(session: AsyncSession, tenant_id: UUID, operation_type: str, ids: tuple[UUID, ...]):
    for instance in await lock_instances(session, tenant_id, ids):
        required = "PENDING" if operation_type == CREATE else "ACTIVE"
        if instance.lifecycle != required:
            raise Conflict(f"{operation_type} requires a {required} instance")
        if operation_type == DELETE:
            instance.lifecycle = "DELETING"
            instance.resource_version += 1
    await session.flush()


async def settle(session: AsyncSession, tenant_id: UUID, operation, state: str) -> None:
    if operation.type not in {CREATE, DELETE}:
        return
    ids = tuple(
        (
            await session.scalars(
                select(OperationFence.resource_id).where(
                    OperationFence.operation_id == operation.id
                )
            )
        ).all()
    )
    if not ids:
        return
    for instance in await lock_instances(session, tenant_id, ids):
        succeeded = state == "SUCCEEDED"
        if operation.type == CREATE:
            instance.lifecycle = "ACTIVE" if succeeded else "DELETED"
            gone = not succeeded
        else:
            instance.lifecycle = "DELETED" if succeeded else "ACTIVE"
            gone = succeeded
        instance.resource_version += 1
        if gone:
            await release(session, instance.id)
    await session.flush()


__all__ = ["Instance", "begin", "demand", "release", "reserve", "settle"]
