# SPDX-License-Identifier: 0BSD
"""A purchase while an update publishes, hands over, ends and starts lease timers: every order of these steps."""

import heapq
import itertools
from types import SimpleNamespace

import pytest

from dot_bridge import __version__, compute_record
from dot_bridge import compute_maintenance as timer
from dot_bridge.compute_draft import SCHEMA
from dot_bridge.errors import BridgeError

NEVER = None


class World:
    """One lock, a clock that only a sleep moves, and timers that take the lock, hand it over or die."""

    def __init__(self, tmp_path, monkeypatch, *, published, gap, start):
        self.now, self.steps, self.count = 1000.0, [], itertools.count()
        self.holder, self.published, self.gap, self.start = None, False, gap, start
        self.started, self.blink = [], 0.0
        (tmp_path / ".dot_bridge/env").mkdir(parents=True)
        self.home = tmp_path
        compute_record.note_path(timer.timer_lock(tmp_path).lock_file).write_text("{}")
        monkeypatch.setattr(timer.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(timer.time, "sleep", self.sleep)
        monkeypatch.setattr(timer, "holder", lambda path: self.holder)
        monkeypatch.setattr(timer, "alive", lambda home: self.holder is not None)
        monkeypatch.setattr(timer, "spawn", self.spawn)
        monkeypatch.setattr(timer, "held_original", lambda owner, home: False)
        monkeypatch.setattr(timer, "timer_place", self.place)
        monkeypatch.setattr("dot_bridge.distribution.running_build", lambda: "before")
        if published is not NEVER:
            self.at(published, self.publish)

    def at(self, delay, step):
        heapq.heappush(self.steps, (self.now + delay, next(self.count), step))

    def sleep(self, seconds):
        end = self.now + seconds
        while self.steps and self.steps[0][0] <= end:
            self.now, _, step = heapq.heappop(self.steps)
            step()
        self.now = end

    def note(self, pid, version, build, where=None):
        return dict(action="lease timer", pid=pid, schema=SCHEMA, version=version, build=build, where=where)

    def place(self, owner, home):
        if owner["where"] == "elsewhere" or self.now < self.blink:
            return "elsewhere"  # Two reads around the publication make one installation look like two.
        return "selected" if owner["build"] == "after" and self.published else None

    def publish(self):
        self.published, self.blink = True, self.now + 0.3

    def release(self, owner, *, successor):
        if self.holder is owner:
            self.holder = None
            if successor:
                self.successor()

    def successor(self):
        if self.gap is not NEVER:
            build = "after" if self.published else "before"  # The new place exists since the publication.
            self.at(self.gap, lambda: self.take(self.note(30, __version__, build)))

    def take(self, owner):
        if self.holder is None:
            self.holder = owner
            return True

    def spawn(self, home):
        """The timer of the old place. After the publication it hands over at once and ends in order."""
        child = SimpleNamespace(returncode=None, poll=lambda: child.returncode)
        owner = self.note(100 + len(self.started), __version__, "before")
        self.started.append(self.now)

        def begin():
            if self.published or not self.take(owner):
                child.returncode = 0
                if self.published and self.holder is None:
                    self.successor()

        self.at(self.start, begin)
        return child

    def buy(self):
        timer.before_purchase(self.home, lambda text: None)


OLD = {
    "no old timer": (),
    "hands over": tuple((at, True) for at in (0.3, 1, 3, 20)),
    "dies": tuple((at, False) for at in (0.3, 1, 3, 20)),
}


@pytest.mark.parametrize("old", OLD)
def test_every_order_of_an_update_ends_with_a_timer_that_fits(old, tmp_path, monkeypatch):
    orders = itertools.product((NEVER, 0, 0.1, 0.9, 2.9, 7), OLD[old] or (None,), (0.1, 1.5, 4), (0.1, 0.3, 2))
    for number, (published, end, gap, start) in enumerate(orders):
        with monkeypatch.context() as patch:
            world = World(tmp_path / str(number), patch, published=published, gap=gap, start=start)
            if end:
                world.holder = first = world.note(10, "0.2.2", "old")
                world.at(end[0], lambda: world.release(first, successor=end[1]))
            began = world.now
            world.buy()
            order = (old, published, end, gap, start)
            assert world.holder and world.holder["version"] == __version__, order
            last = max([0, *(t for t in (published, end and end[0]) if t)])
            assert world.now - began <= last + 2 * timer.PASS_S + 2 * (gap + start), (order, world.now - began)
            assert len(world.started) <= timer.STARTS, order


def test_a_timer_that_runs_and_fits_costs_no_wait(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, published=NEVER, gap=1, start=1)
    world.holder = world.note(5, __version__, "before")
    began = world.now
    world.buy()
    assert world.now == began and not world.started


def test_the_timer_of_another_installation_is_named_soon(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, published=NEVER, gap=1, start=1)
    world.holder = world.note(5, "0.2.2", "old", "elsewhere")
    began = world.now
    with pytest.raises(BridgeError, match="process 5 has not handed"):
        world.buy()
    assert world.now - began <= timer.FOREIGN_S + 0.5 and not world.started


def test_nothing_is_bought_when_no_timer_comes(tmp_path, monkeypatch):
    # Each started timer ends at once, and the successor is cut off every time.
    world = World(tmp_path, monkeypatch, published=0, gap=NEVER, start=0.3)
    began = world.now
    with pytest.raises(BridgeError, match="did not start"):
        world.buy()
    assert len(world.started) == timer.STARTS and world.now - began < 25


def test_an_old_timer_that_never_hands_over_ends_the_wait_once(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, published=1, gap=1, start=1)
    world.holder = world.note(5, "0.2.2", "old")
    began = world.now
    with pytest.raises(BridgeError, match="process 5 has not handed"):
        world.buy()
    assert world.now - began <= timer.HAND_OVER_S + 2 * timer.PASS_S + timer.SUCCESSOR_S + 1 and not world.started


def test_a_start_that_is_not_possible_says_so_at_once(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, published=NEVER, gap=1, start=1)

    def refused(home):
        raise OSError("no more processes")

    monkeypatch.setattr(timer, "spawn", refused)
    began = world.now
    with pytest.raises(BridgeError, match="did not start .no more processes."):
        world.buy()
    assert world.now == began


@pytest.mark.parametrize("named_after, bought", [(6, True), (NEVER, False)])
def test_a_holder_without_a_name_gets_some_seconds(named_after, bought, tmp_path, monkeypatch):
    # A timer takes its lock first and writes its note after its imports.
    world = World(tmp_path, monkeypatch, published=NEVER, gap=1, start=1)
    world.holder = world.note(5, __version__, "before")
    monkeypatch.setattr(
        timer, "holder", lambda path: world.holder if named_after and world.now >= 1000 + named_after else None
    )
    if bought:
        world.buy()
    else:
        with pytest.raises(BridgeError, match="no verified owner"):
            world.buy()
        assert world.now - 1000 < 2 * timer.PASS_S + 1
    assert not world.started
