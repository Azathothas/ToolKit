#!/bin/sh
# install.sh: the install script of the "dot-bridge cloud worker" Codex Cloud environment.
#
# `dot_bridge cloudenv` (cloud_worker_env.py) renders it: the payload marker line becomes one
# `cw_file NAME MODE SHA256 BASE64` line per payload file, and the skill-dirs marker the skill roots.
# The rendered script is what the config stores. Do not edit a rendered copy.
#
# It is safe as root and as the worker account, and it is idempotent:
#   root     apt packages over https, sudo with a passwordless rule for the worker account (checked
#            with visudo), /etc/profile.d, then the userland half as that account.
#   not root the userland half only. It installs the static equivalents into ~/.local.
# The userland half (userland.sh) installs the toolchains, the logged-out tailnet node, the skills,
# the shell environment and /workspace/AGENTS.md, and writes /workspace/.dot-bridge-setup.json.
#
# The script exits 0 unless the payload is damaged: a failed step is recorded in the facts file
# and the log, and the environment stays usable without it.
set -u
umask 022
CW_STARTED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
CW_SETUP_UID=$(id -u)
# shellcheck disable=SC2088  # userland.sh expands the ~ of each skill root itself
CW_SKILL_DIRS='@@SKILL_DIRS@@'
CW_APT=skipped
CW_SUDO=absent
CW_SYSTEM_FAILED=''
export DEBIAN_FRONTEND=noninteractive
if [ "$CW_SETUP_UID" = 0 ]; then
  CW_AS_ROOT=1
  LOG=/var/log/dot-bridge-cloud-worker.log
else
  CW_AS_ROOT=0
  LOG=$HOME/.local/state/dot-bridge-cloud-worker/install.log
  mkdir -p "${LOG%/*}"
fi
: > "$LOG" || LOG=/dev/null
CW_DIR=$(mktemp -d /tmp/dot-bridge-cw.XXXXXX) || exit 1
chmod 755 "$CW_DIR"
say() { printf '%s\n' "$*"; printf '%s\n' "$*" >> "$LOG"; }

cw_file() { # cw_file NAME MODE SHA256 BASE64: decode one payload file and verify it
  case "$4" in
    gz:*) printf '%s' "${4#gz:}" | base64 -d | gzip -dc ;;
    *) printf '%s' "$4" | base64 -d ;;
  esac > "$CW_DIR/$1" || { say "payload: $1 does not decode"; exit 1; }
  echo "$3  $CW_DIR/$1" | sha256sum -c --quiet >/dev/null 2>&1 || { say "payload: $1 checksum mismatch"; exit 1; }
  chmod "$2" "$CW_DIR/$1"
}
cw_file @@PAYLOAD@@

sys_step() { # sys_step NAME: a root step with set -e, logged
  n=$1
  printf '== %s %s\n' "$n" "$(date -u +%H:%M:%S)" >> "$LOG"
  # Not inside an if or a && list: there, sh ignores set -e.
  (
    set -e
    case $n in
      apt) apt_packages ;;
      sudo) sudo_rule ;;
      profile-d) profile_d ;;
      own-programs) own_programs ;;
      link-tools) link_tools ;;
      workspace-files) workspace_files ;;
      *) echo "unknown system step: $n"; exit 1 ;;
    esac
  ) >> "$LOG" 2>&1
  step_rc=$?
  if [ "$step_rc" = 0 ]; then printf '%s ok\n' "$n" >> "$LOG"; else
    CW_SYSTEM_FAILED="${CW_SYSTEM_FAILED:+$CW_SYSTEM_FAILED }$n"; printf '%s FAILED (exit %s)\n' "$n" "$step_rc" >> "$LOG"
  fi
  return "$step_rc"
}

# Debian packages for a development container, from host.sh BASE_PACKAGES and vps-setup's basic
# level, without the host services (ssh server, chrony, auditd, ...).
APT_PACKAGES='sudo ca-certificates curl wget git build-essential pkg-config cmake ninja-build jq ripgrep
fd-find tmux unzip zip xz-utils zstd bzip2 rsync openssh-client iproute2 iputils-ping bind9-dnsutils
netcat-openbsd file tree less htop lsof strace psmisc procps shellcheck sqlite3 vim-tiny nano time
python3-venv python3-pip'

apt_https() { # the egress proxy refuses port 80: move the Debian sources to https
  for f in /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list; do
    [ -f "$f" ] && sed -i 's#http://deb.debian.org#https://deb.debian.org#g; s#http://security.debian.org#https://security.debian.org#g' "$f"
  done
  # A TLS-intercepting proxy: give apt the CA bundle the environment names.
  ca=${SSL_CERT_FILE:-${CURL_CA_BUNDLE:-${REQUESTS_CA_BUNDLE:-}}}
  if [ -n "$ca" ] && [ -r "$ca" ]; then
    printf 'Acquire::https::CaInfo "%s";\n' "$ca" > /etc/apt/apt.conf.d/90dot-bridge-ca
  fi
  return 0
}

