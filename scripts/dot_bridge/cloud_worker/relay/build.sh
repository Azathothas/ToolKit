#!/bin/sh
set -eu
# Go's config, telemetry, caches and module paths stay in this build directory (never the platform's
# dot directories; see isolate.sh). The digest is independent of these locations (-trimpath).
b=$PWD/.isolate
mkdir -p "$b/config" "$b/cache" "$b/data" "$b/go"
export XDG_CONFIG_HOME="$b/config" XDG_CACHE_HOME="$b/cache" XDG_DATA_HOME="$b/data" GOCACHE="$b/cache/go-build" \
  GOPATH="$b/go" GOMODCACHE="$b/go/pkg/mod" GOENV="$b/config/go/env" APPDATA="$b/config" LOCALAPPDATA="$b/cache"
export GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS='' GOEXPERIMENT=''
test "$(go env GOVERSION)" = "go1.27.5"
go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w -buildid=' -o dbrelay .
sed 's/^PINNED_SHA256=//' dbrelay.sha256 | sha256sum -c
