"""Converge image replicas: ask one Agent per pool to fetch, verify or remove a base image."""

import asyncio
import contextlib
import hashlib
import json
from uuid import UUID, uuid4

import grpc

from app.agent import agent_pb2 as pb
from app.agent.client import AgentClient
from app.agent.directory import AgentTarget, NodeDirectory, NodeUnavailable
from app.logging import get_logger
from app.persistence.database import SystemDatabase
from app.persistence.image_replicas import ReplicaRepository
from app.security import blob_tokens

logger = get_logger(__name__)
ACTOR = "image-sync"
OPERATION = {"SYNC": "IMAGE_SYNC", "VERIFY": "IMAGE_VERIFY", "REMOVE": "IMAGE_REMOVE"}
PERMANENT = {pb.ERROR_CLASS_PERMANENT}


def request_hash(action: str, name: str, sha256: str, size: int) -> str:
    stable = {"action": action, "name": name, "sha256": sha256, "size": size}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


class Outcome:
    def __init__(self, ok: bool, *, permanent: bool = False, message: str = "", result=None):
        self.ok, self.permanent, self.message, self.result = ok, permanent, message, result or {}


class ImageSyncWorker:
    def __init__(
        self,
        system: SystemDatabase,
        directory: NodeDirectory,
        client: AgentClient,
        *,
        blob_key: bytes,
        public_base_url: str,
        lease_seconds: int = 60,
        wait_seconds: float = 5.0,
        max_run_seconds: float = 6 * 3600,
        token_ttl_seconds: int | None = None,
        poll_seconds: float = 1.0,
        shutdown_grace_seconds: float = 5.0,
        max_concurrency: int = 4,
    ):
        if not public_base_url.startswith(("https://", "http://")):
            raise ValueError("public base URL for agent downloads is required")
        if not 10 <= lease_seconds <= 3600 or not 0.05 <= poll_seconds <= 60:
            raise ValueError("bounded lease and polling interval required")
        self.system, self.directory, self.client = system, directory, client
        self.repo = ReplicaRepository()
        self.blob_key = blob_key
        self.base = public_base_url.rstrip("/")
        self.lease_seconds = lease_seconds
        self.wait_seconds = wait_seconds
        self.max_run_seconds = max_run_seconds
        self.token_ttl = token_ttl_seconds or int(max_run_seconds + 60)
        self.poll_seconds = poll_seconds
        self.shutdown_grace_seconds = shutdown_grace_seconds
        self.max_concurrency = max_concurrency

    async def _claim(self):
        async with self.system.transaction(ACTOR, uuid4()) as session:
            replica = await self.repo.claim(session, self.lease_seconds)
            if replica is None:
                return None
            image = await self.repo.image(session, replica.image_id)
            nodes = await self.repo.online_nodes(session, replica.pool_key, replica.node_id)
            return replica, image, nodes

    async def _renew(self, image_id: UUID, key: str, op_id: UUID) -> bool:
        async with self.system.transaction(ACTOR, uuid4()) as session:
            return await self.repo.renew(session, image_id, key, op_id, self.lease_seconds)

    def _payload(self, action: str, image) -> bytes:
        body = {"name": image.name, "sha256": image.sha256, "size": image.size_bytes}
        if action == "SYNC":
            token = blob_tokens.sign(self.blob_key, image.id, image.sha256, self.token_ttl)
            body["url"] = f"{self.base}/internal/v1/images/{image.id}/blob?token={token}"
        return json.dumps({"image": body}, sort_keys=True, separators=(",", ":")).encode()

    async def _drive(self, target: AgentTarget, replica, image) -> Outcome:
        action = replica.action
        request = pb.ExecuteRequest(
            operation_id=str(replica.op_id),
            lease_epoch=replica.attempts + 1,
            operation_type=OPERATION[action],
            contract_version=1,
            request_hash=request_hash(action, image.name, image.sha256, image.size_bytes),
            instance_id=f"{image.name}@{image.sha256}",
            payload_json=self._payload(action, image),
            wait_ms=int(self.wait_seconds * 1000),
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.max_run_seconds
        while True:
            reply = await self.client.execute(target, request, self.wait_seconds + 10)
            if reply.state == pb.EXEC_STATE_SUCCEEDED:
                return Outcome(True, result=json.loads(reply.result_json or b"{}"))
            if reply.state == pb.EXEC_STATE_FAILED:
                return Outcome(
                    False,
                    permanent=reply.error_class in PERMANENT,
                    message=reply.message or "agent reported failure",
                )
            if reply.state == pb.EXEC_STATE_INTERRUPTED:
                return Outcome(False, message="agent restarted during the operation")
            if loop.time() > deadline:
                return Outcome(False, message="operation exceeded the maximum run time")
            if not await self._renew(replica.image_id, replica.pool_key, replica.op_id):
                return Outcome(False, message="replica claim was lost")

    async def _settle(self, replica, node_id: UUID | None, image, outcome: Outcome) -> None:
        if replica.op_id is None:
            return
        async with self.system.transaction(ACTOR, uuid4()) as session:
            current = await self.repo.locked(
                session, replica.image_id, replica.pool_key, replica.op_id
            )
            if current is None:
                return
            if outcome.ok:
                sha = outcome.result.get("sha256")
                size = outcome.result.get("size")
                matches = replica.action == "REMOVE" or (
                    sha == image.sha256 and size == image.size_bytes
                )
                await self.repo.succeed(
                    session, current, node_id or replica.node_id, sha, size, matches
                )
            else:
                await self.repo.fail(session, current, outcome.message, permanent=outcome.permanent)

    async def run_once(self) -> bool:
        claimed = await self._claim()
        if claimed is None:
            return False
        await self._process(claimed)
        return True

    async def _process(self, claimed) -> None:
        replica, image, nodes = claimed
        if image is None or (replica.action != "REMOVE" and image.status != "READY"):
            await self._settle(
                replica, None, image, Outcome(False, permanent=True, message="image is not READY")
            )
            return
        outcome, used = Outcome(False, message="no online node in the pool"), None
        for node_id in nodes:
            try:
                target = await self.directory.resolve(node_id)
                candidate = await self._drive(target, replica, image)
            except NodeUnavailable as exc:
                outcome = Outcome(False, message=str(exc))
                continue
            except grpc.aio.AioRpcError as exc:
                outcome = Outcome(False, message=f"agent unreachable: {exc.code().name}")
                continue
            if not candidate.ok and not candidate.permanent:
                outcome = candidate
                continue
            outcome, used = candidate, node_id
            break
        await self._settle(replica, used, image, outcome)

    async def serve(self, stop: asyncio.Event) -> None:
        running: set[asyncio.Task] = set()

        async def guarded(claimed) -> None:
            try:
                await self._process(claimed)
            except Exception:
                logger.exception("image sync replica failed")

        while not stop.is_set():
            running = {task for task in running if not task.done()}
            claimed = None
            if len(running) < self.max_concurrency:
                try:
                    claimed = await self._claim()
                except Exception:
                    logger.exception("image sync claim failed")
            if claimed is not None:
                running.add(asyncio.create_task(guarded(claimed)))
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self.poll_seconds)
        if not running:
            return
        done, pending = await asyncio.wait(running, timeout=self.shutdown_grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
