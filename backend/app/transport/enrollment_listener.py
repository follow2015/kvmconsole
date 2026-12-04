"""One-shot enrollment over server-authenticated TLS 1.3; the node has no certificate yet."""

import asyncio
import json
import ssl
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from uuid import uuid4

import h11
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.logging import get_logger
from app.persistence.node_identity import NodeIdentityRepository
from app.transport.framing import new_connection, read_request, respond

logger = get_logger(__name__)


def enrollment_context(certificate_file: str, key_file: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_NONE
    context.load_cert_chain(certificate_file, key_file)
    context.set_alpn_protocols(["http/1.1"])
    return context


class EnrollmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=16, max_length=256)
    csr_pem: str = Field(min_length=1, max_length=8192)


class FailureLimiter:
    """Sliding-window failure counter per source with bounded memory."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 60,
        max_sources: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ):
        if max_failures < 1 or window_seconds <= 0 or max_sources < 1:
            raise ValueError("positive limiter bounds required")
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_sources = max_sources
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}

    def _window(self, source: str) -> deque[float]:
        window = self._failures.get(source)
        if window is None:
            return deque()
        cutoff = self._clock() - self.window_seconds
        while window and window[0] <= cutoff:
            window.popleft()
        if not window:
            del self._failures[source]
        return window

    def blocked(self, source: str) -> bool:
        return len(self._window(source)) >= self.max_failures

    def record(self, source: str) -> None:
        window = self._window(source)
        if not window:
            if len(self._failures) >= self.max_sources:
                del self._failures[next(iter(self._failures))]
            self._failures[source] = window
        window.append(self._clock())


class EnrollmentListener:
    def __init__(
        self,
        identity: NodeIdentityRepository,
        context: ssl.SSLContext,
        *,
        request_seconds: float = 10,
        max_connections: int = 64,
        limiter: FailureLimiter | None = None,
    ):
        if not 0.1 <= request_seconds <= 60 or not 1 <= max_connections <= 1024:
            raise ValueError("bounded request timeout and connection limit required")
        if context.minimum_version < ssl.TLSVersion.TLSv1_3:
            raise ValueError("TLS 1.3 must be configured")
        self.identity = identity
        self.context = context
        self.request_seconds = request_seconds
        self.max_connections = max_connections
        self.limiter = limiter or FailureLimiter()
        self._server: asyncio.Server | None = None
        self._open: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task] = set()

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
        return self._server.sockets[0].getsockname()[1]

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._open) >= self.max_connections:
            writer.transport.abort()
            return
        self._open.add(writer)
        task = asyncio.create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _enroll(
        self, protocol: h11.Connection, writer: asyncio.StreamWriter, source: str, body: bytes
    ) -> None:
        try:
            payload = EnrollmentRequest.model_validate_json(body)
        except ValidationError:
            self.limiter.record(source)
            await respond(
                protocol, writer, 422, b'{"error":"invalid enrollment request"}', close=True
            )
            return
        try:
            async with asyncio.timeout(self.request_seconds):
                pem = await self.identity.enroll(payload.token, payload.csr_pem.encode(), uuid4())
        except PermissionError, LookupError:
            self.limiter.record(source)
            await respond(protocol, writer, 403, b'{"error":"enrollment refused"}', close=True)
        except ValueError as exc:
            self.limiter.record(source)
            logger.warning("enrollment certificate request refused: %s", exc)
            await respond(
                protocol, writer, 422, b'{"error":"invalid certificate request"}', close=True
            )
        except SQLAlchemyError:
            logger.warning("enrollment database unavailable")
            await respond(protocol, writer, 503, b'{"error":"unavailable"}', close=True)
        else:
            await respond(
                protocol, writer, 200, json.dumps({"certificate_pem": pem}).encode(), close=True
            )

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        protocol = new_connection()
        peer = writer.get_extra_info("peername")
        source = str(peer[0]) if peer else "unknown"
        try:
            received = await read_request(protocol, reader, self.request_seconds)
            if received is None:
                return
            request, body = received
            if self.limiter.blocked(source):
                await respond(protocol, writer, 429, b'{"error":"too many attempts"}', close=True)
            elif (request.method, request.target) != (b"POST", b"/internal/v1/enroll"):
                await respond(protocol, writer, 404, b'{"error":"not found"}', close=True)
            else:
                await self._enroll(protocol, writer, source, body)
        except ValueError, TimeoutError, h11.ProtocolError:
            writer.transport.abort()
        except ConnectionError, ssl.SSLError, OSError:
            writer.transport.abort()
        finally:
            self._open.discard(writer)
            writer.close()
            with suppress(ConnectionError, ssl.SSLError, OSError, TimeoutError):
                async with asyncio.timeout(2):
                    await writer.wait_closed()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for writer in tuple(self._open):
            writer.transport.abort()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
