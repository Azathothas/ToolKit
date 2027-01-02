# SPDX-License-Identifier: 0BSD
"""One scripted service for several real gateway processes (not a test module).

The test process holds the service of test_pool_recovery. Each gateway process reaches it over a local socket, so the
turns, the open tool calls and the readers outlive a gateway, as at the real service. `install` runs in the gateway."""

from __future__ import annotations

import errno
import os
import pickle
import queue
import threading
from multiprocessing.managers import BaseManager
from pathlib import Path

KEY = b"two gateways"
CALLS = (
    "read_thread list_turns list_threads list_items fork_thread prewarm update_config archive_thread resume "
    "interrupt_turn add_user_message respond_server_request"
).split()


class Link(BaseManager):
    pass


class Remote:
    """What a gateway process may ask. An exception travels as its class and its fields."""

    def __init__(self, managed=False):
        from test_cloud_env import EnvAsb
        from test_pool_recovery import Service
        from test_worker_plane import FakeAsb

        self.asb = EnvAsb() if managed else FakeAsb()
        self.managed = managed
        self.service = Service(self.asb)
        self.lock = threading.Lock()
        self.readers = {}

    @staticmethod
    def _failed(exc):
        return "error", type(exc), exc.args, {k: v for k, v in vars(exc).items() if _travels(v)}

    def call(self, account, name, args, kwargs):
        try:
            if self.managed and name == "add_user_message":
                self.asb.container_of.setdefault(args[0], f"ccarenv_fake{len(self.asb.container_of) + 1:08d}")
            if name in ("fork_thread", "prewarm"):
                with self.lock:
                    reply = getattr(self.asb, name)(*args, **kwargs)
                    self.service.owner[reply["thread"]["id"]] = account
            else:
                reply = getattr(self.asb, name)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the gateway raises it again
            return self._failed(exc)
        return "reply", reply

    def attach(self, pid, thread):
        events, ready, stop = queue.Queue(), threading.Event(), threading.Event()

        def pump():
            try:
                for event in self.service.attach(thread, cancel_event=stop, on_connected=ready.set):
                    events.put(("reply", event))
            except Exception as exc:  # noqa: BLE001
                events.put(self._failed(exc))
            ready.set()
            events.put(("end",))

        threading.Thread(target=pump, daemon=True).start()
        ready.wait(10)
        with self.lock:
            number = len(self.readers)
            self.readers[number] = (pid, thread, events, stop)
        return number

    def take(self, number):
        try:
            return self.readers[number][2].get(timeout=0.2)
        except queue.Empty:
            return None

    def leave(self, number):
        self.readers[number][3].set()

    def reading(self, pid):
        """The threads that this gateway process still reads."""
        return {thread for owner, thread, _, stop in self.readers.values() if owner == pid and not stop.is_set()}


def _travels(value):
    try:
        pickle.loads(pickle.dumps(value))
    except Exception:  # noqa: BLE001
        return False
    return True


def host(managed=False):
    """Serve a new service. Returns it, and the port for the gateways."""
    remote = Remote(managed)
    Link.register("remote", callable=lambda: remote, exposed=("call", "attach", "take", "leave"))
    server = Link(("127.0.0.1", 0), KEY).get_server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return remote, server.address[1]


# --- in the gateway process ---

STEPS = (
    "before the mark",
    "before the interrupt",
    "after the interrupt",
    "before the binding goes",
    "after the binding went",
    "after the place is free",
    "before the new owner is written",
    "after the new owner is written",
    "before the submission",
    "after the submission",
    "before the turn is written",
    "after the turn is written",
)


