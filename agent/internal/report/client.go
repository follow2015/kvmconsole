// Package report sends bounded heartbeats to the control plane over mTLS.
package report

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"time"

	"kvmconsole/agent/internal/libvirtprovider"
)

type Source interface {
	Capacity(context.Context) (libvirtprovider.Capacity, error)
}

type Client struct {
	HTTP       *http.Client
	URL        string
	Source     Source
	Version    string
	Operations []string
	sync syncState
}

// New requires a dedicated node CLIENT certificate and verifies the report
// server using its DNS name and the configured CA. Redirects are forbidden.
func New(endpoint, certificate, key, caFile, version string, source Source, operations []string) (*Client, error) {
	u, err := url.Parse(endpoint)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Path != "" && u.Path != "/") {
		return nil, fmt.Errorf("report URL must be an https origin")
	}
	ca, err := os.ReadFile(caFile)
	if err != nil {
		return nil, err
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(ca) {
		return nil, fmt.Errorf("report CA has no certificate")
	}
	if _, err := tls.LoadX509KeyPair(certificate, key); err != nil {
		return nil, err
	}
	transport := &http.Transport{TLSClientConfig: &tls.Config{
		MinVersion: tls.VersionTLS13, RootCAs: roots,
		GetClientCertificate: func(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
			pair, err := tls.LoadX509KeyPair(certificate, key)
			return &pair, err
		},
	}, MaxIdleConnsPerHost: 1, IdleConnTimeout: 15 * time.Second}
	u.Path = "/internal/v1/heartbeat"
	return &Client{HTTP: &http.Client{Transport: transport, Timeout: 10 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		URL: u.String(), Source: source, Version: version, Operations: operations}, nil
}

func (c *Client) Once(ctx context.Context) error {
	body := map[string]any{"agent_version": c.Version, "protocol_version": 1, "ready": false}
	if c.Source != nil {
		capacity, err := c.Source.Capacity(ctx)
		if err == nil {
			body["ready"], body["capacity"], body["operations"] = true, capacity, c.Operations
		}
	}
	encoded, err := json.Marshal(body)
	if err != nil {
		return err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, c.URL, bytes.NewReader(encoded))
	if err != nil {
		return err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := c.HTTP.Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if size, err := io.Copy(io.Discard, io.LimitReader(response.Body, 16385)); err != nil {
		return err
	} else if size > 16384 {
		return fmt.Errorf("report response exceeds limit")
	}
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("report refused: HTTP %d", response.StatusCode)
	}
	return nil
}

func (c *Client) Serve(ctx context.Context) {
	defer c.HTTP.CloseIdleConnections()
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()
	for {
		if err := c.Once(ctx); err != nil && ctx.Err() == nil {
			log.Printf("node heartbeat failed: %v", err)
		}
		if err := c.SyncOnce(ctx); err != nil && ctx.Err() == nil {
			log.Printf("node desired sync failed: %v", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
