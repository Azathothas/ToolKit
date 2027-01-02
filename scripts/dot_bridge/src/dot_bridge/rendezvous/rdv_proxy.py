"""OpenSSH ProxyCommand for the rendezvous route: stdio <-> PC leg <-> Worker/DO <-> container leg <-> sshd.

    ssh -o ProxyCommand="python rdv_proxy.py" agent@bench
The lease's client URL and token come from DBR_RDV_URL and DBR_RDV_TOKEN in the environment, never from the
command line or a file. Same pipe as classes/relay/portal_proxy.py (1 MiB stdin reads, coalesced up to 4 MiB per
send) so results compare with the portal route. RDV_DEBUG=1 prints timings and resumes to stderr.

Protocol 3 (dbr-rendezvous 0.10.1): the session survives leg cuts (rdvlib.ResumableLeg resumes and replays from
exact offsets), and ssh's stdin EOF / sshd's end travel as half-closes. stdout is written by a thread from a
bounded queue, so a slow ssh reader never freezes the event loop (pings, acks, the watchdog); bytes are acked
only once written. stdin is read by a thread into a queue bounded in bytes (8 x 1 MiB): the thread blocks when it
is full, so a long hold never buffers more than that. If the stdout thread dies (ssh went away) the session is
given up (4004: the container side learns at once) and nothing waits on the dead thread.
RDV_CHAOS_EVERY has no effect here (it is a test-harness knob, read only by rdv_raw.py and chaos.py).

Build 3 (SPEC-0.10.1-b3 sections 3 and 4):
- Once sshd's stream has ended (the peer's fin) and stdout is written and closed, the proxy sends what ssh has
  already written to its stdin, then its own fin, and closes 1000 without waiting for stdin EOF. ssh usually
  terminates the proxy at that point anyway; ws-dial build 3 then ends the session by itself (its target is gone).
  RDV_WAIT_STDIN_EOF=1 restores build 2 (the fin is sent only at stdin EOF).
- ssh's small stdin writes are coalesced into frames of up to 64 KiB within 3 ms (rdvlib.ResumableLeg);
  RDV_COALESCE=0 restores build 2 (one frame per write).

Build 4 (research/review-b3.md C1, m2, m4):
- Detached session (RDV_PROXY_DETACH, default on). At exit ssh writes its last bytes (CHANNEL_CLOSE + DISCONNECT)
  to our stdin, closes both pipes, then terminates the proxy process (Windows: TerminateProcess; POSIX: SIGHUP),
  often before those bytes left. So the process ssh starts only launches a worker (this script, same environment,
  its stdio handles, a new process group) and waits for it. ssh's kill ends the launcher; the worker forwards what
  ssh wrote, sees stdin EOF, sends its fin (acking what it delivered first) and ends the session cleanly with both
  fins exchanged, then exits. After stdin EOF it gives the session at most RDV_LINGER_S (default 15) seconds, drops
  its stderr if that is a pipe (so a caller that captured ssh's stderr is not held), and discards what it can no
  longer write to the gone ssh instead of failing. RDV_PROXY_DETACH=0 restores build 3 (one process).
- The early fin (build 3) never cuts a send in two (m2): if a write is still blocked 2 s after sshd's end, the early
  fin is skipped and stdin EOF or the peer's end finishes the session.
- Before each upload write, delivered is synced from the stdout thread's count, so a piggybacked ack (rdvlib
  RDV_ACK_PIGGYBACK) covers every byte ssh may have answered.
- Fallbacks also honoured here (rdvlib): RDV_TARGET_GONE_OK=0, RDV_ACK_PIGGYBACK=0, RDV_COALESCE_IDLE=0,
  RDV_FINE_TIMER=0.
"""

# Build 4: the launcher imports only what it needs (os, subprocess, sys, time: about 55 ms of Python start-up on this
# PC against about 120 ms with asyncio and rdvlib); the worker loads the rest (_lib()).
import os
import subprocess
import sys
import time

