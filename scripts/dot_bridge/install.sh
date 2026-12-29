#!/bin/sh
# SPDX-License-Identifier: 0BSD
set -eu
umask 077
fail() { echo "$1" >&2; exit "${2:-2}"; }
here=$(CDPATH='' cd -P "$(dirname "$0")" && pwd)
root=${XDG_DATA_HOME:-"$HOME/.local/share"}/dot-bridge
case $root in /*) ;; *) fail "Use absolute HOME and XDG_DATA_HOME." ;; esac
dry=no
yes=no
source=
ref=
remove=no
while [ "$#" -gt 0 ]; do
    case $1 in
        --source) source=${2:?Supply a project directory or wheel}; shift ;;
        --ref) ref=${2:?Supply a Git ref}; shift ;;
        --uninstall) remove=yes ;;
        --yes) yes=yes ;;
        --dry-run) dry=yes ;;
        -h|--help)
            echo "install.sh [--source PATH | --ref REF | --uninstall] [--yes] [--dry-run]"
            exit 0 ;;
        *) fail "Unknown option. Run install.sh --help." ;;
    esac
    shift
done
confirm() {
    echo "$1"
    if [ "$yes" != yes ]; then
        printf 'Continue [y/N] '
        read -r reply || reply=n
        case $reply in y|Y|yes) ;; *) fail "Declined." 3 ;; esac
    fi
}
if [ "$remove" = no ]; then
    if [ -n "$ref" ]; then
        [ -z "$source" ] || fail "Choose one source."
        case $ref in *[!a-zA-Z0-9._/-]*) fail "Invalid git ref." ;; esac
        source="git+https://github.com/Azathothas/ToolKit@$ref#subdirectory=scripts/dot_bridge"
    else
        source=${source:-$here}
        if [ -f "$source/scripts/dot_bridge/pyproject.toml" ]; then source=$source/scripts/dot_bridge; fi
        [ -f "$source/pyproject.toml" ] || [ -f "$source" ] || fail "Supply --source PATH or --ref REF."
        case $source in /*) ;; *) source=$PWD/$source ;; esac
    fi
fi
pin=0.13.15
uv="$root/tools/uv"
if [ ! -x "$uv" ]; then
    uv=$(command -v uv || :)
    for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
        if [ -z "$uv" ] && [ -x "$dir/uv" ]; then uv="$dir/uv"; fi
    done
fi
version=
if [ -n "$uv" ]; then
    info=$("$uv" --version 2>/dev/null) || fail "uv probe failed."
    version=${info#uv }
    version=${version%% *}
    case $version in ''|*[!0-9.]*) fail "Unknown uv version." ;; esac
fi
# Keep each flock in the invoking shell's open file description. This also works
# on systems without the flock utility: the existing interpreter inherits the fd.
lock_left=60
locked_tools=
try_lock() {
    if command -v flock >/dev/null 2>&1; then flock -n "$1"
    else
        "$lock_python" -IB -c '
import errno, fcntl, sys
try:
    fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as exc:
    sys.exit(1 if exc.errno in (errno.EACCES, errno.EAGAIN) else 5)
' "$1"
    fi
}
take_lock() {
    while :; do
        if try_lock "$1"; then break
        else rc=$?; fi
        [ "$rc" = 1 ] || fail "Cannot lock $2. Check its permissions and retry." 5
        if [ "$lock_left" -eq 0 ]; then
            who=$("$lock_python" -IB -c '
import os, sys, psutil
path = sys.argv[1]
try:
    from dot_bridge.lock_holder import holders
    names = holders(path)
except ImportError:
    names = []
if not names:
    for proc in psutil.process_iter():
        try:
            if proc.pid not in (os.getpid(), os.getppid()) and any(f.path == path for f in proc.open_files()):
                names.append(f"{proc.name()} (process {proc.pid})")
        except (OSError, psutil.Error):
            continue
print(", ".join(names) or "holder unavailable")
' "$2") || who="holder unavailable"
            fail "Installation busy after 60 seconds ($who). Wait for the writer to finish and retry." 14
        fi
        sleep 1
        lock_left=$((lock_left - 1))
    done
    "$lock_python" -IB -c '
import os, sys
sys.exit(0 if os.path.samestat(os.fstat(int(sys.argv[1])), os.stat(sys.argv[2])) else 1)
' "$1" "$2" || fail "The installation changed while waiting. Retry the installer." 14
}
lock_existing() {
    anchor=$1/dot-bridge
    [ -f "$anchor/uv-receipt.toml" ] || return 0
    [ ! -L "$anchor" ] && [ ! -L "$anchor/uv-receipt.toml" ] || fail "Refusing a linked installation receipt." 5
    lock_python=$anchor/bin/python
    exec 9<"$anchor/uv-receipt.toml"
    take_lock 9 "$anchor/uv-receipt.toml"
    locked_tools=$1
    if [ -L "$anchor/.bridge-first/commands" ]; then
        live=$(CDPATH='' cd -P "$anchor/.bridge-first/commands/.." && pwd -P) || fail "Cannot resolve published commands." 5
        if [ "$live" != "$anchor" ]; then
            case $live in "$anchor"/.bridge-first/release-*/tools/dot-bridge) ;; *) fail "Unexpected published tool directory." 5 ;; esac
            exec 8<"$live/uv-receipt.toml"
            take_lock 8 "$live/uv-receipt.toml"
        fi
    fi
}
hint=${UV_TOOL_DIR:-"${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools"}
if [ -n "$uv" ]; then hint=$("$uv" tool dir) || fail "Cannot identify the uv tools directory." 5; fi
lock_existing "$hint"
# Same tested floor on both hosts. Compare components numerically.
needs_uv() (
    [ -n "$version" ] || exit 0
    tail=${version#*.}
    [ "${version%%.*}" -eq 0 ] && [ "${tail%%.*}" -lt 12 ]
)
if [ "$dry" = yes ]; then
    echo "Preview only. uv ${version:-missing}."
    if [ "$remove" = yes ]; then echo "Would detach MCP and uninstall dot-bridge."
    else echo "Would install $source with Python 3.13 and configure agents MCP."; fi
    if needs_uv; then
        [ "$remove" = no ] || fail "Uninstall needs uv 0.12.0 or newer. Install uv before retrying."
        echo "Would provision uv $pin."
        if [ -n "$version" ] && [ "$yes" != yes ]; then echo "The upgrade requires confirmation."; fi
        exit 0
    fi
elif needs_uv; then
    [ "$remove" = no ] || fail "Use uv >= 0.12.0 to uninstall."
    if [ -n "$version" ]; then confirm "uv $version is outdated. Install private uv $pin?"; fi
    case $(uname -m) in x86_64|amd64) arch=x86_64 ;; arm64|aarch64) arch=aarch64 ;; *) fail "Unsupported CPU." ;; esac
    case $(uname -s) in Linux) target=$arch-unknown-linux-musl ;; Darwin) target=$arch-apple-darwin ;; *) fail "Use Linux or macOS." ;; esac
    case $target in
        x86_64-unknown*) PINNED_SHA256=9312d81a64fc84137f4dadcd7159dbe5d646abb5d1d409a7f3c5a3ba2f6eed3b ;;
        aarch64-unknown*) PINNED_SHA256=eab6756903bfbaf27015064efa62cf673666824af90cae099f5ba309005fd133 ;;
        x86_64-apple*) PINNED_SHA256=75e3ab5a3697d6dcc63c1a164d22e1737b7f3d14f81ee0a139eae6727f95def5 ;;
        aarch64-apple*) PINNED_SHA256=fd5de59c5e2bb987ee79ecfc4176973a0ad0befa8a8833e2dbf09a17678a6c21 ;;
    esac
    mkdir -p "$root/tools"
    tmp=$(mktemp -d "$root/tools/stage.XXXXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    echo "Fetching pinned uv $pin for $target"
    curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 2 --max-time 240 \
        "https://github.com/astral-sh/uv/releases/download/$pin/uv-$target.tar.gz" -o "$tmp/archive" || fail "uv download failed." 4
    if command -v sha256sum >/dev/null; then actual=$(sha256sum "$tmp/archive")
    else actual=$(shasum -a 256 "$tmp/archive"); fi
    [ "${actual%% *}" = "$PINNED_SHA256" ] || fail "uv hash mismatch." 4
    tar -xzf "$tmp/archive" -C "$tmp" "uv-$target/uv"
    uv="$root/tools/uv"
    mv -f "$tmp/uv-$target/uv" "$uv"
    rm -rf "$tmp"
    trap - EXIT
fi
bin=$("$uv" tool dir --bin)
tools=$("$uv" tool dir)
if [ -n "$locked_tools" ]; then
    [ "$locked_tools" = "$tools" ] || fail "The uv tool directory changed." 5
else
    lock_existing "$tools"
fi
bridge=$bin/dot_bridge
verify_tool() {
    selected=$("$uv" tool dir)
    selected_bin=$("$uv" tool dir --bin)
    if [ "$selected" != "$tools" ] || [ "$selected_bin" != "$bin" ]; then
        fail "The uv tool or bin directory changed." 5
    fi
    current=$("$tools/dot-bridge/bin/python" -IB -c \
        'import sys; from dot_bridge.distribution import verify_tool; print(verify_tool(*sys.argv[1:]))' \
        "$tools/dot-bridge" "$bin") || fail "Cannot verify the selected uv tool." 5
    if [ -z "$current" ] || [ "${receipt:-$current}" != "$current" ]; then
        fail "The uv receipt changed." 5
    fi
    receipt=$current
}
receipt=
if [ -f "$tools/dot-bridge/uv-receipt.toml" ]; then
    if [ "$remove" = yes ]; then
        verify_tool
        "$bridge" post-install --uninstall --dry-run
        if [ "$dry" = yes ]; then exit 0; fi
        confirm "Detach this home and uninstall dot-bridge for all clients?"
        verify_tool
        "$bridge" post-install --uninstall
        verify_tool
        exec "$uv" tool uninstall dot-bridge
    fi
    if [ "$dry" = yes ]; then
        verify_tool
        echo "The setup preview uses the currently installed tool only."
        if [ "$yes" = yes ]; then exec "$bridge" post-install --dry-run --yes; fi
        exec "$bridge" post-install --dry-run
    fi
    confirm "Replace the installed dot-bridge tool with $source?"
    set -- --reinstall
elif [ "$remove" = yes ] || [ "$dry" = yes ]; then
    if [ "$remove" = yes ]; then echo "No installed tool to remove."
    else echo "Initial install planned. Setup preview requires an installed tool."; fi
    exit 0
fi
"$uv" tool install --python 3.13 "$@" "$source"
if [ -z "$locked_tools" ]; then lock_existing "$tools"; fi
verify_tool
# uv can replace the base package in place, leaving an earlier update pin selected.
if [ -d "$tools/dot-bridge/.bridge-versions" ]; then
    "$tools/dot-bridge/bin/python" -IB -c '
import sys
from pathlib import Path
from dot_bridge.release_layout import VERSIONS
from dot_bridge.updater import point
root = Path(sys.prefix)
versions = root / VERSIONS
if versions.is_symlink():
    sys.exit("The package was installed, but its release directory is a link. Inspect the installation.")
if (versions / "previous").exists():
    sys.exit("The package was installed, but an interrupted update is pending. Run dot_bridge update to recover it.")
point(versions, None)
'
fi
exec 8<&- 9<&-
echo "Tool directory: $bin"
set --
if [ "$yes" = yes ]; then set -- --yes; fi
code=0
"$bridge" post-install "$@" || code=$?
# This script stops no program. It names those that still run the previous version, and older skills.
"$tools/dot-bridge/bin/python" -IB -c \
    'import sys; import dot_bridge.updater as u; getattr(u, "leftovers", lambda *_: None)(*sys.argv[1:])' \
    "$tools" "$bridge" || :
exit "$code"
