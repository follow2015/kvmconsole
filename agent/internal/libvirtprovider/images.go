package libvirtprovider

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"

	"libvirt.org/go/libvirt"

	"kvmconsole/agent/internal/executor"
	"kvmconsole/agent/internal/imagestore"
)

type imagePayload struct {
	Image imagestore.Image `json:"image"`
}

func imageFailure(err error) error {
	var ie *imagestore.Error
	switch {
	case errors.As(err, &ie) && ie.Permanent:
		return &executor.ClassifiedError{Class: executor.ClassPermanent, Msg: ie.Msg}
	case errors.Is(err, imagestore.ErrNotFound):
		// Absence is node-local state, not bad content: another replica in the
		// shared pool may still hold the image, so let the worker try it.
		return &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	default:
		// Fetch, verify and remove are idempotent file operations, so a retry is always safe.
		return &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	}
}

// image runs IMAGE_SYNC / IMAGE_VERIFY / IMAGE_REMOVE against the storage pool directory.
// The control plane's sha256 is the only trust anchor: SYNC publishes a file only after its
// hash matches, VERIFY rehashes what is on disk right now, and REMOVE refuses an image that
// still backs a volume.
func (p *Provider) image(ctx context.Context, opType string, payload []byte) (json.RawMessage, error) {
	var req imagePayload
	if err := json.Unmarshal(payload, &req); err != nil || req.Image.Name == "" {
		return nil, &executor.ClassifiedError{Class: executor.ClassPermanent, Msg: "image payload is invalid"}
	}
	conn, err := libvirt.NewConnect(p.uri)
	if err != nil {
		return nil, &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	}
	defer func() { _, _ = conn.Close() }()
	pool, err := conn.LookupStoragePoolByName(p.pool)
	if err != nil {
		return nil, &executor.ClassifiedError{
			Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("storage pool %s not available: %v", p.pool, err),
		}
	}
	defer func() { _ = pool.Free() }()
	xml, err := pool.GetXMLDesc(0)
	if err != nil {
		return nil, &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	}
	dir, err := imagestore.PoolPath(xml)
	if err != nil {
		// A broken pool layout is local to this node; other replicas in the
		// same named pool may be configured correctly.
		return nil, &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	}
	// Libvirt must see changes made behind its back; a failed refresh does not undo the file work.
	defer func() { _ = pool.Refresh(0) }()

	switch opType {
	case "IMAGE_SYNC":
		res, err := imagestore.Fetch(ctx, dir, req.Image, p.images)
		if err != nil {
			return nil, imageFailure(err)
		}
		return json.Marshal(res)
	case "IMAGE_VERIFY":
		// The control plane's digest is the trust anchor: a VERIFY without it is
		// meaningless, so refuse instead of reporting an unchecked hash as success.
		if !validSHA256(req.Image.SHA256) || req.Image.Size <= 0 {
			return nil, &executor.ClassifiedError{
				Class: executor.ClassPermanent, Msg: "image verify requires sha256 and size",
			}
		}
		res, err := imagestore.Hash(dir, req.Image.Name)
		if err != nil {
			return nil, imageFailure(err)
		}
		if res.SHA256 != req.Image.SHA256 {
			return nil, &executor.ClassifiedError{
				Class: executor.ClassPermanent,
				Msg:   fmt.Sprintf("image %s hash %s does not match expected %s", req.Image.Name, res.SHA256, req.Image.SHA256),
			}
		}
		return json.Marshal(res)
	default:
		// Hold the pool lock across the in-use check and the unlink so a
		// concurrent INSTANCE_CREATE cannot add a backing volume in between.
		unlock, err := poolLock(dir)
		if err != nil {
			return nil, &executor.ClassifiedError{
				Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("lock image pool: %v", err),
			}
		}
		defer unlock()
		inUse := func(path string) (string, error) { return backedVolume(pool, path) }
		if err := imagestore.Remove(dir, req.Image.Name, inUse); err != nil {
			return nil, imageFailure(err)
		}
		return json.RawMessage(`{"removed":true}`), nil
	}
}

// backedVolume reports the name of a pool volume whose backing store is path, if any.
func backedVolume(pool *libvirt.StoragePool, path string) (string, error) {
	volumes, err := pool.ListAllStorageVolumes(0)
	if err != nil {
		return "", err
	}
	found := ""
	for i := range volumes {
		if found == "" {
			xml, xerr := volumes[i].GetXMLDesc(0)
			if xerr != nil {
				// An unreadable volume definition is an inconclusive in-use
				// check: refuse the removal instead of assuming it is unused.
				_ = volumes[i].Free()
				for _, remaining := range volumes[i+1:] {
					_ = remaining.Free()
				}
				return "", fmt.Errorf("read volume XML during image in-use check: %w", xerr)
			}
			if filepath.Clean(imagestore.BackingPath(xml)) == filepath.Clean(path) {
				found, _ = volumes[i].GetName()
			}
		}
		_ = volumes[i].Free()
	}
	return found, nil
}

func validSHA256(value string) bool {
	if len(value) != 64 {
		return false
	}
	for _, c := range value {
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}
