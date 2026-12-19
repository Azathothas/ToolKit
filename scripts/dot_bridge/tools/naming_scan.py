# SPDX-License-Identifier: 0BSD
"""Apply the naming registry to the units of one tree: banned and retired words, the [[rule]] checks, allow markers
and applied renames. Every finding carries its file:line, the enclosing symbol or heading, and a fingerprint that
does not depend on line numbers (naming checker spec, round 4, section 6).

Outcomes: error (strict or baseline level on an error surface: fails unless the baseline holds it), warning (design
docs and code comments), pending (an `after` rule or entry whose renames are not applied yet, and identifier
mentions in prose), review (never fails), info (evidence and registry docs).
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field

import naming_extract as X
import naming_registry as R

# Upstream environment variables the env_var_prefix rule never asks to rename (naming rules, round 4, section 8).
UPSTREAM_ENV_PREFIXES = (
    "CODEX_",
    "CLAUDE_",
    "ANTHROPIC_",
    "OPENAI_",
    "XDG_",
    "GIT_",
    "RDV_",
    "UV_",
    "SSL_",
    "REQUESTS_",
    "CURL_",
    "NODE_",
    "ELECTRON_",
    "PROCESSOR_",
    "TS_",
    "TAILSCALE_",
    "WSL",
)
UPSTREAM_ENV_NAMES = {
    "HOME",
    "TMUX",
    "SSH_AUTH_SOCK",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "ALLUSERSPROFILE",
    "PROGRAMDATA",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "TERM",
    "LANG",
    "USER",
    "USERNAME",
    "SHELL",
    "PWD",
    "MSYSTEM",
    "LOGNAME",
    "WINDIR",
}
NOT_MECHANIZED = {
    "one_term_per_name": "review rule: needs dataflow, not mechanized",
    "readme_is_generated": "checked by the existing docs check (tests/test_docs.py), not repeated here",
    "registry_docs_generated": "checked by `naming_check validate --docs DIR`",
    "shared_text_copies": "every [shared_texts] row is proposed and its copies are prose references; "
    "compared once a row is applied",
}


@dataclass
class Finding:
    rule: str
    label: str
    level: str
    outcome: str
    surface: str
    file: str
    line: int
    symbol: str
    match: str
    context: str = ""
    say: tuple = ()
    hint: str = ""
    fingerprint: str = ""

    def where(self) -> str:
        return f"{self.file}:{self.line}" if self.line else self.file

    def as_dict(self) -> dict:
        return {
            "rule": self.rule,
            "label": self.label,
            "level": self.level,
            "outcome": self.outcome,
            "surface": self.surface,
            "file": self.file,
            "line": self.line,
            "symbol": self.symbol,
            "text": self.match,
            "context": self.context,
            "say": list(self.say),
            "hint": self.hint,
            "fingerprint": self.fingerprint,
        }


def fingerprint(rule: str, surface: str, file: str, symbol: str, match: str) -> str:
    norm = " ".join(match.lower().split())
    return hashlib.sha256("\x1f".join([rule, surface, file, symbol, norm]).encode("utf-8")).hexdigest()[:20]


def sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in re.finditer(r"(?<=[.!?])\s+|\n+", text):
        spans.append((start, m.start()))
        start = m.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip()]


@dataclass
class ScanResult:
    tree: X.Tree
    findings: list = field(default_factory=list)
    units: Counter = field(default_factory=Counter)
    notes: list = field(default_factory=list)
    rule_status: dict = field(default_factory=dict)


class Scanner:
    def __init__(self, reg: dict, tree: X.Tree, surfaces: set | None = None):
        self.reg = reg
        self.tree = tree
        self.only = surfaces
        self.literals = R.upstream_literals(reg)
        self.entries = [e for e in R.entries(reg) if not e.get("roots") or tree.name in e["roots"]]
        self.entry_surfaces = {e["key"]: R.expand(reg, e.get("surfaces", [])) for e in self.entries}
        self.severity = {s["id"]: s.get("severity", "error") for s in reg.get("surface", [])}
        self.rules = {r["id"]: r for r in reg.get("rule", [])}
        self.renames = R.items(reg, "renames")
        self.applied = {rn["id"] for rn in self.renames if rn.get("status") == "applied"}
        self.applied_from: dict = {}
        for rn in self.renames:
            if rn.get("status") == "applied":
                for old in rn.get("from", []):
                    self.applied_from.setdefault(rn["surface"], []).append((old, rn["id"]))
        self.result = ScanResult(tree)
        self._by_surface: dict = {}
        self._memo: dict = {}
        self.loc = None

    # -- helpers ---------------------------------------------------------------------------------------------------

    def wanted(self, surface: str) -> bool:
        return self.only is None or surface in self.only

    def outcome(self, level: str, surface: str, after: list | tuple = ()) -> str:
        sev = self.severity.get(surface, "error")
        if level == "info" or sev == "info":
            return "info"
        if level == "review":
            return "review"
        if level == "after" and not (after and all(a in self.applied for a in after)):
            return "pending"
        if sev == "warning":
            return "warning"
        return "error"

    def allowed(self, file: str, line: int, unit_allow: frozenset, words: set) -> bool:
        if unit_allow & words:
            return True
        return bool(self.tree.line_allow.get(file, {}).get(line, set()) & words)

    def emit(
        self,
        rule: str,
        label: str,
        level: str,
        surface: str,
        file: str,
        line: int,
        symbol: str,
        match: str,
        context: str = "",
        say=(),
        hint: str = "",
        after=(),
        outcome: str | None = None,
        unit_allow: frozenset = frozenset(),
        allow_words: set | None = None,
    ) -> None:
        words = (allow_words or set()) | {rule.lower()}
        if self.allowed(file, line, unit_allow, words):
            return
        out = outcome or self.outcome(level, surface, after)
        fp = fingerprint(rule, surface, file, symbol, match)
        self.result.findings.append(
            Finding(rule, label, level, out, surface, file, line, symbol, match, context[:160], tuple(say), hint, fp)
        )

    def mention_entries(self) -> list:
        """Entries that judge identifiers, each with the identifier surface it is checked on for a mention."""
        if not hasattr(self, "_mention_entries"):
            self._mention_entries = []
            for e in self.entries:
                idents = sorted(self.entry_surfaces[e["key"]] & X.IDENT_SURFACES)
                if idents:
                    self._mention_entries.append(dict(e, _ident_surface=idents[0]))
        return self._mention_entries

    def entries_for(self, surface: str) -> list:
        if surface not in self._by_surface:
            self._by_surface[surface] = [e for e in self.entries if surface in self.entry_surfaces[e["key"]]]
        return self._by_surface[surface]

    @staticmethod
    def snippet(text: str, start: int, end: int) -> str:
        a, b = max(0, start - 50), min(len(text), end + 50)
        return ("..." if a else "") + " ".join(text[a:b].split()) + ("..." if b < len(text) else "")

    # -- word checks -----------------------------------------------------------------------------------------------

    def mask(self, unit: X.Unit) -> str:
        masked = R.mask_prose(unit.text, self.literals)
        if unit.surface in ("cli_help", "mcp_text", "cg_profile_text"):
            masked = X.QUOTED_NAME.sub(lambda m: " " * len(m.group(0)), masked)
        return masked

    def check_unit(self, u: X.Unit) -> None:
        if u.kind == "identifier":
            key = ("id", u.surface, u.text)
            if key not in self._memo:
                toks = R.tokens(u.text)
                self._memo[key] = [
                    e
                    for e in self.entries_for(u.surface)
                    if R.entry_matches(self.reg, e, u.text, u.surface, self.literals, toks=toks)
                ]
            for e in self._memo[key]:
                self.emit(
                    e["key"],
                    e["label"],
                    e.get("enforce", "baseline"),
                    u.surface,
                    u.file,
                    u.line,
                    u.symbol,
                    u.text,
                    u.text,
                    e.get("say", ()),
                    e.get("hint", ""),
                    unit_allow=u.allow,
                    allow_words=e["allow_words"],
                )
            for old, rid in self.applied_from.get(u.surface, []):
                if u.text == old:
                    self.emit(
                        "rename_applied",
                        f"rename {rid} applied",
                        "strict",
                        u.surface,
                        u.file,
                        u.line,
                        u.symbol,
                        u.text,
                        hint=f"{rid} is applied: the old spelling must be gone",
                    )
            return
        if u.kind == "mention":
            key = ("mention", u.text)
            if key not in self._memo:
                hits = []
                toks = R.tokens(u.text)
                for e in self.mention_entries():
                    if R.entry_matches(self.reg, e, u.text, e["_ident_surface"], self.literals, toks=toks):
                        hits.append(e)
                self._memo[key] = hits
            applied = any(u.text == old for olds in self.applied_from.values() for old, _ in olds)
            for e in self._memo[key]:
                self.emit(
                    e["key"],
                    e["label"],
                    e.get("enforce", "baseline"),
                    u.surface,
                    u.file,
                    u.line,
                    u.symbol,
                    u.text,
                    u.text,
                    e.get("say", ()),
                    e.get("hint", ""),
                    unit_allow=u.allow,
                    allow_words=e["allow_words"],
                    outcome="error" if applied else "pending",
                )
            return
        masked = self.mask(u)
        key = ("prose", u.surface, u.text)
        if key not in self._memo:
            hits = []
            for e in self.entries_for(u.surface):
                for span in R.entry_matches(self.reg, e, u.text, u.surface, self.literals, masked=masked):
                    hits.append((e, span))
            self._memo[key] = hits
        for e, (a, b) in self._memo[key]:
            self.emit(
                e["key"],
                e["label"],
                e.get("enforce", "baseline"),
                u.surface,
                u.file,
                u.line_at(a),
                u.symbol,
                u.text[a:b],
                self.snippet(u.text, a, b),
                e.get("say", ()),
                e.get("hint", ""),
                unit_allow=u.allow,
                allow_words=e["allow_words"],
            )
        self.prose_rules(u, masked)

    def prose_rules(self, u: X.Unit, masked: str) -> None:
        lk = self.rules.get("limit_kind")
        if lk and u.surface in R.expand(self.reg, lk.get("surfaces", [])):
            for a, b in sentence_spans(masked):
                sent = masked[a:b]
                m = re.search(lk["trigger"], sent)
                if m and not re.search(lk["require"], sent):
                    s = a + m.start()
                    self.emit(
                        "limit_kind",
                        "rule limit_kind",
                        lk["enforce"],
                        u.surface,
                        u.file,
                        u.line_at(s),
                        u.symbol,
                        m.group(0),
                        self.snippet(u.text, s, a + m.end()),
                        hint=lk.get("message", ""),
                        unit_allow=u.allow,
                    )
        na = self.rules.get("no_account_scope")
        if na and u.surface in R.expand(self.reg, na.get("surfaces", [])):
            for m in re.finditer(na["pattern"], masked):
                self.emit(
                    "no_account_scope",
                    "rule no_account_scope",
                    na["enforce"],
                    u.surface,
                    u.file,
                    u.line_at(m.start()),
                    u.symbol,
                    m.group(0),
                    self.snippet(u.text, m.start(), m.end()),
                    hint=na.get("message", ""),
                    unit_allow=u.allow,
                    allow_words={"account"},
                )
        uc = self.rules.get("upstream_in_code_font")
        if uc and u.raw is not None and u.surface in R.expand(self.reg, uc.get("surfaces", [])):
            body = R.URL.sub(lambda m: " " * len(m.group(0)), u.raw)
            for m in re.finditer(uc["pattern"], body):
                self.emit(
                    "upstream_in_code_font",
                    "rule upstream_in_code_font",
                    uc["enforce"],
                    u.surface,
                    u.file,
                    u.line_at(m.start()),
                    u.symbol,
                    m.group(0),
                    self.snippet(u.text, m.start(), m.end()),
                    hint=uc.get("description", ""),
                    unit_allow=u.allow,
                )
        for old, rid in self.applied_from.get(u.surface, []):
            if old in u.text:
                pos = u.text.index(old)
                self.emit(
                    "rename_applied",
                    f"rename {rid} applied",
                    "strict",
                    u.surface,
                    u.file,
                    u.line_at(pos),
                    u.symbol,
                    old,
                    hint=f"{rid} is applied: the old text must be gone",
                )

    # -- structural rules over the runtime dump --------------------------------------------------------------------

    def rule(self, rid: str) -> dict | None:
        return self.rules.get(rid)

    def where_name(self, name: str) -> tuple[str, int]:
        return self.loc.name(name) if self.loc else ("(runtime)", 0)

    def dump_rules(self) -> None:
        d = self.tree.dump
        status = self.result.rule_status
        if d is None:
            for rid in (
                "no_empty_help",
                "enum_value_case",
                "flag_case",
                "mcp_tool_shape",
                "one_recovery_text",
                "credits_statement",
                "resource_statement",
                "refused_choice_explained",
                "shared_arg_help",
            ):
                status[rid] = "not run: needs the runtime dump"
            return
        cli = d.get("cli", [])
        mcp = d.get("mcp", {})
        errors = d.get("errors", {})

        def opt_name(a):
            return "/".join(a["opts"]) or a["dest"]

        r = self.rule("no_empty_help")
        if r:
            status["no_empty_help"] = "run"
            for node in cli:
                path = ("dot_bridge " + node["path"]).strip()
                for a in node["args"]:
                    if a.get("hidden") or a["dest"] == "help" or (a.get("help") or "").strip():
                        continue
                    if self.wanted("cli_help"):
                        file, line = self.where_name(a["opts"][0] if a["opts"] else a["dest"])
                        self.emit(
                            "no_empty_help",
                            "rule no_empty_help",
                            r["enforce"],
                            "cli_help",
                            file,
                            line,
                            f"{path} {opt_name(a)}",
                            opt_name(a),
                            hint="Add help text (H-R5).",
                        )
            for tool, rec in mcp.items():
                for prop, row in rec.get("properties", {}).items():
                    if "" in row.get("descriptions", []) and self.wanted("mcp_text"):
                        file, line = self.where_name(prop.split(".")[-1])
                        self.emit(
                            "no_empty_help",
                            "rule no_empty_help",
                            r["enforce"],
                            "mcp_text",
                            file,
                            line,
                            f"mcp {tool}.{prop}",
                            prop,
                            hint="Add a description (H-R5).",
                        )
        r = self.rule("enum_value_case")
        if r:
            status["enum_value_case"] = "run"
            exempt = set(r.get("except_values", []))
            pat = re.compile(r["pattern"])
            for node in cli:
                path = ("dot_bridge " + node["path"]).strip()
                for a in node["args"]:
                    for c in a.get("choices") or []:
                        if isinstance(c, str) and c not in exempt and not pat.match(c) and self.wanted("cli_name"):
                            file, line = self.where_name(c)
                            self.emit(
                                "enum_value_case",
                                "rule enum_value_case",
                                r["enforce"],
                                "cli_name",
                                file,
                                line,
                                f"{path} {opt_name(a)}",
                                c,
                                hint=r["description"],
                            )
            for tool, rec in mcp.items():
                for prop, row in rec.get("properties", {}).items():
                    for v in row.get("enum", []):
                        if v not in exempt and not pat.match(v) and self.wanted("mcp_field"):
                            file, line = self.where_name(v)
                            self.emit(
                                "enum_value_case",
                                "rule enum_value_case",
                                r["enforce"],
                                "mcp_field",
                                file,
                                line,
                                f"mcp {tool}.{prop}",
                                v,
                                hint=r["description"],
                            )
        r = self.rule("flag_case")
        if r:
            status["flag_case"] = "run"
            pat = re.compile(r["pattern"])
            for node in cli:
                path = ("dot_bridge " + node["path"]).strip()
                for a in node["args"]:
                    for o in a["opts"]:
                        if o.startswith("--") and not pat.match(o) and self.wanted("cli_name"):
                            file, line = self.where_name(o)
                            self.emit(
                                "flag_case",
                                "rule flag_case",
                                r["enforce"],
                                "cli_name",
                                file,
                                line,
                                f"{path} {opt_name(a)}",
                                o,
                                hint=r["description"],
                            )
        r = self.rule("mcp_tool_shape")
        if r:
            status["mcp_tool_shape"] = "run"
            checker = self.reg.get("checker", {})
            prefixes = sorted(checker.get("mcp_prefixes", []), key=len, reverse=True)
            actions = set(checker.get("mcp_actions", []))
            for tool in sorted(mcp):
                ok = any(tool.startswith(p + "_") and tool[len(p) + 1 :] in actions for p in prefixes)
                if not ok and self.wanted("mcp_tool"):
                    file, line = self.where_name(tool)
                    self.emit(
                        "mcp_tool_shape",
                        "rule mcp_tool_shape",
                        r["enforce"],
                        "mcp_tool",
                        file,
                        line,
                        f"mcp {tool}",
                        tool,
                        hint=r["description"],
                        after=r.get("after", ()),
                    )
        r = self.rule("one_recovery_text")
        if r:
            status["one_recovery_text"] = "run"
            codes, failures = errors.get("ERROR_CODES", {}), errors.get("FAILURES", {})
            for code in sorted(set(codes) & set(failures)):
                if codes[code] != failures[code] and self.wanted("error_code"):
                    file, line = self.where_name(code)
                    both = f"ERROR_CODES: {codes[code][:60]} | FAILURES: {failures[code][:60]}"
                    self.emit(
                        "one_recovery_text",
                        "rule one_recovery_text",
                        r["enforce"],
                        "error_code",
                        file,
                        line,
                        f"error {code}",
                        code,
                        both,
                        hint=r["description"],
                    )
        self.commands_rules(cli, mcp)
        self.refused_choices(cli)
        self.shared_args(cli)

    def id_rules(self, units: list) -> None:
        """Rules over identifiers that may come from the dump or from source: error codes, environment variables."""
        r = self.rule("error_code_shape")
        if r:
            self.result.rule_status["error_code_shape"] = "run"
            checker = self.reg.get("checker", {})
            prefixes = sorted(checker.get("error_prefixes", []), key=len, reverse=True)
            generic = set(checker.get("error_generic", []))
            seen = set()
            for u in units:
                if u.surface != "error_code" or u.text in seen:
                    continue
                seen.add(u.text)
                if u.text in generic or any(u.text.startswith(p + "_") for p in prefixes):
                    continue
                self.emit(
                    "error_code_shape",
                    "rule error_code_shape",
                    r["enforce"],
                    "error_code",
                    u.file,
                    u.line,
                    u.symbol,
                    u.text,
                    hint=r["description"],
                    after=r.get("after", ()),
                )
        r = self.rule("env_var_prefix")
        if r:
            self.result.rule_status["env_var_prefix"] = "run"
            pat = re.compile(r["pattern"])
            for u in units:
                if u.surface != "env_var" or pat.match(u.text):
                    continue
                if u.text in UPSTREAM_ENV_NAMES or u.text.startswith(UPSTREAM_ENV_PREFIXES):
                    continue
                self.emit(
                    "env_var_prefix",
                    "rule env_var_prefix",
                    r["enforce"],
                    "env_var",
                    u.file,
                    u.line,
                    u.symbol,
                    u.text,
                    hint=r["description"],
                    after=r.get("after", ()),
                )

    def command_help(self, cli: list, mcp: dict, today: str) -> tuple[str, str] | None:
        """(help text, symbol) of a command path or MCP tool as it exists in this tree, or None."""
        if today in mcp:
            return " ".join(mcp[today].get("descriptions", [])), f"mcp {today}"
        words = today.split()
        parent = " ".join(words[:-1])
        for node in cli:
            if node["path"] == today:
                sub_help = ""
                for p in cli:
                    if p["path"] == parent:
                        sub_help = next((s.get("help") or "" for s in p.get("subs", []) if s["name"] == words[-1]), "")
                return f"{sub_help} {node.get('description') or ''}".strip(), f"dot_bridge {today}"
        return None

    def commands_rules(self, cli: list, mcp: dict) -> None:
        cs = self.rule("credits_statement")
        rs = self.rule("resource_statement")
        if cs:
            self.result.rule_status["credits_statement"] = "run"
        if rs:
            self.result.rule_status["resource_statement"] = "run"
        for c in R.items(self.reg, "commands"):
            found = self.command_help(cli, mcp, c.get("today", ""))
            if found is None:
                continue
            text, symbol = found
            surface = "mcp_text" if symbol.startswith("mcp ") else "cli_help"
            if not self.wanted(surface):
                continue
            file, line = self.loc.text(text) if self.loc and text else ("(runtime)", 0)
            if cs and R.command_starts_work(c) and not re.search(cs["require"], text):
                self.emit(
                    "credits_statement",
                    "rule credits_statement",
                    cs["enforce"],
                    surface,
                    file,
                    line,
                    symbol,
                    c["today"],
                    text[:120],
                    hint=cs.get("message", ""),
                    after=cs.get("after", ()),
                )
            if rs and c.get("creates"):
                missing = [w for w in c["creates"] if not re.search(rf"(?i)\b{re.escape(w)}", text)]
                if missing:
                    self.emit(
                        "resource_statement",
                        "rule resource_statement",
                        rs["enforce"],
                        surface,
                        file,
                        line,
                        symbol,
                        c["today"],
                        f"help does not name: {', '.join(missing)}",
                        hint=rs["description"],
                    )

    def _rename_pairs(self) -> tuple[dict, dict]:
        """Today spellings of proposed flags and values, read from cli_name renames (first flag pairs with first)."""
        flags: dict = {}
        values: dict = {}
        for rn in self.renames:
            if rn.get("surface") != "cli_name":
                continue
            for old, new in zip(rn.get("from", []), rn.get("to", []), strict=False):
                fo, fn = re.findall(r"--[\w-]+", old), re.findall(r"--[\w-]+", new)
                for a, b in zip(fo, fn, strict=False):
                    flags.setdefault(b, set()).add(a)
                if not fo and not fn:
                    values.setdefault(new.split()[0], set()).add(old.split()[0])
                for va, vb in zip(
                    re.findall(r"(?<=\s)[\w-]+(?:\|[\w-]+)+", old),
                    re.findall(r"(?<=\s)[\w-]+(?:\|[\w-]+)+", new),
                    strict=False,
                ):
                    for x, y in zip(va.split("|"), vb.split("|"), strict=False):
                        values.setdefault(y, set()).add(x)
        return flags, values

    def refused_choices(self, cli: list) -> None:
        r = self.rule("refused_choice_explained")
        if not r:
            return
        self.result.rule_status["refused_choice_explained"] = "run"
        flag_map, value_map = self._rename_pairs()
        for e in R.items(self.reg, "enums"):
            refused = [v["value"] for v in e["values"] if v.get("status") in ("refused", "reserved")]
            if not refused:
                continue
            flags = set()
            for used in e.get("used_by", []):
                for f in re.findall(r"--[\w-]+", used):
                    flags.add(f)
                    flags |= flag_map.get(f, set())
            values = set(refused)
            for v in refused:
                values |= value_map.get(v, set())
            for node in cli:
                path = ("dot_bridge " + node["path"]).strip()
                for a in node["args"]:
                    if not (set(a["opts"]) & flags) or not a.get("choices"):
                        continue
                    offered = [c for c in a["choices"] if c in values]
                    explained = re.search(r"(?i)\b(refused|reserved)\b", a.get("help") or "")
                    if offered and not explained and self.wanted("cli_help"):
                        file, line = self.where_name(a["opts"][0])
                        self.emit(
                            "refused_choice_explained",
                            "rule refused_choice_explained",
                            r["enforce"],
                            "cli_help",
                            file,
                            line,
                            f"{path} {'/'.join(a['opts'])}",
                            ", ".join(offered),
                            a.get("help") or "",
                            hint=r["description"],
                        )

    def shared_args(self, cli: list) -> None:
        r = self.rule("shared_arg_help")
        if not r:
            return
        self.result.rule_status["shared_arg_help"] = "run"
        for sa in self.reg.get("shared_arg", []):
            parts = re.split(r"\{[a-z_]+\}", sa["text"])
            template = re.compile(".+?".join(re.escape(p) for p in parts) + r"\Z", re.S)
            name = sa["name"]
            for node in cli:
                path = node["path"]
                if sa.get("applies_to") and path not in sa["applies_to"]:
                    continue
                for a in node["args"]:
                    hit = name in a["opts"] if name.startswith("-") else (not a["opts"] and a["dest"] == name)
                    if not hit or a.get("hidden") or template.match(a.get("help") or ""):
                        continue
                    if self.wanted("cli_help"):
                        file, line = self.where_name(a["opts"][0] if a["opts"] else a["dest"])
                        self.emit(
                            "shared_arg_help",
                            "rule shared_arg_help",
                            r["enforce"],
                            "cli_help",
                            file,
                            line,
                            f"dot_bridge {path} {name}".replace("  ", " "),
                            name,
                            a.get("help") or "",
                            hint=f"Use the template: {sa['text']}",
                            after=r.get("after", ()),
                        )

    # -- allow markers and skill copies ----------------------------------------------------------------------------

    def marker_findings(self) -> None:
        for m in self.tree.markers:
            text = m.word if m.reason else f"{m.word} (no reason: not honoured)"
            self.result.findings.append(
                Finding(
                    "allow_marker",
                    "allow marker",
                    "baseline",
                    "error",
                    "marker",
                    m.file,
                    m.line,
                    m.word,
                    text,
                    f"naming: allow {m.word} -- {m.reason}" if m.reason else "",
                    (),
                    "Each allow marker needs a reason and a baseline entry: baseline --accept allow_marker --reason.",
                    fingerprint("allow_marker", "marker", m.file, m.word, text),
                )
            )

    def skill_copies(self) -> None:
        r = self.rule("installed_skill_equals_repo")
        if not r:
            return
        if self.tree.user_skills is None:
            self.result.rule_status["installed_skill_equals_repo"] = "not run: give --user-skills DIR"
            return
        self.result.rule_status["installed_skill_equals_repo"] = "run"
        repo = self.tree.root / "skills"
        names = ("dot-bridge", "dot-bridge-cloud", "dot-bridge-operator", "dot-bridge-remote", "cg-profile")

        def body(path):
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            return [ln for ln in lines if "bridge-sha256" not in ln]

        for name in names:
            src, dst = repo / name, self.tree.user_skills / name
            if not src.exists():
                continue
            for f in sorted(src.rglob("*.md")):
                rel = f.relative_to(src)
                other = dst / rel
                if not other.exists():
                    self.emit(
                        "installed_skill_equals_repo",
                        "rule installed_skill_equals_repo",
                        r["enforce"],
                        "skill",
                        f"user_skills/{name}/{rel.as_posix()}",
                        0,
                        name,
                        "missing installed copy",
                        hint=r["description"],
                    )
                elif body(f) != body(other):
                    self.emit(
                        "installed_skill_equals_repo",
                        "rule installed_skill_equals_repo",
                        r["enforce"],
                        "skill",
                        f"user_skills/{name}/{rel.as_posix()}",
                        0,
                        name,
                        "differs from the repo copy",
                        hint=r["description"],
                    )

    # -- run -------------------------------------------------------------------------------------------------------

    def run(self) -> ScanResult:
        units = X.extract(self.reg, self.tree)
        self.loc = X.locator(self.reg, self.tree)
        for u in units:
            if not self.wanted(u.surface):
                continue
            self.result.units[u.surface] += 1
            self.check_unit(u)
        self.dump_rules()
        self.id_rules([u for u in units if self.wanted(u.surface)])
        self.marker_findings()
        self.skill_copies()
        for rid, why in NOT_MECHANIZED.items():
            if rid in self.rules:
                self.result.rule_status.setdefault(rid, why)
        for rid in ("limit_kind", "no_account_scope", "upstream_in_code_font"):
            if rid in self.rules:
                self.result.rule_status.setdefault(rid, "run")
        self.result.notes = list(self.tree.notes)
        self.result.findings.sort(key=lambda f: (f.rule, f.file, f.line, f.symbol, f.match))
        return self.result


def scan(reg: dict, tree: X.Tree, surfaces: set | None = None) -> ScanResult:
    return Scanner(reg, tree, surfaces).run()
