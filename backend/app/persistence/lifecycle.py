"""Instance lifecycle transitions driven by operations, plus the node capacity ledger."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.domain.operations import Conflict
from app.persistence.database import AsyncSession
from app.persistence.instances import lock_instances
from app.persistence.image_replicas import pool_key
from app.persistence.models import (
    Image,
    ImageReplica,
    ImageUse,
    Instance,
    InstanceSpec,
    InstancePlacement,
    Node,
    NodeAllocation,
    OperationFence,
)

RESOURCES = ("vcpu", "memory_mb", "disk_gb")
USED = {"vcpu": "vcpu_used", "memory_mb": "memory_mb_used", "disk_gb": "disk_gb_used"}
CREATE, DELETE = "INSTANCE_CREATE", "INSTANCE_DELETE"


class ImageNotUsable(LookupError):
    pass


class ImageNotSynced(LookupError):
    pass


async def lock_use(session: AsyncSession, name: str) -> ImageUse:
    await session.execute(insert(ImageUse).values(image_name=name).on_conflict_do_nothing())
    row = await session.scalar(
        select(ImageUse)
        .where(ImageUse.image_name == name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise RuntimeError("image usage row missing")
    return row


async def _pools_holding(session: AsyncSession, image: Image) -> set[str]:
    rows = await session.scalars(
        select(ImageReplica.pool_key).where(
            ImageReplica.image_id == image.id,
            ImageReplica.present.is_(True),
            ImageReplica.state != "CORRUPT",
        )
    )
    return set(rows.all())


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
    session: AsyncSession,
    tenant_id: UUID,
    instance_id: UUID,
    need: dict[str, int],
    image: str | None = None,
    require_registered: bool = False,
) -> UUID:
    holding: set[str] | None = None
    if image is not None:
        use = await lock_use(session, image)
        use.use_count += 1
        registered = await session.scalar(select(Image).where(Image.name == image))
        if registered is None:
            if require_registered:
                raise ImageNotUsable(f"image {image} is not registered")
        elif registered.status != "READY":
            raise ImageNotUsable(f"image {image} is {registered.status}")
        else:
            holding = await _pools_holding(session, registered)
    candidates = (
        await session.execute(
            select(Node, NodeAllocation)
            .outerjoin(NodeAllocation, NodeAllocation.node_id == Node.id)
            .where(Node.status == "ONLINE")
            .order_by(Node.id)
        )
    ).all()
    if holding is not None:
        candidates = [row for row in candidates if pool_key(row[0]) in holding]
        if not candidates:
            raise ImageNotSynced(f"image {image} is not present on any online node")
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
    spec = await session.get(InstanceSpec, instance_id)
    name = spec.payload.get("image") if spec is not None else None
    if name:
        use = await lock_use(session, name)
        use.use_count = max(0, use.use_count - 1)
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


__all__ = [
    "ImageNotSynced",
    "ImageNotUsable",
    "Instance",
    "lock_use",
    "begin",
    "demand",
    "release",
    "reserve",
    "settle",
]
