"""Bounded HTTP/1.1 over mutual TLS with database admission on every request.

TLS owns peer certificates. No proxy identity headers are trusted. Each process
revalidates its own live sockets against authoritative DB state, so revocation,
retirement and expiry close idle sessions even when notifications are lost.
"""

import asyncio
import json
import ssl
from contextlib import suppress
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

import h11
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.logging import get_logger
from app.persistence.node_identity import NodeIdentityRepository
from app.persistence.node_sync import NodeSyncRepository
from app.schemas.node_sync import SyncRequest
from app.transport.framing import new_connection, read_request, respond

logger = get_logger(__name__)

SYNC_PATH = b"/internal/v1/sync"
SYNC_BODY_LIMIT = 262144


def server_context(certificate_file: str, key_file: str, ca_file: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=ca_file)
    context.load_cert_chain(certificate_file, key_file)
    context.set_alpn_protocols(["http/1.1"])
    return context


def peer_identity(writer: asyncio.StreamWriter) -> tuple[UUID, bytes]:
    connection = writer.get_extra_info("ssl_object")
    if connection is None or not connection.getpeercert(binary_form=True):
        raise PermissionError("verified TLS peer certificate required")
    certificate = x509.load_der_x509_certificate(connection.getpeercert(binary_form=True))
    uris = certificate.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.UniformResourceIdentifier)
    prefix = "spiffe://kvmconsole/nodes/"
    if len(uris) != 1 or not uris[0].startswith(prefix):
        raise PermissionError("single node URI required")
    node_id = UUID(uris[0][len(prefix) :])
    if uris[0] != prefix + str(node_id):
        raise PermissionError("canonical node URI required")
    return node_id, certificate.public_bytes(serialization.Encoding.PEM)


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_version: str = Field(min_length=1, max_length=100)
    protocol_version: int = Field(ge=1, le=1)
    ready: bool = False
    capacity: NodeCapacity | None = None
    operations: list[
        Literal[
            "INSTANCE_CREATE",
            "INSTANCE_DELETE",
            "INSTANCE_START",
            "INSTANCE_STOP",
            "INSTANCE_REBOOT",
            "IMAGE_SYNC",
            "IMAGE_VERIFY",
            "IMAGE_REMOVE",
        ]
    ] = Field(default_factory=list, max_length=32)


class NodeCapacity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    vcpu: int = Field(ge=0, le=1_048_576)
    memory_mb: int = Field(ge=0, le=1_099_511_627_776)
    disk_gb: int = Field(ge=0, le=1_099_511_627_776)


class RotateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    csr_pem: str = Field(min_length=1, max_length=8192)
    purpose: Literal["CLIENT", "SERVER"] = "CLIENT"
    overlap_seconds: int = Field(default=3600, ge=60, le=86400)


@dataclass(frozen=True)
class Peer:
    node_id: UUID
    certificate: bytes


