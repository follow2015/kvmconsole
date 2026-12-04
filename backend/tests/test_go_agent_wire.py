"""Worker -> mTLS gRPC -> real Go Agent wire test against PostgreSQL and libvirt's test driver."""

import asyncio
import hashlib
import os
import socket
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import grpc
import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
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
from tests.node_ca_fixtures import make_ca
from tests.test_worker_e2e import key_and_csr, pem, raw_url


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_port(port: int, process: subprocess.Popen) -> None:
    for _ in range(100):
        if process.poll() is not None:
            pytest.fail(f"Go agent exited early with {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            await asyncio.sleep(0.1)
    pytest.fail("Go agent did not accept connections")


@pytest.fixture
async def go_world(request: pytest.FixtureRequest, tmp_path: Path):
    real_domain = request.module.__name__.endswith("test_go_agent_real_domain")
    libvirt_uri = (
        os.environ.get("KVM_LIBVIRT_URI", "qemu:///system") if real_domain else "test:///default"
    )
    domain_name = os.environ.get("KVM_REAL_DOMAIN", "test") if real_domain else "test"
    system_url = os.environ.get("KVM_SYSTEM_TEST_URL")
    tenant_url = os.environ.get("KVM_TEST_DATABASE_URL")
    binary = Path(os.environ.get("KVM_GO_AGENT", "/opt/kvmconsole/agent/kvm-agent"))
    if not system_url or not tenant_url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("system and tenant test URLs required")
        pytest.skip("real PostgreSQL system role required")
    if not await asyncio.to_thread(binary.is_file):
        pytest.skip("Go agent binary not present")

    ca = make_ca()
    node_id, region, site = uuid4(), uuid4(), uuid4()
    server_key, server_csr = key_and_csr()
    server_cert = ca.issue(node_id, server_csr, "SERVER")
    ca_path = tmp_path / "node-ca.pem"
    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    revoked_path = tmp_path / "revoked.txt"
    await asyncio.to_thread(ca_path.write_bytes, pem(ca.certificate))
    await asyncio.to_thread(cert_path.write_bytes, pem(server_cert))
    await asyncio.to_thread(key_path.write_bytes, server_key)
    await asyncio.to_thread(revoked_path.write_text, "", "utf-8")

    port = _free_port()
    log = await asyncio.to_thread((tmp_path / "agent.log").open, "wb")
    process = await asyncio.to_thread(
        subprocess.Popen,
        [
            str(binary),
            "-listen",
            f"127.0.0.1:{port}",
            "-journal",
            str(tmp_path / "journal.json"),
            "-server-cert",
            str(cert_path),
            "-server-key",
            str(key_path),
            "-node-ca",
            str(ca_path),
            "-revocations",
            str(revoked_path),
            "-libvirt-uri",
            libvirt_uri,
            "-allow-domain-override",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    await _wait_for_port(port, process)

    tenants = TenantDatabase(tenant_url, pool_size=6)
    system = SystemDatabase(system_url, role=os.environ.get("KVM_SYSTEM_TEST_ROLE"))
    operations = OperationRepository(build_registry())
    instances = InstanceRepository()
    actor = Actor(uuid4(), "go-wire", uuid4())
    project = uuid4()

    async with await psycopg.AsyncConnection.connect(raw_url()) as conn:
        await conn.execute(
            "INSERT INTO t_region(id,code,name) VALUES (%s,%s,'go-wire')", (region, str(region))
        )
        await conn.execute(
            "INSERT INTO t_site(id,region_id,code) VALUES (%s,%s,'go-wire')", (site, region)
        )
        await conn.execute(
            "INSERT INTO t_node(id,site_id,agent_endpoint,status) VALUES (%s,%s,%s,'ONLINE')",
            (node_id, site, f"https://127.0.0.1:{port}"),
        )
        await conn.execute(
            "INSERT INTO t_node_certificate(id,node_id,fingerprint,serial,purpose,certificate_pem,"
            "not_before,not_after) VALUES (%s,%s,%s,%s,'SERVER',%s,%s,%s)",
            (
                uuid4(),
                node_id,
                hashlib.sha256(server_cert.public_bytes(serialization.Encoding.DER)).hexdigest(),
                str(server_cert.serial_number),
                pem(server_cert).decode(),
                server_cert.not_valid_before_utc,
                server_cert.not_valid_after_utc,
            ),
        )
        await conn.commit()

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
        await instances.place(session, actor, placed, node_id)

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

    class World:
        pass

    world = World()
    world.worker, world.operations, world.tenants, world.system = (
        worker,
        operations,
        tenants,
        system,
    )
    world.actor, world.placed, world.node_id, world.client = actor, placed, node_id, client
    world.domain_name = domain_name
    world.process, world.revoked_path, world.ca = process, revoked_path, ca
    world.tmp_path, world.port = tmp_path, port
    world.binary, world.libvirt_uri, world.log = binary, libvirt_uri, log

    async def submit_go(operation_type: str, *, payload: dict | None = None) -> str:
        async with tenants.transaction(actor.tenant_id) as session:
            response = await operations.submit(
                session,
                actor,
                uuid4().hex,
                operation_type,
                (placed,),
                payload or {"domain": domain_name},
            )
        return response["operation_id"]

    async def settle_go(operation_id: str, seconds: float = 20) -> tuple[str, str | None, dict]:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await worker.cycle()
            await worker.idle()
            with psycopg.connect(raw_url()) as conn:
                row = conn.execute(
                    "SELECT state, error_class, result FROM t_operation WHERE id=%s",
                    (operation_id,),
                ).fetchone()
            if row[0] in {"SUCCEEDED", "FAILED", "REVOKED", "NEEDS_RECONCILE", "UNKNOWN"}:
                return row
            await asyncio.sleep(0.2)
        pytest.fail(f"Go operation {operation_id} did not settle")

    world.submit_go, world.settle_go = submit_go, settle_go
    yield world

    await worker.drain()
    await client.close()
    await asyncio.to_thread(process.terminate)
    try:
        await asyncio.to_thread(process.wait, 5)
    except subprocess.TimeoutExpired:
        await asyncio.to_thread(process.kill)
    await asyncio.to_thread(log.close)
    await tenants.close()
    await system.close()


async def test_go_agent_start_succeeds_over_wire(go_world) -> None:
    async with go_world.tenants.transaction(go_world.actor.tenant_id) as session:
        response = await go_world.operations.submit(
            session,
            go_world.actor,
            uuid4().hex,
            "INSTANCE_START",
            (go_world.placed,),
            {"domain": go_world.domain_name},
        )
    operation_id = response["operation_id"]

    for _ in range(100):
        await go_world.worker.cycle()
        await go_world.worker.idle()
        with psycopg.connect(raw_url()) as conn:
            state, error, result = conn.execute(
                "SELECT state, error_class, result FROM t_operation WHERE id=%s", (operation_id,)
            ).fetchone()
        if state in {"SUCCEEDED", "FAILED", "REVOKED"}:
            break
        await asyncio.sleep(0.3)
    else:
        pytest.fail("operation did not settle")

    assert (state, error) == ("SUCCEEDED", None), result
    assert result["power"] == "running"
    assert isinstance(result, dict)


async def test_go_agent_unsupported_operation_is_permanent(go_world) -> None:
    target = await go_world.worker.directory.resolve(go_world.node_id)
    request = pb.ExecuteRequest(
        operation_id=str(uuid4()),
        lease_epoch=1,
        operation_type="INSTANCE_FORMAT",
        contract_version=1,
        request_hash=hashlib.sha256(b"format").hexdigest(),
        instance_id=str(go_world.placed),
        payload_json=b"{}",
        wait_ms=100,
    )
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await go_world.client.execute(target, request, 5)
    assert caught.value.code() == grpc.StatusCode.UNIMPLEMENTED


async def test_go_agent_revoked_control_cert_is_refused(go_world) -> None:
    control_cert = go_world.client._certificate
    serial = x509.load_pem_x509_certificate(control_cert).serial_number
    await asyncio.to_thread(go_world.revoked_path.write_text, f"{serial:x}\n", "utf-8")
    op = await go_world.submit_go("INSTANCE_START")
    go_world.client.replace_identity(control_cert, go_world.client._key)
    state, error, _ = await go_world.settle_go(op, seconds=15)
    assert state in {"RETRY_WAIT", "UNKNOWN"}, (state, error)


async def test_go_agent_restart_preserves_journal_across_restart(go_world) -> None:
    op = await go_world.submit_go("INSTANCE_START")
    await go_world.worker.dispatch()
    await asyncio.sleep(0.5)
    await asyncio.to_thread(go_world.process.kill)
    await asyncio.to_thread(go_world.process.wait, 5)
    log = await asyncio.to_thread((go_world.tmp_path / "agent-restart.log").open, "wb")
    restarted = await asyncio.to_thread(
        subprocess.Popen,
        [
            str(go_world.binary),
            "-listen",
            f"127.0.0.1:{go_world.port}",
            "-journal",
            str(go_world.tmp_path / "journal.json"),
            "-server-cert",
            str(go_world.tmp_path / "server.crt"),
            "-server-key",
            str(go_world.tmp_path / "server.key"),
            "-node-ca",
            str(go_world.tmp_path / "node-ca.pem"),
            "-revocations",
            str(go_world.revoked_path),
            "-libvirt-uri",
            go_world.libvirt_uri,
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    go_world.process = restarted
    await _wait_for_port(go_world.port, restarted)
    go_world.client.replace_identity(go_world.client._certificate, go_world.client._key)
    state, error, result = await go_world.settle_go(op, seconds=20)
    assert state in {"UNKNOWN", "NEEDS_RECONCILE", "SUCCEEDED"}, (state, error, result)
    await asyncio.to_thread(log.close)
