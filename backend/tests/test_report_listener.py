"""Actual TLS sockets + PostgreSQL admission; no forwarded identity or fake TLS."""

import asyncio
import json
import ssl
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy import text

from app.transport.report_listener import ReportListener, server_context
from tests.test_node_identity import nodes  # noqa: F401 -- shared real database fixture
from tests.node_ca_fixtures import make_ca


def key_and_csr():
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(key, hashes.SHA256())
    )
    return key, csr.public_bytes(serialization.Encoding.PEM)


def write_key(path, key):
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)


@pytest.fixture
async def tls_environment(nodes, tmp_path):  # noqa: F811 -- pytest resolves imported shared fixture
    db, repo, ids = nodes
    ca = repo.ca
    server_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca.certificate.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.certificate.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca._key, hashes.SHA256())
    )
    ca_file, cert_file, key_file = (
        tmp_path / "ca.pem",
        tmp_path / "server.pem",
        tmp_path / "server.key",
    )
    ca_file.write_bytes(ca.certificate.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    write_key(key_file, server_key)
    listener = ReportListener(
        repo,
        server_context(str(cert_file), str(key_file), str(ca_file)),
        poll_seconds=0.05,
        request_seconds=2,
    )
    port = await listener.start()

    async def client(node_id, *, enrolled=True, purpose="CLIENT", foreign_ca=False):
        key, csr = key_and_csr()
        if enrolled:
            token = await repo.bootstrap("test-operator", uuid4(), node_id)
            cert = (await repo.enroll(token, csr, uuid4())).encode()
        else:
            issuer = make_ca() if foreign_ca else ca
            cert = issuer.issue(node_id, csr, purpose).public_bytes(serialization.Encoding.PEM)
        cert_path, key_path = tmp_path / (str(uuid4()) + ".pem"), tmp_path / (str(uuid4()) + ".key")
        cert_path.write_bytes(cert)
        write_key(key_path, key)
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(ca_file))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(str(cert_path), str(key_path))
        return context, cert

    yield db, repo, ids, listener, port, client, ca_file
    await listener.close()


async def connect(port, context):
    return await asyncio.open_connection(
        "127.0.0.1", port, ssl=context, server_hostname="localhost"
    )


async def request(
    reader, writer, method="GET", target="/internal/v1/identity", body=b"", headers=b""
):
    writer.write(
        method.encode()
        + b" "
        + target.encode()
        + b" HTTP/1.1\r\nHost: localhost\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n"
        + headers
        + b"\r\n"
        + body
    )
    await writer.drain()
    async with asyncio.timeout(3):
        head = await reader.readuntil(b"\r\n\r\n")
        size = int(
            next(
                line.split(b":", 1)[1]
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
        )
        return int(head.split(b" ")[1]), json.loads(await reader.readexactly(size))


async def test_real_tls_peer_heartbeat_and_forged_body_rejected(tls_environment):
    db, _, ids, _, port, client, _ = tls_environment
    context, _ = await client(ids[0])
    reader, writer = await connect(port, context)
    try:
        status, body = await request(
            reader, writer, headers=b"X-Node-ID: forged\r\nX-SSL-Client-Cert: forged\r\n"
        )
        assert status == 200
        assert body == {"node_id": str(ids[0])}
        payload = json.dumps({"agent_version": "test-1", "protocol_version": 1}).encode()
        assert (await request(reader, writer, "POST", "/internal/v1/heartbeat", payload))[0] == 200
        async with db.transaction("verify", uuid4()) as session:
            row = (
                await session.execute(
                    text("SELECT last_seen_at,status FROM t_node WHERE id=:node"), {"node": ids[0]}
                )
            ).one()
            assert row.last_seen_at is not None
            assert row.status == "OFFLINE"
        forged = json.dumps(
            {"agent_version": "test", "protocol_version": 1, "node_id": str(ids[1])}
        ).encode()
        assert (await request(reader, writer, "POST", "/internal/v1/heartbeat", forged))[0] == 422
        assert (
            await request(
                reader,
                writer,
                "POST",
                "/internal/v1/heartbeat",
                b'{"agent_version":"x","protocol_version":2}',
            )
        )[0] == 422
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("bad", ["missing", "foreign", "unregistered", "server-purpose"])
async def test_tls_rejects_missing_foreign_unregistered_and_wrong_purpose(tls_environment, bad):
    _, _, ids, _, port, client, ca_file = tls_environment
    if bad == "missing":
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(ca_file))
    else:
        context, _ = await client(
            ids[0],
            enrolled=False,
            purpose="SERVER" if bad == "server-purpose" else "CLIENT",
            foreign_ca=bad == "foreign",
        )
    writer = None
    try:
        try:
            reader, writer = await connect(port, context)
            writer.write(b"GET /internal/v1/identity HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            async with asyncio.timeout(3):
                assert await reader.read() == b""
        except ssl.SSLError, ConnectionError:
            pass
    finally:
        if writer:
            writer.close()


@pytest.mark.parametrize("action", ["revoke", "quarantine", "retire"])
async def test_idle_live_socket_closed_without_notify_consumer(tls_environment, action):
    db, repo, ids, _, port, client, _ = tls_environment
    context, cert = await client(ids[0])
    reader, writer = await connect(port, context)
    assert (await request(reader, writer))[0] == 200
    if action == "quarantine":
        await repo.quarantine("operator", uuid4(), ids[0], "test")
    elif action == "revoke":
        fingerprint = x509.load_pem_x509_certificate(cert).fingerprint(hashes.SHA256()).hex()
        await repo.revoke("operator", uuid4(), ids[0], fingerprint, "test")
    else:
        async with db.transaction("retire-fixture", uuid4()) as session:
            await session.execute(
                text(
                    "UPDATE t_node_certificate SET retire_at=clock_timestamp()-interval '1 second' WHERE node_id=:node"
                ),
                {"node": ids[0]},
            )
    try:
        async with asyncio.timeout(3):
            assert await reader.read() == b""
    except ssl.SSLError, ConnectionError:
        pass
    writer.close()


async def test_malformed_oversized_and_slow_requests_closed(tls_environment):
    _, _, ids, _, port, client, _ = tls_environment
    context, _ = await client(ids[0])
    for payload in [
        b"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: localhost\r\nX-Pad: " + b"x" * 17000,
        b"GET / HTTP/1.1\r\n",
    ]:
        reader, writer = await connect(port, context)
        writer.write(payload)
        await writer.drain()
        try:
            async with asyncio.timeout(4):
                assert await reader.read() == b""
        except ssl.SSLError, ConnectionError:
            pass
        writer.close()


async def test_database_admission_failure_closes_live_socket(tls_environment):
    db, _, ids, _, port, client, _ = tls_environment
    context, _ = await client(ids[0])
    reader, writer = await connect(port, context)
    assert (await request(reader, writer))[0] == 200
    previous = db._role
    db._role = "invalid-role-fail-closed"
    try:
        async with asyncio.timeout(3):
            assert await reader.read() == b""
    except ssl.SSLError, ConnectionError:
        pass
    finally:
        db._role = previous
        writer.close()
