"""Idempotent development seed; uses explicit privileged migration credentials."""

import os
from uuid import UUID

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import insert

from app.persistence.models import Project, Region, Site, Tenant

TENANT = UUID("00000000-0000-0000-0000-000000000001")
PROJECT = UUID("00000000-0000-0000-0000-000000000002")
REGION = UUID("00000000-0000-0000-0000-000000000003")
SITE = UUID("00000000-0000-0000-0000-000000000004")


def main() -> None:
    engine = create_engine(os.environ["KVM_MIGRATION_DATABASE_URL"])
    with engine.begin() as connection:
        for model, values in (
            (Tenant, {"id": TENANT, "name": "development"}),
            (Project, {"id": PROJECT, "tenant_id": TENANT, "name": "default"}),
            (Region, {"id": REGION, "code": "dev", "name": "Development"}),
            (Site, {"id": SITE, "region_id": REGION, "code": "dev-site"}),
        ):
            connection.execute(
                insert(model).values(**values).on_conflict_do_nothing(index_elements=["id"])
            )
    engine.dispose()


if __name__ == "__main__":
    main()
