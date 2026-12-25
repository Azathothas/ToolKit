#!/bin/bash
# This is bash. The gate of the repository reads every .sh file as plain sh.
# shellcheck disable=SC3000-SC4000
# image/audit.sh TREE - the image is public: is there anything in the unpacked root TREE that belongs to one machine or one person?
# build.sh runs it before it packs, and stops when it finds something. Root. What packages brought is public already, so it looks at
# what they did not bring, and at what they brought and the build has changed. AUDIT_WORDS: a file with words (a line each) that must
# not occur either: names, hosts. It is not part of the image, nor of this repository when it would give them away.
set -uo pipefail
t=$(realpath "${1:?TREE}"); w=$(mktemp -d); trap 'rm -rf "$w"' EXIT; n=0; cd "$t" || exit 2
bad() { echo "audit: $*"; n=$((n + 1)); }
# 1. what every machine makes for itself
for p in etc/ssh/ssh_host_* root/.ssh/* home/*/.ssh/* var/lib/tailscale/* var/lib/dbus/machine-id var/lib/systemd/random-seed var/lib/systemd/credential.secret etc/hostid etc/docker/key.json \
  var/lib/docker/* var/lib/containerd/* var/lib/cloud/* etc/ssl/private/* var/lib/postgresql/* root/.*_history home/*/.*_history root/.docker root/.gnupg root/.npm root/.config root/.netrc home/*/.config \
  var/lib/systemd/timesync/clock var/log/journal/* var/lib/snapd/state.json etc/apt/auth.conf etc/apt/auth.conf.d/*; do if [[ -e $p || -L $p ]]; then bad "/$p is there"; fi; done
[ ! -s etc/machine-id ] || [ "$(cat etc/machine-id)" = uninitialized ] || bad "/etc/machine-id is set"
[ "$(cat etc/hostname)" = dot-bridge-guest ] || bad "/etc/hostname is $(cat etc/hostname)"
[ "$(readlink etc/resolv.conf)" = ../run/systemd/resolve/stub-resolv.conf ] || bad "/etc/resolv.conf is of the place of the build"
! grep -vE '^(127\.0\.0\.1 localhost|(::1|f[ef][0-9a-f:]+) ip6-[a-z -]*[0-9a-z-]*|)$' etc/hosts || bad "/etc/hosts has more than localhost"
! grep -E '^InitiatorName=' etc/iscsi/initiatorname.iscsi 2>/dev/null || bad "an iSCSI name is made already"
! awk -F: '$2 !~ /^[!*]/ { print $1 }' etc/shadow | grep . || bad "a password in /etc/shadow"
find var/log -type f -size +0 | grep . && bad "logs"
find run tmp var/tmp -mindepth 1 | grep . && bad "leftovers of the build"
# rights that the directory of the build gave to everything below it
if command -v getfacl >/dev/null; then r=$(getfacl -R -s -p . 2>/dev/null | sed -n 's/^# file: //p'); [ -z "$r" ] || { printf '%s\n' "$r" | sed -n 1,5p; bad "access control lists, on $(printf '%s\n' "$r" | wc -l) files"; }; else bad "getfacl is missing (package acl)"; fi
# 2. files that no package brought, or that are not as the package brought them
sed -E 's#^/(bin|sbin|lib|lib64)/#/usr/\1/#' var/lib/dpkg/info/*.list | sort -u > "$w/owned"
find . -xdev -type f -printf '/%P\n' | sort -u > "$w/all"; comm -13 "$w/owned" "$w/all" > "$w/look"
dpkg --root="$t" --verify 2>/dev/null | sed -n 's/^..5...... c\{0,1\} *//p' | sort -u > "$w/changed"; cat "$w/changed" >> "$w/look"
# (caches that are made of packages' files have pieces of keys in their tables of file types, not keys)
grep -vE '\.pyc$|^/usr/share/mime/|^/usr/lib/udev/hwdb\.bin$' "$w/look" | sed 's#^/#./#' | tr '\n' '\0' > "$w/look0"
look() { local r; r=$(xargs -0 grep "${@:2}" < "$w/look0" 2>/dev/null); [ -z "$r" ] || { printf '%s\n' "$r"; bad "$1 in the files above"; }; }      # WHAT GREP-ARGUMENTS
look "keys or tokens" -laE -- '(BEGIN [A-Z ]*PRIVATE KEY|tskey-[a-z]|gh[pousr]_[A-Za-z0-9]{30}|github_pat_|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30}|xox[bp]-[0-9])'
look "tailnet or guest runtime addresses" -IlE -- '(^|[^0-9.])(100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}|172\.28\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|$)|[a-z0-9-]+\.ts\.net'
if [ -n "${AUDIT_WORDS:-}" ]; then tr -d '\r' < "$AUDIT_WORDS" | grep . > "$w/words"; look "words of AUDIT_WORDS" -laiFf "$w/words"; fi
echo "audit: $(wc -l < "$w/all") files, $(wc -l < "$w/look") of them made or changed by the build ($(wc -l < "$w/changed") changed), $n findings"
[ -z "${AUDIT_LIST:-}" ] || cp "$w/look" "$AUDIT_LIST"
[ "$n" = 0 ]
