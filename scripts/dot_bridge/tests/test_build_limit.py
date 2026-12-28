# SPDX-License-Identifier: 0BSD
"""The limit of a build is for the build alone. The wait has its own one, and a build that is stopped blocks nobody."""

import threading
import time
from contextlib import contextmanager

import pytest
from filelock import FileLock
from test_cloud_slots import Service
from test_cloud_slots import make as make
from test_cloud_slots import one_snapshot as one_snapshot
from test_compute_config import compute_config, converge
from test_config_listing import config
from test_config_listing import isolate as isolate
from test_w3_c import FakeBackend

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import env_access as env
from dot_bridge.errors import CloudEnvBusyError

BASE = cwe.COMPUTE_CONFIG_NAME


@contextmanager
def another_build(path, *, until_somebody_waits=False):
    """Another build has the lock while the block runs, or until somebody stands in the line. Yields when it ended."""
    began, free, ended = threading.Event(), threading.Event(), []

    def hold():
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(path)):
            began.set()
            end = time.monotonic() + 30
            while not free.wait(0.01) and time.monotonic() < end:
                if until_somebody_waits and list(path.with_suffix(".queue").glob("*.ticket")):
                    break
            ended.append(time.monotonic())

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert began.wait(30)
        yield ended
    finally:
        free.set()
        thread.join(30)


@pytest.mark.parametrize("verb", ["create", "update"])
def test_the_wait_does_not_use_up_the_time_of_the_build(tmp_path, monkeypatch, verb):
    """Seen live: two of six builds were cut at 1,801 s, and most of that was the wait for the others."""
    service, publish = converge(monkeypatch, compute_config())
    limits = []
    publish.side_effect = lambda *a: limits.append(cwe.current_deadline()) or (service.configs[0], {"ok": True})
    with another_build(cwe._publication_lock_path(tmp_path, BASE), until_somebody_waits=True) as ended:
        out, code = cwe.cloudenv_command(service, tmp_path, verb, config_name=BASE, timeout_s=600)
    # The whole time of the build is left at the end of the other one, however long the wait was.
    assert code == 0 and limits and limits[0] >= ended[0] + 600


def test_the_wait_has_its_own_limit_and_says_what_to_do(tmp_path, monkeypatch):
    service, publish = converge(monkeypatch, compute_config())
    monkeypatch.setattr(cwe, "LINE_WAIT_S", 0.2)
    with another_build(cwe._publication_lock_path(tmp_path, BASE)), pytest.raises(CloudEnvBusyError) as caught:
        cwe.cloudenv_command(service, tmp_path, "create", config_name=BASE)
    text = str(caught.value)
    assert "Nothing was changed. Run the same command again." in text and "could not be acquired" not in text
    assert caught.value.details["reason"] == "build_line" and not publish.called and not service.calls


@pytest.fixture
def discards(monkeypatch):
    """The service ends the machine of a draft that is discarded."""
    answer = Service.unary

    def unary(self, method, request=None, **kw):
        if method.endswith("DiscardOnboardingDraft"):
            self.calls.append(("DiscardOnboardingDraft", request))
            self.gone.add(request["draft_id"].replace("d", "env"))
            return {}
        return answer(self, method, request, **kw)

    monkeypatch.setattr(Service, "unary", unary)


@pytest.mark.parametrize("verb", ["create", "update"])
def test_a_build_that_was_stopped_leaves_nothing_that_blocks_the_next(make, discards, monkeypatch, verb):
    """Its helper machine held the slot, because no request for its end was sent after the limit."""
    name = f"{BASE} 2"
    home, asb = make(config(name, "compute2"))
    setup, clock, passed = cwe.bootstrap, time.monotonic, [0]
    monkeypatch.setattr(time, "monotonic", lambda: clock() + passed[0])

    def slow(*args, **options):
        passed[0] += 601  # The limit passes while the machine installs, whatever this computer does beside it.
        return setup(*args, **options)

    monkeypatch.setattr(cwe, "bootstrap", slow)
    with pytest.raises(cwe.CloudEnvConfigTimeout) as caught:
        cwe.cloudenv_command(asb, home, verb, config_name=name, timeout_s=600)
    text = str(caught.value)
    assert (
        f"The build of '{name}' was stopped after 10 min, the limit of one build. Its snapshot is not finished" in text
    )
    assert "Other builds do not wait for it" in text and "configuration update --compute-configuration" in text
    assert "DiscardOnboardingDraft" in asb.names() and not env.Environments(home, FakeBackend(), asb).records()
    assert cwe._snapshot_pending(home, name).exists()  # The next build of this name goes on with it.
    monkeypatch.setattr(cwe, "bootstrap", setup)
    out, code = cwe.cloudenv_command(asb, home, verb, config_name=name)
    assert code == 0 and out["published"] and not cwe._snapshot_pending(home, name).exists()