from dot_bridge.windows_console import BACKGROUND, NO_WINDOW

WORKER_ARG = "--rdv-worker"
R = None  # rdvlib, loaded by _lib()


def _lib():
    global R
    if R is None:
        from dot_bridge.rendezvous import rdvlib

        R = rdvlib
    return R


def log(msg):
    """RDV_DEBUG=1: redacted log lines to stderr, or (build 4) appended to the file RDV_LOG names (test harnesses:
    a detached worker drops a piped stderr once ssh has gone)."""
    if os.environ.get("RDV_DEBUG"):
        line = f"[rdv {os.getpid()} {time.monotonic():.3f}] {_lib().redact(str(msg))}\n"
        try:
            if os.environ.get("RDV_LOG"):
                with open(os.environ["RDV_LOG"], "a", encoding="utf-8") as f:
                    f.write(line)
            else:
                sys.stderr.write(line)
                sys.stderr.flush()
        except Exception:  # noqa: BLE001  (stderr dropped after ssh left)
            pass


def _stderr_is_pipe() -> bool:
    try:
        import stat

        return stat.S_ISFIFO(os.fstat(2).st_mode)
    except Exception:  # noqa: BLE001
        return False


def _drop_stderr():
    """ssh is gone: let go of its stderr pipe (a caller may be reading it until EOF)."""
    try:
        nul = os.open(os.devnull, os.O_RDWR)
        os.dup2(nul, 2)
        os.close(nul)
    except Exception:  # noqa: BLE001
        pass


class PairingFailed(Exception):
    """The initial WebSocket pairing failed before the proxy read stdin or wrote stdout."""


