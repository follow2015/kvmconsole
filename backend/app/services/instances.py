"""Declarative instance create/delete: authorization, scheduling and operation intake in one transaction."""

from uuid import UUID, uuid5

from app.core.errors import (
    CONFIG_LOCK_CONFLICT,
    IDEMPOTENCY_CONFLICT,
    IMAGE_NOT_SYNCED,
    IMAGE_NOT_USABLE,
    INSTANCE_NOT_FOUND,
    INVALID_STATE,
    NO_NODE_AVAILABLE,
    NO_PERMISSION,
    BizError,
)
from app.domain.operations import Actor, Conflict, OperationRegistry
from app.persistence import lifecycle
from app.persistence.database import TenantDatabase
from app.persistence.identity import IdentityRepository
from app.persistence.instances import InstanceRepository
from app.persistence.operations import OperationRepository
from app.schemas.instances import InstanceSpecIn
from app.security.tokens import unauthorized


def _problem(error: tuple[int, str], detail: str, status: int) -> BizError:
    return BizError(error[0], f"{error[1]}：{detail}", http_status=status)


NAMESPACE = UUID("6f0f1c0e-5a2e-4f4e-9d0a-0c1a6e7b2a11")


class InstanceService:
    def __init__(
        self,
        database: TenantDatabase,
        registry: OperationRegistry,
        require_registered_image: bool = False,
    ):
        self.require_registered_image = require_registered_image
        self.database = database
        self.identity = IdentityRepository()
        self.instances = InstanceRepository()
        self.operations = OperationRepository(registry)

    async def _writer(self, session, actor: Actor, session_id: UUID, project_id: UUID) -> None:
        user = UUID(actor.subject)
        if not await self.identity.valid_session(session, session_id, user):
            raise unauthorized()
        role = await self.identity.membership(session, user, project_id)
        if role is None:
            raise BizError(*INSTANCE_NOT_FOUND, http_status=404)
        if role != "OPERATOR":
            raise BizError(*NO_PERMISSION, http_status=403)

    @staticmethod
    def _conflict(exc: Conflict) -> BizError:
        text = str(exc)
        if "idempotency" in text:
            return BizError(*IDEMPOTENCY_CONFLICT, http_status=409)
        if "unresolved operation" in text:
            return BizError(*CONFIG_LOCK_CONFLICT, http_status=409)
        return BizError(*INVALID_STATE, http_status=409)

    async def create(
        self,
        actor: Actor,
        session_id: UUID,
        key: str,
        project_id: UUID,
        spec: InstanceSpecIn,
        *,
        site_id: UUID,
        node_id: UUID | None = None,
    ) -> dict:
        payload = {
            "project_id": str(project_id),
            "site_id": str(site_id),
            "node_id": str(node_id) if node_id else None,
            "spec": spec.model_dump(),
        }
        instance_id = uuid5(NAMESPACE, f"{actor.tenant_id}:{key}")
        try:
            async with self.database.transaction(actor.tenant_id) as session:
                await self._writer(session, actor, session_id, project_id)
                stored = await self.operations.replay(
                    session, actor, key, "INSTANCE_CREATE", (instance_id,), payload
                )
                if stored is not None:
                    return {**stored, "instance_id": str(instance_id)}
                if await self.instances.fetch(session, instance_id) is not None:
                    raise Conflict("idempotency key has a different request")
                await self.instances.create(
                    session,
                    actor,
                    project_id,
                    spec.model_dump(),
                    instance_id=instance_id,
                    lifecycle="PENDING",
                )
                try:
                    await lifecycle.reserve(
                        session,
                        actor.tenant_id,
                        instance_id,
                        lifecycle.demand(payload["spec"]),
                        site_id=site_id,
                        node_id=node_id,
                        image=spec.image,
                        require_registered=self.require_registered_image,
                    )
                except lifecycle.ImageNotUsable as exc:
                    raise _problem(IMAGE_NOT_USABLE, str(exc), 409) from exc
                except lifecycle.ImageNotSynced as exc:
                    raise _problem(IMAGE_NOT_SYNCED, str(exc), 409) from exc
                except LookupError as exc:
                    raise BizError(*NO_NODE_AVAILABLE, http_status=409) from exc
                response = await self.operations.submit(
                    session, actor, key, "INSTANCE_CREATE", (instance_id,), payload
                )
                return {**response, "instance_id": str(instance_id)}
        except Conflict as exc:
            raise self._conflict(exc) from exc

    async def delete(self, actor: Actor, session_id: UUID, key: str, instance_id: UUID) -> dict:
        return await self.operate(actor, session_id, key, instance_id, "INSTANCE_DELETE")

    async def operate(
        self, actor: Actor, session_id: UUID, key: str, instance_id: UUID, operation_type: str
    ) -> dict:
        try:
            async with self.database.transaction(actor.tenant_id) as session:
                instance = await self.instances.fetch(session, instance_id)
                if instance is None:
                    raise BizError(*INSTANCE_NOT_FOUND, http_status=404)
                await self._writer(session, actor, session_id, instance.project_id)
                ids = (instance_id,)
                stored = await self.operations.replay(session, actor, key, operation_type, ids, {})
                if stored is None:
                    stored = await self.operations.submit(
                        session, actor, key, operation_type, ids, {}
                    )
                return {**stored, "instance_id": str(instance_id)}
        except Conflict as exc:
            raise self._conflict(exc) from exc
