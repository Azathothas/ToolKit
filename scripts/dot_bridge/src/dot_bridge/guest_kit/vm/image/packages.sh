#!/bin/bash
# This is bash. The gate of the repository reads every .sh file as plain sh.
# shellcheck disable=SC1091,SC2154,SC3000-SC4000
# image/packages.sh - inside a container of the unpacked Ubuntu cloud image (build.sh starts it): the packages. build.sh keeps the
# result, and makes it again only when this file or the pins change. The settings are settings.sh's.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
# shellcheck source=pins
. /build/pins
printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d; chmod 755 /usr/sbin/policy-rc.d       # nothing is started during the build
echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/80retries
# Ubuntu's archive as it is today: what came of it is in packages.txt beside the image. (snapshot.ubuntu.com would give the same
# packages at every build; on 2026-12-16 it took five times as long and then answered 503.)
# The mirror is for the build only (archive.ubuntu.com gave 1 MB/s there).
mirror=${MIRROR:-http://azure.archive.ubuntu.com/ubuntu/}; src=/etc/apt/sources.list.d/ubuntu.sources; cp "$src" /root/src.keep
sed -i -E "s#http://(archive|security)\.ubuntu\.com/ubuntu/?#$mirror#g" "$src"
install -d -m 755 /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" > /etc/apt/sources.list.d/docker.list
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/ubuntu noble main" > /etc/apt/sources.list.d/tailscale.list
curl -fsSL https://deb.nodesource.com/gpgkey/nodesource.gpg.key | gpg --dearmor > /usr/share/keyrings/nodesource.gpg
echo "deb [arch=amd64 signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_$node_major.x nodistro main" > /etc/apt/sources.list.d/nodesource.list
apt-get update -qq
# no kernel and no boot loader here; the rest is for hardware, for other clouds, or asks the network at each boot
apt-get purge -y -qq cloud-init cloud-guest-utils cloud-initramfs-copymods cloud-initramfs-dyn-netconf open-vm-tools modemmanager fwupd multipath-tools pollinate \
  initramfs-tools initramfs-tools-core initramfs-tools-bin linux-image-virtual linux-virtual grub-pc grub-efi-amd64-bin shim-signed mdadm landscape-common sosreport lxd-agent-loader lxd-installer overlayroot 2>&1 | tail -n 1 || true
apt-get dist-upgrade -y -qq >/dev/null
apt-get install -y -qq openssh-server sudo cron at man-db manpages locales bash-completion ca-certificates curl wget git jq rsync zstd unzip zip htop tmux vim nano less file psmisc lsof strace \
  iproute2 iputils-ping iputils-tracepath traceroute dnsutils net-tools iptables nftables ufw tcpdump ethtool bridge-utils acl attr e2fsprogs xfsprogs btrfs-progs dosfstools fuse3 squashfs-tools \
  python3 python3-venv python3-pip build-essential dbus-user-session systemd-resolved systemd-timesyncd libnss-myhostname snapd apparmor apparmor-utils uidmap util-linux-extra nodejs >/dev/null
apt-get install -y -qq "docker-ce=$docker_ce" "docker-ce-cli=$docker_ce" "docker-ce-rootless-extras=$docker_ce" "containerd.io=$containerd" "docker-buildx-plugin=$buildx" "docker-compose-plugin=$compose" "tailscale=$tailscale" >/dev/null
apt-get install -y -qq podman buildah skopeo passt slirp4netns fuse-overlayfs crun aardvark-dns netavark >/dev/null
apt-get autoremove -y -qq --purge >/dev/null
mv /root/src.keep "$src"
apt-get clean; rm -rf /etc/apt/apt.conf.d/80retries /var/lib/apt/lists/* /usr/sbin/policy-rc.d
