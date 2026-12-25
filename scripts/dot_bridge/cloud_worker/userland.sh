#!/bin/sh
# userland.sh: the per-user half of the dot-bridge cloud worker setup. install.sh runs it as the
# worker account (`agent`), as root or not. Everything here lands under $HOME, so the result is the
# same whether the setup had root.
#
# Input (environment): CW_DIR, the decoded payload directory; CW_AS_ROOT 0|1; CW_SUDO, CW_APT,
# CW_SYSTEM_FAILED, CW_SETUP_UID and CW_STARTED from the system half; CW_SKILL_DIRS, the skill
# roots (space-separated, `~` for $HOME).
#
# Every step runs in a subshell with set -e, so a failed command or a checksum mismatch fails that
# step only. The log is $HOME/.local/state/dot-bridge-cloud-worker/setup.log. The facts go to
# /workspace/.dot-bridge-setup.json (no secrets) and the same file in the state directory.
set -u
umask 022
: "${CW_DIR:?}" "${CW_AS_ROOT:=0}" "${CW_SUDO:=absent}" "${CW_APT:=skipped}" "${CW_SYSTEM_FAILED:=}"
: "${CW_SETUP_UID:=$(id -u)}" "${CW_STARTED:=$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
: "${CW_SKILL_DIRS:=~/.agents/skills}"
BIN=$HOME/.local/bin
OPT=$HOME/.local/opt
SHARE=$HOME/.local/share/dot-bridge-cloud-worker
STATE=$HOME/.local/state/dot-bridge-cloud-worker
CACHE=$HOME/.cache/dot-bridge-cloud-worker
PINS=$CW_DIR/pins.tsv
NODE=$HOME/.dtn
TB=$HOME/.dtn-tailbridge
LOG=$STATE/setup.log
RELAY=${DOT_BRIDGE_TS_CONTROL_RELAY:-}
TAG=tag:dot-cloud-workers
mkdir -p "$BIN" "$OPT" "$SHARE/installed" "$STATE" "$CACHE" || exit 1
# Every tool this setup runs keeps its own config, caches and data in compute's state directory, never in
# the platform's dot directories (Go writes telemetry on every invocation otherwise).
account_xdg_config=${XDG_CONFIG_HOME:-$HOME/.config}
# shellcheck disable=SC1091
. "$CW_DIR/isolate.sh" && cw_isolate "$STATE/xdg" || exit 1
# Marks the start of this bake, so a check can list anything written since in the platform's directories.
: > "$STATE/bake-started"
PATH=$BIN:$HOME/.cargo/bin:$PATH
export PATH
failed=''
done_steps=''

step() { # step NAME COMMAND...: run with set -e, log, record the outcome
  n=$1; shift
  printf '== %s %s\n' "$n" "$(date -u +%H:%M:%S)" >> "$LOG"
  # Not inside an if or a && list: there, sh ignores set -e.
  ( set -e; "$@" ) >> "$LOG" 2>&1
  rc=$?
  if [ "$rc" = 0 ]; then
    done_steps="${done_steps:+$done_steps }$n"; printf '%s ok\n' "$n" >> "$LOG"
  else
    failed="${failed:+$failed }$n"; printf '%s FAILED (exit %s)\n' "$n" "$rc" >> "$LOG"
  fi
}

pin() { # pin NAME FIELD: one field of a pins.tsv row (FIELD 2..7)
  awk -F '\t' -v n="$1" -v f="$2" '$1 == n && $0 !~ /^#/ {
    if (f == 4) sub(/^PINNED_SHA256=/, "", $4)
    print $f; exit
  }' "$PINS"
}

fetch() { # fetch URL SHA256 OUT: download once into the cache, verify, copy to OUT
  f_url=$1 f_sum=$2 f_out=$3
  case $f_sum in *[!0-9a-f]*|'') echo "bad pin for $f_url"; return 1 ;; esac
  [ "${#f_sum}" = 64 ] || { echo "bad pin for $f_url"; return 1; }
  f_c=$CACHE/$f_sum
  if ! { [ -f "$f_c" ] && echo "$f_sum  $f_c" | sha256sum -c --quiet >/dev/null 2>&1; }; then
    curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 30 --max-time 900 -o "$f_c.part" "$f_url"
    if ! echo "$f_sum  $f_c.part" | sha256sum -c --quiet; then
      rm -f "$f_c.part"; echo "checksum mismatch: $f_url"; return 1
    fi
    mv -f "$f_c.part" "$f_c"
  fi
  cp -f "$f_c" "$f_out"
}

