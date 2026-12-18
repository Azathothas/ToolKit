#!/bin/sh
# isolate.sh: keep tools' own config, caches and data out of the container's platform state.
#
# The platform keeps its own state in dot directories of the login's home and in its /tmp exec
# directories (the list is compute_session.PLATFORM_STATE); writing to or cleaning them has taken the
# platform exec server offline for good. Go, for one, writes local telemetry
# under the user config directory on every `go version`. Every tool the bake, the relay build or a
# version check runs therefore gets these locations under a compute-owned BASE instead.
#
#   . isolate.sh; cw_isolate BASE      export for the rest of this shell
#   sh isolate.sh BASE COMMAND ARGS... run one command isolated
#
# Never run Go's telemetry or env-writing subcommands here: both write configuration.

cw_isolate() {
  cw_base=$1
  case "$cw_base" in /* | [A-Za-z]:/*) ;; *) echo "isolate.sh: BASE must be absolute" >&2; return 1 ;; esac
  mkdir -p "$cw_base/config" "$cw_base/cache" "$cw_base/data" "$cw_base/go" "$cw_base/codex" "$cw_base/docker" ||
    return 1
  XDG_CONFIG_HOME=$cw_base/config
  XDG_CACHE_HOME=$cw_base/cache
  XDG_DATA_HOME=$cw_base/data
  GOCACHE=$cw_base/cache/go-build
  GOPATH=$cw_base/go
  GOMODCACHE=$cw_base/go/pkg/mod
  GOENV=$cw_base/config/go/env
  CODEX_HOME=$cw_base/codex
  DOCKER_CONFIG=$cw_base/docker
  # The same redirection for tools whose user directories follow the Windows variables (local tests).
  APPDATA=$cw_base/config
  LOCALAPPDATA=$cw_base/cache
  export XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME GOCACHE GOPATH GOMODCACHE GOENV CODEX_HOME DOCKER_CONFIG \
    APPDATA LOCALAPPDATA
}

case "${0##*/}" in
  isolate.sh)
    [ $# -ge 2 ] || { echo "usage: isolate.sh BASE COMMAND [ARGS...]" >&2; exit 2; }
    cw_isolate "$1" || exit 1
    shift
    exec "$@"
    ;;
esac
