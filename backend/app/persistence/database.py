"""Transactions always bind a validated tenant UUID before exposing a session."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


class TenantDatabase:
    def __init__(self, url: str, *, pool_size: int = 5) -> None:
        self._engine = create_async_engine(
            url, pool_pre_ping=True, pool_size=pool_size, max_overflow=0
        )
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self, tenant_id: UUID) -> AsyncIterator[AsyncSession]:
        if not isinstance(tenant_id, UUID):
            raise TypeError("tenant_id must be a UUID from authenticated identity")
        async with self._sessions() as session, session.begin():
            role = (
                await session.execute(
                    text(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).scalar_one()
            if role:
                raise PermissionError("tenant connection must not use SUPERUSER or BYPASSRLS")
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
            session.info["tenant_id"] = tenant_id
            yield session

    async def close(self) -> None:
        await self._engine.dispose()


class NodeIdentityDatabase:

    def __init__(self, url: str, *, role: str = "kvm_node_identity") -> None:
        self._role = role
        self._engine = create_async_engine(url, pool_pre_ping=True)
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self, actor: str, trace_id: UUID) -> AsyncIterator[AsyncSession]:
        if not actor or not isinstance(trace_id, UUID):
            raise ValueError("trusted system actor and trace UUID required")
        async with self._sessions() as session, session.begin():
            record = (
                await session.execute(
                    text(
                        "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).one()
            if record.rolname != self._role or record.rolsuper or record.rolbypassrls:
                raise PermissionError("dedicated non-superuser node identity role required")
            session.info.update(system_actor=actor, trace_id=trace_id)
            yield session

    async def close(self) -> None:
        await self._engine.dispose()


class SystemDatabase:

    def __init__(self, url: str, *, role: str | None = None, pool_size: int = 5) -> None:
        self._role = role
        self._engine = create_async_engine(
            url, pool_pre_ping=True, pool_size=pool_size, max_overflow=0
        )
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self, actor: str, trace_id: UUID) -> AsyncIterator[AsyncSession]:
        if not actor or not isinstance(trace_id, UUID):
            raise ValueError("trusted system actor and trace UUID required")
        async with self._sessions() as session, session.begin():
            record = (
                await session.execute(
                    text(
                        "SELECT rolname, rolsuper, rolbypassrls,"
                        " pg_has_role(current_user, 'kvm_system', 'MEMBER') AS member"
                        " FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).one()
            if (
                record.rolsuper
                or record.rolbypassrls
                or not record.member
                or (self._role is not None and record.rolname != self._role)
            ):
                raise PermissionError("kvm_system member without SUPERUSER or BYPASSRLS required")
            session.info.update(system_actor=actor, trace_id=trace_id)
            yield session

    async def close(self) -> None:
        await self._engine.dispose()
