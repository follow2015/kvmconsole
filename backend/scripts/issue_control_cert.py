#!/usr/bin/env python3
"""Issue (or renew) the control-plane client certificate the Worker presents to Agents."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.security.node_certificates import NodeCA


def _write_atomic(path: Path, payload: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def issue(
    *,
    ca_cert: bytes,
    ca_key: bytes,
    name: str,
    days: int,
    cert_path: Path,
    key_path: Path,
) -> None:
    if not 7 <= days <= 30:
        raise ValueError("certificate validity must be 7..30 days (NodeCA bound)")
    ca = NodeCA(ca_cert, ca_key)
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"control-{name}")]))
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    certificate = ca.issue_control_client(name, csr, days=days)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _write_atomic(cert_path, certificate.public_bytes(serialization.Encoding.PEM), 0o644)
    _write_atomic(key_path, key_pem, 0o600)
    until = certificate.not_valid_after_utc
    print(f"issued control client '{name}' valid until {until.isoformat()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca-cert", required=True, type=Path)
    parser.add_argument("--ca-key", required=True, type=Path)
    parser.add_argument("--name", default="worker")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--cert", required=True, type=Path)
    parser.add_argument("--key", required=True, type=Path)
    args = parser.parse_args(argv)
    issue(
        ca_cert=args.ca_cert.read_bytes(),
        ca_key=args.ca_key.read_bytes(),
        name=args.name,
        days=args.days,
        cert_path=args.cert,
        key_path=args.key,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
