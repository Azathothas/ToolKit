# What setup.sh needs from an image

`setup.sh` (the runtime's side, `setup.bash` in this package) starts a kernel of the track `uml` with one disk and one network interface. The image is the disk.
Anything not named here is the image's own business. In use is podos's (github.com/PodUtils/podos, vm/README.md and vm/SEED.md;
kit.pin), which takes version 3 of the seed. That is version 2 and `driver/`, which this kit does not write. The folder `image/` here makes one that takes version 1, for a runtime that cannot reach the release.
setup.sh serves both, and disks of before: an image with a program /usr/local/sbin/NAME-firstboot takes version 1, with NAME in all its
names (NAME-firstboot, NAME-tailnet, NAME.seed=). `dot-bridge-guest` below is the NAME of `image/`.

**The file**: `root.ext4.zst`: one ext4 file system, no partition table, zstd with a window of at most 128 MB (`--long=27`).
setup.sh checks its SHA-256, unpacks it with holes and makes the file as long as the disk is to be, up to 200 GB. An image of version 2
lets its file system grow by itself. On one of version 1 setup.sh runs `e2fsck -p` and `resize2fs` before the first start; so it must be
clean, and have room for that many group descriptors. No journal outside it, no encryption.
Beside it in the archive: `linux`, `passt`, and the kernel's `linux.modules.builtin` and `linux.modules.builtin.modinfo` if there are any.

**The kernel** of the release (Linux 7.4) gets `rw rootflags=barrier=0 hostfs.seed=DIR hostfs.content=DIR hostfs.drive=DIR` and starts
`/sbin/init`; each share is a full path without a link in it. The
older kernels of `alt.pin` do not know shares by name, and an image of version 1 knows only its own words. There the line is
`root=/dev/ubda rw rootflags=noinit_itable,barrier=0 hostfs=DIR dot-bridge-guest.seed=/seed`, with the sysctl words that follow.
`hostfs_owner=1000` (kernels from 8g on) shows everything under `DIR` as agent's, and `sysctl.net.ipv4.ip_forward=1` is set before Docker starts, so that
Docker leaves the forwarding of others (Incus, LXD, libvirt) alone: the image must not turn it off. There is no initramfs and no module to load. The label of the file system is `dot-bridge-guest` (only the image's own /etc/fstab uses it).
fstab has to keep `discard` (deleted files give their room back) and `barrier=0` (why: settings.sh) for `/`.

**The network**: one Ethernet interface with the MAC address 5a:94:ef:e4:0c:ee. The image gives it host 2 on the guest /24, gateway and DNS
host 1 on that subnet. There is no DHCP and no IPv6. UDP port 41641 is let in from outside: tailscaled should keep it (its default), so that
others have a chance of a direct connection. The MTU is set from outside. Nothing in the image may depend on the network to finish booting.

**Logging in from the runtime**: OpenSSH on port 22, root with a key. setup.sh waits for this and for nothing else; it counts as up
when `ssh root@... true` works. Also on 8022, for people whom Tailscale SSH does not know. Passwords are off.
The account of the person is `agent`, uid 1000, sudo without a password, group docker.

**The seed**: the directory `seed` inside the shared directory `hostfs=DIR` (hostfs of Linux 7.4 follows no link out of it), mounted with
`mount -t hostfs -o ro,$(sed -n 's/.*\bdot-bridge-guest\.seed=\([^ ]*\).*/\1/p' /proc/cmdline) none DIR`. Only `rw/` in it can be written. All files are optional.

Version 2 has more files (podos vm/SEED.md). setup.sh reads `rw/state` there in place of `rw/alive` and `rw/end`, and
guest_up.py uses `ca/` and `rw/ssh-host-keys`. A file that is older than the start of the kernel is of the life before.

| file | what the image does with it, at each boot, before the network and sshd |
| --- | --- |
| `hostname` | the machine's name, in /etc/hostname and /etc/hosts |
| `authorized_keys` | adds each line to root's and agent's keys, once; takes none away |
| `mounts` | lines `DIRECTORY PLACE`: `mount -t hostfs -o DIRECTORY none PLACE` (`/content /content`; `/drive /content/drive` when the host mounts shared storage) |
| `mirror` | a package mirror's address: once per machine, instead of archive.ubuntu.com and security.ubuntu.com in the sources |
| `modules/modules.builtin*` | into /lib/modules/$(uname -r), then `depmod`, so that `modprobe overlay` says yes |
| `router` | a new line when the network program outside has started again. The kernel connects the link again by itself. In a guest with an older one the service `dot-bridge-link` (trust.py) takes it down and up |
| `rw/ts-key` | Legacy raw inputs are refused. The installer joins over SSH with a verified, single-use tagged key. |
| `rw/tailnet-ip` | written by the image: the tailnet address, at each boot; absent when it is in no tailnet |
| `rw/expires`, `rw/notice` | when the runtime ends (as `date -d` reads it) and lines of text: read at each login and shown there. setup.sh writes them at any moment (a second line while the host is low on memory) |
| `rw/end` | written by the image at the very end of a shutdown: `reboot`, `poweroff` or `halt`. With `reboot` it is started again, with the other two it stays off, without a file it counts as a crash |
| `rw/alive` | written by the image every 10 seconds. Older than 120 seconds, or not there 600 seconds after the start, and no banner of sshd on port 22: the machine is started again, after up to 600 seconds when it waits for the runtime's disk |
| `rw/state` (version 2) | lines `state=` and `time=`, written each second while the machine starts, then each 10 seconds, and at the end of a shutdown with `reboot`, `poweroff` or `halt`. The same limits as for `rw/alive` and the same answers as for `rw/end` |

**The exit code of the kernel** (Linux 7.4) says what setup.sh does next, and `compute status` shows it in a sentence:

| code | what happened | what setup.sh does |
| --- | --- | --- |
| 0 | power-off or halt | the machine stays off |
| 10 | reboot | starts it again at once |
| 11 | panic | starts it again, later each time |
| 12 | a host process of the machine was lost | the same |
| 13 | a processor of the guest stood still for a minute | the same |
| 14 | the host refuses what the kernel needs | stops. The next `up` tries the next kernel |
| 15 | the host has too few processes or too little memory left | starts it again, later each time |
| other | ended from outside, or an error of the kernel | the same |

For standalone tagged enrollment, pass `--ts-token-file FILE --ts-tag TAG` to setup.sh up.
Use a host-only Tailscale API token with authority to create and revoke auth keys for that tag.
The installer verifies the issued policy, sends the one-off key on the guest SSH session's stdin, and revokes it by ID.
A raw auth key supplied by file or stdin has no verified policy and is refused.

**What setup.sh calls in it** (as root over SSH)
- `dot-bridge-guest-firstboot keys`, or `/usr/lib/podos/vm-seed keys` for version 2, keys on stdin: adds them now. `setup.sh up --keys` on a machine that runs.
- `systemctl start dot-bridge-guest-tailnet`, or `podos-vm-tailnet` for version 2: does the rows `rw/ts-key` and `rw/tailnet-ip` now, and has ended when it is done. It may be called again at any time.
- `mount -t hostfs -o /drive none /content/drive` and `umount -l /content/drive`, when the host mounts or unmounts shared storage.
- `apt-get update`, once on a new disk.
- `systemctl poweroff`, and `wall` with a message when the runtime's disk is nearly full, or available host memory is low.

**What must not be in it** (`image/audit.sh` checks it, build.sh stops on a finding): SSH host keys, machine id, random seed, authorized keys,
Tailscale state, Docker or containerd state, logs, passwords, tokens, tailnet addresses, names of hosts or people. The first boot
makes the machine's own host keys (`ssh-keygen -A`) and machine id (systemd).


## Installer directories

Pass `--root DIR` and `--state-dir DIR` before the command, or set
`DOT_BRIDGE_GUEST_ROOT` and `DOT_BRIDGE_GUEST_STATE_DIR`. Each parent gets a
`dot-bridge-guest` subdirectory. Use the same directories for the next
commands. Host paths passed to the kernel must be canonical absolute paths
without whitespace.

The default system installation uses the system data and
runtime directories. An unprivileged installation uses the current user's home.
`DOT_BRIDGE_GUEST_CONTENT` selects the optional host content directory.
`DOT_BRIDGE_GUEST_EPHEMERAL=1` enables the disposable-host disk and memory
defaults. An explicit `--sync` setting takes precedence.
