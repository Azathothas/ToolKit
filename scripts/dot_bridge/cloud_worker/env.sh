# shellcheck shell=sh
# env.sh: the dot-bridge cloud worker's shell environment. POSIX sh; read by ~/.profile, by the top
# of ~/.bashrc and, when the setup had root, by /etc/profile.d. Reading it twice changes nothing.

if [ -f "$HOME/.local/state/dot-bridge-cloud-worker/exchange/pending.json" ]; then
  /usr/bin/python3 -IB "$HOME/.local/state/dot-bridge-cloud-worker/exchange/recover.py" recover </dev/null >/dev/null || {
    echo 'Workspace recovery failed. Inspect the incoming directory before continuing.' >&2
    case $- in *i*) ;; *) exit 1 ;; esac
  }
fi

cw_path_add() { # cw_path_add DIR: prepend DIR once, only when it exists
  [ -d "$1" ] || return 0
  case ":$PATH:" in *":$1:"*) ;; *) PATH=$1:$PATH ;; esac
}
cw_path_add "$HOME/.local/opt/go/bin"
cw_path_add "$HOME/go/bin"
cw_path_add "$HOME/.cargo/bin"
cw_path_add "$HOME/.local/bin"
export PATH
unset -f cw_path_add

export GOPATH="${GOPATH:-$HOME/go}"
# npm global installs go to ~/.local (no root needed).
export NPM_CONFIG_PREFIX="${NPM_CONFIG_PREFIX:-$HOME/.local}"
export EDITOR="${EDITOR:-vi}"
export PAGER="${PAGER:-less}"
export LESS="${LESS:--FRX}"
# The tailnet node's loopback listeners; tailnet destinations only, and only while it is joined.
export CW_TAILNET_SOCKS5=127.0.0.1:1055
export CW_TAILNET_HTTP_PROXY=http://127.0.0.1:1056

case $- in
  *i*)
    alias ll='ls -alF'
    alias la='ls -A'
    alias gs='git status -sb'
    alias gl='git log --oneline --graph -20'
    alias cw-status='cw-session-start --status'
    ;;
esac
