"""Image catalogue use cases: platform-admin writes, any-user reads, hash-verified storage."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

from app.core.errors import (
    IMAGE_IN_USE,
    IMAGE_HASH_MISMATCH,
    IMAGE_INVALID,
    IMAGE_NAME_CONFLICT,
    IMAGE_NOT_FOUND,
    IMAGE_STORE_ERROR,
    INVALID_STATE,
    NODE_NOT_FOUND,
    NO_PERMISSION,
    REPLICA_BUSY,
    TOKEN_INVALID,
    BizError,
)
from app.domain.operations import Actor, Conflict
from app.images.fetcher import check_source
from app.images.store import (
    ImageStore,
    InvalidImage,
    OffsetMismatch,
    StoreError,
    TooLarge,
    UploadBusy,
    hash_file,
)
from app.persistence import lifecycle
from app.persistence.database import TenantDatabase
from app.persistence.identity import IdentityRepository
from app.persistence.image_replicas import ReplicaRepository, pool_key
from app.persistence.images import SOURCES_KEY, STORE_KEY, ImageRepository
from app.persistence.models import Image
from app.security import blob_tokens
from app.security.tokens import unauthorized

PLATFORM = UUID(int=0)

HOST_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.-")


def _problem(error: tuple[int, str], detail: str, status: int) -> BizError:
    return BizError(error[0], f"{error[1]}：{detail}", http_status=status)


class ImageService:
    def __init__(
        self,
        database: TenantDatabase,
        *,
        default_store_dir: str,
        max_bytes: int = 200 * 1024**3,
        blob_key: bytes = b"",
    ):
        self.blob_key = blob_key
        self.replicas = ReplicaRepository()
        self.database = database
        self.identity = IdentityRepository()
        self.images = ImageRepository()
        self.default_store_dir = default_store_dir
        self.max_bytes = max_bytes

    async def _session_user(self, session, actor: Actor, session_id: UUID) -> UUID:
        user = UUID(actor.subject)
        if not await self.identity.valid_session(session, session_id, user):
            raise unauthorized()
        return user

    async def _admin(self, session, actor: Actor, session_id: UUID) -> UUID:
        user = await self._session_user(session, actor, session_id)
        if not await self.images.is_platform_admin(session, user):
            raise BizError(*NO_PERMISSION, http_status=403)
        return user

    async def _root(self, session) -> str:
        return (await self.images.setting(session, STORE_KEY) or {}).get(
            "path", self.default_store_dir
        )

    async def _hosts(self, session) -> list[str]:
        return list((await self.images.setting(session, SOURCES_KEY) or {}).get("hosts", []))

    @staticmethod
    def _view(image: Image, use_count: int = 0) -> dict:
        return {
            "use_count": use_count,
            **{
                column: getattr(image, column)
                for column in (
                    "id",
                    "name",
                    "description",
                    "status",
                    "size_bytes",
                    "sha256",
                    "hash_source",
                    "source_url",
                    "error",
                    "progress_bytes",
                    "created_at",
                    "updated_at",
                    "last_verified_at",
                )
            },
        }

    async def _load(self, session, image_id: UUID, *, lock: bool = False) -> Image:
        image = await self.images.get(session, image_id, lock=lock)
        if image is None:
            raise BizError(*IMAGE_NOT_FOUND, http_status=404)
        return image

    async def list(self, actor: Actor, session_id: UUID) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._session_user(session, actor, session_id)
            listed = await self.images.list(session)
            usage = await self.images.usage(session, [image.name for image in listed])
            return [self._view(image, usage.get(image.name, 0)) for image in listed]

    async def get(self, actor: Actor, session_id: UUID, image_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._session_user(session, actor, session_id)
            image = await self._load(session, image_id)
            usage = await self.images.usage(session, [image.name])
            return self._view(image, usage.get(image.name, 0))

    async def create(self, actor: Actor, session_id: UUID, name: str, description: str) -> dict:
        try:
            async with self.database.transaction(actor.tenant_id) as session:
                user = await self._admin(session, actor, session_id)
                image = await self.images.add(
                    session,
                    name=name,
                    description=description,
                    status="UPLOADING",
                    created_by=user,
                )
                return self._view(image)
        except Conflict as exc:
            raise BizError(*IMAGE_NAME_CONFLICT, http_status=409) from exc

    async def fetch(
        self,
        actor: Actor,
        session_id: UUID,
        name: str,
        description: str,
        url: str,
        sha256: str | None,
    ) -> dict:
        try:
            async with self.database.transaction(actor.tenant_id) as session:
                user = await self._admin(session, actor, session_id)
                try:
                    check_source(url, await self._hosts(session))
                except InvalidImage as exc:
                    raise _problem(IMAGE_INVALID, str(exc), 422) from exc
                image = await self.images.add(
                    session,
                    name=name,
                    description=description,
                    status="FETCHING",
                    created_by=user,
                    source_url=url,
                    expected_sha256=sha256,
                )
                return self._view(image)
        except Conflict as exc:
            raise BizError(*IMAGE_NAME_CONFLICT, http_status=409) from exc

    async def retry(self, actor: Actor, session_id: UUID, image_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id, lock=True)
            if image.status != "FAILED" or not image.source_url:
                raise BizError(*INVALID_STATE, http_status=409)
            try:
                check_source(image.source_url, await self._hosts(session))
            except InvalidImage as exc:
                raise _problem(IMAGE_INVALID, str(exc), 422) from exc
            await self.images.reopen(session, image, "FETCHING")
            return self._view(image)

    async def upload(
        self,
        actor: Actor,
        session_id: UUID,
        image_id: UUID,
        chunks: AsyncIterator[bytes],
        expected_sha256: str | None,
    ) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id)
            if image.status not in {"UPLOADING", "FAILED"} or image.source_url:
                raise BizError(*INVALID_STATE, http_status=409)
            root = await self._root(session)
        store = ImageStore(root)
        try:
            received = await store.receive(chunks, self.max_bytes)
        except TooLarge as exc:
            raise _problem(IMAGE_INVALID, str(exc), 413) from exc
        except InvalidImage as exc:
            raise _problem(IMAGE_INVALID, str(exc), 422) from exc
        except StoreError as exc:
            raise _problem(IMAGE_STORE_ERROR, str(exc), 503) from exc
        return await self._publish(actor, image_id, received, expected_sha256, store)

    async def _publish(self, actor, image_id, received, expected_sha256, store) -> dict:
        try:
            if expected_sha256 and received.sha256 != expected_sha256:
                raise _problem(
                    IMAGE_HASH_MISMATCH,
                    f"expected {expected_sha256}, received {received.sha256}",
                    422,
                )
            async with self.database.transaction(actor.tenant_id) as session:
                image = await self._load(session, image_id, lock=True)
                if image.status not in {"UPLOADING", "FAILED"}:
                    raise BizError(*INVALID_STATE, http_status=409)
                try:
                    await asyncio.to_thread(store.commit, received.path, image_id)
                except StoreError as exc:
                    raise _problem(IMAGE_STORE_ERROR, str(exc), 503) from exc
                await self.images.finalize(
                    session,
                    image,
                    received.size,
                    received.sha256,
                    "EXPECTED" if expected_sha256 else "COMPUTED",
                )
                return self._view(image)
        finally:
            received.path.unlink(missing_ok=True)

    async def upload_offset(self, actor: Actor, session_id: UUID, image_id: UUID) -> int:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            await self._load(session, image_id)
            root = await self._root(session)
        return await asyncio.to_thread(ImageStore(root).chunk_offset, image_id)

    async def upload_chunk(
        self,
        actor: Actor,
        session_id: UUID,
        image_id: UUID,
        offset: int,
        chunks: AsyncIterator[bytes],
        complete: bool,
        expected_sha256: str | None,
    ) -> dict:
        """Resumable upload: append at ``offset``; the final chunk verifies and publishes."""
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id)
            if image.status not in {"UPLOADING", "FAILED"} or image.source_url:
                raise BizError(*INVALID_STATE, http_status=409)
            root = await self._root(session)
            view = self._view(image)
        store = ImageStore(root)
        try:
            size = await store.append(image_id, offset, chunks, self.max_bytes)
        except TooLarge as exc:
            raise _problem(IMAGE_INVALID, str(exc), 413) from exc
        except (OffsetMismatch, UploadBusy) as exc:
            raise _problem(INVALID_STATE, str(exc), 409) from exc
        except StoreError as exc:
            raise _problem(IMAGE_STORE_ERROR, str(exc), 503) from exc
        if not complete:
            return {"offset": size, "complete": False, "image": view}
        try:
            received = await asyncio.to_thread(store.finish, image_id)
        except InvalidImage as exc:
            await asyncio.to_thread(store.discard_chunks, image_id)
            raise _problem(IMAGE_INVALID, str(exc), 422) from exc
        except StoreError as exc:
            raise _problem(IMAGE_STORE_ERROR, str(exc), 503) from exc
        try:
            published = await self._publish(actor, image_id, received, expected_sha256, store)
        except BizError:
            await asyncio.to_thread(store.discard_chunks, image_id)
            raise
        return {"offset": size, "complete": True, "image": published}

    async def verify(self, actor: Actor, session_id: UUID, image_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id)
            if image.status not in {"READY", "CORRUPT"} or image.sha256 is None:
                raise BizError(*INVALID_STATE, http_status=409)
            root, registered = await self._root(session), image.sha256.strip()
        path = ImageStore(root).final_path(image_id)
        try:
            _, digest = await asyncio.to_thread(hash_file, path)
            ok = digest == registered
        except OSError:
            ok = False
        async with self.database.transaction(actor.tenant_id) as session:
            image = await self._load(session, image_id, lock=True)
            if image.status in {"READY", "CORRUPT"}:
                await self.images.record_verification(session, image, ok)
            return self._view(image)

    async def delete(self, actor: Actor, session_id: UUID, image_id: UUID) -> None:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id, lock=True)
            use = await lifecycle.lock_use(session, image.name)
            if use.use_count > 0:
                raise _problem(IMAGE_IN_USE, f"{use.use_count} instance(s) still use it", 409)
            if await self.replicas.has_any(session, image_id):
                raise _problem(INVALID_STATE, "remove the image from every pool first", 409)
            root = await self._root(session)
            await self.images.remove(session, image_id)
        await asyncio.to_thread(ImageStore(root).remove, image.id)

    async def settings(self, actor: Actor, session_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            return {
                "store_dir": await self._root(session),
                "source_hosts": await self._hosts(session),
            }

    async def set_sources(self, actor: Actor, session_id: UUID, hosts: list[str]) -> dict:
        cleaned = sorted({host.strip().lower() for host in hosts})
        if any(not host or set(host) - HOST_CHARS for host in cleaned):
            raise _problem(IMAGE_INVALID, "hosts must be bare DNS names or IP addresses", 422)
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            await self.images.put_setting(session, SOURCES_KEY, {"hosts": cleaned})
            return {"store_dir": await self._root(session), "source_hosts": cleaned}

    async def relocate(self, actor: Actor, session_id: UUID, path: str, migrate: bool) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            old_root = await self._root(session)
            pending = [
                i for i in await self.images.list(session) if i.status in {"UPLOADING", "FETCHING"}
            ]
            if pending:
                raise _problem(INVALID_STATE, "uploads or fetches are in progress", 409)
            ready = [
                (i.id, i.sha256)
                for i in await self.images.list(session)
                if i.sha256 and i.status == "READY"
            ]
        try:
            new = ImageStore(ImageStore.validate_root(path))
        except StoreError as exc:
            raise _problem(IMAGE_STORE_ERROR, str(exc), 422) from exc
        if new.root.resolve() == ImageStore(old_root).root.resolve():
            return await self.settings(actor, session_id)
        if migrate:
            try:
                for image_id, sha256 in ready:
                    await asyncio.to_thread(
                        new.copy_verified, image_id, ImageStore(old_root).root, sha256
                    )
            except StoreError as exc:
                raise _problem(IMAGE_STORE_ERROR, str(exc), 502) from exc
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            await self.images.put_setting(session, STORE_KEY, {"path": str(new.root)})
        return await self.settings(actor, session_id)

    async def _targets(self, session, node_ids: list[UUID] | None, all_nodes: bool):
        try:
            nodes = await self.replicas.nodes(session, None if all_nodes else node_ids)
        except LookupError as exc:
            raise BizError(*NODE_NOT_FOUND, http_status=404) from exc
        return {pool_key(node) for node in nodes}

    async def sync(
        self, actor: Actor, session_id: UUID, image_id: UUID, node_ids, all_nodes: bool
    ) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id, lock=True)
            if image.status != "READY":
                raise BizError(*INVALID_STATE, http_status=409)
            keys = await self._targets(session, node_ids, all_nodes)
            busy = await self.replicas.request_sync(session, image_id, keys)
            if busy:
                raise BizError(*REPLICA_BUSY, http_status=409)
            return await self._replica_views(session, image_id)

    async def act_on_replicas(
        self,
        actor: Actor,
        session_id: UUID,
        image_id: UUID,
        node_ids,
        all_nodes: bool,
        action: str,
    ) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            image = await self._load(session, image_id, lock=True)
            if action == "REMOVE":
                use = await lifecycle.lock_use(session, image.name)
                if use.use_count > 0:
                    raise _problem(IMAGE_IN_USE, f"{use.use_count} instance(s) still use it", 409)
            keys = await self._targets(session, node_ids, all_nodes)
            busy = await self.replicas.request_action(session, image_id, keys, action)
            if busy:
                raise BizError(*REPLICA_BUSY, http_status=409)
            return await self._replica_views(session, image_id)

    async def replica_list(self, actor: Actor, session_id: UUID, image_id: UUID) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._session_user(session, actor, session_id)
            await self._load(session, image_id)
            return await self._replica_views(session, image_id)

    async def _replica_views(self, session, image_id: UUID) -> list[dict]:
        pools = await self.replicas.pools(session)
        columns = (
            "action",
            "state",
            "present",
            "error",
            "attempts",
            "sha256_seen",
            "size_seen",
            "synced_at",
            "verified_at",
            "updated_at",
        )
        return [
            {
                "image_id": replica.image_id,
                "pool_key": replica.pool_key,
                "node_ids": [n.id for n in pools.get(replica.pool_key, [])],
                **{column: getattr(replica, column) for column in columns},
            }
            for replica in await self.replicas.for_image(session, image_id)
        ]

    async def nodes(self, actor: Actor, session_id: UUID) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            return [
                {
                    "id": node.id,
                    "agent_endpoint": node.agent_endpoint,
                    "status": node.status,
                    "image_pool": node.image_pool,
                    "pool_key": pool_key(node),
                }
                for node in await self.replicas.nodes(session)
            ]

    async def assign_pool(
        self, actor: Actor, session_id: UUID, pool: str | None, node_ids: list[UUID]
    ) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            await self._admin(session, actor, session_id)
            try:
                await self.replicas.assign_pool(session, pool, node_ids)
            except LookupError as exc:
                raise BizError(*NODE_NOT_FOUND, http_status=404) from exc
        return await self.nodes(actor, session_id)

    async def blob(self, image_id: UUID, token: str) -> tuple[Path, str, int]:
        bound = blob_tokens.verify(self.blob_key, image_id, token) if self.blob_key else None
        if bound is None:
            raise BizError(*TOKEN_INVALID, http_status=403)
        async with self.database.transaction(PLATFORM) as session:
            image = await self.images.get(session, image_id)
            if image is None or image.status != "READY":
                raise BizError(*IMAGE_NOT_FOUND, http_status=404)
            if image.sha256 != bound:
                raise BizError(*TOKEN_INVALID, http_status=403)
            root, size = await self._root(session), image.size_bytes
        path = ImageStore(root).final_path(image_id)
        if not path.is_file():
            raise BizError(*IMAGE_NOT_FOUND, http_status=404)
        return path, bound, int(size or 0)
