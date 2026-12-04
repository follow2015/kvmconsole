// Package executor implements the Agent command semantics independent of the RPC transport:
// idempotent on (operation_id, request_hash), detached execution, journaled results and
// read-only probes. Unclassified failures are RESULT_UNKNOWN; an absent provider fails closed.
package executor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"

	"kvmconsole/agent/internal/journal"
)

// Values mirror proto/agent/v1/agent.proto.
type ErrorClass int32

const (
	ClassNone              ErrorClass = 0
	ClassPermanent         ErrorClass = 1
	ClassTransientNoEffect ErrorClass = 2
	ClassResultUnknown     ErrorClass = 3
	ClassPostprocessFailed ErrorClass = 4
)

type Verdict int32

const (
	VerdictAchieved        Verdict = 1
	VerdictNoEffectStopped Verdict = 2
	VerdictStillRunning    Verdict = 3
	VerdictIndeterminate   Verdict = 4
)

var (
	ErrHashMismatch = errors.New("request hash mismatch")
	ErrStaleEpoch   = errors.New("stale lease epoch")
	ErrUnsupported  = errors.New("operation type not supported by this agent")
)

// ClassifiedError lets a provider state what it knows about the effect of a failure.
type ClassifiedError struct {
	Class ErrorClass
	Msg   string
}

func (e *ClassifiedError) Error() string { return e.Msg }

// Provider performs the hypervisor work. Implementations must be safe for concurrent use.
type Provider interface {
	Run(ctx context.Context, opType, instanceID string, payload []byte) (json.RawMessage, error)
	PowerState(ctx context.Context, instanceID string) (string, error)
	// Exists reports whether the hypervisor currently defines the instance (read-only).
	Exists(ctx context.Context, instanceID string) (bool, error)
}

// Spec describes one supported operation type.
type Spec struct {
	// Replayable operations may be executed again after an interrupted attempt.
	Replayable bool
	// TargetPower, when set, lets probes confirm the effect from the hypervisor.
	TargetPower string
	// Presence ("present" or "absent"), when set, lets probes confirm the effect of operations
	// that create or remove the instance itself.
	Presence string
}

type ExecuteRequest struct {
	OperationID string
	LeaseEpoch  int64
	Type        string
	RequestHash string
	InstanceID  string
	Payload     []byte
	Wait        time.Duration
}

type Reply struct {
	State      journal.State
	ErrorClass ErrorClass
	Result     json.RawMessage
	Message    string
}

type ProbeRequest struct {
	OperationID string
	RequestHash string
}

type ProbeReply struct {
	Verdict  Verdict
	Evidence string
}

type Executor struct {
	journal  *journal.Journal
	provider Provider
	specs    map[string]Spec
	base     context.Context
	mu       sync.Mutex
	done     map[string]chan struct{}
}

// New binds execution to base: cancelling it (shutdown) stops detached work, but RPC deadlines never do.
func New(base context.Context, j *journal.Journal, p Provider, specs map[string]Spec) *Executor {
	if p == nil {
		p = unavailable{}
	}
	return &Executor{journal: j, provider: p, specs: specs, base: base, done: map[string]chan struct{}{}}
}

type unavailable struct{}

func (unavailable) Run(context.Context, string, string, []byte) (json.RawMessage, error) {
	return nil, &ClassifiedError{ClassTransientNoEffect, "hypervisor provider unavailable"}
}

func (unavailable) PowerState(context.Context, string) (string, error) {
	return "", errors.New("hypervisor provider unavailable")
}

func (unavailable) Exists(context.Context, string) (bool, error) {
	return false, errors.New("hypervisor provider unavailable")
}

func reply(r journal.Record) Reply {
	return Reply{State: r.State, ErrorClass: ErrorClass(r.ErrorClass), Result: r.Result, Message: r.Message}
}

