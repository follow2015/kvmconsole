"""Image catalogue: admin-only writes, hash-verified intake, aria2 fetch plumbing, relocation."""

import asyncio
import hashlib
import http.server
import os
import stat
import sys
import threading
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from app.core.errors import BizError
from app.images.store import ImageStore
from app.services.images import ImageService
from app.worker.image_fetch import ImageFetchWorker
from tests.test_instance_lifecycle import seed
from tests.test_worker_e2e import raw_url, world  # noqa: F401

QCOW2 = b"QFI\xfb" + b"\x00\x00\x00\x03" + os.urandom(4096)

FAKE_ARIA2 = """#!{python}
import hashlib, sys, urllib.request
args = sys.argv[1:]
opts = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
url = args[args.index("--") + 1]
target = opts["dir"] + "/" + opts["out"]
data = urllib.request.urlopen(url).read()
open(target, "wb").write(data)
want = opts.get("checksum")
if want and hashlib.sha256(data).hexdigest() != want.split("=", 1)[1]:
    sys.exit(32)
"""


@pytest.fixture
def source(tmp_path):
    served = tmp_path / "served"
    served.mkdir()
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(http.server.SimpleHTTPRequestHandler, directory=str(served))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield served, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def aria2(tmp_path):
    script = tmp_path / "aria2c"
    script.write_text(FAKE_ARIA2.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


async def admin_world(w, tmp_path, *, admin=True, max_bytes=1 << 20):
    await seed(w)
    if admin:
        with psycopg.connect(raw_url()) as conn:
            conn.execute(
                "UPDATE t_user_account SET platform_admin=true WHERE id=%s", (w.user.subject,)
            )
            conn.commit()
    store = tmp_path / "store"
    w.images = ImageService(w.tenants, default_store_dir=str(store), max_bytes=max_bytes)
    w.store = store
    with psycopg.connect(raw_url()) as conn:
        conn.execute("DELETE FROM t_image_replica")
        conn.execute("DELETE FROM t_image_use")
        conn.execute("UPDATE t_node SET status='QUARANTINED' WHERE id<>%s", (w.node_id,))
        conn.execute("DELETE FROM t_image")
        conn.execute("DELETE FROM t_system_setting")
        conn.commit()


async def chunks(data: bytes, size=1000):
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


def args(w):
    return w.user, w.session_id


async def upload(w, name="debian-12", data=QCOW2, expected=None):
    image = await w.images.create(*args(w), name, "")
    return image, await w.images.upload(*args(w), image["id"], chunks(data), expected)


async def test_upload_publishes_hashed_image(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, done = await upload(world)
    assert image["status"] == "UPLOADING"
    assert done["status"] == "READY"
    assert done["sha256"] == hashlib.sha256(QCOW2).hexdigest()
    assert done["size_bytes"] == len(QCOW2)
    assert (world.store / f"{image['id']}.qcow2").read_bytes() == QCOW2
    assert list((world.store / ".incoming").iterdir()) == []


async def test_declared_hash_mismatch_is_rejected_and_retryable(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image = await world.images.create(*args(world), "bad-hash", "")
    with pytest.raises(BizError) as caught:
        await world.images.upload(*args(world), image["id"], chunks(QCOW2), "0" * 64)
    assert caught.value.code == 3020
    assert not (world.store / f"{image['id']}.qcow2").exists()
    assert list((world.store / ".incoming").iterdir()) == []
    good = await world.images.upload(
        *args(world), image["id"], chunks(QCOW2), hashlib.sha256(QCOW2).hexdigest()
    )
    assert good["status"] == "READY"
    assert good["hash_source"] == "EXPECTED"


async def test_non_qcow2_and_oversize_are_refused(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path, max_bytes=8192)
    image = await world.images.create(*args(world), "junk", "")
    with pytest.raises(BizError) as junk:
        await world.images.upload(*args(world), image["id"], chunks(b"MZ" + bytes(100)), None)
    assert junk.value.code == 3019
    assert junk.value.http_status == 422
    with pytest.raises(BizError) as big:
        await world.images.upload(*args(world), image["id"], chunks(QCOW2 + bytes(9000)), None)
    assert big.value.http_status == 413
    assert list((world.store / ".incoming").iterdir()) == []


async def test_only_platform_admins_write_everyone_reads(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path, admin=False)
    with pytest.raises(BizError) as denied:
        await world.images.create(*args(world), "nope", "")
    assert denied.value.code == 1003
    with pytest.raises(BizError) as settings:
        await world.images.settings(*args(world))
    assert settings.value.code == 1003
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_user_account SET platform_admin=true WHERE id=%s", (world.user.subject,)
        )
        conn.commit()
    _, done = await upload(world)
    with psycopg.connect(raw_url()) as conn:
        conn.execute(
            "UPDATE t_user_account SET platform_admin=false WHERE id=%s", (world.user.subject,)
        )
        conn.commit()
    assert [i["name"] for i in await world.images.list(*args(world))] == ["debian-12"]
    assert (await world.images.get(*args(world), done["id"]))["status"] == "READY"
    with pytest.raises(BizError) as delete:
        await world.images.delete(*args(world), done["id"])
    assert delete.value.code == 1003


async def test_duplicate_name_conflicts(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    await world.images.create(*args(world), "dup", "")
    with pytest.raises(BizError) as caught:
        await world.images.create(*args(world), "dup", "")
    assert caught.value.code == 3018


async def test_verify_detects_tampering(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, _ = await upload(world)
    path = world.store / f"{image['id']}.qcow2"
    assert (await world.images.verify(*args(world), image["id"]))["status"] == "READY"
    path.write_bytes(QCOW2[:-1] + b"X")
    tampered = await world.images.verify(*args(world), image["id"])
    assert tampered["status"] == "CORRUPT"
    assert tampered["error"]
    path.write_bytes(QCOW2)
    assert (await world.images.verify(*args(world), image["id"]))["status"] == "READY"
    path.unlink()
    assert (await world.images.verify(*args(world), image["id"]))["status"] == "CORRUPT"


async def test_delete_removes_row_and_file(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, _ = await upload(world)
    await world.images.delete(*args(world), image["id"])
    assert not (world.store / f"{image['id']}.qcow2").exists()
    with pytest.raises(BizError) as caught:
        await world.images.get(*args(world), image["id"])
    assert caught.value.code == 3015


def fetcher(w, aria2, **kw):
    return ImageFetchWorker(
        w.system,
        default_store_dir=str(w.store),
        aria2c=aria2,
        tick_seconds=0.2,
        poll_seconds=0.05,
        **kw,
    )


async def test_fetch_requires_an_allow_listed_host(world, tmp_path, source):  # noqa: F811
    await admin_world(world, tmp_path)
    _, url = source
    with pytest.raises(BizError) as closed:
        await world.images.fetch(*args(world), "remote", "", f"{url}/a.qcow2", None)
    assert closed.value.code == 3019
    await world.images.set_sources(*args(world), ["Mirror.Example", "127.0.0.1"])
    for bad in (
        "file:///etc/passwd",
        "ftp://127.0.0.1/a",
        "http://user:pw@127.0.0.1/a",
        "http://evil.example/a",
    ):
        with pytest.raises(BizError) as caught:
            await world.images.fetch(*args(world), f"n{uuid4().hex[:6]}", "", bad, None)
        assert caught.value.code == 3019
    accepted = await world.images.fetch(*args(world), "remote", "", f"{url}/a.qcow2", None)
    assert accepted["status"] == "FETCHING"


async def test_fetch_downloads_verifies_and_publishes(world, tmp_path, source, aria2):  # noqa: F811
    await admin_world(world, tmp_path)
    served, url = source
    (served / "good.qcow2").write_bytes(QCOW2)
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    digest = hashlib.sha256(QCOW2).hexdigest()
    image = await world.images.fetch(*args(world), "fetched", "", f"{url}/good.qcow2", digest)
    assert await fetcher(world, aria2).run_once() is True
    done = await world.images.get(*args(world), image["id"])
    assert done["status"] == "READY"
    assert done["sha256"] == digest
    assert done["hash_source"] == "EXPECTED"
    assert (world.store / f"{image['id']}.qcow2").read_bytes() == QCOW2
    assert list((world.store / ".incoming").iterdir()) == []
    assert await fetcher(world, aria2).run_once() is False


async def test_fetch_without_declared_hash_records_computed(world, tmp_path, source, aria2):  # noqa: F811
    await admin_world(world, tmp_path)
    served, url = source
    (served / "x.qcow2").write_bytes(QCOW2)
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    image = await world.images.fetch(*args(world), "tofu", "", f"{url}/x.qcow2", None)
    await fetcher(world, aria2).run_once()
    done = await world.images.get(*args(world), image["id"])
    assert done["hash_source"] == "COMPUTED"
    assert done["sha256"] == hashlib.sha256(QCOW2).hexdigest()


async def test_fetch_rejects_tampered_and_non_qcow2_downloads(world, tmp_path, source, aria2):  # noqa: F811
    await admin_world(world, tmp_path)
    served, url = source
    (served / "swapped.qcow2").write_bytes(QCOW2 + b"!")
    (served / "junk.qcow2").write_bytes(b"MZ" + bytes(5000))
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    wrong = await world.images.fetch(
        *args(world), "swapped", "", f"{url}/swapped.qcow2", hashlib.sha256(QCOW2).hexdigest()
    )
    junk = await world.images.fetch(*args(world), "junk", "", f"{url}/junk.qcow2", None)
    worker = fetcher(world, aria2)
    await worker.run_once()
    await worker.run_once()
    for image in (wrong, junk):
        failed = await world.images.get(*args(world), image["id"])
        assert failed["status"] == "FAILED"
        assert failed["error"]
        assert not (world.store / f"{image['id']}.qcow2").exists()
    assert list((world.store / ".incoming").iterdir()) == []
    (served / "swapped.qcow2").write_bytes(QCOW2)
    retried = await world.images.retry(*args(world), wrong["id"])
    assert retried["status"] == "FETCHING"
    await worker.run_once()
    assert (await world.images.get(*args(world), wrong["id"]))["status"] == "READY"


async def test_missing_downloader_fails_the_job_cleanly(world, tmp_path, source):  # noqa: F811
    await admin_world(world, tmp_path)
    served, url = source
    (served / "a.qcow2").write_bytes(QCOW2)
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    image = await world.images.fetch(*args(world), "nobin", "", f"{url}/a.qcow2", None)
    await fetcher(world, str(tmp_path / "does-not-exist")).run_once()
    failed = await world.images.get(*args(world), image["id"])
    assert failed["status"] == "FAILED"
    assert "downloader" in failed["error"]


async def test_a_claimed_fetch_is_not_taken_twice_until_its_lease_expires(world, tmp_path, source):  # noqa: F811
    await admin_world(world, tmp_path)
    _, url = source
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    await world.images.fetch(*args(world), "leased", "", f"{url}/a.qcow2", None)
    first = fetcher(world, "unused")
    claimed = await first._claim()
    assert claimed is not None
    assert await first._claim() is None
    with psycopg.connect(raw_url()) as conn:
        conn.execute("UPDATE t_image SET lease_expires_at = now() - interval '1 second'")
        conn.commit()
    assert (await first._claim()) is not None


async def test_relocation_copies_and_reverifies(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, done = await upload(world)
    target = tmp_path / "new-store"
    moved = await world.images.relocate(*args(world), str(target), True)
    assert moved["store_dir"] == str(target)
    assert (target / f"{image['id']}.qcow2").read_bytes() == QCOW2
    assert (await world.images.verify(*args(world), image["id"]))["status"] == "READY"
    again = await world.images.relocate(*args(world), str(target), True)
    assert again["store_dir"] == str(target)


async def test_relocation_aborts_on_a_corrupt_source_and_keeps_the_old_store(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, _ = await upload(world)
    (world.store / f"{image['id']}.qcow2").write_bytes(QCOW2[:-1] + b"X")
    with pytest.raises(BizError) as caught:
        await world.images.relocate(*args(world), str(tmp_path / "other"), True)
    assert caught.value.code == 3021
    assert (await world.images.settings(*args(world)))["store_dir"] == str(world.store)
    assert not (tmp_path / "other" / f"{image['id']}.qcow2").exists()


async def test_relocation_rejects_relative_and_busy_stores(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    with pytest.raises(BizError) as relative:
        await world.images.relocate(*args(world), "relative/dir", True)
    assert relative.value.code == 3021
    _, url = "x", "http://127.0.0.1:1"
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    await world.images.fetch(*args(world), "busy", "", f"{url}/a.qcow2", None)
    with pytest.raises(BizError) as busy:
        await world.images.relocate(*args(world), str(tmp_path / "later"), True)
    assert busy.value.code == 3002


def test_store_root_validation(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(Exception, match="symlink"):
        ImageStore.validate_root(link)
    with pytest.raises(Exception, match="absolute"):
        ImageStore.validate_root("a/b")
    assert ImageStore.validate_root(tmp_path / "ok").is_dir()
    assert Path(tmp_path / "ok" / ".incoming").is_dir()


async def test_fetch_renews_lease_during_hash(world, tmp_path, source, aria2, monkeypatch):  # noqa: F811
    await admin_world(world, tmp_path)
    served, url = source
    (served / "slow.qcow2").write_bytes(QCOW2)
    await world.images.set_sources(*args(world), ["127.0.0.1"])
    digest = hashlib.sha256(QCOW2).hexdigest()
    await world.images.fetch(*args(world), "slow-verify", "", f"{url}/slow.qcow2", digest)

    worker = fetcher(world, aria2, lease_seconds=10)
    phase = {"verifying": False}
    renew_calls: list[bool] = []
    original_renew = worker._renew

    async def tracking_renew(image_id, size):
        renew_calls.append(phase["verifying"])
        return await original_renew(image_id, size)

    worker._renew = tracking_renew

    from app.worker import image_fetch as image_fetch_module

    original_verify = image_fetch_module.verify_download

    async def verify_with_phase(*a, **kw):
        phase["verifying"] = True
        try:
            result = await original_verify(*a, **kw)
            await asyncio.sleep(worker.tick_seconds * 3)
            return result
        finally:
            phase["verifying"] = False

    monkeypatch.setattr(image_fetch_module, "verify_download", verify_with_phase)
    await worker.run_once()
    assert any(renew_calls), "verification must renew the lease so a second worker cannot claim it"


def test_check_redirects_rejects_host_outside_allow_list(source):
    from app.images.fetcher import check_redirects

    served, base = source

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(Exception, match="not an allowed image source"):
            check_redirects(f"http://127.0.0.1:{server.server_address[1]}/x.qcow2", ["127.0.0.1"])
    finally:
        server.shutdown()


def test_check_redirects_follows_allowed_hop(source):
    from app.images.fetcher import check_redirects

    served, base = source
    (served / "final.qcow2").write_bytes(QCOW2)

    served_files = served

    class RelativeRedirect(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(served_files), **kw)

        def do_GET(self):
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/final.qcow2")
                self.end_headers()
                return None
            return super().do_GET()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RelativeRedirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        final = check_redirects(f"http://127.0.0.1:{server.server_address[1]}/start", ["127.0.0.1"])
        assert final.endswith("/final.qcow2")
    finally:
        server.shutdown()


def test_check_redirects_fails_closed_on_non_2xx(source):
    from app.images.fetcher import check_redirects

    class Reject(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(405)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Reject)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(Exception, match="HTTP 405"):
            check_redirects(f"http://127.0.0.1:{server.server_address[1]}/x", ["127.0.0.1"])
    finally:
        server.shutdown()


def test_check_redirects_fails_closed_on_redirect_without_location(source):
    from app.images.fetcher import check_redirects

    class EmptyRedirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), EmptyRedirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(Exception, match="without Location"):
            check_redirects(f"http://127.0.0.1:{server.server_address[1]}/x", ["127.0.0.1"])
    finally:
        server.shutdown()


async def one(data: bytes):
    yield data


async def chunk(w, image_id, offset, data, complete=False, expected=None):
    return await w.images.upload_chunk(*args(w), image_id, offset, one(data), complete, expected)


async def test_chunked_upload_resumes_and_publishes_verified_image(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image = await world.images.create(*args(world), "chunked", "")
    parts = [QCOW2[:1500], QCOW2[1500:3000], QCOW2[3000:]]
    first = await chunk(world, image["id"], 0, parts[0])
    assert (first["offset"], first["complete"], first["image"]["status"]) == (
        1500,
        False,
        "UPLOADING",
    )
    assert await world.images.upload_offset(*args(world), image["id"]) == 1500
    with pytest.raises(BizError) as caught:
        await chunk(world, image["id"], 0, parts[0])
    assert caught.value.http_status == 409
    assert "1500" in caught.value.message
    await chunk(world, image["id"], 1500, parts[1])
    done = await chunk(world, image["id"], 3000, parts[2], True, hashlib.sha256(QCOW2).hexdigest())
    assert done["complete"] is True
    assert done["image"]["status"] == "READY"
    assert done["image"]["sha256"] == hashlib.sha256(QCOW2).hexdigest()
    assert done["image"]["hash_source"] == "EXPECTED"
    assert (world.store / f"{image['id']}.qcow2").read_bytes() == QCOW2
    assert list((world.store / ".incoming").iterdir()) == []


async def test_chunked_upload_rejects_bad_content_and_resets(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image = await world.images.create(*args(world), "chunk-bad", "")
    await chunk(world, image["id"], 0, QCOW2[:100])
    with pytest.raises(BizError) as caught:
        await chunk(world, image["id"], 100, QCOW2[100:], True, "0" * 64)
    assert caught.value.http_status == 422
    assert await world.images.upload_offset(*args(world), image["id"]) == 0
    assert not (world.store / f"{image['id']}.qcow2").exists()
    plain = await world.images.create(*args(world), "chunk-plain", "")
    with pytest.raises(BizError) as caught:
        await chunk(world, plain["id"], 0, b"not a qcow2 file", True)
    assert caught.value.http_status == 422
    assert await world.images.upload_offset(*args(world), plain["id"]) == 0


async def test_chunked_upload_enforces_the_size_limit_per_upload(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path, max_bytes=2000)
    image = await world.images.create(*args(world), "chunk-big", "")
    await chunk(world, image["id"], 0, QCOW2[:1500])
    with pytest.raises(BizError) as caught:
        await chunk(world, image["id"], 1500, QCOW2[1500:2500])
    assert caught.value.http_status == 413
    assert await world.images.upload_offset(*args(world), image["id"]) == 1500


async def test_chunked_upload_needs_a_platform_admin_and_an_open_image(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path, admin=False)
    with pytest.raises(BizError) as caught:
        await world.images.upload_offset(*args(world), uuid4())
    assert caught.value.http_status in {403, 404}


async def test_image_view_reports_use_count(world, tmp_path):  # noqa: F811
    await admin_world(world, tmp_path)
    image, done = await upload(world)
    assert done["use_count"] == 0
    with psycopg.connect(raw_url()) as conn:
        conn.execute("INSERT INTO t_image_use(image_name, use_count) VALUES ('debian-12', 3)")
        conn.commit()
    assert (await world.images.get(*args(world), image["id"]))["use_count"] == 3
    listed = await world.images.list(*args(world))
    assert [row["use_count"] for row in listed if row["name"] == "debian-12"] == [3]
    with psycopg.connect(raw_url()) as conn:
        conn.execute("DELETE FROM t_image_use")
        conn.commit()
