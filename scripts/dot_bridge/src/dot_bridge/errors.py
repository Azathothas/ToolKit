"""Typed error hierarchy and secret redaction for dot_bridge.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import functools
import re
from typing import Any

# Redaction runs on every message, log line and MCP result, often on large untrusted text. Each pass is
# linear: every regex either starts only at the beginning of a run of its own body characters (a
# lookbehind excludes that class, so two attempts never rescan the same run) or has bounded quantifiers,
# and the key/value and PEM passes are procedural scans that never revisit a span they redacted.

_REDACTED = "<redacted>"
_REDACTED_ID = "<redacted-id>"
_REDACTED_PEM = "<redacted-private-key>"
_MAX_DEPTH = 64

_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
# Query parameters that carry credentials in URLs (signed URLs, OAuth callbacks, API keys).
_URL_SECRET_PARAMS = (
    r"access_token|refresh_token|id_token|token|api_?key|api-key|apikey|key|auth|code|sig|signature|password|"
    r"passwd|pwd|secret|client_secret|session_token|private_token|jwt|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|x-goog-signature|x-goog-credential"
)

# --- key classification (shared by text key/value pairs, CLI flags and mapping keys) ---

# A key is sensitive by its last word ("refresh_token", "X-API-Key", "clientSecret"), never by a
# substring, so usage counters such as total_tokens or max_tokens stay readable.
_SECRET_WORDS = frozenset(
    {
        "token",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "passphrase",
        "apikey",
        "credential",
        "credentials",
        "jwt",
        "bearer",
        "privatekey",
        "accesskey",
        "secretkey",
        "sessionkey",
    }
)
_SECRET_SUFFIXES = ("token", "password", "passwd", "secret", "apikey")
# "<word>_key" is a secret for these qualifiers ("api_key", "private_key", "aws_secret_access_key").
_KEY_QUALIFIERS = frozenset(
    {
        "api",
        "private",
        "access",
        "secret",
        "auth",
        "signing",
        "encryption",
        "master",
        "account",
        "session",
        "client",
        "ssh",
        "storage",
        "shared",
        "subscription",
        "license",
    }
)
# "<word>_token" that is a cursor or a counter, not a credential.
_TOKEN_NOT_SECRET_AFTER = frozenset(
    {
        "page",
        "next",
        "prev",
        "previous",
        "continuation",
        "pagination",
        "cursor",
        "sync",
        "max",
        "total",
        "input",
        "output",
        "cached",
        "reasoning",
        "prompt",
        "completion",
    }
)
# "<owner>_id" keys whose VALUES identify an account, user, organisation or session. Ordinary ids
# (thread, turn, request, room) stay readable: they are what an operator needs to diagnose a turn.
_IDENTITY_OWNERS = frozenset({"account", "acct", "user", "org", "organization", "organisation", "workspace", "session"})
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")


@functools.lru_cache(maxsize=4096)
def _key_kind(name: str) -> str | None:
    """secret, identity, cookie, authorization, or None for an ordinary key."""
    if name.lower() in ("authorization", "proxy-authorization"):
        return "authorization"
    words = [w for w in _WORD_SPLIT_RE.split(_CAMEL_RE.sub("_", name[:128]).lower()) if w]
    if not words:
        return None
    last, prev = words[-1], (words[-2] if len(words) > 1 else "")
    if last == "id" and prev in _IDENTITY_OWNERS:
        return "identity"
    if last in ("cookie", "cookies"):
        return "cookie"
    if last == "authorization":
        return "authorization"
    if last == "token" and prev in _TOKEN_NOT_SECRET_AFTER:
        return None
    if last in _SECRET_WORDS or last.endswith(_SECRET_SUFFIXES):
        return "secret"
    if last == "key" and prev in _KEY_QUALIFIERS:
        return "secret"
    return None


# --- PEM private keys (procedural: a truncated or chunked key is still caught) ---

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_BODY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\r\n\\")


def _redact_pem(text: str) -> str:
    """BEGIN..END becomes one marker; a BEGIN with no END is redacted to the end of the text; an END
    with no BEGIN (the tail chunk of a preview) takes the base64 run before it."""
    if "PRIVATE KEY" not in text:
        return text
    out: list[str] = []
    pos = 0
    nxt_begin = _PEM_BEGIN_RE.search(text)
    nxt_end = _PEM_END_RE.search(text)
    while nxt_begin is not None or nxt_end is not None:
        if nxt_end is not None and (nxt_begin is None or nxt_end.start() < nxt_begin.start()):
            start = nxt_end.start()
            while start > pos and text[start - 1] in _PEM_BODY_CHARS:
                start -= 1
            out.append(text[pos:start])
            out.append(_REDACTED_PEM)
            pos = nxt_end.end()
        else:
            assert nxt_begin is not None
            out.append(text[pos : nxt_begin.start()])
            out.append(_REDACTED_PEM)
            end = _PEM_END_RE.search(text, nxt_begin.end())
            if end is None:
                return "".join(out)
            pos = end.end()
        if nxt_begin is not None and nxt_begin.start() < pos:
            nxt_begin = _PEM_BEGIN_RE.search(text, pos)
        if nxt_end is not None and nxt_end.start() < pos:
            nxt_end = _PEM_END_RE.search(text, pos)
    out.append(text[pos:])
    return "".join(out)


# --- key/value pairs and CLI flags (procedural value scan) ---

# A key (JSON, Python repr, escaped JSON, header, k=v) or a CLI flag, then its separator. The
# lookbehind keeps attempts to the start of a run, so a long run is scanned once.
_PAIR_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    r"(?P<flag>--?[A-Za-z][A-Za-z0-9_-]{0,63})(?P<fsep>=|[ \t]{1,8})"
    r"|(?P<key>[A-Za-z_][A-Za-z0-9_.-]{0,63})(?P<ksep>\\{0,3}[\"']?[ \t]{0,8}[:=](?!=)(?!//)[ \t]*)"
    r")"
)
_DQ_BODY_RE = re.compile(r'(?:[^"\\\n]|\\.)*')
_SQ_BODY_RE = re.compile(r"(?:[^'\\\n]|\\.)*")
_EQ_BODY_RE = re.compile(r'[^"\n]*')
_TOKEN_RE = re.compile(r"[^\s\"'&<>\\]+")
_COOKIE_RE = re.compile(r"[^\s;,\"'\\]+(?:;[ \t]{0,8}[^\s;,\"'\\=]+=[^\s;,\"'\\]*)*")
_SPACES_RE = re.compile(r"[ \t]+")
_LINE_RE = re.compile(r"[^\r\n]*")
_TOKEN_TRAIL = ",;.)]}"
_AUTH_SCHEMES = frozenset(
    {
        "basic",
        "bearer",
        "digest",
        "token",
        "bot",
        "negotiate",
        "ntlm",
        "kerberos",
        "apikey",
        "api-key",
        "key",
        "ssws",
        "oauth",
        "mac",
        "hoba",
        "mutual",
        "dpop",
        "pop",
        "aws4-hmac-sha256",
        "googlelogin",
        "hawk",
        "signature",
        "sharedkey",
        "splunk",
    }
)
# Schemes whose credential is a parameter list (`Digest username="..", response=".."`): to end of line.
_PARAM_SCHEMES = frozenset({"digest", "oauth", "aws4-hmac-sha256", "hawk", "signature", "mac"})
_EMPTY_VALUES = frozenset({"null", "none", "true", "false", "undefined"})


def _token_span(text: str, i: int) -> tuple[int, int] | None:
    m = _TOKEN_RE.match(text, i)
    if not m:
        return None
    end = m.end()
    while end > i and text[end - 1] in _TOKEN_TRAIL:
        end -= 1
    if end <= i or text[i:end].lower() in _EMPTY_VALUES:
        return None
    return i, end


def _value_span(text: str, i: int, kind: str) -> tuple[int, int] | None:
    """The span of the value that starts at `i` (quotes stay outside it), or None when there is none."""
    n = len(text)
    if i >= n or text.startswith("<redacted", i):
        return None
    c = text[i]
    if c == "\\":
        j = i
        while j < n and j - i < 4 and text[j] == "\\":
            j += 1
        if j >= n or text[j] != '"':
            return None
        start = j + 1
        end = _EQ_BODY_RE.match(text, start).end()  # type: ignore[union-attr]
        while end > start and text[end - 1] == "\\":
            end -= 1  # the backslashes of the closing \" stay
        return (start, end) if end > start and not text.startswith("<redacted", start) else None
    if c in "\"'":
        body = (_DQ_BODY_RE if c == '"' else _SQ_BODY_RE).match(text, i + 1)
        end = body.end() if body else i + 1
        return (i + 1, end) if end > i + 1 and not text.startswith("<redacted", i + 1) else None
    if c in "{[(<":
        return None  # a nested object: its own keys are classified one by one
    if kind == "cookie":
        m = _COOKIE_RE.match(text, i)
        return (i, m.end()) if m else None
    first = _token_span(text, i)
    if first is None or kind == "identity":
        return first
    scheme = text[first[0] : first[1]].lower()
    header = kind == "authorization"
    if (header and scheme in _AUTH_SCHEMES) or (kind == "secret" and scheme in ("bearer", "basic")):
        # `Authorization: Token X`, `Bot X`, `Basic X`: the scheme stays readable, the credential goes.
        gap = _SPACES_RE.match(text, first[1])
        if gap is None or text.startswith("<redacted", gap.end()):
            return None if header else first
        if header and scheme in _PARAM_SCHEMES:
            end = _LINE_RE.match(text, gap.end()).end()  # type: ignore[union-attr]
            return (gap.end(), end) if end > gap.end() else None
        if scheme == "bearer" and (token := _HEADER_BEARER.match(text, gap.end())):
            return (token.start() if header else first[0], token.end())
        cred = _token_span(text, gap.end())
        if cred is None:
            return None if header else first
        return (cred[0] if header else first[0], cred[1])
    return first


def _redact_pairs(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _PAIR_RE.finditer(text):
        if m.start() < pos:
            continue  # inside a value already redacted
        flag = m.group("flag")
        if flag is not None:
            kind = _key_kind(flag.lstrip("-"))
            if kind is None or (m.group("fsep") != "=" and text.startswith("-", m.end())):
                continue
        else:
            kind = _key_kind(m.group("key"))
            if kind is None:
                continue
        span = _value_span(text, m.end(), kind)
        if span is None:
            continue
        out.append(text[pos : span[0]])
        out.append(_REDACTED_ID if kind == "identity" else _REDACTED)
        pos = span[1]
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


# --- token-shaped secrets ---

# Words that follow "Bearer" in prose, so "a Bearer token is required" stays readable.
_BEARER_PROSE = (
    r"token|tokens|auth|authentication|authorization|scheme|header|headers|credential|credentials|realm|error|"
    r"is|was|the|a|an|and|or|of|for|to|in|value|string|prefix|"
    r"also|before|bond|bonds|by|can|cannot|from|into|matching|on|only|per|privately|that|through|with"
)
_BEARER_CHAR = r"[A-Za-z0-9._~+/=-]"
_HEADER_BEARER = re.compile(_BEARER_CHAR + "+")
# A login can be a token alone or a user/password pair of any length. Stop at the end of the authority, so that an @
# in the path or query leaves the host intact. URL parsers drop a tab or a line end inside an address, so a login can
# go on after one (the second half). Where a whole host stands before it, the next line is another text.
_URL_LOGIN = re.compile(
    r"://(?:([^/\s?#<>]+)@"
    r"|(?!(?:[\w.-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?[\"'),;]*[\t\r\n])"
    r"[^/\s?#<>@]*(?:[\t\r\n]+[^/\s?#<>@]+)*[\t\r\n]+[^/\s?#<>]+@)"
)
_SSH_SCHEME = re.compile(r"(?i)(?<![a-z0-9+.-])(?:git\+)?ssh$")


def _mask_login(match: re.Match[str]) -> str:
    # An SSH user name alone is no secret, and a command to repeat needs it. An escape can hide a password in it.
    start = match.start()
    name = match[1] and re.fullmatch(r"[^:@%]+", match[1])
    if name and _SSH_SCHEME.search(match.string[max(0, start - 9) : start]):
        return match[0]
    return f"://{_REDACTED}@"


_URL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)([?&](?:" + _URL_SECRET_PARAMS + r")=)(?!<redacted)[^&\s#\"'<>]+"), r"\1<redacted>"),
)
_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer tokens of any length and JWT/JWS/JWE compact forms, including unsigned tokens and empty segments.
    # A prose word after "Bearer" stays readable, also with the full stop of its sentence. A credential that only
    # begins with such a word is hidden whole.
    (
        re.compile(
            rf"(?i)\b(Bearer[ \t]+)(?!<redacted)(?!(?:{_BEARER_PROSE})\.*(?!{_BEARER_CHAR}))"
            rf"(?=[._~+/=-]*[A-Za-z0-9]){_BEARER_CHAR}+"
        ),
        r"\1<redacted>",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*"
            r"(?:\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*)?"
        ),
        "<redacted-jwt>",
    ),
    # OpenAI API keys (sk-proj-..., sk-..., length-floored to avoid mangling prose) & internal tokens.
    (re.compile(r"(?<![A-Za-z0-9_-])sk-proj-[A-Za-z0-9_-]{20,}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{40,}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9._-])(?:sk|rt|d2a|db)_[A-Za-z0-9._-]{8,}"), "<redacted-token>"),
    # GitHub personal access tokens & fine-grained PATs.
    (re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"), "<redacted-token>"),
    # Tailscale auth keys, OAuth client secrets and API keys (tskey-auth-, tskey-client-, tskey-api-, ...).
    (re.compile(r"(?<![A-Za-z0-9_-])tskey-[A-Za-z0-9]+-[A-Za-z0-9_-]{8,}"), "<redacted-tskey>"),
    # AWS access key ids (long-term AKIA, temporary ASIA).
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "<redacted-aws-key>"),
    # Slack bot/user/app/refresh tokens and app-level tokens.
    (re.compile(r"(?<![A-Za-z0-9_-])xox[abposre]-[A-Za-z0-9-]{10,}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_-])xapp-[0-9]-[A-Za-z0-9-]{10,}"), "<redacted-token>"),
    # Google API keys, GitLab, npm and Hugging Face tokens.
    (re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_-])glpat-[A-Za-z0-9_-]{20,}"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{36}\b"), "<redacted-token>"),
    (re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{30,}"), "<redacted-token>"),
    # OpenAI account-scoped identifiers: user-, org-, sess- (length floors keep prose like `user-agent`).
    (re.compile(r"\b(?:user|org|sess)-[A-Za-z0-9]{16,}\b"), _REDACTED_ID),
    # A bare UUID right after an identity word ("account 7f3c...", "user id: 7f3c...", "org=(7f3c...)").
    # One bounded separator class: no run of whitespace can be split two ways.
    (
        re.compile(
            r"(?i)(\b(?:chatgpt[_ -]?)?(?:account|acct|user|org|organi[sz]ation|workspace)"
            r"(?:[_ -]?id)?[\s:=#'\"(\[]{0,16})" + _UUID + r"\b"
        ),
        r"\1<redacted-id>",
    ),
    # Cloud environment ids quoted in server errors ("Environment `ccarenv_...` failed to start").
    (re.compile(r"(?<![A-Za-z0-9_-])ccarenv_[A-Za-z0-9_-]{8,}"), "<redacted-env>"),
    # Email addresses, also URL-encoded (`login_hint=alice%40example.com`).
    (
        re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}(?:@|%40|%2540)[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}\b"),
        "<redacted-email>",
    ),
)


def redact_text(value: str) -> str:
    """Scrub private keys, credentials in URLs, key/value and flag credentials, bearer tokens, JWTs,
    provider tokens, account identifiers and email addresses from text."""
    text = value if isinstance(value, str) else str(value)
    text = _redact_pem(text)
    text = _URL_LOGIN.sub(_mask_login, text)
    for pattern, replacement in _URL_PATTERNS:
        text = pattern.sub(replacement, text)
    text = _redact_pairs(text)
    for pattern, replacement in _TOKEN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


_FLAG_RE = re.compile(r"--?[A-Za-z][A-Za-z0-9_-]{0,63}")


def _redact_sequence(items: Any, depth: int) -> list[Any]:
    """Elements in order. A string after a credential flag (`--token`, `--password`) is redacted, and so
    is the value of a (key, value) pair whose key names a credential (`("Authorization", "Bearer x")`)."""
    seq = list(items)
    out: list[Any] = []
    redact_next = False
    for idx, item in enumerate(seq):
        if redact_next and isinstance(item, str):
            out.append(_REDACTED)
            redact_next = False
            continue
        redact_next = False
        if isinstance(item, str):
            if _FLAG_RE.fullmatch(item):
                redact_next = _key_kind(item.lstrip("-")) is not None
            elif idx == 0 and len(seq) == 2:
                redact_next = _key_kind(item) is not None
        out.append(_redact(item, depth + 1))
    return out


def redact_argv(argv: Any) -> list[str]:
    """An argv list for logs: each element redacted, and the value after a credential flag replaced."""
    return [str(a) for a in _redact_sequence([str(a) for a in argv or []], 0)]


def _redact(data: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "<redacted-depth>"
    if isinstance(data, str):
        return redact_text(data)
    if isinstance(data, dict):
        out: dict[Any, Any] = {}
        for k, v in data.items():
            key = redact_text(k) if isinstance(k, str) else k
            if isinstance(k, str) and _key_kind(k) is not None and v is not None:
                out[key] = _REDACTED
            else:
                out[key] = _redact(v, depth + 1)
        return out
    if isinstance(data, list):
        return _redact_sequence(data, depth)
    if isinstance(data, tuple):
        return tuple(_redact_sequence(data, depth))
    if isinstance(data, (set, frozenset)):
        return type(data)(_redact(item, depth + 1) for item in data)
    return data


def redact_mapping(data: Any) -> Any:
    """Recursively redact structured data: values under credential or identity keys, the keys
    themselves, strings in lists, tuples and sets, and argv-style flag values."""
    return _redact(data, 0)


class BridgeError(Exception):
    """Base typed error reported back to callers and MCP clients."""

    code: str = "bridge_error"
    # Fixed name of the check that refused, for logs. Never text of a request or a reply.
    reason: str | None = None

    @property
    def recovery(self) -> str:
        from .agent_spec import ERROR_CODES
        from .registry import failure_for

        return ERROR_CODES.get(self.code) or failure_for(self.code).recovery

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        safe_message = redact_text(str(message))
        super().__init__(safe_message)
        if code is not None:
            self.code = code
        self.details: dict[str, Any] = redact_mapping(details) if details else {}


class ObservationConflict(BridgeError):
    """A changed local snapshot requires resampling the read."""


class ValidationError(BridgeError):
    code = "validation_error"


class CommandTooLong(ValidationError):
    """Linux cannot start this command, now or later. The bridge says so and sends nothing."""

    code = "command_too_long"


class CodexCreditsDisabledError(ValidationError):
    """A route that spends Codex credits was asked for without the explicit opt-in (see credits.py)."""

    code = "codex_credits_disabled"


class ProfileIsolationError(BridgeError):
    code = "profile_isolation_error"


class AuthError(BridgeError):
    code = "auth_error"


# For a client that can be another person: the state and whom to ask, never a path or a command of this PC.
GATEWAY_SIGN_IN = "The sign-in of this gateway was revoked. Ask the person who runs it to sign in again."
GATEWAY_SIGN_IN_FAILED = "This gateway cannot use its sign-in. Ask the person who runs it to check the sign-in."
MEMBER_SIGN_IN = (
    "Pool member {position} has lost its sign-in. Ask the gateway operator to run "
    "`dot_bridge --profile PROFILE doctor --local-only`, replacing PROFILE with member {position} "
    "in the configured pool order. Follow its command to sign in again, then resend this request."
)
GATEWAY_SIGN_IN_TEXT = {
    "reauth_required": GATEWAY_SIGN_IN,
    **dict.fromkeys(("auth_error", "refresh_failed", "refresh_unavailable"), GATEWAY_SIGN_IN_FAILED),
}


class SignInRevoked(AuthError):
    """The service named the key as revoked or refused (auth.TERMINAL_OAUTH_ERROR_CODES). Only a new sign-in helps.

    An expired key, a wrong clock, a proxy, a 403 and a lost connection never raise it."""

    code = "reauth_required"

    def __init__(self, codex_home: Any, service_code: str) -> None:
        from .model_cli import login_command
        from .slot_holders import profile_name

        name = profile_name(codex_home.resolve())
        who = "this profile" if name == "current" else name
        super().__init__(f"The sign-in of {who} was revoked. Sign in again: {login_command(codex_home)}")
        self.reason = service_code


class SignInMissing(BridgeError):
    """This profile has no usable sign-in on disk. Found before anything is sent."""

    code = AuthError.code
    next_command: str | None = None


def require_sign_in(client: Any, home: Any, *, local: bool = True) -> None:
    """Read the sign-in from disk and refuse at once if there is none. `local`: the caller works on this computer.

    A sign-in of another account keeps its own error: a new sign-in would not help there."""
    from .auth import AuthManager, _AccountChanged

    auth = getattr(client, "auth", None)
    if not isinstance(auth, AuthManager):
        return
    try:
        auth.read(refresh_if_expired=False)
    except _AccountChanged:
        raise
    except AuthError as exc:
        if not local:
            raise SignInMissing(GATEWAY_SIGN_IN_FAILED, details={"suggested_action": GATEWAY_SIGN_IN_FAILED}) from exc
        from .post_install import sign_in_step

        unread = isinstance(exc.__cause__, (OSError, ValueError))
        text = "Cannot read the sign-in of this profile. " if unread else "Nobody is signed in to this profile. "
        step = sign_in_step(home)
        action = f"Run `{step.command}`."
        missing = SignInMissing(text + action, details={"suggested_action": action, "next_argv": step.argv})
        missing.next_command = step.command
        raise missing from exc


class BackendError(BridgeError):
    code = "backend_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.status_code = status_code
        self.retry_after = retry_after


class UpstreamForbidden(BackendError):
    """403 with a fixed, safe diagnosis independent of the upstream response text."""

    def __init__(self, code: str) -> None:
        super().__init__(FORBIDDEN_MESSAGES[code], status_code=403)
        self.code = code


FORBIDDEN_MESSAGES = {
    "edge_blocked": "Edge or WAF block. Check network egress, VPN and client version, then retry.",
    "forbidden": "Upstream denied access. Check account permissions and workspace or Dot sharing.",
    "account_restricted": "Account or plan restricted. Check subscription, region and workspace eligibility.",
}


class AsbRpcError(BridgeError):
    code = "asb_rpc_error"

    def __init__(
        self,
        message: str,
        *,
        method: str | None = None,
        rpc_code: str | int | None = None,
        status_code: int | None = None,
        codex_error_info: str | None = None,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.method = method
        self.rpc_code = rpc_code
        self.status_code = status_code
        self.codex_error_info = codex_error_info
        self.retry_after = retry_after


class PolicyRefusal(AsbRpcError):
    """A final decision supplied by the service for this request."""

    code = "cyber_policy"
    retryable = False
    message = "The service declined this request under its rules. You can ask for help with a different task."

    def __init__(self, reason="", *, replayed=False, **rpc):
        self.replayed = replayed
        self.service_reason = reason
        message = self.message + (" Service reason: " + reason if reason else "")
        super().__init__(message, details={"outcome": "refused", "retry_safe": False, "retryable": False}, **rpc)


class ModelUnavailableError(AsbRpcError):
    """The service refused the model of a turn.

    `asked` is the model that the turn asked for, `named` the one in the text of the service. A turn can
    end for the model of an earlier turn on its thread, and that tells nothing about the model asked for.
    """

    code = "model_unavailable"
    retryable = False
    asked: str | None = None
    named: str | None = None
    # False for an error without a turn ID that the list of turns never confirmed.
    proven = True

    @property
    def foreign(self) -> bool:
        return bool(self.asked and self.named and self.named != self.asked)

    @property
    def reason(self) -> str:
        """Typed facts and model names only, so that a log can keep it."""
        model = self.named or self.asked
        text = f"modelNotFound: the service refused {model}" if model else "modelNotFound"
        return text + (f", the turn asked for {self.asked}" if self.foreign else "")


class ThreadNotFoundError(AsbRpcError):
    code = "thread_not_found"


class RpcUnavailableError(AsbRpcError):
    """The server does not serve this RPC method (HTTP 404 with no thread wording, gRPC UNIMPLEMENTED,
    or "unsupported app-server method"). `method` names it. Distinct from a missing thread."""

    code = "rpc_unavailable"


class UsageLimitExceededError(AsbRpcError):
    code = "usage_limit_exceeded"


class WorkspaceCreditsExhaustedError(UsageLimitExceededError):
    code = "out_of_workspace_credits"
    message = "The workspace is out of credits (Codex credits shared by members)."


class CloudEnvBusyError(AsbRpcError):
    """The requested fork or draft slot lacks capacity. Check `retry_after` before retrying."""

    code = "cloud_env_busy"


class CloudEnvExpiredError(AsbRpcError):
    """The managed container's lease expired (its worker was archived). It cannot be revived."""

    code = "cloud_env_expired"


