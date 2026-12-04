"""Replica SQL: which pool holds which image, and the work queue that converges it."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import String, cast, delete, func, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert

from app.persistence.database import AsyncSession
from app.persistence.models import Image, ImageReplica, Node

MAX_ATTEMPTS = 8
UNAVAILABLE = ("ENROLLING", "QUARANTINED")


def pool_key(node: Node) -> str:
    return node.image_pool or f"node:{node.id}"


def _lease(seconds: int):
    return func.clock_timestamp() + literal_column(f"interval '{int(seconds)} seconds'")


class ReplicaRepository:
    async def nodes(self, session: AsyncSession, node_ids: list[UUID] | None = None) -> list[Node]:
        query = select(Node).where(Node.status.not_in(UNAVAILABLE)).order_by(Node.id)
        if node_ids is not None:
            query = query.where(Node.id.in_(node_ids))
        rows = list((await session.scalars(query)).all())
        if node_ids is not None and len(rows) != len(set(node_ids)):
            raise LookupError("node not found or not admitted")
        return rows

    async def pools(self, session: AsyncSession) -> dict[str, list[Node]]:
        grouped: dict[str, list[Node]] = {}
        for node in await self.nodes(session):
            grouped.setdefault(pool_key(node), []).append(node)
        return grouped

    async def assign_pool(
        self, session: AsyncSession, pool: str | None, node_ids: list[UUID]
    ) -> None:
        nodes = await self.nodes(session, node_ids)
        for node in nodes:
            node.image_pool = pool
        await session.flush()

    async def for_image(self, session: AsyncSession, image_id: UUID) -> list[ImageReplica]:
        return list(
            (
                await session.scalars(
                    select(ImageReplica)
                    .where(ImageReplica.image_id == image_id)
                    .order_by(ImageReplica.pool_key)
                )
            ).all()
        )

    async def has_any(self, session: AsyncSession, image_id: UUID) -> bool:
        return (
            await session.scalar(
                select(ImageReplica.image_id).where(ImageReplica.image_id == image_id).limit(1)
            )
            is not None
        )

    async def request_sync(self, session: AsyncSession, image_id: UUID, keys: set[str]) -> int:
        busy = 0
        if keys:
            running = await session.scalars(
                select(ImageReplica.pool_key).where(
                    ImageReplica.image_id == image_id,
                    ImageReplica.pool_key.in_(keys),
                    ImageReplica.state == "RUNNING",
                )
            )
            busy = len(set(running.all()))
        for key in sorted(keys):
            statement = insert(ImageReplica).values(image_id=image_id, pool_key=key)
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[ImageReplica.image_id, ImageReplica.pool_key],
                    set_={
                        "action": "SYNC",
                        "state": "PENDING",
                        "attempts": 0,
                        "error": None,
                        "op_id": None,
                        "lease_expires_at": None,
                        "next_attempt_at": func.now(),
                        "updated_at": func.now(),
                    },
                    where=(ImageReplica.state != "PRESENT") & (ImageReplica.state != "RUNNING"),
                )
            )
        return busy

    async def request_action(
        self, session: AsyncSession, image_id: UUID, keys: set[str], action: str
    ) -> int:
        busy = 0
        if keys:
            running_query = select(ImageReplica.pool_key).where(
                ImageReplica.image_id == image_id,
                ImageReplica.pool_key.in_(keys),
                ImageReplica.state == "RUNNING",
            )
            if action == "VERIFY":
                running_query = running_query.where(ImageReplica.present.is_(True))
            running = await session.scalars(running_query)
            busy = len(set(running.all()))
        query = (
            update(ImageReplica)
            .where(
                ImageReplica.image_id == image_id,
                ImageReplica.pool_key.in_(keys),
                ImageReplica.state != "RUNNING",
            )
            .values(
                action=action,
                state="PENDING",
                attempts=0,
                error=None,
                op_id=None,
                lease_expires_at=None,
                next_attempt_at=func.now(),
                updated_at=func.now(),
            )
        )
        if action == "VERIFY":
            query = query.where(ImageReplica.present.is_(True))
        await session.execute(query)
        return busy

    async def claim(self, session: AsyncSession, lease_seconds: int) -> ImageReplica | None:
        replica = await session.scalar(
            select(ImageReplica)
            .where(
                (
                    (ImageReplica.state == "PENDING")
                    & (ImageReplica.next_attempt_at <= func.clock_timestamp())
                )
                | (
                    (ImageReplica.state == "RUNNING")
                    & (ImageReplica.lease_expires_at < func.clock_timestamp())
                )
            )
            .order_by(ImageReplica.next_attempt_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if replica is None:
            return None
        replica.state = "RUNNING"
        replica.op_id = replica.op_id or uuid4()
        replica.lease_expires_at = _lease(lease_seconds)
        await session.flush()
        await session.refresh(replica)
        return replica

    async def renew(
        self, session: AsyncSession, image_id: UUID, key: str, op_id: UUID, lease_seconds: int
    ) -> bool:
        return (
            await session.scalar(
                update(ImageReplica)
                .where(
                    ImageReplica.image_id == image_id,
                    ImageReplica.pool_key == key,
                    ImageReplica.state == "RUNNING",
                    ImageReplica.op_id == op_id,
                )
                .values(lease_expires_at=_lease(lease_seconds))
                .returning(ImageReplica.image_id)
            )
            is not None
        )

    async def online_nodes(
        self, session: AsyncSession, key: str, prefer: UUID | None
    ) -> list[UUID]:
        rows = (
            await session.execute(
                select(Node.id)
                .where(
                    Node.status == "ONLINE",
                    func.coalesce(Node.image_pool, "node:" + cast(Node.id, String)) == key,
                )
                .order_by(Node.id)
            )
        ).scalars()
        ids = list(rows)
        if prefer is not None and prefer in ids:
            ids.remove(prefer)
            ids.insert(0, prefer)
        return ids

    async def image(self, session: AsyncSession, image_id: UUID) -> Image | None:
        return await session.get(Image, image_id)

    async def locked(
        self, session: AsyncSession, image_id: UUID, key: str, op_id: UUID
    ) -> ImageReplica | None:
        return await session.scalar(
            select(ImageReplica)
            .where(
                ImageReplica.image_id == image_id,
                ImageReplica.pool_key == key,
                ImageReplica.op_id == op_id,
                ImageReplica.state == "RUNNING",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def succeed(
        self,
        session: AsyncSession,
        replica: ImageReplica,
        node_id: UUID | None,
        sha256: str | None,
        size: int | None,
        matches: bool,
    ) -> None:
        if replica.action == "REMOVE":
            await session.execute(
                delete(ImageReplica).where(
                    ImageReplica.image_id == replica.image_id,
                    ImageReplica.pool_key == replica.pool_key,
                )
            )
            return
        replica.node_id = node_id
        replica.sha256_seen, replica.size_seen = sha256, size
        replica.op_id = None
        replica.lease_expires_at = None
        replica.attempts = 0
        replica.updated_at = func.now()
        if matches:
            replica.state, replica.present, replica.error = "PRESENT", True, None
            replica.verified_at = func.now()
            if replica.action == "SYNC":
                replica.synced_at = func.now()
        else:
            replica.state, replica.present = "CORRUPT", False
            replica.error = "pool content does not match the registered sha256"
        await session.flush()
        await session.refresh(replica)

    async def fail(
        self, session: AsyncSession, replica: ImageReplica, error: str, *, permanent: bool
    ) -> None:
        replica.attempts += 1
        replica.error = error[:500]
        replica.op_id = None
        replica.lease_expires_at = None
        replica.updated_at = func.now()
        if permanent or replica.attempts >= MAX_ATTEMPTS:
            replica.state = "FAILED"
        else:
            replica.state = "PENDING"
            replica.next_attempt_at = func.clock_timestamp() + timedelta(
                seconds=min(300, 5 * 2**replica.attempts)
            )
        await session.flush()
        await session.refresh(replica)
