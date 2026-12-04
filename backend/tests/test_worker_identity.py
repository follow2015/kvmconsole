"""Control-certificate rotation helpers and the Worker's global-scan index migration."""

from pathlib import Path

from app.worker.operation_worker import _pair_matches
from tests.node_ca_fixtures import make_ca
from tests.test_worker_e2e import key_and_csr, pem

ROOT = Path(__file__).resolve().parents[1]


def test_half_written_rotation_is_never_installed():
    ca = make_ca()
    old_key, old_csr = key_and_csr()
    new_key, new_csr = key_and_csr()
    old_cert = pem(ca.issue_control_client("worker", old_csr))
    new_cert = pem(ca.issue_control_client("worker", new_csr))
    assert _pair_matches(old_cert, old_key)
    assert _pair_matches(new_cert, new_key)
    assert not _pair_matches(new_cert, old_key)
    assert not _pair_matches(b"not a certificate", new_key)
    assert not _pair_matches(new_cert, b"not a key")


def test_global_scan_index_is_created_exactly_once():
    frozen = (ROOT / "alembic" / "versions" / "0002_instance_operations.py").read_text()
    assert "ix_t_operation_global_state" in frozen
    revision = (ROOT / "alembic" / "versions" / "0006_global_operation_state_index.py").read_text()
    assert 'down_revision = "0005"' in revision
    assert "ix_t_operation_global_state" not in revision.split("depends_on = None", 1)[1]
