"""Worker -> mTLS gRPC -> reference Agent against real PostgreSQL, including crash and unknown paths."""

import asyncio
import hashlib
import os
import time
from uuid import uuid4

import grpc
import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import text

from app.agent import agent_pb2 as pb
from app.agent.client import AgentClient
from app.agent.directory import NodeDirectory
from app.domain.catalog import build_registry
from app.domain.operations import Actor
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.instances import InstanceRepository
from app.persistence.operations import OperationRepository
from app.worker.operation_worker import OperationWorker
from tests.agent_reference import AgentError, Hypervisor, ReferenceAgent
from tests.node_ca_fixtures import make_ca


def raw_url() -> str:
    return os.environ["KVM_MIGRATION_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")


def pem(certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def key_and_csr() -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(key, hashes.SHA256())
    )
    return (
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        csr.public_bytes(serialization.Encoding.PEM),
    )


class AgentHost:

    def __init__(self, ca, node_id, directory, hypervisor):
        self.ca, self.node_id, self.hypervisor = ca, node_id, hypervisor
        self.journal = directory / "journal.json"
        self.server_key, csr = key_and_csr()
        self.server_cert = ca.issue(node_id, csr, "SERVER")
        self.port = 0
        self.server = None
        self.agent: ReferenceAgent | None = None

    async def start(self) -> None:
        self.agent = ReferenceAgent(self.journal, self.hypervisor)
        self.server = grpc.aio.server()
        from app.agent import agent_pb2_grpc as rpc

        rpc.add_AgentCommandServicer_to_server(self.agent, self.server)
        credentials = grpc.ssl_server_credentials(
            [(self.server_key, pem(self.server_cert))],
            root_certificates=pem(self.ca.certificate),
            require_client_auth=True,
        )
        self.port = self.server.add_secure_port(f"127.0.0.1:{self.port}", credentials)
        await self.server.start()

    async def stop(self) -> None:
        if self.agent:
            await self.agent.cancel()
        if self.server:
            await self.server.stop(0)
        self.server = self.agent = None


@pytest.fixture
async def world(tmp_path):
    system_url = os.environ.get("KVM_SYSTEM_TEST_URL")
    tenant_url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not system_url or not tenant_url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("system and tenant test URLs required")
        pytest.skip("real PostgreSQL system role required")
    ca = make_ca()
    tenants = TenantDatabase(tenant_url, pool_size=6)
    system = SystemDatabase(system_url, role=os.environ.get("KVM_SYSTEM_TEST_ROLE"))
    registry = build_registry()
    operations = OperationRepository(registry)
    instances = InstanceRepository()
    node_id, region, site = uuid4(), uuid4(), uuid4()
    hypervisor = Hypervisor()
    host = AgentHost(ca, node_id, tmp_path, hypervisor)
    await host.start()
    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute(
            "DELETE FROM t_operation_fence WHERE operation_id IN "
            "(SELECT id FROM t_operation WHERE state NOT IN ('SUCCEEDED','FAILED','REVOKED'))"
        )
        await conn.execute(
            "DELETE FROM t_operation WHERE state NOT IN ('SUCCEEDED','FAILED','REVOKED')"
        )
        await conn.execute(
            "INSERT INTO t_region(id,code,name) VALUES (%s,%s,'e2e')", (region, str(region))
        )
        await conn.execute(
            "INSERT INTO t_site(id,region_id,code) VALUES (%s,%s,'e2e')", (site, region)
        )
        await conn.execute(
            "INSERT INTO t_node(id,site_id,agent_endpoint,status) VALUES (%s,%s,%s,'ONLINE')",
            (node_id, site, f"https://127.0.0.1:{host.port}"),
        )
        der = hashlib.sha256(host.server_cert.public_bytes(serialization.Encoding.DER)).hexdigest()
        await conn.execute(
            "INSERT INTO t_node_certificate(id,node_id,fingerprint,serial,purpose,certificate_pem,"
            "not_before,not_after) VALUES (%s,%s,%s,%s,'SERVER',%s,%s,%s)",
            (
                uuid4(),
                node_id,
                der,
                str(host.server_cert.serial_number),
                pem(host.server_cert).decode(),
                host.server_cert.not_valid_before_utc,
                host.server_cert.not_valid_after_utc,
            ),
        )
        await conn.commit()
    control_key, control_csr = key_and_csr()
    control_pem = pem(ca.issue_control_client("worker", control_csr))
    client = AgentClient(control_pem, control_key)
    worker = OperationWorker(
        tenants,
        system,
        operations,
        NodeDirectory(system),
        client,
        lease_seconds=3,
        wait_seconds=0.3,
        unreachable_seconds=1,
        poll_seconds=0.2,
    )
    actor = Actor(uuid4(), "e2e", uuid4())
    project = uuid4()
    async with tenants.transaction(actor.tenant_id) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id, CAST(:id AS text))"),
            {"id": actor.tenant_id},
        )
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'p')"),
            {"id": project, "tenant": actor.tenant_id},
        )
        placed = await instances.create(session, actor, project, {"vcpu": 1})
        loose = await instances.create(session, actor, project, {"vcpu": 1})
        await instances.place(session, actor, placed, node_id)

    class World:
        pass

    w = World()
    w.ca, w.host, w.worker, w.client, w.tenants, w.system = (
        ca,
        host,
        worker,
        client,
        tenants,
        system,
    )
    w.operations, w.actor, w.placed, w.loose, w.node_id = operations, actor, placed, loose, node_id
    w.hypervisor, w.control_key, w.control_pem = hypervisor, control_key, control_pem
    yield w
    await worker.drain()
    await client.close()
    await host.stop()
    await tenants.close()
    await system.close()


