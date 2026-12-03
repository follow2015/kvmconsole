"""Run the internal mTLS report and desired-set sync listener."""

import asyncio
import os
import signal
from pathlib import Path
from uuid import uuid4

from app.logging import setup_logging
from app.persistence.database import NodeIdentityDatabase, SystemDatabase
from app.persistence.node_identity import NodeIdentityRepository
from app.persistence.node_sync import NodeSyncRepository
from app.security.node_certificates import NodeCA
from service_entrypoints import build_report_listener


async def run() -> None:
    setup_logging(json_format=True)
    ca = NodeCA(
        await asyncio.to_thread(Path(os.environ["KVM_NODE_CA_CERT_FILE"]).read_bytes),
        await asyncio.to_thread(Path(os.environ["KVM_NODE_CA_KEY_FILE"]).read_bytes),
    )
    identity_db = NodeIdentityDatabase(
        os.environ["KVM_NODE_IDENTITY_DATABASE_URL"],
        role=os.environ.get("KVM_NODE_IDENTITY_ROLE", "kvm_node_identity"),
    )
    system_db = SystemDatabase(
        os.environ["KVM_SYSTEM_DATABASE_URL"],
        role=os.environ.get("KVM_SYSTEM_ROLE"),
    )
    listener, _ = build_report_listener(
        identity=NodeIdentityRepository(
            identity_db,
            ca,
            allow_legacy_server_sans=os.environ.get("KVM_LEGACY_SERVER_SANS") == "1",
        ),
        sync=NodeSyncRepository(system_db),
        certificate_file=os.environ["KVM_REPORT_CERT_FILE"],
        key_file=os.environ["KVM_REPORT_KEY_FILE"],
        ca_file=os.environ["KVM_NODE_CA_CERT_FILE"],
        stale_seconds=int(os.environ.get("KVM_NODE_STALE_SECONDS", "15")),
        sweep_interval=float(os.environ.get("KVM_NODE_SWEEP_INTERVAL", "5")),
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with identity_db.transaction("report-listener-start", uuid4()):
            pass
        async with system_db.transaction("report-listener-start", uuid4()):
            pass
        await listener.start(
            os.environ.get("KVM_REPORT_HOST", "127.0.0.1"),
            int(os.environ.get("KVM_REPORT_PORT", "9443")),
        )
        await stop.wait()
    finally:
        await listener.close()
        await identity_db.close()
        await system_db.close()


if __name__ == "__main__":
    asyncio.run(run())
