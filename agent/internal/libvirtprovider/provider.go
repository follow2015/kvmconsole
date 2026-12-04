// Package libvirtprovider adapts the executor.Provider contract to a local libvirt daemon.
// Unsupported or unknown operations fail closed; libvirt lookup failures are permanent,
// while runtime failures are RESULT_UNKNOWN so the Worker can reconcile rather than guess.
package libvirtprovider

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"libvirt.org/go/libvirt"

	"kvmconsole/agent/internal/domainxml"
	"kvmconsole/agent/internal/executor"
	"kvmconsole/agent/internal/imagestore"
)

// Provider opens a short-lived libvirt connection per operation. This avoids sharing
// a connection across concurrent RPCs while keeping each call's error classification local.
type Provider struct {
	uri                 string
	pool                string
	network             string
	allowDomainOverride bool
	images              imagestore.Options
}

// Options names the libvirt storage pool holding base images and per-instance volumes, and the
// libvirt network guests attach to. Empty values select libvirt's conventional "default".
// AllowDomainOverride is a TEST-ONLY escape hatch: with it set, a payload "domain" field may
// address a fixture domain instead of the instance UUID. Production leaves it false so callers
// cannot redirect an operation to an arbitrary domain (and diverge from the read-only probes,
// which always key off the instance UUID).
type Options struct {
	Pool                string
	Network             string
	AllowDomainOverride bool
	// ImageCA is the PEM CA that signs the control plane's image blob endpoint; empty uses the
	// system roots. ImageAllowHTTP permits plain-http blob URLs for lab setups only: integrity
	// never depends on transport, the sha256 from the control plane is always enforced.
	ImageCA        string
	ImageAllowHTTP bool
}

// New validates that the libvirt daemon is reachable. An unreachable daemon is a startup
// error: callers may still run the Agent without a provider, but only in fail-closed mode.
func New(uri string, opts Options) (*Provider, error) {
	if opts.Pool == "" {
		opts.Pool = "default"
	}
	if opts.Network == "" {
		opts.Network = "default"
	}
	if uri == "" {
		uri = "qemu:///system"
	}
	conn, err := libvirt.NewConnect(uri)
	if err != nil {
		return nil, fmt.Errorf("connect libvirt at %s: %w", uri, err)
	}
	_, _ = conn.Close()
	client, err := imagestore.NewClient(opts.ImageCA)
	if err != nil {
		return nil, fmt.Errorf("image CA: %w", err)
	}
	return &Provider{
		uri: uri, pool: opts.Pool, network: opts.Network,
		allowDomainOverride: opts.AllowDomainOverride,
		images:              imagestore.Options{Client: client, AllowHTTP: opts.ImageAllowHTTP},
	}, nil
}

// domainName resolves the libvirt domain for an operation. Production is strict: the domain is
// always the instance UUID, matching the read-only Exists/PowerState probes. Only a test-only
// provider (AllowDomainOverride) may read "domain" from the payload to address a fixture domain;
// that path must never be enabled by a production launcher.
func (p *Provider) domainName(instanceID string, payload []byte) string {
	if !p.allowDomainOverride || len(payload) == 0 {
		return instanceID
	}
	var options struct {
		Domain string `json:"domain"`
		Args   struct {
			Domain string `json:"domain"`
		} `json:"args"`
	}
	if err := json.Unmarshal(payload, &options); err != nil {
		return instanceID
	}
	if options.Domain != "" {
		return options.Domain
	}
	if options.Args.Domain != "" {
		return options.Args.Domain
	}
	return instanceID
}

func missing(err error) bool {
	var lerr libvirt.Error
	return errors.As(err, &lerr) && lerr.Code == libvirt.ERR_NO_DOMAIN
}

// lookup separates "no such domain" (found=false) from every other libvirt failure.
func (p *Provider) lookup(name string) (domain *libvirt.Domain, conn *libvirt.Connect, found bool, err error) {
	conn, err = libvirt.NewConnect(p.uri)
	if err != nil {
		return nil, nil, false, unknown("libvirt connect failed: %v", err)
	}
	domain, err = conn.LookupDomainByName(name)
	if err != nil {
		_, _ = conn.Close()
		if missing(err) {
			return nil, nil, false, nil
		}
		return nil, nil, false, unknown("lookup domain %s: %v", name, err)
	}
	return domain, conn, true, nil
}

