# SPDX-License-Identifier: 0BSD
"""Redaction leak cases from the TOOL-57 dogfood review (items 11-22), false-positive guards, and
timing checks on adversarial input: every pass must stay linear."""

from __future__ import annotations

import ast
import json
import re
import sys
import time
from pathlib import Path

import pytest

from dot_bridge import errors
from dot_bridge.errors import BridgeError, redact_argv, redact_mapping, redact_text

# Fake values only. Each leak case names the exact substring that must not survive.
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
PEM_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
PEM_END = "-----END " + "PRIVATE KEY-----"
RSA_BEGIN = "-----BEGIN RSA " + "PRIVATE KEY-----"
RSA_END = "-----END RSA " + "PRIVATE KEY-----"
UNSIGNED_JWT = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0."
SHORT_PAYLOAD_JWT = "eyJhbGciOiJIUzI1NiJ9.e30.c2lnbmF0dXJlc2lnbmF0dXJl"
COMPACT_JWE = "eyJhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0..aXZpdml2aXZpdg.Y2lwaGVydGV4dA.dGFndGFn"

URL_PASSWORD = "example-password"
URL_USERINFO = f"user:{URL_PASSWORD}"
LEAKS = [
    # 11: the credential rule must not eat the PEM opening marker.
    ("pem_after_key", f"private_key={PEM_BEGIN}\n{PEM_BODY}\n{PEM_END}", PEM_BODY),
    ("pem_after_key_truncated", f"private_key={PEM_BEGIN}\n{PEM_BODY}", PEM_BODY),
    ("pem_json_escaped", f'{{"private_key": "{PEM_BEGIN}\\n{PEM_BODY}\\n{PEM_END}\\n"}}', PEM_BODY),
    # 13: multi-cookie headers, quoted multi-word passwords, non-Bearer schemes.
    ("cookie_second_pair", "Cookie: theme=dark; sid=opaqueSession123", "opaqueSession123"),
    ("set_cookie_after_cookie", "Cookie: session=abc; Set-Cookie: sid=xyzSECRET", "xyzSECRET"),
    ("quoted_multiword_password", '{"password":"first secondword"}', "secondword"),
    ("authorization_token_scheme", "Authorization: Token opaqueTok123", "opaqueTok123"),
    ("authorization_bot_scheme", "Authorization: Bot opaqueBot123", "opaqueBot123"),
    ("authorization_basic", "proxy-authorization: Basic Zm9vOmJhcg==", "Zm9vOmJhcg=="),
    ("authorization_digest", 'Authorization: Digest username="u", response="deadbeefresp"', "deadbeefresp"),
    ("secret_key_bearer_value", "token: Bearer opaqueBearer1", "opaqueBearer1"),
    # 14: Python reprs and backslash-escaped JSON.
    ("repr_refresh_token", str({"refresh_token": "opaqueCredential123", "user_id": "12345"}), "opaqueCredential123"),
    ("repr_user_id", str({"refresh_token": "opaqueCredential123", "user_id": "12345"}), "12345"),
    ("escaped_json_password", '{\\"password\\": \\"esc secretword\\"}', "secretword"),
    ("escaped_json_token", '{\\"access_token\\":\\"opaqueEscaped9\\"}', "opaqueEscaped9"),
    # 15: password-only URLs.
    ("url_password_only", "redis://:SuperSecret123@localhost:6379/0", "SuperSecret123"),
    ("url_password_with_at", "postgres://u:p@ssword9@db.example:5432/x", "ssword9"),
    # 16: short bearers, unsigned JWTs, empty-segment JWEs.
    ("short_bearer", "received Bearer abc123", "abc123"),
    ("unsigned_jwt", f"id {UNSIGNED_JWT} end", "eyJzdWIiOiJ4In0"),
    ("short_payload_jwt", f"jwt {SHORT_PAYLOAD_JWT}", "c2lnbmF0dXJlc2lnbmF0dXJl"),
    ("compact_jwe", f"jwe {COMPACT_JWE}", "Y2lwaGVydGV4dA"),
    # 18: secrets passed as CLI flags.
    ("flag_space_token", "tool --token opaqueFlag1 --verbose", "opaqueFlag1"),
    ("flag_equals_password", "tool --password=opaqueFlag2", "opaqueFlag2"),
    ("flag_api_key", "tool --api-key opaqueFlag3", "opaqueFlag3"),
    ("flag_quoted", 'tool --client-secret "two words9"', "words9"),
    # 20: a truncated or chunked key (exec previews are chunked).
    ("pem_head_chunk", f"out: {RSA_BEGIN}\n{PEM_BODY}\nMIIEpAIBAAKCAQEAtruncat", "MIIEpAIBAAKCAQEAtruncat"),
    ("pem_tail_chunk", f"{PEM_BODY}\nAAAABBBBCCCCDDDD\n{RSA_END} done", "AAAABBBBCCCCDDDD"),
    # 22: URL-encoded email addresses.
    ("urlencoded_email", "login_hint=alice%40example.com", "alice"),
    ("double_encoded_email", "next=alice%2540example.com", "alice"),
    # Regressions: these were already caught and must stay caught.
    ("api_key_header", "X-API-Key: opaqueHeader12", "opaqueHeader12"),
    ("aws_secret", "aws_secret_access_key=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMIK7MDENG"),
    ("camel_case_key", '{"clientSecret": "opaqueCamel1"}', "opaqueCamel1"),
    ("env_style_key", "DB_PASSWORD=opaqueEnv1", "opaqueEnv1"),
    ("url_userinfo", f"https://{URL_USERINFO}@example.com/repo.git", URL_PASSWORD),
    ("email", "contact dev.user@example.com now", "dev.user@example.com"),
]


