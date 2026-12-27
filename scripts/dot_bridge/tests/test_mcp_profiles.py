import hashlib

import pytest

from dot_bridge.errors import ValidationError
from dot_bridge.mcp_stdio import McpDispatcher, _wire_json
from dot_bridge.profiles import ProfileContext, ProfileInfo, selected_profiles


def test_selection_pins_distinct_homes_without_opening_them(tmp_path):
    ctx = ProfileContext(
        "base",
        tmp_path,
        "test",
        discovered=(
            ProfileInfo("a", tmp_path / "one", aliases=("alias",)),
            ProfileInfo("b", tmp_path / "two"),
        ),
    )
    chosen = selected_profiles(ctx, "alias,b")
    assert list(chosen) == ["alias", "b"]
    assert chosen["alias"].locked_codex_home == tmp_path / "one"
    assert not chosen["alias"].allow_cross_profile
    assert not list(tmp_path.iterdir())
    for bad in ("a,alias", "a,auto", "missing", "a,", ""):
        with pytest.raises(ValidationError):
            selected_profiles(ctx, bad)


@pytest.mark.parametrize(
    ("credits", "digest"),
    [
        (False, "9207a1b9da36481286d2ec6cd2509797b7cfbbff079600c2cb72604436fd9d82"),
        (True, "2890819f6f5f8f96e49dfd3a45b724ed0f3f53509ef592d644833c241dc26c8a"),
    ],
)
def test_single_home_discovery_bytes(tmp_path, credits, digest):
    server = McpDispatcher(ProfileContext("test", tmp_path, "test"), allow_codex_credits=credits)
    assert hashlib.sha256(_wire_json(server._handle_tools_list()).encode()).hexdigest() == digest
    server.close()