class CloudEnvOfflineError(AsbRpcError):
    """The environment is not connected (an asleep Dot workspace, or one a fork cannot attach)."""

    code = "cloud_env_offline"


# Server wording, lowercased. One table so a reworded message is a one-line change.
CLOUD_ENV_ERROR_NEEDLES: tuple[tuple[str, type[AsbRpcError]], ...] = (
    ("caas_session_limit_reached", CloudEnvBusyError),
    ("session limit reached", CloudEnvBusyError),
    ("lease has expired", CloudEnvExpiredError),
    ("lease expired", CloudEnvExpiredError),
    ("environment_offline", CloudEnvOfflineError),
    ("environment is not connected", CloudEnvOfflineError),
)
# A busy container slot frees a few minutes after its worker is archived (measured 2026-12-14).
CLOUD_ENV_BUSY_RETRY_S = 120.0


def cloud_env_error_class(message: str) -> type[AsbRpcError] | None:
    low = message.lower()
    for needle, cls in CLOUD_ENV_ERROR_NEEDLES:
        if needle in low:
            return cls
    return None


class ToolNotAdvertisedError(BridgeError):
    """The worker called a (namespace, name) the client's request did not offer. Answered to the worker
    as a failed tool output; never forwarded to the client."""

    code = "tool_not_advertised"