@pytest.mark.parametrize(("name", "text", "leak"), LEAKS, ids=[c[0] for c in LEAKS])
def test_leak_cases_are_redacted(name, text, leak):
    out = redact_text(text)
    assert leak not in out, out
    assert "<redacted" in out
    # Redaction is idempotent: a second pass neither leaks nor changes anything.
    assert redact_text(out) == out


def test_bridge_error_message_and_details_are_redacted():
    err = BridgeError(
        str({"refresh_token": "opaqueCredential123"}),
        details={"headers": {"X-API-Key": "opaqueCredential456"}, "alice@example.com": ("Bearer abcdefghijklmnop",)},
    )
    blob = str(err) + json.dumps(err.details)
    for leak in ("opaqueCredential123", "opaqueCredential456", "alice@example.com", "abcdefghijklmnop"):
        assert leak not in blob


def test_mapping_redacts_keys_tuples_sets_and_hyphenated_headers():
    out = redact_mapping(
        {
            "X-API-Key": "opaqueCredential123",  # 12
            "alice@example.com": ("Bearer abcdefghijklmnop",),  # 17: keys and tuples
            "s": {"bob@example.com"},  # 17: sets
            "f": frozenset({"Bearer zyxwvutsrq123"}),
            "argv": ["tool", "--password", "hunter2", "-v"],  # 18 in structured data
            "headers": [("Authorization", "Bearer x"), ("Accept", "application/json")],
            "total_tokens": 123,  # 21
            "token": None,
        }
    )
    assert out["X-API-Key"] == "<redacted>"
    assert "alice@example.com" not in json.dumps(list(out)) and out["<redacted-email>"] == ("Bearer <redacted>",)
    assert out["s"] == {"<redacted-email>"} and isinstance(out["f"], frozenset)
    assert out["argv"] == ["tool", "--password", "<redacted>", "-v"]
    assert out["headers"] == [("Authorization", "<redacted>"), ("Accept", "application/json")]
    assert out["total_tokens"] == 123 and out["token"] is None


