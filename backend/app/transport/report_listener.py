"""Bounded HTTP/1.1 over mutual TLS with database admission on every request."""

import asyncio
import ssl
from contextlib import suppress
from dataclasses import dataclass
from uuid import UUID

import h11
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.logging import get_logger
from app.persistence.node_identity import NodeIdentityRepository

logger = get_logger(__name__)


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
    ):
        if (
            not 0.05 <= poll_seconds <= 10
            or not 0.1 <= request_seconds <= 60
            or not 1 <= max_connections <= 10000
        ):
            raise ValueError("bounded polling, request timeout and connection limit required")
        if (
            context.verify_mode != ssl.CERT_REQUIRED
            or context.minimum_version < ssl.TLSVersion.TLSv1_3
        ):
            raise ValueError("TLS 1.3 and required client certificates must be configured")
        self.identity = identity
        self.context = context
        self.poll_seconds = poll_seconds
        self.request_seconds = request_seconds
        self.max_connections = max_connections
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

            results = await asyncio.gather(
                *(validate(writer, peer) for writer, peer in tuple(self._connections.items())),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                    result, asyncio.CancelledError
                ):
                    logger.warning("revalidate error: %r", result)

    async def _respond(
        self,
        protocol: h11.Connection,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        *,
        close: bool = False,
    ) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
        ]
        if close:
            headers.append((b"connection", b"close"))
        for event in (
            h11.Response(status_code=status, headers=headers),
            h11.Data(data=body),
            h11.EndOfMessage(),
        ):
            writer.write(protocol.send(event))
        await writer.drain()

    async def _request(
        self, protocol: h11.Connection, reader: asyncio.StreamReader
    ) -> tuple[h11.Request, bytes] | None:
        request = None
        body = bytearray()
        async with asyncio.timeout(self.request_seconds):
            while True:
                event = protocol.next_event()
                if event is h11.NEED_DATA:
                    data = await reader.read(8192)
                    protocol.receive_data(data)
                elif isinstance(event, h11.ConnectionClosed):
                    return None
                elif isinstance(event, h11.Request):
                    request = event
                    if any(
                        name.lower()
                        in {b"transfer-encoding", b"content-encoding", b"expect", b"upgrade"}
                        for name, _ in event.headers
                    ):
                        raise ValueError("unsupported HTTP framing")
                    for name, value in event.headers:
                        if name.lower() == b"content-length" and int(value) > 16384:
                            raise ValueError("request too large")
                elif isinstance(event, h11.Data):
                    body.extend(event.data)
                    if len(body) > 16384:
                        raise ValueError("request too large")
                elif isinstance(event, h11.EndOfMessage):
                    if request is None:
                        raise ValueError("missing HTTP request")
                    return request, bytes(body)
                else:
                    raise ValueError("unsupported HTTP event")

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        protocol = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
        try:
            node_id, certificate = peer_identity(writer)
            peer = Peer(node_id, certificate)
            await self._check(peer)
            self._connections[writer] = peer
            while True:
                received = await self._request(protocol, reader)
                if received is None:
                    break
                request, body = received
                await self._check(peer)
                if (
                    request.method == b"GET"
                    and request.target == b"/internal/v1/identity"
                    and not body
                ):
                    await self._respond(
                        protocol, writer, 200, ('{"node_id":"' + str(node_id) + '"}').encode()
                    )
                elif request.method == b"POST" and request.target == b"/internal/v1/heartbeat":
                    try:
                        heartbeat = Heartbeat.model_validate_json(body)
                    except ValidationError:
                        await self._respond(protocol, writer, 422, b'{"error":"invalid heartbeat"}')
                    else:
                        async with asyncio.timeout(self.request_seconds):
                            await self.identity.heartbeat(
                                certificate, node_id, heartbeat.agent_version
                            )
                        await self._respond(protocol, writer, 200, b'{"status":"accepted"}')
                else:
                    await self._respond(protocol, writer, 404, b'{"error":"not found"}')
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