class RegistryUnavailableError(BridgeError):
    """The worker registry could not be written (lock timeout, I/O error, unreadable file)."""

    code = "registry_unavailable"


class DelegationError(BridgeError):
    code = "delegation_error"


# --- upstream status classification (GitHub issue 56) ---

# Dot selection is validated locally. Later failures concern the resource or route, not that selection.
ID_ARGUMENTS = (
    "thread_id",
    "environment_id",
    "topic_id",
    "message_id",
    "automation_id",
    "project_id",
    "delegation_id",
    "room_id",
    "file_id",
    "job_id",
    "worker",
    "id",
)
# gRPC and Connect status names an AsbRpcError can carry instead of an HTTP status.
GRPC_NAMES = (
    "OK",
    "CANCELLED",
    "UNKNOWN",
    "INVALID_ARGUMENT",
    "DEADLINE_EXCEEDED",
    "NOT_FOUND",
    "ALREADY_EXISTS",
    "PERMISSION_DENIED",
    "RESOURCE_EXHAUSTED",
    "FAILED_PRECONDITION",
    "ABORTED",
    "OUT_OF_RANGE",
    "UNIMPLEMENTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DATA_LOSS",
    "UNAUTHENTICATED",
)
_RPC_STATUS = {
    "INVALID_ARGUMENT": 400,
    "DEADLINE_EXCEEDED": 504,
    "NOT_FOUND": 404,
    "ALREADY_EXISTS": 409,
    "PERMISSION_DENIED": 403,
    "RESOURCE_EXHAUSTED": 429,
    "FAILED_PRECONDITION": 409,
    "ABORTED": 409,
    "OUT_OF_RANGE": 400,
    "UNIMPLEMENTED": 501,
    "INTERNAL": 500,
    "UNAVAILABLE": 503,
    "DATA_LOSS": 500,
    "UNAUTHENTICATED": 401,
}
_RPC_STATUS.update({str(n): _RPC_STATUS[name] for n, name in enumerate(GRPC_NAMES) if name in _RPC_STATUS})

