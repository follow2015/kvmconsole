"""Database-authoritative sessions, atomic refresh rotation and replay revocation."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.domain.operations import Actor
from app.persistence.database import TenantDatabase
from app.persistence.identity import IdentityRepository
from app.persistence.instances import audit
from app.persistence.models import UserSession
from app.security.tokens import TokenCodec, password_hash, token_hash, unauthorized, verify_password


class AuthService:
    def __init__(self, database: TenantDatabase, codec: TokenCodec):
        self.database = database
        self.codec = codec
        self.repository = IdentityRepository()
        self._dummy_hash: str | None = None

    def _tokens(self, record: UserSession) -> dict:
        remaining = record.expires_at - datetime.now(UTC)
        return {
            "access_token": self.codec.issue(
                record.tenant_id,
                record.user_id,
                record.id,
                "access",
                record.refresh_generation,
                min(timedelta(minutes=5), remaining),
            ),
            "refresh_token": self.codec.issue(
                record.tenant_id,
                record.user_id,
                record.id,
                "refresh",
                record.refresh_generation,
                remaining,
            ),
            "token_type": "bearer",
            "expires_in": min(300, max(0, int(remaining.total_seconds()))),
        }

    async def login(self, tenant: UUID, username: str, password: str, trace: UUID) -> dict:
        if self._dummy_hash is None:
            self._dummy_hash = await asyncio.to_thread(password_hash, secrets.token_urlsafe(32))
        async with self.database.transaction(tenant) as session:
            user = await self.repository.account(session, username)
            encoded = user.password_hash if user else self._dummy_hash
            valid = await asyncio.to_thread(verify_password, encoded, password)
            if not user or not valid or not await self.repository.active_tenant(session):
                raise unauthorized()
            record = UserSession(
                id=uuid4(),
                tenant_id=tenant,
                user_id=user.id,
                refresh_generation=0,
                expires_at=datetime.now(UTC) + timedelta(days=7),
                refresh_hash="",
            )
            tokens = self._tokens(record)
            record.refresh_hash = token_hash(tokens["refresh_token"])
            self.repository.add_session(session, record)
            audit(session, Actor(tenant, str(user.id), trace), "USER_LOGIN", record.id, {})
            return tokens

    async def authenticate(self, token: str, trace: UUID) -> tuple[Actor, UUID]:
        claims = self.codec.decode(token, "access")
        tenant, user, session_id = UUID(claims["tid"]), UUID(claims["sub"]), UUID(claims["sid"])
        async with self.database.transaction(tenant) as session:
            if not await self.repository.valid_session(session, session_id, user):
                raise unauthorized()
        return Actor(tenant, str(user), trace), session_id

    async def refresh(self, token: str, trace: UUID) -> dict:
        claims = self.codec.decode(token, "refresh")
        tenant, user, session_id = UUID(claims["tid"]), UUID(claims["sub"]), UUID(claims["sid"])
        tokens = None
        async with self.database.transaction(tenant) as session:
            record = await self.repository.valid_session(session, session_id, user, lock=True)
            if record:
                actor = Actor(tenant, str(user), trace)
                if record.refresh_generation != claims["gen"] or not secrets.compare_digest(
                    record.refresh_hash, token_hash(token)
                ):
                    record.revoked_at = datetime.now(UTC)
                    audit(session, actor, "REFRESH_REPLAY_REVOKED", record.id, {})
                else:
                    record.refresh_generation += 1
                    tokens = self._tokens(record)
                    record.refresh_hash = token_hash(tokens["refresh_token"])
                    audit(
                        session,
                        actor,
                        "REFRESH_ROTATED",
                        record.id,
                        {"generation": record.refresh_generation},
                    )
        if tokens is None:
            raise unauthorized()
        return tokens

    async def logout(self, actor: Actor, session_id: UUID) -> None:
        async with self.database.transaction(actor.tenant_id) as session:
            record = await self.repository.valid_session(
                session, session_id, UUID(actor.subject), lock=True
            )
            if record:
                record.revoked_at = datetime.now(UTC)
                audit(session, actor, "USER_LOGOUT", record.id, {})
