package imagestore

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"
)

var content = append([]byte("QFI\xfb"), bytes.Repeat([]byte("kvm"), 4000)...)

func digest(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func image(url string) Image {
	return Image{Name: "debian-12", SHA256: digest(content), Size: int64(len(content)), URL: url}
}

func serve(t *testing.T, h http.Handler) (*httptest.Server, Options) {
	t.Helper()
	srv := httptest.NewTLSServer(h)
	t.Cleanup(srv.Close)
	return srv, Options{Client: srv.Client(), StallTimeout: 2 * time.Second}
}

func ranged(data []byte) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.ServeContent(w, r, "blob", time.Time{}, bytes.NewReader(data))
	})
}

func asError(t *testing.T, err error) *Error {
	t.Helper()
	var e *Error
	if !errors.As(err, &e) {
		t.Fatalf("want *Error, got %v", err)
	}
	return e
}

func assertNoPartial(t *testing.T, dir string) {
	t.Helper()
	entries, _ := os.ReadDir(dir)
	for _, e := range entries {
		if e.Name() != "debian-12.qcow2" {
			t.Fatalf("unexpected leftover %s", e.Name())
		}
	}
}

func TestFetchPublishesVerifiedImage(t *testing.T) {
	dir := t.TempDir()
	srv, opt := serve(t, ranged(content))
	res, err := Fetch(context.Background(), dir, image(srv.URL), opt)
	if err != nil || res.SHA256 != digest(content) || res.Size != int64(len(content)) {
		t.Fatalf("fetch: %+v %v", res, err)
	}
	got, _ := os.ReadFile(filepath.Join(dir, "debian-12.qcow2"))
	if !bytes.Equal(got, content) {
		t.Fatal("content differs")
	}
	assertNoPartial(t, dir)
}

func TestFetchResumesAPartialDownload(t *testing.T) {
	dir := t.TempDir()
	half := len(content) / 2
	if err := os.WriteFile(filepath.Join(dir, ".debian-12.qcow2.part"), content[:half], 0o600); err != nil {
		t.Fatal(err)
	}
	var sawRange atomic.Value
	srv, opt := serve(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		sawRange.Store(r.Header.Get("Range"))
		ranged(content).ServeHTTP(w, r)
	}))
	if _, err := Fetch(context.Background(), dir, image(srv.URL), opt); err != nil {
		t.Fatal(err)
	}
	if sawRange.Load() == "" {
		t.Fatal("expected a Range request")
	}
	assertNoPartial(t, dir)
}

func TestFetchRestartsWhenServerIgnoresRange(t *testing.T) {
	dir := t.TempDir()
	_ = os.WriteFile(filepath.Join(dir, ".debian-12.qcow2.part"), []byte("garbage-prefix"), 0o600)
	srv, opt := serve(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(content)
	}))
	if _, err := Fetch(context.Background(), dir, image(srv.URL), opt); err != nil {
		t.Fatal(err)
	}
	got, _ := os.ReadFile(filepath.Join(dir, "debian-12.qcow2"))
	if !bytes.Equal(got, content) {
		t.Fatal("spliced content published")
	}
}

func TestCorruptPrefixIsCaughtByTheFinalHash(t *testing.T) {
	dir := t.TempDir()
	bad := append([]byte(nil), content[:100]...)
	bad[5] ^= 0xff
	_ = os.WriteFile(filepath.Join(dir, ".debian-12.qcow2.part"), bad, 0o600)
	srv, opt := serve(t, ranged(content))
	_, err := Fetch(context.Background(), dir, image(srv.URL), opt)
	if e := asError(t, err); !e.Permanent {
		t.Fatalf("mismatch must be permanent: %v", err)
	}
	if _, statErr := os.Stat(filepath.Join(dir, "debian-12.qcow2")); statErr == nil {
		t.Fatal("corrupt image became visible")
	}
	assertNoPartial(t, dir)
}