_CLIENT_GUIDANCE = {
    401: "The backend rejected the sign-in. Run `dot_bridge doctor`.",
    403: "The backend denied access. Check account permissions with `dot_bridge doctor`.",
    405: "The backend does not support this method. Check the route with `dot_bridge contract`.",
    410: "The backend removed this resource. Check the matching list tool for a current resource.",
    413: "The request exceeds the size limit. Send a smaller request.",
    414: "The request URL exceeds the length limit. Shorten the query in the next call.",
    415: "The backend does not support this format. Send the request in a supported format.",
}
UPSTREAM_GENERIC_CODES = frozenset({"backend_error", "asb_rpc_error"})
# Codes that many checks share. A log needs the check too.
UNSPECIFIC_CODES = frozenset(
    {"bridge_error", "busy", "conversation_conflict", "upstream_unavailable", "validation_error"}
)


class UpstreamClientError(BackendError):
    """A permanent client refusal with bridge-written guidance."""

    transport_status_code: int | None = None

    retryable = False

    def __init__(
        self, message: str, *, code: str, status_code: int | None, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message, status_code=status_code, details=details)
        self.code = code


class WorkspaceOfflineError(BridgeError):
    """The Dot's own workspace (target=dot-workspace) is offline: it must be woken before env_* can use it."""

    code = "workspace_offline"
    retryable = False


