# SPDX-License-Identifier: 0BSD
"""The naming registry (terms.toml, schema dot-bridge-terms/2): load it, match its entries, validate it, and render
the registry-derived sections of the naming documents.

Read-only except write_docs(), which rewrites only the text between "<!-- generated:NAME -->" markers of the naming
documents in the folder it is given. No network, no profile state, no dot_bridge import.
"""

from __future__ import annotations

import functools
import hashlib
import re
import tomllib
import unicodedata
from pathlib import Path

SCHEMA = "dot-bridge-terms/2"

PROSE_SURFACES = {
    "cli_help",
    "mcp_text",
    "cg_profile_text",
    "prose",
    "skill",
    "design",
    "code_comment",
    "registry_doc",
    "evidence",
}
USER_TEXT = {"cli_help", "mcp_text", "cg_profile_text", "prose", "skill", "design"}

# Which surface each closed forms key lives on.
FORM_SURFACE = {
    "prose": "prose",
    "plural": "prose",
    "display_name": "prose",
    "format": "prose",
    "cli_family": "cli_name",
    "cli_flag": "cli_name",
    "cli_positional": "cli_name",
    "json_field": "json_field",
    "id_field": "json_field",
    "digest_field": "json_field",
    "mcp_tool_prefix": "mcp_tool",
    "mcp_field": "mcp_field",
    "error_prefix": "error_code",
    "env_var": "env_var",
    "state_path": "state_path",
    "path": "state_path",
    "suffix": "state_path",
    "config_key": "config_key",
    "cg_profile_key": "config_key",
    "cg_profile_command": "cli_name",
    "py_module": "py_identifier",
    "py_class": "py_identifier",
    "ps_identifier": "ps_identifier",
    "http_header": "http_header",
    "tool_set": "cli_name",
}
NON_TEXT_FORMS = {"value_of", "path_key"}

TERM_REQ = ["id", "canonical", "kind", "status", "definition", "owner", "needs_all", "relations", "forms"]
TERM_STATUS = {"defined", "planned", "proposed"}
ENUM_STATUS = {"defined", "planned", "proposed", "reserved", "refused"}

CODE_SPAN = re.compile(r"`[^`\n]*`")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
URL = re.compile(r"\bhttps?://[^\s)>\]]+")
LINK_TARGET = re.compile(r"\]\([^)\s]*\)")
# A path: a token with a slash or backslash that also looks like a path (starts with ~ . / $ % or a drive letter,
# has an extension, or has two separators). "and/or" and "Dot/Codex" are words, not paths.
PATH = re.compile(
    r"(?<![\w`])(?:"
    r"(?:[A-Za-z]:|[~.$%])[^\s`)\]]*[\\/][^\s`)\]]*"
    r"|/[A-Za-z0-9_.{}*-][^\s`)\]]*"
    r"|[\w.{}*$-]+(?:[\\/][\w.{}*$-]+){2,}[\\/]?"
    r"|[\w.{}*$-]+[\\/][\w{}*$-]+\.[A-Za-z0-9]{1,5}\b"
    r")"
)
SENTENCE_END = re.compile(r"(?<=[.!?:;])\s+(?=[A-Z`'\"(\[])|\n")


class RegistryError(Exception):
    """The registry cannot be read or parsed (exit 2)."""


# Tables and item fields this checker reads. Anything else in the registry is kept, reported as a warning by
# validate() and otherwise ignored, so new content tables and fields never crash the checker.
KNOWN_TABLES = {
    "meta",
    "roots",
    "owners",
    "kinds",
    "relation_types",
    "dependencies",
    "checker",
    "surface_groups",
    "surface",
    "rule",
    "shared_arg",
    "shared_texts",
    "settings",
    "upstream",
    "enums",
    "term",
    "phrases",
    "confusables",
    "retired",
    "rename_groups",
    "renames",
    "fallbacks",
    "aliases",
    "commands",
    "decisions",
    "coverage",
    "g03_site_decisions",
    "rename_target_checks",
    "inventory",
}
KNOWN_TERM_FIELDS = set(TERM_REQ) | {
    "id",
    "canonical",
    "kind",
    "status",
    "definition",
    "owner",
    "needs_all",
    "needs_any",
    "needs_free",
    "relations",
    "forms",
    "upstream",
    "scope",
    "limit_scope",
    "measured",
    "banned",
    "note",
}


def load(path: str | Path) -> dict:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegistryError(f"cannot read registry {path}: {exc}") from exc


def unknown_parts(reg: dict) -> list[str]:
    """Tables and term fields this checker does not know: kept and ignored, reported as warnings."""
    out = [f"registry table [{k}] is not read by this checker (kept, ignored)" for k in sorted(set(reg) - KNOWN_TABLES)]
    extra: dict = {}
    for t in reg.get("term", []) if isinstance(reg.get("term"), list) else []:
        for k in set(t) - KNOWN_TERM_FIELDS:
            extra.setdefault(k, t.get("id", "?"))
    for k, tid in sorted(extra.items()):
        out.append(f"term field {k!r} (first in {tid}) is not read by this checker (kept, ignored)")
    return out


# ------------------------------------------------------------------------------------------------------------------
# Text normalisation before matching (red team L4): NFKC, no zero-width characters, no-break spaces as spaces, and
# Latin look-alikes of Cyrillic and Greek letters inside words that also hold ASCII letters.
# ------------------------------------------------------------------------------------------------------------------

ZERO_WIDTH = {"\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"}
SPACES = {"\u00a0", "\u2007", "\u202f", "\u2009", "\u200a", "\u2002", "\u2003"}
HOMOGLYPHS = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u0501\u051b"
    "\u051d\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0425"
    "\u0406\u0408\u0405\u050c\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c"
    "\u039d\u039f\u03a1\u03a4\u03a5\u03a7\u03b1\u03bf\u03b9\u03bd",
    "aeopcyxijsdqwABEKMHOPCTXIJSGABEZHIKMNOPTYXaoiv",
)
MIXED_WORD = re.compile(r"[^\W\d_]+(?:[\u200b\u200c\u200d\u2060\ufeff\u00ad][^\W\d_]+)*")


def confusable_letter(ch: str) -> bool:
    return "\u0370" <= ch <= "\u03ff" or "\u0400" <= ch <= "\u052f"


def suspicious_words(text: str) -> list[tuple[int, int, str]]:
    """Words that mix ASCII letters with Cyrillic or Greek letters, or hide a zero-width character: (start, end,
    why). Plain non-ASCII words (caf\xe9, na\xefve, a Greek word on its own) are not reported."""
    out = []
    for m in MIXED_WORD.finditer(text):
        w = m.group(0)
        has_ascii = any("a" <= c.lower() <= "z" for c in w)
        if any(c in ZERO_WIDTH for c in w) and has_ascii:
            out.append((m.start(), m.end(), "zero-width character inside a word"))
        elif has_ascii and any(confusable_letter(c) for c in w):
            out.append((m.start(), m.end(), "Cyrillic or Greek letter inside an ASCII word"))
    return out


def normalize(text: str) -> tuple[str, list[int] | None]:
    """Text to match on, and a map from each original offset to its new offset (None when nothing changed)."""
    if text.isascii():
        return text, None
    mixed = set()
    for a, b, _why in suspicious_words(text):
        mixed.update(range(a, b))
    parts, offsets, pos = [], [], 0
    for i, ch in enumerate(text):
        offsets.append(pos)
        if ch in ZERO_WIDTH:
            continue
        if ch in SPACES:
            ch = " "
        elif not ch.isascii():
            ch = unicodedata.normalize("NFKC", ch)
            if i in mixed:
                ch = ch.translate(HOMOGLYPHS)
        parts.append(ch)
        pos += len(ch)
    offsets.append(pos)
    new = "".join(parts)
    return (new, offsets) if new != text else (text, None)