async def bridge(url, token, detached=False):
    import asyncio
    import queue
    import threading

    _lib()
    loop = asyncio.get_running_loop()
    leg = R.ResumableLeg(R.ws_dialer(url, token), auto_deliver=False, log=log)
    try:
        timing = await leg.start()
    except Exception as exc:
        raise PairingFailed from exc
    log(f"leg {timing} window {leg.W}{' (detached worker)' if detached else ''}")
    q: asyncio.Queue = asyncio.Queue(maxsize=8)  # stdin chunks of at most 1 MiB: 8 MiB bound
    linger = float(os.environ.get("RDV_LINGER_S", "15") or 15)
    stdin_eof = threading.Event()
    handed = [0]  # bytes the stdout thread has written to ssh (or discarded once ssh is gone)

    def on_stdin_eof():
        """ssh closed our stdin: it is exiting (and may terminate the launcher at any moment)."""
        if detached and _stderr_is_pipe():
            log("stdin EOF: dropping stderr (a pipe)")
            _drop_stderr()

        def overdue():
            if not (leg.done or leg.error):
                log(f"session not ended {linger}s after stdin EOF: giving up")
                leg._fail(R.SessionLost(f"not ended {linger}s after ssh closed stdin"))

        loop.call_later(linger, overdue)

    def stdin_thread():
        src = sys.stdin.buffer.raw if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer
        while True:
            try:
                d = src.read(1 << 20)
            except Exception:  # noqa: BLE001
                d = b""
            if not d:
                stdin_eof.set()
                try:
                    loop.call_soon_threadsafe(on_stdin_eof)
                except RuntimeError:
                    return
            try:
                asyncio.run_coroutine_threadsafe(q.put(d), loop).result()  # blocks while the queue is full
            except BaseException:  # noqa: BLE001  (the loop is gone, or the put was cancelled at shutdown)
                return
            if not d:
                return

    out_q: queue.Queue = queue.Queue(maxsize=64)
    wrote = asyncio.Event()
    out_dead = threading.Event()

    def stdout_thread():
        out = sys.stdout.buffer
        gone = False  # build 4: ssh left after closing our stdin: the rest is discarded, not an error
        try:
            while True:
                d = out_q.get()
                if d is None:
                    if not gone:
                        try:
                            out.close()  # sshd's end: ssh sees EOF (the half-close)
                        except Exception:  # noqa: BLE001
                            pass
                    return
                if not gone:
                    try:
                        out.write(d)
                        out.flush()
                    except Exception:
                        if not stdin_eof.is_set():
                            raise
                        gone = True
                        log("stdout gone after stdin EOF (ssh left): discarding the rest of sshd's stream")
                handed[0] += len(d)
                loop.call_soon_threadsafe(leg.mark_delivered_to, handed[0])
        except Exception as exc:  # noqa: BLE001  (ssh went away)
            loop.call_soon_threadsafe(leg._fail, exc)
        finally:
            out_dead.set()
            try:
                loop.call_soon_threadsafe(wrote.set)
            except RuntimeError:
                pass

    async def put_out(m):
        """Hand a chunk to the stdout thread without ever blocking the loop, and never on a dead thread."""
        while True:
            if out_dead.is_set():
                raise leg.error or R.SessionLost("stdout closed")
            try:
                out_q.put_nowait(m)
                return
            except queue.Full:
                await asyncio.sleep(0.01)

    threading.Thread(target=stdin_thread, daemon=True).start()
    threading.Thread(target=stdout_thread, daemon=True).start()

    sending = False  # up() is inside leg.send(): a cancel there would cut a write in two

    async def up():
        nonlocal sending
        while True:
            d = await q.get()
            if not d:
                leg.mark_delivered_to(handed[0])
                leg.send_eof()  # ssh closed our stdin: our half of the stream is done (acked first: rdvlib)
                return
            while not q.empty() and len(d) < (4 << 20):
                n = q.get_nowait()
                if not n:
                    q.put_nowait(n)
                    break
                d += n
            leg.mark_delivered_to(handed[0])  # build 4: what ssh may be answering is counted before our bytes go
            sending = True
            try:
                await leg.send(d)
            finally:
                sending = False

    async def down():
        while True:
            m = await leg.recv()
            if not m:
                await put_out(None)
                return
            await put_out(m)

    async def end_without_stdin_eof():
        """Build 3: sshd has ended and its stream is written: send what ssh already wrote, then our fin."""
        t_end = time.monotonic() + 2.0
        while sending and time.monotonic() < t_end:
            await asyncio.sleep(0.005)
        if sending:
            # build 4 (m2): never cancel up() inside leg.send(): skip the early fin; stdin EOF or the peer's end
            # (ws-dial's target-gone end) finishes the session
            log("peer fin delivered but a send is still blocked: no early fin")
            return
        u.cancel()  # up() is waiting in q.get(): an item it was woken for stays in the queue
        await asyncio.gather(u, return_exceptions=True)
        if leg.fin_total is not None or leg.done or leg.error:
            return  # stdin EOF came first, or the session already ended
        while True:
            try:
                d = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not d:
                break
            leg.mark_delivered_to(handed[0])
            await leg.send(d)
        log("peer fin delivered: sending our fin without waiting for stdin EOF")
        leg.mark_delivered_to(handed[0])
        leg.send_eof()

    u = asyncio.create_task(up())
    try:
        await down()
        await wrote.wait()
        if os.environ.get("RDV_WAIT_STDIN_EOF") != "1":
            await end_without_stdin_eof()  # (a stdout failure has already ended the session: it returns at once)
        await leg.wait_done()
    finally:
        u.cancel()
        log(f"end: {leg.stats}")
        await leg.aclose()