def upstream_status(exc: BaseException) -> int | None:
    """Use the RPC outcome inside a successful HTTP envelope. HTTP failures take precedence."""
    status = getattr(exc, "status_code", None)
    valid = type(status) is int and 100 <= status <= 599
    if valid and not 200 <= status < 300:
        return status
    if isinstance(exc, AsbRpcError):
        return _RPC_STATUS.get(str(exc.rpc_code).upper())
    return status if valid else None


def permanent_client_status(status: int | None) -> bool:
    """Shared default for client refusals, excluding timeouts and throttling."""
    return status is not None and 400 <= status < 500 and status not in (408, 429)


def refusal_reason(exc: BaseException) -> str:
    """Name the check that refused: its explicit reason, its specific code, or the function that raised."""
    if reason := getattr(exc, "reason", None):
        return str(reason)
    details = getattr(exc, "details", None) or {}
    if details.get("turn_failed"):
        service = str(details.get("service_code") or "")
        return service.lower() if re.fullmatch(r"[A-Za-z0-9_]{1,64}", service) else "turn_failed"
    for key, reason in (
        ("frontier", "history_incomplete"),
        ("outage", "service_unreachable"),
        ("reconcile_after", "submission_unresolved"),
        ("operator_action", "prior_turn_unverified"),
    ):
        if details.get(key):
            return reason
    code = getattr(exc, "code", None)
    if code and code not in UNSPECIFIC_CODES:
        return str(code)
    site, trace = None, exc.__traceback__
    while trace:
        module = str(trace.tb_frame.f_globals.get("__name__") or "")
        if module.startswith(__package__ + "."):
            site = f"{module.rsplit('.', 1)[-1]}.{trace.tb_frame.f_code.co_name}"
        trace = trace.tb_next
    return site or str(code or type(exc).__name__)


