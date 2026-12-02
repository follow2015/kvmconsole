from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ExecState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    EXEC_STATE_UNSPECIFIED: _ClassVar[ExecState]
    EXEC_STATE_RUNNING: _ClassVar[ExecState]
    EXEC_STATE_SUCCEEDED: _ClassVar[ExecState]
    EXEC_STATE_FAILED: _ClassVar[ExecState]
    EXEC_STATE_INTERRUPTED: _ClassVar[ExecState]

class ErrorClass(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ERROR_CLASS_UNSPECIFIED: _ClassVar[ErrorClass]
    ERROR_CLASS_PERMANENT: _ClassVar[ErrorClass]
    ERROR_CLASS_TRANSIENT_NO_EFFECT: _ClassVar[ErrorClass]
    ERROR_CLASS_RESULT_UNKNOWN: _ClassVar[ErrorClass]
    ERROR_CLASS_POSTPROCESS_FAILED: _ClassVar[ErrorClass]

class Verdict(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    VERDICT_UNSPECIFIED: _ClassVar[Verdict]
    VERDICT_ACHIEVED: _ClassVar[Verdict]
    VERDICT_NO_EFFECT_STOPPED: _ClassVar[Verdict]
    VERDICT_STILL_RUNNING: _ClassVar[Verdict]
    VERDICT_INDETERMINATE: _ClassVar[Verdict]
EXEC_STATE_UNSPECIFIED: ExecState
EXEC_STATE_RUNNING: ExecState
EXEC_STATE_SUCCEEDED: ExecState
EXEC_STATE_FAILED: ExecState
EXEC_STATE_INTERRUPTED: ExecState
ERROR_CLASS_UNSPECIFIED: ErrorClass
ERROR_CLASS_PERMANENT: ErrorClass
ERROR_CLASS_TRANSIENT_NO_EFFECT: ErrorClass
ERROR_CLASS_RESULT_UNKNOWN: ErrorClass
ERROR_CLASS_POSTPROCESS_FAILED: ErrorClass
VERDICT_UNSPECIFIED: Verdict
VERDICT_ACHIEVED: Verdict
VERDICT_NO_EFFECT_STOPPED: Verdict
VERDICT_STILL_RUNNING: Verdict
VERDICT_INDETERMINATE: Verdict

class ExecuteRequest(_message.Message):
    __slots__ = ("operation_id", "lease_epoch", "operation_type", "contract_version", "request_hash", "instance_id", "payload_json", "wait_ms")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    LEASE_EPOCH_FIELD_NUMBER: _ClassVar[int]
    OPERATION_TYPE_FIELD_NUMBER: _ClassVar[int]
    CONTRACT_VERSION_FIELD_NUMBER: _ClassVar[int]
    REQUEST_HASH_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_JSON_FIELD_NUMBER: _ClassVar[int]
    WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    lease_epoch: int
    operation_type: str
    contract_version: int
    request_hash: str
    instance_id: str
    payload_json: bytes
    wait_ms: int
    def __init__(self, operation_id: _Optional[str] = ..., lease_epoch: _Optional[int] = ..., operation_type: _Optional[str] = ..., contract_version: _Optional[int] = ..., request_hash: _Optional[str] = ..., instance_id: _Optional[str] = ..., payload_json: _Optional[bytes] = ..., wait_ms: _Optional[int] = ...) -> None: ...

class ExecuteReply(_message.Message):
    __slots__ = ("state", "error_class", "result_json", "message")
    STATE_FIELD_NUMBER: _ClassVar[int]
    ERROR_CLASS_FIELD_NUMBER: _ClassVar[int]
    RESULT_JSON_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    state: ExecState
    error_class: ErrorClass
    result_json: bytes
    message: str
    def __init__(self, state: _Optional[_Union[ExecState, str]] = ..., error_class: _Optional[_Union[ErrorClass, str]] = ..., result_json: _Optional[bytes] = ..., message: _Optional[str] = ...) -> None: ...

class ProbeRequest(_message.Message):
    __slots__ = ("operation_id", "operation_type", "probe", "request_hash", "instance_id", "payload_json")
    OPERATION_ID_FIELD_NUMBER: _ClassVar[int]
    OPERATION_TYPE_FIELD_NUMBER: _ClassVar[int]
    PROBE_FIELD_NUMBER: _ClassVar[int]
    REQUEST_HASH_FIELD_NUMBER: _ClassVar[int]
    INSTANCE_ID_FIELD_NUMBER: _ClassVar[int]
    PAYLOAD_JSON_FIELD_NUMBER: _ClassVar[int]
    operation_id: str
    operation_type: str
    probe: str
    request_hash: str
    instance_id: str
    payload_json: bytes
    def __init__(self, operation_id: _Optional[str] = ..., operation_type: _Optional[str] = ..., probe: _Optional[str] = ..., request_hash: _Optional[str] = ..., instance_id: _Optional[str] = ..., payload_json: _Optional[bytes] = ...) -> None: ...

class ProbeReply(_message.Message):
    __slots__ = ("verdict", "evidence")
    VERDICT_FIELD_NUMBER: _ClassVar[int]
    EVIDENCE_FIELD_NUMBER: _ClassVar[int]
    verdict: Verdict
    evidence: str
    def __init__(self, verdict: _Optional[_Union[Verdict, str]] = ..., evidence: _Optional[str] = ...) -> None: ...
