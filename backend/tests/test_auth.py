"""Real database + HTTP auth lifecycle and project authorization regression."""

import asyncio
import os
import secrets
from datetime import timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text

from app.domain.operations import Actor, OperationContract, OperationRegistry, RecoveryPolicy
from app.main import app
from app.persistence.database import TenantDatabase
from app.persistence.instances import InstanceRepository
from app.persistence.operations import OperationRepository
from app.security.tokens import TokenCodec, password_hash
from app.services.auth import AuthService


@pytest.fixture
async def auth_environment():
    url = os.environ.get("KVM_TEST_DATABASE_URL")
    if not url:
        if os.environ.get("KVM_REQUIRE_DB_TESTS") == "1":
            pytest.fail("database required")
        pytest.skip("make check-db uses real PostgreSQL")
    db = TenantDatabase(url, pool_size=4)
    codec = TokenCodec(SecretStr(secrets.token_urlsafe(48)))
    service = AuthService(db, codec)
    tenant, user, project = uuid4(), uuid4(), uuid4()
    password = secrets.token_urlsafe(24)
    encoded = await asyncio.to_thread(password_hash, password)
    async with db.transaction(tenant) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"),
            {"id": tenant, "name": str(tenant)},
        )
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:id,:tenant,'first')"),
            {"id": project, "tenant": tenant},
        )
        await session.execute(
            text(
                "INSERT INTO t_user_account(id,tenant_id,username,password_hash) VALUES (:id,:tenant,'alice',:hash)"
            ),
            {"id": user, "tenant": tenant, "hash": encoded},
        )
        await session.execute(
            text(
                "INSERT INTO t_project_membership(tenant_id,user_id,project_id,role) VALUES (:tenant,:user,:project,'VIEWER')"
            ),
            {"tenant": tenant, "user": user, "project": project},
        )
        actor = Actor(tenant, str(user), uuid4())
        instance = await InstanceRepository().create(
            session, actor, project, {"desired_power": "STOPPED"}
        )
        ops = OperationRepository(
            OperationRegistry(
                (
                    OperationContract(
                        "TEST", 1, "test.probe", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)
                    ),
                )
            )
        )
        operation = await ops.submit(session, actor, str(uuid4()), "TEST", (instance,), {})
    previous = getattr(app.state, "auth_service", None)
    app.state.auth_service = service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, service, db, tenant, user, password, instance, operation["operation_id"]
    app.state.auth_service = previous
    await db.close()


async def login(env):
    client, _, _, tenant, _, password, _, _ = env
    result = await client.post(
        "/api/v1/auth/login",
        json={"tenant_id": str(tenant), "username": "alice", "password": password},
    )
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    return result.json()


def authorization(tokens):
    return {"Authorization": "Bearer " + tokens["access_token"]}


async def test_login_project_queries_logout_immediate_revocation(auth_environment):
    env = auth_environment
    client, _, _, _, _, _, instance, operation = env
    tokens = await login(env)
    assert tokens["expires_in"] == 300
    headers = authorization(tokens)
    result = await client.get(f"/api/v1/instances/{instance}", headers=headers)
    assert result.status_code == 200
    assert result.json()["desired"] == {"desired_power": "STOPPED"}
    assert result.json()["observed_state"] == "UNKNOWN"
    assert (await client.get(f"/api/v1/operations/{operation}", headers=headers)).status_code == 200
    assert (await client.post("/api/v1/auth/logout", headers=headers)).status_code == 204
    assert (await client.get(f"/api/v1/instances/{instance}", headers=headers)).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401


async def test_refresh_replay_revokes_rotated_session_after_commit(auth_environment):
    client, *_ = auth_environment
    original = await login(auth_environment)
    rotated = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": original["refresh_token"]}
    )
    assert rotated.status_code == 200
    assert rotated.json()["refresh_token"] != original["refresh_token"]
    replay = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": original["refresh_token"]}
    )
    assert replay.status_code == 401
    instance = auth_environment[6]
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(rotated.json()))
    ).status_code == 401


async def test_concurrent_refresh_has_one_winner_and_revokes_family(auth_environment):
    client, *_ = auth_environment
    original = await login(auth_environment)
    results = await asyncio.gather(
        *(
            client.post("/api/v1/auth/refresh", json={"refresh_token": original["refresh_token"]})
            for _ in range(2)
        )
    )
    assert sorted(result.status_code for result in results) == [200, 401]
    winner = next(result.json() for result in results if result.status_code == 200)
    assert (
        await client.get(f"/api/v1/instances/{auth_environment[6]}", headers=authorization(winner))
    ).status_code == 401