func (p *Provider) domain(instanceID string) (*libvirt.Domain, *libvirt.Connect, error) {
	conn, err := libvirt.NewConnect(p.uri)
	if err != nil {
		return nil, nil, &executor.ClassifiedError{
			Class: executor.ClassResultUnknown,
			Msg:   fmt.Sprintf("libvirt connect failed: %v", err),
		}
	}
	domain, err := conn.LookupDomainByName(instanceID)
	if err != nil {
		_, _ = conn.Close()
		return nil, nil, &executor.ClassifiedError{
			Class: executor.ClassPermanent,
			Msg:   fmt.Sprintf("domain %s not found", instanceID),
		}
	}
	return domain, conn, nil
}

func result(power string, noop bool) json.RawMessage {
	payload := map[string]any{"power": power}
	if noop {
		payload["noop"] = true
	}
	encoded, _ := json.Marshal(payload)
	return encoded
}

func unknown(format string, args ...any) error {
	return &executor.ClassifiedError{
		Class: executor.ClassResultUnknown,
		Msg:   fmt.Sprintf(format, args...),
	}
}

// Run executes one power operation. Payload is reserved for future provider options;
// the current contract addresses a domain by instanceID alone.
func (p *Provider) Run(
	ctx context.Context, opType, instanceID string, payload []byte,
) (json.RawMessage, error) {
	if err := ctx.Err(); err != nil {
		return nil, &executor.ClassifiedError{Class: executor.ClassTransientNoEffect, Msg: err.Error()}
	}
	switch opType {
	case "INSTANCE_CREATE":
		return p.create(p.domainName(instanceID, payload), payload)
	case "INSTANCE_DELETE":
		return p.remove(p.domainName(instanceID, payload))
	case "IMAGE_SYNC", "IMAGE_VERIFY", "IMAGE_REMOVE":
		return p.image(ctx, opType, payload)
	}
	domain, conn, err := p.domain(p.domainName(instanceID, payload))
	if err != nil {
		return nil, err
	}
	defer func() { _ = domain.Free() }()
	defer func() { _, _ = conn.Close() }()

	state, _, err := domain.GetState()
	if err != nil {
		return nil, unknown("read domain state: %v", err)
	}
	switch opType {
	case "INSTANCE_START":
		if state == libvirt.DOMAIN_RUNNING || state == libvirt.DOMAIN_PAUSED {
			return result("running", true), nil
		}
		if state != libvirt.DOMAIN_SHUTOFF {
			return nil, unknown("cannot start domain in state %d", state)
		}
		if err := domain.Create(); err != nil {
			return nil, unknown("start domain: %v", err)
		}
		return result("running", false), nil
	case "INSTANCE_STOP":
		if state == libvirt.DOMAIN_SHUTOFF || state == libvirt.DOMAIN_SHUTDOWN {
			return result("stopped", true), nil
		}
		if err := domain.Shutdown(); err != nil {
			return nil, unknown("stop domain: %v", err)
		}
		return result("stopped", false), nil
	case "INSTANCE_REBOOT":
		if state != libvirt.DOMAIN_RUNNING {
			return nil, &executor.ClassifiedError{
				Class: executor.ClassPermanent,
				Msg:   fmt.Sprintf("reboot requires a running domain, got state %d", state),
			}
		}
		if err := domain.Reboot(0); err != nil {
			return nil, unknown("reboot domain: %v", err)
		}
		return result("running", false), nil
	default:
		return nil, &executor.ClassifiedError{
			Class: executor.ClassPermanent,
			Msg:   fmt.Sprintf("operation %s is not supported by the libvirt provider", opType),
		}
	}
}