// Execute starts the operation or returns its journaled state; it waits at most req.Wait.
func (e *Executor) Execute(ctx context.Context, req ExecuteRequest) (Reply, error) {
	spec, ok := e.specs[req.Type]
	if !ok {
		return Reply{}, ErrUnsupported
	}
	e.mu.Lock()
	record, exists := e.journal.Get(req.OperationID)
	if exists {
		if record.Hash != req.RequestHash {
			e.mu.Unlock()
			return Reply{}, ErrHashMismatch
		}
		if req.LeaseEpoch < record.Epoch {
			e.mu.Unlock()
			return Reply{}, ErrStaleEpoch
		}
		newer := req.LeaseEpoch > record.Epoch
		noEffect := record.State == journal.Failed && ErrorClass(record.ErrorClass) == ClassTransientNoEffect
		interruptedReplay := record.State == journal.Interrupted && spec.Replayable
		if newer && (noEffect || interruptedReplay) {
			exists = false
		}
	}
	if !exists {
		record = journal.Record{
			Hash: req.RequestHash, Epoch: req.LeaseEpoch, Type: req.Type,
			InstanceID: req.InstanceID, State: journal.Running,
		}
		if err := e.journal.Put(req.OperationID, record); err != nil {
			e.mu.Unlock()
			return Reply{}, fmt.Errorf("journal: %w", err)
		}
		finished := make(chan struct{})
		e.done[req.OperationID] = finished
		go e.run(req, finished)
	}
	finished := e.done[req.OperationID]
	e.mu.Unlock()

	if record.State == journal.Running && finished != nil {
		timer := time.NewTimer(req.Wait)
		defer timer.Stop()
		select {
		case <-finished:
		case <-timer.C:
		case <-ctx.Done():
		}
	}
	current, _ := e.journal.Get(req.OperationID)
	return reply(current), nil
}

func (e *Executor) run(req ExecuteRequest, finished chan struct{}) {
	defer close(finished)
	record, _ := e.journal.Get(req.OperationID)
	func() {
		defer func() {
			if r := recover(); r != nil {
				record.State, record.ErrorClass = journal.Failed, int32(ClassResultUnknown)
				record.Message = fmt.Sprintf("provider panic: %v", r)
			}
		}()
		result, err := e.provider.Run(e.base, req.Type, req.InstanceID, req.Payload)
		var classified *ClassifiedError
		switch {
		case err == nil:
			record.State, record.Result = journal.Succeeded, result
		case errors.As(err, &classified):
			record.State, record.ErrorClass, record.Message = journal.Failed, int32(classified.Class), classified.Msg
		default:
			record.State, record.ErrorClass, record.Message = journal.Failed, int32(ClassResultUnknown), err.Error()
		}
	}()
	if err := e.journal.Put(req.OperationID, record); err != nil {
		// The outcome could not be made durable; leave RUNNING in memory so a restart reports INTERRUPTED.
		return
	}
}

// Probe never mutates anything.
func (e *Executor) Probe(ctx context.Context, req ProbeRequest) ProbeReply {
	record, ok := e.journal.Get(req.OperationID)
	switch {
	case !ok:
		return ProbeReply{VerdictNoEffectStopped, "no journal record for operation"}
	case record.Hash != req.RequestHash:
		return ProbeReply{VerdictIndeterminate, "journal holds a different request for this operation"}
	case record.State == journal.Running:
		return ProbeReply{VerdictStillRunning, "executing"}
	case record.State == journal.Succeeded:
		return ProbeReply{VerdictAchieved, "journal: succeeded"}
	case record.State == journal.Failed && ErrorClass(record.ErrorClass) == ClassTransientNoEffect:
		return ProbeReply{VerdictNoEffectStopped, "journal: failed without effect"}
	}
	spec := e.specs[record.Type]
	if spec.TargetPower != "" {
		if power, err := e.provider.PowerState(ctx, record.InstanceID); err == nil && power == spec.TargetPower {
			return ProbeReply{VerdictAchieved, "hypervisor power=" + power}
		}
	}
	if spec.Presence != "" {
		if exists, err := e.provider.Exists(ctx, record.InstanceID); err == nil && exists == (spec.Presence == "present") {
			return ProbeReply{VerdictAchieved, "hypervisor instance " + spec.Presence}
		}
	}
	if record.State == journal.Interrupted && spec.Replayable {
		// A restart cut the attempt short and the target state is not reached; replaying an
		// idempotent operation is safe, so the Worker may retry without operator involvement.
		return ProbeReply{VerdictNoEffectStopped, "interrupted; target not reached; replay is idempotent"}
	}
	return ProbeReply{VerdictIndeterminate, "journal state " + string(record.State)}
}
