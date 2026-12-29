# SPDX-License-Identifier: 0BSD
"""Choose a target for an unnamed start within its owning profile."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager


from .profile_locks import FileLock
from . import compute_job, compute_machine, machine_rules, machines
from .compute_draft import other_build, service_time
from .compute_fleet_mark import spare
from .compute_record import quiet_deadline
from .compute_session import SUFFIX
from .errors import BridgeError, ValidationError
from .machine_workers import running_on, units_on


@contextmanager
def manager_for(home, args):
    from .asb import AsbClient
    from .auth import AuthManager
    from .backend import DotsBackendClient
    from .env_access import Environments

    auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
    with DotsBackendClient(auth, base_url=args.base_url) as backend, AsbClient(auth, asb_url=args.asb_url) as asb:
        yield Environments(home, backend, asb)


def new_disk(row):
    return isinstance(row.get("compute"), dict) and compute_machine.condition(row) == "new disk"


def has_cpu(model, wanted):
    return not wanted or (isinstance(model, str) and wanted.casefold() in model.casefold())


@contextmanager
def placement(manager, *, worker=False, light=False, cpu=None):
    # Hold until the start is visible to the next CLI process, across both types of work.
    with FileLock(machines.folder(manager.home) / "placement.lock"):
        yield choose(manager, worker, light=light, cpu=cpu)


def choose(manager, worker, *, light=False, cpu=None):
    """`cpu`: only a machine whose processor has this text in its name, such as 9V74 or EPYC."""
    from time import time

    registered = machines.load(manager.home)
    counts, units = {}, {}
    candidates = []
    rows = manager.records()
    for name, reg in registered.items():
        handle = reg["host"].removesuffix(SUFFIX) if reg.get("lease") else None
        identity = handle or reg["host"]
        counts[identity] = counts.get(identity, 0) + len(running_on(manager.home, name))
        units[identity] = units.get(identity, 0) + units_on(manager.home, name)
        if worker:
            candidates.append((name, handle, identity))
    if not worker:
        candidates.extend((handle, handle, handle) for handle, row in rows.items() if row.get("compute"))

    def inspect(item):
        name, handle, identity = item
        jobs = 0
        try:
            if handle:
                row = rows.get(handle)
                if (
                    not row
                    or other_build(row)
                    or compute_machine.condition(row) != "running"
                    or quiet_deadline(row["compute"]) > service_time()
                    or spare(row["compute"])  # It ends soon.
                    or not has_cpu((row["compute"].get("machine") or {}).get("cpu_model"), cpu)
                ):
                    return None
                found, code = compute_job.ask(manager, handle, "list")
                if code or "jobs" not in found:
                    return None
                jobs = sum(j["state"] == "running" or bool(j.get("still_runs")) for j in found["jobs"])
                facts = compute_machine.report(row["compute"], time()) or {}
                load = (facts.get("load") or [None])[0]
            else:
                facts = machines.call(manager.home, name, "check")
                if not facts.get("gateway") or not facts.get("client") or not has_cpu(facts.get("cpu_model"), cpu):
                    return None
                load = facts.get("load_1m")
            used = max(units.get(identity, 0), units_on(manager.home, name, ask=True) if worker else 0)
        except BridgeError:
            return None
        workers = counts.get(identity, 0)
        memory = facts.get("memory_used_percent")
        cpus = facts.get("cpus") or 1
        why = f"{name}: {jobs} running jobs, {workers} active workers, load {load if load is not None else 'unknown'} on {cpus} CPUs, memory used {str(memory) + '%' if memory is not None else 'unknown'}."
        score = machine_rules.rank(used + jobs * machine_rules.HEAVY, light, cpus, load, memory, name)
        if score[0]:
            why += " Over one heavy worker or job, or three light workers, for each 4 CPUs."
        return score, dict(
            machine=name, jobs=jobs, workers=workers, load_1m=load, cpus=cpus, memory_used_percent=memory, why=why
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        choices = [result for result in pool.map(inspect, candidates) if result]
    if not choices and (lost := [compute_machine.lease_name(h, row) for h, row in rows.items() if new_disk(row)]):
        raise ValidationError(
            f"No available machine for this work. {', '.join(sorted(lost))}: NEW DISK, everything that was on it is gone "
            "or cannot be found. dot_bridge compute status NAME says more."
        )
    if not choices and cpu:
        raise ValidationError(
            f"No available machine with a processor {cpu!r}. dot_bridge compute list shows the processor of each one."
        )
    if not choices:
        raise ValidationError("No available machine for this work in the current profile.")
    return min(choices)[1]
