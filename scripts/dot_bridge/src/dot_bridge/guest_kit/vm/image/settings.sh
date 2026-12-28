#!/bin/bash
# This is bash. The gate of the repository reads every .sh file as plain sh.
# shellcheck disable=SC3000-SC4000
# image/settings.sh - inside a container of what packages.sh made: how the machine is set up. The result is an ordinary Ubuntu 24.04
# server; what is special about it is dot-bridge-guest-firstboot, the network's fixed address, the line of / in /etc/fstab.
set -euo pipefail
export LC_ALL=C.UTF-8
# ---- settings
sed -i 's/^# *\(en_US.UTF-8 UTF-8\)/\1/' /etc/locale.gen; locale-gen >/dev/null; update-locale LANG=en_US.UTF-8
# shellcheck disable=SC2016  # LANG is read by the installed login script.
# Tailscale SSH starts a login shell without PAM, which is what reads /etc/default/locale elsewhere
printf '%s\n' '[ -n "${LANG:-}" ] || { [ ! -r /etc/default/locale ] || . /etc/default/locale; export LANG; }' > /etc/profile.d/02-dot-bridge-guest-locale.sh
ln -sfn /usr/share/zoneinfo/Etc/UTC /etc/localtime; echo Etc/UTC > /etc/timezone
cat > /etc/fstab <<'F'
# The root disk is a sparse file of the runtime's disk: what is deleted here is given back there (discard). barrier=0: what is
# synced here is in the runtime's kernel before the sync returns, so it survives any end of this machine. Only the loss of the
# runtime itself could take it, and that takes the whole disk; so nobody waits for the physical disk.
LABEL=dot-bridge-guest  /  ext4  defaults,discard,noinit_itable,barrier=0,errors=remount-ro  0  1
F
useradd -m -u 1000 -U -s /bin/bash -G adm,sudo,docker,systemd-journal,users agent
passwd -l agent >/dev/null; passwd -l root >/dev/null
echo 'agent ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-agent; chmod 440 /etc/sudoers.d/90-agent
grep -q '^agent:' /etc/subuid || { echo agent:100000:65536 >> /etc/subuid; echo agent:100000:65536 >> /etc/subgid; }
mkdir -p /var/lib/systemd/linger; touch /var/lib/systemd/linger/agent
install -d -m 700 -o agent -g agent "$(getent passwd agent | cut -d: -f6)/.ssh"; install -d -m 700 /root/.ssh
# network: one interface with a fixed address behind the network program outside (net/)
guest_prefix=192.168.127
rm -f /etc/netplan/*; cat > /etc/netplan/50-dot-bridge-guest.yaml <<N
# This interface leads to the network program outside the machine, which hands out no addresses: they are fixed.
network:
  version: 2
  renderer: networkd
  ethernets:
    eth0:
      match: { macaddress: "5a:94:ef:e4:0c:ee" }
      set-name: eth0
      dhcp4: false
      dhcp6: false
      accept-ra: false
      link-local: []
      addresses: [${guest_prefix}.2/24]
      routes: [{ to: default, via: ${guest_prefix}.1 }]
      nameservers: { addresses: [${guest_prefix}.1] }
N
chmod 600 /etc/netplan/50-dot-bridge-guest.yaml
mkdir -p /etc/systemd/system/systemd-networkd-wait-online.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=20\n' > /etc/systemd/system/systemd-networkd-wait-online.service.d/any.conf
{ mkdir -p /etc/systemd/journald.conf.d; printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\n' > /etc/systemd/journald.conf.d/50-dot-bridge-guest.conf; }
mkdir -p /etc/docker; printf '{\n  "registry-mirrors": ["https://mirror.gcr.io"],\n  "log-driver": "local"\n}\n' > /etc/docker/daemon.json
cat > /etc/ssh/sshd_config.d/50-dot-bridge-guest.conf <<'C'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
UseDNS no
# 22 on the tailnet is Tailscale SSH; 8022 is this server there, too: for people it does not know, who log in with a key
Port 22
Port 8022
C
# When the memory is full, Linux ends the largest program. tailscaled is the way in here, so it goes late, like Docker (whose unit says the same).
mkdir -p /etc/systemd/system/tailscaled.service.d; printf '[Service]\nOOMScoreAdjust=-500\n' > /etc/systemd/system/tailscaled.service.d/dot-bridge-guest.conf
install -m 755 /build/dot-bridge-guest-firstboot /usr/local/sbin/dot-bridge-guest-firstboot
install -m 755 /build/dot-bridge-guest-machine /usr/local/bin/dot-bridge-guest-machine; printf '#!/bin/sh\nexec /usr/local/bin/dot-bridge-guest-machine\n' > /etc/update-motd.d/55-dot-bridge-guest-machine; chmod 755 /etc/update-motd.d/55-dot-bridge-guest-machine
install -D -m 755 /build/dot-bridge-guest-shutdown /usr/lib/systemd/system-shutdown/dot-bridge-guest
install -m 644 /build/dot-bridge-guest-firstboot.service /build/dot-bridge-guest-tailnet.service /build/dot-bridge-guest-alive.service /etc/systemd/system/
systemctl enable -q dot-bridge-guest-firstboot.service dot-bridge-guest-tailnet.service dot-bridge-guest-alive.service ssh.service systemd-networkd.service systemd-resolved.service systemd-timesyncd.service docker.service containerd.service cron.service fstrim.timer
systemctl disable -q ssh.socket 2>/dev/null || true
# for hardware or a second machine; a timer that would start downloads on its own in the first minutes
for u in lvm2-monitor.service blk-availability.service open-iscsi.service iscsid.socket getty@tty1.service serial-getty@ttyS0.service systemd-pcrphase.service e2scrub_reap.service apport.service motd-news.timer \
  systemd-boot-update.service grub-common.service secureboot-db.service thermald.service udisks2.service dmesg.service setvtrgb.service console-setup.service keyboard-setup.service; do systemctl disable -q "$u" 2>/dev/null || true; done
systemctl mask -q getty@tty1.service systemd-udev-settle.service setvtrgb.service
# A connection that the other end has closed ends after 20 s, and apt tries again. Without this it waited for 11 minutes.
printf 'Acquire::http::Timeout "20";\nAcquire::https::Timeout "20";\nAcquire::Retries "4";\n' > /etc/apt/apt.conf.d/92compute-guest-timeouts
printf 'APT::Periodic::Update-Package-Lists "0";\nAPT::Periodic::Unattended-Upgrade "0";\n' > /etc/apt/apt.conf.d/20auto-upgrades      # the machine lives for hours: no upgrade behind its user's back
# dpkg without a flush for every file, as in Docker's images (and on the runtime itself): packages install in half the time. What it
# risks is a package half written when the machine dies during its installation.
echo force-unsafe-io > /etc/dpkg/dpkg.cfg.d/dot-bridge-guest
rm -f /etc/update-motd.d/{10-help-text,50-motd-news,91-release-upgrade}; chmod -x /etc/update-motd.d/*contract* 2>/dev/null || true

# ---- leave nothing of the build
[ -s /etc/apt/sources.list.d/ubuntu.sources ] || cat > /etc/apt/sources.list.d/ubuntu.sources <<'S'
Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: noble-security
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
S
dpkg-query -W -f '${Package} ${Version}\n' > /etc/dot-bridge-guest-packages
# Image-only cleanup of paths in the build root, including its unused boot files.
# shellcheck disable=SC2115
rm -rf /etc/ssh/ssh_host_* /var/log/*.log /var/log/apt /var/log/journal/* /tmp/* /var/tmp/* /root/.bash_history /var/cache/man/*/cat* /boot/* /run/* /etc/.resolv.conf.systemd-resolved.bak
: > /etc/machine-id; rm -f /var/lib/dbus/machine-id /var/lib/systemd/random-seed