async def test_membership_removal_and_inactive_user_deny_existing_token(auth_environment):
    client, _, db, tenant, user, _, instance, operation = auth_environment
    tokens = await login(auth_environment)
    async with db.transaction(tenant) as session:
        await session.execute(
            text("DELETE FROM t_project_membership WHERE user_id=:id"), {"id": user}
        )
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(tokens))
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/operations/{operation}", headers=authorization(tokens))
    ).status_code == 404
    async with db.transaction(tenant) as session:
        await session.execute(
            text("UPDATE t_user_account SET active=false WHERE id=:id"), {"id": user}
        )
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(tokens))
    ).status_code == 401


async def test_invalid_login_token_kind_and_tenant_header_cannot_override(auth_environment):
    client, _, _, tenant, _, _, instance, _ = auth_environment
    bad = await client.post(
        "/api/v1/auth/login",
        json={"tenant_id": str(tenant), "username": "alice", "password": "wrong"},
    )
    assert bad.status_code == 401
    absent = await client.post(
        "/api/v1/auth/login",
        json={"tenant_id": str(tenant), "username": "absent", "password": "wrong"},
    )
    assert absent.status_code == 401
    tokens = await login(auth_environment)
    assert (await client.get(f"/api/v1/instances/{instance}")).status_code == 401
    assert (
        await client.get(
            f"/api/v1/instances/{instance}",
            headers={"Authorization": "Bearer " + tokens["refresh_token"]},
        )
    ).status_code == 401
    headers = authorization(tokens) | {"X-Tenant-ID": str(uuid4()), "X-User-ID": str(uuid4())}
    assert (await client.get(f"/api/v1/instances/{instance}", headers=headers)).status_code == 200
    assert (await client.get(f"/api/v1/instances/{uuid4()}", headers=headers)).status_code == 404


async def test_foreign_tenant_resource_invisible(auth_environment):
    client, _, db, _, _, _, instance, _ = auth_environment
    await login(auth_environment)
    other = uuid4()
    service = auth_environment[1]
    forged = service.codec.issue(other, uuid4(), uuid4(), "access", 0, timedelta(minutes=5))
    assert (
        await client.get(
            f"/api/v1/instances/{instance}", headers={"Authorization": "Bearer " + forged}
        )
    ).status_code == 401
    async with db.transaction(other) as session:
        assert (await session.execute(text("SELECT id FROM t_user_account"))).all() == []
        assert (await session.execute(text("SELECT id FROM t_user_session"))).all() == []


async def test_foreign_authenticated_user_cannot_read_resources(auth_environment):
    client, service, db, _, _, _, instance, operation = auth_environment
    tenant, user = uuid4(), uuid4()
    password = secrets.token_urlsafe(24)
    encoded = await asyncio.to_thread(password_hash, password)
    async with db.transaction(tenant) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:id,:name)"),
            {"id": tenant, "name": str(tenant)},
        )
        await session.execute(
            text(
                "INSERT INTO t_user_account(id,tenant_id,username,password_hash) VALUES (:id,:tenant,'other',:hash)"
            ),
            {"id": user, "tenant": tenant, "hash": encoded},
        )
    tokens = await service.login(tenant, "other", password, uuid4())
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(tokens))
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/operations/{operation}", headers=authorization(tokens))
    ).status_code == 404


async def test_session_expiry_and_suspended_tenant_fail_closed(auth_environment):
    client, _, db, tenant, _, _, instance, _ = auth_environment
    tokens = await login(auth_environment)
    async with db.transaction(tenant) as session:
        await session.execute(
            text("UPDATE t_user_session SET expires_at=clock_timestamp()-interval '1 second'")
        )
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(tokens))
    ).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401

    tokens = await login(auth_environment)
    async with db.transaction(tenant) as session:
        await session.execute(text("UPDATE t_tenant SET status='SUSPENDED'"))
    assert (
        await client.get(f"/api/v1/instances/{instance}", headers=authorization(tokens))
    ).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401


