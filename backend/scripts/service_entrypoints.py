"""Shared builders for the internal service entrypoints."""

from __future__ import annotations

import ssl

from app.agent.client import AgentClient
from app.agent.directory import NodeDirectory
from app.persistence.database import SystemDatabase, TenantDatabase
from app.persistence.node_identity import NodeIdentityRepository
from app.persistence.node_sync import NodeSyncRepository
from app.persistence.operations import OperationRepository
from app.transport.enrollment_listener import (
    EnrollmentListener,
    enrollment_context,
)
from app.transport.report_listener import ReportListener, server_context
from app.worker.operation_worker import OperationWorker


def build_enrollment_listener(
    *,
    identity: NodeIdentityRepository,
    certificate_file: str,
    key_file: str,
) -> tuple[EnrollmentListener, ssl.SSLContext]:
    context = enrollment_context(certificate_file, key_file)
    return EnrollmentListener(identity, context), context


def build_report_listener(
    *,
    identity: NodeIdentityRepository,
    sync: NodeSyncRepository,
    certificate_file: str,
    key_file: str,
    ca_file: str,
    stale_seconds: int = 15,
    sweep_interval: float = 5,
) -> tuple[ReportListener, ssl.SSLContext]:
    context = server_context(certificate_file, key_file, ca_file)
    return ReportListener(
        identity,
        context,
        sync=sync,
        stale_seconds=stale_seconds,
        sweep_interval=sweep_interval,
    ), context


def build_operation_worker(
    *,
    tenants: TenantDatabase,
    system: SystemDatabase,
    operations: OperationRepository,
    directory: NodeDirectory,
    client: AgentClient,
    **options: object,
) -> OperationWorker:
    return OperationWorker(
        tenants,
        system,
        operations,
        directory,
        client,
        **options,  # type: ignore[arg-type]
    )
