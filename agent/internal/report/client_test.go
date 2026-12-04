package report

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"kvmconsole/agent/internal/libvirtprovider"
)

type source struct{ fail bool }

func (s source) Capacity(context.Context) (libvirtprovider.Capacity, error) {
	if s.fail {
		return libvirtprovider.Capacity{}, errors.New("libvirt unavailable")
	}
	return libvirtprovider.Capacity{VCPU: 8, MemoryMB: 8192, DiskGB: 100}, nil
}

func TestHeartbeatUsesActualCapacityAndClearsReadiness(t *testing.T) {
	var received map[string]any
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Errorf("method: %s", r.Method)
		}
		if err := json.NewDecoder(r.Body).Decode(&received); err != nil {
			t.Error(err)
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer server.Close()
	client := &Client{HTTP: server.Client(), URL: server.URL, Source: source{}, Version: "test", Operations: []string{"INSTANCE_CREATE"}}
	if err := client.Once(context.Background()); err != nil {
		t.Fatal(err)
	}
	if received["ready"] != true || received["protocol_version"] != float64(1) {
		t.Fatalf("report: %v", received)
	}
	if received["capacity"].(map[string]any)["vcpu"] != float64(8) {
		t.Fatalf("capacity: %v", received)
	}
	client.Source = source{fail: true}
	received = nil
	if err := client.Once(context.Background()); err != nil {
		t.Fatal(err)
	}
	if received["ready"] != false || received["capacity"] != nil || received["operations"] != nil {
		t.Fatalf("stale readiness: %v", received)
	}
}

func TestReporterRejectsNonHTTPSOrigins(t *testing.T) {
	for _, endpoint := range []string{"http://localhost", "https://user@localhost", "https://localhost/path", "https://localhost?token=x", "https://localhost#x"} {
		if _, err := New(endpoint, "", "", "", "test", nil, nil); err == nil {
			t.Fatalf("accepted %s", endpoint)
		}
	}
}

func TestReporterBoundsResponseAndPropagatesCancellation(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(make([]byte, 20000))
	}))
	defer server.Close()
	client := &Client{HTTP: server.Client(), URL: server.URL, Version: "test"}
	if err := client.Once(context.Background()); err == nil {
		t.Fatal("oversized response accepted")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := client.Once(ctx); err == nil {
		t.Fatal("canceled report succeeded")
	}
}
