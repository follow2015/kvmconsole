"""Atomic enrollment and certificate lifecycle for the dedicated identity role."""

import secrets
from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID, uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from sqlalchemy import func, select, text

from app.domain.operations import Conflict
from app.persistence.database import AsyncSession, NodeIdentityDatabase
from app.persistence.models import (
    Node,
    NodeCertificate,
    NodeEnrollment,
    NodeIdentityEvent,
    SystemAuditEvent,
)
from app.security.node_certificates import NodeCA
from app.security.tokens import token_hash


def system_audit(session: AsyncSession, node_id: UUID, action: str, detail: dict) -> None:
    session.add(
        SystemAuditEvent(
            node_id=node_id,
            actor=session.info["system_actor"],
            trace_id=session.info["trace_id"],
            action=action,
            detail=detail,
        )
    )


LEGACY_SERVER_SANS_REMOVAL = "2026-12-31"


class NodeIdentityRepository:
    def __init__(
        self,
        database: NodeIdentityDatabase,
        ca: NodeCA,
        *,
        allow_legacy_server_sans: bool = False,
    ):
        self.database = database
        self.ca = ca
        self.allow_legacy_server_sans = allow_legacy_server_sans

    async def _node(self, session: AsyncSession, node_id: UUID) -> Node:
        node = await session.scalar(
            select(Node)
            .where(Node.id == node_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if node is None:
            raise LookupError("registered node not found")
        return node

    async def bootstrap(
        self, actor: str, trace: UUID, node_id: UUID, lifetime_seconds: int = 600
    ) -> str:
        if not 1 <= lifetime_seconds <= 3600:
            raise ValueError("bootstrap validity must be 1..3600 seconds")
        raw = secrets.token_urlsafe(48)
        async with self.database.transaction(actor, trace) as session:
            node = await self._node(session, node_id)
            if node.status != "ENROLLING":
                raise Conflict("bootstrap requires ENROLLING node")
            now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            existing = (
                await session.scalars(
                    select(NodeEnrollment).where(
                        NodeEnrollment.node_id == node_id, NodeEnrollment.consumed_at.is_(None)
                    )
                )
            ).all()
            for enrollment in existing:
                enrollment.consumed_at = now
            session.add(
                NodeEnrollment(
                    node_id=node_id,
                    token_hash=token_hash(raw),
                    expires_at=now + timedelta(seconds=lifetime_seconds),
                )
            )
            system_audit(session, node_id, "NODE_BOOTSTRAP_CREATED", {})
        return raw

    def _record(
        self, node_id: UUID, certificate: x509.Certificate, purpose: str
    ) -> NodeCertificate:
        return NodeCertificate(
            id=uuid4(),
            node_id=node_id,
            fingerprint=certificate.fingerprint(hashes.SHA256()).hex(),
            serial=str(certificate.serial_number),
            purpose=purpose,
            certificate_pem=certificate.public_bytes(serialization.Encoding.PEM).decode(),
            not_before=certificate.not_valid_before_utc,
            not_after=certificate.not_valid_after_utc,
        )

    async def enroll(self, token: str, csr_pem: bytes, trace: UUID) -> str:
        async with self.database.transaction("bootstrap", trace) as session:
            enrollment = await session.scalar(
                select(NodeEnrollment).where(NodeEnrollment.token_hash == token_hash(token))
            )
            if enrollment is None:
                raise PermissionError("invalid bootstrap credential")
            node = await self._node(session, enrollment.node_id)
            await session.refresh(enrollment)
            now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            if (
                node.status != "ENROLLING"
                or enrollment.consumed_at is not None
                or enrollment.expires_at <= now
            ):
                raise PermissionError("bootstrap expired, consumed or node unavailable")
            certificate = self.ca.issue(node.id, csr_pem, "CLIENT")
            record = self._record(node.id, certificate, "CLIENT")
            session.add(record)
            enrollment.consumed_at = now
            node.status = "OFFLINE"
            system_audit(session, node.id, "NODE_ENROLLED", {"fingerprint": record.fingerprint})
            return record.certificate_pem

    async def _authenticate(
        self, session: AsyncSession, certificate_pem: bytes, expected_node: UUID, purpose: str
    ) -> NodeCertificate:
        certificate = self.ca.verify(
            certificate_pem,
            expected_node,
            purpose,
            allow_legacy_server_sans=self.allow_legacy_server_sans,
        )
        node = await self._node(session, expected_node)
        record = await session.scalar(
            select(NodeCertificate).where(
                NodeCertificate.node_id == expected_node,
                NodeCertificate.fingerprint == certificate.fingerprint(hashes.SHA256()).hex(),
            )
        )
        now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
        if (
            node.status in {"ENROLLING", "QUARANTINED"}
            or record is None
            or record.purpose != purpose
            or record.revoked_at is not None
            or (record.retire_at is not None and record.retire_at <= now)
        ):
            raise PermissionError("node certificate is not admitted")
        return record

    async def authenticate(
        self, certificate_pem: bytes, expected_node: UUID, purpose: str = "CLIENT"
    ) -> UUID:
        async with self.database.transaction("tls-peer-check", uuid4()) as session:
            record = await self._authenticate(session, certificate_pem, expected_node, purpose)
            return record.node_id

    async def rotate(
        self,
        current_pem: bytes,
        expected_node: UUID,
        csr_pem: bytes,
        trace: UUID,
        *,
        purpose: str = "CLIENT",
        overlap_seconds: int = 3600,
    ) -> str:
        if not 1 <= overlap_seconds <= 86400 or purpose not in {"CLIENT", "SERVER"}:
            raise ValueError("explicit purpose and bounded overlap required")
        async with self.database.transaction("node:" + str(expected_node), trace) as session:
            await self._authenticate(session, current_pem, expected_node, "CLIENT")
            certificate = self.ca.issue(expected_node, csr_pem, purpose)
            now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            records = (
                await session.scalars(
                    select(NodeCertificate).where(
                        NodeCertificate.node_id == expected_node,
                        NodeCertificate.purpose == purpose,
                        NodeCertificate.revoked_at.is_(None),
                    )
                )
            ).all()
            for old in records:
                cutoff = min(now + timedelta(seconds=overlap_seconds), old.not_after)
                old.retire_at = min(old.retire_at, cutoff) if old.retire_at else cutoff
            record = self._record(expected_node, certificate, purpose)
            session.add(record)
            system_audit(
                session,
                expected_node,
                "NODE_CERT_ROTATED",
                {"fingerprint": record.fingerprint, "purpose": purpose},
            )
            return record.certificate_pem

    async def quarantine(self, actor: str, trace: UUID, node_id: UUID, reason: str) -> None:
        if not reason.strip():
            raise ValueError("quarantine requires a reason")
        async with self.database.transaction(actor, trace) as session:
            node = await self._node(session, node_id)
            node.status = "QUARANTINED"
            now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            records = (
                await session.scalars(
                    select(NodeCertificate).where(
                        NodeCertificate.node_id == node_id, NodeCertificate.revoked_at.is_(None)
                    )
                )
            ).all()
            for record in records:
                record.revoked_at = now
            session.add(NodeIdentityEvent(node_id=node_id, action="CLOSE_NODE_SESSIONS"))
            system_audit(session, node_id, "NODE_QUARANTINED", {"reason": reason})
            await session.execute(
                text("SELECT pg_notify('kvm_node_identity', :node)"), {"node": str(node_id)}
            )

    async def revoke(
        self, actor: str, trace: UUID, node_id: UUID, fingerprint: str, reason: str
    ) -> None:
        if not reason.strip():
            raise ValueError("revocation requires a reason")
        async with self.database.transaction(actor, trace) as session:
            await self._node(session, node_id)
            record = await session.scalar(
                select(NodeCertificate).where(
                    NodeCertificate.node_id == node_id, NodeCertificate.fingerprint == fingerprint
                )
            )
            if record is None:
                raise LookupError("node certificate not found")
            record.revoked_at = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            session.add(
                NodeIdentityEvent(
                    node_id=node_id, action="CLOSE_CERT_SESSIONS", fingerprint=fingerprint
                )
            )
            system_audit(
                session,
                node_id,
                "NODE_CERT_REVOKED",
                {"fingerprint": fingerprint, "reason": reason},
            )
            await session.execute(
                text("SELECT pg_notify('kvm_node_identity', :node)"), {"node": str(node_id)}
            )

    async def heartbeat(
        self,
        certificate_pem: bytes,
        expected_node: UUID,
        agent_version: str,
        *,
        ready: bool = False,
        capacity: dict[str, int] | None = None,
        operations: Sequence[str] | None = None,
    ) -> None:
        async with self.database.transaction("node:" + str(expected_node), uuid4()) as session:
            await self._authenticate(session, certificate_pem, expected_node, "CLIENT")
            node = await self._node(session, expected_node)
            node.last_seen_at = (await session.execute(select(func.clock_timestamp()))).scalar_one()
            usable = (
                ready
                and capacity is not None
                and all(
                    type(capacity.get(key)) is int and capacity[key] > 0
                    for key in ("vcpu", "memory_mb", "disk_gb")
                )
            )
            node.capacity = capacity if usable and capacity is not None else {}
            node.capabilities = {
                "ready": usable,
                "agent_version": agent_version,
                "protocol_version": 1,
                "operations": sorted(set(operations or [])) if usable else [],
            }
            if node.status in {"ONLINE", "OFFLINE"}:
                node.status = "ONLINE" if usable else "OFFLINE"

    async def mark_stale_offline(self, actor: str, trace: UUID, stale_seconds: int) -> list[UUID]:
        if not 5 <= stale_seconds <= 86400:
            raise ValueError("stale threshold must be 5..86400 seconds")
        async with self.database.transaction(actor, trace) as session:
            nodes = (
                await session.scalars(
                    select(Node)
                    .where(
                        Node.status == "ONLINE",
                        Node.last_seen_at
                        < func.clock_timestamp() - timedelta(seconds=stale_seconds),
                    )
                    .order_by(Node.id)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).all()
            for node in nodes:
                node.status = "OFFLINE"
                system_audit(
                    session, node.id, "NODE_STALE_OFFLINE", {"stale_seconds": stale_seconds}
                )
            return [node.id for node in nodes]
