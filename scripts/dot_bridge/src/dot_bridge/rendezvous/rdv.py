"""Operator CLI for the dbr-rendezvous Worker. Prints nothing secret: no tokens, no mint key, no account
identifiers, no workers.dev hostname.

    python rdv.py deploy --prod [--rotate-key]  production: wrangler deploy (OAuth login), then MINT_KEY over
                                          stdin; the key and the base URL go to the DPAPI store (.state/store.dpapi)
    python rdv.py deploy --next           staging Worker dbr-rendezvous-next (wrangler-next.jsonc): same MINT_KEY,
                                          its own base URL (base_url_next); never rotates the key
    python rdv.py health [--next]         GET /healthz on 443 and on 80
    python rdv.py status LEASE [--next]   lease counters (admin)
    python rdv.py revoke LEASE [--next]   revoke one lease (admin)
    python rdv.py revoke-all --next|--prod   revoke every lease of that Worker in .state/leases.jsonl, check each is
                                          gone, and prune the rows that are gone from the ledger
    python rdv.py remove --prod           delete the production Worker with wrangler delete (asks for the Worker name
                                          typed back; not offered for --next)

--next selects the staging Worker for every command (it sets RDV_WORKER=next for rdvlib). During the 0.10.1
staging phase every command that changes production (deploy, revoke-all, remove) needs an explicit --prod.

    python rdv.py deploy --v0100          the frozen 0.10.0 Worker side by side, dbr-rendezvous-v0100
                                          (wrangler-v0100.jsonc, src/index-0.10.0.js): same MINT_KEY, its own base URL
                                          (base_url_v0100); never rotates the key. health/status/revoke/revoke-all
                                          take --v0100 too; remove --v0100 asks for the name typed back.
--v0100 is guarded like --prod: it must be named explicitly, it cannot be combined with --next or --prod, and
nothing ever selects it by default.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request

from dot_bridge.rendezvous import rdvlib as R

from dot_bridge.windows_console import terminal_options

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def wrangler(*args, stdin: bytes | None = None, timeout: int = 300):
    exe = shutil.which("wrangler") or shutil.which("wrangler.cmd")
    if not exe:
        raise SystemExit("wrangler not found on PATH")
    env = dict(os.environ)
    # Use wrangler's own OAuth login, as the operator's relay projects do; never an API token from the env.
    env["CLOUDFLARE_API_TOKEN"] = ""
    env["CF_API_TOKEN"] = ""
    env["WRANGLER_SEND_METRICS"] = "false"
    try:
        r = subprocess.run(
            [exe, *args],
            input=stdin,
            capture_output=True,
            cwd=R.WORKER_DIR,
            env=env,
            timeout=timeout,
            **terminal_options(),
        )
    finally:
        # wrangler caches the account (identifier and name) under worker/.wrangler; keep none of it here.
        shutil.rmtree(R.WORKER_DIR / ".wrangler", ignore_errors=True)
    return r.returncode, r.stdout.decode(errors="replace") + r.stderr.decode(errors="replace")


def deploy(rotate: bool, nxt: bool, v0100: bool = False) -> None:
    store = R.load_store()
    if v0100:
        # The frozen Worker shares the production mint key.
        if rotate:
            raise SystemExit("--rotate-key is refused with --v0100 (the key is shared with production)")
        if not store.get("mint_key"):
            raise SystemExit("no mint key in the store: production must be deployed first")
        config, url_re, key = (
            "wrangler-v0100.jsonc",
            r"https://dbr-rendezvous-v0100\.[a-z0-9-]+\.workers\.dev",
            "base_url_v0100",
        )
    elif nxt:
        # Staging shares production's MINT_KEY: rotating it here would revoke every production lease.
        if rotate:
            raise SystemExit("--rotate-key is refused with --next (the key is shared with production)")
        if not store.get("mint_key"):
            raise SystemExit("no mint key in the store: production must be deployed first")
        config, url_re, key = (
            "wrangler-next.jsonc",
            r"https://dbr-rendezvous-next\.[a-z0-9-]+\.workers\.dev",
            "base_url_next",
        )
    else:
        if rotate or not store.get("mint_key"):
            store["mint_key"] = secrets.token_hex(32)
            R.save_store(store)
            print("mint key: new (DPAPI store updated)")
        config, url_re, key = "wrangler.jsonc", r"https://dbr-rendezvous\.[a-z0-9-]+\.workers\.dev", "base_url"
    code, out = wrangler("deploy", "--config", config)
    m = re.search(url_re, out)
    print(R.redact("\n".join(line for line in out.splitlines() if line.strip())[-1500:]))
    if code != 0 or not m:
        raise SystemExit(f"deploy failed (rc {code})")
    store[key] = m.group(0)
    R.save_store(store)
    code, out = wrangler("secret", "put", "MINT_KEY", "--config", config, stdin=store["mint_key"].encode())
    print(R.redact(out.strip().splitlines()[-1] if out.strip() else ""))
    if code != 0:
        raise SystemExit(f"secret put failed (rc {code})")
    print("deployed; base URL stored (DPAPI)")


def health() -> None:
    base = R.base_url()
    for url in (base, base.replace("https://", "http://", 1)):
        t = time.monotonic()
        req = urllib.request.Request(url + "/healthz", headers={"User-Agent": "dbr-rendezvous-client/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode().strip()
                final = r.geturl().split(":", 1)[0]
                print(
                    json.dumps(
                        {
                            "scheme": url.split(":", 1)[0],
                            "http": r.status,
                            "final_scheme": final,
                            "body": body,
                            "seconds": round(time.monotonic() - t, 3),
                        }
                    )
                )
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"scheme": url.split(":", 1)[0], "error": R.redact(str(exc))[:120]}))


def revoke_all() -> None:
    seen, gone = set(), set()
    for row in R.ledger(R.target()):
        lease = row["lease"]
        if lease in seen:
            continue
        seen.add(lease)
        code, _ = R.revoke(lease)
        after, _ = R.status(lease)
        # 200 = revoked now; 404 = revoked earlier; 403 = expired (refused at the Worker). Afterwards: 403 or 404.
        print(
            json.dumps(
                {"lease": lease[:6] + "\u2026", "revoke_http": code, "status_after": after, "gone": after in (403, 404)}
            )
        )
        if after in (403, 404):
            gone.add(lease)
    # Prune this Worker's rows that are gone (the other Worker's rows are kept untouched).
    if gone and R.LEDGER.exists():
        me = R.target()
        keep = [
            x
            for x in R.LEDGER.read_text(encoding="utf-8").splitlines()
            if x.strip() and not (json.loads(x).get("worker", "prod") == me and json.loads(x)["lease"] in gone)
        ]
        tmp = R.LEDGER.with_suffix(".tmp")
        tmp.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
        tmp.replace(R.LEDGER)
    for row in R.unanswered(R.target()):
        ends = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(row["until"]))
        print(
            json.dumps(
                {
                    "unanswered_mint": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(row["asked"])),
                    "ends_by": ends,
                    "detail": "If the Worker made this lease, nobody has its tokens and it cannot be revoked by name.",
                }
            )
        )
    print(json.dumps({"checked": len(seen), "gone": len(gone), "pruned_rows_of": R.target()}))


def remove(name: str = R.WORKER_NAME, config: str = "wrangler.jsonc", key: str = "base_url") -> None:
    typed = input(
        f"This deletes the Worker {name}, its Durable Objects and every lease on it. "
        f"Type its name ({name}) to confirm: "
    )
    if typed.strip() != name:
        raise SystemExit("not confirmed; nothing deleted")
    code, out = wrangler("delete", "--name", name, "--force", "--config", config)
    print(R.redact(out.strip()[-800:]))
    if code == 0:
        store = R.load_store()
        store.pop(key, None)
        R.save_store(store)


if __name__ == "__main__":
    nxt = "--next" in sys.argv
    v0100 = "--v0100" in sys.argv
    prod = "--prod" in sys.argv
    if nxt and (v0100 or prod) or (v0100 and prod):
        raise SystemExit("refused: choose one of --next, --prod, --v0100")
    inherited = os.environ.get("RDV_WORKER")
    if nxt:
        os.environ["RDV_WORKER"] = "next"
        sys.argv.remove("--next")
    if v0100:
        os.environ["RDV_WORKER"] = "v0100"
        sys.argv.remove("--v0100")
    if prod:
        # build 4 (review-b3 m7): an explicit flag always wins over an inherited RDV_WORKER
        os.environ["RDV_WORKER"] = "prod"
    if not (nxt or v0100 or prod) and inherited in ("next", "v0100"):
        # no flag: the environment selects the Worker (as before), but say so, so it is never silent
        sys.stderr.write(
            f"rdv.py: Worker '{inherited}' selected by the inherited RDV_WORKER (no --next/--prod/--v0100 given)\n"
        )
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "deploy":
        if not nxt and not v0100 and "--prod" not in sys.argv:
            raise SystemExit("refused: production deploys need --prod during the 0.10.1 staging phase (use --next)")
        deploy("--rotate-key" in sys.argv, nxt, v0100)
    elif cmd == "health":
        health()
    elif cmd == "status":
        print(json.dumps(R.status(sys.argv[2])))
    elif cmd == "revoke":
        print(json.dumps(R.revoke(sys.argv[2])))
    elif cmd == "revoke-all":
        if not nxt and not v0100 and "--prod" not in sys.argv:
            raise SystemExit(
                "refused: revoke-all needs --next (staging), --v0100 (the frozen 0.10.0 Worker) or --prod "
                "(every production lease in the ledger)"
            )
        revoke_all()
    elif cmd == "remove":
        if nxt:
            raise SystemExit("remove --next is not offered")
        if v0100:
            remove(R.V0100_NAME, "wrangler-v0100.jsonc", "base_url_v0100")  # asks for the name typed back
        elif "--prod" not in sys.argv:
            raise SystemExit("refused: remove deletes the production Worker; it needs --prod (and the name typed back)")
        else:
            remove()
    else:
        print(__doc__)
        sys.exit(2)
