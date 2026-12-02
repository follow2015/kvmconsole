"""mTLS gRPC client; the trust anchors are exactly the DB-admitted SERVER leaf certificates."""

import asyncio
import hashlib

import grpc

from app.agent.directory import AgentTarget
from app.agent import agent_pb2 as pb
from app.agent import agent_pb2_grpc as rpc
from app.security.node_certificates import node_dns_name

MAX_MESSAGE = 262144


class AgentClient:
    def __init__(self, certificate_pem: bytes, private_key_pem: bytes, *, max_channels: int = 256):
        if max_channels < 1:
            raise ValueError("positive channel bound required")
        self._certificate = certificate_pem
        self._key = private_key_pem
        self._max = max_channels
        self._channels: dict[tuple[str, str, str], grpc.aio.Channel] = {}
        self._closing: set[asyncio.Task] = set()

    def replace_identity(self, certificate_pem: bytes, private_key_pem: bytes) -> None:
        self._certificate, self._key = certificate_pem, private_key_pem
        stale, self._channels = list(self._channels.values()), {}
        for channel in stale:
            self._retire(channel)

    def _channel(self, target: AgentTarget) -> grpc.aio.Channel:
        key = (str(target.node_id), target.address, hashlib.sha256(target.trust_pem).hexdigest())
        channel = self._channels.get(key)
        if channel is None:
            if len(self._channels) >= self._max:
                raise RuntimeError("agent channel limit reached")
            for old in [k for k in self._channels if k[0] == key[0]]:
                self._retire(self._channels.pop(old))
            credentials = grpc.ssl_channel_credentials(
                root_certificates=target.trust_pem,
                private_key=self._key,
                certificate_chain=self._certificate,
            )
            channel = grpc.aio.secure_channel(
                target.address,
                credentials,
                options=[
                    ("grpc.ssl_target_name_override", node_dns_name(target.node_id)),
                    ("grpc.max_receive_message_length", MAX_MESSAGE),
                    ("grpc.max_send_message_length", MAX_MESSAGE),
                ],
            )
            self._channels[key] = channel
        return channel

    def _retire(self, channel: grpc.aio.Channel) -> None:
        task = asyncio.get_running_loop().create_task(channel.close(grace=5))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def execute(
        self, target: AgentTarget, request: pb.ExecuteRequest, deadline_seconds: float
    ) -> pb.ExecuteReply:
        return await rpc.AgentCommandStub(self._channel(target)).Execute(
            request, timeout=deadline_seconds
        )

    async def probe(
        self, target: AgentTarget, request: pb.ProbeRequest, deadline_seconds: float
    ) -> pb.ProbeReply:
        return await rpc.AgentCommandStub(self._channel(target)).Probe(
            request, timeout=deadline_seconds
        )

    async def close(self) -> None:
        channels, self._channels = list(self._channels.values()), {}
        for channel in channels:
            await channel.close(grace=1)
        await asyncio.gather(*self._closing, return_exceptions=True)
