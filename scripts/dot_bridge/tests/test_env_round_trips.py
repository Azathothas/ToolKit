# SPDX-License-Identifier: 0BSD
"""Issue 114. Run with pytest -s to see times and requests at 300 ms per service call."""

import time
from types import SimpleNamespace

from test_fix26_l4 import manager as manager
from test_upstream_errors import recorded as recorded

from dot_bridge import cli
from dot_bridge.env_access import _Attachment


def test_fork_command_round_trips(manager, recorded, monkeypatch):
    worker = manager.start()["worker"]
    _Attachment(manager.home).path.unlink()
    backend, http = recorded
    asb = manager.asb
    calls = []

    def delay(obj, name, label):
        original = getattr(obj, name)

        def request(*args, **kwargs):
            calls.append(label(*args))
            time.sleep(0.3)
            return original(*args, **kwargs)

        monkeypatch.setattr(obj, name, request)

    delay(backend, "request_json", lambda method, path: path)
    delay(asb, "read_thread", lambda thread: "ReadThread")
    delay(asb, "unary", lambda method, *_: method.rsplit("/", 1)[-1])
    monkeypatch.setattr(cli, "_emit", lambda *args, **kwargs: None)
    parser = cli._build_parser()
    observed = []
    for verb, params in (
        ("exec", ["--", "true"]),
        ("exec", ["--", "true"]),
        ("status", []),
        ("write", ["/workspace/log", "--text", "x" * 33]),
        ("read", ["/workspace/log"]),
        ("ls", ["/workspace"]),
    ):
        args = parser.parse_args(["--json", "env", verb, "--worker", worker, *params])
        calls.clear()
        start = time.monotonic()
        assert cli._run_env(args, SimpleNamespace(codex_home=manager.home), backend, asb) == 0
        observed.append(len(calls))
        print(f"{verb:6} {time.monotonic() - start:.3f}s  {' '.join(calls)}")
        assert calls.count("ReadThread") == 1
    assert observed == [4, 2, 2, 4, 3, 2]
    assert all("messaging-room" not in path for _, path, _ in http)
