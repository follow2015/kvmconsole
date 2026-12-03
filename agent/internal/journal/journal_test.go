package journal

import (
	"os"
	"path/filepath"
	"testing"
)

func TestRestartMarksRunningAsInterrupted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "journal.json")
	j, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := j.Put("a", Record{Hash: "h", State: Running}); err != nil {
		t.Fatal(err)
	}
	if err := j.Put("b", Record{Hash: "h", State: Succeeded}); err != nil {
		t.Fatal(err)
	}
	again, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if r, _ := again.Get("a"); r.State != Interrupted {
		t.Fatalf("running record became %s", r.State)
	}
	if r, _ := again.Get("b"); r.State != Succeeded {
		t.Fatalf("finished record became %s", r.State)
	}
	third, _ := Open(path)
	if r, _ := third.Get("a"); r.State != Interrupted {
		t.Fatal("interruption was not persisted")
	}
}

func TestCorruptJournalIsRefused(t *testing.T) {
	path := filepath.Join(t.TempDir(), "journal.json")
	if err := os.WriteFile(path, []byte("{broken"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(path); err == nil {
		t.Fatal("corrupt journal must not be silently discarded")
	}
}

func TestFailedWriteDoesNotLeaveRecord(t *testing.T) {
	dir := t.TempDir()
	j, _ := Open(filepath.Join(dir, "journal.json"))
	if err := os.Chmod(dir, 0o500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0o700)
	if os.Geteuid() == 0 {
		t.Skip("root ignores directory permissions")
	}
	if err := j.Put("x", Record{State: Running}); err == nil {
		t.Fatal("write into read-only directory succeeded")
	}
	if _, ok := j.Get("x"); ok {
		t.Fatal("record visible although it was not made durable")
	}
}