def test_mapping_survives_deep_and_cyclic_structures():
    cyclic: list = []
    cyclic.append(cyclic)
    assert "<redacted-depth>" in json.dumps(redact_mapping(cyclic), default=str)


def test_redact_argv_replaces_flag_values_only():
    argv = ["codex", "--token", "opaque1", "--password=opaque2", "--model", "gpt", "-p", "8080", "--api-key"]
    assert redact_argv(argv) == [
        "codex",
        "--token",
        "<redacted>",
        "--password=<redacted>",
        "--model",
        "gpt",
        "-p",
        "8080",
        "--api-key",
    ]
    assert redact_argv(None) == []


@pytest.mark.parametrize(
    "text",
    [
        "max_tokens=5 input_tokens: 100 output_tokens=7 total_tokens=12",  # 21
        '{"usage": {"input_tokens": 10, "cached_tokens": 2, "reasoning_tokens": 3}}',
        "token_type=bearer, expires_in=3600",
        '{"next_page_token": "abc", "thread_id": "t-1"}',
        "a Bearer token is required in the Authorization header",
        "user-agent header and org-wide policy",
        "disk-space sk-short secret_name=deploy",
        "see https://chatgpt.com/backend-api/wham/usage?limit=5",
        "ssh://host:22/path and https://example.com:8443/x",
        "x == y and a=b",
        "KeyError: 'token'",
    ],
)
def test_ordinary_text_stays_readable(text):
    assert redact_text(text) == text


def test_mapping_keeps_usage_counters_visible():
    usage = {"total_tokens": 10, "input_tokens": 4, "max_tokens": 5, "token_count": 2, "tokenizer": "o200k"}
    assert redact_mapping(usage) == usage


ADVERSARIAL = [
    " " * 100_000,
    "user" + " " * 100_000 + "x",  # 19: identity rule
    "account id" + " \t" * 50_000,
    PEM_BEGIN * 8_000,  # 19: repeated BEGIN markers
    PEM_END * 8_000,
    (PEM_BEGIN + "x" * 10) * 5_000 + PEM_END,
    "eyJ-" * 25_000,
    "eyJa." * 20_000,
    "a." * 50_000,
    "a-" * 50_000,
    "sk-" * 30_000,
    "password=" * 10_000,
    '"password": "' * 8_000,
    "Cookie: a=b;" * 8_000,
    "Bearer " * 15_000,
    "x://" * 25_000,
    "a@" * 50_000,
    "%40a" * 25_000,
    "--token " * 12_000,
    "\\" * 100_000,
    "'" * 100_000,
    "e" * 100_000,
    "https://a:" + "b" * 100_000,
    "://" * 33_000,
    "://%" + "a\n" * 50_000,
    "://%\n" * 20_000,
    "ssh://a@" * 12_000,
    "k=" + "v" * 100_000,
]


@pytest.mark.parametrize("text", ADVERSARIAL, ids=[f"adv{i}" for i in range(len(ADVERSARIAL))])
def test_adversarial_input_is_linear(text):
    large = text * 4

    def calls(value):
        # Count calls made by the real redactor, including native pattern methods.
        # cProfile counts the calls of every thread, and threads of earlier tests can still run. This counts only ours.
        count = 0

        def seen(frame, event, arg):
            nonlocal count
            count += event in ("call", "c_call")

        before = sys.getprofile()
        sys.setprofile(seen)
        try:
            redact_text(value)
        finally:
            sys.setprofile(before)
        return count

    small_calls, large_calls = calls(text), calls(large)
    assert large_calls <= 5 * small_calls, (small_calls, large_calls)

    # A single native regex call can do quadratic work without making more
    # Python calls. Compare its cost as part of the full, unprofiled operation.
    # A single pair can include unrelated CPU work (e.g. a collection).
    def cost(value):
        start = time.thread_time()
        redact_text(value)
        return time.thread_time() - start

    samples = []
    for _ in range(3):
        small, big = cost(text), cost(large)
        samples.append((small, big))
        # Windows counts CPU time in ticks of 1/64 s. Quadratic work on these texts takes seconds.
        if big < 10 * max(small, 1 / 64):
            return
    pytest.fail(f"Four times the input repeatedly cost at least ten times the CPU: {samples}")