async def submit(w, op_type, instance, payload=None) -> str:
    async with w.tenants.transaction(w.actor.tenant_id) as session:
        response = await w.operations.submit(
            session, w.actor, uuid4().hex, op_type, (instance,), payload or {}
        )
    return response["operation_id"]


def state_of(operation_id: str) -> tuple[str, str | None, dict]:
    with psycopg.connect(raw_url()) as conn:
        return conn.execute(
            "SELECT state, error_class, result FROM t_operation WHERE id=%s", (operation_id,)
        ).fetchone()


async def drive(w, operation_id: str, wanted: set[str], seconds: float = 25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        await w.worker.cycle()
        await w.worker.idle()
        row = state_of(operation_id)
        if row[0] in wanted:
            return row
        await asyncio.sleep(0.3)
    raise AssertionError(f"operation stuck in {state_of(operation_id)}")


async def test_start_succeeds_over_mtls(world):
    op = await submit(world, "INSTANCE_START", world.placed)
    state, error, result = await drive(world, op, {"SUCCEEDED"})
    assert (state, error) == ("SUCCEEDED", None)
    assert result == {"power": "running"}
    assert world.hypervisor.calls == [("INSTANCE_START", str(world.placed))]


async def test_agent_is_idempotent_and_rejects_conflicts(world):
    op = await submit(world, "INSTANCE_START", world.placed)
    await drive(world, op, {"SUCCEEDED"})
    target = await world.worker.directory.resolve(world.node_id)
    with psycopg.connect(raw_url()) as conn:
        request_hash, epoch = conn.execute(
            "SELECT request_hash, lease_epoch FROM t_operation WHERE id=%s", (op,)
        ).fetchone()

    def request(**changes):
        base = dict(  # noqa: C408 -- keyword form mirrors the protobuf constructor
            operation_id=op,
            lease_epoch=epoch,
            operation_type="INSTANCE_START",
            contract_version=1,
            request_hash=request_hash,
            instance_id=str(world.placed),
            payload_json=b"{}",
            wait_ms=100,
        )
        return pb.ExecuteRequest(**{**base, **changes})

    again = await world.client.execute(target, request(), 5)
    assert again.state == pb.EXEC_STATE_SUCCEEDED
    assert len(world.hypervisor.calls) == 1
    for bad in (request(request_hash="x" * 64), request(lease_epoch=epoch - 1)):
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await world.client.execute(target, bad, 5)
        assert caught.value.code() == grpc.StatusCode.FAILED_PRECONDITION


async def test_permanent_failure_is_final(world):
    async def refuse(request, hypervisor):
        raise AgentError(pb.ERROR_CLASS_PERMANENT, "invalid disk image")

    world.host.agent.behaviors["INSTANCE_START"] = refuse
    op = await submit(world, "INSTANCE_START", world.placed)
    state, error, result = await drive(world, op, {"FAILED"})
    assert error == "PERMANENT"
    assert "invalid disk image" in result["message"]
    assert world.hypervisor.calls == []


async def test_transient_no_effect_retries_with_new_epoch(world):
    attempts = []

    async def flaky(request, hypervisor):
        attempts.append(request.lease_epoch)
        if len(attempts) == 1:
            raise AgentError(pb.ERROR_CLASS_TRANSIENT_NO_EFFECT, "hypervisor busy")

    world.host.agent.behaviors["INSTANCE_START"] = flaky
    op = await submit(world, "INSTANCE_START", world.placed)
    await drive(world, op, {"SUCCEEDED"})
    assert len(attempts) == 2
    assert attempts[1] > attempts[0]
    assert len(world.hypervisor.calls) == 1


async def test_unplaced_instance_fails_permanently(world):
    op = await submit(world, "INSTANCE_START", world.loose)
    state, error, result = await drive(world, op, {"FAILED"})
    assert error == "PERMANENT"
    assert "not placed" in result["error"]


async def test_agent_restart_mid_operation_needs_reconciliation(world):
    gate = asyncio.Event()

    async def hang(request, hypervisor):
        await gate.wait()

    world.host.agent.behaviors["INSTANCE_REBOOT"] = hang
    op = await submit(world, "INSTANCE_REBOOT", world.placed)
    await world.worker.dispatch()
    await asyncio.sleep(0.8)
    assert state_of(op)[0] == "RUNNING"
    await world.host.stop()
    await world.host.start()
    state, error, _ = await drive(world, op, {"NEEDS_RECONCILE"})
    assert state == "NEEDS_RECONCILE"
    assert world.hypervisor.calls == []


async def test_restart_after_effect_is_confirmed_by_probe(world):
    gate = asyncio.Event()

    async def apply_then_hang(request, hypervisor):
        hypervisor.power[request.instance_id] = "running"
        await gate.wait()

    world.host.agent.behaviors["INSTANCE_START"] = apply_then_hang
    op = await submit(world, "INSTANCE_START", world.placed)
    await world.worker.dispatch()
    await asyncio.sleep(0.8)
    await world.host.stop()
    await world.host.start()
    state, _, result = await drive(world, op, {"SUCCEEDED"})
    assert state == "SUCCEEDED"


async def test_unreachable_agent_becomes_unknown_then_safe_replay(world):
    await world.host.stop()
    op = await submit(world, "INSTANCE_START", world.placed)
    state, error, _ = await drive(world, op, {"UNKNOWN"}, seconds=30)
    assert error == "RESULT_UNKNOWN"
    await world.host.start()
    state, _, result = await drive(world, op, {"SUCCEEDED"}, seconds=40)
    assert state == "SUCCEEDED"
    assert world.hypervisor.calls == [("INSTANCE_START", str(world.placed))]


async def test_worker_crash_leaves_lease_to_expire_into_unknown(world):
    gate = asyncio.Event()

    async def hang(request, hypervisor):
        await gate.wait()

    world.host.agent.behaviors["INSTANCE_REBOOT"] = hang
    op = await submit(world, "INSTANCE_REBOOT", world.placed)
    await world.worker.dispatch()
    await asyncio.sleep(0.5)
    await world.worker.drain()
    await asyncio.sleep(3.5)
    assert await world.worker.expire() == 1
    assert state_of(op)[0] == "UNKNOWN"


async def test_unadmitted_server_certificate_is_never_trusted(world):
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_node_certificate SET revoked_at = now() WHERE node_id=%s", (world.node_id,)
        )
        conn.commit()
    op = await submit(world, "INSTANCE_START", world.placed)
    await world.worker.dispatch()
    await world.worker.idle()
    assert state_of(op)[0] == "RETRY_WAIT"
    assert world.hypervisor.calls == []


async def test_agent_rejects_non_control_identity(world):
    key, csr = key_and_csr()
    node_client = pem(world.ca.issue(world.node_id, csr, "CLIENT"))
    intruder = AgentClient(node_client, key)
    target = await world.worker.directory.resolve(world.node_id)
    try:
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            await intruder.probe(target, pb.ProbeRequest(operation_id="x"), 5)
        assert caught.value.code() == grpc.StatusCode.PERMISSION_DENIED
    finally:
        await intruder.close()


async def test_client_pinned_to_db_certificates_rejects_impostor(world):
    impostor = AgentHost(world.ca, world.node_id, world.host.journal.parent / "x", Hypervisor())
    (world.host.journal.parent / "x").mkdir()
    await world.host.stop()
    impostor.port = world.host.port
    await impostor.start()
    try:
        op = await submit(world, "INSTANCE_START", world.placed)
        await drive(world, op, {"UNKNOWN"}, seconds=30)
        assert impostor.hypervisor.calls == []
    finally:
        await impostor.stop()
