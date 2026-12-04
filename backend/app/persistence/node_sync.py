"""Node-scoped desired-set pull and observation intake under the system role."""

import hashlib
import json
from uuid import UUID, uuid4

from sqlalchemy import select

from app.persistence.database import SystemDatabase
from app.persistence.models import (
    Instance,
    InstancePlacement,
    InstanceSpec,
    InstanceStatus,
    Node,
)
from app.schemas.node_sync import DesiredInstance, Observation


def desired_etag(items: list[DesiredInstance]) -> str:
    canonical = [
        [str(i.instance_id), i.generation, i.spec_version, i.spec]
        for i in sorted(items, key=lambda item: item.instance_id)
    ]
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class NodeSyncRepository:
    def __init__(self, database: SystemDatabase):
        self.database = database

    async def sync(self, node_id: UUID, etag: str | None, observations: list[Observation]) -> dict:
        async with self.database.transaction(f"node:{node_id}", uuid4()) as session:
            node = await session.get(Node, node_id)
            if node is None or node.status in {"QUARANTINED", "ENROLLING"}:
                raise PermissionError("node is not admitted for sync")
            rows = (
                await session.execute(
                    select(Instance, InstanceSpec)
                    .join(InstancePlacement, InstancePlacement.instance_id == Instance.id)
                    .join(InstanceSpec, InstanceSpec.instance_id == Instance.id)
                    .where(InstancePlacement.node_id == node_id, Instance.lifecycle != "DELETED")
                    .order_by(Instance.id)
                )
            ).all()
            generations = {instance.id: instance.generation for instance, _ in rows}
            accepted = rejected = 0
            for observation in observations:
                current = generations.get(observation.instance_id)
                status = (
                    await session.scalar(
                        select(InstanceStatus)
                        .where(InstanceStatus.instance_id == observation.instance_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if current is not None
                    else None
                )
                if (
                    status is None
                    or current is None
                    or not status.observed_generation <= observation.observed_generation <= current
                ):
                    rejected += 1
                    continue
                status.observed_generation = observation.observed_generation
                status.observed_state = observation.observed_state
                status.conditions = observation.conditions
                accepted += 1
            items = [
                DesiredInstance(
                    instance_id=instance.id,
                    resource_ref=instance.resource_ref,
                    generation=instance.generation,
                    spec_version=spec.spec_version,
                    spec=spec.payload,
                )
                for instance, spec in rows
            ]
            current_etag = desired_etag(items)
            changed = etag != current_etag
            return {
                "etag": current_etag,
                "changed": changed,
                "instances": [i.model_dump(mode="json") for i in items] if changed else [],
                "accepted": accepted,
                "rejected": rejected,
            }
