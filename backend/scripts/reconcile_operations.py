"""Operator tool for operations stuck in UNKNOWN / NEEDS_RECONCILE."""

import argparse
import asyncio
import json
import os
import sys
from uuid import UUID, uuid4

from sqlalchemy import text

from app.domain.catalog import build_registry
from app.domain.operations import Actor, Conflict
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.operations import OperationRepository

DECISIONS = ("MANUAL_SUCCEEDED", "MANUAL_FAILED")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = root.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list")
    listing.add_argument("--older-than", type=float, default=0, help="seconds in NEEDS_RECONCILE")
    show = commands.add_parser("show")
    show.add_argument("--tenant", type=UUID, required=True)
    show.add_argument("--older-than", type=float, default=0)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--tenant", type=UUID, required=True)
    resolve.add_argument("--operation", type=UUID, required=True)
    resolve.add_argument("--decision", choices=DECISIONS, required=True)
    resolve.add_argument("--evidence", required=True)
    resolve.add_argument("--operator", required=True)
    return root


async def run(arguments: argparse.Namespace) -> dict:
    if arguments.command == "list":
        system = SystemDatabase(
            os.environ["KVM_SYSTEM_DATABASE_URL"], role=os.environ.get("KVM_SYSTEM_ROLE")
        )
        try:
            async with system.transaction("operator-cli", uuid4()) as session:
                rows = await session.execute(
                    text(
                        "SELECT tenant_id, id, type, extract(epoch FROM clock_timestamp()"
                        " - state_changed_at) AS age FROM t_operation WHERE state = 'NEEDS_RECONCILE'"
                        " AND clock_timestamp() - state_changed_at >= make_interval(secs => :age)"
                        " ORDER BY state_changed_at, id LIMIT 500"
                    ),
                    {"age": arguments.older_than},
                )
                return {
                    "operations": [
                        {
                            "tenant_id": str(r.tenant_id),
                            "operation_id": str(r.id),
                            "type": r.type,
                            "age_seconds": float(r.age),
                        }
                        for r in rows
                    ]
                }
        finally:
            await system.close()
    tenants = TenantDatabase(os.environ["KVM_DATABASE_URL"])
    operations = OperationRepository(build_registry())
    try:
        subject = f"operator:{getattr(arguments, 'operator', 'cli')}"
        actor = Actor(arguments.tenant, subject, uuid4())
        async with tenants.transaction(arguments.tenant) as session:
            if arguments.command == "show":
                return {
                    "operations": await operations.pending_reconcile(
                        session, actor, arguments.older_than
                    )
                }
            state = await operations.reconcile(
                session, actor, arguments.operation, arguments.evidence, arguments.decision
            )
            return {"operation_id": str(arguments.operation), "state": state}
    finally:
        await tenants.close()


def main() -> int:
    arguments = parser().parse_args()
    try:
        print(json.dumps(asyncio.run(run(arguments)), indent=2, sort_keys=True))
    except (LookupError, PermissionError, ValueError, Conflict) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
