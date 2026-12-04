"""Operation types the control plane may dispatch; unlisted types stay unregistered (fail-closed)."""

from app.domain.operations import OperationContract, OperationRegistry, RecoveryPolicy

POWER = "instance.power_state"
JOURNAL = "instance.operation_journal"
PROVISIONED = "instance.provisioned"

CONTRACTS = (
    OperationContract("INSTANCE_START", 1, POWER, RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),
    OperationContract("INSTANCE_STOP", 1, POWER, RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),
    OperationContract("INSTANCE_CREATE", 1, PROVISIONED, RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),
    OperationContract("INSTANCE_DELETE", 1, PROVISIONED, RecoveryPolicy.REPLAYABLE, ("INSTANCE",)),
    OperationContract("INSTANCE_REBOOT", 1, JOURNAL, RecoveryPolicy.CONFIRM_ONLY, ("INSTANCE",)),
)


def build_registry() -> OperationRegistry:
    return OperationRegistry(CONTRACTS)