installed() { # installed NAME VERSION: the marker says this version is in place
  [ "$(cat "$SHARE/installed/$1" 2>/dev/null)" = "$2" ]
}

mark() { printf '%s\n' "$2" > "$SHARE/installed/$1"; }

unpack() { # unpack KIND FILE DIR
  mkdir -p "$3"
  case $1 in
    tgz|tree) tar -xzf "$2" -C "$3" ;;
    txz) tar -xJf "$2" -C "$3" ;;
    zip) if command -v unzip >/dev/null 2>&1; then unzip -q -o "$2" -d "$3"; else python3 -m zipfile -e "$2" "$3"; fi ;;
    *) return 1 ;;
  esac
}

tool() { # tool NAME: install one pins.tsv row of kind bin, tgz, txz, zip or tree
  t_name=$1
  t_ver=$(pin "$t_name" 2) t_url=$(pin "$t_name" 3) t_sum=$(pin "$t_name" 4)
  t_kind=$(pin "$t_name" 5) t_member=$(pin "$t_name" 6) t_only=$(pin "$t_name" 7)
  [ -n "$t_ver" ] || { echo "no pin for $t_name"; return 1; }
  if [ "$t_only" = userland ] && ! installed "$t_name" "$t_ver"; then
    # A system copy (apt, when the setup had root) wins; this is the userland equivalent.
    t_have=$(command -v "$t_name" 2>/dev/null || :)
    [ -z "$t_have" ] || t_have=$(readlink -f "$t_have")
    case $t_have in ''|"$BIN"/*|"$OPT"/*) ;; *) echo "$t_name: system copy at $t_have"; return 0 ;; esac
  fi
  installed "$t_name" "$t_ver" && return 0
  t_tmp=$(mktemp -d)
  fetch "$t_url" "$t_sum" "$t_tmp/dl"
  case $t_kind in
    bin) install -m 755 "$t_tmp/dl" "$BIN/$t_name" ;;
    tgz|txz|zip)
      unpack "$t_kind" "$t_tmp/dl" "$t_tmp/x"
      # `*` in the member matches the archive's top directory.
      t_src=$(find "$t_tmp/x" -type f -path "$t_tmp/x/$t_member" | head -n 1)
      [ -n "$t_src" ] || { echo "$t_name: $t_member not in the archive"; return 1; }
      install -m 755 "$t_src" "$BIN/$t_name" ;;
    tree)
      unpack "$t_kind" "$t_tmp/dl" "$t_tmp/x"
      t_top=$(find "$t_tmp/x" -mindepth 1 -maxdepth 1 -type d | head -n 1)
      [ -n "$t_top" ] || { echo "$t_name: empty archive"; return 1; }
      rm -rf "$OPT/$t_name-$t_ver"
      mv "$t_top" "$OPT/$t_name-$t_ver"
      ln -sfn "$OPT/$t_name-$t_ver" "$OPT/$t_name"
      old_ifs=$IFS; IFS=,
      for t_b in $t_member; do ln -sf "$OPT/$t_name/$t_b" "$BIN/$(basename "$t_b")"; done
      IFS=$old_ifs ;;
    *) echo "$t_name: kind $t_kind is not a tool"; return 1 ;;
  esac
  rm -rf "$t_tmp"
  mark "$t_name" "$t_ver"
}

payload() { # the helpers, the shell environment and the pins
  install -m 755 "$CW_DIR/session-start.sh" "$BIN/cw-session-start"
  install -m 755 "$CW_DIR/rootbox" "$BIN/rootbox"
  install -m 644 "$CW_DIR/pins.tsv" "$SHARE/pins.tsv"
  # Never in the platform's own dot directories (its state): only under ~/.local.
  install -m 644 "$CW_DIR/env.sh" "$SHARE/env.sh"
  # Debian's fd-find names the binary fdfind.
  if ! command -v fd >/dev/null 2>&1 && command -v fdfind >/dev/null 2>&1; then
    ln -sf "$(command -v fdfind)" "$BIN/fd"
  fi
}

shell_env() { # read env.sh from login shells and from bash before its interactive guard
  line=$(cat <<'EOF'
[ -r "$HOME/.local/share/dot-bridge-cloud-worker/env.sh" ] && . "$HOME/.local/share/dot-bridge-cloud-worker/env.sh" # dot-bridge cloud worker
EOF
  )
  touch "$HOME/.profile" "$HOME/.bashrc"
  grep -qxF "$line" "$HOME/.profile" || printf '%s\n' "$line" >> "$HOME/.profile"
  if ! grep -qxF "$line" "$HOME/.bashrc"; then
    { printf '%s\n' "$line"; cat "$HOME/.bashrc"; } > "$HOME/.bashrc.cw" && mv -f "$HOME/.bashrc.cw" "$HOME/.bashrc"
  fi
}

git_defaults() { # only where the account has no value; never a name or an email
  for kv in init.defaultBranch=main pull.ff=only push.autoSetupRemote=true fetch.prune=true \
            diff.algorithm=histogram rerere.enabled=true; do
    k=${kv%%=*} v=${kv#*=}
    # Written to ~/.gitconfig explicitly: --global would otherwise edit the platform's XDG git config when
    # only that file exists. Git reads both.
    # Suppress repository discovery while retaining the system, account and command scopes.
    if GIT_DIR=/dev/null XDG_CONFIG_HOME="$account_xdg_config" git config --includes --get "$k" >/dev/null; then
      continue
    else
      [ "$?" -eq 1 ] || return 1
    fi
    # A symlinked ~/.gitconfig may point into the platform's XDG config; Git writes through the link.
    [ -L "$HOME/.gitconfig" ] && continue
    git config --file "$HOME/.gitconfig" "$k" "$v"
  done
}

compute_tools() {
  build=$(mktemp -d)
  cp "$CW_DIR"/main.go "$CW_DIR"/session.go "$CW_DIR"/ws_dial.go "$CW_DIR"/go.mod "$CW_DIR"/dbrelay.sha256 "$build/"
  (cd "$build" && sh "$CW_DIR/build-relay.sh")
  install -m 755 "$build/dbrelay" "$BIN/dbrelay"
  if [ "$(pin podportal 2)" != - ]; then # an open pin: dbrelay serves the portal
    fetch "$(pin podportal 3)" "$(pin podportal 4)" "$build/podportal"
    install -m 755 "$build/podportal" "$BIN/podportal"
  fi
  install -m 644 "$CW_DIR/lease-sshd.conf" "$CW_DIR/lease-sshd.py" "$CW_DIR/isolate.sh" "$SHARE/"
  prefix=$OPT/compute-packages
  mkdir -p "$prefix"
  while read -r name url sum; do
    fetch "$url" "${sum#PINNED_SHA256=}" "$build/archive"
    if [ "$name" = claude ]; then
      tar xzf "$build/archive" -C "$build" package/claude
      install -m 755 "$build/package/claude" "$BIN/claude"
    else
      dpkg-deb -x "$build/archive" "$prefix"
    fi
  done < "$CW_DIR/compute-packages.tsv"
  for name in tmux rsync nc; do
    file=$name
    [ "$name" != nc ] || file=nc.openbsd
    printf '#!/bin/sh\nexport LD_LIBRARY_PATH="%s/usr/lib/x86_64-linux-gnu"\nexec "%s/usr/bin/%s" "$@"\n' \
      "$prefix" "$prefix" "$file" > "$BIN/$name"
    chmod 755 "$BIN/$name"
  done
  rm -rf "$build"
}

go_toolchain() { tool go; go version; }

rust_toolchain() {
  r_ver=$(pin rust 2) u_ver=$(pin rustup 2)
  if ! installed rust "$r_ver"; then
    r_tmp=$(mktemp -d)
    fetch "$(pin rustup 3)" "$(pin rustup 4)" "$r_tmp/rustup-init"
    chmod 755 "$r_tmp/rustup-init"
    "$r_tmp/rustup-init" -y -q --no-modify-path --profile minimal --default-toolchain "$r_ver" \
      -c rustfmt -c clippy
    rm -rf "$r_tmp"
    mark rustup "$u_ver"; mark rust "$r_ver"
  fi
  for b in "$HOME"/.cargo/bin/*; do [ -e "$BIN/${b##*/}" ] || ln -s "$b" "$BIN/${b##*/}"; done
  rustc --version; cargo --version
}

