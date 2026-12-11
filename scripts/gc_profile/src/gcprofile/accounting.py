"""What runtimes cost, from this host's ledger, and what shapes an account can get.

`cost` adds up compute units per runtime from the ledger's own records: each runtime from its assignment to
its release (or to when gc_profile saw it gone, an upper bound: a reclaim is noticed after the fact), at its
shape's measured rate. A runtime still open counts up to now. It is an estimate for planning and for finding
what bills; the account's meter (`usage`) is the authority for the balance.

`shapes` lists the CPU shapes `up` offers with their measured size and rate, and, per signed-in account, the
live meter: balance, burn rate, runtimes held and what else Colab says the account may assign (accelerators).
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import accelerators
from .config import Config
from .errors import UsageError
from .output import Output, rows_error, table

# Measured with `usage` while runtimes of each shape were up (2026-12-08/09): the account's burn rate moved by
# this much per runtime, idle or busy alike. vCPU and memory as the runtime itself reports them.
SHAPES = {
    "standard": {"vcpu": 2, "memoryGiB": 12.7, "cuPerHour": 0.08, "cpus": ["Intel Xeon @ 2.20 GHz"]},
    "highmem": {"vcpu": 8, "memoryGiB": 51.0, "cuPerHour": 0.26, "cpus": ["Intel Xeon @ 2.20 GHz", "AMD EPYC 7B12"]},
}
# Records that reopen or rebuild a runtime gc_profile already counted (or never saw assigned): not a new start.
NOT_A_START = ("relisted", "reconciled")


def add_commands(add) -> None:
    p = add("cost", "compute units spent per runtime, from this host's ledger (an estimate; `usage` is the meter)")
    p.add_argument("--all", action="store_true", help="every profile (default: the selected one)")
    p.add_argument("--since", metavar="DATE", default=None,
                   help="only runtimes assigned at or after this (YYYY-MM-DD or ISO time; `all` for the whole "
                        "ledger). Default: the last 7 days, and every runtime still open")
    p.add_argument("--label", action="append", default=[], metavar="K=V", help="only runtimes with these labels")
    p.add_argument("--open", action="store_true", help="only runtimes still open (billing now, as far as the ledger "
                                                       "knows)")

    p = add("shapes", "the CPU shapes and GPU/TPU accelerators up offers (measured size and rate) and each account's "
                      "live meter (which accelerators it may assign)")
    p.add_argument("--all", action="store_true", help="every signed-in profile (default: the selected one)")


def _at(value) -> datetime | None:
    from .ledger import parse_at

    return parse_at(value)


def _labels(words: list[str]) -> dict:
    labels = {}
    for word in words or []:
        key, sep, value = word.partition("=")
        if not sep or not key:
            raise UsageError(f"--label takes KEY=VALUE, not {word!r}.")
        labels[key] = value
    return labels


def runtime_costs(records: list[dict], *, now: datetime | None = None) -> list[dict]:
    """One row per runtime (endpoint) the ledger saw assigned: its span, shape, rate and compute units."""
    now = now or datetime.now(timezone.utc)
    runs: dict[tuple, dict] = {}
    for item in records:
        event = item.get("event")
        endpoint = item.get("endpoint")
        if not endpoint:
            continue
        key = (item.get("profile"), endpoint)
        if event == "runtime.create":
            run = runs.get(key)
            started = _at(item.get("assignedAt") or item.get("at"))
            if run is None:
                if item.get("purpose") in NOT_A_START and item.get("assignedAt") is None:
                    started = None  # first seen relisted or reconciled: its real start is not known here
                runs[key] = {"profile": item.get("profile"), "name": item.get("name"), "endpoint": endpoint,
                             "shape": item.get("shape") or "standard", "labels": item.get("labels") or {},
                             "accelerator": item.get("accelerator") or "NONE", "rate": item.get("cuPerHour"),
                             "purpose": item.get("purpose"), "start": started, "end": None, "how": None}
            else:
                # A reopen (relisted, an adopt): the runtime never stopped billing.
                run["end"], run["how"] = None, None
                if item.get("labels"):
                    run["labels"] = item["labels"]
                if item.get("name"):
                    run["name"] = item["name"]
        elif event == "runtime.rate" and key in runs and isinstance(item.get("cuPerHour"), (int, float)):
            runs[key]["rate"] = item["cuPerHour"]  # measured on the meter at assign (a GPU/TPU)
        elif event in ("runtime.release", "runtime.gone") and key in runs:
            runs[key]["end"] = _at(item.get("at"))
            runs[key]["how"] = "released" if event == "runtime.release" else "gone"
    rows = []
    for run in runs.values():
        rate = run["rate"]
        if not isinstance(rate, (int, float)):
            rate = (accelerators.rate(run["accelerator"], run["shape"]) if run["accelerator"] != "NONE"
                    else SHAPES.get(run["shape"], SHAPES["standard"])["cuPerHour"])
        start, end = run["start"], run["end"] or now
        hours = max(0.0, (end - start).total_seconds() / 3600) if start else None
        rows.append({
            "profile": run["profile"], "name": run["name"], "endpoint": run["endpoint"], "shape": run["shape"],
            "accelerator": run["accelerator"], "labels": run["labels"], "assignedAt": start.strftime("%Y-%m-%dT%H:%M:%SZ") if start else None,
            "endedAt": run["end"].strftime("%Y-%m-%dT%H:%M:%SZ") if run["end"] else None,
            "end": run["how"] or "open", "endEstimated": run["how"] == "gone",
            "hours": round(hours, 3) if hours is not None else None, "cuPerHour": rate,
            # None for a GPU/TPU whose rate is not known (neither measured at its assign nor in the table).
            "cu": round(hours * rate, 4) if hours is not None and rate is not None else None})
    rows.sort(key=lambda r: r["assignedAt"] or "")
    return rows


def cmd_cost(args, out: Output):
    from . import ledger

    config = Config.load()
    profile = None if args.all else config.resolve(getattr(args, "profile", None)).name
    from datetime import timedelta

    if args.since is None:
        since = datetime.now(timezone.utc) - timedelta(days=7)
    elif args.since == "all":
        since = None
    else:
        since = _at(args.since + ("T00:00:00Z" if len(args.since) == 10 else ""))
        if since is None:
            raise UsageError("--since takes YYYY-MM-DD, an ISO time, or all.")
    labels = _labels(args.label)
    rows = [r for r in runtime_costs(ledger.entries())
            if (profile is None or r["profile"] == profile)
            and (since is None or r["end"] == "open" or (r["assignedAt"] and _at(r["assignedAt"]) >= since))
            and labels.items() <= (r["labels"] or {}).items()
            and (not args.open or r["end"] == "open")]
    totals: dict[str, dict] = {}
    for r in rows:
        t = totals.setdefault(r["profile"], {"profile": r["profile"], "runtimes": 0, "hours": 0.0, "cu": 0.0, "open": 0})
        t["runtimes"] += 1
        t["hours"] = round(t["hours"] + (r["hours"] or 0), 3)
        t["cu"] = round(t["cu"] + (r["cu"] or 0), 4)
        t["open"] += r["end"] == "open"
    data = {"profile": profile, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ") if since else None,
            "runtimes": rows, "totals": list(totals.values()),
            "cu": round(sum(r["cu"] or 0 for r in rows), 4), "unknownStart": sum(1 for r in rows if r["hours"] is None),
            "rates": {**{k: v["cuPerHour"] for k, v in SHAPES.items()},
                      **{k: v for k, v in accelerators.RATES.items()}}}

    def human(d):
        print(table([[r["profile"], r["name"] or r["endpoint"], r["shape"], r["assignedAt"] or "?", r["end"],
                      r["hours"] if r["hours"] is not None else "?", r["cu"] if r["cu"] is not None else "?"]
                     for r in d["runtimes"]], ["PROFILE", "NAME", "SHAPE", "ASSIGNED", "END", "HOURS", "CU"]))
        for t in d["totals"]:
            print(f"{t['profile']}: {t['runtimes']} runtimes, {t['hours']:.2f} h, {t['cu']:.2f} CU"
                  + (f", {t['open']} open" if t["open"] else ""))

    out.result(data, human)


def cmd_shapes(args, out: Output):
    from .cli import _usage_row, signed_in_profiles

    config = Config.load()
    targets, skipped = (signed_in_profiles(config) if args.all
                        else ([config.resolve(getattr(args, "profile", None))], []))
    accounts = []
    for profile in targets:
        row = _usage_row(profile, record=False, raw=False)
        extra = row.pop("extra", None) or {}
        row.pop("assign", None)
        row["eligible"] = {k: v for k, v in extra.items() if "ligible" in k or "accelerator" in k.lower()} or extra
        accounts.append(row)
    shapes = [{"shape": name, **spec, "cuPerVcpuHour": round(spec["cuPerHour"] / spec["vcpu"], 4)}
              for name, spec in SHAPES.items()]

    def human(d):
        print(table([[s["shape"], s["vcpu"], s["memoryGiB"], s["cuPerHour"], ", ".join(s["cpus"])] for s in d["shapes"]],
                    ["SHAPE", "VCPU", "GIB", "CU/H", "CPUS SEEN"]))
        print(table([[a["accelerator"], a["variant"], "yes" if a["highMemOnly"] else "no",
                      a["cuPerHour"] if a["cuPerHour"] is not None else "not measured"] for a in d["accelerators"]],
                    ["ACCELERATOR", "KIND", "HIGH-MEM ONLY", "CU/H"]))
        for a in d["accounts"]:
            if a.get("ok"):
                eligible = a.get("eligible") or {}
                def label(key: str) -> str:
                    if key.startswith("ineligible"):
                        return key[len("ineligible"):].upper().rstrip("S") + "s not eligible"
                    return key[len("eligible"):].upper().rstrip("S") + "s" if key.startswith("eligible") else key

                parts = [f"{label(k)}: {', '.join(v) if isinstance(v, list) else v}" for k, v in eligible.items()]
                print(f"{a['profile']}: {a.get('balance', 0):.2f} CU, burning {a.get('ratePerHour')} CU/h, "
                      f"{a.get('assignments')} runtime{'' if a.get('assignments') == 1 else 's'} held" + (f"; {'; '.join(parts)}" if parts else ""))
            else:
                print(f"{a['profile']}: {a['error']['reason']}")

    out.result({"shapes": shapes, "accelerators": accelerators.catalogue(), "accounts": accounts,
                "skippedProfiles": skipped}, human,
               error=rows_error([a for a in accounts if not a.get("ok")], total=len(accounts), what="profiles"))


def register():
    from .cli import HANDLERS

    HANDLERS.update({"cost": cmd_cost, "shapes": cmd_shapes})


register()
