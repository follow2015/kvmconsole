// Command kvm-agent serves the control-plane command channel over inbound mTLS.
// The libvirt provider is wired at startup; if the daemon is unreachable the Agent still
// starts but every operation fails closed with TRANSIENT_NO_EFFECT.
package main

import (
	"context"
	"flag"
	"log"
	"net"
	"os/signal"
	"syscall"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/peer"
	"google.golang.org/grpc/status"

	"kvmconsole/agent/internal/executor"
	"kvmconsole/agent/internal/journal"
	"kvmconsole/agent/internal/libvirtprovider"
	"kvmconsole/agent/internal/pb"
	"kvmconsole/agent/internal/report"
	"kvmconsole/agent/internal/server"
	"kvmconsole/agent/internal/tlsconfig"
)

func main() {
	listen := flag.String("listen", "0.0.0.0:9443", "command listener address")
	journalPath := flag.String("journal", "/var/lib/kvm-agent/journal.json", "operation journal")
	cert := flag.String("server-cert", "/etc/kvm-agent/server.crt", "SERVER certificate (node DNS SAN)")
	key := flag.String("server-key", "/etc/kvm-agent/server.key", "SERVER private key")
	ca := flag.String("node-ca", "/etc/kvm-agent/node-ca.pem", "node CA certificate")
	libvirtURI := flag.String("libvirt-uri", "qemu:///system", "libvirt connection URI")
	pool := flag.String("storage-pool", "default", "libvirt storage pool with base images and instance volumes")
	network := flag.String("network", "default", "libvirt network guests attach to")
	imageCA := flag.String("image-ca", "", "PEM CA for the control plane image blob endpoint (default system roots)")
	imageHTTP := flag.Bool("image-allow-http", false, "allow plain-http image URLs (lab only; sha256 is still enforced)")
	reportURL := flag.String("report-url", "", "control plane HTTPS origin for periodic mTLS heartbeats")
	clientCert := flag.String("client-cert", "/etc/kvm-agent/client.crt", "node CLIENT certificate for reports")
	clientKey := flag.String("client-key", "/etc/kvm-agent/client.key", "node CLIENT key for reports")
	reportCA := flag.String("report-ca", "", "report server CA (defaults to node-ca)")
	revocations := flag.String("revocations", "", "PEM CRL or hex serial list (one per line)")
	// TEST ONLY: let a payload "domain" override the instance UUID as the libvirt domain.
	// Production launchers must leave this false so operations cannot be redirected away
	// from the domain that Exists/PowerState probes inspect.
	allowDomainOverride := flag.Bool("allow-domain-override", false, "test-only: allow payload domain override")
	flag.Parse()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	j, err := journal.Open(*journalPath)
	if err != nil {
		log.Fatalf("journal: %v", err)
	}
	specs := map[string]executor.Spec{
		"INSTANCE_START":  {Replayable: true, TargetPower: "running"},
		"INSTANCE_STOP":   {Replayable: true, TargetPower: "stopped"},
		"INSTANCE_REBOOT": {Replayable: false},
		"INSTANCE_CREATE": {Replayable: true, Presence: "present"},
		"INSTANCE_DELETE": {Replayable: true, Presence: "absent"},
		"IMAGE_SYNC":      {Replayable: true},
		"IMAGE_VERIFY":    {Replayable: true},
		"IMAGE_REMOVE":    {Replayable: true},
	}
	// A nil *Provider inside the interface would not be nil, so only pass a working provider.
	var provider executor.Provider
	var reporterSource report.Source
	if p, err := libvirtprovider.New(*libvirtURI, libvirtprovider.Options{
		Pool: *pool, Network: *network, AllowDomainOverride: *allowDomainOverride,
		ImageCA: *imageCA, ImageAllowHTTP: *imageHTTP,
	}); err != nil {
		log.Printf("libvirt provider unavailable (operations fail closed): %v", err)
	} else {
		provider = p
		reporterSource = p
	}
	exec := executor.New(ctx, j, provider, specs)

	revocation, err := tlsconfig.NewRevocation(*revocations)
	if err != nil {
		log.Fatalf("revocation list: %v", err)
	}
	tlsCfg, err := tlsconfig.ServerWithRevocation(*cert, *key, *ca, revocation)
	if err != nil {
		log.Fatalf("tls: %v", err)
	}
	// TLS checks the serial at handshake; this interceptor rechecks on every RPC
	// so revoking a worker also closes already-established connections.
	authorize := func(
		ctx context.Context, req any, _ *grpc.UnaryServerInfo, handler grpc.UnaryHandler,
	) (any, error) {
		_ = revocation.Reload()
		info, ok := peer.FromContext(ctx)
		if !ok || info.AuthInfo == nil {
			return nil, status.Error(codes.Unauthenticated, "peer identity required")
		}
		tlsInfo, ok := info.AuthInfo.(credentials.TLSInfo)
		if !ok || len(tlsInfo.State.PeerCertificates) == 0 {
			return nil, status.Error(codes.Unauthenticated, "client certificate required")
		}
		if err := revocation.Check(tlsInfo.State.PeerCertificates[0]); err != nil {
			return nil, status.Error(codes.PermissionDenied, err.Error())
		}
		return handler(ctx, req)
	}
	grpcServer := grpc.NewServer(
		grpc.Creds(credentials.NewTLS(tlsCfg)),
		grpc.UnaryInterceptor(authorize),
		grpc.MaxRecvMsgSize(262144),
		grpc.MaxConcurrentStreams(64),
	)
	pb.RegisterAgentCommandServer(grpcServer, &server.Service{Exec: exec})

	listener, err := net.Listen("tcp", *listen)
	if err != nil {
		log.Fatalf("listen: %v", err)
	}
	if *reportURL != "" {
		caPath := *reportCA
		if caPath == "" {
			caPath = *ca
		}
		operations := make([]string, 0, len(specs))
		for operation := range specs {
			operations = append(operations, operation)
		}
		reporter, err := report.New(*reportURL, *clientCert, *clientKey, caPath, "0.1.0", reporterSource, operations)
		if err != nil {
			log.Fatalf("report client: %v", err)
		}
		go reporter.Serve(ctx)
	}
	go func() {
		<-ctx.Done()
		grpcServer.GracefulStop()
	}()
	log.Printf("kvm-agent listening on %s", listener.Addr())
	if err := grpcServer.Serve(listener); err != nil {
		log.Fatalf("serve: %v", err)
	}
}
