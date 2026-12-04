"""Create a tenant project user with a password read privately from stdin/getpass."""

import argparse
import getpass
import os
from uuid import UUID, uuid4

from sqlalchemy import create_engine, select

from app.persistence.models import AuditEvent, Project, ProjectMembership, UserAccount
from app.security.tokens import password_hash


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument(
        "--platform-admin",
        action="store_true",
        help="allow managing the global image catalogue and image settings",
    )
    parser.add_argument("--actor", required=True, help="audited operator identity")
    args = parser.parse_args()
    password = getpass.getpass("New user password: ")
    if len(password) < 12 or len(password) > 1024:
        raise ValueError("password length must be 12..1024")
    encoded = password_hash(password)
    engine = create_engine(os.environ["KVM_MIGRATION_DATABASE_URL"])
    try:
        with engine.begin() as connection:
            project = connection.scalar(
                select(Project.id).where(
                    Project.id == args.project, Project.tenant_id == args.tenant
                )
            )
            if project is None:
                raise ValueError("project does not belong to tenant")
            user = uuid4()
            connection.execute(
                UserAccount.__table__.insert().values(
                    id=user,
                    tenant_id=args.tenant,
                    username=args.username,
                    password_hash=encoded,
                    platform_admin=args.platform_admin,
                )
            )
            connection.execute(
                ProjectMembership.__table__.insert().values(
                    tenant_id=args.tenant, user_id=user, project_id=project, role="VIEWER"
                )
            )
            connection.execute(
                AuditEvent.__table__.insert().values(
                    id=uuid4(),
                    tenant_id=args.tenant,
                    actor=args.actor,
                    action="USER_PROVISIONED",
                    trace_id=uuid4(),
                    resource_id=user,
                    detail={
                        "project_id": str(project),
                        "role": "VIEWER",
                        "platform_admin": args.platform_admin,
                    },
                )
            )
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