async def test_instance_list_paginates_without_duplicates_and_matches_detail(auth_environment):
    client, _, db, tenant, user, _, original, _ = auth_environment
    async with db.transaction(tenant) as session:
        project = (
            await session.execute(
                text("SELECT project_id FROM t_instance WHERE id=:id"), {"id": original}
            )
        ).scalar_one()
        expected = [original]
        expected.extend(
            [
                await InstanceRepository().create(
                    session, Actor(tenant, str(user), uuid4()), project, {"name": f"vm-{index}"}
                )
                for index in range(4)
            ]
        )
    headers = authorization(await login(auth_environment))
    found, cursor = [], None
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        response = await client.get("/api/v1/instances", headers=headers, params=params)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        page = response.json()
        assert 1 <= len(page["items"]) <= 2
        for item in page["items"]:
            detail = await client.get(f"/api/v1/instances/{item['id']}", headers=headers)
            assert item == detail.json()
            found.append(item["id"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert cursor == page["items"][-1]["id"]
        assert len(found) <= len(expected)
    assert found == sorted(str(instance) for instance in expected)


async def test_instance_list_hides_unjoined_projects_and_filters_lifecycle(auth_environment):
    client, _, db, tenant, user, _, original, _ = auth_environment
    hidden_project = uuid4()
    async with db.transaction(tenant) as session:
        project = (
            await session.execute(
                text("SELECT project_id FROM t_instance WHERE id=:id"), {"id": original}
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:p,:t,'hidden')"),
            {"p": hidden_project, "t": tenant},
        )
        actor = Actor(tenant, str(user), uuid4())
        await InstanceRepository().create(session, actor, hidden_project, {"name": "secret"})
        deleted = await InstanceRepository().create(
            session, actor, project, {}, lifecycle="DELETED"
        )
    headers = authorization(await login(auth_environment))
    listed = await client.get("/api/v1/instances", headers=headers)
    assert [item["id"] for item in listed.json()["items"]] == [str(original)]
    listed = await client.get(
        "/api/v1/instances",
        headers=headers,
        params={"lifecycle": "DELETED", "project_id": str(project)},
    )
    assert [item["id"] for item in listed.json()["items"]] == [str(deleted)]
    for project_id in (hidden_project, uuid4()):
        response = await client.get(
            "/api/v1/instances", headers=headers, params={"project_id": str(project_id)}
        )
        assert response.status_code == 200
        assert response.json() == {"items": [], "next_cursor": None}


async def test_instance_list_rechecks_membership_between_pages(auth_environment):
    client, _, db, tenant, user, _, instance, _ = auth_environment
    headers = authorization(await login(auth_environment))
    assert (await client.get("/api/v1/instances", headers=headers)).json()["items"]
    async with db.transaction(tenant) as session:
        await session.execute(
            text("DELETE FROM t_project_membership WHERE user_id=:u"), {"u": user}
        )
    response = await client.get(
        "/api/v1/instances", headers=headers, params={"cursor": str(instance)}
    )
    assert response.json() == {"items": [], "next_cursor": None}
    assert (await client.get("/api/v1/instances", headers=headers)).json()["items"] == []


async def test_instance_list_isolates_authenticated_tenants(auth_environment):
    client, service, db, _, _, _, _, _ = auth_environment
    tenant, user = uuid4(), uuid4()
    password = secrets.token_urlsafe(24)
    encoded = await asyncio.to_thread(password_hash, password)
    async with db.transaction(tenant) as session:
        await session.execute(
            text("INSERT INTO t_tenant(id,name) VALUES (:t,:n)"), {"t": tenant, "n": str(tenant)}
        )
        await session.execute(
            text(
                "INSERT INTO t_user_account(id,tenant_id,username,password_hash) "
                "VALUES (:u,:t,'list-other',:h)"
            ),
            {"u": user, "t": tenant, "h": encoded},
        )
    tokens = await service.login(tenant, "list-other", password, uuid4())
    response = await client.get("/api/v1/instances", headers=authorization(tokens))
    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}


async def test_instance_list_requires_live_session(auth_environment):
    client, *_ = auth_environment
    assert (await client.get("/api/v1/instances")).status_code == 401
    tokens = await login(auth_environment)
    headers = authorization(tokens)
    await client.post("/api/v1/auth/logout", headers=headers)
    assert (await client.get("/api/v1/instances", headers=headers)).status_code == 401


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"limit": "bad"},
        {"cursor": "bad"},
        {"project_id": "bad"},
        {"lifecycle": "INVALID"},
    ],
)
async def test_instance_list_validates_query(auth_environment, params):
    client, *_ = auth_environment
    headers = authorization(await login(auth_environment))
    response = await client.get("/api/v1/instances", headers=headers, params=params)
    assert response.status_code == 422


