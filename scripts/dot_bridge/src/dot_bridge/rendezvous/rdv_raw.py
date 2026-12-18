"""Raw rendezvous throughput, no SSH: PC leg <-> Worker/DO <-> container leg (dbrelay ws-dial) <-> bytesrv.

    DBR_RDV_URL=wss://.../v1/p/<lease> DBR_RDV_TOKEN=<client token> python rdv_raw.py MIB PARALLEL down|up [--frame KiB]

Both values come from the environment so neither appears on a command line. Same shape as the portal test
(classes/relay/raw_ws.py): N parallel WebSockets in one asyncio process, a repeated 1 MiB random block for
uploads, wall time over all legs. Unlike raw_ws.py every transfer is sha256-checked by the guest (bytesrv), and
the upload clock stops at the guest's digest reply, not at a relay pong. Prints one JSON line.

Protocol 3 (resumable legs, rdvlib.ResumableLeg) is the default; RDV_PROTO=2 runs the 0.10.0 credit client
unchanged (RDV_PROTO=1: no protocol header). RDV_CHAOS_EVERY=<s> (test knob) aborts each active leg at random.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time

from dot_bridge.rendezvous import rdvlib as R


def chaos_every():
    """Test knob for the harnesses (chaos.py): RDV_CHAOS_EVERY=<s> aborts each active leg at random."""
    v = os.environ.get("RDV_CHAOS_EVERY")
    return float(v) if v else None


def leg_state(leg):
    """A snapshot of a leg's offsets and flags (no secrets), for a stuck or failed transfer."""
    return {
        k: getattr(leg, k)
        for k in (
            "sent",
            "acked",
            "fin_total",
            "fin_sent",
            "rx",
            "roff",
            "delivered",
            "peer_fin",
            "flowing",
            "waiting_rx",
            "await_rx",
            "done",
            "remote_done",
        )
    } | {
        "conn": leg.conn is not None,
        "ring": [leg.ring.base, leg.ring.end] if leg.ring else None,
        "error": R.redact(str(leg.error))[:120] if leg.error else None,
    }


async def one_v3(url, token, n, mode, frame, proxy=True, timeout=None):
    t0 = time.monotonic()
    events = []
    trace = os.environ.get("RDV_TRACE") == "1"
    leg = R.ResumableLeg(
        R.ws_dialer(url, token, proxy=proxy),
        frame=frame,
        chaos_every=chaos_every(),
        trace=trace,
        log=lambda m: events.append(f"{time.monotonic() - t0:.2f} {R.redact(m)[:140]}"),
    )
    tm = await leg.start()
    if timeout:
        task = asyncio.ensure_future(_xfer_v3(leg, tm, n, mode, frame))
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            out = task.result()
        else:
            out = {
                "bytes": 0,
                "seconds": time.monotonic() - t0,
                "ok": False,
                **tm,
                "stuck": leg_state(leg),
                "events": events[-40:],
                **{k: leg.stats[k] for k in ("resumes", "cuts", "watchdog_aborts", "watchdog_pings", "chaos_aborts")},
                "codes": leg.stats["close_codes"],
            }
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return out
        if not out["ok"]:
            out["events"] = events[-40:]
        return out
    out = await _xfer_v3(leg, tm, n, mode, frame)
    if not out["ok"]:
        out["events"] = events[-40:]
    return out


async def _xfer_v3(leg, tm, n, mode, frame):
    h = hashlib.sha256()
    t = time.monotonic()
    detail = None
    try:
        if mode == "down":
            await leg.send(f"DOWN {n}\n".encode())
            leg.send_eof()  # half-close: bytesrv has its request; its answer still flows back
            got, tail = 0, b""
            while True:
                m = await leg.recv()
                if not m:
                    break
                if got < n:
                    take = m[: n - got]
                    h.update(take)
                    got += len(take)
                    tail += m[len(take) :]
                else:
                    tail += m
            ok = got == n and tail.split(b"\n", 1)[0].decode(errors="replace") == h.hexdigest()
            if not ok:
                detail = {"got": got, "tail": len(tail)}
        else:
            blob = os.urandom(1 << 20)
            reps = n >> 20
            for _ in range(reps):
                h.update(blob)
            want = h.hexdigest()
            t = time.monotonic()
            await leg.send(f"UP {n}\n".encode())
            views = [blob[i : i + frame] for i in range(0, len(blob), frame)]
            for _ in range(reps):
                for v in views:
                    await leg.send(v)
            leg.send_eof()
            reply = b""
            while True:
                m = await leg.recv()
                if not m:
                    break
                reply += m
            got = n
            ok = reply.split(b"\n", 1)[0].decode(errors="replace") == want
        s = time.monotonic() - t
        await leg.wait_done(30)
    finally:
        await leg.aclose()
    out = {
        "bytes": got,
        "seconds": s,
        "ok": ok,
        **tm,
        **{
            k: leg.stats[k]
            for k in ("resumes", "cuts", "watchdog_aborts", "watchdog_pings", "chaos_aborts", "frames_out", "dup_bytes")
        },
        "window": leg.W,
        "codes": [c for c in leg.stats["close_codes"] if c != 1000],
        "cut_cause": leg.last_cut_cause,
    }
    if detail:
        out["detail"] = detail
    return out


