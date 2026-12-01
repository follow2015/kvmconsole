"""Fail-closed registration and stable request fingerprints."""

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class Conflict(ValueError):
    pass


class RecoveryPolicy(StrEnum):
    REPLAYABLE = "REPLAYABLE"
    CONFIRM_ONLY = "CONFIRM_ONLY"
    MANUAL = "MANUAL"


class ErrorClass(StrEnum):
    PERMANENT = "PERMANENT"
    TRANSIENT_NO_EFFECT = "TRANSIENT_NO_EFFECT"
    RESULT_UNKNOWN = "RESULT_UNKNOWN"
    POSTPROCESS_FAILED = "POSTPROCESS_FAILED"


@dataclass(frozen=True)
class Actor:

    tenant_id: UUID
    subject: str
    trace_id: UUID

    def __post_init__(self):
        if (
            not isinstance(self.tenant_id, UUID)
            or not self.subject
            or not isinstance(self.trace_id, UUID)
        ):
            raise ValueError("authenticated tenant, subject and trace required")


@dataclass(frozen=True)
class OperationContract:
    type: str
    version: int
    probe: str
    recovery_policy: RecoveryPolicy
    fencing_scope: tuple[str, ...]

    def __post_init__(self):
        if not self.type or self.version < 1 or not self.probe:
            raise ValueError("type, version and probe are required")
        if not isinstance(self.recovery_policy, RecoveryPolicy):
            raise ValueError("explicit recovery policy required")
        if self.fencing_scope != ("INSTANCE",):
            raise ValueError("only INSTANCE fencing is implemented")


class OperationRegistry:
    def __init__(self, contracts: tuple[OperationContract, ...] = ()):
        self._contracts = {}
        for contract in contracts:
            if contract.type in self._contracts:
                raise ValueError("duplicate operation contract")
            self._contracts[contract.type] = contract

    def get(self, operation_type: str) -> OperationContract:
        try:
            return self._contracts[operation_type]
        except KeyError as exc:
            raise ValueError("CAPABILITY_UNAVAILABLE: operation is not registered") from exc


def fingerprint(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
