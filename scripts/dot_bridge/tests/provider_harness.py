# SPDX-License-Identifier: 0BSD
"""A gateway on a real WorkerPool over the scripted ASB of test_worker_plane (not a test module)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
from test_worker_plane import FakeAsb, FakeBackend, make_pool

from dot_bridge.agent_spec import DEFAULT_MODEL
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.profiles import ProfileContext

TOKEN = "harness-token-not-secret"
# Only for a gateway that hangs. Many writes of one answer wait for the disk, 10 s on a busy Windows host (measured).
ANSWER_S = 60.0
FIXTURES = Path(__file__).resolve().parent / "fixtures"
CATALOG = [
    {
        "slug": "gpt-6.3-astra",
        "visibility": "list",
        "context_window": 272000,
        "max_context_window": 872000,
        "effective_context_window_percent": 95,
        "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high", "xhigh")],
    },
    {
        "slug": "gpt-6.2-sol",
        "visibility": "list",
        "context_window": 500000,
        "max_context_window": 872000,
        "supported_reasoning_levels": [{"effort": e} for e in ("low", "medium", "high")],
    },
]


# The same catalog with the built-in default of Dot workers in front.
WORKER_CATALOG = [dict(CATALOG[0], slug=DEFAULT_MODEL), CATALOG[1]]


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def sse_events(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        if line.startswith("data: ") and line[6:] != "[DONE]":
            out.append(json.loads(line[6:]))
    return out


class Harness:
    def __init__(self, tmp_path: Path, **config: Any) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "codex"
        self.home.mkdir(parents=True, exist_ok=True)
        self.asb = FakeAsb()
        self.backend = FakeBackend()
        self.log_path = tmp_path / "access.jsonl"
        self.pools: list[Any] = []
        bundle = MagicMock()
        bundle.backend.auth.read.return_value.account_id = "harness-account"
        bundle.backend.get_wham_models.return_value = {"models": CATALOG}
        bundle.delegates.delegate.return_value = {"status": "completed", "dot": "Dot", "text": "ROOM_REPLY"}
        self.bundle = bundle
        self.dispatcher = MagicMock()
        self.dispatcher.profile_ctx = ProfileContext(
            name="default",
            codex_home=self.home,
            source="test",
            email=None,
            locked_codex_home=self.home,
            allow_cross_profile=False,
        )
        self.dispatcher.allow_danger_sandbox = False
        self.dispatcher._get_clients.return_value = bundle
        self.config = dict(
            port=0,
            principals=parse_token_specs([TOKEN]),
            worker_pool_factory=self._pool,
            log_file=self.log_path,
            confirm_wait_seconds=0.5,
            sse_keepalive_seconds=0.2,
            force_plane="worker",
        )
        self.config.update(config)
        self.server: Any = None
        self.start()

    def _pool(self, pctx: Any, bundle: Any, *, asb=None) -> Any:
        pool = make_pool(
            pctx.codex_home,
            self.backend,
            self.asb if asb is None else asb,
            source_originators=("orbit_cca", "orbit_cca_web"),
            tool_deadline_s=900,
            # As production's default_pool_factory: the gateway's Codex-credit opt-in reaches the pool.
            allow_codex_credits=bool(self.config.get("allow_codex_credits")),
        )
        self.pools.append(pool)
        return pool

    def start(self) -> None:
        self.server = create_http_server(self.dispatcher, HttpGatewayConfig(**self.config))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def post(self, path: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
        hdrs = {"Authorization": f"Bearer {TOKEN}", **(headers or {})}
        return httpx.post(self.base + path, json=body, headers=hdrs, timeout=ANSWER_S)

    def get(self, path: str, *, auth: bool = True) -> httpx.Response:
        hdrs = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
        return httpx.get(self.base + path, headers=hdrs, timeout=10.0)

    def log(self, rows: int = 0) -> list[dict[str, Any]]:
        """Access-log rows for generation routes. The server writes a row after the response body, so
        wait until at least `rows` exist."""
        deadline = time.monotonic() + 5.0
        while True:
            text = self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""
            out = [json.loads(line) for line in text.splitlines() if line.strip()]
            out = [r for r in out if r.get("path") in ("/v1/responses", "/v1/chat/completions")]
            if len(out) >= rows or time.monotonic() > deadline:
                return out
            time.sleep(0.02)
