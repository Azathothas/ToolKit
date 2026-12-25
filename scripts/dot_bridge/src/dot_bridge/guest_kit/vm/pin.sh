#!/usr/bin/env bash
# This is bash. The gate of the repository reads every .sh file as plain sh.
# shellcheck disable=SC3000-SC4000
# Regenerate kit.pin from a release's SHA256SUMS and local kit files.
set -euo pipefail
url=${1?release URL}
directory=$(realpath "${2:?kit directory}")
cd "$(dirname "$0")"
checksums=$(mktemp)
manifest=$(mktemp ./kit.pin.XXXXXX)
trap 'rm -f "$checksums" "$manifest"' EXIT
if [[ -n $url ]]; then
    curl -fsSL --proto '=https' --proto-redir '=https' "${url%/}/SHA256SUMS" > "$checksums"
fi
{
    echo '# Pinned guest releases. A dash in the source column denotes a local file. PinnedSha256 marks a published digest.'
    echo "url=$url"
    for entry in linux:uml-inproc-linux passt:passt-linux-amd64 root.ext4.zst:ubuntu-vm-amd64.ext4.zst \
        linux.modules.builtin:uml-inproc-modules.builtin linux.modules.builtin.modinfo:uml-inproc-modules.builtin.modinfo
    do
        name=${entry%%:*}
        asset=${entry#*:}
        digest=$(awk -v f="$asset" '$2 == f || $2 == "*" f {print $1}' "$checksums")
        if [[ -z $digest ]]; then
            [[ -f $directory/$name ]] || continue
            digest=$(sha256sum < "$directory/$name" | cut -d' ' -f1)
            asset=-
        fi
        [[ $digest =~ ^[a-f0-9]{64}$ ]] || exit 1
        echo "file=$name $digest $asset PinnedSha256"
    done
    if [[ -f alt.pin ]]; then
        sed -nE '/^(alt=|podnet(-previous)?(-alt)?=)/p' alt.pin
    fi
} > "$manifest"
chmod 644 "$manifest"
mv -- "$manifest" kit.pin
cat kit.pin
