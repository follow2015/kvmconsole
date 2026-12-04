package libvirtprovider

import (
	"context"
	"fmt"

	"libvirt.org/go/libvirt"
)

// Capacity describes total allocatable resources, not free resources. The
// control plane subtracts its durable reservations exactly once.
type Capacity struct {
	VCPU     uint64 `json:"vcpu"`
	MemoryMB uint64 `json:"memory_mb"`
	DiskGB   uint64 `json:"disk_gb"`
}

// Capacity reads the configured storage pool and hypervisor on each report.
// A failed probe must never leave the node advertising its last good capacity.
func (p *Provider) Capacity(ctx context.Context) (Capacity, error) {
	if err := ctx.Err(); err != nil {
		return Capacity{}, err
	}
	conn, err := libvirt.NewConnect(p.uri)
	if err != nil {
		return Capacity{}, err
	}
	defer func() { _, _ = conn.Close() }()
	info, err := conn.GetNodeInfo()
	if err != nil {
		return Capacity{}, err
	}
	pool, err := conn.LookupStoragePoolByName(p.pool)
	if err != nil {
		return Capacity{}, err
	}
	defer func() { _ = pool.Free() }()
	storage, err := pool.GetInfo()
	if err != nil {
		return Capacity{}, err
	}
	if storage.State != libvirt.STORAGE_POOL_RUNNING {
		return Capacity{}, fmt.Errorf("storage pool is not running")
	}
	capacity := Capacity{uint64(info.Cpus), info.Memory / 1024, storage.Capacity / (1024 * 1024 * 1024)}
	if capacity.VCPU == 0 || capacity.MemoryMB == 0 || capacity.DiskGB == 0 {
		return Capacity{}, fmt.Errorf("allocatable capacity is empty")
	}
	return capacity, ctx.Err()
}

// Observe is read-only and does not treat a transient libvirt error as absence.
func (p *Provider) Observe(ctx context.Context, instanceID string) (string, error) {
	if err := ctx.Err(); err != nil { return "UNKNOWN", err }
	domain, conn, found, err := p.lookup(instanceID)
	if err != nil { return "UNKNOWN", err }
	if !found { return "ABSENT", nil }
	defer func() { _ = domain.Free() }()
	defer func() { _, _ = conn.Close() }()
	state, _, err := domain.GetState()
	if err != nil { return "UNKNOWN", err }
	switch state {
	case libvirt.DOMAIN_RUNNING, libvirt.DOMAIN_BLOCKED: return "RUNNING", nil
	case libvirt.DOMAIN_SHUTOFF: return "STOPPED", nil
	default: return "UNKNOWN", nil
	}
}