async def test_operation_history_paginates_terminal_operations_and_matches_detail(auth_environment):
    client, _, db, tenant, user, _, instance, initial = auth_environment
    registry = OperationRegistry(
        (OperationContract("TEST", 1, "test.probe", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),)
    )
    operations = OperationRepository(registry)
    actor = Actor(tenant, str(user), uuid4())
    expected = [str(initial)]
    async with db.transaction(tenant) as session:
        await operations.cancel(session, actor, initial)
        for _ in range(4):
            accepted = await operations.submit(session, actor, uuid4().hex, "TEST", (instance,), {})
            expected.append(accepted["operation_id"])
            await operations.cancel(session, actor, accepted["operation_id"])
        await session.execute(
            text("UPDATE t_instance SET lifecycle='DELETED' WHERE id=:i"), {"i": instance}
        )
    headers = authorization(await login(auth_environment))
    found, cursor = [], None
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        response = await client.get(
            f"/api/v1/instances/{instance}/operations", headers=headers, params=params
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        page = response.json()
        for item in page["items"]:
            detail = await client.get(f"/api/v1/operations/{item['id']}", headers=headers)
            assert item == detail.json()
            assert item["state"] == "REVOKED"
            found.append(item["id"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert cursor == page["items"][-1]["id"]
        assert len(found) <= len(expected)
    assert found == sorted(expected)


async def test_operation_history_hides_multi_project_tasks_without_all_memberships(
    auth_environment,
):
    client, _, db, tenant, user, _, instance, initial = auth_environment
    operations = OperationRepository(
        OperationRegistry(
            (OperationContract("TEST", 1, "test.probe", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),)
        )
    )
    actor = Actor(tenant, str(user), uuid4())
    project = uuid4()
    async with db.transaction(tenant) as session:
        await operations.cancel(session, actor, initial)
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:p,:t,'unjoined')"),
            {"p": project, "t": tenant},
        )
        hidden = await InstanceRepository().create(session, actor, project, {})
        accepted = await operations.submit(
            session, actor, uuid4().hex, "TEST", (instance, hidden), {}
        )
        await operations.cancel(session, actor, accepted["operation_id"])
    headers = authorization(await login(auth_environment))
    response = await client.get(
        f"/api/v1/instances/{instance}/operations", headers=headers, params={"limit": 1}
    )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [str(initial)]
    assert response.json()["next_cursor"] is None
    assert (
        await client.get(f"/api/v1/operations/{accepted['operation_id']}", headers=headers)
    ).status_code == 404
    async with db.transaction(tenant) as session:
        await session.execute(
            text(
                "INSERT INTO t_project_membership(tenant_id,user_id,project_id,role) VALUES (:t,:u,:p,'VIEWER')"
            ),
            {"t": tenant, "u": user, "p": project},
        )
    response = await client.get(f"/api/v1/instances/{instance}/operations", headers=headers)
    assert {item["id"] for item in response.json()["items"]} == {
        str(initial),
        accepted["operation_id"],
    }


async def test_operation_history_requires_current_membership_and_session(auth_environment):
    client, _, db, tenant, user, _, instance, _ = auth_environment
    path = f"/api/v1/instances/{instance}/operations"
    assert (await client.get(path)).status_code == 401
    headers = authorization(await login(auth_environment))
    assert (await client.get(path, headers=headers)).status_code == 200
    assert (
        await client.get(f"/api/v1/instances/{uuid4()}/operations", headers=headers)
    ).status_code == 404
    async with db.transaction(tenant) as session:
        await session.execute(
            text("DELETE FROM t_project_membership WHERE user_id=:u"), {"u": user}
        )
    assert (await client.get(path, headers=headers)).status_code == 404
    await client.post("/api/v1/auth/logout", headers=headers)
    assert (await client.get(path, headers=headers)).status_code == 401


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"cursor": "invalid"}])
async def test_operation_history_validates_pagination(auth_environment, params):
    client, _, _, _, _, _, instance, _ = auth_environment
    headers = authorization(await login(auth_environment))
    response = await client.get(
        f"/api/v1/instances/{instance}/operations", headers=headers, params=params
    )
    assert response.status_code == 422


async def test_project_discovery_is_membership_scoped(auth_environment):
    client, _, db, tenant, user, _, _, _ = auth_environment
    headers = authorization(await login(auth_environment))
    async with db.transaction(tenant) as session:
        await session.execute(
            text("INSERT INTO t_project(id,tenant_id,name) VALUES (:p,:t,'hidden-discovery')"),
            {"p": uuid4(), "t": tenant},
        )
    response = await client.get("/api/v1/projects", headers=headers)
    assert response.status_code == 200, response.text
    assert [(item["name"], item["role"]) for item in response.json()] == [("first", "VIEWER")]
    async with db.transaction(tenant) as session:
        await session.execute(
            text("DELETE FROM t_project_membership WHERE user_id=:u"), {"u": user}
        )
    assert (await client.get("/api/v1/projects", headers=headers)).json() == []
    assert (await client.get("/api/v1/projects")).status_code == 401


async def test_site_discovery_requires_session(auth_environment):
    client, *_ = auth_environment
    assert (await client.get("/api/v1/sites")).status_code == 401
    headers = authorization(await login(auth_environment))
    response = await client.get("/api/v1/sites", headers=headers)
    assert response.status_code == 200, response.text
    for item in response.json():
        assert set(item) == {"id", "code", "region_id", "region_code", "region_name"}
    await client.post("/api/v1/auth/logout", headers=headers)
    assert (await client.get("/api/v1/sites", headers=headers)).status_code == 401