# The tailnet node: rootless, userspace, ephemeral, logged out. The bridge on the operator's PC
# mints a single-use key and joins it later (tailnet_worker.py); nothing here holds a key.
tailbridge_node() {
  tb_used=''
  for tb_row in tailbridge tailbridge-fallback; do
    if fetch "$(pin "$tb_row" 3)" "$(pin "$tb_row" 4)" "$TB.part"; then
      mv -f "$TB.part" "$TB"; chmod 700 "$TB"; tb_used=$tb_row; break
    fi
  done
  [ -n "$tb_used" ] || { echo "tailbridge: no pinned copy could be fetched"; return 1; }
  printf '%s\n' "$tb_used $(pin "$tb_used" 2)" > "$SHARE/tailbridge.pin"
  native_stock=0; grep -q -- '--derp-ws-stock' "$TB" && native_stock=1
  native_ids=0; grep -q 'TAILBRIDGE_ID_HELPER' "$TB" && native_ids=1
  set -- cloud install --ephemeral --persistence none --no-login --prefix "$NODE" --hostname dot-cw \
    --tags "$TAG" --socks5-listen 127.0.0.1:1055 --http-proxy-listen 127.0.0.1:1056
  case "$RELAY" in
    ''|off|none) ;;
    https://*) set -- "$@" --control-relay "$RELAY" ;;
    *) echo "Invalid DOT_BRIDGE_TS_CONTROL_RELAY" >&2; return 1 ;;
  esac
  [ "$native_stock" = 1 ] && set -- "$@" --derp-ws-stock
  # A new session: the command runner ends the session of each command after it returns.
  setsid -w sh "$TB" "$@" < /dev/null
  changed=0
  knob='export TS_DEBUG_DERP_WS_CLIENT=true'
  if [ "$native_stock" = 0 ] && ! grep -qxF "$knob" "$NODE/environment.sh"; then
    printf '%s\n' "$knob" >> "$NODE/environment.sh"; changed=1
  fi
  if [ "$native_ids" = 0 ]; then
    mkdir -p "$NODE/ssh-user-bin"
    { printf "#!/bin/sh\nDTN_USER='%s'\nDTN_UID='%s'\n" "$(id -un)" "$(id -u)"; cat "$CW_DIR/id-helper"; } \
      > "$NODE/ssh-user-bin/id"
    chmod 700 "$NODE/ssh-user-bin/id"; changed=1
  fi
  if [ "$changed" = 1 ]; then
    setsid -w sh "$TB" cloud stop --prefix "$NODE" < /dev/null || :
    setsid -w sh "$TB" cloud start --prefix "$NODE" < /dev/null
  fi
  printf 'native=stock:%s,ids:%s\n' "$native_stock" "$native_ids"
  sh "$TB" cloud status --prefix "$NODE" || : # exit 2 while logged out
}

