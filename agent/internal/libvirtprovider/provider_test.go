package libvirtprovider

import (
	"fmt"
	"strings"
	"testing"
	"time"

	"kvmconsole/agent/internal/executor"
	"kvmconsole/agent/internal/imagestore"
)

// TestDomainNameIsStrictByDefault guards the production boundary: an operation's
// domain must be the instance UUID, matching the Exists/PowerState probes. A payload
// may only redirect it when the provider was explicitly built for a test fixture.
func TestDomainNameIsStrictByDefault(t *testing.T) {
	payload := []byte(`{"domain":"other-domain","args":{"domain":"nested-domain"}}`)
	prod := &Provider{}
	if got := prod.domainName("instance-uuid", payload); got != "instance-uuid" {
		t.Fatalf("production domainName = %q, want instance-uuid", got)
	}
	if got := prod.domainName("instance-uuid", nil); got != "instance-uuid" {
		t.Fatalf("production domainName(nil) = %q, want instance-uuid", got)
	}

	fixture := &Provider{allowDomainOverride: true}
	if got := fixture.domainName("instance-uuid", payload); got != "other-domain" {
		t.Fatalf("fixture domainName = %q, want other-domain", got)
	}
	if got := fixture.domainName("instance-uuid", []byte(`{"args":{"domain":"nested-domain"}}`)); got != "nested-domain" {
		t.Fatalf("fixture nested domainName = %q, want nested-domain", got)
	}
	if got := fixture.domainName("instance-uuid", []byte(`not json`)); got != "instance-uuid" {
		t.Fatalf("fixture malformed domainName = %q, want instance-uuid", got)
	}
}

func TestValidSHA256IsStrict(t *testing.T) {
	valid := "a" + strings.Repeat("0", 63)
	if !validSHA256(valid) {
		t.Fatal("valid lowercase digest rejected")
	}
	for _, bad := range []string{
		"", strings.Repeat("A", 64), strings.Repeat("0", 63), strings.Repeat("g", 64),
	} {
		if validSHA256(bad) {
			t.Fatalf("accepted invalid digest %q", bad)
		}
	}
}

func TestPoolLockIsMutuallyExclusive(t *testing.T) {
	dir := t.TempDir()
	first, err := poolLock(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer first()
	locked := make(chan struct{})
	go func() {
		second, err := poolLock(dir)
		if err == nil {
			second()
		}
		close(locked)
	}()
	select {
	case <-locked:
		t.Fatal("second lock acquired while first was held")
	case <-time.After(50 * time.Millisecond):
	}
}


func TestImageFailureClassification(t *testing.T) {
	// Node-local problems must be transient so the control plane can try
	// another replica in the same pool; content errors stay permanent.
	permanent := []error{
		&imagestore.Error{Permanent: true, Msg: "sha256 mismatch"},
	}
	transient := []error{
		imagestore.ErrNotFound,
		fmt.Errorf("storage pool missing"),
		&imagestore.Error{Msg: "network timeout"},
	}
	for _, err := range permanent {
		got := imageFailure(err)
		classified, ok := got.(*executor.ClassifiedError)
		if !ok || classified.Class != executor.ClassPermanent {
			t.Fatalf("content error %v classified as %v", err, got)
		}
	}
	for _, err := range transient {
		got := imageFailure(err)
		classified, ok := got.(*executor.ClassifiedError)
		if !ok || classified.Class != executor.ClassTransientNoEffect {
			t.Fatalf("node-local error %v classified as %v", err, got)
		}
	}
}
