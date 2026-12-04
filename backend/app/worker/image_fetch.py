"""Claim FETCHING images and download them with aria2c, then verify and publish atomically."""

import asyncio
import contextlib
from pathlib import Path
from uuid import UUID, uuid4

from app.images.fetcher import FetchError, check_redirects, check_source, run_aria2, verify_download
from app.images.store import ImageStore, InvalidImage, StoreError, check_qcow2
from app.logging import get_logger
from app.persistence.database import SystemDatabase
from app.persistence.images import SOURCES_KEY, STORE_KEY, ImageRepository

logger = get_logger(__name__)
ACTOR = "image-fetch"


def _part_size(part: Path, fallback: int) -> int:
    try:
        return part.stat().st_size
    except OSError:
        return fallback


class ImageFetchWorker:
    def __init__(
        self,
        system: SystemDatabase,
        *,
        default_store_dir: str,
        aria2c: str = "aria2c",
        max_bytes: int = 200 * 1024**3,
        lease_seconds: int = 120,
        timeout_seconds: float = 6 * 3600,
        tick_seconds: float = 5.0,
        poll_seconds: float = 2.0,
    ):
        if not 10 <= lease_seconds <= 3600 or not 0.05 <= poll_seconds <= 60:
            raise ValueError("bounded lease and polling interval required")
        self.system = system
        self.repo = ImageRepository()
        self.default_store_dir = default_store_dir
        self.aria2c = aria2c
        self.max_bytes = max_bytes
        self.lease_seconds = lease_seconds
        self.timeout_seconds = timeout_seconds
        self.tick_seconds = tick_seconds
        self.poll_seconds = poll_seconds

    async def _claim(self):
        async with self.system.transaction(ACTOR, uuid4()) as session:
            image = await self.repo.claim_fetch(session, self.lease_seconds)
            if image is None:
                return None
            store = await self.repo.setting(session, STORE_KEY) or {}
            sources = await self.repo.setting(session, SOURCES_KEY) or {}
            return (
                image.id,
                image.source_url,
                image.sha256,
                store.get("path", self.default_store_dir),
                list(sources.get("hosts", [])),
            )

    async def _renew(self, image_id: UUID, size: int) -> bool:
        async with self.system.transaction(ACTOR, uuid4()) as session:
            return await self.repo.renew_fetch(session, image_id, size, self.lease_seconds)

    async def _settle(self, image_id: UUID, outcome) -> None:
        async with self.system.transaction(ACTOR, uuid4()) as session:
            image = await self.repo.get(session, image_id, lock=True)
            if image is None or image.status != "FETCHING":
                return
            await outcome(session, image)

    async def run_once(self) -> bool:
        claimed = await self._claim()
        if claimed is None:
            return False
        image_id, url, expected, root, hosts = claimed
        store = None
        try:
            if not url:
                raise InvalidImage("image has no source URL")
            check_source(url, hosts)
            await asyncio.to_thread(check_redirects, url, hosts)
            store = ImageStore(ImageStore.validate_root(root))
            part = store.part_path(image_id)

            async def tick(size: int) -> bool:
                if size > self.max_bytes:
                    raise InvalidImage(f"image exceeds {self.max_bytes} bytes")
                return await self._renew(image_id, size)

            await run_aria2(
                self.aria2c, url, part, expected, self.timeout_seconds, tick, self.tick_seconds
            )
            last_size = 0

            async def keep_lease():
                nonlocal last_size
                while True:
                    await asyncio.sleep(self.tick_seconds)
                    last_size = await asyncio.to_thread(_part_size, part, last_size)
                    if not await self._renew(image_id, last_size):
                        return

            leaser = asyncio.create_task(keep_lease())
            try:
                size, digest, source = await verify_download(part, expected)
                if size > self.max_bytes:
                    raise InvalidImage(f"image exceeds {self.max_bytes} bytes")
                await asyncio.to_thread(check_qcow2, part)
                await asyncio.to_thread(store.commit, part, image_id)

                async def publish(session, image):
                    await self.repo.finalize(session, image, size, digest, source)

                await self._settle(image_id, publish)
                return True
            finally:
                leaser.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await leaser
        except (InvalidImage, FetchError, StoreError, OSError) as exc:
            logger.warning("image fetch %s failed: %s", image_id, exc)
            if store is not None:
                await asyncio.to_thread(store.remove, image_id)
            message = str(exc)

            async def reject(session, image):
                await self.repo.fail(session, image, message)

            await self._settle(image_id, reject)
            return True

    async def serve(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except Exception:
                logger.exception("image fetch iteration failed")
                worked = False
            if not worked:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self.poll_seconds)