func TestTamperedServerNeverReplacesAGoodImage(t *testing.T) {
	dir := t.TempDir()
	final := filepath.Join(dir, "debian-12.qcow2")
	_ = os.WriteFile(final, []byte("old but present"), 0o600)
	tampered := append([]byte(nil), content...)
	tampered[len(tampered)-1] ^= 1
	srv, opt := serve(t, ranged(tampered))
	_, err := Fetch(context.Background(), dir, image(srv.URL), opt)
	if !asError(t, err).Permanent {
		t.Fatalf("want permanent mismatch, got %v", err)
	}
	if got, _ := os.ReadFile(final); string(got) != "old but present" {
		t.Fatal("existing image was disturbed by a failed fetch")
	}
}

func TestFetchReplacesWrongContentOnlyAfterVerification(t *testing.T) {
	dir := t.TempDir()
	final := filepath.Join(dir, "debian-12.qcow2")
	_ = os.WriteFile(final, []byte("tampered in place"), 0o600)
	srv, opt := serve(t, ranged(content))
	if _, err := Fetch(context.Background(), dir, image(srv.URL), opt); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(final); !bytes.Equal(got, content) {
		t.Fatal("wrong content not replaced")
	}
}

func TestFetchIsANoopWhenThePoolAlreadyHoldsTheImage(t *testing.T) {
	dir := t.TempDir()
	_ = os.WriteFile(filepath.Join(dir, "debian-12.qcow2"), content, 0o600)
	var hits atomic.Int32
	srv, opt := serve(t, http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	if _, err := Fetch(context.Background(), dir, image(srv.URL), opt); err != nil || hits.Load() != 0 {
		t.Fatalf("noop expected: %v hits=%d", err, hits.Load())
	}
}

func TestOversizedAndTruncatedResponses(t *testing.T) {
	dir := t.TempDir()
	srv, opt := serve(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(append(append([]byte(nil), content...), 'x'))
	}))
	if _, err := Fetch(context.Background(), dir, image(srv.URL), opt); !asError(t, err).Permanent {
		t.Fatalf("oversize must be permanent: %v", err)
	}
	short, opt2 := serve(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(content[:100])
	}))
	_, err := Fetch(context.Background(), dir, image(short.URL), opt2)
	if asError(t, err).Permanent {
		t.Fatalf("truncation is retryable: %v", err)
	}
	if info, statErr := os.Stat(filepath.Join(dir, ".debian-12.qcow2.part")); statErr != nil || info.Size() != 100 {
		t.Fatal("partial bytes should be kept for resume")
	}
}

func TestHTTPStatusClassification(t *testing.T) {
	for status, permanentWant := range map[int]bool{403: true, 404: true, 500: false, 503: false} {
		dir := t.TempDir()
		srv, opt := serve(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(status)
		}))
		_, err := Fetch(context.Background(), dir, image(srv.URL), opt)
		if got := asError(t, err).Permanent; got != permanentWant {
			t.Errorf("status %d: permanent=%v", status, got)
		}
	}
}

