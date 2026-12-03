"""Node URI certificates. Private keys are generated and retained on the node."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CONTROL_IDENTITIES = frozenset({"worker"})


def node_uri(node_id: UUID) -> str:
    return f"spiffe://kvmconsole/nodes/{node_id}"


def node_dns_name(node_id: UUID) -> str:
    return f"{node_id}.nodes.kvmconsole.internal"


def control_uri(name: str) -> str:
    if name not in CONTROL_IDENTITIES:
        raise ValueError("unknown control-plane identity")
    return f"spiffe://kvmconsole/control/{name}"


class NodeCA:
    def __init__(self, certificate_pem: bytes, private_key_pem: bytes):
        self.certificate = x509.load_pem_x509_certificate(certificate_pem)
        key = serialization.load_pem_private_key(private_key_pem, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
            key.curve, ec.SECP256R1
        ):
            raise ValueError("P-256 CA key required")
        if key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ) != self.certificate.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        ):
            raise ValueError("CA key/certificate mismatch")
        constraints = self.certificate.extensions.get_extension_for_class(
            x509.BasicConstraints
        ).value
        usage = self.certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        if not constraints.ca or not usage.key_cert_sign:
            raise ValueError("signing CA certificate required")
        self._key = key

    def _sign(
        self,
        common_name: str,
        csr_pem: bytes,
        names: list[x509.GeneralName],
        usage: x509.ObjectIdentifier,
        days: int,
    ) -> x509.Certificate:
        if not 7 <= days <= 30:
            raise ValueError("explicit purpose and 7..30 day validity required")
        csr = x509.load_pem_x509_csr(csr_pem)
        key = csr.public_key()
        if (
            not csr.is_signature_valid
            or not isinstance(key, ec.EllipticCurvePublicKey)
            or not isinstance(key.curve, ec.SECP256R1)
        ):
            raise ValueError("valid P-256 CSR required")
        now = datetime.now(UTC)
        if not self.certificate.not_valid_before_utc <= now < self.certificate.not_valid_after_utc:
            raise ValueError("CA is not currently valid")
        expires = min(now + timedelta(days=days), self.certificate.not_valid_after_utc)
        if expires < now + timedelta(days=7):
            raise ValueError("CA expires too soon")
        return (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
            .issuer_name(self.certificate.subject)
            .public_key(key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(expires)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(self._key, hashes.SHA256())
        )

    def issue(self, node_id: UUID, csr_pem: bytes, purpose: str, days: int = 7) -> x509.Certificate:
        if purpose not in {"CLIENT", "SERVER"}:
            raise ValueError("explicit purpose and 7..30 day validity required")
        names: list[x509.GeneralName] = [x509.UniformResourceIdentifier(node_uri(node_id))]
        if purpose == "SERVER":
            names.append(x509.DNSName(node_dns_name(node_id)))
        usage = (
            ExtendedKeyUsageOID.CLIENT_AUTH
            if purpose == "CLIENT"
            else ExtendedKeyUsageOID.SERVER_AUTH
        )
        return self._sign(str(node_id), csr_pem, names, usage, days)

    def issue_control_client(self, name: str, csr_pem: bytes, days: int = 30) -> x509.Certificate:
        if not 7 <= days <= 30:
            raise ValueError("control certificate validity must be 7..30 days")
        names: list[x509.GeneralName] = [x509.UniformResourceIdentifier(control_uri(name))]
        return self._sign(f"control-{name}", csr_pem, names, ExtendedKeyUsageOID.CLIENT_AUTH, days)

    def verify(
        self,
        certificate_pem: bytes,
        expected_node: UUID,
        purpose: str,
        *,
        allow_legacy_server_sans: bool = False,
    ) -> x509.Certificate:
        if purpose not in {"CLIENT", "SERVER"}:
            raise ValueError("explicit certificate purpose required")
        certificate = x509.load_pem_x509_certificate(certificate_pem)
        certificate.verify_directly_issued_by(self.certificate)
        now = datetime.now(UTC)
        if not (
            self.certificate.not_valid_before_utc <= now < self.certificate.not_valid_after_utc
            and certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc
        ):
            raise ValueError("certificate expired or not yet valid")
        alternative_names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        identities = alternative_names.get_values_for_type(x509.UniformResourceIdentifier)
        dns_names = alternative_names.get_values_for_type(x509.DNSName)
        eku = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        expected_eku = (
            ExtendedKeyUsageOID.CLIENT_AUTH
            if purpose == "CLIENT"
            else ExtendedKeyUsageOID.SERVER_AUTH
        )
        expected_dns = [node_dns_name(expected_node)] if purpose == "SERVER" else []
        legacy_server = purpose == "SERVER" and not dns_names and allow_legacy_server_sans
        if (
            identities != [node_uri(expected_node)]
            or (dns_names != expected_dns and not legacy_server)
            or list(eku) != [expected_eku]
            or certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        ):
            raise ValueError("node URI or certificate purpose mismatch")
        return certificate