def launch_worker(env=None, portal=()) -> int | None:
    """Build 4: run the session in a worker process that survives ssh terminating us. Returns the worker's exit code,
    or None when it could not be started (the caller then runs the session in this process)."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = (
            NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )  # no console Ctrl-C; ssh's TerminateProcess hits us only
    else:
        kw["start_new_session"] = True  # ssh's SIGHUP (and a terminal's) reaches only this launcher
    try:
        p = subprocess.Popen(
            [sys.executable, "-I", "-m", "dot_bridge.rendezvous.rdv_proxy", WORKER_ARG, *portal],
            stdin=0,
            stdout=1,
            stderr=2,
            close_fds=True,
            env=env,
            **kw,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"worker launch failed ({type(exc).__name__}); running in this process")
        return None
    # Let go of the pipes: ssh must see the worker's half-close of stdout, and a caller reading ssh's stderr must
    # see EOF when the worker drops it.
    try:
        nul = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(nul, fd)
        os.close(nul)
    except Exception:  # noqa: BLE001
        pass
    return p.wait()


async def bridge_v2(url, token):
    """Credit-based 0.10.0 SSH stream. Stop on the relay's EOF or a closed stdio pipe."""
    import asyncio

    try:
        ws, _ = await _lib().open_leg(url, token)
    except Exception as exc:
        raise PairingFailed from exc

    async def upload():
        # A daemon reader lets the process exit if the peer closes while stdin is idle.
        import threading

        queue = asyncio.Queue(maxsize=1)
        loop = asyncio.get_running_loop()

        def read():
            src = getattr(sys.stdin.buffer, "raw", sys.stdin.buffer)
            while True:
                try:
                    block = src.read(256 << 10)
                    asyncio.run_coroutine_threadsafe(queue.put(block), loop).result()
                except (OSError, ValueError, RuntimeError):
                    return
                if not block:
                    return

        threading.Thread(target=read, daemon=True).start()
        while block := await queue.get():
            await ws.dbr_credit.take(len(block))
            await ws.send(block)
        await ws.close()

    async def download():
        async for frame in ws:
            if isinstance(frame, bytes):
                await asyncio.to_thread(sys.stdout.buffer.write, frame)
                await asyncio.to_thread(sys.stdout.buffer.flush)
            elif frame == "eof":
                break
            else:
                ws.dbr_credit.add(frame)

    tasks = [asyncio.create_task(coro()) for coro in (upload, download)]
    heartbeat = asyncio.create_task(_lib().heartbeat(ws))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        ws.dbr_credit.kill()
        heartbeat.cancel()
        for task in tasks:
            task.cancel()
        await ws.close()
        await asyncio.gather(*tasks, heartbeat, return_exceptions=True)


def run(detached: bool, env=None, portal=()) -> int:
    import asyncio

    _lib()
    try:
        env = os.environ if env is None else env
        url, token = env["DBR_RDV_URL"], env["DBR_RDV_TOKEN"]
        if env.get("RDV_WORKER") == "v0100" or env.get("RDV_PROTO") == "2":
            asyncio.run(bridge_v2(url, token))
        else:
            asyncio.run(bridge(url, token, detached))
        return 0
    except PairingFailed:
        if not portal:
            print("rdv_proxy: rendezvous pairing failed", file=sys.stderr)
            return 1
        home, handle = portal
        print("Rendezvous pairing failed. Opening the owner portal.", file=sys.stderr)
        clean = {k: v for k, v in env.items() if k not in ("DBR_RDV_URL", "DBR_RDV_TOKEN")}
        return subprocess.call(
            [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", home, "compute", "proxy", handle],
            env=clean,
            # By name: on Windows a program without a window of its own does not get the pipes of ssh otherwise. Other
            # programs that speak for us take windows_console.takeover_options().
            stdin=0,
            stdout=1,
            stderr=2,
            **BACKGROUND,
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"rdv_proxy: {type(exc).__name__}: {R.redact(str(exc))[:200]} (cause: {R.cause_of(exc)})"
        if os.environ.get("RDV_LOG"):
            log(msg)
        try:
            sys.stderr.write(msg + "\n")
        except Exception:  # noqa: BLE001
            pass
        return 1


def serve(env=None, portal=()):
    if os.environ.get("RDV_PROXY_DETACH", "1") != "0":
        rc = launch_worker(env, portal)
        if rc is not None:
            return rc
    return run(detached=False, env=env, portal=portal)


if __name__ == "__main__":
    sys.exit(run(detached=True, portal=sys.argv[2:]) if sys.argv[1:2] == [WORKER_ARG] else serve())