func TestStalledDownloadIsAbandoned(t *testing.T) {
	dir := t.TempDir()
	release := make(chan struct{})
	srv, opt := serve(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(content[:50])
		w.(http.Flusher).Flush()
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	defer close(release)
	opt.StallTimeout = 300 * time.Millisecond
	start := time.Now()
	_, err := Fetch(context.Background(), dir, image(srv.URL), opt)
	if asError(t, err).Permanent || time.Since(start) > 5*time.Second {
		t.Fatalf("stall should be a quick retryable failure: %v after %s", err, time.Since(start))
	}
}

func TestInputValidation(t *testing.T) {
	dir := t.TempDir()
	cases := map[string]Image{
		"bad name":     {Name: "../etc/passwd", SHA256: digest(content), Size: 1, URL: "https://x/y"},
		"no hash":      {Name: "a", SHA256: "", Size: 1, URL: "https://x/y"},
		"no size":      {Name: "a", SHA256: digest(content), Size: 0, URL: "https://x/y"},
		"http":         {Name: "a", SHA256: digest(content), Size: 1, URL: "http://x/y"},
		"credentials":  {Name: "a", SHA256: digest(content), Size: 1, URL: "https://u:p@x/y"},
		"file scheme":  {Name: "a", SHA256: digest(content), Size: 1, URL: "file:///etc/passwd"},
		"upper digest": {Name: "a", SHA256: "ABCDEF", Size: 1, URL: "https://x/y"},
	}
	for name, img := range cases {
		if _, err := Fetch(context.Background(), dir, img, Options{}); !asError(t, err).Permanent {
			t.Errorf("%s: want permanent rejection, got %v", name, err)
		}
	}
	plain := httptest.NewServer(ranged(content))
	defer plain.Close()
	if _, err := Fetch(context.Background(), dir, image(plain.URL), Options{AllowHTTP: true}); err != nil {
		t.Fatalf("explicit http opt-in should work: %v", err)
	}
}

func TestHashReportsContentAndMissingFiles(t *testing.T) {
	dir := t.TempDir()
	if _, err := Hash(dir, "debian-12"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("want ErrNotFound, got %v", err)
	}
	_ = os.WriteFile(filepath.Join(dir, "debian-12.qcow2"), content, 0o600)
	res, err := Hash(dir, "debian-12")
	if err != nil || res.SHA256 != digest(content) || res.Size != int64(len(content)) {
		t.Fatalf("hash: %+v %v", res, err)
	}
}

func TestRemoveRefusesImagesStillBackingVolumes(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "debian-12.qcow2")
	_ = os.WriteFile(path, content, 0o600)
	busy := func(string) (string, error) { return "vm-1.qcow2", nil }
	if err := Remove(dir, "debian-12", busy); !asError(t, err).Permanent {
		t.Fatalf("in-use image must not be removed: %v", err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal("file removed despite being in use")
	}
	idle := func(string) (string, error) { return "", nil }
	if err := Remove(dir, "debian-12", idle); err != nil {
		t.Fatal(err)
	}
	if err := Remove(dir, "debian-12", idle); err != nil {
		t.Fatalf("removing an absent image is a no-op: %v", err)
	}
	if _, err := os.Stat(path); err == nil {
		t.Fatal("file still present")
	}
}

func TestXMLHelpers(t *testing.T) {
	vol := `<volume><name>vm.qcow2</name><backingStore><path>/pool/debian-12.qcow2</path></backingStore></volume>`
	if BackingPath(vol) != "/pool/debian-12.qcow2" || BackingPath("<volume/>") != "" || BackingPath("garbage") != "" {
		t.Fatal("backing path parsing")
	}
	path, err := PoolPath(`<pool type='dir'><name>default</name><target><path>/var/lib/libvirt/images</path></target></pool>`)
	if err != nil || path != "/var/lib/libvirt/images" {
		t.Fatalf("pool path: %q %v", path, err)
	}
	for _, bad := range []string{
		`<pool type='netfs'><target><path>/mnt</path></target></pool>`,
		`<pool type='dir'><target><path>relative</path></target></pool>`,
		"garbage",
	} {
		if _, err := PoolPath(bad); err == nil {
			t.Errorf("accepted %s", bad)
		}
	}
}

func TestFileName(t *testing.T) {
	if FileName("debian-12") != "debian-12.qcow2" || FileName("x.img") != "x.img" {
		t.Fatal("file naming")
	}
}

func TestRemoveFailsClosedWhenUsageCheckErrors(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "debian-12.qcow2")
	_ = os.WriteFile(path, content, 0o600)
	unknown := func(string) (string, error) { return "", fmt.Errorf("libvirt unavailable") }
	err := Remove(dir, "debian-12", unknown)
	if err == nil {
		t.Fatal("usage check error must fail closed")
	}
	if asError(t, err).Permanent {
		t.Fatalf("usage check failure should be transient so it can be retried: %v", err)
	}
	if _, statErr := os.Stat(path); statErr != nil {
		t.Fatal("image removed despite an inconclusive usage check")
	}
}
