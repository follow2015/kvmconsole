package report

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"time"
)

const maxSyncItems = 500
const maxSyncBytes = 8 * 1024 * 1024

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type Desired struct {
	InstanceID string `json:"instance_id"`
	ResourceRef string `json:"resource_ref"`
	Generation int64 `json:"generation"`
	SpecVersion int `json:"spec_version"`
	Spec json.RawMessage `json:"spec"`
}

type Observation struct {
	InstanceID string `json:"instance_id"`
	Generation int64 `json:"observed_generation"`
	State string `json:"observed_state"`
	Conditions []map[string]any `json:"conditions"`
}

type Observer interface {
	Observe(context.Context, string) (string, error)
}

type syncState struct {
	etag string
	items []Desired
	observations []Observation
	fullAt time.Time
}

// SyncOnce reads the entire desired snapshot before replacing its cache. It is
// read-only with respect to libvirt: absence from a snapshot never deletes a VM.
// Generation remains zero until an apply/metadata verifier proves convergence.
func (c *Client) SyncOnce(ctx context.Context) error {
	observer, ok := c.Source.(Observer)
	if !ok { return nil }
	endpoint, err := url.Parse(c.URL)
	if err != nil { return err }
	endpoint.Path = "/internal/v1/sync"
	etag := c.sync.etag
	if time.Since(c.sync.fullAt) >= 5 * time.Minute { etag = "" }
	body, err := json.Marshal(map[string]any{"etag": etag, "observations": c.sync.observations})
	if err != nil { return err }
	// null observations is not a valid report payload.
	if c.sync.observations == nil { body, _ = json.Marshal(map[string]any{"etag": etag, "observations": []Observation{}}) }
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint.String(), bytes.NewReader(body))
	if err != nil { return err }
	request.Header.Set("Content-Type", "application/json")
	response, err := c.HTTP.Do(request)
	if err != nil { return err }
	defer response.Body.Close()
	encoded, err := io.ReadAll(io.LimitReader(response.Body, maxSyncBytes+1))
	if err != nil { return err }
	if response.StatusCode != http.StatusOK { return fmt.Errorf("desired sync refused: HTTP %d", response.StatusCode) }
	if len(encoded) > maxSyncBytes { return fmt.Errorf("desired snapshot exceeds limit") }
	var snapshot struct {
		ETag string `json:"etag"`
		Changed bool `json:"changed"`
		Items []Desired `json:"instances"`
	}
	if err := json.Unmarshal(encoded, &snapshot); err != nil { return err }
	if len(snapshot.ETag) != 64 { return fmt.Errorf("invalid desired snapshot digest") }
	if snapshot.Changed {
		if len(snapshot.Items) > maxSyncItems { return fmt.Errorf("desired snapshot exceeds item limit") }
		seen := map[string]bool{}
		for _, item := range snapshot.Items {
			if !uuidPattern.MatchString(item.InstanceID) || !uuidPattern.MatchString(item.ResourceRef) || item.Generation < 1 || item.SpecVersion != 1 || seen[item.InstanceID] {
				return fmt.Errorf("invalid or duplicate desired instance")
			}
			seen[item.InstanceID] = true
		}
		c.sync.items, c.sync.etag, c.sync.fullAt = snapshot.Items, snapshot.ETag, time.Now()
	} else if etag == "" || snapshot.ETag != etag || len(snapshot.Items) != 0 {
		return fmt.Errorf("inconsistent unchanged snapshot")
	}
	observations := make([]Observation, 0, len(c.sync.items))
	for _, item := range c.sync.items {
		state, err := observer.Observe(ctx, item.InstanceID)
		conditions := []map[string]any{{"type": "Observed", "status": "True", "reason": "ObservationOnly", "message": "Runtime observed; spec convergence has not been verified"}}
		if err != nil {
			state = "UNKNOWN"
			conditions = []map[string]any{{"type": "Observed", "status": "False", "reason": "ProbeFailed"}}
		}
		if state != "RUNNING" && state != "STOPPED" && state != "ABSENT" && state != "UNKNOWN" { state = "UNKNOWN" }
		observations = append(observations, Observation{item.InstanceID, 0, state, conditions})
	}
	c.sync.observations = observations
	return nil
}
