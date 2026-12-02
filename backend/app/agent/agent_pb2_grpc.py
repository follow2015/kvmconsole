"""Client and server classes corresponding to protobuf-defined services."""
import grpc
import warnings

from app.agent import agent_pb2 as agent_dot_v1_dot_agent__pb2

GRPC_GENERATED_VERSION = '1.86.0'
GRPC_VERSION = grpc.__version__
_version_not_supported = False

try:
    from grpc._utilities import first_version_is_lower
    _version_not_supported = first_version_is_lower(GRPC_VERSION, GRPC_GENERATED_VERSION)
except ImportError:
    _version_not_supported = True

if _version_not_supported:
    raise RuntimeError(
        f'The grpc package installed is at version {GRPC_VERSION},'
        + ' but the generated code in agent/v1/agent_pb2_grpc.py depends on'
        + f' grpcio>={GRPC_GENERATED_VERSION}.'
        + f' Please upgrade your grpc module to grpcio>={GRPC_GENERATED_VERSION}'
        + f' or downgrade your generated code using grpcio-tools<={GRPC_VERSION}.'
    )


class AgentCommandStub:

    def __init__(self, channel):
        self.Execute = channel.unary_unary(
                '/kvm.agent.v1.AgentCommand/Execute',
                request_serializer=agent_dot_v1_dot_agent__pb2.ExecuteRequest.SerializeToString,
                response_deserializer=agent_dot_v1_dot_agent__pb2.ExecuteReply.FromString,
                _registered_method=True)
        self.Probe = channel.unary_unary(
                '/kvm.agent.v1.AgentCommand/Probe',
                request_serializer=agent_dot_v1_dot_agent__pb2.ProbeRequest.SerializeToString,
                response_deserializer=agent_dot_v1_dot_agent__pb2.ProbeReply.FromString,
                _registered_method=True)


class AgentCommandServicer:

    def Execute(self, request, context):
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details('Method not implemented!')
        raise NotImplementedError('Method not implemented!')

    def Probe(self, request, context):
        context.set_code(grpc.StatusCode.UNIMPLEMENTED)
        context.set_details('Method not implemented!')
        raise NotImplementedError('Method not implemented!')


def add_AgentCommandServicer_to_server(servicer, server):
    rpc_method_handlers = {
            'Execute': grpc.unary_unary_rpc_method_handler(
                    servicer.Execute,
                    request_deserializer=agent_dot_v1_dot_agent__pb2.ExecuteRequest.FromString,
                    response_serializer=agent_dot_v1_dot_agent__pb2.ExecuteReply.SerializeToString,
            ),
            'Probe': grpc.unary_unary_rpc_method_handler(
                    servicer.Probe,
                    request_deserializer=agent_dot_v1_dot_agent__pb2.ProbeRequest.FromString,
                    response_serializer=agent_dot_v1_dot_agent__pb2.ProbeReply.SerializeToString,
            ),
    }
    generic_handler = grpc.method_handlers_generic_handler(
            'kvm.agent.v1.AgentCommand', rpc_method_handlers)
    server.add_generic_rpc_handlers((generic_handler,))
    server.add_registered_method_handlers('kvm.agent.v1.AgentCommand', rpc_method_handlers)


class AgentCommand:

    @staticmethod
    def Execute(request,
            target,
            options=(),
            channel_credentials=None,
            call_credentials=None,
            insecure=False,
            compression=None,
            wait_for_ready=None,
            timeout=None,
            metadata=None):
        return grpc.experimental.unary_unary(
            request,
            target,
            '/kvm.agent.v1.AgentCommand/Execute',
            agent_dot_v1_dot_agent__pb2.ExecuteRequest.SerializeToString,
            agent_dot_v1_dot_agent__pb2.ExecuteReply.FromString,
            options,
            channel_credentials,
            insecure,
            call_credentials,
            compression,
            wait_for_ready,
            timeout,
            metadata,
            _registered_method=True)

    @staticmethod
    def Probe(request,
            target,
            options=(),
            channel_credentials=None,
            call_credentials=None,
            insecure=False,
            compression=None,
            wait_for_ready=None,
            timeout=None,
            metadata=None):
        return grpc.experimental.unary_unary(
            request,
            target,
            '/kvm.agent.v1.AgentCommand/Probe',
            agent_dot_v1_dot_agent__pb2.ProbeRequest.SerializeToString,
            agent_dot_v1_dot_agent__pb2.ProbeReply.FromString,
            options,
            channel_credentials,
            insecure,
            call_credentials,
            compression,
            wait_for_ready,
            timeout,
            metadata,
            _registered_method=True)