def upstream_retryable(exc: BaseException) -> bool:
    """Only 408, 429, 5xx and transport failures (no status) are worth repeating unchanged."""
    explicit = getattr(exc, "retryable", None)
    if isinstance(explicit, bool):
        return explicit
    status = upstream_status(exc)
    return status is None or (status >= 400 and not permanent_client_status(status))


def classify_upstream(exc: BridgeError, arguments: dict[str, Any] | None = None) -> BridgeError:
    """Classify generic permanent refusals once. Keep typed and transient failures intact."""
    if exc.code not in UPSTREAM_GENERIC_CODES or not isinstance(exc, (BackendError, AsbRpcError)):
        return exc
    status = upstream_status(exc)
    if not permanent_client_status(status):
        return exc
    given = [
        (key, value) for key in ID_ARGUMENTS if isinstance(value := (arguments or {}).get(key), str) and value.strip()
    ]
    named = " or ".join(f"{key}={value!r}" for key, value in given)
    details = {}
    code = "validation_error"
    if status == 404 and given:
        code = "unknown_id"
        message = f"Unknown {named}. Check the value with the matching list tool."
        details["arguments"] = [key for key, _ in given]
    elif status == 404:
        code = "not_found"
        message = "The backend has no such resource or route. Run `dot_bridge doctor`."
    elif status in (400, 422):
        message = "The backend rejected the arguments."
        detail = exc.details.get("server_detail")
        if isinstance(detail, str) and detail:
            details["server_detail"] = detail
            reason = re.sub(rf"^HTTP {status}\b[.: ]*", "", detail, flags=re.IGNORECASE).rstrip(".")
            if reason:
                message += f" {reason}."
        message += " Correct the arguments in the next call."
    elif status == 409:
        code = "conflict"
        subject = named or "the resource"
        message = f"The request conflicts with the current state of {subject}. Check the resource's status."
    else:
        code = {401: "auth_error", 403: "forbidden"}.get(status, code)
        message = _CLIENT_GUIDANCE.get(status, "The backend refused this request. Check the arguments with tools/list.")
    if exc.details.get("instructions") in ("not_delivered", "unconfirmed"):
        details["instructions"] = exc.details["instructions"]
    error = UpstreamClientError(message, code=code, status_code=status, details=details)
    error.transport_status_code = exc.status_code
    return error
