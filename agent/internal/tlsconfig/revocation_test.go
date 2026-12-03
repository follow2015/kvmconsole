package tlsconfig

import (
	"crypto/x509"
	"math/big"
	"os"
	"path/filepath"
	"testing"
)

func TestRevocationReloadAndCheck(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "revoked.txt")
	if err := os.WriteFile(path, []byte("0a:ff\n1b\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	rev, err := NewRevocation(path)
	if err != nil {
		t.Fatal(err)
	}
	blocked := &x509.Certificate{SerialNumber: big.NewInt(0x0aff)}
	allowed := &x509.Certificate{SerialNumber: big.NewInt(42)}
	if err := rev.Check(blocked); err == nil {
		t.Fatal("revoked serial was admitted")
	}
	if err := rev.Check(allowed); err != nil {
		t.Fatalf("fresh serial rejected: %v", err)
	}
	if err := os.WriteFile(path, []byte("2a\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := rev.Reload(); err != nil {
		t.Fatal(err)
	}
	if err := rev.Check(allowed); err == nil {
		t.Fatal("newly revoked serial was admitted")
	}
	if err := rev.Check(blocked); err != nil {
		t.Fatalf("removed serial still rejected: %v", err)
	}
}

func TestRevocationRejectsMalformedSerial(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "bad.txt")
	if err := os.WriteFile(path, []byte("not-hex\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := NewRevocation(path); err == nil {
		t.Fatal("malformed serial was accepted")
	}
}
