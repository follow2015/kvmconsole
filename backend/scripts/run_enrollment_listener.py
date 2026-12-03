"""Run the one-shot node enrollment listener with TLS 1.3 and no client CA."""

import asyncio
import os
import signal
from pathlib import Path
from uuid import uuid4

from app.logging import setup_logging
from app.persistence.database import NodeIdentityDatabase
from app.persistence.node_identity import NodeIdentityRepository
from app.security.node_certificates import NodeCA
from service_entrypoints import build_enrollment_listener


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
    identity = NodeIdentityRepository(
        database,
        ca,
        allow_legacy_server_sans=os.environ.get("KVM_LEGACY_SERVER_SANS") == "1",
    )
    listener, _ = build_enrollment_listener(
        identity=identity,
        certificate_file=os.environ["KVM_ENROLLMENT_CERT_FILE"],
        key_file=os.environ["KVM_ENROLLMENT_KEY_FILE"],
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with database.transaction("enrollment-listener-start", uuid4()):
            pass
        await listener.start(
            os.environ.get("KVM_ENROLLMENT_HOST", "127.0.0.1"),
            int(os.environ.get("KVM_ENROLLMENT_PORT", "9444")),
        )
        await stop.wait()
    finally:
        await listener.close()
        await database.close()


if __name__ == "__main__":
    asyncio.run(run())
