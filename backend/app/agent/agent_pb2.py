# -*- coding: utf-8 -*-
"""Generated protocol buffer code."""
from google.protobuf import descriptor as _descriptor
from google.protobuf import descriptor_pool as _descriptor_pool
from google.protobuf import runtime_version as _runtime_version
from google.protobuf import symbol_database as _symbol_database
from google.protobuf.internal import builder as _builder
_runtime_version.ValidateProtobufRuntimeVersion(
    _runtime_version.Domain.PUBLIC,
    7,
    35,
    1,
    '',
    'agent/v1/agent.proto'
)

_sym_db = _symbol_database.Default()




DESCRIPTOR = _descriptor_pool.Default().AddSerializedFile(b'\n\x14\x61gent/v1/agent.proto\x12\x0ckvm.agent.v1\"\xbf\x01\n\x0e\x45xecuteRequest\x12\x14\n\x0coperation_id\x18\x01 \x01(\t\x12\x13\n\x0blease_epoch\x18\x02 \x01(\x03\x12\x16\n\x0eoperation_type\x18\x03 \x01(\t\x12\x18\n\x10\x63ontract_version\x18\x04 \x01(\x05\x12\x14\n\x0crequest_hash\x18\x05 \x01(\t\x12\x13\n\x0binstance_id\x18\x06 \x01(\t\x12\x14\n\x0cpayload_json\x18\x07 \x01(\x0c\x12\x0f\n\x07wait_ms\x18\x08 \x01(\x05\"\x8b\x01\n\x0c\x45xecuteReply\x12&\n\x05state\x18\x01 \x01(\x0e\x32\x17.kvm.agent.v1.ExecState\x12-\n\x0b\x65rror_class\x18\x02 \x01(\x0e\x32\x18.kvm.agent.v1.ErrorClass\x12\x13\n\x0bresult_json\x18\x03 \x01(\x0c\x12\x0f\n\x07message\x18\x04 \x01(\t\"\x8c\x01\n\x0cProbeRequest\x12\x14\n\x0coperation_id\x18\x01 \x01(\t\x12\x16\n\x0eoperation_type\x18\x02 \x01(\t\x12\r\n\x05probe\x18\x03 \x01(\t\x12\x14\n\x0crequest_hash\x18\x04 \x01(\t\x12\x13\n\x0binstance_id\x18\x05 \x01(\t\x12\x14\n\x0cpayload_json\x18\x06 \x01(\x0c\"F\n\nProbeReply\x12&\n\x07verdict\x18\x01 \x01(\x0e\x32\x15.kvm.agent.v1.Verdict\x12\x10\n\x08\x65vidence\x18\x02 \x01(\t*\x8c\x01\n\tExecState\x12\x1a\n\x16\x45XEC_STATE_UNSPECIFIED\x10\x00\x12\x16\n\x12\x45XEC_STATE_RUNNING\x10\x01\x12\x18\n\x14\x45XEC_STATE_SUCCEEDED\x10\x02\x12\x15\n\x11\x45XEC_STATE_FAILED\x10\x03\x12\x1a\n\x16\x45XEC_STATE_INTERRUPTED\x10\x04*\xad\x01\n\nErrorClass\x12\x1b\n\x17\x45RROR_CLASS_UNSPECIFIED\x10\x00\x12\x19\n\x15\x45RROR_CLASS_PERMANENT\x10\x01\x12#\n\x1f\x45RROR_CLASS_TRANSIENT_NO_EFFECT\x10\x02\x12\x1e\n\x1a\x45RROR_CLASS_RESULT_UNKNOWN\x10\x03\x12\"\n\x1e\x45RROR_CLASS_POSTPROCESS_FAILED\x10\x04*\x8d\x01\n\x07Verdict\x12\x17\n\x13VERDICT_UNSPECIFIED\x10\x00\x12\x14\n\x10VERDICT_ACHIEVED\x10\x01\x12\x1d\n\x19VERDICT_NO_EFFECT_STOPPED\x10\x02\x12\x19\n\x15VERDICT_STILL_RUNNING\x10\x03\x12\x19\n\x15VERDICT_INDETERMINATE\x10\x04\x32\x92\x01\n\x0c\x41gentCommand\x12\x43\n\x07\x45xecute\x12\x1c.kvm.agent.v1.ExecuteRequest\x1a\x1a.kvm.agent.v1.ExecuteReply\x12=\n\x05Probe\x12\x1a.kvm.agent.v1.ProbeRequest\x1a\x18.kvm.agent.v1.ProbeReplyB!Z\x1fkvmconsole/agent/internal/pb;pbb\x06proto3')

_globals = globals()
_builder.BuildMessageAndEnumDescriptors(DESCRIPTOR, _globals)
_builder.BuildTopDescriptorsAndMessages(DESCRIPTOR, 'agent.v1.agent_pb2', _globals)
if not _descriptor._USE_C_DESCRIPTORS:
  _globals['DESCRIPTOR']._loaded_options = None
  _globals['DESCRIPTOR']._serialized_options = b'Z\037kvmconsole/agent/internal/pb;pb'
  _globals['_EXECSTATE']._serialized_start=590
  _globals['_EXECSTATE']._serialized_end=730
  _globals['_ERRORCLASS']._serialized_start=733
  _globals['_ERRORCLASS']._serialized_end=906
  _globals['_VERDICT']._serialized_start=909
  _globals['_VERDICT']._serialized_end=1050
  _globals['_EXECUTEREQUEST']._serialized_start=39
  _globals['_EXECUTEREQUEST']._serialized_end=230
  _globals['_EXECUTEREPLY']._serialized_start=233
  _globals['_EXECUTEREPLY']._serialized_end=372
  _globals['_PROBEREQUEST']._serialized_start=375
  _globals['_PROBEREQUEST']._serialized_end=515
  _globals['_PROBEREPLY']._serialized_start=517
  _globals['_PROBEREPLY']._serialized_end=587
  _globals['_AGENTCOMMAND']._serialized_start=1053
  _globals['_AGENTCOMMAND']._serialized_end=1199
