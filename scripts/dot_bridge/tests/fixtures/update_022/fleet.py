# SPDX-License-Identifier: 0BSD
"""A separate released fleet for each profile. The service is the release's own stand-in."""

import json
import os

from conftest import write_auth_json
from test_compute_fleet import cloud as cloud
from dot_bridge import __version__


def test_make(cloud):
    assert __version__ == "0.2.2"
    profile = os.environ["UPGRADE_TEST_PROFILE"]
    write_auth_json(cloud.home, account_id=profile, user_id=profile)
    made, code = cloud.up(profile, "--count", "28", "--over", "28")
    assert code == 0 and len(made["given_out"]) == 28
    for handle, row in cloud.manager.records().items():
        # The stand-in omits two fields supplied by the service on allocation.
        row.update(create_at=row["created"], environment_id=handle.replace("env-", "e"))
        row["compute"]["session_bound"] = False
        cloud.manager._store(handle, row)
    (cloud.home / "made.json").write_text(json.dumps(sorted(made["given_out"])), encoding="utf-8")
