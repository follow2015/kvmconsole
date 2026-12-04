"""Read-side authorization checks session, project membership and tenant in one transaction."""

from uuid import UUID

from sqlalchemy import select

from app.core.errors import OPERATION_NOT_FOUND, BizError
from app.domain.operations import Actor
from app.persistence.database import TenantDatabase
from app.persistence.identity import IdentityRepository
from app.persistence.models import Instance, InstanceSpec, InstanceStatus, Operation, AuditEvent
from app.security.tokens import unauthorized


class ResourceQueries:
    def __init__(self, database: TenantDatabase):
        self.database = database
        self.identity = IdentityRepository()

    async def instance(self, actor: Actor, session_id: UUID, instance_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            if not await self.identity.valid_session(session, session_id, UUID(actor.subject)):
                raise unauthorized()
            row = await session.get(Instance, instance_id)
            if row is None or not await self.identity.membership(
                session, UUID(actor.subject), row.project_id
            ):
                raise BizError(3001, "实例不存在", http_status=404)
            spec = await session.get(InstanceSpec, instance_id)
            status = await session.get(InstanceStatus, instance_id)
            if spec is None or status is None:
                raise BizError(9999, "实例账本不完整", http_status=500)
            return {
                "id": row.id,
                "project_id": row.project_id,
                "generation": row.generation,
                "resource_version": row.resource_version,
                "lifecycle": row.lifecycle,
                "desired": spec.payload,
                "observed_generation": status.observed_generation,
                "observed_state": status.observed_state,
                "conditions": status.conditions,
            }

    async def operation(self, actor: Actor, session_id: UUID, operation_id: UUID) -> dict:
        async with self.database.transaction(actor.tenant_id) as session:
            if not await self.identity.valid_session(session, session_id, UUID(actor.subject)):
                raise unauthorized()
            operation = await session.get(Operation, operation_id)
            event = await session.scalar(
                select(AuditEvent).where(
                    AuditEvent.resource_id == operation_id,
                    AuditEvent.action == "OPERATION_ACCEPTED",
                )
            )
            if operation is None or event is None:
                raise BizError(*OPERATION_NOT_FOUND, http_status=404)
            resources = event.detail.get("resources", [])
            if not resources:
                raise BizError(*OPERATION_NOT_FOUND, http_status=404)
            for resource in resources:
                row = await session.get(Instance, UUID(resource))
                if row is None or not await self.identity.membership(
                    session, UUID(actor.subject), row.project_id
                ):
                    raise BizError(*OPERATION_NOT_FOUND, http_status=404)
            return {
                "id": operation.id,
                "type": operation.type,
                "state": operation.state,
                "attempt": operation.attempt,
                "result": operation.result,
                "error_class": operation.error_class,
            }
