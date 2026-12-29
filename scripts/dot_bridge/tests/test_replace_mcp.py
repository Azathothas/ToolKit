from test_mcp_compute import call, server, scope
from dot_bridge import mcp_stdio


def test_replace_is_gated_and_session_scoped(tmp_path):
    d = server(tmp_path, destructive=False)
    try:
        assert "compute_replace" in mcp_stdio.DESTRUCTIVE_GATED_TOOLS
        report, failed = call(d, "compute_replace", http=True, scope=scope("one"), unfit=True)
        assert failed and report["code"] == "destructive_tool_disabled"
    finally:
        d.close()


def test_mcp_calls_same_command(tmp_path, monkeypatch):
    from dot_bridge import compute_replace

    received = []

    def apply(manager, target, **opts):
        received.append((target, opts))
        return {"schema": "compute-replace/1", "machines": []}, 0

    monkeypatch.setattr(compute_replace, "command", apply)
    d = server(tmp_path)
    try:
        report, failed = call(d, "compute_replace", unfit=True)
        assert not failed and report["machines"] == []
        assert received[0][0] == "--unfit"
        report, failed = call(d, "compute_replace", unfit=True, lease="sample")
        assert failed and len(received) == 1
    finally:
        d.close()
