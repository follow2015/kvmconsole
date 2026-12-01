"""Fail-closed operation registration and deterministic request identity."""

from uuid import uuid4

import pytest

from app.domain.operations import (
    Actor,
    OperationContract,
    OperationRegistry,
    RecoveryPolicy,
    fingerprint,
)

pytestmark = pytest.mark.smoke


@pytest.mark.parametrize(
    "changes",
    [
        {"probe": ""},
        {"version": 0},
        {"recovery_policy": "REPLAYABLE"},
        {"fencing_scope": ()},
        {"fencing_scope": ("DISK",)},
        {"type": ""},
    ],
)
def test_incomplete_contract_rejected(changes):
    values = {
        "type": "REBOOT",
        "version": 1,
        "probe": "kvm.probe",
        "recovery_policy": RecoveryPolicy.REPLAYABLE,
        "fencing_scope": ("INSTANCE",),
    }
    with pytest.raises(ValueError):
        OperationContract(**(values | changes))


def test_registry_rejects_unknown_and_duplicate_types():
    contract = OperationContract("REBOOT", 1, "kvm.probe", RecoveryPolicy.REPLAYABLE, ("INSTANCE",))
    registry = OperationRegistry((contract,))
    assert registry.get("REBOOT") == contract
    with pytest.raises(ValueError, match="duplicate"):
        OperationRegistry((contract, contract))
    with pytest.raises(ValueError, match="CAPABILITY_UNAVAILABLE"):
        registry.get("UNIMPLEMENTED")


def test_fingerprint_has_stable_keys_and_rejects_non_json_numbers():
    assert fingerprint({"a": 1, "b": {"c": 2}}) == fingerprint({"b": {"c": 2}, "a": 1})
    assert fingerprint({"a": 1}) != fingerprint({"a": 2})
    with pytest.raises(ValueError, match="JSON"):
        fingerprint({"a": float("nan")})


def test_actor_requires_authenticated_context():
    with pytest.raises(ValueError, match="authenticated"):
        Actor(uuid4(), "", uuid4())
