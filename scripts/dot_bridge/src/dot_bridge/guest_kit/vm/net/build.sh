#!/usr/bin/env bash
# This is bash. The gate of the repository reads every .sh file as plain sh.
# shellcheck disable=SC3000-SC4000
# net/build.sh [OUT] - the machine's network program: passt at its pin with passt-dot-bridge-guest.patch, static. Needs Linux, git, gcc, make.
#
# passt turns the machine's frames into ordinary sockets of an ordinary process: TCP without a second TCP stack, UDP with the
# machine's own source port (which direct tailnet connections need), ping. The patch adds: frames on a SOCK_SEQPACKET socket (the
# kernel's vector driver, transport=bess), --no-namespaces (guest runtime refuses them; its seccomp filter and the dropped capabilities
# stay), --fence (no way to private, shared, link-local and multicast addresses), and the TTL and the routers' answers of ping
# (traceroute -I).
set -euo pipefail
here=$(dirname "$(realpath "$0")"); out=$(realpath -m "${1:-passt}"); T=2026_12_04.a39d958 C=a39d958da8eb1ca6b582648f328408623f0a04e4 # PinnedCommit
build=$(mktemp -d)
trap 'rm -rf -- "$build"' EXIT
cd "$build"
[ -d src/.git ] || git clone -q --depth 1 -b $T https://passt.top/passt src
[ "$(git -C src rev-parse HEAD)" = $C ] || { echo "passt is not at $C"; exit 1; }
git -C src apply "$here/passt-dot-bridge-guest.patch"
make -s -C src static; install -m 755 src/passt "$out"; sha256sum "$out"
