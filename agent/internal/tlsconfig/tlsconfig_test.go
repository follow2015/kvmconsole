package tlsconfig

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net/url"
	"os"
	"path/filepath"
	"testing"
	"time"
)

type authority struct {
	cert *x509.Certificate
	key  *ecdsa.PrivateKey
}

func newAuthority(t *testing.T) *authority {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test-ca"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	cert, _ := x509.ParseCertificate(der)
	return &authority{cert, key}
}

func (a *authority) issue(t *testing.T, uri string, dns string, usage x509.ExtKeyUsage) tls.Certificate {
	t.Helper()
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	u, _ := url.Parse(uri)
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(time.Now().UnixNano()), Subject: pkix.Name{CommonName: "leaf"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour),
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{usage},
		URIs: []*url.URL{u},
	}
	if dns != "" {
		tmpl.DNSNames = []string{dns}
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, a.cert, &key.PublicKey, a.key)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
}

func writePEM(t *testing.T, dir, name string, c tls.Certificate) (string, string) {
	t.Helper()
	certPath, keyPath := filepath.Join(dir, name+".crt"), filepath.Join(dir, name+".key")
	os.WriteFile(certPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: c.Certificate[0]}), 0o600)
	keyDER, _ := x509.MarshalECPrivateKey(c.PrivateKey.(*ecdsa.PrivateKey))
	os.WriteFile(keyPath, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), 0o600)
	return certPath, keyPath
}

const nodeDNS = "node-1.nodes.kvmconsole.internal"

func serve(t *testing.T) (addr string, ca *authority, serverCert tls.Certificate) {
	t.Helper()
	dir := t.TempDir()
	ca = newAuthority(t)
	serverCert = ca.issue(t, "spiffe://kvmconsole/nodes/node-1", nodeDNS, x509.ExtKeyUsageServerAuth)
	crt, key := writePEM(t, dir, "server", serverCert)
	caPath := filepath.Join(dir, "ca.pem")
	os.WriteFile(caPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: ca.cert.Raw}), 0o600)
	cfg, err := Server(crt, key, caPath)
	if err != nil {
		t.Fatal(err)
	}
	l, err := tls.Listen("tcp", "127.0.0.1:0", cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.Close() })
	go func() {
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			go func() {
				defer c.Close()
				buf := make([]byte, 1)
				if _, err := c.Read(buf); err == nil {
					c.Write([]byte("k"))
				}
			}()
		}
	}()
	return l.Addr().String(), ca, serverCert
}

func call(addr string, roots *x509.CertPool, client *tls.Certificate, max uint16) error {
	cfg := &tls.Config{RootCAs: roots, ServerName: nodeDNS, MinVersion: tls.VersionTLS12, MaxVersion: max}
	if client != nil {
		cfg.Certificates = []tls.Certificate{*client}
	}
	conn, err := tls.Dial("tcp", addr, cfg)
	if err != nil {
		return err
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(2 * time.Second))
	if _, err := conn.Write([]byte("x")); err != nil {
		return err
	}
	_, err = conn.Read(make([]byte, 1)) // TLS 1.3 reports client-certificate rejection here
	return err
}

func TestOnlyControlWorkerMayConnect(t *testing.T) {
	addr, ca, server := serve(t)
	pool := x509.NewCertPool()
	pool.AddCert(ca.cert)
	control := ca.issue(t, ControlURI, "", x509.ExtKeyUsageClientAuth)
	if err := call(addr, pool, &control, tls.VersionTLS13); err != nil {
		t.Fatalf("control worker refused: %v", err)
	}
	node := ca.issue(t, "spiffe://kvmconsole/nodes/node-2", "", x509.ExtKeyUsageClientAuth)
	if err := call(addr, pool, &node, tls.VersionTLS13); err == nil {
		t.Fatal("a node identity must not command an Agent")
	}
	if err := call(addr, pool, nil, tls.VersionTLS13); err == nil {
		t.Fatal("anonymous client accepted")
	}
	other := newAuthority(t)
	forged := other.issue(t, ControlURI, "", x509.ExtKeyUsageClientAuth)
	if err := call(addr, pool, &forged, tls.VersionTLS13); err == nil {
		t.Fatal("control URI from a foreign CA accepted")
	}
	// Server pinning: the leaf itself is a sufficient trust anchor, a foreign leaf is not.
	leaf, _ := x509.ParseCertificate(server.Certificate[0])
	pinned := x509.NewCertPool()
	pinned.AddCert(leaf)
	if err := call(addr, pinned, &control, tls.VersionTLS13); err != nil {
		t.Fatalf("pinned leaf rejected: %v", err)
	}
	foreign := x509.NewCertPool()
	foreign.AddCert(other.cert)
	if err := call(addr, foreign, &control, tls.VersionTLS13); err == nil {
		t.Fatal("untrusted server accepted")
	}
}

func TestTLS12IsRefused(t *testing.T) {
	addr, ca, _ := serve(t)
	pool := x509.NewCertPool()
	pool.AddCert(ca.cert)
	control := ca.issue(t, ControlURI, "", x509.ExtKeyUsageClientAuth)
	if err := call(addr, pool, &control, tls.VersionTLS12); err == nil {
		t.Fatal("TLS 1.2 accepted")
	}
}

func TestServerRejectsBadInputs(t *testing.T) {
	dir := t.TempDir()
	if _, err := Server(filepath.Join(dir, "no.crt"), filepath.Join(dir, "no.key"), filepath.Join(dir, "no.pem")); err == nil {
		t.Fatal("missing files accepted")
	}
	empty := filepath.Join(dir, "empty.pem")
	os.WriteFile(empty, []byte("not a certificate"), 0o600)
	if _, err := Server("a", "b", empty); err == nil {
		t.Fatal("CA file without certificates accepted")
	}
}
