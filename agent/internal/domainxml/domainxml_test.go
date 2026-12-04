package domainxml

import (
	"encoding/xml"
	"errors"
	"strings"
	"testing"
)

func payload(spec string) []byte {
	return []byte(`{"target":{"resource_ref":"r","generation":1,"spec":` + spec + `},"args":{}}`)
}

const good = `{"name":"vm1","vcpu":2,"memory_mb":2048,"disk_gb":20,"image":"debian-12"}`

func TestParseSpecAcceptsWorkerPayload(t *testing.T) {
	s, err := ParseSpec(payload(good))
	if err != nil || s.VCPU != 2 || s.MemoryMB != 2048 || s.DiskGB != 20 || s.Image != "debian-12" {
		t.Fatalf("parsed %+v, %v", s, err)
	}
}

func TestParseSpecRejectsUnusableSpecs(t *testing.T) {
	for name, spec := range map[string]string{
		"no vcpu":      `{"vcpu":0,"memory_mb":2048,"disk_gb":20,"image":"a"}`,
		"tiny memory":  `{"vcpu":1,"memory_mb":64,"disk_gb":20,"image":"a"}`,
		"no disk":      `{"vcpu":1,"memory_mb":2048,"disk_gb":0,"image":"a"}`,
		"path image":   `{"vcpu":1,"memory_mb":2048,"disk_gb":1,"image":"../../etc/shadow"}`,
		"slash image":  `{"vcpu":1,"memory_mb":2048,"disk_gb":1,"image":"a/b"}`,
		"markup image": `{"vcpu":1,"memory_mb":2048,"disk_gb":1,"image":"a'><x"}`,
		"empty image":  `{"vcpu":1,"memory_mb":2048,"disk_gb":1,"image":""}`,
		"hidden image": `{"vcpu":1,"memory_mb":2048,"disk_gb":1,"image":".hidden"}`,
	} {
		if _, err := ParseSpec(payload(spec)); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: want ErrInvalid, got %v", name, err)
		}
	}
	if _, err := ParseSpec([]byte("{")); !errors.Is(err, ErrInvalid) {
		t.Errorf("malformed payload: %v", err)
	}
}

func TestDomainXMLIsWellFormedAndEscaped(t *testing.T) {
	s, _ := ParseSpec(payload(good))
	id := "3f2b8c1e-0a4d-4a57-9c1f-0d6f5d0c9a11"
	doc := Domain(id, "/pool/"+VolumeName(id), "default", s)
	var parsed struct {
		Name string `xml:"name"`
		UUID string `xml:"uuid"`
		VCPU int    `xml:"vcpu"`
		Mem  int64  `xml:"memory"`
	}
	if err := xml.Unmarshal([]byte(doc), &parsed); err != nil {
		t.Fatalf("not well-formed: %v\n%s", err, doc)
	}
	if parsed.Name != id || parsed.UUID != id || parsed.VCPU != 2 || parsed.Mem != 2048 {
		t.Fatalf("unexpected domain %+v", parsed)
	}
	hostile := Domain("fixture&<x>", "/p/'q", "n'et", s)
	if err := xml.Unmarshal([]byte(hostile), &parsed); err != nil || strings.Contains(hostile, "<uuid>") {
		t.Fatalf("hostile names must stay escaped and unpinned: %v\n%s", err, hostile)
	}
}

func TestVolumeXMLAndBaseName(t *testing.T) {
	s, _ := ParseSpec(payload(good))
	doc := Volume("vm1", s, "/pool/debian-12.qcow2")
	var parsed struct {
		Name     string `xml:"name"`
		Capacity int64  `xml:"capacity"`
		Backing  string `xml:"backingStore>path"`
	}
	if err := xml.Unmarshal([]byte(doc), &parsed); err != nil {
		t.Fatalf("volume xml: %v", err)
	}
	if parsed.Name != "vm1.qcow2" || parsed.Capacity != 20 || parsed.Backing != "/pool/debian-12.qcow2" {
		t.Fatalf("unexpected volume %+v", parsed)
	}
	if BaseVolumeName("debian-12") != "debian-12.qcow2" || BaseVolumeName("x.img") != "x.img" {
		t.Fatal("base volume naming")
	}
}
