"""Node URI certificates. Private keys are generated and retained on the node."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def node_uri(node_id: UUID) -> str:
    return f"spiffe://kvmconsole/nodes/{node_id}"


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

    def issue(self, node_id: UUID, csr_pem: bytes, purpose: str, days: int = 7) -> x509.Certificate:
        if purpose not in {"CLIENT", "SERVER"} or not 7 <= days <= 30:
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
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(node_id))]))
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
            .add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier(node_uri(node_id))]),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage(
                    [
                        ExtendedKeyUsageOID.CLIENT_AUTH
                        if purpose == "CLIENT"
                        else ExtendedKeyUsageOID.SERVER_AUTH
                    ]
                ),
                critical=False,
            )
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

    def verify(self, certificate_pem: bytes, expected_node: UUID, purpose: str) -> x509.Certificate:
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
        identities = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.UniformResourceIdentifier)
        eku = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        expected_eku = (
            ExtendedKeyUsageOID.CLIENT_AUTH
            if purpose == "CLIENT"
            else ExtendedKeyUsageOID.SERVER_AUTH
        )
        if (
            identities != [node_uri(expected_node)]
            or list(eku) != [expected_eku]
            or certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        ):
            raise ValueError("node URI or certificate purpose mismatch")
        return certificate