async def one(url, token, n, mode, frame, proxy=True, timeout=None):
    if os.environ.get("RDV_PROTO", "2" if R.target() == "v0100" else "3") == "3":
        return await one_v3(url, token, n, mode, frame, proxy, timeout)
    return await one_v2(url, token, n, mode, frame)


async def one_v2(url, token, n, mode, frame):  # the 0.10.0 client (protocol 2), unchanged
    frame = min(frame, 256 << 10)  # as 0.10.0 sent (its credit window is 4 MiB)
    ws, tm = await R.open_leg(url, token, write_limit=8 << 20)
    h = hashlib.sha256()
    t = time.monotonic()
    hb = asyncio.create_task(R.heartbeat(ws))
    try:
        if mode == "down":
            await ws.send(f"DOWN {n}\n".encode())
            got, tail = 0, b""
            async for m in ws:
                if isinstance(m, str):
                    if ws.dbr_credit.add(m):
                        continue
                    if m == "eof":
                        break
                    continue  # relay control text ("pong")
                if got < n:
                    take = m[: n - got]
                    h.update(take)
                    got += len(take)
                    tail += m[len(take) :]
                else:
                    tail += m
                if got >= n and b"\n" in tail:
                    break
            ok = tail.split(b"\n", 1)[0].decode(errors="replace") == h.hexdigest()
            detail = {
                "got": got,
                "tail": len(tail),
                "close": getattr(ws, "close_code", None),
                "reason": str(getattr(ws, "close_reason", ""))[:40],
            }
        else:
            blob = os.urandom(1 << 20)
            reps = n >> 20
            for _ in range(reps):
                h.update(blob)
            want = h.hexdigest()
            credit = ws.dbr_credit
            reply = bytearray()

            async def reader():
                try:
                    async for m in ws:
                        if isinstance(m, str):
                            if credit.add(m):
                                continue
                            if m == "eof":
                                return
                            continue
                        reply.extend(m)
                        if b"\n" in reply:
                            return
                finally:
                    credit.kill()  # a sender waiting for credit must not outlive the leg

            rd = asyncio.create_task(reader())
            t = time.monotonic()
            await ws.send(f"UP {n}\n".encode())
            views = [blob[i : i + frame] for i in range(0, len(blob), frame)]
            try:
                for _ in range(reps):
                    for v in views:
                        await credit.take(len(v))
                        await ws.send(v)
            except ConnectionError:
                pass  # the leg ended early; the digest check below fails the transfer
            await rd
            reply = bytes(reply)
            got = n
            ok = reply.split(b"\n", 1)[0].decode(errors="replace") == want
        s = time.monotonic() - t
    finally:
        hb.cancel()
        await ws.close()
    out = {"bytes": got, "seconds": s, "ok": ok, **tm}
    if not ok and mode == "down":
        out["detail"] = detail
    return out


async def main(url, token, mib, par, mode, frame):
    t = time.monotonic()
    res = await asyncio.gather(*(one(url, token, mib << 20, mode, frame) for _ in range(par)), return_exceptions=True)
    wall = time.monotonic() - t
    good = [r for r in res if isinstance(r, dict)]
    errs = [R.redact(f"{type(r).__name__}: {r} (cause: {R.cause_of(r)})")[:200] for r in res if not isinstance(r, dict)]
    tot = sum(r["bytes"] for r in good if r["ok"])
    # wall includes leg open and pairing (as the portal test's did); xfer_* excludes them
    xfer = max((r["seconds"] for r in good), default=None)
    row = {
        "test": "rdv_raw_" + mode,
        "mib_each": mib,
        "par": par,
        "ok": len(errs) == 0 and all(r["ok"] for r in good),
        "legs_ok": sum(1 for r in good if r["ok"]),
        "bytes": tot,
        "wall_s": round(wall, 2),
        "mbit": round(tot * 8 / wall / 1e6, 1) if wall else None,
        "xfer_s": round(xfer, 2) if xfer else None,
        "xfer_mbit": round(tot * 8 / xfer / 1e6, 1) if xfer else None,
        "open_s_max": max((r["open_s"] for r in good), default=None),
        "paired_s_max": max((r["paired_s"] for r in good), default=None),
        "schemes": sorted({r["scheme"] for r in good}),
        "errors": errs,
        "failed": [r["detail"] for r in good if not r["ok"] and "detail" in r],
        "proto": os.environ.get("RDV_PROTO", "2" if R.target() == "v0100" else "3"),
        "resumes": sum(r.get("resumes", 0) for r in good),
        "cuts": sum(r.get("cuts", 0) for r in good),
        "watchdog_aborts": sum(r.get("watchdog_aborts", 0) for r in good),
        "chaos_aborts": sum(r.get("chaos_aborts", 0) for r in good),
        "frames_out": sum(r.get("frames_out", 0) for r in good),
        "window": max((r.get("window") or 0 for r in good), default=None),
        "utc": time.strftime("%H:%M:%SZ", time.gmtime()),
    }
    print(json.dumps(row), flush=True)
    return row


if __name__ == "__main__":
    a = sys.argv[1:]
    frame = 1024
    if "--frame" in a:
        i = a.index("--frame")
        frame = int(a[i + 1])
        del a[i : i + 2]
    asyncio.run(main(os.environ["DBR_RDV_URL"], os.environ["DBR_RDV_TOKEN"], int(a[0]), int(a[1]), a[2], frame << 10))
