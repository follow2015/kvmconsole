"""Real TLS sockets and PostgreSQL: enrollment entry, rotation and node liveness transitions."""

import asyncio
import json
import ssl
from uuid import uuid4

import pytest
from cryptography import x509
from sqlalchemy import text

from app.security.node_certificates import node_dns_name
from app.transport.enrollment_listener import (
    EnrollmentListener,
    FailureLimiter,
    enrollment_context,
)
from app.transport.report_listener import ReportListener, server_context
from tests.node_ca_fixtures import write_server_files
from tests.test_node_identity import nodes  # noqa: F401 -- shared real database fixture
from tests.test_report_listener import connect, key_and_csr, request, write_key


@pytest.fixture
async def entry(nodes, tmp_path):  # noqa: F811 -- pytest resolves imported shared fixture
    db, repo, ids = nodes
    cert_file, key_file, ca_file = write_server_files(repo.ca, tmp_path)
    limiter = FailureLimiter(max_failures=3, window_seconds=60)
    enrollment = EnrollmentListener(
        repo, enrollment_context(cert_file, key_file), request_seconds=2, limiter=limiter
    )
    report = ReportListener(
        repo, server_context(cert_file, key_file, ca_file), poll_seconds=0.05, request_seconds=2
    )
    enroll_port, report_port = await enrollment.start(), await report.start()
    yield db, repo, ids, enroll_port, report_port, ca_file, limiter, tmp_path
    await enrollment.close()
    await report.close()


def anonymous_context(ca_file):
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


async def enroll_call(port, ca_file, payload, target="/internal/v1/enroll"):
    reader, writer = await connect(port, anonymous_context(ca_file))
    try:
        return await request(reader, writer, "POST", target, json.dumps(payload).encode())
    finally:
        writer.close()


async def mtls_context(tmp_path, ca_file, pem, key):
    cert_path, key_path = tmp_path / (str(uuid4()) + ".pem"), tmp_path / (str(uuid4()) + ".key")
    cert_path.write_bytes(pem.encode())
    write_key(key_path, key)
    context = anonymous_context(ca_file)
    context.load_cert_chain(str(cert_path), str(key_path))
    return context


async def test_enroll_then_heartbeat_then_rotate_server_certificate(entry):
    db, repo, ids, enroll_port, report_port, ca_file, _, tmp_path = entry
    token = await repo.bootstrap("operator", uuid4(), ids[0])
    key, csr = key_and_csr()
    status, body = await enroll_call(
        enroll_port, ca_file, {"token": token, "csr_pem": csr.decode()}
    )
    assert status == 200
    client_pem = body["certificate_pem"]
    context = await mtls_context(tmp_path, ca_file, client_pem, key)
    reader, writer = await connect(report_port, context)
    try:
        beat = json.dumps(
            {
                "agent_version": "t",
                "protocol_version": 1,
                "ready": True,
                "capacity": {"vcpu": 8, "memory_mb": 8192, "disk_gb": 100},
                "operations": ["INSTANCE_CREATE"],
            }
        ).encode()
        assert (await request(reader, writer, "POST", "/internal/v1/heartbeat", beat))[0] == 200
        async with db.transaction("verify", uuid4()) as session:
            row = (
                await session.execute(
                    text("SELECT status FROM t_node WHERE id=:node"), {"node": ids[0]}
                )
            ).one()
            assert row.status == "ONLINE"
        server_key, server_csr = key_and_csr()
        status, rotated = await request(
            reader,
            writer,
            "POST",
            "/internal/v1/rotate",
            json.dumps(
                {"csr_pem": server_csr.decode(), "purpose": "SERVER", "overlap_seconds": 120}
            ).encode(),
        )
        assert status == 200
        server_cert = x509.load_pem_x509_certificate(rotated["certificate_pem"].encode())
        names = server_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert names.get_values_for_type(x509.DNSName) == [node_dns_name(ids[0])]
        assert (
            await repo.authenticate(rotated["certificate_pem"].encode(), ids[0], "SERVER") == ids[0]
        )
        assert (
            await request(
                reader,
                writer,
                "POST",
                "/internal/v1/rotate",
                json.dumps({"csr_pem": "not a csr"}).encode(),
            )
        )[0] == 422
    finally:
        writer.close()


async def test_refusals_are_uniform_and_token_is_single_use(entry):
    _, repo, ids, port, _, ca_file, limiter, _ = entry
    token = await repo.bootstrap("operator", uuid4(), ids[0])
    _, csr = key_and_csr()
    assert (await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()}))[0] == 200
    consumed = await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()})
    unknown = await enroll_call(port, ca_file, {"token": "u" * 64, "csr_pem": csr.decode()})
    assert consumed == unknown == (403, {"error": "enrollment refused"})
    assert limiter.blocked("127.0.0.1") is False


async def test_invalid_csr_does_not_consume_the_token(entry):
    _, repo, ids, port, _, ca_file, _, _ = entry
    token = await repo.bootstrap("operator", uuid4(), ids[1])
    status, body = await enroll_call(port, ca_file, {"token": token, "csr_pem": "garbage"})
    assert (status, body) == (422, {"error": "invalid certificate request"})
    _, csr = key_and_csr()
    assert (await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()}))[0] == 200


