"""Real PostgreSQL enrollment, certificate lifecycle and independent role privileges."""

import asyncio
import os
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.domain.operations import Conflict
from app.persistence.database import NodeIdentityDatabase, TenantDatabase
from app.persistence.node_identity import NodeIdentityRepository
from tests.node_ca_fixtures import make_ca, make_csr


@pytest.fixture
async def nodes():
    url = os.environ.get("KVM_NODE_IDENTITY_TEST_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("dedicated node identity test URL required")
        pytest.skip("real PostgreSQL node role required")
    db = NodeIdentityDatabase(
        url, role=os.environ.get("KVM_NODE_IDENTITY_TEST_ROLE", "kvm_node_identity")
    )
    ca = make_ca()
    repo = NodeIdentityRepository(db, ca)
    ids = tuple(uuid4() for _ in range(4))
    import psycopg

    raw = os.environ["KVM_MIGRATION_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    async with await psycopg.AsyncConnection.connect(raw) as conn:
        region, site = uuid4(), uuid4()
        await conn.execute(
            "INSERT INTO t_region(id,code,name) VALUES (%s,%s,'node-tests')", (region, str(region))
        )
        await conn.execute(
            "INSERT INTO t_site(id,region_id,code) VALUES (%s,%s,'nodes')", (site, region)
        )
        for node in ids:
            await conn.execute(
                "INSERT INTO t_node(id,site_id,agent_endpoint) VALUES (%s,%s,%s)",
                (node, site, "https://" + str(node) + ":9443"),
            )
    yield db, repo, ids
    await db.close()


async def enroll(repo, node):
    token = await repo.bootstrap("operator", uuid4(), node)
    return await repo.enroll(token, make_csr(), uuid4())


async def test_bootstrap_consumed_once_under_concurrency(nodes):
    db, repo, ids = nodes
    token = await repo.bootstrap("operator", uuid4(), ids[0])
    csr = make_csr()
    results = await asyncio.gather(
        *(repo.enroll(token, csr, uuid4()) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(result, str) for result in results) == 1
    assert sum(isinstance(result, PermissionError) for result in results) == 1
    pem = next(result.encode() for result in results if isinstance(result, str))
    assert await repo.authenticate(pem, ids[0]) == ids[0]
    async with db.transaction("verify", uuid4()) as session:
        assert (
            await session.execute(text("SELECT status FROM t_node WHERE id=:id"), {"id": ids[0]})
        ).scalar_one() == "OFFLINE"
        assert token not in str(
            (await session.execute(text("SELECT token_hash FROM t_node_enrollment"))).all()
        )
    with pytest.raises(Conflict):
        await repo.bootstrap("operator", uuid4(), ids[0])


async def test_expired_replaced_and_invalid_csr_tokens(nodes):
    db, repo, ids = nodes
    old = await repo.bootstrap("operator", uuid4(), ids[0])
    fresh = await repo.bootstrap("operator", uuid4(), ids[0])
    with pytest.raises(PermissionError):
        await repo.enroll(old, make_csr(), uuid4())
    with pytest.raises(ValueError):
        await repo.enroll(fresh, b"bad csr", uuid4())
    assert (
        await repo.authenticate((await repo.enroll(fresh, make_csr(), uuid4())).encode(), ids[0])
        == ids[0]
    )
    expired = await repo.bootstrap("operator", uuid4(), ids[1])
    async with db.transaction("expire-fixture", uuid4()) as session:
        await session.execute(
            text(
                "UPDATE t_node_enrollment SET expires_at=clock_timestamp()-interval '1 second' WHERE node_id=:node"
            ),
            {"node": ids[1]},
        )
    with pytest.raises(PermissionError):
        await repo.enroll(expired, make_csr(), uuid4())
    with pytest.raises(PermissionError):
        await repo.enroll("unknown", make_csr(), uuid4())


async def test_rotation_overlap_and_endpoint_stays_registered(nodes):
    db, repo, ids = nodes
    original = (await enroll(repo, ids[0])).encode()
    rotated = (await repo.rotate(original, ids[0], make_csr(), uuid4())).encode()
    assert await repo.authenticate(original, ids[0]) == ids[0]
    assert await repo.authenticate(rotated, ids[0]) == ids[0]
    server = (await repo.rotate(rotated, ids[0], make_csr(), uuid4(), purpose="SERVER")).encode()
    assert await repo.authenticate(server, ids[0], "SERVER") == ids[0]
    with pytest.raises(ValueError):
        await repo.authenticate(server, ids[0], "CLIENT")
    async with db.transaction("expire-overlap", uuid4()) as session:
        await session.execute(
            text(
                "UPDATE t_node_certificate SET retire_at=clock_timestamp()-interval '1 second' WHERE fingerprint=:hash"
            ),
            {"hash": x509.load_pem_x509_certificate(original).fingerprint(hashes.SHA256()).hex()},
        )
        assert (
            str(ids[0])
            in (
                await session.execute(
                    text("SELECT agent_endpoint FROM t_node WHERE id=:id"), {"id": ids[0]}
                )
            ).scalar_one()
        )
    with pytest.raises(PermissionError):
        await repo.authenticate(original, ids[0])
    assert await repo.authenticate(rotated, ids[0]) == ids[0]


async def test_revoke_and_quarantine_persist_session_close_events(nodes):
    db, repo, ids = nodes
    first = (await enroll(repo, ids[0])).encode()
    rotated = (await repo.rotate(first, ids[0], make_csr(), uuid4())).encode()
    fingerprint = x509.load_pem_x509_certificate(first).fingerprint(hashes.SHA256()).hex()
    await repo.revoke("operator", uuid4(), ids[0], fingerprint, "compromised")
    with pytest.raises(PermissionError):
        await repo.authenticate(first, ids[0])
    assert await repo.authenticate(rotated, ids[0]) == ids[0]
    await repo.quarantine("operator", uuid4(), ids[0], "isolate")
    with pytest.raises(PermissionError):
        await repo.authenticate(rotated, ids[0])
    async with db.transaction("verify", uuid4()) as session:
        actions = (
            (
                await session.execute(
                    text("SELECT action FROM t_node_identity_event WHERE node_id=:id"),
                    {"id": ids[0]},
                )
            )
            .scalars()
            .all()
        )
        assert actions == ["CLOSE_CERT_SESSIONS", "CLOSE_NODE_SESSIONS"]
    with pytest.raises(DBAPIError):
        async with db.transaction("tamper", uuid4()) as session:
            await session.execute(text("UPDATE t_system_audit_event SET actor='forged'"))


async def test_identity_role_and_tenant_role_are_separate(nodes):
    db, _, _ = nodes
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db.transaction("wrong-scope", uuid4()) as session:
            await session.execute(text("SELECT * FROM t_user_session"))
    tenant = TenantDatabase(os.environ["KVM_TEST_DATABASE_URL"])
    try:
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant.transaction(uuid4()) as session:
                await session.execute(text("SELECT * FROM t_node_certificate"))
    finally:
        await tenant.close()
    wrong = NodeIdentityDatabase(os.environ["KVM_TEST_DATABASE_URL"])
    try:
        with pytest.raises(PermissionError, match="dedicated"):
            async with wrong.transaction("wrong", uuid4()):
                pytest.fail("wrong role accepted")
    finally:
        await wrong.close()


async def test_ca_valid_but_unregistered_certificate_rejected(nodes):
    _, repo, ids = nodes
    await enroll(repo, ids[0])
    from cryptography.hazmat.primitives import serialization

    cert = repo.ca.issue(ids[0], make_csr(), "CLIENT").public_bytes(serialization.Encoding.PEM)
    with pytest.raises(PermissionError, match="admitted"):
        await repo.authenticate(cert, ids[0])
    registered = (await enroll(repo, ids[1])).encode()
    with pytest.raises(ValueError, match="URI"):
        await repo.authenticate(registered, ids[0])


async def test_system_audit_trigger_rejects_even_privileged_dml(nodes):
    _, repo, ids = nodes
    await enroll(repo, ids[0])
    import psycopg

    raw = os.environ["KVM_MIGRATION_DATABASE_URL"].replace("postgresql+psycopg:", "postgresql:")
    async with await psycopg.AsyncConnection.connect(raw) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
            await conn.execute("DELETE FROM t_system_audit_event WHERE node_id=%s", (ids[0],))
