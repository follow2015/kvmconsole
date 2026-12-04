"""Claims operations, drives them through the node Agent and settles them with explicit evidence.

The Agent call is idempotent on (operation_id, request_hash): ambiguous transport failures are
retried, never classified as "no effect". Giving up yields RESULT_UNKNOWN; reconciliation later asks
the Agent for a read-only verdict.
"""

import asyncio
import hashlib
import json
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.agent.client import AgentClient
from app.agent.directory import AgentTarget, NodeDirectory, NodeUnavailable
from app.agent import agent_pb2 as pb
from app.domain.operations import Actor, Conflict, ErrorClass
from app.logging import get_logger
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.models import (
    Instance,
    InstancePlacement,
    InstanceSpec,
    Operation,
    OperationFence,
)
from app.persistence.operations import OperationRepository
from app.worker.faults import FaultPoints, SimulatedCrash

logger = get_logger(__name__)

RESULT_LIMIT = 65536
_ERROR_CLASSES = {
    pb.ERROR_CLASS_PERMANENT: ErrorClass.PERMANENT,
    pb.ERROR_CLASS_TRANSIENT_NO_EFFECT: ErrorClass.TRANSIENT_NO_EFFECT,
    pb.ERROR_CLASS_RESULT_UNKNOWN: ErrorClass.RESULT_UNKNOWN,
    pb.ERROR_CLASS_POSTPROCESS_FAILED: ErrorClass.POSTPROCESS_FAILED,
}
# The Agent refused before executing anything.
_REFUSED = {grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED}
_REJECTED = {
    grpc.StatusCode.INVALID_ARGUMENT,
    grpc.StatusCode.FAILED_PRECONDITION,
    grpc.StatusCode.UNIMPLEMENTED,
}


def _pair_matches(certificate_pem: bytes, private_key_pem: bytes) -> bool:
    """A half-written rotation (new certificate, old key) must never be installed."""
    try:
        certificate = x509.load_pem_x509_certificate(certificate_pem)
        key = serialization.load_pem_private_key(private_key_pem, password=None)
    except ValueError, TypeError:
        # Malformed PEM, an encrypted key, or an unsupported algorithm must be
        # treated as a failed pair — never propagate and kill the identity watcher
        # (which would take down the whole Worker via serve()'s task group).
        return False
    der = serialization.Encoding.DER
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    return certificate.public_key().public_bytes(der, spki) == key.public_key().public_bytes(
        der, spki
    )


class LeaseLost(Exception):
    pass


@dataclass(frozen=True)
class Claimed:
    tenant_id: UUID
    operation_id: UUID
    type: str
    request_hash: str
    payload: dict
    probe: str
    epoch: int
    attempt: int


@dataclass(frozen=True)
class Target:
    instance_id: UUID
    node_id: UUID
    body: bytes


def _json(raw: bytes) -> dict:
    if len(raw) > RESULT_LIMIT:
        return {"error": "result too large"}
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {"error": "result is not JSON"}
    return value if isinstance(value, dict) else {"value": value}


