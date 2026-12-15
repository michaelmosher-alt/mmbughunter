#!/bin/sh
# Build the instrumented driver on the host (Go 1.26+, gcc), then the images.
set -e
cd "$(dirname "$0")/src"
rm -rf /symbols/* ../out && mkdir -p ../out
GOCACHE=${GOCACHE:-/tmp/gocache-antithesis} \
ANTITHESIS_INSTRUMENT=github.com/cilium/cilium/pkg/allocator,github.com/cilium/cilium/pkg/kvstore,github.com/cilium/cilium/pkg/idpool,github.com/cilium/cilium/antithesis \
CGO_ENABLED=1 go build -mod=vendor -toolexec="$(go env GOPATH)/bin/antithesis-go-toolexec" -o ../out/driver ./antithesis/driver
cp -r /symbols ../out/
cd ../config && docker compose build
