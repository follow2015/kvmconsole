"""Read-side authorization checks session, project membership and tenant in one transaction."""

from uuid import UUID

from sqlalchemy import String, cast, func, select

from app.core.errors import OPERATION_NOT_FOUND, BizError
from app.domain.operations import Actor
from app.persistence.database import TenantDatabase
from app.persistence.identity import IdentityRepository
from app.persistence.models import (
    AuditEvent,
    Instance,
    InstanceSpec,
    InstanceStatus,
    Operation,
    ProjectMembership,
    Project,
    Region,
    Site,
)
from app.security.tokens import unauthorized


class ResourceQueries:
    def __init__(self, database: TenantDatabase):
        self.database = database
        self.identity = IdentityRepository()

    async def projects(self, actor: Actor, session_id: UUID) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            user_id = UUID(actor.subject)
            if not await self.identity.valid_session(session, session_id, user_id):
                raise unauthorized()
            rows = (
                await session.execute(
                    select(Project, ProjectMembership.role)
                    .join(
                        ProjectMembership,
                        (ProjectMembership.project_id == Project.id)
                        & (ProjectMembership.tenant_id == Project.tenant_id)
                        & (ProjectMembership.user_id == user_id),
                    )
                    .order_by(Project.id)
                    .limit(200)
                )
            ).all()
            return [
                {"id": project.id, "name": project.name, "status": project.status, "role": role}
                for project, role in rows
            ]

    async def sites(self, actor: Actor, session_id: UUID) -> list[dict]:
        async with self.database.transaction(actor.tenant_id) as session:
            if not await self.identity.valid_session(session, session_id, UUID(actor.subject)):
                raise unauthorized()
            rows = (
                await session.execute(
                    select(Site, Region)
                    .join(Region, Region.id == Site.region_id)
                    .where(Site.status == "ACTIVE", Region.status == "ACTIVE")
                    .order_by(Site.id)
                    .limit(200)
                )
            ).all()
            return [
                {
                    "id": site.id,
                    "code": site.code,
                    "region_id": region.id,
                    "region_code": region.code,
                    "region_name": region.name,
                }
                for site, region in rows
            ]

    @staticmethod
    def _operation_view(operation: Operation) -> dict:
        return {
            "id": operation.id,
            "type": operation.type,
            "state": operation.state,
            "attempt": operation.attempt,
            "result": operation.result,
            "error_class": operation.error_class,
        }

    async def instance_operations(
        self,
        actor: Actor,
        session_id: UUID,
        instance_id: UUID,
        *,
        cursor: UUID | None = None,
        limit: int = 50,
    ) -> dict:
        if not 1 <= limit <= 200:
            raise ValueError("limit must be in 1..200")
        async with self.database.transaction(actor.tenant_id) as session:
            user_id = UUID(actor.subject)
            if not await self.identity.valid_session(session, session_id, user_id):
                raise unauthorized()
            instance = await session.get(Instance, instance_id)
            if instance is None or not await self.identity.membership(
                session, user_id, instance.project_id
            ):
                raise BizError(3001, "实例不存在", http_status=404)
            resources = func.jsonb_array_elements_text(AuditEvent.detail["resources"]).table_valued(
                "value"
            )
            visible = (
                select(Instance.id)
                .join(
                    ProjectMembership,
                    (ProjectMembership.project_id == Instance.project_id)
                    & (ProjectMembership.tenant_id == Instance.tenant_id)
                    & (ProjectMembership.user_id == user_id),
                )
                .where(
                    Instance.tenant_id == actor.tenant_id,
                    cast(Instance.id, String) == resources.c.value,
                )
                .correlate(resources)
                .exists()
            )
            inaccessible = select(resources.c.value).where(~visible).correlate(AuditEvent).exists()
            query = (
                select(Operation)
                .where(
                    Operation.tenant_id == actor.tenant_id,
                    select(AuditEvent.id)
                    .where(
                        AuditEvent.tenant_id == Operation.tenant_id,
                        AuditEvent.resource_id == Operation.id,
                        AuditEvent.action == "OPERATION_ACCEPTED",
                        AuditEvent.detail["resources"].contains([str(instance_id)]),
                        ~inaccessible,
                    )
                    .exists(),
                )
                .order_by(Operation.id)
                .limit(limit + 1)
            )
            if cursor is not None:
                query = query.where(Operation.id > cursor)
            rows = list((await session.scalars(query)).all())
            return {
                "items": [self._operation_view(operation) for operation in rows[:limit]],
                "next_cursor": str(rows[limit - 1].id) if len(rows) > limit else None,
            }

    @staticmethod
    def _instance_view(row: Instance, spec: InstanceSpec, status: InstanceStatus) -> dict:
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

    async def instances(
        self,
        actor: Actor,
        session_id: UUID,
        *,
        project_id: UUID | None = None,
        lifecycle: str | None = None,
        cursor: UUID | None = None,
        limit: int = 50,
    ) -> dict:
        if not 1 <= limit <= 200:
            raise ValueError("limit must be in 1..200")
        async with self.database.transaction(actor.tenant_id) as session:
            user_id = UUID(actor.subject)
            if not await self.identity.valid_session(session, session_id, user_id):
                raise unauthorized()
            query = (
                select(Instance, InstanceSpec, InstanceStatus)
                .join(InstanceSpec, InstanceSpec.instance_id == Instance.id)
                .join(InstanceStatus, InstanceStatus.instance_id == Instance.id)
                .join(
                    ProjectMembership,
                    (ProjectMembership.project_id == Instance.project_id)
                    & (ProjectMembership.tenant_id == Instance.tenant_id)
                    & (ProjectMembership.user_id == user_id),
                )
                .where(Instance.tenant_id == actor.tenant_id)
                .order_by(Instance.id)
                .limit(limit + 1)
            )
            query = query.where(
                Instance.lifecycle == lifecycle if lifecycle else Instance.lifecycle != "DELETED"
            )
            if project_id is not None:
                query = query.where(Instance.project_id == project_id)
            if cursor is not None:
                query = query.where(Instance.id > cursor)
            rows = (await session.execute(query)).all()
            return {
                "items": [self._instance_view(*row) for row in rows[:limit]],
                "next_cursor": str(rows[limit - 1][0].id) if len(rows) > limit else None,
            }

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
            return self._instance_view(row, spec, status)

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
            return self._operation_view(operation)
