.PHONY: test vet gen-pb build
CORE = ./internal/journal ./internal/executor ./internal/tlsconfig ./internal/domainxml ./internal/imagestore

# Verified in the authoring sandbox (stdlib only).
test:
	go vet $(CORE)
	go test -race -count=1 $(CORE)

# Needs network (go mod tidy) and protoc-gen-go / protoc-gen-go-grpc on PATH.
gen-pb:
	protoc -I ../proto --go_out=. --go_opt=module=kvmconsole/agent --go_opt=paths=import \
		--go-grpc_out=. --go-grpc_opt=module=kvmconsole/agent --go-grpc_opt=paths=import \
		../proto/agent/v1/agent.proto

build:
	go mod tidy && go build ./...
