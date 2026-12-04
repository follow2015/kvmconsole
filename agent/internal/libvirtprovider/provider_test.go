package libvirtprovider

import (
	"testing"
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