apt_packages() {
  apt-get update -q || { apt_https; apt-get update -q; }
  # shellcheck disable=SC2086  # a list of package names
  if ! apt-get install -y -q --no-install-recommends $APT_PACKAGES; then
    # One missing name fails the whole call: install the rest one by one.
    missing=''
    for p in $APT_PACKAGES; do apt-get install -y -q --no-install-recommends "$p" || missing="$missing $p"; done
    [ -z "$missing" ] || { echo "not installed:$missing"; return 1; }
  fi
}

sudo_rule() { # passwordless sudo for the worker account, checked before it is installed
  command -v sudo >/dev/null 2>&1 || { echo "sudo is not installed"; return 1; }
  f=/etc/sudoers.d/90-dot-bridge-agent
  printf '%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$CW_USER" > "$f.tmp"
  chmod 0440 "$f.tmp"
  visudo -cf "$f.tmp"
  mv -f "$f.tmp" "$f"
  visudo -c
}

profile_d() { # login shells of every account read the worker's env.sh, when it has one
  cat > /etc/profile.d/dot-bridge-cloud-worker.sh <<'EOF'
# dot-bridge cloud worker: the account's own environment file (PATH for Go, Rust and ~/.local/bin).
[ -r "$HOME/.local/share/dot-bridge-cloud-worker/env.sh" ] && . "$HOME/.local/share/dot-bridge-cloud-worker/env.sh"
EOF
  chmod 644 /etc/profile.d/dot-bridge-cloud-worker.sh
}

own_programs() { # root: the attested programs move out of the home, where the account can only read them
  p=/opt/dot-bridge-cloud-worker
  install -d -m 755 "$p"
  for f in share/dot-bridge-cloud-worker/lease-sshd.py share/dot-bridge-cloud-worker/lease-sshd.conf \
    share/dot-bridge-cloud-worker/isolate.sh share/dot-bridge-cloud-worker/env.sh \
    share/dot-bridge-cloud-worker/pins.tsv bin/dbrelay bin/rootbox bin/cw-session-start bin/podportal; do
    [ "$f" != bin/podportal ] || [ -e "$CW_HOME/.local/$f" ] || continue # its pin is open
    mode=644
    case $f in bin/*) mode=755 ;; esac
    install -m "$mode" "$CW_HOME/.local/$f" "$p/${f##*/}"
    ln -sfn "$p/${f##*/}" "$CW_HOME/.local/$f"
    chown -h "$CW_USER:" "$CW_HOME/.local/$f"
  done
}

link_tools() { # non-login shells: the worker's tools on the system PATH as well
  for b in "$CW_HOME"/.local/bin/*; do
    [ -x "$b" ] || continue
    [ -e "/usr/local/bin/${b##*/}" ] || command -v "${b##*/}" >/dev/null 2>&1 || ln -s "$b" "/usr/local/bin/${b##*/}"
  done
}

workspace_files() { # root: /workspace can belong to root; give the agent's copies their place there
  mkdir -p /workspace
  f=$CW_HOME/.local/state/dot-bridge-cloud-worker/setup.json
  [ -f "$f" ] && install -m 644 -o "$CW_USER" "$f" /workspace/.dot-bridge-setup.json
}

if [ "$CW_AS_ROOT" = 1 ]; then
  if getent passwd agent >/dev/null 2>&1; then CW_USER=agent; else CW_USER=$(getent passwd 1000 | cut -d: -f1); fi
  CW_HOME=$(getent passwd "$CW_USER" 2>/dev/null | cut -d: -f6)
  sys_step apt
  if [ "$step_rc" = 0 ]; then CW_APT=ok; else CW_APT=failed; fi
  if [ -n "$CW_USER" ] && [ -n "$CW_HOME" ]; then
    sys_step sudo
    if [ "$step_rc" = 0 ]; then CW_SUDO=configured; else CW_SUDO=failed; fi
  fi
  sys_step profile-d
else
  CW_USER=$(id -un)
  CW_HOME=$HOME
  command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null && CW_SUDO=present
fi

export CW_DIR CW_AS_ROOT CW_SUDO CW_APT CW_SYSTEM_FAILED CW_SETUP_UID CW_STARTED CW_SKILL_DIRS
if [ -z "$CW_USER" ] || [ -z "$CW_HOME" ]; then
  say "dot-bridge cloud worker setup: failed: no worker account"
elif [ "$CW_AS_ROOT" = 1 ]; then
  # su keeps the environment except HOME, SHELL, USER and LOGNAME, which it sets for the account.
  if command -v runuser >/dev/null 2>&1; then
    runuser -u "$CW_USER" -- env HOME="$CW_HOME" USER="$CW_USER" LOGNAME="$CW_USER" sh "$CW_DIR/userland.sh"
  else
    su -s /bin/sh "$CW_USER" -c "sh \"\$CW_DIR/userland.sh\""
  fi 2>&1 | tail -n 1 | tee -a "$LOG"
  sys_step own-programs
  sys_step link-tools
  sys_step workspace-files
  cat "$CW_HOME/.local/state/dot-bridge-cloud-worker/setup.log" >> "$LOG" 2>/dev/null
else
  sh "$CW_DIR/userland.sh" 2>&1 | tail -n 1 | tee -a "$LOG"
fi
rm -rf "$CW_DIR"
say "dot-bridge cloud worker setup: done as uid $CW_SETUP_UID (log $LOG)"
exit 0
