// Package libvirtprovider adapts the executor.Provider contract to a local libvirt daemon.
// Unsupported or unknown operations fail closed; libvirt lookup failures are permanent,
// while runtime failures are RESULT_UNKNOWN so the Worker can reconcile rather than guess.
package libvirtprovider

import (
	"context"
	"encoding/json"
	"fmt"

	"libvirt.org/go/libvirt"

	"kvmconsole/agent/internal/executor"
)

// Provider opens a short-lived libvirt connection per operation. This avoids sharing
// a connection across concurrent RPCs while keeping each call's error classification local.
type Provider struct {
	uri string
}

// New validates that the libvirt daemon is reachable. An unreachable daemon is a startup
// error: callers may still run the Agent without a provider, but only in fail-closed mode.
func New(uri string) (*Provider, error) {
	if uri == "" {
		uri = "qemu:///system"
	}
	conn, err := libvirt.NewConnect(uri)
	if err != nil {
		return nil, fmt.Errorf("connect libvirt at %s: %w", uri, err)
	}
	_, _ = conn.Close()
	return &Provider{uri: uri}, nil
}

// domainName lets an integrator address a fixture domain without changing the
// platform's instance UUID contract. An empty or malformed payload falls back
// to the instance ID, so the default path stays strict.
func domainName(instanceID string, payload []byte) string {
	if len(payload) == 0 {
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
	domain, conn, err := p.domain(domainName(instanceID, payload))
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