def digest(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def items(reg: dict, table: str) -> list:
    return reg.get(table, {}).get("items", [])


def rule_enforcement(rule: dict, tree: str) -> str:
    return "strict" if tree in rule.get("strict_trees", []) else rule["enforce"]


def tree_reads(reg: dict, tree: str) -> tuple:
    """Tree names whose source patterns a tree reads under its own root: itself, and for a merged tree
    ([checker].tree_reads) every line it merges."""
    return (tree, *reg.get("checker", {}).get("tree_reads", {}).get(tree, []))


def tree_lines(reg: dict, tree: str) -> tuple:
    """Tree names whose tree-scoped entries (`roots = [...]`) hold a tree: itself, and for a merged tree
    ([checker].tree_lines) the lines it continues."""
    return (tree, *reg.get("checker", {}).get("tree_lines", {}).get(tree, []))


def baseline_base(reg: dict, tree: str) -> str:
    """The ref whose merge base with HEAD holds the previous baseline of a tree ([checker].tree_baseline_base, else
    [checker].baseline_base)."""
    checker = reg.get("checker", {})
    return checker.get("tree_baseline_base", {}).get(tree) or checker.get("baseline_base", "main")


def expand(reg: dict, surfaces: list, seen: tuple = ()) -> set:
    groups = reg.get("surface_groups", {})
    out: set = set()
    for s in surfaces:
        if s.startswith("@"):
            g = s[1:]
            if g in seen or g not in groups:
                continue
            out |= expand(reg, groups[g], seen + (g,))
        else:
            out.add(s)
    return out


def tokens(text: str) -> list[str]:
    """Split an identifier into lower-case word tokens (snake, kebab, camel, Pascal, dots, slashes)."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return [t.lower() for t in re.split(r"[^A-Za-z0-9]+", s) if t]


def token_hit(rule_token: str, allow_prev: list, allow_next: list, text: str) -> bool:
    return token_hit_seq(tokens(rule_token), allow_prev, allow_next, tokens(text))


def token_hit_seq(seq: list[str], allow_prev: list, allow_next: list, toks: list[str]) -> bool:
    """token_hit on already split tokens: the rule's sequence `seq` in the identifier's tokens `toks`."""
    n = len(seq)
    if not n or (seq[0] not in toks and seq[0] + "s" not in toks):
        return False
    for i in range(len(toks) - n + 1):
        window = toks[i : i + n]
        if not all(w == s or (k == n - 1 and w == s + "s") for k, (w, s) in enumerate(zip(window, seq, strict=True))):
            continue
        prev = toks[i - 1] if i > 0 else None
        nxt = toks[i + n] if i + n < len(toks) else None
        if prev in allow_prev or nxt in allow_next:
            continue
        return True
    return False


def upstream_literals(reg: dict) -> tuple[str, ...]:
    return tuple(sorted({u["literal"] for u in items(reg, "upstream")}, key=len, reverse=True))


def _blank(text: str, start: int, end: int) -> str:
    return text[:start] + " " * (end - start) + text[end:]


@functools.lru_cache(maxsize=1 << 16)
def mask_literals(text: str, literals: tuple[str, ...]) -> str:
    """Blank every upstream literal (exact, longest first), keeping offsets."""
    for lit in literals:
        if lit in text:
            text = text.replace(lit, " " * len(lit))
    return text


def upstream_owners(reg: dict) -> dict:
    """Multi-word upstream literals that pass in prose only with their owner named in the same sentence (red team
    M5): literal -> compiled owner regex, from [checker].upstream_owner_words. An owner with no regex, or the
    pattern ".", is always accepted (our own names)."""
    words = reg.get("checker", {}).get("upstream_owner_words", {})
    out = {}
    for u in items(reg, "upstream"):
        lit, rx = u.get("literal", ""), words.get(u.get("owner", ""), ".")
        if " " in lit and rx not in (".", ""):
            out[lit] = re.compile(rx)
    return out


def identifier_literals(reg: dict) -> tuple[str, ...]:
    """Upstream literals that look like identifiers (snake, kebab, camel or Pascal compounds): they belong in code
    font in Markdown (rule upstream_identifier_code_font)."""
    out = []
    for u in items(reg, "upstream"):
        lit = u.get("literal", "")
        if not lit or " " in lit or lit[0] in "/~-" or lit.endswith("_"):
            continue
        if re.search(r"[A-Za-z0-9][_-][A-Za-z0-9]|[a-z][A-Z]", lit):
            out.append(lit)
    return tuple(sorted(set(out), key=len, reverse=True))


def mask_prose(text: str, literals: tuple[str, ...], owners: dict | None = None) -> str:
    """Prose context: blank code spans, HTML comments, URLs, link targets, paths and upstream literals.

    Offsets are kept (blanked characters become spaces), so a match maps back to its line. With `owners` (from
    upstream_owners), a multi-word literal is blanked only when its owner is named in the same sentence, so
    "Claude Code managed settings" passes and "Bridge managed settings" does not.
    """
    original = text
    for rx in (HTML_COMMENT, CODE_SPAN, URL, LINK_TARGET, PATH):
        text = rx.sub(lambda m: " " * len(m.group(0)), text)
    if not owners:
        return mask_literals(text, literals)
    for lit in literals:
        if lit not in text:
            continue
        rx = owners.get(lit)
        start = 0
        while True:
            pos = text.find(lit, start)
            if pos < 0:
                break
            s0, s1 = sentence_span(original, pos)
            if rx is None or rx.search(original[s0 : max(s1, pos + len(lit))]):
                text = _blank(text, pos, pos + len(lit))
            start = pos + len(lit)
    return text


def sentence_span(text: str, pos: int) -> tuple[int, int]:
    """The sentence of `text` that holds offset `pos`."""
    start = 0
    for m in SENTENCE_END.finditer(text):
        if m.end() <= pos:
            start = m.end()
        elif m.start() >= pos:
            return start, m.start()
    return start, len(text)


def slug(word: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", word.lower()).strip("-")


def entries(reg: dict) -> list[dict]:
    """Every banned and retired entry as one flat list. Each gets a stable `key`, a `label` and its allow words."""
    out = []
    for t in reg.get("term", []):
        for b in t.get("banned", []):
            e = dict(b)
            e["key"] = b.get("id") or f"B-{t['id']}-?"
            e["label"] = f"term {t['id']} banned {b.get('id', '?')}"
            e["owner_term"] = t["id"]
            e["entry_kind"] = "banned"
            e["allow_words"] = {e["key"].lower()}
            e["_surfaces"] = frozenset(expand(reg, b.get("surfaces", [])))
            e["_seq"] = tokens(b["token"]) if b.get("token") else []
            out.append(e)
    for r in reg.get("retired", []):
        e = dict(r)
        e["key"] = "R-" + slug(r["word"])
        e["label"] = f"retired '{r['word']}'"
        e["owner_term"] = None
        e["entry_kind"] = "retired"
        bare = re.sub(r"\s*\(.*?\)\s*", " ", r["word"]).strip().lower()
        e["allow_words"] = {e["key"].lower(), r["word"].lower(), bare, (r.get("token") or "").lower()} - {""}
        e["_surfaces"] = frozenset(expand(reg, r.get("surfaces", [])))
        e["_seq"] = tokens(r["token"]) if r.get("token") else []
        out.append(e)
    return out


def _excepted(entry: dict, text: str, start: int, end: int) -> bool:
    """An `except` regex allows a match only inside the sentence that holds it (never the whole paragraph), so an
    allowed phrase cannot hide a banned word in another sentence (docs/conventions/forbidden-patterns.md)."""
    excepts = entry.get("except", [])
    if not excepts:
        return False
    s0, s1 = sentence_span(text, start)
    sentence = text[s0 : max(s1, end)]
    return any(re.search(ex, sentence) for ex in excepts)


def entry_matches(
    reg: dict,
    entry: dict,
    text: str,
    surface: str,
    literals: tuple[str, ...],
    masked: str | None = None,
    toks: list[str] | None = None,
) -> list[tuple[int, int]]:
    """Spans of `text` that this banned or retired entry flags on `surface` (empty: no hit).

    Prose surfaces match `pattern` on the masked paragraph. Identifier surfaces: an upstream literal is allowed;
    otherwise the `token` rule runs on word tokens, and a regex entry (check regex or token) also runs on the
    identifier with literals blanked. An identifier hit spans the whole identifier.
    """
    surfaces = entry.get("_surfaces")
    if surfaces is None:
        surfaces = expand(reg, entry.get("surfaces", []))
    if surface not in surfaces:
        return []
    if surface in PROSE_SURFACES:
        pat = entry.get("pattern")
        if not pat:
            return []
        body = masked if masked is not None else mask_prose(text, literals)
        spans = []
        for m in re.finditer(pat, body):
            if m.end() == m.start():
                continue
            if _excepted(entry, text, m.start(), m.end()):
                continue
            spans.append((m.start(), m.end()))
        return spans
    if text in literals:
        return []
    for ex in entry.get("except", []):
        if re.search(ex, text):
            return []
    if entry.get("token"):
        seq = entry.get("_seq") or tokens(entry["token"])
        if token_hit_seq(seq, entry.get("allow_prev", []), entry.get("allow_next", []), toks or tokens(text)):
            return [(0, len(text))]
    pat = entry.get("pattern")
    if pat and entry.get("check") in ("regex", "token") and re.search(pat, mask_literals(text, literals)):
        return [(0, len(text))]
    return []


def entry_hits(reg: dict, entry: dict, text: str, surface: str, literals: tuple[str, ...]) -> bool:
    return bool(entry_matches(reg, entry, text, surface, literals))


def form_values(value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def registry_strings(reg: dict) -> list[tuple[str, str, str]]:
    """Every string the registry asks code and docs to use: (text, surface, origin)."""
    out: list[tuple[str, str, str]] = []
    prose_targets = sorted(USER_TEXT)
    for t in reg.get("term", []):
        tid = t["id"]
        for s in prose_targets:
            out.append((t["canonical"], s, f"term {tid} canonical"))
            out.append((t["definition"], s, f"term {tid} definition"))
        for key, val in t.get("forms", {}).items():
            if key in NON_TEXT_FORMS:
                continue
            surf = FORM_SURFACE.get(key)
            for v in form_values(val):
                if surf == "prose":
                    for s in prose_targets:
                        out.append((v, s, f"term {tid} forms.{key}"))
                elif surf:
                    out.append((v, surf, f"term {tid} forms.{key}"))
    for p in items(reg, "phrases"):
        for s in prose_targets:
            out.append((p["text"], s, f"phrase {p['id']} text"))
            out.append((p["definition"], s, f"phrase {p['id']} definition"))
    for e in items(reg, "enums"):
        for v in e["values"]:
            if not e.get("ruled"):
                for s in ("cli_name", "mcp_field", "json_field"):
                    out.append((v["value"], s, f"enum {e['id']} value"))
            if v.get("help"):
                out.append((v["help"], "cli_help", f"enum {e['id']}.{v['value']} help"))
                out.append((v["help"], "mcp_text", f"enum {e['id']}.{v['value']} help"))
    for a in reg.get("shared_arg", []):
        out.append((a["text"], "cli_help", f"shared_arg {a['name']}"))
        out.append((a["name"], "cli_name", f"shared_arg {a['name']} name"))
    for st in items(reg, "shared_texts"):
        for s in ("mcp_text", "skill", "prose"):
            out.append((st["text"], s, f"shared_text {st['id']}"))
    for st in items(reg, "settings"):
        for key, surf in (
            ("flag", "cli_name"),
            ("env_var", "env_var"),
            ("cg_profile_key", "config_key"),
            ("config_key", "config_key"),
            ("json_field", "json_field"),
        ):
            if st.get(key):
                out.append((st[key], surf, f"setting {st['stem']}.{key}"))
        if st.get("help"):
            out.append((st["help"], "cli_help", f"setting {st['stem']}.help"))
    for rn in items(reg, "renames"):
        for v in rn.get("to", []):
            out.append((v, rn["surface"], f"rename {rn['id']} to"))
    for c in items(reg, "commands"):
        out.append((c["path"], "cli_name", f"command {c['path']} path"))
        out.append((c["help"], "cli_help", f"command {c['path']} help"))
    return out


# ------------------------------------------------------------------------------------------------------------------
# Validation (naming checker spec, round 4, section 4.1)
# ------------------------------------------------------------------------------------------------------------------


def validate(
    reg: dict, help_audit: Path | None = None, run_selfban: bool = True, inventory: dict | None = None
) -> tuple[list[str], list[str], dict]:
    """Registry errors, warnings and counts. run_selfban=False skips the slow self-ban pass (tests of other checks).
    `inventory` (the items of a committed inventory-<tree>.json) adds the runtime names of the tree to the rename
    target check (RT-07)."""
    errs: list[str] = []
    warns: list[str] = unknown_parts(reg)
    meta = reg.get("meta", {})
    if meta.get("schema") != SCHEMA:
        errs.append(f"meta.schema must be {SCHEMA}, got {meta.get('schema')!r}")
    owners = set(reg.get("owners", {}))
    kinds = set(reg.get("kinds", {}))
    reltypes = set(reg.get("relation_types", {}))
    deps = set(reg.get("dependencies", {}))
    checker = reg.get("checker", {})
    forms_keys = set(checker.get("forms_keys", []))
    surfaces = {s["id"] for s in reg.get("surface", [])}
    groups = reg.get("surface_groups", {})

    for g, lst in groups.items():
        for s in expand(reg, lst):
            if s not in surfaces:
                errs.append(f"surface group {g}: unknown surface {s}")

    terms = reg.get("term", [])
    phrases = items(reg, "phrases")
    term_ids = [t.get("id") for t in terms]
    phrase_ids = [p.get("id") for p in phrases]
    all_ids = term_ids + phrase_ids
    idset = set(all_ids)
    termset = set(term_ids)
    for i in sorted({x for x in all_ids if all_ids.count(x) > 1}):
        errs.append(f"duplicate id across terms and phrases: {i}")
    canon: dict = {}
    for t in terms:
        c = t.get("canonical", "").lower()
        if c in canon:
            errs.append(f"canonical '{c}' used by {canon[c]} and {t.get('id')}")
        canon[c] = t.get("id")
    for p in phrases:
        c = p.get("text", "").lower()
        if c in canon:
            errs.append(f"phrase text '{c}' collides with {canon[c]}")
        canon[c] = p.get("id")
        if p.get("parent") not in termset:
            errs.append(f"phrase {p.get('id')}: parent {p.get('parent')} is not a term")

    enums = {e["id"]: e for e in items(reg, "enums")}
    for e in enums.values():
        vals = [v["value"] for v in e["values"]]
        for v in sorted({x for x in vals if vals.count(x) > 1}):
            errs.append(f"enum {e['id']}: duplicate value {v}")
        if e.get("term") not in termset:
            errs.append(f"enum {e['id']}: unknown term {e.get('term')}")
        for v in e["values"]:
            if v.get("status") not in ENUM_STATUS:
                errs.append(f"enum {e['id']}.{v['value']}: bad status {v.get('status')}")
        if e.get("default") and e["default"] not in vals and "," not in e["default"]:
            errs.append(f"enum {e['id']}: default {e['default']} is not a value")

    namespaces: dict = {}
    for t in terms:
        tid = t.get("id", "?")
        for k in TERM_REQ:
            if k not in t:
                errs.append(f"term {tid}: missing {k}")
        if not re.match(meta.get("term_id_pattern", r"^[a-z][a-z0-9_]*$"), tid):
            errs.append(f"term {tid}: bad id")
        if t.get("owner") not in owners:
            errs.append(f"term {tid}: unknown owner {t.get('owner')}")
        if t.get("kind") not in kinds:
            errs.append(f"term {tid}: unknown kind {t.get('kind')}")
        if t.get("status") not in TERM_STATUS:
            errs.append(f"term {tid}: bad status {t.get('status')}")
        for p in t.get("needs_all", []) + t.get("needs_free", []):
            if p not in termset:
                errs.append(f"term {tid}: unknown prerequisite {p}")
            if p == tid:
                errs.append(f"term {tid}: needs itself")
        for grp in t.get("needs_any", []):
            if not isinstance(grp, list) or len(grp) < 2:
                errs.append(f"term {tid}: needs_any groups must list two or more ids")
                continue
            for p in grp:
                if p not in termset:
                    errs.append(f"term {tid}: unknown prerequisite {p} in needs_any")
        for r in t.get("relations", []):
            if r.get("type") not in reltypes:
                errs.append(f"term {tid}: unknown relation type {r.get('type')}")
            if r.get("target") not in termset:
                errs.append(f"term {tid}: unknown relation target {r.get('target')}")
        for k, v in t.get("forms", {}).items():
            if k not in forms_keys:
                errs.append(f"term {tid}: forms key {k} is not in the closed list")
            if k == "value_of":
                en, _, val = str(v).partition(".")
                if en not in enums or val not in {x["value"] for x in enums[en]["values"]}:
                    errs.append(f"term {tid}: value_of {v} does not resolve")
            elif k in FORM_SURFACE and FORM_SURFACE[k] != "prose":
                ns = FORM_SURFACE[k]
                for val in form_values(v):
                    owner = namespaces.setdefault((ns, val), tid)
                    if owner != tid:
                        errs.append(f"form {ns}={val!r} claimed by {owner} and {tid}")
        if "scope" in t and t["scope"] not in ("bridge", "service"):
            errs.append(f"term {tid}: scope must be bridge or service")
        for b in t.get("banned", []):
            if not (b.get("pattern") or b.get("token")):
                errs.append(f"term {tid}: banned entry {b.get('id')} has neither pattern nor token")

    graph = {t["id"]: list(t.get("needs_all", [])) + [p for g in t.get("needs_any", []) for p in g] for t in terms}
    state: dict = {}

    def visit(n, stack):
        if state.get(n) == 1:
            errs.append("prerequisite cycle: " + " -> ".join(stack + [n]))
            return
        if state.get(n) == 2:
            return
        state[n] = 1
        for m in graph.get(n, []):
            visit(m, stack + [n])
        state[n] = 2

    for n in graph:
        visit(n, [])

    seen_pairs = set()
    for c in items(reg, "confusables"):
        a, b = c.get("a"), c.get("b")
        if a not in idset or b not in idset:
            errs.append(f"confusable pair {a}/{b}: unknown id")
        if a == b:
            errs.append(f"confusable pair {a}/{b}: self pair")
        key = frozenset((a, b))
        if key in seen_pairs:
            errs.append(f"confusable pair {a}/{b}: duplicate")
        seen_pairs.add(key)
        if not c.get("why"):
            errs.append(f"confusable pair {a}/{b}: missing why")

    pattern_owner: dict = {}
    npat = 0
    keys_seen: dict = {}
    for e in entries(reg):
        label = e["label"]
        prev_key = keys_seen.setdefault(e["key"], label)
        if prev_key != label:
            errs.append(f"{label}: entry key {e['key']} also used by {prev_key}")
        for rx in ([e["pattern"]] if e.get("pattern") else []) + e.get("except", []):
            try:
                re.compile(rx)
                npat += 1
            except re.error as exc:
                errs.append(f"{label}: bad regex {rx!r}: {exc}")
        if e.get("pattern"):
            prev = pattern_owner.setdefault(e["pattern"], label)
            if prev != label:
                errs.append(f"{label}: same pattern as {prev}")
        for s in expand(reg, e.get("surfaces", [])):
            if s not in surfaces:
                errs.append(f"{label}: unknown surface {s}")
        if not e.get("surfaces"):
            errs.append(f"{label}: no surfaces")
        if e.get("enforce") not in checker.get("enforce_levels", []):
            errs.append(f"{label}: bad enforce {e.get('enforce')}")
        for sid in e.get("say", []):
            if sid not in idset:
                errs.append(f"{label}: say '{sid}' is not a term or phrase id")
        if not e.get("say") and not e.get("hint"):
            errs.append(f"{label}: needs say ids or a hint")
        for root in e.get("roots", []):
            if root not in reg.get("roots", {}):
                errs.append(f"{label}: unknown root {root}")
        if e.get("until") and e["until"] not in deps:
            errs.append(f"{label}: until {e['until']} is not a dependency")

    for ru in reg.get("rule", []):
        for k in ("pattern", "trigger", "require"):
            if k in ru:
                try:
                    re.compile(ru[k])
                    npat += 1
                except re.error as exc:
                    errs.append(f"rule {ru['id']}: bad regex in {k}: {exc}")
        for s in expand(reg, ru.get("surfaces", [])):
            if s not in surfaces:
                errs.append(f"rule {ru['id']}: unknown surface {s}")
        if any(tree not in reg["roots"] for tree in ru.get("strict_trees", [])):
            errs.append(f"rule {ru['id']}: unknown strict tree")
        if ru.get("enforce") not in checker.get("enforce_levels", []):
            errs.append(f"rule {ru['id']}: bad enforce {ru.get('enforce')}")

    for table in ("tree_reads", "tree_lines", "tree_branches", "tree_folders", "tree_baseline_base"):
        for tree, value in checker.get(table, {}).items():
            if tree not in reg.get("roots", {}):
                errs.append(f"[checker].{table}: unknown tree {tree}")
            if table in ("tree_reads", "tree_lines"):
                for other in value:
                    if other not in reg.get("roots", {}) or other == tree:
                        errs.append(f"[checker].{table}.{tree}: {other} is not another tree")

    rn_ids = set()
    group_ids = {g["id"] for g in items(reg, "rename_groups")}
    mcp_prefixes = sorted(checker.get("mcp_prefixes", []), key=len, reverse=True)
    mcp_actions = set(checker.get("mcp_actions", []))
    err_prefixes = sorted(checker.get("error_prefixes", []), key=len, reverse=True)
    err_generic = set(checker.get("error_generic", []))
    for rn in items(reg, "renames"):
        rid = rn.get("id", "?")
        if not re.match(meta.get("rename_id_pattern", r"^RN-[0-9]{4}$"), rid):
            errs.append(f"rename {rid}: bad id")
        if rid in rn_ids:
            errs.append(f"rename {rid}: duplicate id")
        rn_ids.add(rid)
        if rn.get("group") not in group_ids:
            errs.append(f"rename {rid}: unknown group {rn.get('group')}")
        elif not rid.startswith("RN-" + rn["group"][1:]):
            errs.append(f"rename {rid}: id does not match group {rn['group']}")
        if rn.get("term") not in termset:
            errs.append(f"rename {rid}: unknown term {rn.get('term')}")
        if rn.get("surface") not in surfaces:
            errs.append(f"rename {rid}: unknown surface {rn.get('surface')}")
        if rn.get("status") not in checker.get("rename_status_values", []):
            errs.append(f"rename {rid}: bad status {rn.get('status')}")
        for d in rn.get("requires", []):
            if d not in deps:
                errs.append(f"rename {rid}: requires unknown dependency {d}")
        frm, to = rn.get("from", []), rn.get("to", [])
        additive = rn.get("kind") == "additive"
        if additive and frm:
            errs.append(f"rename {rid}: additive rows have an empty from")
        if not additive and not frm:
            errs.append(f"rename {rid}: from is empty")
        if not to:
            errs.append(f"rename {rid}: to is empty")
        if not additive and len(frm) != len(to) and not rn.get("split") and not rn.get("merge"):
            errs.append(f"rename {rid}: from and to differ in length (mark split or merge)")
        if rn.get("merge") and "approved" not in rn:
            errs.append(f"rename {rid}: a merge must carry approved")
        if rn.get("surface") == "state_path" and not rn.get("migration"):
            errs.append(f"rename {rid}: state_path rename needs a migration")
        if rn.get("surface") == "config_key" and not rn.get("migration"):
            errs.append(f"rename {rid}: config_key rename needs a migration")
        if rn.get("surface") == "mcp_tool":
            for v in to:
                if not any(v.startswith(p + "_") and v[len(p) + 1 :] in mcp_actions for p in mcp_prefixes):
                    errs.append(f"rename {rid}: MCP tool {v} is not <registered prefix>_<registered action>")
        if rn.get("surface") == "error_code":
            for v in to:
                code = v.split(" ")[0]
                if code not in err_generic and not any(code.startswith(p + "_") for p in err_prefixes):
                    errs.append(f"rename {rid}: error code {code} has no registered prefix")
        if rn.get("merge") and not rn.get("approved"):
            warns.append(f"rename {rid}: merge pending operator approval")

    for ru in reg.get("rule", []):
        for a in ru.get("after", []):
            if a not in rn_ids:
                errs.append(f"rule {ru['id']}: after {a} is not a rename id")
    for d in items(reg, "decisions"):
        for a in d.get("affects", []):
            if a not in rn_ids:
                errs.append(f"decision {d['id']}: affects {a} is not a rename id")

    fb_ids = [f["id"] for f in items(reg, "fallbacks")]
    for i in sorted({x for x in fb_ids if fb_ids.count(x) > 1}):
        errs.append(f"fallback {i}: duplicate id")
    for f in items(reg, "fallbacks"):
        for k in ("name", "primary", "fallback", "trigger", "default", "status", "documented"):
            if not f.get(k):
                errs.append(f"fallback {f.get('id')}: missing {k}")
        if f.get("status") not in ("built", "ruled", "planned", "proposed"):
            errs.append(f"fallback {f.get('id')}: bad status")
        for line in f.get("lines", []):
            if line not in reg.get("roots", {}):
                errs.append(f"fallback {f.get('id')}: unknown line {line}")
    for a in items(reg, "aliases"):
        if a.get("disposition") not in ("keep", "rename", "merge"):
            errs.append(f"alias {a.get('alias')}: bad disposition")
        if a.get("disposition") == "merge" and a.get("approved"):
            warns.append(f"alias {a.get('alias')}: merge approved")
    credits_rule = next((r for r in reg.get("rule", []) if r["id"] == "credits_statement"), None)
    for c in items(reg, "commands"):
        if c.get("spends") not in ("dot", "codex", "route", "none"):
            errs.append(f"command {c.get('path')}: bad spends")
        if credits_rule and command_starts_work(c) and not re.search(credits_rule["require"], c.get("help", "")):
            errs.append(f"command {c.get('path')}: help lacks a credits statement")
    for u in items(reg, "upstream"):
        if u.get("maps_to") and u["maps_to"] not in termset:
            errs.append(f"upstream literal {u['literal']}: maps_to {u['maps_to']} is not a term")
        if u.get("owner") not in owners:
            errs.append(f"upstream literal {u['literal']}: unknown owner {u.get('owner')}")
    for a in reg.get("shared_arg", []):
        if a.get("enum") and a["enum"] not in enums:
            errs.append(f"shared_arg {a['name']}: unknown enum {a['enum']}")
        if "{choices}" in a.get("text", "") and not a.get("enum"):
            errs.append(f"shared_arg {a['name']}: uses {{choices}} without an enum")

    covered = set()
    for cv in items(reg, "coverage"):
        covered |= set(cv["conflicts"])
        for tid in cv["terms"]:
            if tid not in termset:
                errs.append(f"coverage {cv['conflicts']}: unknown term {tid}")
    missing = [f"C{i}" for i in range(1, 56) if f"C{i}" not in covered]
    if missing:
        errs.append(f"conflicts not covered: {missing}")

    # Self-ban: no banned or retired entry may flag a string the registry itself prescribes.
    literals = upstream_literals(reg)
    selfban = 0
    strings = registry_strings(reg)
    live = [e for e in entries(reg) if not (e.get("roots") or e.get("until"))] if run_selfban else []
    for e in live:
        for text, surface, origin in strings:
            if entry_hits(reg, e, text, surface, literals):
                selfban += 1
                errs.append(f"self-ban: {e['label']} flags {origin} on {surface}: {text[:90]!r}")

    nfind = 0
    if run_selfban and help_audit is not None and help_audit.exists():
        ids = set()
        for f in load(help_audit).get("finding", []):
            nfind += 1
            if f["id"] in ids:
                errs.append(f"help finding {f['id']}: duplicate id")
            ids.add(f["id"])
            surface = (
                "cg_profile_text"
                if f["lines"] == "C"
                else ("prose" if f["area"] in ("README", "skills") else "cli_help")
            )
            for e in live:
                if entry_hits(reg, e, f["proposed"], surface, literals):
                    selfban += 1
                    errs.append(
                        f"self-ban: {e['label']} flags help finding {f['id']} proposed text: {f['proposed'][:90]!r}"
                    )

    counts = {
        "terms": len(terms),
        "proposed_or_planned": sum(t.get("status") != "defined" for t in terms),
        "phrases": len(phrases),
        "confusable_pairs": len(items(reg, "confusables")),
        "retired": len(reg.get("retired", [])),
        "banned": sum(len(t.get("banned", [])) for t in terms),
        "rules": len(reg.get("rule", [])),
        "enums": len(enums),
        "shared_args": len(reg.get("shared_arg", [])),
        "shared_texts": len(items(reg, "shared_texts")),
        "settings": len(items(reg, "settings")),
        "upstream_literals": len(items(reg, "upstream")),
        "renames": len(items(reg, "renames")),
        "rename_groups": len(group_ids),
        "fallbacks": len(fb_ids),
        "aliases": len(items(reg, "aliases")),
        "commands": len(items(reg, "commands")),
        "decisions": len(items(reg, "decisions")),
        "regexes": npat,
        "registry_strings_checked": len(strings),
        "help_findings": nfind,
        "self_ban_hits": selfban,
    }
    findings = load(help_audit).get("finding", []) if help_audit is not None and help_audit.exists() else []
    v3_errs, nreq = spec_v3_checks(reg, findings, inventory)
    errs += v3_errs
    counts["help_findings"] = len(findings)
    counts["help_findings_with_requires"] = nreq
    counts["self_ban_hits"] = selfban
    return errs, warns, counts


# ------------------------------------------------------------------------------------------------------------------
# Spec v3 checks (naming round 6: r6/checks/validate.py), ported
# ------------------------------------------------------------------------------------------------------------------

RN_TARGET_SURFACES = {"mcp_tool", "cli_name", "error_code", "env_var", "http_header", "skill", "config_key"}
ENV_NAME = re.compile(r"\bDOT_BRIDGE_[A-Z0-9_]+\b")


def rename_target_names(reg: dict) -> dict[str, str]:
    """Names that exist only after a rename: {name: rename id}. Used by the help `requires` check (RT-16)."""
    today_text = "\n".join({v for rn in items(reg, "renames") for v in rn.get("from", [])})
    out: dict[str, str] = {}
    for rn in items(reg, "renames"):
        if rn.get("surface") not in RN_TARGET_SURFACES or rn.get("status") == "applied":
            continue
        for v in rn.get("to", []):
            head = re.split(r" \(", v)[0].strip()
            cands = set() if rn.get("kind") == "additive" else set(re.findall(r"--[a-z][a-z0-9-]+", head))
            if rn["surface"] == "http_header":
                head = head.split(":")[0]
            if "|" not in head and not re.search(r"\b[A-Z]{3,}\b", head) and "=" not in head:
                cands.add(head)
            for c in cands:
                if rn["surface"] == "skill" and " " in c:
                    continue  # skill text phrases are canonical terms, not new names
                if len(c) < 5 or not (c.startswith("--") or re.search(r"[_\- ]", c) or rn["surface"] == "config_key"):
                    continue
                if re.search(r"(?<![\w-])" + re.escape(c) + r"(?![\w-])", today_text):
                    continue  # the same spelling exists today
                out.setdefault(c, rn["id"])
    return out


def _runtime_names(inventory: dict | None) -> dict[str, set]:
    """Today's names of a tree by rename surface, from its committed inventory: MCP tools, error codes, environment
    variables, and option strings (with and without their command path)."""
    inv = inventory or {}
    opts = set()
    for item in inv.get("options", []):
        opts.add(item)
        opts.add(item.split()[-1])
    return {
        "mcp_tool": set(inv.get("mcp_tools", [])),
        "error_code": set(inv.get("error_codes", [])),
        "env_var": set(inv.get("env_vars", [])),
        "cli_name": opts | set(inv.get("commands", [])),
    }


def spec_v3_checks(reg: dict, findings: list, inventory: dict | None = None) -> tuple[list[str], int]:
    """The checks spec v3 added to the round 6 validator: a rename target that already exists today (RT-07, from
    [inventory] and, when given, the tree's runtime inventory); one setting, one stem; no lease class value says
    Dot (decision D05); a help text that names a future name requires its rename (RT-16). Returns (errors, number of
    help findings that carry requires)."""
    errs: list[str] = []
    rn_ids = {rn.get("id") for rn in items(reg, "renames")}
    inventory_env = set(reg.get("inventory", {}).get("env_vars", []))
    runtime = _runtime_names(inventory)
    from_by_surface: dict = {}
    for rn in items(reg, "renames"):
        for v in rn.get("from", []):
            from_by_surface.setdefault((rn.get("surface"), v), rn.get("id"))
    for rn in items(reg, "renames"):
        own_from = " ".join(rn.get("from", []))
        surface = rn.get("surface")
        for v in rn.get("to", []):
            for name in ENV_NAME.findall(v) if surface in RN_TARGET_SURFACES else []:
                if name in inventory_env and name not in own_from:
                    errs.append(f"rename {rn.get('id')}: target {name} already exists today ([inventory].env_vars)")
                elif name in runtime["env_var"] and name not in own_from and name not in inventory_env:
                    errs.append(f"rename {rn.get('id')}: target {name} already exists today (runtime inventory)")
            other = from_by_surface.get((surface, v))
            if other and other != rn.get("id"):
                errs.append(f"rename {rn.get('id')}: target {v!r} already exists today (it is the old name of {other})")
            if inventory is not None and rn.get("status") != "applied" and not rn.get("merge"):
                head = re.split(r" \(", v)[0].strip()
                generic = set(reg.get("checker", {}).get("error_generic", []))  # shared by design
                if (
                    surface in ("mcp_tool", "error_code")
                    and head in runtime[surface] - generic
                    and head not in own_from
                ):
                    errs.append(f"rename {rn.get('id')}: target {head!r} already exists today (runtime inventory)")
                if surface == "cli_name":
                    for flag in re.findall(r"--[a-z][a-z0-9-]+", head):
                        path = head.split(flag)[0].strip()
                        name = f"{path} {flag}".strip() if path else flag
                        if name in runtime["cli_name"] and flag not in own_from:
                            errs.append(
                                f"rename {rn.get('id')}: target {name!r} already exists today (runtime inventory)"
                            )
    for st in items(reg, "settings"):
        stem = tokens(st.get("stem", ""))
        if st.get("stem_exception"):
            continue
        for key in ("flag", "env_var", "cg_profile_key", "config_key", "json_field"):
            val = st.get(key, "")
            if not val or (key == "flag" and "--" not in val):
                continue
            toks = tokens(val)
            if not any(toks[i : i + len(stem)] == stem for i in range(len(toks) - len(stem) + 1)):
                errs.append(
                    f"setting {st.get('stem')}: {key} {val!r} does not carry the stem (add stem_exception with a "
                    "reason, or rename)"
                )
    enums = {e["id"]: e for e in items(reg, "enums")}
    lc = enums.get("lease_class")
    for v in lc["values"] if lc else []:
        if {"dot", "dots"} & set(tokens(v["value"])):
            errs.append(
                f"enum lease_class.{v['value']}: a lease class is named by launch path, never by a Dot (decision D05)"
            )
    nreq = 0
    targets = rename_target_names(reg) if findings else {}
    for f in findings:
        req = set(f.get("requires", []))
        nreq += bool(req)
        for r in sorted(req - rn_ids):
            errs.append(f"help finding {f['id']}: requires {r} is not a rename id")
        for name, rid in targets.items():
            if rid not in req and re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", f.get("proposed", "")):
                errs.append(f'help finding {f["id"]}: names {name!r}, a target of {rid}, without requires = ["{rid}"]')
    return errs, nreq


STARTS_RESOURCE = ("fork", "draft", "container", "build draft", "no-turn fork", "guest")


def command_starts_work(c: dict) -> bool:
    """A [commands] row that can start a model turn or a container (rule credits_statement)."""
    return c.get("spends") != "none" or any(x in STARTS_RESOURCE for x in c.get("creates", []))


# ------------------------------------------------------------------------------------------------------------------
# Generated documentation sections (rule registry_docs_generated)
# ------------------------------------------------------------------------------------------------------------------

DOCS = [
    "GLOSSARY.md",
    "RENAME-PLAN.md",
    "NO-REMOVAL.md",
    "CLI-HELP-AUDIT.md",
    "NAMING-RULES.md",
    "COMPUTE-ONLY.md",
    "CHECKER-SPEC.md",
]
KIND_TITLES = [
    ("identity", "Identity and scope"),
    ("product", "Products and APIs"),
    ("payment", "Quotas, credits and limits"),
    ("dot_side", "The Dot side"),
    ("thread", "Threads and turns"),
    ("resource", "Cloud resources"),
    ("bridge_record", "Bridge-local records and locks"),
    ("actor", "Actors and work"),
    ("compute", "Compute and drive patterns"),
    ("serving", "Serving and wiring"),
    ("network", "SSH routes, relays and the tailnet"),
]


def _cell(x) -> str:
    if isinstance(x, list):
        x = ", ".join(str(i) for i in x)
    return str(x if x is not None else "").replace("|", "\\|").replace("\n", " ")


def _table(head: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    out += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def _names(reg: dict) -> dict:
    n = {t["id"]: t["canonical"] for t in reg.get("term", [])}
    n.update({p["id"]: p["text"] for p in items(reg, "phrases")})
    return n


def _needs_text(t: dict, n: dict) -> str:
    parts = [n[i] for i in t.get("needs_all", [])]
    parts += ["one of: " + " or ".join(n[i] for i in g) for g in t.get("needs_any", [])]
    return "; ".join(parts) or "nothing"


def build_docs(reg: dict, help_audit: Path | None = None) -> dict[str, str]:
    """Every registry-derived documentation block, by name (same output as the round 4 gen_docs.py)."""
    n = _names(reg)
    terms = reg.get("term", [])
    confusable: dict = {}
    for c in items(reg, "confusables"):
        confusable.setdefault(c["a"], []).append((c["b"], c["why"]))
        confusable.setdefault(c["b"], []).append((c["a"], c["why"]))
    retired_for: dict = {}
    for r in reg.get("retired", []):
        for s in r.get("say", []):
            retired_for.setdefault(s, []).append(r["word"])

    blocks: dict[str, str] = {}
    lines = []
    for kind, title in KIND_TITLES:
        lines.append(f"### {title}\n")
        for t in [x for x in terms if x["kind"] == kind]:
            head = f"- **{t['canonical']}** (`{t['id']}`"
            head += ")" if t["status"] == "defined" else f", {t['status']})"
            lines.append(f"{head}. {t['definition']}")
            lines.append(f"  - *Owner:* {reg['owners'][t['owner']]}")
            free = ", ".join(n[i] for i in t.get("needs_free", []))
            lines.append(
                f"  - *Needs first:* {_needs_text(t, n)}." + (f" *Needs free at runtime:* {free}." if free else "")
            )
            rel = "; ".join(f"{r['type'].replace('_', ' ')} {n[r['target']]}" for r in t.get("relations", []))
            if rel:
                lines.append(f"  - *Relations:* {rel}.")
            if t.get("measured"):
                lines.append(f"  - *Measured:* {t['measured']}")
            cf = confusable.get(t["id"], [])
            if cf:
                names = ", ".join(n[o] for o, _ in cf)
                lines.append(f"  - *Never mix with:* {names}. See [Never-mix pairs](#9-never-mix-pairs).")
            words = sorted(set(retired_for.get(t["id"], [])))
            if words:
                lines.append("  - *Takes over from retired words:* " + ", ".join(words) + ".")
            forms = {k: v for k, v in t.get("forms", {}).items() if k != "prose"}
            if forms:
                lines.append(
                    "  - *Forms:* " + "; ".join(f"{k} `{', '.join(form_values(v))}`" for k, v in forms.items()) + "."
                )
            if t.get("note"):
                lines.append(f"  - *Evidence:* {t['note']}")
        lines.append("")
    blocks["glossary_entries"] = "\n".join(lines).rstrip() + "\n"

    rows = [
        [
            t["canonical"],
            t["owner"],
            _needs_text(t, n),
            ", ".join(n[i] for i in t.get("needs_free", [])) or "",
            t["status"],
        ]
        for t in terms
    ]
    blocks["glossary_prerequisites"] = _table(
        ["Thing", "Owner", "Needs first", "Needs free at runtime", "Status"], rows
    )
    rows = [[t["canonical"], t["scope"], t["definition"], t.get("measured", "")] for t in terms if t.get("scope")]
    blocks["glossary_limits"] = _table(["Lock or limit", "Kind", "What it is", "Measured service behaviour"], rows)
    rows = [[p["text"], n[p["parent"]], p["definition"]] for p in items(reg, "phrases")]
    blocks["glossary_phrases"] = _table(["Phrase", "Form of", "Meaning"], rows)
    rows = [[n[c["a"]], n[c["b"]], c["why"]] for c in items(reg, "confusables")]
    blocks["glossary_confusables"] = _table(["Term", "Never mix with", "Why"], rows)
    rows = [
        [r["word"], ", ".join(n[s] for s in r.get("say", [])), r.get("enforce", ""), r.get("note", "")]
        for r in reg.get("retired", [])
    ]
    blocks["glossary_retired"] = _table(["Retired word", "Say instead", "Enforce", "Note"], rows)
    rows = [
        [f"`{u['literal']}`", u["owner"], u["object"], n.get(u.get("maps_to", ""), ""), u.get("where", "")]
        for u in items(reg, "upstream")
    ]
    blocks["glossary_upstream"] = _table(["Literal", "Owner", "Upstream object", "Our term", "Where"], rows)
    lines = []
    for e in items(reg, "enums"):
        lines.append(
            f"- **{e['id']}** (term {n[e['term']]}; default `{e.get('default', '')}`):\n  - "
            + "\n  - ".join(
                f"`{v['value']}`"
                + (f" ({v['status']})" if v["status"] != "defined" else "")
                + (f": {v['help']}" if v.get("help") else "")
                for v in e["values"]
            )
        )
    blocks["glossary_enums"] = "\n".join(lines)
    rows = [
        [
            d["id"],
            d["question"],
            d.get("decision", d["default"]),
            d.get("decided", "open"),
            ", ".join(d.get("affects", [])),
        ]
        for d in items(reg, "decisions")
    ]
    blocks["glossary_decisions"] = _table(["Id", "Question", "Decision", "Decided by", "Renames affected"], rows)
    lines = []
    renames = items(reg, "renames")
    for g in sorted(items(reg, "rename_groups"), key=lambda x: x["order"]):
        rows = []
        for rn in [r for r in renames if r["group"] == g["id"]]:
            flags = []
            if rn.get("merge"):
                flags.append("merge, approved" if rn.get("approved") else "merge, pending approval")
            if rn.get("split"):
                flags.append("split per raise site")
            if rn.get("kind") == "additive":
                flags.append("additive")
            req = ", ".join(rn.get("requires", []))
            rows.append(
                [
                    rn["id"],
                    rn["surface"],
                    "; ".join(rn.get("from", [])) or "(new)",
                    "; ".join(rn["to"]),
                    req,
                    rn.get("migration", ""),
                    "; ".join(flags + ([rn["note"]] if rn.get("note") else [])),
                ]
            )
        lines.append(f"### {g['id']}. {g['title']}\n")
        waits = f" Waits for: {', '.join(g['requires'])}." if g.get("requires") else ""
        lines.append(f"Branch: {g['branch']}." + waits)
        if g.get("migrations"):
            lines.append("\nOne-time migration steps shared with other groups: " + ", ".join(g["migrations"]) + ".")
        if g.get("files"):
            lines.append("\nFiles covered by this group:\n")
            for file in g["files"]:
                compute_only = Path(file).name.startswith(("compute_", "test_compute_")) and file.endswith(".py")
                ref = f"release/0.2.0:{file}" if compute_only else file
                lines.append(f"- `{ref}`")
        lines.append("")
        lines.append(_table(["Id", "Surface", "From", "To", "Requires", "One-time migration", "Notes"], rows))
        lines.append("")
    sites = items(reg, "g03_site_decisions")
    if sites:
        lines.append("### G03 per-site decisions\n")
        lines.append(
            "R is 06a48fa7 and D is 2fd57546. Each row specifies a proposed migration. "
            "A question blocks the rename at that site. Carry the listed observations when available.\n\n"
            "Keep the canonical recovery text for a code and the caller-specific next action together. "
            "Retry instructions apply after the stated checks. Never replay a submitted operation on that basis.\n"
        )
        lines.extend(rule + "\n" for rule in reg["g03_site_decisions"].get("recovery_rules", []))
        site_rows = []
        for row in sites:
            outcome = row.get("code") or row.get("decision", "")
            if question := row.get("question"):
                outcome = " ".join(
                    part for part in (outcome, question, row.get("proposal"), row.get("default")) if part
                )
            site_rows.append(
                [
                    row["file"],
                    str(row["R"] or "-"),
                    str(row["D"] or "-"),
                    row["old"],
                    row["predicate"],
                    row.get("check"),
                    row.get("caller"),
                    outcome,
                    row.get("carry"),
                    " ".join(filter(None, (row.get("recovery"), row.get("action")))),
                    row.get("retry"),
                ]
            )
        lines.append(
            _table(
                [
                    "File",
                    "R",
                    "D",
                    "Old code",
                    "Site predicate or message",
                    "Failed check",
                    "Producer and callers",
                    "Decision or question",
                    "Fields to carry",
                    "Recovery and next action",
                    "Retry",
                ],
                site_rows,
            )
        )
    checks = items(reg, "rename_target_checks")
    if checks:
        lines.append("### Rename targets with existing spellings or template matches\n")
        lines.append(
            _table(
                ["Row", "Target", "Observation", "Resolution"],
                [[r["row"], r["target"], r["observation"], r["resolution"]] for r in checks],
            )
        )
    blocks["rename_tables"] = "\n".join(lines).rstrip() + "\n"
    mig: dict = {}
    for rn in renames:
        if rn.get("migration"):
            mig.setdefault(rn["migration"], []).append(rn["id"])
    blocks["rename_migrations"] = _table(
        ["One-time migration (on update and first start, idempotent, with a backup)", "Renames"],
        [[k, ", ".join(v)] for k, v in sorted(mig.items())],
    )
    rows = [
        [
            f["id"],
            f["name"],
            f["primary"],
            f["fallback"],
            f["trigger"],
            f["default"],
            f.get("setting", ""),
            f["status"],
            ", ".join(f.get("lines", [])) or "none yet",
            f["documented"],
            f.get("gap", ""),
        ]
        for f in items(reg, "fallbacks")
    ]
    blocks["fallback_table"] = _table(
        [
            "Id",
            "Feature, fallback or route",
            "Primary",
            "Kept alternative",
            "Trigger",
            "Default",
            "Setting today",
            "Status",
            "Lines",
            "Documented today",
            "Gap",
        ],
        rows,
    )
    rows = [
        [
            a["alias"],
            a["target"],
            a["surface"],
            a["disposition"],
            "yes" if a.get("approved") else "no",
            a.get("note", ""),
        ]
        for a in items(reg, "aliases")
    ]
    blocks["alias_table"] = _table(["Alias", "Target", "Surface", "Disposition", "Approved", "Note"], rows)
    rows = [
        [
            c["path"],
            c["today"],
            c["spends"],
            ", ".join(c.get("creates", [])),
            c.get("removed_by", ""),
            c.get("mcp", ""),
            c["help"],
        ]
        for c in items(reg, "commands")
    ]
    blocks["command_table"] = _table(
        ["Command (proposed)", "Today", "Spends", "Creates", "Removed by", "MCP partner", "Proposed first sentence"],
        rows,
    )
    rows = [[a["name"], a.get("enum", ""), a["text"], a.get("note", "")] for a in reg.get("shared_arg", [])]
    blocks["shared_args"] = _table(["Argument", "Enum", "Help template", "Note"], rows)
    rows = [[s["id"], s["text"], "; ".join(s.get("copies", []))] for s in items(reg, "shared_texts")]
    blocks["shared_texts"] = _table(["Id", "Text", "Copies that must match"], rows)
    rows = [
        [
            s["stem"],
            s.get("flag", ""),
            s.get("env_var", ""),
            s.get("cg_profile_key", ""),
            s.get("config_key", ""),
            s.get("json_field", ""),
            s.get("default", ""),
            s.get("help", ""),
        ]
        for s in items(reg, "settings")
    ]
    blocks["settings"] = _table(
        ["Setting", "Flag", "Environment variable", "cg_profile key", "config key", "JSON field", "Default", "Help"],
        rows,
    )
    if help_audit is not None and help_audit.exists():
        findings = load(help_audit).get("finding", [])
        lines = []
        for area in dict.fromkeys(f["area"] for f in findings):
            rows = [
                [
                    f["id"],
                    f["lines"],
                    f["where"],
                    f["current"],
                    f["proposed"],
                    f["why"],
                    ", ".join(f.get("requires", [])) or "G01",
                    f.get("ref", ""),
                ]
                for f in findings
                if f["area"] == area
            ]
            lines.append(f"#### {area}\n")
            lines.append(
                _table(
                    [
                        "Id",
                        "Lines",
                        "Where",
                        "Current text (exact)",
                        "Proposed text",
                        "Why",
                        "Requires (G01 = 0.1.x patch)",
                        "Ref",
                    ],
                    rows,
                )
            )
            lines.append("")
        blocks["help_findings"] = "\n".join(lines).rstrip() + "\n"
    return blocks


def check_docs(reg: dict, doc_dir: Path, help_audit: Path | None = None) -> list[str]:
    errs = []
    blocks = build_docs(reg, help_audit)
    for fname in DOCS:
        path = doc_dir / fname
        if not path.exists():
            errs.append(f"docs: {fname} missing")
            continue
        text = path.read_text(encoding="utf-8")
        for name, body in blocks.items():
            start, end = f"<!-- generated:{name} -->", f"<!-- /generated:{name} -->"
            if start not in text:
                continue
            current = text.split(start, 1)[1].split(end, 1)[0]
            if current.strip("\n") != body.strip("\n"):
                errs.append(f"docs: {fname} section {name} differs from the registry (run naming_check docs --write)")
        for name in re.findall(r"<!-- generated:([a-z0-9_]+) -->", text):
            if name not in blocks:
                errs.append(f"docs: {fname} has unknown generated section {name}")
    return errs


def write_docs(reg: dict, doc_dir: Path, help_audit: Path | None = None) -> list[str]:
    blocks = build_docs(reg, help_audit)
    changed = []
    for fname in DOCS:
        path = doc_dir / fname
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        new = text
        for name, body in blocks.items():
            start, end = f"<!-- generated:{name} -->", f"<!-- /generated:{name} -->"
            if start in new and end in new:
                head, rest = new.split(start, 1)
                _, tail = rest.split(end, 1)
                new = head + start + "\n" + body.strip("\n") + "\n" + end + tail
        if new != text:
            path.write_text(new, encoding="utf-8", newline="\n")
            changed.append(fname)
    return changed
