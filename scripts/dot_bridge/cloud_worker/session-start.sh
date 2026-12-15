#!/bin/sh
# cw-session-start: the start hook of the dot-bridge cloud worker. Idempotent; safe to run at any time.
#
# - starts the tailnet daemon when it is not running, in a new session (the command runner ends
#   the session of each command 1-2 minutes after it returns, and every process left in it);
# - prints one status block: setup facts, tailnet state, listeners, sudo, Docker.
#
# It never logs in and never reads or writes a key: the bridge on the operator's PC joins the node.
# Usage: cw-session-start [--status]   (--status: report only, start nothing)
set -u
NODE=$HOME/.dtn
TB=$HOME/.dtn-tailbridge
FACTS=$HOME/.local/state/dot-bridge-cloud-worker/setup.json
start=1
[ "${1:-}" = --status ] && start=0

backend() { sh "$TB" cloud status --prefix "$NODE" 2>/dev/null | sed -n 's/^backend=//p'; }

if [ ! -f "$TB" ] || [ ! -f "$NODE/bridge.sh" ]; then
  echo "tailnet: not installed (see ~/.local/state/dot-bridge-cloud-worker/setup.log)"
else
  state=$(backend)
  case $state in
    Running|NeedsLogin|NeedsMachineAuth|Starting) ;;
    *)
      if [ "$start" = 1 ]; then
        setsid -w sh "$TB" cloud start --prefix "$NODE" < /dev/null > /dev/null 2>&1
        state=$(backend)
      fi ;;
  esac
  echo "tailnet: backend=${state:-stopped}"
  case $state in
    NeedsLogin) echo "tailnet: logged out; ask the bridge (the operator's PC) for a join. Never log in from here." ;;
    Running) echo "tailnet: joined (addresses and names stay out of replies and logs)" ;;
  esac
  echo "tailnet: SOCKS5 127.0.0.1:1055, HTTP proxy 127.0.0.1:1056 (tailnet destinations only while Running)"
fi
if [ -r "$FACTS" ]; then
  python3 - "$FACTS" <<'PY'
import json, sys
f = json.load(open(sys.argv[1], encoding="utf-8"))
s = f.get("setup", {})
print("setup: as_root=%s sudo=%s apt=%s failed=%s" % (s.get("as_root"), s.get("sudo"), s.get("apt"),
      ",".join(s.get("steps_failed") or []) or "none"))
PY
fi
if sudo -n true 2>/dev/null; then echo "sudo: passwordless"; else echo "sudo: none (use rootbox for root-only tasks)"; fi
if docker info > /dev/null 2>&1; then echo "docker: rootless daemon reachable (rootbox works)"; else echo "docker: not reachable"; fi