async def test_expired_bootstrap_is_refused(entry):
    db, repo, ids, port, _, ca_file, _, _ = entry
    token = await repo.bootstrap("operator", uuid4(), ids[2])
    async with db.transaction("age", uuid4()) as session:
        await session.execute(
            text(
                "UPDATE t_node_enrollment SET expires_at=clock_timestamp()-interval '1 second' WHERE node_id=:n"
            ),
            {"n": ids[2]},
        )
    _, csr = key_and_csr()
    assert (await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()}))[0] == 403


async def test_repeated_failures_block_even_a_valid_token(entry):
    _, repo, ids, port, _, ca_file, limiter, _ = entry
    _, csr = key_and_csr()
    for attempt in range(3):
        status, _ = await enroll_call(
            port, ca_file, {"token": f"{attempt}" * 40, "csr_pem": csr.decode()}
        )
        assert status == 403
    token = await repo.bootstrap("operator", uuid4(), ids[3])
    assert (await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()}))[0] == 429
    limiter._failures.clear()
    assert (await enroll_call(port, ca_file, {"token": token, "csr_pem": csr.decode()}))[0] == 200


async def test_unknown_route_malformed_and_oversized_requests(entry):
    _, _, _, port, _, ca_file, _, _ = entry
    assert (await enroll_call(port, ca_file, {}, target="/other"))[0] == 404
    assert (await enroll_call(port, ca_file, {"token": "x"}))[0] == 422
    assert (await enroll_call(port, ca_file, {"token": "t" * 40, "csr_pem": "c", "node_id": "x"}))[
        0
    ] == 422
    reader, writer = await connect(port, anonymous_context(ca_file))
    writer.write(
        b"POST /internal/v1/enroll HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999\r\n\r\n"
    )
    await writer.drain()
    try:
        async with asyncio.timeout(3):
            assert await reader.read() == b""
    except ssl.SSLError, ConnectionError:
        pass
    writer.close()


async def test_plaintext_and_tls12_clients_cannot_enroll(entry):
    _, _, _, port, _, ca_file, _, _ = entry
    context = anonymous_context(ca_file)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with pytest.raises((ssl.SSLError, ConnectionError)):
        await connect(port, context)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"POST /internal/v1/enroll HTTP/1.1\r\nHost: localhost\r\n\r\n")
    await writer.drain()
    try:
        async with asyncio.timeout(3):
            assert await reader.read() == b""
    except ConnectionError:
        pass
    writer.close()


async def test_stale_nodes_go_offline_and_heartbeat_restores_them(entry):
    db, repo, ids, _, _, _, _, _ = entry
    for node in ids[:2]:
        await repo.bootstrap("operator", uuid4(), node)
    tokens = {node: await repo.bootstrap("operator", uuid4(), node) for node in ids[:2]}
    pems = {}
    for node, token in tokens.items():
        pems[node] = (await repo.enroll(token, key_and_csr()[1], uuid4())).encode()
        await repo.heartbeat(
            pems[node],
            node,
            "t",
            ready=True,
            capacity={"vcpu": 8, "memory_mb": 8192, "disk_gb": 100},
        )
    async with db.transaction("age", uuid4()) as session:
        await session.execute(
            text(
                "UPDATE t_node SET last_seen_at=clock_timestamp()-interval '1 hour', status=:s WHERE id=:n"
            ),
            {"s": "DRAINING", "n": ids[1]},
        )
        await session.execute(
            text("UPDATE t_node SET last_seen_at=clock_timestamp()-interval '1 hour' WHERE id=:n"),
            {"n": ids[0]},
        )
    with pytest.raises(ValueError):
        await repo.mark_stale_offline("sweeper", uuid4(), 1)
    assert await repo.mark_stale_offline("sweeper", uuid4(), 30) == [ids[0]]
    assert await repo.mark_stale_offline("sweeper", uuid4(), 30) == []
    async with db.transaction("verify", uuid4()) as session:
        states = dict(
            (
                await session.execute(
                    text("SELECT id,status FROM t_node WHERE id=ANY(:ids)"), {"ids": list(ids[:2])}
                )
            ).all()
        )
    assert states == {ids[0]: "OFFLINE", ids[1]: "DRAINING"}
    await repo.heartbeat(
        pems[ids[0]],
        ids[0],
        "t",
        ready=True,
        capacity={"vcpu": 8, "memory_mb": 8192, "disk_gb": 100},
    )
    await repo.heartbeat(
        pems[ids[1]],
        ids[1],
        "t",
        ready=True,
        capacity={"vcpu": 8, "memory_mb": 8192, "disk_gb": 100},
    )
    async with db.transaction("verify", uuid4()) as session:
        states = dict(
            (
                await session.execute(
                    text("SELECT id,status FROM t_node WHERE id=ANY(:ids)"), {"ids": list(ids[:2])}
                )
            ).all()
        )
    assert states == {ids[0]: "ONLINE", ids[1]: "DRAINING"}


def test_failure_limiter_window_expiry_and_bounded_memory():
    now = [100.0]
    limiter = FailureLimiter(max_failures=2, window_seconds=10, max_sources=2, clock=lambda: now[0])
    limiter.record("a")
    limiter.record("a")
    assert limiter.blocked("a")
    now[0] = 111
    assert not limiter.blocked("a")
    limiter.record("b")
    limiter.record("c")
    limiter.record("d")
    assert len(limiter._failures) == 2
    assert "b" not in limiter._failures
    with pytest.raises(ValueError):
        FailureLimiter(max_failures=0)