def install(root: Path, port: int):
    from unittest.mock import MagicMock

    from provider_harness import CATALOG
    from test_worker_plane import FakeAsb, FakeBackend

    from dot_bridge import affinity, gateway_share, http_server, mcp_stdio, provider_bridge, worker_plane
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.auth import AuthManager

    Link.register("remote")
    link = Link(("127.0.0.1", port), KEY)
    link.connect()
    remote = link.remote()

    def die(step):
        """End this process here, without any clean-up, if the test asked for it. Only once."""
        file = root / "die"
        try:
            if file.read_text() != step:
                return
            file.rename(root / "died")
        except OSError:
            return
        os._exit(9)

    def around(owner, name, before=None, after=None, when=lambda *args, **kwargs: True):
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            asked = when(*args, **kwargs)
            if asked and before:
                die(before)
            result = real(*args, **kwargs)
            if asked and after:
                die(after)
            return result

        setattr(owner, name, wrapped)

    def opened(answer):
        if answer[0] == "error":
            _, kind, args, fields = answer
            exc = kind.__new__(kind)
            exc.args = args
            exc.__dict__.update(fields)
            raise exc
        return answer[1]

    class Asb(FakeAsb):
        def __init__(self, account):
            super().__init__()
            self.account = account

        def attach(self, thread, *, cancel_event=None, on_connected=None, **_):
            number = remote.attach(os.getpid(), thread)
            on_connected and on_connected()
            try:
                while not (cancel_event and cancel_event.is_set()):
                    answer = remote.take(number)
                    if answer is None:
                        continue
                    if answer[0] == "end":
                        return
                    yield opened(answer)
            finally:
                remote.leave(number)

    if (root / "managed").exists():
        worker_plane._registry_directory = lambda: root / "registries"
        pump = worker_plane.AsbTurnDriver._run_pump

        def read_events(driver):
            try:
                (root / "lose-stream").unlink()
            except FileNotFoundError:
                return pump(driver)
            driver.detach()  # Local stream loss leaves the remote turn running.

        worker_plane.AsbTurnDriver._run_pump = read_events
    for name in CALLS + (["unary"] if (root / "managed").exists() else []):

        def call(self, *args, _name=name, **kwargs):
            return opened(remote.call(self.account, _name, args, {k: v for k, v in kwargs.items() if _travels(v)}))

        setattr(Asb, name, call)

    around(worker_plane.WorkerPool, "leave_turn", before="before the mark")
    around(Asb, "interrupt_turn", "before the interrupt", "after the interrupt")
    around(provider_bridge.BindingStore, "forget", "before the binding goes", "after the binding went")
    around(gateway_share.Shares, "leave", after="after the place is free")
    around(Asb, "add_user_message", "before the submission", "after the submission")

    def new_owner(conv, route, **_):
        return bool(route.intent and route.intent.account != route.account)

    def has_turn(conv, route, **_):
        return bool(route.intent and route.intent.account == route.account)

    save = affinity.Conversation
    around(save, "save", "before the turn is written", "after the turn is written", has_turn)
    around(save, "save", "before the new owner is written", "after the new owner is written", new_owner)

    fail_claim = root / "full-on-claim"
    if fail_claim.exists():
        save_registry = worker_plane.WorkerRegistry.save

        def save_with_full_disk(self, rows, **kwargs):
            if fail_claim.exists() and any(row.get("tool_timeout_turn") for row in rows.values()):
                fail_claim.rename(root / "claim-write-failed")
                raise OSError(errno.ENOSPC, "synthetic disk full")
            return save_registry(self, rows, **kwargs)

        worker_plane.WorkerRegistry.save = save_with_full_disk

    hand_over = provider_bridge.WorkerBridge.hand_over
    provider_bridge.WorkerBridge.hand_over = lambda self: None if (root / "keep").exists() else hand_over(self)
    started = worker_plane.WorkerPool.__init__

    def start(self, *args, **kwargs):
        started(self, *args, **kwargs | {"tool_deadline_s": float(os.environ["TWO_GATEWAYS_DEADLINE"])})

    deadlines = root / "expire-tools"
    if deadlines.is_dir():
        check = worker_plane.AsbTurnDriver._check_tool_deadlines

        def check_deadlines(self, now):
            if self.turn_id and (trigger := deadlines / self.turn_id).is_file():
                trigger.unlink()
                self.when_over(lambda: trigger.with_suffix(".ended").touch())
                now += self.tool_deadline_s
            check(self, now)

        worker_plane.AsbTurnDriver._check_tool_deadlines = check_deadlines

    worker_plane.WorkerPool.__init__ = start
    if idle := os.environ.get("TWO_GATEWAYS_IDLE"):
        configure = http_server.HttpGatewayConfig.__init__

        def patient(self, *args, **kwargs):
            configure(self, *args, **kwargs)
            self.socket_timeout = float(idle)

        http_server.HttpGatewayConfig.__init__ = patient
    if wait := os.environ.get("TWO_GATEWAYS_WAIT"):
        http_server.SHARE_WAIT_S = float(wait)
    if os.environ.get("TWO_GATEWAYS_IDLE_YIELDS") == "0":
        from dot_bridge.gateway_share import Shares

        Shares._rest = staticmethod(lambda *args: None)

    def clients(self, target):
        bundle, base = MagicMock(), FakeBackend()
        base.auth = AuthManager(target.codex_home)
        base.get_wham_models = lambda **_: {"models": CATALOG}
        bundle.quota.after_refusal = lambda: None
        bundle.backend, bundle.asb = base, Asb(target.name)
        bundle.ledger = AnalyticsLedger(target.codex_home)
        return bundle

    mcp_stdio.McpDispatcher._create_clients = clients
