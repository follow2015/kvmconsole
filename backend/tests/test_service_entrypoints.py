import importlib.util
import ssl
import sys
from pathlib import Path

from app.agent.client import AgentClient
from app.agent.directory import NodeDirectory
from app.domain.operations import OperationRegistry
from app.persistence.database import NodeIdentityDatabase, SystemDatabase, TenantDatabase
from app.persistence.node_identity import NodeIdentityRepository
from app.persistence.node_sync import NodeSyncRepository
from app.persistence.operations import OperationRepository
from app.transport.enrollment_listener import EnrollmentListener
from app.transport.report_listener import ReportListener
from app.worker.operation_worker import OperationWorker

from tests.node_ca_fixtures import make_ca, write_server_files


def _entrypoints():
    path = Path(__file__).resolve().parents[1] / "scripts" / "service_entrypoints.py"
    spec = importlib.util.spec_from_file_location("service_entrypoints", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_build_enrollment_listener_binds_identity_and_tls13(tmp_path: Path) -> None:
    mod = _entrypoints()
    ca = make_ca()
    cert, key, _ = write_server_files(ca, tmp_path)
    identity = NodeIdentityRepository(
        NodeIdentityDatabase("postgresql+psycopg://u:p@localhost/db"), ca
    )

    listener, context = mod.build_enrollment_listener(
        identity=identity, certificate_file=cert, key_file=key
    )

    assert isinstance(listener, EnrollmentListener)
    assert listener.identity is identity
    assert context.minimum_version is ssl.TLSVersion.TLSv1_3


def test_build_report_listener_enables_sync_endpoint(tmp_path: Path) -> None:
    mod = _entrypoints()
    ca = make_ca()
    cert, key, ca_file = write_server_files(ca, tmp_path)
    identity = NodeIdentityRepository(
        NodeIdentityDatabase("postgresql+psycopg://u:p@localhost/db"), ca
    )
    sync = NodeSyncRepository(SystemDatabase("postgresql+psycopg://u:p@localhost/db"))

    listener, context = mod.build_report_listener(
        identity=identity,
        sync=sync,
        certificate_file=cert,
        key_file=key,
        ca_file=ca_file,
    )

    assert isinstance(listener, ReportListener)
    assert listener.sync is sync
    assert context.minimum_version is ssl.TLSVersion.TLSv1_3


def test_build_operation_worker_binds_repositories_and_agent_client() -> None:
    mod = _entrypoints()
    tenants = TenantDatabase("postgresql+psycopg://u:p@localhost/db")
    system = SystemDatabase("postgresql+psycopg://u:p@localhost/db")
    operations = OperationRepository(OperationRegistry())
    directory = NodeDirectory(system)
    client = AgentClient(b"cert", b"key")

    worker = mod.build_operation_worker(
        tenants=tenants,
        system=system,
        operations=operations,
        directory=directory,
        client=client,
    )

    assert isinstance(worker, OperationWorker)
    assert worker.tenants is tenants
    assert worker.system is system
    assert worker.operations is operations
    assert worker.directory is directory
    assert worker.client is client
