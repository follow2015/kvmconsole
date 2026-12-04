"""Image replicas: one-click sync to Agents, shared cluster pools, verification and removal."""

# ruff: noqa: F811  (pytest fixtures are imported and requested by name)
import asyncio
import hashlib
import http.server
import threading
import time
from functools import partial
from uuid import uuid4

import httpx
import psycopg
import pytest

from app.agent.directory import NodeDirectory
from app.core.errors import BizError
from app.main import app
from app.persistence.image_replicas import pool_key
from app.persistence.models import Node
from app.security import blob_tokens
from app.worker.image_sync import ImageSyncWorker
from tests.test_images import QCOW2, admin_world, args, chunks, upload
from tests.test_instance_lifecycle import seed  # noqa: F401
from tests.test_worker_e2e import raw_url, world  # noqa: F401

KEY = b"k" * 32


class BlobHandler(http.server.BaseHTTPRequestHandler):

    root = None
    tamper = False

    def do_GET(self):
        image_id = self.path.split("/")[4]
        data = (self.root / f"{image_id}.qcow2").read_bytes()
        if self.tamper:
            data = data[:-1] + b"X"
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


@pytest.fixture
def control_http(tmp_path):
    handler = type("Handler", (BlobHandler,), {"root": tmp_path / "store", "tamper": False})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield handler, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def sync_worker(w, base, **kw):
    return ImageSyncWorker(
        w.system,
        NodeDirectory(w.system),
        w.client,
        blob_key=KEY,
        public_base_url=base,
        poll_seconds=0.05,
        wait_seconds=1,
        **kw,
    )


def rows(sql, *params):
    with psycopg.connect(raw_url()) as conn:
        return conn.execute(sql, params).fetchall()


def replica(image_id):
    return rows(
        "SELECT pool_key, action, state, present, attempts, error, sha256_seen "
        "FROM t_image_replica WHERE image_id=%s ORDER BY pool_key",
        image_id,
    )


async def ready_image(w, tmp_path):
    await admin_world(w, tmp_path)
    image, done = await upload(w)
    return done


