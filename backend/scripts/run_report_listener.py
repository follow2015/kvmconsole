"""Run the internal mTLS report listener with credentials supplied by file/env."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

from app.logging import setup_logging
from app.persistence.database import NodeIdentityDatabase
from app.persistence.node_identity import NodeIdentityRepository
from app.security.node_certificates import NodeCA
from app.transport.report_listener import ReportListener, server_context


async def run() -> None:
    setup_logging(json_format=True)
    ca = NodeCA(
        await asyncio.to_thread(Path(os.environ["KVM_NODE_CA_CERT_FILE"]).read_bytes),
        await asyncio.to_thread(Path(os.environ["KVM_NODE_CA_KEY_FILE"]).read_bytes),
    )
    database = NodeIdentityDatabase(
        os.environ["KVM_NODE_IDENTITY_DATABASE_URL"],
        role=os.environ.get("KVM_NODE_IDENTITY_ROLE", "kvm_node_identity"),
    )
    listener = ReportListener(
        NodeIdentityRepository(database, ca),
        server_context(
            os.environ["KVM_REPORT_CERT_FILE"],
            os.environ["KVM_REPORT_KEY_FILE"],
            os.environ["KVM_NODE_CA_CERT_FILE"],
        ),
    )
    try:
        async with database.transaction("report-listener-start", uuid4()):
            pass
        await listener.start(
            os.environ.get("KVM_REPORT_HOST", "127.0.0.1"),
            int(os.environ.get("KVM_REPORT_PORT", "9443")),
        )
        await asyncio.Event().wait()
    finally:
        await listener.close()
        await database.close()


if __name__ == "__main__":
    asyncio.run(run())
