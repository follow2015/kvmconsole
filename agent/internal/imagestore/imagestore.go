// Package imagestore fetches, verifies and removes base images in a pool directory. The sha256
// from the control plane is the only trust anchor: every byte is hashed on arrival and the file
// only becomes visible (atomic rename) once size and hash match. Stdlib only.
package imagestore

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var (
	// ErrNotFound means the image file is not in the pool.
	ErrNotFound = errors.New("image file not found")
	imageName   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	hexDigest   = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// Error separates failures that can never succeed (Permanent) from retryable ones. Neither
// leaves a partially written file visible under the final name.
type Error struct {
	Permanent bool
	Msg       string
}

func (e *Error) Error() string { return e.Msg }

func permanent(format string, args ...any) error {
	return &Error{Permanent: true, Msg: fmt.Sprintf(format, args...)}
}

func transient(format string, args ...any) error {
	return &Error{Msg: fmt.Sprintf(format, args...)}
}

// Image identifies the content the control plane registered.
type Image struct {
	Name   string
	SHA256 string
	Size   int64
	URL    string
}

// Result reports what is in the pool after an operation.
type Result struct {
	SHA256 string `json:"sha256"`
	Size   int64  `json:"size"`
}

// Options tunes downloads; the zero value is safe (https only, 60s stall limit).
type Options struct {
	Client       *http.Client
	AllowHTTP    bool
	StallTimeout time.Duration
}

// FileName maps an image name to its volume file; a bare name gets the qcow2 suffix.
func FileName(name string) string {
	if strings.Contains(name, ".") {
		return name
	}
	return name + ".qcow2"
}

func validate(name string) error {
	if !imageName.MatchString(name) {
		return permanent("invalid image name %q", name)
	}
	return nil
}

// NewClient trusts the system roots plus, optionally, a PEM bundle for a private control CA.
func NewClient(caFile string) (*http.Client, error) {
	pool, err := x509.SystemCertPool()
	if err != nil || pool == nil {
		pool = x509.NewCertPool()
	}
	if caFile != "" {
		pem, err := os.ReadFile(caFile)
		if err != nil {
			return nil, err
		}
		if !pool.AppendCertsFromPEM(pem) {
			return nil, errors.New("no certificates found in image CA file")
		}
	}
	transport := &http.Transport{
		TLSClientConfig:       &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12},
		ResponseHeaderTimeout: 30 * time.Second,
		MaxIdleConns:          2,
	}
	return &http.Client{Transport: transport}, nil
}

// Hash computes the sha256 of the pooled image (read-only).
func Hash(dir, name string) (Result, error) {
	if err := validate(name); err != nil {
		return Result{}, err
	}
	file, err := os.Open(filepath.Join(dir, FileName(name)))
	if errors.Is(err, os.ErrNotExist) {
		return Result{}, ErrNotFound
	}
	if err != nil {
		return Result{}, transient("open image: %v", err)
	}
	defer func() { _ = file.Close() }()
	digest := sha256.New()
	size, err := io.Copy(digest, file)
	if err != nil {
		return Result{}, transient("read image: %v", err)
	}
	return Result{SHA256: hex.EncodeToString(digest.Sum(nil)), Size: size}, nil
}

// Fetch downloads img into dir, resuming a previous partial download when the server allows it.
// An existing file with the registered hash makes this a no-op; any other content under the
// final name is replaced only after the new download has been verified.
func Fetch(ctx context.Context, dir string, img Image, opt Options) (Result, error) {
	if err := validate(img.Name); err != nil {
		return Result{}, err
	}
	if !hexDigest.MatchString(img.SHA256) || img.Size < 1 {
		return Result{}, permanent("registered sha256 and size are required")
	}
	if err := checkURL(img.URL, opt.AllowHTTP); err != nil {
		return Result{}, err
	}
	final := filepath.Join(dir, FileName(img.Name))
	if existing, err := Hash(dir, img.Name); err == nil && existing.SHA256 == img.SHA256 && existing.Size == img.Size {
		return existing, nil
	}
	part := filepath.Join(dir, "."+FileName(img.Name)+".part")
	if err := download(ctx, part, img, opt); err != nil {
		return Result{}, err
	}
	if err := os.Rename(part, final); err != nil {
		return Result{}, transient("publish image: %v", err)
	}
	syncDir(dir)
	return Result{SHA256: img.SHA256, Size: img.Size}, nil
}

func checkURL(raw string, allowHTTP bool) error {
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" || u.User != nil {
		return permanent("invalid download URL")
	}
	if u.Scheme != "https" && !(allowHTTP && u.Scheme == "http") {
		return permanent("download URL must use https")
	}
	return nil
}

func syncDir(dir string) {
	if handle, err := os.Open(dir); err == nil {
		_ = handle.Sync()
		_ = handle.Close()
	}
}

