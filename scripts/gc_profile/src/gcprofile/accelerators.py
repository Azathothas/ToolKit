"""GPU and TPU runtimes: the accelerators `up --gpu/--tpu` asks for, what they cost, and their capacity backoff.

Measured 2026-12-11 on two Colab Pro accounts (both eligible for G4, A100, L4, T4, V5E1 and V6E1; H100 not):

* A capacity refusal is not a throttle. `POST assign` for an accelerator Colab has no room for answers HTTP 503
  (the official CLI: "capacity for this runtime may be temporarily unavailable"), while a T4 on the same account
  a minute earlier was assigned in 12 s. Read as the account's throttle, each one cost the account every assign,
  CPU included, for 30 and then 60 minutes. So a 503 on an accelerator assign is `accelerator_unavailable`: it
  counts against the assign budget as any POST does, starts no account cooldown, and backs that one
  accelerator off for CAPACITY_BACKOFF in this profile, so a loop does not hammer it. A 429 stays a throttle.
* A TPU allocation takes longer than the official CLI's 120 s read timeout: a v5e-1 `new` failed "timed out" and
  the runtime landed minutes later, unrecorded and billing. An accelerator POST therefore waits
  ACCELERATOR_READ_TIMEOUT, is never repeated, and one whose reply is lost stays an assign in doubt for
  ACCELERATOR_GRACE (runtimes.reconcile_intents asks Colab about its nbh with the same variant and accelerator).
* What each costs: the account meter's burn rate before and after the assign (`up` measures it per runtime);
  RATES holds the rates read that way, for when the meter cannot say.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import Profile, profile_dir
from .errors import GcError, UsageError
from .fsutil import iso, locked, read_json, write_json

GPUS = ("T4", "L4", "A100", "G4", "H100")
TPUS = ("V5E1", "V6E1")
VARIANT = {**{name: "GPU" for name in GPUS}, **{name: "TPU" for name in TPUS}}
# Accelerators with one machine shape only: Colab ignores shape=hm for them (as the official CLI does, gc_profile
# asks for the standard shape and says so).
HIGH_MEM_ONLY = frozenset({"L4", "V5E1", "V6E1"})
# CU/h, the account meter's burn rate with only that runtime up (2026-12-11; research/colab-gpu-tpu.md in
# vps-setup). Missing: not measured yet; `up` measures every runtime it assigns.
RATES = {"T4": 1.32, "L4": 2.73, "V5E1": 3.43}
# The same with --high-mem, for the accelerators that offer it.
HIGH_MEM_RATES = {"T4": 2.17}
CAPACITY_BACKOFF = timedelta(minutes=5)
# Seconds an accelerator POST may take: a TPU took more than 127 s, a v6e-1 more than 245 s before its 502.
ACCELERATOR_READ_TIMEOUT = 600.0
# How long an accelerator assign of unknown outcome is waited for before it is closed as abandoned (a CPU
# assign: runtimes.ASSIGN_GRACE). The v5e-1 that landed late did so within 5 minutes.
ACCELERATOR_GRACE = timedelta(minutes=30)


def read_timeout() -> float:
    """Seconds an accelerator POST waits: GC_PROFILE_ACCELERATOR_TIMEOUT (5-3600), else the larger of
    ACCELERATOR_READ_TIMEOUT and the official CLI's COLAB_CLI_REQUEST_TIMEOUT."""
    import os

    for name in ("GC_PROFILE_ACCELERATOR_TIMEOUT", "COLAB_CLI_REQUEST_TIMEOUT"):
        try:
            value = float(os.environ.get(name, ""))
        except ValueError:
            continue
        if 5 <= value <= 3600:
            return value if name.startswith("GC_") else max(value, ACCELERATOR_READ_TIMEOUT)
    return ACCELERATOR_READ_TIMEOUT


def parse(gpu: str | None, tpu: str | None) -> list[str]:
    """`--gpu L4,T4` / `--tpu V5E1`: the accelerators to try, in order (upper case, no duplicates); [] for CPU."""
    if gpu and tpu:
        raise UsageError("Give either --gpu or --tpu, not both.")
    text, allowed, flag = (gpu, GPUS, "--gpu") if gpu else (tpu, TPUS, "--tpu") if tpu else (None, (), "")
    if text is None:
        return []
    words = [word.strip().upper() for word in text.split(",") if word.strip()]
    if not words:
        raise UsageError(f"{flag} needs an accelerator, e.g. {flag} {allowed[0]}")
    unknown = [word for word in words if word not in allowed]
    if unknown:
        raise UsageError(f"{flag}: unknown accelerator {', '.join(unknown)}. Use: {', '.join(allowed)}.")
    return list(dict.fromkeys(words))


def variant(accelerator: str | None) -> str:
    """The assign `variant` for an accelerator: GPU, TPU, or DEFAULT (a CPU runtime)."""
    return VARIANT.get((accelerator or "NONE").upper(), "DEFAULT")


def assign_kwargs(accelerator: str | None) -> dict:
    """Keyword arguments for api.assign / api.find: none for a CPU runtime (so an older stand-in still fits)."""
    if not accelerator or accelerator.upper() == "NONE":
        return {}
    return {"variant": variant(accelerator), "accelerator": accelerator.upper()}


