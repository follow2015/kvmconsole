"""Identity SQL remains behind the tenant-bound persistence boundary."""

from uuid import UUID

from sqlalchemy import func, select

from app.persistence.database import AsyncSession
from app.persistence.models import ProjectMembership, Tenant, UserAccount, UserSession


class IdentityRepository:
    def add_session(self, session: AsyncSession, record: UserSession) -> None:
        session.add(record)

    async def account(self, session: AsyncSession, username: str) -> UserAccount | None:
        return await session.scalar(
            select(UserAccount).where(
                UserAccount.username == username, UserAccount.active.is_(True)
            )
        )

    async def valid_session(
        self, session: AsyncSession, session_id: UUID, user_id: UUID, *, lock: bool = False
    ) -> UserSession | None:
        query = (
            select(UserSession)
            .join(UserAccount, UserAccount.id == UserSession.user_id)
            .join(Tenant, Tenant.id == UserSession.tenant_id)
            .where(
                UserSession.id == session_id,
                UserSession.user_id == user_id,
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > func.clock_timestamp(),
                UserAccount.active.is_(True),
                Tenant.status == "ACTIVE",
            )
        )
        if lock:
            query = query.with_for_update(of=UserSession)
        return await session.scalar(query.execution_options(populate_existing=True))

    async def membership(
        self, session: AsyncSession, user_id: UUID, project_id: UUID
    ) -> str | None:
        return await session.scalar(
            select(ProjectMembership.role).where(
                ProjectMembership.user_id == user_id, ProjectMembership.project_id == project_id
            )
        )

    async def active_tenant(self, session: AsyncSession) -> bool:
        return await session.scalar(select(Tenant.id).where(Tenant.status == "ACTIVE")) is not None
