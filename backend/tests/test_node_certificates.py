"""Certificate identity and purpose validation, not a claim of live mTLS integration."""

from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from app.security.node_certificates import control_uri, node_dns_name, node_uri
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


def test_server_certificate_carries_verifiable_dns_name_and_client_does_not():
    ca = make_ca()
    node = uuid4()
    server = ca.issue(node, make_csr(), "SERVER")
    names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == [node_dns_name(node)]
    assert names.get_values_for_type(x509.UniformResourceIdentifier) == [node_uri(node)]
    assert ca.verify(server.public_bytes(serialization.Encoding.PEM), node, "SERVER") == server
    client = ca.issue(node, make_csr(), "CLIENT")
    assert (
        client.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName)
        == []
    )


def test_unexpected_or_foreign_dns_names_are_rejected_on_verify():
    ca = make_ca()
    node, other = uuid4(), uuid4()
    uri = x509.UniformResourceIdentifier(node_uri(node))
    foreign_dns = ca._sign(
        str(node),
        make_csr(),
        [uri, x509.DNSName(node_dns_name(other))],
        ExtendedKeyUsageOID.SERVER_AUTH,
        7,
    )
    extra_dns_on_client = ca._sign(
        str(node),
        make_csr(),
        [uri, x509.DNSName(node_dns_name(node))],
        ExtendedKeyUsageOID.CLIENT_AUTH,
        7,
    )
    no_dns_server = ca._sign(str(node), make_csr(), [uri], ExtendedKeyUsageOID.SERVER_AUTH, 7)
    for certificate, purpose in (
        (foreign_dns, "SERVER"),
        (extra_dns_on_client, "CLIENT"),
        (no_dns_server, "SERVER"),
    ):
        with pytest.raises(ValueError, match="mismatch"):
            ca.verify(certificate.public_bytes(serialization.Encoding.PEM), node, purpose)


def test_legacy_server_sans_is_opt_in_only():
    ca = make_ca()
    node = uuid4()
    legacy = ca._sign(
        str(node),
        make_csr(),
        [x509.UniformResourceIdentifier(node_uri(node))],
        ExtendedKeyUsageOID.SERVER_AUTH,
        7,
    )
    pem = legacy.public_bytes(serialization.Encoding.PEM)
    with pytest.raises(ValueError, match="mismatch"):
        ca.verify(pem, node, "SERVER")
    assert ca.verify(pem, node, "SERVER", allow_legacy_server_sans=True) == legacy


def test_control_client_certificate_is_not_a_node_identity():
    ca = make_ca()
    certificate = ca.issue_control_client("worker", make_csr())
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.UniformResourceIdentifier) == [control_uri("worker")]
    assert list(certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.CLIENT_AUTH
    ]
    with pytest.raises(ValueError, match="mismatch"):
        ca.verify(certificate.public_bytes(serialization.Encoding.PEM), uuid4(), "CLIENT")
    with pytest.raises(ValueError, match="unknown control-plane identity"):
        ca.issue_control_client("operator", make_csr())
    with pytest.raises(ValueError):
        ca.issue_control_client("worker", make_csr(), days=1)
