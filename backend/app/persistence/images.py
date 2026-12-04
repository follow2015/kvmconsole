"""Image catalogue SQL: platform-wide rows, usable from tenant (API) and system (worker) sessions."""

from uuid import UUID

from sqlalchemy import delete, func, literal_column, select, update
from sqlalchemy.exc import IntegrityError

from app.domain.operations import Conflict
from app.persistence.database import AsyncSession
from app.persistence.models import ImageUse, Image, SystemSetting, UserAccount

STORE_KEY = "image_store_dir"
SOURCES_KEY = "image_source_hosts"


def _lease(seconds: int):
    return func.clock_timestamp() + literal_column(f"interval '{int(seconds)} seconds'")


class ImageRepository:
    async def is_platform_admin(self, session: AsyncSession, user_id: UUID) -> bool:
        return bool(
            await session.scalar(
                select(UserAccount.platform_admin).where(
                    UserAccount.id == user_id, UserAccount.active.is_(True)
                )
            )
        )

    async def add(
        self,
        session: AsyncSession,
        *,
        name: str,
        description: str,
        status: str,
        created_by: UUID,
        source_url: str | None = None,
        expected_sha256: str | None = None,
    ) -> Image:
        image = Image(
            name=name,
            description=description,
            status=status,
            source_url=source_url,
            sha256=expected_sha256,
            hash_source="EXPECTED" if expected_sha256 else None,
            created_by=created_by,
        )
        session.add(image)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise Conflict("image name already exists") from exc
        return image

    async def get(
        self, session: AsyncSession, image_id: UUID, *, lock: bool = False
    ) -> Image | None:
        query = select(Image).where(Image.id == image_id)
        if lock:
            query = query.with_for_update()
        return await session.scalar(query.execution_options(populate_existing=True))

    async def list(self, session: AsyncSession) -> list[Image]:
        return list((await session.scalars(select(Image).order_by(Image.name))).all())

    async def usage(self, session: AsyncSession, names: list[str]) -> dict[str, int]:
        if not names:
            return {}
        rows = await session.execute(
            select(ImageUse.image_name, ImageUse.use_count).where(ImageUse.image_name.in_(names))
        )
        return dict(rows.all())

    async def finalize(
        self, session: AsyncSession, image: Image, size: int, sha256: str, hash_source: str
    ) -> None:
        image.status = "READY"
        image.size_bytes = size
        image.sha256 = sha256
        image.hash_source = hash_source
        image.error = None
        image.lease_expires_at = None
        image.last_verified_at = func.now()
        image.updated_at = func.now()
        await session.flush()
        await session.refresh(image)

    async def fail(self, session: AsyncSession, image: Image, error: str) -> None:
        image.status = "FAILED"
        image.error = error[:500]
        image.lease_expires_at = None
        image.updated_at = func.now()
        await session.flush()
        await session.refresh(image)

    async def note_error(self, session: AsyncSession, image: Image, error: str) -> None:
        image.error = error[:500]
        image.updated_at = func.now()
        await session.flush()
        await session.refresh(image)

    async def reopen(self, session: AsyncSession, image: Image, status: str) -> None:
        image.status = status
        image.error = None
        image.progress_bytes = 0
        image.lease_expires_at = None
        image.updated_at = func.now()
        await session.flush()
        await session.refresh(image)

    async def record_verification(self, session: AsyncSession, image: Image, ok: bool) -> None:
        image.status = "READY" if ok else "CORRUPT"
        image.error = None if ok else "stored content does not match the registered sha256"
        image.last_verified_at = func.now()
        image.updated_at = func.now()
        await session.flush()
        await session.refresh(image)

    async def remove(self, session: AsyncSession, image_id: UUID) -> None:
        await session.execute(delete(Image).where(Image.id == image_id))

    async def claim_fetch(self, session: AsyncSession, lease_seconds: int) -> Image | None:
        image = await session.scalar(
            select(Image)
            .where(
                Image.status == "FETCHING",
                (Image.lease_expires_at.is_(None))
                | (Image.lease_expires_at < func.clock_timestamp()),
            )
            .order_by(Image.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if image is None:
            return None
        await session.execute(
            update(Image).where(Image.id == image.id).values(lease_expires_at=_lease(lease_seconds))
        )
        await session.refresh(image)
        return image

    async def renew_fetch(
        self, session: AsyncSession, image_id: UUID, progress: int, lease_seconds: int
    ) -> bool:
        return (
            await session.scalar(
                update(Image)
                .where(Image.id == image_id, Image.status == "FETCHING")
                .values(progress_bytes=progress, lease_expires_at=_lease(lease_seconds))
                .returning(Image.id)
            )
            is not None
        )

    async def setting(self, session: AsyncSession, key: str) -> dict | None:
        return await session.scalar(select(SystemSetting.value).where(SystemSetting.key == key))

    async def put_setting(self, session: AsyncSession, key: str, value: dict) -> None:
        record = await session.get(SystemSetting, key)
        if record is None:
            session.add(SystemSetting(key=key, value=value))
        else:
            record.value = value
            record.updated_at = func.now()
        await session.flush()