skills() {
  s_tmp=$(mktemp -d)
  mkdir -p "$s_tmp/tailbridge" "$s_tmp/cloud-worker-ops"
  sh "$TB" skill > "$s_tmp/tailbridge/SKILL.md"
  grep -q '^name: tailbridge' "$s_tmp/tailbridge/SKILL.md"
  cp "$CW_DIR/cloud-worker-ops.md" "$s_tmp/cloud-worker-ops/SKILL.md"
  for d in $CW_SKILL_DIRS; do
    case $d in "~"/*) d=$HOME/${d#"~/"} ;; esac
    for s in tailbridge cloud-worker-ops; do
      mkdir -p "$d/$s"; install -m 644 "$s_tmp/$s/SKILL.md" "$d/$s/SKILL.md"
    done
  done
  rm -rf "$s_tmp"
}

agents_md() {
  # Publish a complete file without replacing either workspace guide, even on a race.
  python3 - "$CW_DIR/AGENTS.md" "$SHARE" <<'PY'
import os, pathlib, sys, tempfile
src, share = map(pathlib.Path, sys.argv[1:])
data = src.read_bytes()
workspace = pathlib.Path("/workspace")
for target in (workspace / "AGENTS.md", workspace / "AGENTS.dot-bridge.md", share / "AGENTS.md"):
    try:
        if target.is_symlink():
            continue
        if target.exists():
            if not target.is_file() or target.read_bytes() != data:
                continue
        else:
            with tempfile.NamedTemporaryFile(dir=target.parent) as tmp:
                tmp.write(data)
                tmp.flush()
                os.chmod(tmp.name, 0o644)
                os.link(tmp.name, target)
        break
    except OSError:
        continue
else:
    with tempfile.NamedTemporaryFile(dir=share, prefix="AGENTS-", suffix=".md", delete=False) as tmp:
        tmp.write(data)
        target = pathlib.Path(tmp.name)
print(target)
PY
}

: > "$LOG"
step payload payload
step shell-env shell_env
step git git_defaults
step tailbridge tailbridge_node
step skills skills
instructions_path=$(agents_md 2>> "$LOG")
step agents-md test -n "$instructions_path"
for s in rg fd jq yq shellcheck ninja cmake soar; do step "$s" tool "$s"; done
step go go_toolchain
step compute-tools compute_tools
step rust rust_toolchain

# Facts for the bridge, the start hook and the agent. No secrets, no addresses, no node ids.
version_of() { # version_of CMD ARGS...: the first line of its output, or a dash
  command -v "$1" >/dev/null 2>&1 || { printf -- -; return 0; }
  v=$("$@" 2>&1 | head -n 1)
  printf '%s' "${v:--}"
}
CW_FINISHED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
export CW_FINISHED CW_AS_ROOT CW_SUDO CW_APT CW_SYSTEM_FAILED CW_SETUP_UID CW_STARTED
CW_FAILED=$failed CW_DONE=$done_steps CW_USER=$(id -un) CW_UID=$(id -u)
CW_TB_PIN=$(cat "$SHARE/tailbridge.pin" 2>/dev/null || :)
CW_TB_STATE=$(sh "$TB" cloud status --prefix "$NODE" 2>/dev/null | sed -n 's/^backend=//p')
CW_V_GO=$(version_of go version) CW_V_RUST=$(version_of rustc --version)
CW_V_CARGO=$(version_of cargo --version) CW_V_RG=$(version_of rg --version)
CW_V_FD=$(version_of fd --version) CW_V_JQ=$(version_of jq --version)
CW_V_YQ=$(version_of yq --version) CW_V_SHELLCHECK=$(shellcheck --version 2>/dev/null | sed -n 's/^version: //p')
CW_V_CMAKE=$(version_of cmake --version) CW_V_NINJA=$(version_of ninja --version)
CW_V_SOAR=$(version_of soar --version) CW_V_PYTHON=$(version_of python3 --version)
CW_V_UV=$(version_of uv --version) CW_V_NODE=$(version_of node --version)
CW_V_GCC=$(version_of gcc --version) CW_V_DOCKER=$(version_of docker --version)
CW_V_TMUX=$(version_of tmux -V)
export CW_FAILED CW_DONE CW_USER CW_UID CW_TB_PIN CW_TB_STATE CW_SKILL_DIRS
export CW_V_GO CW_V_RUST CW_V_CARGO CW_V_RG CW_V_FD CW_V_JQ CW_V_YQ CW_V_SHELLCHECK CW_V_CMAKE
export CW_V_NINJA CW_V_SOAR CW_V_PYTHON CW_V_UV CW_V_NODE CW_V_GCC CW_V_DOCKER CW_V_TMUX
python3 - "$STATE/setup.json" "$instructions_path" <<'PY'
import json, os, sys
e = os.environ
facts = {
    "version": 1,
    "setup": {
        "instructions_path": sys.argv[2] or None,
        "uid": int(e["CW_SETUP_UID"]), "as_root": e["CW_AS_ROOT"] == "1", "user": e["CW_USER"],
        "user_uid": int(e["CW_UID"]), "sudo": e["CW_SUDO"], "apt": e["CW_APT"],
        "started_at": e["CW_STARTED"], "finished_at": e["CW_FINISHED"],
        "steps_ok": e["CW_DONE"].split(), "steps_failed": (e["CW_SYSTEM_FAILED"] + " " + e["CW_FAILED"]).split(),
    },
    "tailbridge": {"pin": e["CW_TB_PIN"] or None, "backend": e["CW_TB_STATE"] or None, "prefix": "~/.dtn",
                   "socks5": "127.0.0.1:1055", "http_proxy": "127.0.0.1:1056"},
    "skills": e["CW_SKILL_DIRS"].split(),
    "tools": {k[5:].lower(): v for k, v in sorted(e.items()) if k.startswith("CW_V_")},
}
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(facts, fh, indent=1, sort_keys=True)
    fh.write("\n")
PY
cp -f "$STATE/setup.json" /workspace/.dot-bridge-setup.json 2>/dev/null || :
if [ -n "$failed" ]; then echo "userland: failed: $failed"; exit 1; fi
echo "userland: ok"
