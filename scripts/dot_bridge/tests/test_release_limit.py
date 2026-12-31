# SPDX-License-Identifier: 0BSD
import io
import json
from urllib.error import HTTPError

import pytest

from dot_bridge import release_archive


def test_exhausted_core_quota_reports_reset_and_immediate_install(monkeypatch):
    # The address in the provider's diagnostic belongs to the caller.
    address = "192.0.2." + "1"
    payload = json.dumps(
        {
            "message": f"API rate limit exceeded for {address}. (But here's the good news: Authenticated requests get a higher rate limit. Check out the documentation for more details.)",
            "documentation_url": "https://docs.github.com/rest/overview/resources-in-the-rest-api#rate-limiting",
        }
    ).encode()

    def limited(url, timeout):
        raise HTTPError(
            url,
            403,
            "Forbidden",
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798724817"},
            io.BytesIO(payload),
        )

    monkeypatch.setattr(release_archive.urllib.request, "urlopen", limited)
    with pytest.raises(ValueError) as error:
        release_archive.release_metadata(release_archive.COMMIT_API)
    assert "2026-12-31 13:46 UTC" in str(error.value)
    assert "local" in str(error.value) and "SHA-256" in str(error.value)
    assert address not in str(error.value)


@pytest.mark.parametrize("reset", ["broken", "9" * 128])
def test_invalid_reset_still_reports_the_limit(monkeypatch, reset):
    def limited(url, timeout):
        raise HTTPError(url, 429, "", {"X-RateLimit-Reset": reset}, None)

    monkeypatch.setattr(release_archive.urllib.request, "urlopen", limited)
    with pytest.raises(ValueError, match="rate limit.*local"):
        release_archive.release_metadata(release_archive.COMMIT_API)
