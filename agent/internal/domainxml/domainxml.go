// Package domainxml turns the platform's instance spec into a conventional libvirt domain and
// volume definition: KVM/q35, virtio disk on a qcow2 overlay of a base image, virtio NIC on a
// libvirt network, VNC on loopback, serial console and a guest-agent channel. Stdlib only.
package domainxml

import (
	"bytes"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// Spec is the subset of the instance spec the provider needs.
type Spec struct {
	VCPU     int    `json:"vcpu"`
	MemoryMB int64  `json:"memory_mb"`
	DiskGB   int64  `json:"disk_gb"`
	Image    string `json:"image"`
}

var (
	// ErrInvalid marks a spec that can never succeed; callers classify it as permanent.
	ErrInvalid = errors.New("invalid instance spec")
	imageName  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	uuidText   = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
)

// ParseSpec reads the Worker's execute payload: {"target":{"spec":{...}},"args":{...}}.
func ParseSpec(payload []byte) (Spec, error) {
	var body struct {
		Target struct {
			Spec Spec `json:"spec"`
		} `json:"target"`
	}
	if err := json.Unmarshal(payload, &body); err != nil {
		return Spec{}, fmt.Errorf("%w: %v", ErrInvalid, err)
	}
	s := body.Target.Spec
	switch {
	case s.VCPU < 1 || s.VCPU > 256:
		return Spec{}, fmt.Errorf("%w: vcpu %d out of range", ErrInvalid, s.VCPU)
	case s.MemoryMB < 128:
		return Spec{}, fmt.Errorf("%w: memory_mb %d too small", ErrInvalid, s.MemoryMB)
	case s.DiskGB < 1:
		return Spec{}, fmt.Errorf("%w: disk_gb %d too small", ErrInvalid, s.DiskGB)
	case !imageName.MatchString(s.Image):
		return Spec{}, fmt.Errorf("%w: image name %q", ErrInvalid, s.Image)
	}
	return s, nil
}

// VolumeName is the per-instance disk volume inside the storage pool.
func VolumeName(domain string) string { return domain + ".qcow2" }

// BaseVolumeName maps an image name to its base volume; a bare name gets the qcow2 suffix.
func BaseVolumeName(image string) string {
	if strings.Contains(image, ".") {
		return image
	}
	return image + ".qcow2"
}

func esc(value string) string {
	var out bytes.Buffer
	_ = xml.EscapeText(&out, []byte(value))
	return out.String()
}

// Volume describes a copy-on-write overlay sized to the spec.
func Volume(domain string, s Spec, backingPath string) string {
	return fmt.Sprintf(`<volume><name>%s</name><capacity unit='GiB'>%d</capacity>`+
		`<target><format type='qcow2'/></target>`+
		`<backingStore><path>%s</path><format type='qcow2'/></backingStore></volume>`,
		esc(VolumeName(domain)), s.DiskGB, esc(backingPath))
}

// Domain describes the guest. The UUID is pinned only when the name is itself a UUID.
func Domain(name, diskPath, network string, s Spec) string {
	uuid := ""
	if uuidText.MatchString(name) {
		uuid = "<uuid>" + name + "</uuid>"
	}
	return fmt.Sprintf(`<domain type='kvm'><name>%s</name>%s`+
		`<memory unit='MiB'>%d</memory><currentMemory unit='MiB'>%d</currentMemory>`+
		`<vcpu placement='static'>%d</vcpu>`+
		`<os><type arch='x86_64' machine='q35'>hvm</type><boot dev='hd'/></os>`+
		`<features><acpi/><apic/></features><cpu mode='host-passthrough'/><clock offset='utc'/>`+
		`<on_poweroff>destroy</on_poweroff><on_reboot>restart</on_reboot><on_crash>restart</on_crash>`+
		`<devices>`+
		`<disk type='file' device='disk'><driver name='qemu' type='qcow2'/>`+
		`<source file='%s'/><target dev='vda' bus='virtio'/></disk>`+
		`<interface type='network'><source network='%s'/><model type='virtio'/></interface>`+
		`<graphics type='vnc' port='-1' autoport='yes' listen='127.0.0.1'/>`+
		`<serial type='pty'/><console type='pty'/>`+
		`<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>`+
		`<memballoon model='virtio'/>`+
		`<rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>`+
		`</devices></domain>`,
		esc(name), uuid, s.MemoryMB, s.MemoryMB, s.VCPU, esc(diskPath), esc(network))
}