@pytest.mark.parametrize("fold", ["\r", "\n", "\r\n", "\t"])
def test_wrapped_url_login_is_fully_masked(fold):
    scheme = "https://"
    destination = "[::1]/data"
    for login in ("part%25:" + fold + "continued", "part:" + fold + "continued", "part%25" + fold + "a" + fold + "b@c"):
        assert redact_text(scheme + login + "@" + destination) == scheme + "<redacted>@" + destination


@pytest.mark.parametrize(
    "text",
    [tail + "root@build-1:" for tail in ("https://host:8080\n", "https://[::1]:80\r\n", "open 'https://host',\n")],
)
def test_the_line_after_a_whole_address_is_another_text(text):
    assert redact_text(text) == text


def test_a_login_on_one_line_keeps_the_host_before_the_next():
    text = "https://" + "part:more" + "@host-1\nroot@host-2:"
    assert redact_text(text) == "https://<redacted>@host-1\nroot@host-2:"


def test_encoded_ssh_login_is_masked():
    assert redact_text("ssh://" + "id%3Avalue" + "@[::1]/data") == "ssh://<redacted>@[::1]/data"


@pytest.mark.parametrize("scheme", ["x", "example+" + "x" * 25, "notssh", "git+ssh+x"])
def test_url_login_is_hidden_independent_of_scheme_length(scheme):
    assert redact_text(scheme + "://part%25:more@destination/path") == scheme + "://<redacted>@destination/path"
    assert redact_text(scheme + "://token@destination/path") == scheme + "://<redacted>@destination/path"


@pytest.mark.parametrize("token", ["token-example", "auth/example", "prefix+example", "value=example", "token.example"])
@pytest.mark.parametrize("gap", [" ", " " * 12])
def test_bearer_token_can_start_with_a_prose_word(token, gap):
    assert redact_text("failed with Bearer" + gap + token) == "failed with Bearer" + gap + "<redacted>"


@pytest.mark.parametrize("end", ["", ".", "...", ",", ":", ")", " or a file", ". Name one."])
@pytest.mark.parametrize("word", ["token", "tokens", "credentials", "header"])
def test_ordinary_words_after_bearer_stay_readable(word, end):
    text = f"The gateway cannot start without bearer {word}{end}"
    assert redact_text(text) == text


def test_sentences_of_the_program_about_a_bearer_stay_readable():
    source = Path(errors.__file__).parent
    found = 0
    for path in source.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for line in node.value.splitlines():
                    for match in re.finditer(r"\bbearer[ \t]+\S+", line):
                        found += 1
                        assert redact_text(match[0]) == match[0], f"{path.name}:{node.lineno}"
    assert found > 20


@pytest.mark.parametrize("gap", [" ", "\t", " " * 12])
def test_header_masks_prose_word_credentials_even_with_wide_spacing(gap):
    assert redact_text("aUtHoRiZaTiOn: bEaReR" + gap + "only") == "aUtHoRiZaTiOn: bEaReR" + gap + "<redacted>"


@pytest.mark.parametrize(
    "form",
    [
        '{"Authorization":"bEaReR\\tDUMMY_123"}',
        "https://example.invalid/?authorization=Bearer%20DUMMY_123",
        "curl -H 'aUtHoRiZaTiOn: Bearer DUMMY_123'",
        "--oauth2-bearer=DUMMY_123",
    ],
)
def test_synthetic_bearer_on_diagnostic_surfaces(form):
    assert "DUMMY_123" not in redact_text(form)


def test_bearer_bond_sentence_stays_readable():
    sentence = "The holder presented a bearer bond."
    assert redact_text(sentence) == sentence