def shape_for(accelerator: str | None, shape: str) -> str:
    return "standard" if accelerator and accelerator.upper() in HIGH_MEM_ONLY else shape


def rate(accelerator: str | None, shape: str | None = None) -> float | None:
    """A runtime's CU/h from the tables: the accelerator's (None when not measured), else the CPU shape's."""
    if accelerator and accelerator.upper() != "NONE":
        if shape == "highmem" and accelerator.upper() in HIGH_MEM_RATES:
            return HIGH_MEM_RATES[accelerator.upper()]
        return RATES.get(accelerator.upper())
    from .accounting import SHAPES

    return (SHAPES.get(shape or "standard") or {}).get("cuPerHour")


def measured_rate(before: dict | None, after: dict | None) -> float | None:
    """This runtime's CU/h from the account meter: its burn rate after the assign less before; None if unknown."""
    try:
        delta = float((after or {})["consumptionRateHourly"]) - float((before or {})["consumptionRateHourly"])
    except (KeyError, TypeError, ValueError):
        return None
    return round(delta, 3) if delta > 0.005 else None


def eligibility(meter: dict | None, accelerator: str) -> bool | None:
    """Whether the account's meter says it may assign this accelerator: True, False, or None (the meter says
    nothing about it)."""
    if not meter:
        return None
    kind = "Gpus" if variant(accelerator) == "GPU" else "Tpus"
    if accelerator in (meter.get(f"ineligible{kind}") or ()):
        return False
    eligible = meter.get(f"eligible{kind}")
    if isinstance(eligible, list):
        return accelerator in eligible
    return None


def ineligible(profile: Profile, accelerator: str, meter: dict | None) -> GcError:
    kind = "Gpus" if variant(accelerator) == "GPU" else "Tpus"
    return GcError("accelerator_ineligible",
                   f"Profile '{profile.name}' may not assign {accelerator} (Colab's meter lists it as not "
                   "eligible for this account).",
                   hint="Ask for another accelerator (gc_profile shapes --all lists what each account may assign).",
                   details={"profile": profile.name, "accelerator": accelerator, "perAccount": False,
                            "eligible": (meter or {}).get(f"eligible{kind}")})


# ---- capacity backoff --------------------------------------------------------------------------------------

def _path(profile: Profile):
    return profile_dir(profile.name) / "accelerators.json"


def _parse(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if value else None
    except (TypeError, ValueError):
        return None


def backoff(profile: Profile, *, now: datetime | None = None) -> dict:
    """{ACCELERATOR: {"until", "retryAfterSeconds"}} for the accelerators of this profile backing off now."""
    now = now or datetime.now(timezone.utc)
    state = read_json(_path(profile), default={}) or {}
    current = {}
    for name, item in (state.get("unavailable") or {}).items():
        until = _parse((item or {}).get("until"))
        if until and until > now:
            current[name] = {"until": item["until"], "retryAfterSeconds": int((until - now).total_seconds()) + 1}
    return current


def check(profile: Profile, accelerator: str) -> None:
    """Refuse locally an accelerator Colab had no capacity for a moment ago (CAPACITY_BACKOFF)."""
    held = backoff(profile).get(accelerator)
    if held:
        raise unavailable(profile, accelerator, held["retryAfterSeconds"], local=True)


def note_unavailable(profile: Profile, accelerator: str) -> int:
    """Record a capacity refusal for one accelerator; returns its backoff in seconds. The account's cooldown
    (throttle.py) is left alone: Colab refused this accelerator, not the account."""
    until = datetime.now(timezone.utc) + CAPACITY_BACKOFF
    with locked(profile_dir(profile.name) / "locks" / "accelerators.lock", timeout=30):
        state = read_json(_path(profile), default={}) or {}
        items = {name: item for name, item in (state.get("unavailable") or {}).items()
                 if (_parse((item or {}).get("until")) or until) > datetime.now(timezone.utc)}
        items[accelerator] = {"until": iso(until), "since": iso()}
        write_json(_path(profile), {"unavailable": items})
    return int(CAPACITY_BACKOFF.total_seconds())


def unavailable(profile: Profile, accelerator: str, seconds: int, *, local: bool = False,
                cause: GcError | None = None) -> GcError:
    where = "was refused for lack of capacity a moment ago" if local else "has no capacity in Colab right now"
    return GcError("accelerator_unavailable", f"{accelerator} {where} ('{profile.name}').",
                   hint="Try another accelerator (--gpu L4,T4 tries them in order), another profile "
                        "(--profiles a,b), or retry later. The account itself is not throttled: CPU runtimes "
                        "can still be assigned.",
                   details={"profile": profile.name, "accelerator": accelerator, "retryAfterSeconds": seconds,
                            "perAccount": False, "local": local,
                            **({"status": cause.details.get("status")} if cause is not None else {})})


def catalogue() -> list[dict]:
    """Every accelerator `up` can ask for, with its variant, shape rule and measured CU/h (None: not yet)."""
    return [{"accelerator": name, "variant": VARIANT[name].lower(), "highMemOnly": name in HIGH_MEM_ONLY,
             "cuPerHour": RATES.get(name), "cuPerHourHighMem": HIGH_MEM_RATES.get(name)} for name in (*GPUS, *TPUS)]
