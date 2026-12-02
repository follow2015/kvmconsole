"""Resolves a node to its dial address and the DB-admitted SERVER leaf certificates to pin."""

from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select

from app.persistence.database import SystemDatabase
from app.persistence.models import Node, NodeCertificate


class NodeUnavailable(Exception):
    pass


@dataclass(frozen=True)
class AgentTarget:
    node_id: UUID
    address: str
    trust_pem: bytes


class NodeDirectory:
    def __init__(self, system: SystemDatabase):
        self.system = system

    async def resolve(self, node_id: UUID) -> AgentTarget:
        async with self.system.transaction("worker:directory", uuid4()) as session:
            node = await session.get(Node, node_id)
            if node is None or node.status in {"ENROLLING", "QUARANTINED"}:
                raise NodeUnavailable("node is not admitted")
            pems = list(
                (
                    await session.scalars(
                        select(NodeCertificate.certificate_pem)
                        .where(
                            NodeCertificate.node_id == node_id,
                            NodeCertificate.purpose == "SERVER",
                            NodeCertificate.revoked_at.is_(None),
                            NodeCertificate.not_before <= func.clock_timestamp(),
                            NodeCertificate.not_after > func.clock_timestamp(),
                            or_(
                                NodeCertificate.retire_at.is_(None),
                                NodeCertificate.retire_at > func.clock_timestamp(),
                            ),
                        )
                        .order_by(NodeCertificate.id)
                    )
                ).all()
            )
        if not pems:
            raise NodeUnavailable("node has no admitted server certificate")
        parts = urlsplit(node.agent_endpoint)
        if parts.scheme != "https" or not parts.hostname or parts.port is None:
            raise NodeUnavailable("node agent endpoint must be https://host:port")
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return AgentTarget(node_id, f"{host}:{parts.port}", "".join(pems).encode())
