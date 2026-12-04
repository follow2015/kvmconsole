"""Run the internal operation worker against PostgreSQL and node Agents."""

import asyncio
import os
import signal
from pathlib import Path
from uuid import uuid4

from app.agent.client import AgentClient
from app.config import settings
from app.agent.directory import NodeDirectory
from app.domain.catalog import build_registry
from app.logging import get_logger, setup_logging
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.operations import OperationRepository
from app.worker.faults import FaultPoints
from app.worker.image_fetch import ImageFetchWorker
from app.worker.image_sync import ImageSyncWorker
from service_entrypoints import build_operation_worker


logger = get_logger(__name__)


async def run() -> None:
    setup_logging(json_format=True)
    tenants = TenantDatabase(os.environ["KVM_DATABASE_URL"])
    system = SystemDatabase(
        os.environ["KVM_SYSTEM_DATABASE_URL"],
        role=os.environ.get("KVM_SYSTEM_ROLE"),
    )
    certificate_pem = await asyncio.to_thread(Path(os.environ["KVM_CONTROL_CERT_FILE"]).read_bytes)
    private_key_pem = await asyncio.to_thread(Path(os.environ["KVM_CONTROL_KEY_FILE"]).read_bytes)
    faults = FaultPoints.from_environment()
    if faults is not None:
        logger.warning("FAULT INJECTION ENABLED: %s", sorted(faults.armed))
    client = AgentClient(certificate_pem, private_key_pem)
    operations = OperationRepository(build_registry())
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
        faults=faults,
        reconcile_interval=float(os.environ.get("KVM_WORKER_RECONCILE_INTERVAL", "5")),
        max_per_tenant=int(os.environ.get("KVM_WORKER_MAX_PER_TENANT", "4")),
        cert_file=os.environ["KVM_CONTROL_CERT_FILE"],
        key_file=os.environ["KVM_CONTROL_KEY_FILE"],
        identity_check_interval=float(os.environ.get("KVM_WORKER_IDENTITY_CHECK_INTERVAL", "30")),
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
        images = ImageFetchWorker(
            system,
            default_store_dir=settings.image_store_dir,
            aria2c=settings.aria2c_path,
            max_bytes=settings.image_max_bytes,
        )
        loops = [worker.serve(stop), images.serve(stop)]
        if settings.image_public_base_url and settings.jwt_signing_key:
            sync = ImageSyncWorker(
                system,
                NodeDirectory(system),
                client,
                blob_key=settings.jwt_signing_key.get_secret_value().encode(),
                public_base_url=settings.image_public_base_url,
            )
            loops.append(sync.serve(stop))
        else:
            logger.warning("image sync disabled: KVM_IMAGE_PUBLIC_BASE_URL and JWT key required")
        await asyncio.gather(*loops)
    finally:
        await client.close()
        await tenants.close()
        await system.close()


if __name__ == "__main__":
    asyncio.run(run())
