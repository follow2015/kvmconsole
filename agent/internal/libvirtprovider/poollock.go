package libvirtprovider

import (
	"fmt"
	"os"
	"path/filepath"
	"syscall"

	"libvirt.org/go/libvirt"

	"kvmconsole/agent/internal/imagestore"
)

// poolLock serialises operations that add or remove image-backed volumes.
// The lock file lives in the pool directory so every Agent process using the
// same pool contends on the same inode, regardless of libvirt connection.
func poolLock(dir string) (func(), error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("create pool lock directory: %w", err)
	}
	path := filepath.Join(dir, ".kvm-image-pool.lock")
	file, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, fmt.Errorf("open pool lock: %w", err)
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX); err != nil {
		_ = file.Close()
		return nil, fmt.Errorf("acquire pool lock: %w", err)
	}
	return func() {
		_ = syscall.Flock(int(file.Fd()), syscall.LOCK_UN)
		_ = file.Close()
	}, nil
}

// poolLockFromPool derives the pool directory from libvirt and locks it.
func poolLockFromPool(pool *libvirt.StoragePool) (func(), error) {
	xml, err := pool.GetXMLDesc(0)
	if err != nil {
		return nil, fmt.Errorf("read storage pool XML: %w", err)
	}
	dir, err := imagestore.PoolPath(xml)
	if err != nil {
		return nil, err
	}
	return poolLock(dir)
}