// create provisions a conventional guest: a copy-on-write qcow2 overlay of the base image in
// the storage pool, a KVM domain on the libvirt network, then starts it. Every step is
// idempotent, so an interrupted attempt can be replayed: an existing volume is reused and an
// existing domain is only started if it is shut off.
func (p *Provider) create(name string, payload []byte) (json.RawMessage, error) {
	spec, err := domainxml.ParseSpec(payload)
	if err != nil {
		return nil, &executor.ClassifiedError{Class: executor.ClassPermanent, Msg: err.Error()}
	}
	conn, err := libvirt.NewConnect(p.uri)
	if err != nil {
		return nil, &executor.ClassifiedError{
			Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("libvirt connect failed: %v", err),
		}
	}
	defer func() { _, _ = conn.Close() }()

	if domain, err := conn.LookupDomainByName(name); err == nil {
		defer func() { _ = domain.Free() }()
		return startIfStopped(domain)
	} else if !missing(err) {
		return nil, unknown("lookup domain %s: %v", name, err)
	}

	diskPath, err := p.ensureVolume(conn, name, spec)
	if err != nil {
		return nil, err
	}
	domain, err := conn.DomainDefineXML(domainxml.Domain(name, diskPath, p.network, spec))
	if err != nil {
		return nil, unknown("define domain: %v", err)
	}
	defer func() { _ = domain.Free() }()
	if err := domain.Create(); err != nil {
		// Roll the definition back so a replay starts clean; if that fails the effect is unknown.
		if undefineErr := domain.Undefine(); undefineErr != nil {
			return nil, unknown("start domain: %v; rollback failed: %v", err, undefineErr)
		}
		return nil, &executor.ClassifiedError{
			Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("start domain: %v", err),
		}
	}
	return json.RawMessage(`{"created":true}`), nil
}

func startIfStopped(domain *libvirt.Domain) (json.RawMessage, error) {
	active, err := domain.IsActive()
	if err != nil {
		return nil, unknown("read domain state: %v", err)
	}
	if !active {
		if err := domain.Create(); err != nil {
			return nil, unknown("start existing domain: %v", err)
		}
	}
	return json.RawMessage(`{"created":true,"noop":true}`), nil
}

// ensureVolume returns the path of the instance's disk, creating the overlay when absent.
func (p *Provider) ensureVolume(conn *libvirt.Connect, name string, spec domainxml.Spec) (string, error) {
	pool, err := conn.LookupStoragePoolByName(p.pool)
	if err != nil {
		return "", &executor.ClassifiedError{
			Class: executor.ClassPermanent, Msg: fmt.Sprintf("storage pool %s not available: %v", p.pool, err),
		}
	}
	defer func() { _ = pool.Free() }()

	// Serialise image-backed volume creation with IMAGE_REMOVE's in-use check:
	// otherwise a domain can be created on an image that is being unlinked.
	unlock, err := poolLockFromPool(pool)
	if err != nil {
		return "", &executor.ClassifiedError{
			Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("lock image pool: %v", err),
		}
	}
	defer unlock()

	volume, err := pool.LookupStorageVolByName(domainxml.VolumeName(name))
	if err != nil {
		var lerr libvirt.Error
		if !errors.As(err, &lerr) || lerr.Code != libvirt.ERR_NO_STORAGE_VOL {
			return "", unknown("lookup volume: %v", err)
		}
		base, err := pool.LookupStorageVolByName(domainxml.BaseVolumeName(spec.Image))
		if err != nil {
			return "", &executor.ClassifiedError{
				Class: executor.ClassPermanent, Msg: fmt.Sprintf("base image %s not found in pool %s", spec.Image, p.pool),
			}
		}
		defer func() { _ = base.Free() }()
		basePath, err := base.GetPath()
		if err != nil {
			return "", unknown("read base image path: %v", err)
		}
		volume, err = pool.StorageVolCreateXML(domainxml.Volume(name, spec, basePath), 0)
		if err != nil {
			// A leftover volume is reused on replay, so a failed creation has no lasting effect.
			return "", &executor.ClassifiedError{
				Class: executor.ClassTransientNoEffect, Msg: fmt.Sprintf("create volume: %v", err),
			}
		}
	}
	defer func() { _ = volume.Free() }()
	path, err := volume.GetPath()
	if err != nil {
		return "", unknown("read volume path: %v", err)
	}
	return path, nil
}