class OperationWorker:
    def __init__(
        self,
        tenants: TenantDatabase,
        system: SystemDatabase,
        operations: OperationRepository,
        directory: NodeDirectory,
        client: AgentClient,
        *,
        owner: UUID | None = None,
        lease_seconds: int = 30,
        wait_seconds: float = 5,
        max_run_seconds: float = 3600,
        unreachable_seconds: float = 120,
        poll_seconds: float = 1,
        max_concurrency: int = 16,
        reconcile_interval: float = 5,
        max_per_tenant: int = 4,
        cert_file: str | None = None,
        key_file: str | None = None,
        identity_check_interval: float = 30,
        stuck_alert_seconds: float = 900,
        stuck_alert_interval: float = 60,
        faults: FaultPoints | None = None,
    ):
        if not 3 <= lease_seconds <= 3600 or not 0.05 <= wait_seconds <= 60:
            raise ValueError("bounded lease and wait required")
        if not 1 <= max_concurrency <= 256 or poll_seconds <= 0:
            raise ValueError("bounded concurrency and polling required")
        if not 0.1 <= reconcile_interval <= 3600 or not 1 <= max_per_tenant <= 64:
            raise ValueError("bounded reconcile interval and per-tenant quota required")
        if (cert_file is None) != (key_file is None):
            raise ValueError("cert_file and key_file must be supplied together")
        if not 1 <= identity_check_interval <= 3600:
            raise ValueError("bounded identity check interval required")
        if stuck_alert_seconds < 0 or not 1 <= stuck_alert_interval <= 3600:
            raise ValueError("bounded stuck-operation alert settings required")
        self.tenants, self.system, self.operations = tenants, system, operations
        self.directory, self.client = directory, client
        self.owner = owner or uuid4()
        self.lease_seconds = lease_seconds
        self.wait_seconds = wait_seconds
        self.max_run_seconds = max_run_seconds
        self.unreachable_seconds = unreachable_seconds
        self.poll_seconds = poll_seconds
        self.reconcile_interval = reconcile_interval
        self.max_per_tenant = max_per_tenant
        self.cert_file = Path(cert_file) if cert_file else None
        self.key_file = Path(key_file) if key_file else None
        self.identity_check_interval = identity_check_interval
        self.stuck_alert_seconds = stuck_alert_seconds
        self.stuck_alert_interval = stuck_alert_interval
        self.faults = faults
        self._tenant_cursor = 0
        self._slots = asyncio.Semaphore(max_concurrency)
        self._tasks: set[asyncio.Task] = set()

    def _actor(self, tenant_id: UUID) -> Actor:
        return Actor(tenant_id, f"worker:{self.owner}", uuid4())

    async def _tenants_with(self, condition: str) -> list[UUID]:
        async with self.system.transaction(f"worker:{self.owner}", uuid4()) as session:
            rows = await session.scalars(
                text(f"SELECT DISTINCT tenant_id FROM t_operation WHERE {condition}")  # noqa: S608 -- fixed literals
            )
            return list(rows.all())

    async def _claim(self, tenant_id: UUID) -> Claimed | None:
        actor = self._actor(tenant_id)
        async with self.tenants.transaction(tenant_id) as session:
            op = await self.operations.claim(session, actor, self.owner, self.lease_seconds)
            if op is None:
                return None
            return Claimed(
                tenant_id,
                op.id,
                op.type,
                op.request_hash,
                op.payload,
                op.probe,
                op.lease_epoch,
                op.attempt,
            )

    async def _target(self, tenant_id: UUID, operation_id: UUID) -> Target:
        async with self.tenants.transaction(tenant_id) as session:
            rows = (
                await session.execute(
                    select(Instance, InstanceSpec, InstancePlacement)
                    .join(OperationFence, OperationFence.resource_id == Instance.id)
                    .join(InstanceSpec, InstanceSpec.instance_id == Instance.id)
                    .outerjoin(InstancePlacement, InstancePlacement.instance_id == Instance.id)
                    .where(OperationFence.operation_id == operation_id)
                )
            ).all()
        if len(rows) != 1:
            raise LookupError("operation must target exactly one instance")
        instance, spec, placement = rows[0]
        if placement is None:
            raise LookupError("instance is not placed on a node")
        body = json.dumps(
            {
                "resource_ref": str(instance.resource_ref),
                "generation": instance.generation,
                "spec": spec.payload,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return Target(instance.id, placement.node_id, body)

    def _execute_request(self, op: Claimed, target: Target) -> pb.ExecuteRequest:
        return pb.ExecuteRequest(
            operation_id=str(op.operation_id),
            lease_epoch=op.epoch,
            operation_type=op.type,
            contract_version=1,
            request_hash=op.request_hash,
            instance_id=str(target.instance_id),
            payload_json=json.dumps(
                {"target": json.loads(target.body), "args": op.payload},
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
            wait_ms=int(self.wait_seconds * 1000),
        )

    def _fault(self, name: str) -> None:
        if self.faults is not None:
            self.faults.hit(name)

    async def _finish(self, op: Claimed, result: dict, error: ErrorClass | None) -> str | None:
        try:
            self._fault("finish_db_down")
            async with self.tenants.transaction(op.tenant_id) as session:
                return await self.operations.finish(
                    session,
                    self._actor(op.tenant_id),
                    op.operation_id,
                    self.owner,
                    op.epoch,
                    result,
                    error,
                )
        except Conflict:
            logger.warning("operation %s lease was lost before settling", op.operation_id)
            return None

    async def _renew(self, op: Claimed, lost: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(self.lease_seconds / 3)
            try:
                async with self.tenants.transaction(op.tenant_id) as session:
                    await self.operations.renew(
                        session,
                        self._actor(op.tenant_id),
                        op.operation_id,
                        self.owner,
                        op.epoch,
                        self.lease_seconds,
                    )
            except Conflict:
                lost.set()
                return
            except SQLAlchemyError, OSError:
                logger.warning("lease renewal failed for %s", op.operation_id)

    async def _drive(
        self, op: Claimed, target: Target, agent: AgentTarget
    ) -> tuple[dict, ErrorClass | None]:
        request = self._execute_request(op, target)
        started = time.monotonic()
        unreachable_since: float | None = None
        delay = 0.2
        while True:
            if time.monotonic() - started > self.max_run_seconds:
                return {"error": "operation exceeded its run limit"}, ErrorClass.RESULT_UNKNOWN
            try:
                reply = await self.client.execute(agent, request, self.wait_seconds + 5)
            except grpc.aio.AioRpcError as exc:
                code = exc.code()
                if code in _REFUSED:
                    return {"error": f"agent refused: {code.name}"}, ErrorClass.TRANSIENT_NO_EFFECT
                if code in _REJECTED:
                    return {"error": f"agent rejected: {code.name}", "detail": exc.details()}, (
                        ErrorClass.PERMANENT
                    )
                now = time.monotonic()
                unreachable_since = unreachable_since or now
                if now - unreachable_since > self.unreachable_seconds:
                    return (
                        {"error": f"agent unreachable: {code.name}"},
                        ErrorClass.RESULT_UNKNOWN,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5)
                continue
            unreachable_since, delay = None, 0.2
            result = _json(reply.result_json)
            if reply.message:
                result.setdefault("message", reply.message)
            if reply.state == pb.EXEC_STATE_SUCCEEDED:
                return result, None
            if reply.state == pb.EXEC_STATE_FAILED:
                return result, _ERROR_CLASSES.get(reply.error_class, ErrorClass.RESULT_UNKNOWN)
            if reply.state == pb.EXEC_STATE_INTERRUPTED:
                return {
                    **result,
                    "error": "agent restarted mid-operation",
                }, ErrorClass.RESULT_UNKNOWN
            if reply.state != pb.EXEC_STATE_RUNNING:
                return {**result, "error": "unrecognised agent state"}, ErrorClass.RESULT_UNKNOWN

    async def _run(self, op: Claimed) -> None:
        lost = asyncio.Event()
        renewer = asyncio.create_task(self._renew(op, lost))
        try:
            try:
                self._fault("after_claim")
                target = await self._target(op.tenant_id, op.operation_id)
                agent = await self.directory.resolve(target.node_id)
            except LookupError as exc:
                await self._finish(op, {"error": str(exc)}, ErrorClass.PERMANENT)
                return
            except NodeUnavailable as exc:
                await self._finish(op, {"error": str(exc)}, ErrorClass.TRANSIENT_NO_EFFECT)
                return
            self._fault("before_agent_call")
            driver = asyncio.create_task(self._drive(op, target, agent))
            watcher = asyncio.create_task(lost.wait())
            await asyncio.wait({driver, watcher}, return_when=asyncio.FIRST_COMPLETED)
            watcher.cancel()
            if not driver.done():
                driver.cancel()
                with suppress(asyncio.CancelledError):
                    await driver
                logger.warning("operation %s abandoned: lease lost", op.operation_id)
                return
            result, error = driver.result()
            self._fault("after_agent_reply")
            await self._finish(op, result, error)
        except SQLAlchemyError:
            logger.exception(
                "operation %s could not be settled; lease will expire", op.operation_id
            )
        finally:
            renewer.cancel()
            with suppress(asyncio.CancelledError):
                await renewer

    async def _spawn(self, op: Claimed) -> None:
        async def guarded() -> None:
            try:
                await self._run(op)
            except SimulatedCrash as crash:
                logger.error("simulated worker crash at %s; lease left to expire", crash)
            finally:
                self._slots.release()

        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def dispatch(self) -> int:
        """Claim due operations with a per-tenant quota, rotating the start tenant.

        An unbounded ``while`` per tenant let a single backlogged tenant occupy
        every concurrency slot and starve the rest. Each pass claims at most
        ``max_per_tenant`` per tenant, and the tenant order rotates every cycle
        so a heavy tenant cannot always go first. Overall concurrency is still
        capped by ``_slots``.
        """
        started = 0
        tenants = await self._tenants_with(
            "state IN ('ACCEPTED','RETRY_WAIT') AND next_attempt_at <= clock_timestamp()"
        )
        if not tenants:
            return 0
        count = len(tenants)
        self._tenant_cursor %= count
        ordered = tenants[self._tenant_cursor :] + tenants[: self._tenant_cursor]
        self._tenant_cursor = (self._tenant_cursor + 1) % count
        for tenant_id in ordered:
            for _ in range(self.max_per_tenant):
                await self._slots.acquire()
                try:
                    op = await self._claim(tenant_id)
                except BaseException:
                    self._slots.release()
                    raise
                if op is None:
                    self._slots.release()
                    break
                await self._spawn(op)
                started += 1
        return started

    async def expire(self) -> int:
        count = 0
        for tenant_id in await self._tenants_with(
            "state = 'RUNNING' AND lease_expires_at <= clock_timestamp()"
        ):
            async with self.tenants.transaction(tenant_id) as session:
                count += len(await self.operations.expire(session, self._actor(tenant_id)))
        return count

    async def reconcile(self) -> int:
        """Ask the Agent about UNKNOWN operations; only decisive verdicts change state."""
        settled = 0
        for tenant_id in await self._tenants_with("state = 'UNKNOWN'"):
            async with self.tenants.transaction(tenant_id) as session:
                pending = list(
                    (
                        await session.scalars(
                            select(Operation)
                            .where(Operation.state == "UNKNOWN")
                            .order_by(Operation.id)
                            .limit(20)
                        )
                    ).all()
                )
                items = [
                    Claimed(
                        tenant_id,
                        o.id,
                        o.type,
                        o.request_hash,
                        o.payload,
                        o.probe,
                        o.lease_epoch,
                        o.attempt,
                    )
                    for o in pending
                ]
            for op in items:
                settled += await self._reconcile_one(op)
        return settled

    async def _reconcile_one(self, op: Claimed) -> int:
        try:
            target = await self._target(op.tenant_id, op.operation_id)
            agent = await self.directory.resolve(target.node_id)
            reply = await self.client.probe(
                agent,
                pb.ProbeRequest(
                    operation_id=str(op.operation_id),
                    operation_type=op.type,
                    probe=op.probe,
                    request_hash=op.request_hash,
                    instance_id=str(target.instance_id),
                    payload_json=target.body,
                ),
                self.wait_seconds + 5,
            )
        except (LookupError, NodeUnavailable, grpc.aio.AioRpcError) as exc:
            logger.info("probe for %s deferred: %s", op.operation_id, type(exc).__name__)
            return 0
        decision = {
            pb.VERDICT_ACHIEVED: "ACHIEVED",
            pb.VERDICT_NO_EFFECT_STOPPED: "NO_EFFECT_STOPPED",
            pb.VERDICT_INDETERMINATE: "INDETERMINATE",
        }.get(reply.verdict)
        if decision is None:
            return 0
        evidence = reply.evidence.strip() or f"agent verdict {decision}"
        try:
            async with self.tenants.transaction(op.tenant_id) as session:
                await self.operations.reconcile(
                    session, self._actor(op.tenant_id), op.operation_id, evidence, decision
                )
        except Conflict, LookupError:
            return 0
        return 1

    async def stuck_operations(self, min_age_seconds: float) -> list[tuple[UUID, UUID, float]]:
        """NEEDS_RECONCILE operations older than the threshold across all tenants (tenant, op, age)."""
        if min_age_seconds < 0:
            raise ValueError("non-negative age required")
        async with self.system.transaction(f"worker:{self.owner}", uuid4()) as session:
            rows = await session.execute(
                text(
                    "SELECT tenant_id, id, extract(epoch FROM clock_timestamp() - state_changed_at)"
                    " AS age FROM t_operation WHERE state = 'NEEDS_RECONCILE'"
                    " AND clock_timestamp() - state_changed_at >= make_interval(secs => :age)"
                    " ORDER BY state_changed_at, id LIMIT 200"
                ),
                {"age": min_age_seconds},
            )
            return [(row.tenant_id, row.id, float(row.age)) for row in rows]

    async def alert_stuck(self) -> int:
        """Log one error per operation stuck beyond the SLA; the log line is the alert signal."""
        stuck = await self.stuck_operations(self.stuck_alert_seconds)
        for tenant_id, operation_id, age in stuck:
            logger.error(
                "operation %s of tenant %s needs manual reconciliation for %.0fs",
                operation_id,
                tenant_id,
                age,
            )
        return len(stuck)

    async def _alert_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.alert_stuck()
            except SQLAlchemyError, OSError:
                logger.warning("stuck-operation check failed; retrying")
            with suppress(TimeoutError):
                async with asyncio.timeout(self.stuck_alert_interval):
                    await stop.wait()

    async def cycle(self) -> None:
        """Full cycle (expire + reconcile + dispatch) — used by tests and drills."""
        await self.expire()
        await self.reconcile()
        await self.dispatch()

    async def _dispatch_loop(self, stop: asyncio.Event) -> None:
        """Hot path: expire + dispatch only. Reconcile must not block dispatch."""
        while not stop.is_set():
            try:
                await self.expire()
                await self.dispatch()
            except SQLAlchemyError, OSError:
                logger.warning("dispatch cycle failed; retrying")
            with suppress(TimeoutError):
                async with asyncio.timeout(self.poll_seconds):
                    await stop.wait()

    async def _reconcile_loop(self, stop: asyncio.Event) -> None:
        """Slow path: probe UNKNOWN operations on its own cadence.

        Each probe waits up to wait_seconds+5; a black-holed node cannot delay
        admission of fresh work because this loop is independent of dispatch.
        """
        while not stop.is_set():
            try:
                await self.reconcile()
            except SQLAlchemyError, OSError:
                logger.warning("reconcile cycle failed; retrying")
            with suppress(TimeoutError):
                async with asyncio.timeout(self.reconcile_interval):
                    await stop.wait()

    async def _identity_watch(self, stop: asyncio.Event) -> None:
        """Hot-reload the control certificate when it is rotated on disk.

        Control client certs expire (7..365 days). Without this, a rotated cert
        would require a Worker restart. The issuance script rewrites the pair
        atomically; content-hash change triggers AgentClient.replace_identity,
        which drains old channels so no Agent sees a stale identity.
        """
        cert_file = self.cert_file
        key_file = self.key_file
        if cert_file is None or key_file is None:
            await stop.wait()
            return
        fingerprint = b""

        def _fingerprint() -> bytes:
            return hashlib.sha256(cert_file.read_bytes() + b"\0" + key_file.read_bytes()).digest()

        try:
            fingerprint = await asyncio.to_thread(_fingerprint)
        except OSError:
            logger.warning("control certificate files unreadable at startup")
        while not stop.is_set():
            with suppress(TimeoutError):
                async with asyncio.timeout(self.identity_check_interval):
                    await stop.wait()
                return
            try:
                current = await asyncio.to_thread(_fingerprint)
            except OSError:
                logger.warning("rotated control certificate unreadable; keeping current identity")
                continue
            if current != fingerprint:
                try:
                    cert = await asyncio.to_thread(cert_file.read_bytes)
                    key = await asyncio.to_thread(key_file.read_bytes)
                    if not _pair_matches(cert, key):
                        logger.warning("rotated control certificate and key do not match yet")
                        continue
                    self.client.replace_identity(cert, key)
                except OSError, ValueError:
                    logger.warning("failed to install rotated control certificate")
                    continue
                fingerprint = current
                logger.info("installed rotated control certificate")

    async def serve(self, stop: asyncio.Event) -> None:
        main = asyncio.create_task(self._dispatch_loop(stop))
        sweeper = asyncio.create_task(self._reconcile_loop(stop))
        watcher = asyncio.create_task(self._identity_watch(stop))
        alerter = asyncio.create_task(self._alert_loop(stop))
        tasks = (main, sweeper, watcher, alerter)
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.drain()

    async def drain(self) -> None:
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def idle(self, limit_seconds: float = 30) -> None:
        """Wait until all started operations have settled (tests, graceful shutdown)."""
        async with asyncio.timeout(limit_seconds):
            while self._tasks:
                await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
