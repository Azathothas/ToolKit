#!/bin/sh
# Called only inside a new mount, PID and network namespace.
set -eu
root=$(mktemp -d)
trap 'umount -R "$root"; rmdir "$root"' EXIT
mount -t tmpfs -o mode=755 tmpfs "$root"
mkdir -p "$root"/usr "$root"/fixture "$root"/dev "$root"/proc "$root"/tmp
mount --bind /usr "$root/usr"
mount -o remount,bind,ro "$root/usr"
mount -t tmpfs -o mode=755 tmpfs "$root/usr/local"
mkdir "$root/usr/local/bin"
for dir in bin sbin lib lib64; do
  [ -e "/$dir" ] || continue
  real=$(readlink -f "/$dir")
  case "$real" in
    /usr/*) ln -s "${real#/}" "$root/$dir" ;;
    *) mkdir "$root/$dir"; mount --bind "/$dir" "$root/$dir"; mount -o remount,bind,ro "$root/$dir" ;;
  esac
done
mount --bind "$1" "$root/fixture"
mount -o remount,bind,ro "$root/fixture"
mount -t proc proc "$root/proc"
for device in null zero urandom; do
  touch "$root/dev/$device"
  mount --bind "/dev/$device" "$root/dev/$device"
done
chmod 1777 "$root/tmp"
# Debian and Ubuntu reach awk through this directory.
[ ! -d /etc/alternatives ] || { mkdir -p "$root/etc"; cp -a /etc/alternatives "$root/etc/"; }
chroot "$root" /usr/bin/env -i HOME=/root PATH=/fixture/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin SSL_CERT_FILE=/etc/test-ca.pem /usr/bin/python3 -IB /fixture/check.py
