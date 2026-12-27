from types import SimpleNamespace

from dot_bridge import mcp_compute
from test_mcp_profiles import multi


HANDLE = "env-" + "1" * 32


def test_remembered_compute_handle_is_visible_only_in_its_home(tmp_path):
    server, _ = multi(tmp_path, 2)
    first, second = [SimpleNamespace(profile_ctx=p, http_client=None) for p in server.profiles.values()]
    try:
        mcp_compute._remember(server, second, {"handle": HANDLE})
        assert HANDLE in mcp_compute.visible_leases(server, second)
        assert HANDLE not in mcp_compute.visible_leases(server, first)
    finally:
        server.close()
