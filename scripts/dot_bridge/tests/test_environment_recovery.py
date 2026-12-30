# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from test_pool_recovery import h as h, managed_client, without_pool

from dot_bridge import replay


@pytest.mark.parametrize("pooled", [True, False])
def test_ordinary_environment_io(h, monkeypatch, tmp_path, pooled):
    client = managed_client(h, monkeypatch, tmp_path)
    if not pooled:
        without_pool(h, "dot")
    # Count reads, writes and locks on the replay path and requests reaching the service.
    calls = {}
    for obj, name in [
        (replay, "read_shared"),
        (replay, "atomic_write_text"),
        (replay, "owned"),
        (h.service, "connect"),
    ]:
        calls[name] = Mock(wraps=getattr(obj, name))
        monkeypatch.setattr(obj, name, calls[name])
    assert client.post()
    counts = {k: v.call_count for k, v in calls.items()}
    assert counts == dict(read_shared=1 if pooled else 2, atomic_write_text=5, owned=3 if pooled else 1, connect=9)