class ReportListener:
    def __init__(
        self,
        identity: NodeIdentityRepository,
        context: ssl.SSLContext,
        *,
        poll_seconds: float = 1,
        request_seconds: float = 10,
        max_connections: int = 256,
        sync: NodeSyncRepository | None = None,
        stale_seconds: int = 15,
        sweep_interval: float = 5,
    ):
        if (
            not 0.05 <= poll_seconds <= 10
            or not 0.1 <= request_seconds <= 60
            or not 1 <= max_connections <= 10000
        ):
            raise ValueError("bounded polling, request timeout and connection limit required")
        if not 5 <= stale_seconds <= 86400 or not 0.5 <= sweep_interval <= 3600:
            raise ValueError("bounded stale threshold and sweep interval required")
        if (
            context.verify_mode != ssl.CERT_REQUIRED
            or context.minimum_version < ssl.TLSVersion.TLSv1_3
        ):
            raise ValueError("TLS 1.3 and required client certificates must be configured")
        self.identity = identity
        self.sync = sync
        self.context = context
        self.poll_seconds = poll_seconds
        self.request_seconds = request_seconds
        self.max_connections = max_connections
        self.stale_seconds = stale_seconds
        self.sweep_interval = sweep_interval
        self._last_sweep = 0.0
        self._server: asyncio.Server | None = None
        self._connections: dict[asyncio.StreamWriter, Peer | None] = {}
        self._tasks: set[asyncio.Task] = set()
        self._poll: asyncio.Task | None = None

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        if self._server is not None:
            raise RuntimeError("listener already started")
        self._server = await asyncio.start_server(
            self._accept,
            host,
            port,
            ssl=self.context,
            ssl_handshake_timeout=5,
            ssl_shutdown_timeout=1,
            limit=32768,
        )
        self._poll = asyncio.create_task(self._revalidate())
        return self._server.sockets[0].getsockname()[1]

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) >= self.max_connections:
            writer.transport.abort()
            return
        self._connections[writer] = None
        task = asyncio.create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _check(self, peer: Peer) -> None:
        async with asyncio.timeout(self.request_seconds):
            await self.identity.authenticate(peer.certificate, peer.node_id)

    async def _revalidate(self) -> None:
        while True:
            await asyncio.sleep(self.poll_seconds)

            # Stale nodes must become OFFLINE or scheduling/alerting has no
            # trustworthy basis. Run in the same background loop as connection
            # revalidation so no extra service/entrypoint is required; DB errors
            # are isolated so one bad sweep cannot kill the revalidation task.
            now = asyncio.get_running_loop().time()
            if now - self._last_sweep >= self.sweep_interval:
                self._last_sweep = now
                try:
                    stale = await self.identity.mark_stale_offline(
                        "report-listener-sweep", uuid4(), self.stale_seconds
                    )
                    if stale:
                        logger.info("marked %d stale nodes OFFLINE", len(stale))
                except SQLAlchemyError, OSError, ValueError, TimeoutError:
                    logger.warning("stale-offline sweep failed; will retry next interval")

            # Every replica checks its own connections; no shared event cursor can
            # cause another replica to miss revocation. DB errors fail closed.
            async def validate(writer: asyncio.StreamWriter, peer: Peer | None) -> None:
                if peer is None:
                    return
                try:
                    await self._check(peer)
                except (
                    PermissionError,
                    ValueError,
                    LookupError,
                    InvalidSignature,
                    x509.ExtensionNotFound,
                    SQLAlchemyError,
                    TimeoutError,
                ):
                    writer.transport.abort()

            # One unexpected exception must not kill the revalidation task forever:
            # otherwise revoked/quarantined connections would never be closed on
            # this replica. Isolate per-connection failures and keep the loop alive.
            results = await asyncio.gather(
                *(validate(writer, peer) for writer, peer in tuple(self._connections.items())),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    logger.warning("revalidate error: %r", result)

    async def _route(
        self,
        protocol: h11.Connection,
        writer: asyncio.StreamWriter,
        peer: Peer,
        request: h11.Request,
        body: bytes,
    ) -> None:
        target = (request.method, request.target)
        if target == (b"GET", b"/internal/v1/identity") and not body:
            payload = ('{"node_id":"' + str(peer.node_id) + '"}').encode()
            await respond(protocol, writer, 200, payload)
        elif target == (b"POST", b"/internal/v1/heartbeat"):
            try:
                heartbeat = Heartbeat.model_validate_json(body)
            except ValidationError:
                await respond(protocol, writer, 422, b'{"error":"invalid heartbeat"}')
                return
            # Bound the DB write too: an unbounded heartbeat would pin a
            # connection slot until the pool stalls under DB latency.
            async with asyncio.timeout(self.request_seconds):
                await self.identity.heartbeat(
                    peer.certificate,
                    peer.node_id,
                    heartbeat.agent_version,
                    ready=heartbeat.ready,
                    capacity=heartbeat.capacity.model_dump() if heartbeat.capacity else None,
                    operations=heartbeat.operations,
                )
            await respond(protocol, writer, 200, b'{"status":"accepted"}')
        elif target == (b"POST", b"/internal/v1/rotate"):
            try:
                rotation = RotateRequest.model_validate_json(body)
            except ValidationError:
                await respond(protocol, writer, 422, b'{"error":"invalid rotation request"}')
                return
            try:
                async with asyncio.timeout(self.request_seconds):
                    pem = await self.identity.rotate(
                        peer.certificate,
                        peer.node_id,
                        rotation.csr_pem.encode(),
                        uuid4(),
                        purpose=rotation.purpose,
                        overlap_seconds=rotation.overlap_seconds,
                    )
            except ValueError:
                await respond(protocol, writer, 422, b'{"error":"invalid certificate request"}')
                return
            await respond(protocol, writer, 200, json.dumps({"certificate_pem": pem}).encode())
        elif target == (b"POST", SYNC_PATH) and self.sync is not None:
            try:
                exchange = SyncRequest.model_validate_json(body)
            except ValidationError:
                await respond(protocol, writer, 422, b'{"error":"invalid sync request"}')
                return
            try:
                async with asyncio.timeout(self.request_seconds):
                    result = await self.sync.sync(
                        peer.node_id, exchange.etag, exchange.observations
                    )
            except PermissionError:
                await respond(protocol, writer, 403, b'{"error":"node not admitted"}')
                return
            await respond(protocol, writer, 200, json.dumps(result).encode())
        else:
            await respond(protocol, writer, 404, b'{"error":"not found"}')

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        protocol = new_connection()
        try:
            node_id, certificate = peer_identity(writer)
            peer = Peer(node_id, certificate)
            await self._check(peer)
            self._connections[writer] = peer
            while True:
                received = await read_request(
                    protocol, reader, self.request_seconds, {SYNC_PATH: SYNC_BODY_LIMIT}
                )
                if received is None:
                    break
                request, body = received
                await self._check(peer)
                await self._route(protocol, writer, peer, request, body)
                if protocol.our_state is h11.MUST_CLOSE or protocol.their_state is h11.MUST_CLOSE:
                    break
                protocol.start_next_cycle()
        except (
            PermissionError,
            ValueError,
            LookupError,
            InvalidSignature,
            x509.ExtensionNotFound,
            TimeoutError,
            h11.ProtocolError,
        ):
            writer.transport.abort()
        except SQLAlchemyError:
            logger.warning("internal TLS database admission unavailable")
            writer.transport.abort()
        except ConnectionError, ssl.SSLError, OSError:
            writer.transport.abort()
        finally:
            self._connections.pop(writer, None)
            writer.close()
            with suppress(ConnectionError, ssl.SSLError, OSError, TimeoutError):
                async with asyncio.timeout(2):
                    await writer.wait_closed()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._poll is not None:
            self._poll.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll
            self._poll = None
        for writer in tuple(self._connections):
            writer.transport.abort()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
