// Package journal persists operation records so results survive Agent restarts.
package journal

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
)

type State string

const (
	Running     State = "RUNNING"
	Succeeded   State = "SUCCEEDED"
	Failed      State = "FAILED"
	Interrupted State = "INTERRUPTED"
)

// Record is the durable view of one operation.
type Record struct {
	Hash       string          `json:"hash"`
	Epoch      int64           `json:"epoch"`
	Type       string          `json:"type"`
	InstanceID string          `json:"instance"`
	State      State           `json:"state"`
	ErrorClass int32           `json:"error_class,omitempty"`
	Result     json.RawMessage `json:"result,omitempty"`
	Message    string          `json:"message,omitempty"`
}

// Journal is a small file-backed map; every mutation is flushed atomically before returning.
type Journal struct {
	mu      sync.Mutex
	path    string
	records map[string]Record
}

// Open loads the journal and marks operations that were RUNNING as INTERRUPTED:
// whatever the previous process was doing, its effect is unknown.
func Open(path string) (*Journal, error) {
	j := &Journal{path: path, records: map[string]Record{}}
	data, err := os.ReadFile(path)
	switch {
	case errors.Is(err, os.ErrNotExist):
		return j, nil
	case err != nil:
		return nil, fmt.Errorf("read journal: %w", err)
	}
	if err := json.Unmarshal(data, &j.records); err != nil {
		return nil, fmt.Errorf("journal is corrupt: %w", err)
	}
	changed := false
	for id, r := range j.records {
		if r.State == Running {
			r.State = Interrupted
			j.records[id] = r
			changed = true
		}
	}
	if changed {
		if err := j.flush(); err != nil {
			return nil, err
		}
	}
	return j, nil
}

func (j *Journal) Get(id string) (Record, bool) {
	j.mu.Lock()
	defer j.mu.Unlock()
	r, ok := j.records[id]
	return r, ok
}

// Put stores the record durably; the caller must not act on it before Put returns nil.
func (j *Journal) Put(id string, r Record) error {
	j.mu.Lock()
	defer j.mu.Unlock()
	previous, existed := j.records[id]
	j.records[id] = r
	if err := j.flush(); err != nil {
		if existed {
			j.records[id] = previous
		} else {
			delete(j.records, id)
		}
		return err
	}
	return nil
}

func (j *Journal) flush() error {
	data, err := json.Marshal(j.records)
	if err != nil {
		return err
	}
	dir := filepath.Dir(j.path)
	tmp, err := os.CreateTemp(dir, ".journal-*")
	if err != nil {
		return fmt.Errorf("journal temp file: %w", err)
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmp.Name(), j.path); err != nil {
		return err
	}
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}
