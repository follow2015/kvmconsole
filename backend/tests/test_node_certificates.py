"""Certificate identity and purpose validation, not a claim of live mTLS integration."""

from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from app.security.node_certificates import node_uri
from tests.node_ca_fixtures import make_ca, make_csr

pytestmark = pytest.mark.smoke


def test_csr_extensions_never_control_identity_or_ca_capability():
    ca = make_ca()
    node = uuid4()
    cert = ca.issue(node, make_csr(malicious=True), "CLIENT")
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    assert cert.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.UniformResourceIdentifier) == [node_uri(node)]
    assert list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.CLIENT_AUTH
    ]
    pem = cert.public_bytes(serialization.Encoding.PEM)
    assert ca.verify(pem, node, "CLIENT") == cert
    with pytest.raises(ValueError, match="purpose"):
        ca.verify(pem, node, "SERVER")
    with pytest.raises(ValueError, match="URI"):
        ca.verify(pem, uuid4(), "CLIENT")
    with pytest.raises(InvalidSignature):
        make_ca().verify(pem, node, "CLIENT")


@pytest.mark.parametrize(("purpose", "days"), [("CLIENT", 1), ("SERVER", 31), ("BOTH", 7)])
def test_invalid_lifetimes_and_purpose_rejected(purpose, days):
    with pytest.raises(ValueError):
        make_ca().issue(uuid4(), make_csr(), purpose, days)
