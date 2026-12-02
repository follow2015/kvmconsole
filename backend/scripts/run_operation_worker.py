"""Run the internal operation worker against PostgreSQL and node Agents."""

import asyncio
import os
import signal
from pathlib import Path
from uuid import uuid4

from app.agent.client import AgentClient
from app.agent.directory import NodeDirectory
from app.domain.operations import OperationContract, OperationRegistry, RecoveryPolicy
from app.logging import setup_logging
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.operations import OperationRepository
from service_entrypoints import build_operation_worker


def _registry() -> OperationRegistry:
    return OperationRegistry(
        (
            OperationContract(
                "INSTANCE_START", 1, "POWER", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)
            ),
            OperationContract(
                "INSTANCE_STOP", 1, "POWER", RecoveryPolicy.REPLAYABLE, ("INSTANCE",)
            ),
            OperationContract(
                "INSTANCE_REBOOT", 1, "POWER", RecoveryPolicy.CONFIRM_ONLY, ("INSTANCE",)
            ),
        )
    )


async def run() -> None:
    setup_logging(json_format=True)
    tenants = TenantDatabase(os.environ["KVM_DATABASE_URL"])
    system = SystemDatabase(
        os.environ["KVM_SYSTEM_DATABASE_URL"],
        role=os.environ.get("KVM_SYSTEM_ROLE"),
    )
    certificate_pem = await asyncio.to_thread(Path(os.environ["KVM_CONTROL_CERT_FILE"]).read_bytes)
    private_key_pem = await asyncio.to_thread(Path(os.environ["KVM_CONTROL_KEY_FILE"]).read_bytes)
    client = AgentClient(certificate_pem, private_key_pem)
    operations = OperationRepository(_registry())
    worker = build_operation_worker(
        tenants=tenants,
        system=system,
        operations=operations,
        directory=NodeDirectory(system),
        client=client,
        lease_seconds=int(os.environ.get("KVM_WORKER_LEASE_SECONDS", "30")),
        wait_seconds=float(os.environ.get("KVM_WORKER_WAIT_SECONDS", "5")),
        max_run_seconds=float(os.environ.get("KVM_WORKER_MAX_RUN_SECONDS", "3600")),
        unreachable_seconds=float(os.environ.get("KVM_WORKER_UNREACHABLE_SECONDS", "120")),
        poll_seconds=float(os.environ.get("KVM_WORKER_POLL_SECONDS", "1")),
        max_concurrency=int(os.environ.get("KVM_WORKER_MAX_CONCURRENCY", "16")),
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with tenants.transaction("worker-start", uuid4()):
            pass
        async with system.transaction("worker-start", uuid4()):
            pass
        await worker.serve(stop)
    finally:
        await client.close()
        await tenants.close()
        await system.close()


if __name__ == "__main__":
    asyncio.run(run())
