# SPDX-License-Identifier: 0BSD
"""Check computed limits against examples in the compute guide."""

from types import SimpleNamespace

from dot_bridge import compute_fleet, reference


def test_fleet_example_with_fewer_free_configurations(monkeypatch):
    monkeypatch.setattr(compute_fleet, "places", lambda manager: (25, 25))
    args = SimpleNamespace(count=20, over=None, add_configuration=False)
    planned = compute_fleet.plan(None, args, lambda message: None)
    assert f"With 25 free configurations, it plans {planned} machines." in reference.COMPUTE
