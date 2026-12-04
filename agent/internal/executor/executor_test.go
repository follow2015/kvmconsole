package executor

import (
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"kvmconsole/agent/internal/journal"
)

type fakeProvider struct {
	mu      sync.Mutex
	calls   int
	power   map[string]string
	present map[string]bool
	run     func(ctx context.Context, opType, id string) (json.RawMessage, error)
}

func (f *fakeProvider) Run(ctx context.Context, opType, id string, _ []byte) (json.RawMessage, error) {
	f.mu.Lock()
	f.calls++
	f.mu.Unlock()
	if f.run != nil {
		return f.run(ctx, opType, id)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.power[id] = "running"
	return json.RawMessage(`{"power":"running"}`), nil
}

func (f *fakeProvider) PowerState(_ context.Context, id string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.power[id], nil
}

func (f *fakeProvider) Exists(_ context.Context, id string) (bool, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.present[id], nil
}

var specs = map[string]Spec{
	"INSTANCE_CREATE": {Replayable: true, Presence: "present"},
	"INSTANCE_DELETE": {Replayable: true, Presence: "absent"},
	"INSTANCE_START":  {Replayable: true, TargetPower: "running"},
	"INSTANCE_REBOOT": {Replayable: false},
}

func newExecutor(t *testing.T, path string, p Provider) (*Executor, *journal.Journal) {
	t.Helper()
	j, err := journal.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	return New(context.Background(), j, p, specs), j
}

func request(id string, epoch int64) ExecuteRequest {
	return ExecuteRequest{
		OperationID: id, LeaseEpoch: epoch, Type: "INSTANCE_START",
		RequestHash: "hash", InstanceID: "vm-1", Wait: time.Second,
	}
}

func TestExecuteIsIdempotent(t *testing.T) {
	p := &fakeProvider{power: map[string]string{}}
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
	for i := 0; i < 3; i++ {
		r, err := e.Execute(context.Background(), request("op", 1))
		if err != nil || r.State != journal.Succeeded {
			t.Fatalf("attempt %d: %v %v", i, r, err)
		}
	}
	if p.calls != 1 {
		t.Fatalf("provider ran %d times", p.calls)
	}
}

func TestConflictsAreRefused(t *testing.T) {
	p := &fakeProvider{power: map[string]string{}}
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
	if _, err := e.Execute(context.Background(), request("op", 5)); err != nil {
		t.Fatal(err)
	}
	other := request("op", 5)
	other.RequestHash = "different"
	if _, err := e.Execute(context.Background(), other); !errors.Is(err, ErrHashMismatch) {
		t.Fatalf("hash mismatch: %v", err)
	}
	if _, err := e.Execute(context.Background(), request("op", 4)); !errors.Is(err, ErrStaleEpoch) {
		t.Fatalf("stale epoch: %v", err)
	}
	unknown := request("op2", 1)
	unknown.Type = "INSTANCE_FORMAT"
	if _, err := e.Execute(context.Background(), unknown); !errors.Is(err, ErrUnsupported) {
		t.Fatalf("unsupported type: %v", err)
	}
}

func TestExecutionOutlivesTheRPCWait(t *testing.T) {
	release := make(chan struct{})
	p := &fakeProvider{power: map[string]string{}, run: func(context.Context, string, string) (json.RawMessage, error) {
		<-release
		return json.RawMessage(`{}`), nil
	}}
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
	short := request("op", 1)
	short.Wait = 20 * time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	r, err := e.Execute(ctx, short)
	if err != nil || r.State != journal.Running {
		t.Fatalf("expected RUNNING, got %v %v", r, err)
	}
	close(release)
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		r, _ = e.Execute(context.Background(), request("op", 1))
		if r.State == journal.Succeeded {
			if p.calls != 1 {
				t.Fatalf("provider ran %d times", p.calls)
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("detached execution never completed")
}

func TestFailureClassification(t *testing.T) {
	cases := map[string]struct {
		err  error
		want ErrorClass
	}{
		"permanent":  {&ClassifiedError{ClassPermanent, "bad image"}, ClassPermanent},
		"no effect":  {&ClassifiedError{ClassTransientNoEffect, "busy"}, ClassTransientNoEffect},
		"unclassify": {errors.New("libvirt exploded"), ClassResultUnknown},
	}
	for name, c := range cases {
		p := &fakeProvider{power: map[string]string{}, run: func(context.Context, string, string) (json.RawMessage, error) {
			return nil, c.err
		}}
		e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
		r, err := e.Execute(context.Background(), request("op", 1))
		if err != nil || r.State != journal.Failed || r.ErrorClass != c.want {
			t.Fatalf("%s: %v %v", name, r, err)
		}
	}
}

func TestPanicIsResultUnknown(t *testing.T) {
	p := &fakeProvider{power: map[string]string{}, run: func(context.Context, string, string) (json.RawMessage, error) {
		panic("boom")
	}}
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
	r, _ := e.Execute(context.Background(), request("op", 1))
	if r.ErrorClass != ClassResultUnknown {
		t.Fatalf("panic classified as %v", r)
	}
}

func TestMissingProviderFailsClosedWithoutEffect(t *testing.T) {
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), nil)
	r, _ := e.Execute(context.Background(), request("op", 1))
	if r.State != journal.Failed || r.ErrorClass != ClassTransientNoEffect {
		t.Fatalf("unexpected %v", r)
	}
}

func TestTransientNoEffectRerunsOnlyWithNewerEpoch(t *testing.T) {
	var n int
	p := &fakeProvider{power: map[string]string{}, run: func(context.Context, string, string) (json.RawMessage, error) {
		n++
		if n == 1 {
			return nil, &ClassifiedError{ClassTransientNoEffect, "busy"}
		}
		return json.RawMessage(`{}`), nil
	}}
	e, _ := newExecutor(t, filepath.Join(t.TempDir(), "j"), p)
	e.Execute(context.Background(), request("op", 1))
	if r, _ := e.Execute(context.Background(), request("op", 1)); r.State != journal.Failed || n != 1 {
		t.Fatal("same epoch must replay the journaled failure")
	}
	if r, _ := e.Execute(context.Background(), request("op", 2)); r.State != journal.Succeeded || n != 2 {
		t.Fatalf("newer epoch must retry: %v n=%d", r, n)
	}
}

func TestRestartRecoveryAndProbe(t *testing.T) {
	path := filepath.Join(t.TempDir(), "j")
	block := make(chan struct{})
	p := &fakeProvider{power: map[string]string{}, run: func(context.Context, string, string) (json.RawMessage, error) {
		<-block
		return nil, nil
	}}
	e, _ := newExecutor(t, path, p)
	t.Cleanup(func() { close(block); time.Sleep(100 * time.Millisecond) })
	r := request("op", 1)
	r.Wait = 10 * time.Millisecond
	if got, _ := e.Execute(context.Background(), r); got.State != journal.Running {
		t.Fatalf("not running: %v", got)
	}
	if pr := e.Probe(context.Background(), ProbeRequest{"op", "hash"}); pr.Verdict != VerdictStillRunning {
		t.Fatalf("probe while running: %v", pr)
	}
	// Agent restarts: a new process opens the same journal.
	p2 := &fakeProvider{power: map[string]string{}}
	e2, _ := newExecutor(t, path, p2)
	if got, _ := e2.Execute(context.Background(), request("op", 1)); got.State != journal.Interrupted {
		t.Fatalf("same epoch after restart: %v", got)
	}
	if pr := e2.Probe(context.Background(), ProbeRequest{"op", "hash"}); pr.Verdict != VerdictNoEffectStopped {
		t.Fatalf("interrupted replayable op without effect: %v", pr)
	}
	p2.power["vm-1"] = "running"
	if pr := e2.Probe(context.Background(), ProbeRequest{"op", "hash"}); pr.Verdict != VerdictAchieved {
		t.Fatalf("probe with hypervisor evidence: %v", pr)
	}
	if pr := e2.Probe(context.Background(), ProbeRequest{"never-seen", "hash"}); pr.Verdict != VerdictNoEffectStopped {
		t.Fatalf("probe of unknown op: %v", pr)
	}
	if got, _ := e2.Execute(context.Background(), request("op", 2)); got.State != journal.Succeeded {
		t.Fatalf("replayable op must rerun with newer epoch: %v", got)
	}
}

func TestNonReplayableStaysInterrupted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "j")
	j, _ := journal.Open(path)
	j.Put("op", journal.Record{Hash: "hash", Epoch: 1, Type: "INSTANCE_REBOOT", State: journal.Running})
	p := &fakeProvider{power: map[string]string{}}
	e, _ := newExecutor(t, path, p)
	r := request("op", 2)
	r.Type = "INSTANCE_REBOOT"
	got, _ := e.Execute(context.Background(), r)
	if got.State != journal.Interrupted || p.calls != 0 {
		t.Fatalf("reboot must not be replayed: %v calls=%d", got, p.calls)
	}
}

