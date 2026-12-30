# SPDX-License-Identifier: 0BSD
"""Compare observations of the same targets at the same time, using only local lease records."""

import time
from bisect import bisect_left

from filelock import Timeout

from .errors import BridgeError
from . import compute_download, compute_network, compute_network_trials as trials
from .compute_fleet_look import change, compare, is_slow
from .compute_record import quiet_deadline

WINDOW = 15 * 60
TOGETHER = 30


def boot_of(member, now):
    machine, speed = member.get("machine") or {}, member.get("speed") or {}
    if machine.get("at", 0) > now:
        machine = {}
    if speed.get("at", 0) > now:
        speed = {}
    if speed.get("at", 0) > machine.get("at", 0) and speed.get("boot"):
        return speed["boot"]
    return machine.get("boot") or speed.get("boot")


def recent(member, now):
    boot = boot_of(member, now)
    rows = member.get("network_history") or []
    start = bisect_left(rows, max(now - WINDOW, compute_network.settled_after(member)), key=lambda row: row["at"])
    return [
        row for row in rows[start:] if now - WINDOW < row["at"] <= now and row["boot"] == boot and not row.get("busy")
    ]


def bad(answer):
    return compute_network.failed(answer[0]) or answer[1] >= compute_network.SLOW_MS


def controls(target, row, peers):
    # Each other machine casts one vote, from its nearest observation of this exact endpoint.
    start = row["at"]
    end = start + row["targets"][target][1] / 1000 - row.get("timing_error_s", 0)
    votes = []
    for samples in peers:
        closest = min(
            (
                s
                for s in samples
                if target in s["targets"]
                and s["at"] <= end
                and s["at"] + s["targets"][target][1] / 1000 - s.get("timing_error_s", 0) >= start
            ),
            key=lambda s: abs(s["at"] - start),
            default=None,
        )
        if closest and abs(closest["at"] - row["at"]) <= TOGETHER:
            votes.append(bad(closest["targets"][target]))
        elif row.get("timing_error_s", 0) <= trials.BRACKET_S:
            witness = trials.Witness()
            for sample in samples:
                if target in sample["targets"] and abs(sample["at"] - start) <= trials.BRACKET_S:
                    witness.add(sample["at"], bad(sample["targets"][target]), sample.get("timing_error_s", 0))
            if (vote := witness.vote(start, row.get("timing_error_s", 0))) is not None:
                votes.append(vote)
    if votes:
        affected = sum(votes) + bad(row["targets"][target])
        if compute_network.outage(affected, len(votes) + 1):
            return False, True
        return 2 * votes.count(False) > len(votes), True
    return False, False


def corroborated(rows, peers, excluded=None):
    excluded = excluded or {}
    hits = []
    for row in rows:
        for target, (code, ms) in row["targets"].items():
            if bad((code, ms)) and not any(start <= row["at"] <= end for start, end in excluded.get(target, ())):
                confirmed, peer = controls(target, row, peers)
                if confirmed:
                    hits.append(dict(at=row["at"], target=target, code=code, ms=ms, peer=peer))
    return hits


def incident(hits, asked, window, boot):
    if not any(hit["peer"] for hit in hits) and len({hit["target"] for hit in hits}) < 2:
        return None
    return dict(
        since=hits[0]["at"],
        until=hits[0]["at"] + window,
        window_s=window,
        boot=boot,
        asked=asked,
        failed=sum(compute_network.failed(hit["code"]) for hit in hits),
        slow=sum(hit["ms"] >= compute_network.SLOW_MS for hit in hits),
        affected=len(hits),
    )


