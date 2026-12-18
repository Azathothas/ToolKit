#!/bin/sh
set -eu
test "$(go env GOVERSION)" = go1.27.5
export GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS= GOEXPERIMENT=
go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o dbrelay .
sha256sum -c dbrelay.sha256
