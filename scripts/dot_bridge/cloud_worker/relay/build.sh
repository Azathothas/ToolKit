#!/bin/sh
set -eu
# Go's config, telemetry, caches and module paths stay in this build directory (never the platform's
# dot directories; see isolate.sh). The digest is independent of these locations (-trimpath).
b=$PWD/.isolate
mkdir -p "$b/config" "$b/cache" "$b/data" "$b/go"
export XDG_CONFIG_HOME="$b/config" XDG_CACHE_HOME="$b/cache" XDG_DATA_HOME="$b/data" GOCACHE="$b/cache/go-build" \
  GOPATH="$b/go" GOMODCACHE="$b/go/pkg/mod" GOENV="$b/config/go/env" APPDATA="$b/config" LOCALAPPDATA="$b/cache"
test "$(go env GOVERSION)" = "${CW_GO_VERSION:-go1.27.5}"
export GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS= GOEXPERIMENT=
go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o dbrelay .
sha256sum -c dbrelay.sha256