func TestProbeConfirmsPresenceForCreateAndDelete(t *testing.T) {
	path := filepath.Join(t.TempDir(), "j")
	j, _ := journal.Open(path)
	j.Put("create", journal.Record{Hash: "hash", Epoch: 1, Type: "INSTANCE_CREATE", InstanceID: "vm-1", State: journal.Interrupted})
	j.Put("delete", journal.Record{Hash: "hash", Epoch: 1, Type: "INSTANCE_DELETE", InstanceID: "vm-1", State: journal.Interrupted})
	p := &fakeProvider{power: map[string]string{}, present: map[string]bool{}}
	e, _ := newExecutor(t, path, p)
	probe := func(id string) Verdict {
		return e.Probe(context.Background(), ProbeRequest{id, "hash"}).Verdict
	}
	if probe("create") != VerdictNoEffectStopped || probe("delete") != VerdictAchieved {
		t.Fatalf("absent instance: create=%v delete=%v", probe("create"), probe("delete"))
	}
	p.present["vm-1"] = true
	if probe("create") != VerdictAchieved || probe("delete") != VerdictNoEffectStopped {
		t.Fatalf("present instance: create=%v delete=%v", probe("create"), probe("delete"))
	}
}

func TestNonReplayableInterruptedStaysIndeterminate(t *testing.T) {
	path := filepath.Join(t.TempDir(), "j")
	j, _ := journal.Open(path)
	j.Put("op", journal.Record{Hash: "hash", Epoch: 1, Type: "INSTANCE_REBOOT", InstanceID: "vm-1", State: journal.Interrupted})
	e, _ := newExecutor(t, path, &fakeProvider{power: map[string]string{}})
	if pr := e.Probe(context.Background(), ProbeRequest{"op", "hash"}); pr.Verdict != VerdictIndeterminate {
		t.Fatalf("reboot must never be declared safe to replay: %v", pr)
	}
}