// download streams into part, hashing everything (including a resumed prefix), and leaves the
// verified file at part. On a hash mismatch the partial file is deleted.
func download(ctx context.Context, part string, img Image, opt Options) error {
	client := opt.Client
	if client == nil {
		client = http.DefaultClient
	}
	stall := opt.StallTimeout
	if stall <= 0 {
		stall = 60 * time.Second
	}
	file, err := os.OpenFile(part, os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return transient("open partial image: %v", err)
	}
	defer func() { _ = file.Close() }()

	digest := sha256.New()
	offset, err := prefix(file, digest, img.Size)
	if err != nil {
		return transient("read partial image: %v", err)
	}
	if offset == img.Size {
		return finish(file, part, digest, img)
	}

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	watchdog := time.AfterFunc(stall, cancel)
	defer watchdog.Stop()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, img.URL, nil)
	if err != nil {
		return permanent("invalid download URL")
	}
	if offset > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", offset))
	}
	resp, err := client.Do(req)
	if err != nil {
		return transient("download: %v", err)
	}
	defer func() { _ = resp.Body.Close() }()
	switch {
	case resp.StatusCode == http.StatusOK && offset > 0:
		// The server ignored Range: start over rather than splice unrelated bytes.
		if err := file.Truncate(0); err != nil {
			return transient("reset partial image: %v", err)
		}
		digest.Reset()
		offset = 0
	case resp.StatusCode == http.StatusPartialContent:
		if !strings.HasPrefix(resp.Header.Get("Content-Range"), fmt.Sprintf("bytes %d-", offset)) {
			_ = file.Truncate(0)
			return transient("server answered a different range; restarting")
		}
	case resp.StatusCode == http.StatusOK:
	case resp.StatusCode == http.StatusRequestedRangeNotSatisfiable:
		_ = file.Truncate(0)
		return transient("server rejected the resume range; restarting")
	case resp.StatusCode >= 400 && resp.StatusCode < 500:
		return permanent("download refused: HTTP %d", resp.StatusCode)
	default:
		return transient("download failed: HTTP %d", resp.StatusCode)
	}
	if _, err := file.Seek(offset, io.SeekStart); err != nil {
		return transient("seek partial image: %v", err)
	}
	body := &stallReader{r: io.LimitReader(resp.Body, img.Size-offset+1), reset: func() { watchdog.Reset(stall) }}
	written, err := io.Copy(io.MultiWriter(file, digest), body)
	if err != nil {
		return transient("download interrupted after %d bytes: %v", offset+written, err)
	}
	if offset+written > img.Size {
		_ = os.Remove(part)
		return permanent("server sent more than the registered %d bytes", img.Size)
	}
	if offset+written < img.Size {
		return transient("download ended early at %d of %d bytes", offset+written, img.Size)
	}
	return finish(file, part, digest, img)
}

type stallReader struct {
	r     io.Reader
	reset func()
}

func (s *stallReader) Read(p []byte) (int, error) {
	n, err := s.r.Read(p)
	if n > 0 {
		s.reset()
	}
	return n, err
}

// prefix hashes bytes already on disk; an oversized leftover is discarded.
func prefix(file *os.File, digest io.Writer, limit int64) (int64, error) {
	info, err := file.Stat()
	if err != nil {
		return 0, err
	}
	if info.Size() > limit {
		return 0, file.Truncate(0)
	}
	if _, err := file.Seek(0, io.SeekStart); err != nil {
		return 0, err
	}
	n, err := io.Copy(digest, file)
	return n, err
}

type hashSum interface{ Sum([]byte) []byte }

func finish(file *os.File, part string, digest hashSum, img Image) error {
	if got := hex.EncodeToString(digest.Sum(nil)); got != img.SHA256 {
		_ = os.Remove(part)
		return permanent("sha256 mismatch: expected %s, got %s", img.SHA256, got)
	}
	if err := file.Sync(); err != nil {
		return transient("sync image: %v", err)
	}
	return nil
}

// Remove deletes the pooled image. inUse reports a volume that still uses it as a backing file;
// removing such an image would break running guests, so that is refused.
func Remove(dir, name string, inUse func(path string) (string, error)) error {
	if err := validate(name); err != nil {
		return err
	}
	path := filepath.Join(dir, FileName(name))
	if _, err := os.Stat(path); errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if inUse != nil {
		user, err := inUse(path)
		if err != nil {
			return transient("check image usage: %v", err)
		}
		if user != "" {
			return permanent("image is the backing file of volume %s", user)
		}
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		return transient("remove image: %v", err)
	}
	_ = os.Remove(filepath.Join(dir, "."+FileName(name)+".part"))
	syncDir(dir)
	return nil
}

// BackingPath extracts <backingStore><path> from a libvirt volume definition.
func BackingPath(volumeXML string) string {
	var vol struct {
		Backing struct {
			Path string `xml:"path"`
		} `xml:"backingStore"`
	}
	if xml.Unmarshal([]byte(volumeXML), &vol) != nil {
		return ""
	}
	return vol.Backing.Path
}

// PoolPath extracts <target><path> from a libvirt storage pool definition (dir pools).
func PoolPath(poolXML string) (string, error) {
	var pool struct {
		Type   string `xml:"type,attr"`
		Target struct {
			Path string `xml:"path"`
		} `xml:"target"`
	}
	if err := xml.Unmarshal([]byte(poolXML), &pool); err != nil {
		return "", err
	}
	if pool.Type != "dir" || !filepath.IsAbs(pool.Target.Path) {
		return "", errors.New("storage pool must be a directory pool with an absolute path")
	}
	return pool.Target.Path, nil
}
