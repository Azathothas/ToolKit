#!/usr/bin/env bash
# image/build.sh [OUTDIR] - the root disk of the machine: Ubuntu 24.04 from the pinned cloud image, packages.sh and settings.sh, as an
# ext4 file system in OUTDIR/root.ext4.zst with its SHA-256 and the list of its packages. Linux, root by sudo, zstd, squashfs-tools,
# e2fsprogs; 8 GB of disk. The two scripts run in a Docker container where there is Docker (so that no package's script can reach
# the machine), else in a chroot: for a guest runtime runtime, which has nothing to lose and the fast network (about 3 minutes).
set -euo pipefail
cd "$(dirname "$0")"; here=$PWD; out=$(realpath -m "${1:-$PWD/out}"); . ./pins; mkdir -p "$out" dl; B=dot-bridge-guest-build
[ "$(id -u)" = 0 ] && sudo() { "$@"; }
for n in unsquashfs:squashfs-tools zstd:zstd mkfs.ext4:e2fsprogs getcap:libcap2-bin getfacl:acl; do command -v "${n%:*}" >/dev/null || PATH=$PATH:/usr/sbin:/sbin command -v "${n%:*}" >/dev/null || { sudo apt-get install -y -qq "${n#*:}" >/dev/null; }; done
f=dl/$ubuntu_release.squashfs
sha() { echo "$1  $2" | sha256sum --status -c - 2>/dev/null; }
sha "$ubuntu_sha256" "$f" || { curl -fsSL --retry 3 -o "$f.part" "https://cloud-images.ubuntu.com/releases/noble/$ubuntu_release/ubuntu-24.04-server-cloudimg-amd64.squashfs"; mv "$f.part" "$f"; sha "$ubuntu_sha256" "$f" || { echo "SHA-256 of the cloud image"; exit 1; }; }
p=$(cat pins packages.sh | sha256sum | cut -c1-16); t=$out/tree; clean() { local m; for m in proc dev build; do ! mountpoint -q "$t/$m" 2>/dev/null || sudo umount -l "$t/$m"; done; sudo rm -rf --one-file-system "$t"; }
trap clean EXIT; clean; mkdir "$t"; setfacl -b -k "$t"      # /content gives its files to the machine's user by default: not to what is made below it
if docker version >/dev/null 2>&1; then
  if [ "$(docker image inspect -f '{{index .Config.Labels "sha"}}' $B:base 2>/dev/null)" != "$ubuntu_sha256" ]; then
    sudo unsquashfs -q -n -f -d "$t" "$f" >/dev/null; sudo tar -c --numeric-owner --xattrs --xattrs-include='*' -C "$t" . | docker import -c "LABEL sha=$ubuntu_sha256" - $B:base >/dev/null; sudo find "$t" -mindepth 1 -delete
  fi
  docker rm -f $B >/dev/null 2>&1 || true
  if [ "$(docker image inspect -f '{{index .Config.Labels "packages"}}' $B:packages 2>/dev/null)" != "$p" ]; then
    docker run --name $B -v "$here:/build:ro" $B:base /bin/bash /build/packages.sh
    docker commit -c "LABEL packages=$p" $B $B:packages >/dev/null; docker rm $B >/dev/null
  fi
  docker run --name $B -v "$here:/build:ro" $B:packages /bin/bash /build/settings.sh
  docker export $B | sudo tar -x --numeric-owner --xattrs --xattrs-include='*' -C "$t" --exclude=build --exclude=.dockerenv; docker rm $B >/dev/null
else
  inside() {                                                    # SCRIPT, in $t; no /sys: nothing in it is for the machine outside
    sudo mkdir -p "$t/build"; sudo mount --bind "$here" "$t/build"; sudo mount --rbind /proc "$t/proc"; sudo mount --rbind /dev "$t/dev"; sudo mount --make-rslave "$t/proc"; sudo mount --make-rslave "$t/dev"
    sudo rm -f "$t/etc/resolv.conf"; sudo cp /etc/resolv.conf "$t/etc/resolv.conf"
    sudo env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root TERM=dumb chroot "$t" /bin/bash "/build/$1"
    for m in build proc dev; do sudo umount -l "$t/$m"; done; sudo rmdir "$t/build"
  }
  if [ ! -s "dl/packages-$p.tar.zst" ]; then
    sudo unsquashfs -q -n -f -d "$t" "$f" >/dev/null; inside packages.sh
    sudo tar -c --numeric-owner --xattrs --xattrs-include='*' -C "$t" . | zstd -q -1 -T0 > dl/packages.part; mv dl/packages.part "dl/packages-$p.tar.zst"
  else zstd -dcq "dl/packages-$p.tar.zst" | sudo tar -x --numeric-owner --xattrs --xattrs-include='*' -C "$t"; fi
  inside settings.sh
fi
sudo env PATH="$PATH:/usr/sbin:/sbin" getcap "$t/usr/bin/ping" | grep -q cap_net_raw || { echo "the capabilities of the files are lost"; exit 1; }
# what the place of the build has put there
sudo rm -rf "$t/build" "$t/.dockerenv"; sudo ln -sfn ../run/systemd/resolve/stub-resolv.conf "$t/etc/resolv.conf"
printf '%s localhost\n::1 ip6-localhost ip6-loopback\nfe00::0 ip6-localnet\nff00::0 ip6-mcastprefix\nff02::1 ip6-allnodes\nff02::2 ip6-allrouters\n' "$(getent ahostsv4 localhost | awk 'NR==1 {print $1}')" | sudo tee "$t/etc/hosts" >/dev/null; echo dot-bridge-guest | sudo tee "$t/etc/hostname" >/dev/null
sudo env AUDIT_WORDS="${AUDIT_WORDS:-}" bash "$here/audit.sh" "$t" || { echo "the image is not clean for the public (audit.sh)"; exit 1; }
sudo cat "$t/etc/dot-bridge-guest-packages" > "$out/packages.txt"; size=$(sudo du -sxm "$t" | cut -f1)
rm -f "$out/root.ext4"; truncate -s 8G "$out/root.ext4"
# the group descriptors have room for a file system of several TB: setup.sh outside makes it as large as the runtime's disk
mk() { sudo env PATH="$PATH:/usr/sbin:/sbin" mkfs.ext4 -q -F -L dot-bridge-guest -m 1 -i 32768 -E lazy_itable_init=1,lazy_journal_init=1,nodiscard "$@" -d "$t" "$out/root.ext4"; }
mk -O ^orphan_file,^metadata_csum_seed 2>/dev/null || mk
sudo chown "$(id -u)" "$out/root.ext4"; PATH=$PATH:/usr/sbin:/sbin e2fsck -fn "$out/root.ext4" >/dev/null 2>&1 || { echo "e2fsck: the image is not clean"; exit 1; }
# shellcheck disable=SC2086
${LOCK:-} zstd -q -f -T0 -${LEVEL:-19} --long=27 "$out/root.ext4" -o "$out/root.ext4.zst"; rm -f "$out/root.ext4"
echo "$size MiB of files, $(du -m "$out/root.ext4.zst" | cut -f1) MiB packed, $(wc -l < "$out/packages.txt") packages"; cd "$out" && sha256sum root.ext4.zst