async def test_sync_all_nodes_places_a_verified_copy(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    queued = await world.images.sync(*args(world), image["id"], None, True)
    assert [r["state"] for r in queued] == ["PENDING"]
    assert queued[0]["pool_key"] == f"node:{world.node_id}"
    assert await sync_worker(world, control_http[1]).run_once() is True
    [(key, action, state, present, attempts, error, seen)] = replica(image["id"])
    assert (action, state, present, attempts, error) == ("SYNC", "PRESENT", True, 0, None)
    assert seen == hashlib.sha256(QCOW2).hexdigest()
    assert world.hypervisor.images["debian-12"] == QCOW2
    assert await sync_worker(world, control_http[1]).run_once() is False


async def test_agent_gets_a_content_bound_download_url(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    worker = sync_worker(world, control_http[1])
    claimed = await worker._claim()
    payload = worker._payload("SYNC", claimed[1])
    url = __import__("json").loads(payload)["image"]["url"]
    token = url.split("token=")[1]
    assert url.startswith(f"{control_http[1]}/internal/v1/images/{image['id']}/blob")
    assert blob_tokens.verify(KEY, image["id"], token) == image["sha256"]


async def test_nodes_sharing_a_pool_fetch_once_and_fall_back_between_nodes(
    world, tmp_path, control_http
):
    image = await ready_image(world, tmp_path)
    with psycopg.connect(raw_url()) as conn:
        site, status = conn.execute(
            "SELECT site_id, status FROM t_node WHERE id=%s", (world.node_id,)
        ).fetchone()
        lower = "00000000-0000-0000-0000-000000000001"
        conn.execute(
            "INSERT INTO t_node(id, site_id, agent_endpoint, status) VALUES (%s,%s,%s,'ONLINE')",
            (lower, site, "https://unreachable.invalid:9443"),
        )
        conn.commit()
    nodes = [world.node_id, lower]
    assigned = await world.images.assign_pool(*args(world), "cluster-a", nodes)
    assert {n["pool_key"] for n in assigned if str(n["id"]) in {str(x) for x in nodes}} == {
        "cluster-a"
    }
    queued = await world.images.sync(*args(world), image["id"], None, True)
    shared = [r for r in queued if r["pool_key"] == "cluster-a"]
    assert len(shared) == 1
    assert {str(n) for n in shared[0]["node_ids"]} == {str(x) for x in nodes}
    await sync_worker(world, control_http[1]).run_once()
    [row] = [r for r in replica(image["id"]) if r[0] == "cluster-a"]
    assert row[2] == "PRESENT"
    assert "debian-12" in world.hypervisor.images
    with psycopg.connect(raw_url()) as conn:
        conn.execute("DELETE FROM t_image_replica WHERE image_id=%s", (image["id"],))
        conn.execute("UPDATE t_node SET image_pool=NULL WHERE id=%s", (world.node_id,))
        conn.execute("DELETE FROM t_node WHERE id=%s", (lower,))
        conn.commit()


async def test_a_tampered_download_is_rejected_by_the_agent(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    control_http[0].tamper = True
    await world.images.sync(*args(world), image["id"], [world.node_id], False)
    await sync_worker(world, control_http[1]).run_once()
    [(_, _, state, present, _, error, _)] = replica(image["id"])
    assert (state, present) == ("FAILED", False)
    assert "sha256 mismatch" in error
    assert "debian-12" not in world.hypervisor.images


async def test_verify_flags_a_modified_pool_copy_and_resync_repairs_it(
    world, tmp_path, control_http
):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    worker = sync_worker(world, control_http[1])
    await worker.run_once()
    world.hypervisor.images["debian-12"] = QCOW2[:-1] + b"X"
    await world.images.act_on_replicas(*args(world), image["id"], None, True, "VERIFY")
    await worker.run_once()
    [(_, action, state, present, _, error, seen)] = replica(image["id"])
    assert (action, state, present) == ("VERIFY", "CORRUPT", False)
    assert seen != hashlib.sha256(QCOW2).hexdigest()
    assert error
    await world.images.sync(*args(world), image["id"], None, True)
    await worker.run_once()
    [(_, action, state, present, *_)] = replica(image["id"])
    assert (action, state, present) == ("SYNC", "PRESENT", True)
    assert world.hypervisor.images["debian-12"] == QCOW2


async def test_verify_only_touches_replicas_that_hold_content(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    await world.images.act_on_replicas(*args(world), image["id"], None, True, "VERIFY")
    [(_, action, state, present, *_)] = replica(image["id"])
    assert (action, state, present) == ("SYNC", "PENDING", False)


async def test_remove_clears_the_pool_then_the_image_can_be_deleted(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    worker = sync_worker(world, control_http[1])
    await worker.run_once()
    with pytest.raises(BizError) as held:
        await world.images.delete(*args(world), image["id"])
    assert held.value.code == 3002
    await world.images.act_on_replicas(*args(world), image["id"], None, True, "REMOVE")
    await worker.run_once()
    assert replica(image["id"]) == []
    assert "debian-12" not in world.hypervisor.images
    await world.images.delete(*args(world), image["id"])


async def test_offline_pool_backs_off_instead_of_failing(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_node SET status='OFFLINE' WHERE id=%s", (world.node_id,))
        conn.commit()
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_node SET status='OFFLINE' WHERE id=%s", (world.node_id,))
        conn.commit()
    await world.images.sync(*args(world), image["id"], [world.node_id], False)
    worker = sync_worker(world, control_http[1])
    assert await worker.run_once() is True
    [(_, _, state, present, attempts, error, _)] = replica(image["id"])
    assert (state, present, attempts) == ("PENDING", False, 1)
    assert "no online node" in error
    assert await worker.run_once() is False
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_node SET status='ONLINE' WHERE id=%s", (world.node_id,))
        conn.execute("UPDATE t_image_replica SET next_attempt_at=now()")
        conn.commit()
    assert await worker.run_once() is True
    assert replica(image["id"])[0][2] == "PRESENT"


async def test_a_crashed_worker_claim_is_reclaimed_with_the_same_operation(
    world, tmp_path, control_http
):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    worker = sync_worker(world, control_http[1])
    first = (await worker._claim())[0]
    assert await worker._claim() is None
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_image_replica SET lease_expires_at = now() - interval '1 second'")
        conn.commit()
    second = (await worker._claim())[0]
    assert second.op_id == first.op_id


async def test_sync_preconditions_and_permissions(world, tmp_path, control_http):
    await admin_world(world, tmp_path)
    pending = await world.images.create(*args(world), "not-ready", "")
    with pytest.raises(BizError) as early:
        await world.images.sync(*args(world), pending["id"], None, True)
    assert early.value.code == 3002
    _, done = await upload(world, "ok-image")
    with pytest.raises(BizError) as unknown:
        await world.images.sync(*args(world), done["id"], [uuid4()], False)
    assert unknown.value.code == 3016
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_user_account SET platform_admin=false WHERE id=%s", (world.user.subject,)
        )
        conn.commit()
    with pytest.raises(BizError) as denied:
        await world.images.sync(*args(world), done["id"], None, True)
    assert denied.value.code == 1003
    assert (await world.images.replica_list(*args(world), done["id"])) == []


def test_sync_request_needs_exactly_one_target():
    from app.schemas.images import SyncRequest

    with pytest.raises(ValueError, match="either all_nodes"):
        SyncRequest()
    with pytest.raises(ValueError, match="either all_nodes"):
        SyncRequest(all_nodes=True, node_ids=[uuid4()])
    assert SyncRequest(all_nodes=True).all_nodes


async def test_blob_endpoint_serves_ranges_only_for_valid_tokens(world, tmp_path):
    image = await ready_image(world, tmp_path)
    world.images.blob_key = KEY
    app.state.image_service = world.images
    token = blob_tokens.sign(KEY, image["id"], image["sha256"], 60)
    base = f"/internal/v1/images/{image['id']}/blob"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        full = await client.get(base, params={"token": token})
        assert full.status_code == 200, full.text
        assert full.content == QCOW2
        assert full.headers["x-content-sha256"] == image["sha256"]
        part = await client.get(base, params={"token": token}, headers={"Range": "bytes=10-19"})
        assert part.status_code == 206
        assert part.content == QCOW2[10:20]
        expired = blob_tokens.sign(KEY, image["id"], image["sha256"], -1)
        wrong_key = blob_tokens.sign(b"x" * 32, image["id"], image["sha256"], 60)
        other_image = blob_tokens.sign(KEY, uuid4(), image["sha256"], 60)
        other_hash = blob_tokens.sign(KEY, image["id"], "0" * 64, 60)
        for bad in (expired, wrong_key, other_image, "garbage", other_hash):
            denied = await client.get(base, params={"token": bad})
            assert denied.status_code == 403, bad
        assert (await client.get(base)).status_code == 422
    del app.state.image_service


def test_token_helpers_reject_tampering():
    image_id, digest = uuid4(), "a" * 64
    token = blob_tokens.sign(KEY, image_id, digest, 60, now=1000)
    assert blob_tokens.verify(KEY, image_id, token, now=1001) == digest
    assert blob_tokens.verify(KEY, image_id, token, now=1061) is None
    expires, sha, mac = token.split(".")
    assert blob_tokens.verify(KEY, image_id, f"{int(expires) + 999}.{sha}.{mac}", now=1001) is None
    assert blob_tokens.verify(KEY, image_id, f"{expires}.{'b' * 64}.{mac}", now=1001) is None


def test_pool_key_defaults_to_the_node():
    node = Node(id=uuid4(), image_pool=None)
    assert pool_key(node) == f"node:{node.id}"
    node.image_pool = "shared"
    assert pool_key(node) == "shared"


_ = (asyncio, time, partial, chunks)


async def test_request_during_running_replica_is_conflict(world, tmp_path, control_http):
    image = await ready_image(world, tmp_path)
    await world.images.sync(*args(world), image["id"], None, True)
    worker = sync_worker(world, control_http[1])
    assert await worker._claim() is not None
    [(_, _, state, *_)] = replica(image["id"])
    assert state == "RUNNING"
    with pytest.raises(BizError) as sync_busy:
        await world.images.sync(*args(world), image["id"], None, True)
    assert sync_busy.value.http_status == 409
    await world.images.act_on_replicas(*args(world), image["id"], None, True, "VERIFY")
    [(_, action, state, present, *_)] = replica(image["id"])
    assert (action, state, present) == ("SYNC", "RUNNING", False)