// removeVolume deletes the per-instance overlay after the domain is gone. A missing
// volume is a successful no-op so a replay of a partially completed DELETE settles cleanly.
// The base image is never touched: it is shared by every instance of that image.
func (p *Provider) removeVolume(name string) error {
	conn, err := libvirt.NewConnect(p.uri)
	if err != nil {
		return unknown("libvirt connect for volume cleanup: %v", err)
	}
	defer func() { _, _ = conn.Close() }()
	pool, err := conn.LookupStoragePoolByName(p.pool)
	if err != nil {
		return &executor.ClassifiedError{
			Class: executor.ClassPermanent,
			Msg:   fmt.Sprintf("storage pool %s unavailable for cleanup: %v", p.pool, err),
		}
	}
	defer func() { _ = pool.Free() }()
	volume, err := pool.LookupStorageVolByName(domainxml.VolumeName(name))
	if err != nil {
		var lerr libvirt.Error
		if errors.As(err, &lerr) && lerr.Code == libvirt.ERR_NO_STORAGE_VOL {
			return nil
		}
		return unknown("lookup volume for cleanup: %v", err)
	}
	defer func() { _ = volume.Free() }()
	if err := volume.Delete(0); err != nil {
		var lerr libvirt.Error
		if errors.As(err, &lerr) && lerr.Code == libvirt.ERR_NO_STORAGE_VOL {
			return nil
		}
		return unknown("delete volume: %v", err)
	}
	return nil
}

// remove undefines the domain (stopping it first) and deletes its overlay; an absent
// domain is a successful no-op. Cleanup is idempotent: a replay after a partially
// completed DELETE still removes a leftover overlay.
func (p *Provider) remove(name string) (json.RawMessage, error) {
	domain, conn, found, err := p.lookup(name)
	if err != nil {
		return nil, err
	}
	if !found {
		if err := p.removeVolume(name); err != nil {
			return nil, err
		}
		return json.RawMessage(`{"deleted":true,"noop":true}`), nil
	}
	defer func() { _ = domain.Free() }()
	defer func() { _, _ = conn.Close() }()
	active, err := domain.IsActive()
	if err != nil {
		return nil, unknown("read domain state: %v", err)
	}
	if active {
		if err := domain.Destroy(); err != nil {
			return nil, unknown("destroy domain: %v", err)
		}
	}
	flags := libvirt.DOMAIN_UNDEFINE_MANAGED_SAVE | libvirt.DOMAIN_UNDEFINE_SNAPSHOTS_METADATA |
		libvirt.DOMAIN_UNDEFINE_NVRAM
	if err := domain.UndefineFlags(flags); err != nil {
		return nil, unknown("undefine domain: %v", err)
	}
	if err := p.removeVolume(name); err != nil {
		return nil, err
	}
	return json.RawMessage(`{"deleted":true,"volume_removed":true}`), nil
}

// Exists reports whether a domain is defined; used by read-only probes.
func (p *Provider) Exists(ctx context.Context, instanceID string) (bool, error) {
	if err := ctx.Err(); err != nil {
		return false, err
	}
	domain, conn, found, err := p.lookup(instanceID)
	if err != nil || !found {
		return false, err
	}
	_ = domain.Free()
	_, _ = conn.Close()
	return true, nil
}

// PowerState reports the hypervisor's current view for read-only probes.
func (p *Provider) PowerState(ctx context.Context, instanceID string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	domain, conn, err := p.domain(instanceID)
	if err != nil {
		return "", err
	}
	defer func() { _ = domain.Free() }()
	defer func() { _, _ = conn.Close() }()

	state, _, err := domain.GetState()
	if err != nil {
		return "", unknown("read domain state: %v", err)
	}
	switch state {
	case libvirt.DOMAIN_RUNNING, libvirt.DOMAIN_PAUSED, libvirt.DOMAIN_BLOCKED:
		return "running", nil
	case libvirt.DOMAIN_SHUTOFF, libvirt.DOMAIN_SHUTDOWN:
		return "stopped", nil
	default:
		return "", unknown("unclassified domain state %d", state)
	}
}
