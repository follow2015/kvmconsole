"""Bounded HTTP/1.1 framing shared by the internal TLS listeners."""

import asyncio
from collections.abc import Mapping

import h11

HEADER_LIMIT = 16384
DEFAULT_BODY_LIMIT = 16384
_FORBIDDEN_HEADERS = {b"transfer-encoding", b"content-encoding", b"expect", b"upgrade"}


def new_connection() -> h11.Connection:
    return h11.Connection(h11.SERVER, max_incomplete_event_size=HEADER_LIMIT)


async def read_request(
    protocol: h11.Connection,
    reader: asyncio.StreamReader,
    timeout_seconds: float,
    body_limits: Mapping[bytes, int] | None = None,
) -> tuple[h11.Request, bytes] | None:
    limits = body_limits or {}
    request = None
    limit = DEFAULT_BODY_LIMIT
    body = bytearray()
    async with asyncio.timeout(timeout_seconds):
        while True:
            event = protocol.next_event()
            if event is h11.NEED_DATA:
                protocol.receive_data(await reader.read(8192))
            elif isinstance(event, h11.ConnectionClosed):
                return None
            elif isinstance(event, h11.Request):
                request = event
                limit = limits.get(event.target, DEFAULT_BODY_LIMIT)
                if any(name.lower() in _FORBIDDEN_HEADERS for name, _ in event.headers):
                    raise ValueError("unsupported HTTP framing")
                for name, value in event.headers:
                    if name.lower() == b"content-length" and int(value) > limit:
                        raise ValueError("request too large")
            elif isinstance(event, h11.Data):
                body.extend(event.data)
                if len(body) > limit:
                    raise ValueError("request too large")
            elif isinstance(event, h11.EndOfMessage):
                if request is None:
                    raise ValueError("missing HTTP request")
                return request, bytes(body)
            else:
                raise ValueError("unsupported HTTP event")


async def respond(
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
