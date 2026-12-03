// Package tlsconfig builds the Agent's inbound mTLS server configuration.
package tlsconfig

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// ControlURI is the only client identity allowed to command this Agent.
const ControlURI = "spiffe://kvmconsole/control/worker"

type reloader struct {
	certFile, keyFile string
	mu                sync.Mutex
	cert              *tls.Certificate
	stamp             [2]time.Time
}

// get re-reads the key pair when either file changes, so a rotated certificate needs no restart.
func (r *reloader) get(*tls.ClientHelloInfo) (*tls.Certificate, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	var stamp [2]time.Time
	for i, name := range []string{r.certFile, r.keyFile} {
		info, err := os.Stat(name)
		if err != nil {
			return nil, err
		}
		stamp[i] = info.ModTime()
	}
	if r.cert != nil && stamp == r.stamp {
		return r.cert, nil
	}
	pair, err := tls.LoadX509KeyPair(r.certFile, r.keyFile)
	if err != nil {
		if r.cert != nil {
			return r.cert, nil // keep serving the last good pair
		}
		return nil, err
	}
	r.cert, r.stamp = &pair, stamp
	return r.cert, nil
}

type caReloader struct {
	file  string
	mu    sync.Mutex
	pool  *x509.CertPool
	stamp time.Time
}

func (r *caReloader) get() (*x509.CertPool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	info, err := os.Stat(r.file)
	if err != nil {
		return nil, err
	}
	if r.pool != nil && info.ModTime().Equal(r.stamp) {
		return r.pool, nil
	}
	data, err := os.ReadFile(r.file)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(data) {
		return nil, errors.New("node CA file holds no certificate")
	}
	r.pool, r.stamp = pool, info.ModTime()
	return pool, nil
}

func loadRevoked(path string) (map[string]struct{}, error) {
	revoked := map[string]struct{}{}
	if path == "" {
		return revoked, nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read revocation list: %w", err)
	}
	text := strings.TrimSpace(string(data))
	if text == "" {
		return revoked, nil
	}
	if strings.Contains(text, "BEGIN X509 CRL") {
		block, _ := pem.Decode([]byte(text))
		if block == nil {
			return nil, errors.New("invalid CRL PEM")
		}
		crl, err := x509.ParseRevocationList(block.Bytes)
		if err != nil {
			return nil, fmt.Errorf("parse CRL: %w", err)
		}
		for _, item := range crl.RevokedCertificateEntries {
			revoked[item.SerialNumber.Text(16)] = struct{}{}
		}
		return revoked, nil
	}
	for _, line := range strings.Split(text, "\n") {
		value := strings.ReplaceAll(strings.TrimSpace(line), ":", "")
		if value == "" {
			continue
		}
		serial, ok := new(big.Int).SetString(value, 16)
		if !ok || serial.Sign() <= 0 {
			return nil, fmt.Errorf("invalid revoked serial %q", line)
		}
		revoked[serial.Text(16)] = struct{}{}
	}
	return revoked, nil
}

// Revocation is a hot-reloadable set of revoked certificate serial numbers.
// It accepts either a PEM CRL or plain hex serials, one per line.
type Revocation struct {
	path  string
	mu    sync.Mutex
	value atomic.Value // map[string]struct{}
}

// NewRevocation loads the initial list; an empty path means no revocations.
func NewRevocation(path string) (*Revocation, error) {
	r := &Revocation{path: path}
	r.value.Store(map[string]struct{}{})
	if err := r.Reload(); err != nil {
		return nil, err
	}
	return r, nil
}

// Reload replaces the set atomically. A failed reload keeps the last good set.
func (r *Revocation) Reload() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	set, err := loadRevoked(r.path)
	if err != nil {
		return err
	}
	r.value.Store(set)
	return nil
}

// Check rejects a certificate whose serial is in the current revocation set.
func (r *Revocation) Check(certificate *x509.Certificate) error {
	if certificate == nil {
		return errors.New("client certificate required")
	}
	set, _ := r.value.Load().(map[string]struct{})
	if _, ok := set[certificate.SerialNumber.Text(16)]; ok {
		return errors.New("client certificate revoked")
	}
	return nil
}

// ServerWithRevocation requires TLS 1.3 and a client certificate issued by the node CA
// that carries ControlURI and is not revoked. CA trust and the revocation set are
// reloaded on change without a restart.
func ServerWithRevocation(certFile, keyFile, caFile string, revocation *Revocation) (*tls.Config, error) {
	if revocation == nil {
		empty, err := NewRevocation("")
		if err != nil {
			return nil, err
		}
		revocation = empty
	}
	ca := &caReloader{file: caFile}
	if _, err := ca.get(); err != nil {
		return nil, fmt.Errorf("read node CA: %w", err)
	}
	r := &reloader{certFile: certFile, keyFile: keyFile}
	if _, err := r.get(nil); err != nil {
		return nil, fmt.Errorf("load server key pair: %w", err)
	}
	base := &tls.Config{
		MinVersion:     tls.VersionTLS13,
		GetCertificate: r.get,
		ClientAuth:     tls.RequireAndVerifyClientCert,
		NextProtos:     []string{"h2"},
	}
	base.GetConfigForClient = func(*tls.ClientHelloInfo) (*tls.Config, error) {
		pool, err := ca.get()
		if err != nil {
			return nil, err
		}
		// A failed reload keeps the last good revocation set: a transient file
		// error must not silently admit a revoked worker.
		_ = revocation.Reload()
		config := base.Clone()
		config.GetConfigForClient = nil
		config.ClientCAs = pool
		config.VerifyConnection = func(cs tls.ConnectionState) error {
			if len(cs.PeerCertificates) == 0 {
				return errors.New("client certificate required")
			}
			peer := cs.PeerCertificates[0]
			for _, uri := range peer.URIs {
				if uri.String() == ControlURI {
					return revocation.Check(peer)
				}
			}
			return errors.New("client is not the control-plane worker")
		}
		return config, nil
	}
	return base, nil
}

// Server keeps the original signature for callers that do not need revocation.
func Server(certFile, keyFile, caFile string) (*tls.Config, error) {
	return ServerWithRevocation(certFile, keyFile, caFile, nil)
}