def burst(rows, hits):
    counts = {}
    for hit in hits:
        if compute_network.failed(hit["code"]):
            counts[hit["at"]] = counts.get(hit["at"], 0) + 1
    # A hundred fast requests give even a healthy machine more chances to have two misses.
    # Dense batches use the timer score for a short burst. All rows still contribute to the ten-minute and day comparisons.
    high = [r["at"] for r in rows if not r.get("sequential") and 100 * counts.get(r["at"], 0) > 3 * len(r["targets"])]
    repeated = len(high) >= 2 and high[-1] - high[0] >= (5 if sum(counts.values()) >= 3 else 60)
    slow = [hit["at"] for hit in hits if hit["ms"] >= compute_network.SLOW_MS]
    asked = sum(len(row["targets"]) for row in rows)
    sustained = len(counts) >= 2 and max(counts) - min(counts) >= 600 and 100 * sum(counts.values()) >= 3 * asked
    if sustained or repeated or len(slow) >= 3 and slow[-1] - slow[0] >= 5:
        return incident(hits, asked, WINDOW, rows[-1]["boot"])
    return None


def compare_history(member, rows, peers, now, *, excluded=None):
    """Reconsider nearby witnesses as they arrive. Keep only corroborated exceptions after that window."""
    boot = boot_of(member, now)
    if not boot:
        return None, None
    previous = member.get("network_evidence") or {}
    older = [
        hit
        for hit in previous.get("hits", [])
        if previous.get("boot") == boot
        and hit.get("peer")
        and now - 86400 < hit["at"] <= now - WINDOW
        and hit["at"] >= compute_network.settled_after(member)
    ]
    hits = corroborated(rows, peers, excluded)
    history = (older + hits)[-256:]
    evidence = {"boot": boot, "hits": history} if history else None
    fault = burst(rows, hits)
    if not fault and len(history) >= 6 and len({int(hit["at"] // 240) for hit in history}) >= 6:
        day = compute_network.day_report(member, now)
        if day and len(history) * 100 >= day["asked"]:
            fault = incident(history, day["asked"], 86400, boot)
    return fault, evidence


def verdict(member, now):
    boot, speed = boot_of(member, now), member.get("speed") or {}
    causes = {}
    compared = member.get("slow_cpu") or speed
    if (
        boot
        and compared.get("boot") == boot
        and compute_network.settled_after(member) <= compared.get("at", 0) <= now
        and is_slow(compared.get("ratio"))
    ):
        causes["slow"] = {k: compared[k] for k in ("seconds", "ratio", "at")}
        causes["slow"]["since"] = min(compared.get("since", compared["at"]), compared["at"])
    fault = member.get("network_fault")
    if (
        fault
        and fault["boot"] == boot
        and compute_network.settled_after(member) <= fault["since"] <= now < fault["until"]
    ):
        causes["network"] = fault
    downloads = member.get("download_history") or []
    if (
        downloads
        and downloads[-1]["boot"] == boot
        and (
            not member.get("download_url")
            or downloads[-1]["target"]
            == compute_network.target_id(compute_download.effective_url(member["download_url"]))
        )
    ):
        if transfer := compute_download.fault(downloads, now, after=compute_network.settled_after(member)):
            causes["download"] = transfer
    if causes:
        return {"since": min(value.get("since", value.get("at")) for value in causes.values()), "causes": causes}
    return None


def description(fault):
    from .compute_record import clock_text

    details = []
    causes = fault["causes"]
    if speed := causes.get("slow"):
        details.append(f"slow CPU ({speed['seconds']:.2f} s, {speed['ratio']:.1f} times the median)")
    if transfer := causes.get("download"):
        details.append(
            f"download {transfer['mb_s']:.2f} MB/s, median {transfer['median_mb_s']:.2f} MB/s "
            f"across {transfer['machines']} leases ({transfer['scope']}), {transfer['looks']} slow looks"
        )
    if net := causes.get("network"):
        if net.get("witness") == "addresses":
            control = "other addresses on this lease; lower confidence"
        elif net.get("witness") == "peers":
            control = "same-endpoint peer controls"
        else:
            control = "healthy controls"
        period = {86400: "a day", trials.HORIZON: "the past six hours"}.get(net.get("window_s"), "15 min")
        details.append(
            f"HTTPS ({net['asked']} asked in {period}, {net['failed']} failed, {net['slow']} slow with {control})"
        )
    return f"Unfit since {clock_text(fault['since'])}: " + ", ".join(details)


def label(report):
    fault = report.get("unfit")
    return ", ".join(fault["causes"]) if fault else "-"


def assess(manager, records, *, measured=None, now=None):
    """One snapshot for the comparison. Ignore a decision superseded by a newer measurement."""
    from . import fitness_delivery
    from .compute_draft import other_build, service_time

    fitness_delivery.recover(manager)
    now = time.time() if now is None else now
    members = {
        key: row["compute"]
        for key, row in records.items()
        if row.get("state") == "running" and isinstance(row.get("compute"), dict) and not other_build(row)
    }
    samples = {key: recent(member, now) for key, member in members.items()}
    series = {k: trials.Series(m.get("network_trials"), boot_of(m, now), now) for k, m in members.items()}
    measurement = {
        k: trials.Series(
            m.get("network_measurements"), boot_of(m, now), now, max_rounds=compute_network.MEASURE_REQUESTS
        )
        for k, m in members.items()
    }
    transfers = compute_download.histories(members, {key: boot_of(m, now) for key, m in members.items()}, now)
    batch = {key: value["download"] for key, value in (measured or {}).items() if value and value.get("download")}
    ratios = compare(measured) if measured is not None else {}
    found = {}
    for key in members if measured is None else measured:
        member = members.get(key)
        if member is None or measured is None and quiet_deadline(member) > service_time(now):
            continue
        downloads = compute_download.compare(key, transfers, batch)
        update_download = downloads != (member.get("download_history") or [])
        rows = samples[key]
        # An account proxy can refuse every lease while other accounts still succeed.
        peers = [k for k in members if k != key and records[k].get("account") == records[key].get("account")]
        excluded = trials.shared_intervals(measurement[key], [measurement[k] for k in peers], now - WINDOW)
        fault, evidence = compare_history(member, rows, [samples[k] for k in peers], now, excluded=excluded)
        if peers or len(members) == 1:
            for books in (series, measurement):
                if timed := trials.evaluate(
                    books[key], [books[k] for k in peers], now, measurement=books is measurement
                ):
                    fault = dict(timed, boot=boot_of(member, now))
        previous = member.get("network_fault")
        if (
            fault
            and previous
            and previous["boot"] == fault["boot"]
            and previous["until"] >= fault["since"]
            and previous["since"] >= compute_network.settled_after(member)
        ):
            fault["since"] = min(fault["since"], previous["since"])
        speed = member.get("speed") or {}
        ratio = ratios.get(key)
        update_speed = ratio is not None and measured[key]["at"] == speed.get("at") and ratio != speed.get("ratio")
        if previous != fault or member.get("network_evidence") != evidence or update_speed or update_download:

            def save(current):
                if all(
                    current.get(field) == member.get(field)
                    for field in (
                        "network_history",
                        "network_evidence",
                        "network_fault",
                        "network_trials",
                        "network_measurements",
                        "speed",
                    )
                ) and boot_of(current, now) == boot_of(member, now):
                    for field, result in (("network_evidence", evidence), ("network_fault", fault)):
                        if result:
                            current[field] = result
                        else:
                            current.pop(field, None)
                if update_download and current.get("download_history") == member.get("download_history"):
                    current["download_history"] = downloads
                if update_speed and current.get("speed") == speed:
                    current["speed"] = {**speed, "ratio": ratio}
                    if is_slow(ratio):
                        prior = current.get("slow_cpu") or {}
                        since = prior.get("since") if prior.get("boot") == speed["boot"] else None
                        current["slow_cpu"] = {k: speed[k] for k in ("at", "boot", "seconds")}
                        current["slow_cpu"].update(ratio=ratio, since=since or speed["at"])
                    else:
                        current.pop("slow_cpu", None)

            try:
                member = change(manager, key, save, wait=0 if measured is None else 30)["compute"]
            except (Timeout, BridgeError):
                if measured is not None:
                    raise
                continue  # Changed or busy; compare the next timer snapshot.
        if key in batch:
            for sample in reversed(member.get("download_history", [])):
                if sample["at"] == batch[key]["at"] and sample["target"] == batch[key]["target"]:
                    measured[key]["download"] = {k: v for k, v in sample.items() if k != "boot"}
                    break
        found[key] = verdict(member, now)
    return found
