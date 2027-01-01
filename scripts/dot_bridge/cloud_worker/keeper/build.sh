#!/bin/sh
set -eu
cd "$(dirname "$0")"
export GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS='' GOEXPERIMENT='' GOTELEMETRY=off
test "$(go env GOVERSION)" = go1.27.5
go build -trimpath -mod=readonly -buildvcs=false -ldflags='-s -w -buildid=' -o keeper .
./keeper image keeper.cpio.gz
sha256sum -c keeper.sha256
