// Package server adapts the transport-independent executor to the generated gRPC service.
//
// The gRPC adapter is generated-code dependent (`make gen-pb`) and is compiled by the
// production build; test-host.example.com runs `go build`, `go vet` and `go test -race` over it.
package server

import (
	"context"
	"errors"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"kvmconsole/agent/internal/executor"
	"kvmconsole/agent/internal/pb"
)

const maxWait = 30 * time.Second

type Service struct {
	pb.UnimplementedAgentCommandServer
	Exec *executor.Executor
}

func (s *Service) Execute(ctx context.Context, req *pb.ExecuteRequest) (*pb.ExecuteReply, error) {
	wait := time.Duration(req.GetWaitMs()) * time.Millisecond
	if wait < 0 || wait > maxWait {
		wait = maxWait
	}
	reply, err := s.Exec.Execute(ctx, executor.ExecuteRequest{
		OperationID: req.GetOperationId(),
		LeaseEpoch:  req.GetLeaseEpoch(),
		Type:        req.GetOperationType(),
		RequestHash: req.GetRequestHash(),
		InstanceID:  req.GetInstanceId(),
		Payload:     req.GetPayloadJson(),
		Wait:        wait,
	})
	switch {
	case errors.Is(err, executor.ErrHashMismatch), errors.Is(err, executor.ErrStaleEpoch):
		return nil, status.Error(codes.FailedPrecondition, err.Error())
	case errors.Is(err, executor.ErrUnsupported):
		return nil, status.Error(codes.Unimplemented, err.Error())
	case err != nil:
		return nil, status.Error(codes.Internal, "journal unavailable")
	}
	return &pb.ExecuteReply{
		State:      state(reply.State),
		ErrorClass: pb.ErrorClass(reply.ErrorClass),
		ResultJson: reply.Result,
		Message:    reply.Message,
	}, nil
}

func (s *Service) Probe(ctx context.Context, req *pb.ProbeRequest) (*pb.ProbeReply, error) {
	reply := s.Exec.Probe(ctx, executor.ProbeRequest{
		OperationID: req.GetOperationId(),
		RequestHash: req.GetRequestHash(),
	})
	return &pb.ProbeReply{Verdict: pb.Verdict(reply.Verdict), Evidence: reply.Evidence}, nil
}
