# SPDX-License-Identifier: 0BSD
"""Turn one tree into checkable units: help strings, MCP text, identifiers, comments, Markdown paragraphs.

Read-only. Sources come from the registry's [[surface]].sources patterns, limited to the Dot and Codex scope of
[checker].scope (the repo-wide docs/ folder is never read). CLI and MCP surfaces come from a runtime dump made by
naming_dump.py in the tree's own venv (the parser and tool listings as the program builds them). With --static the
checker reads help= strings, option strings and the error and environment tables from the source instead, and says
so in its notes; such a run has its own baseline.

Every source is read whole or the loss is recorded (tree.coverage_errors): an unclosed Markdown fence, a Python file
that does not parse. Allow markers inside code spans and fences are text, not markers.
"""

from __future__ import annotations

import ast
import fnmatch
import io
import json
import os
import re
import subprocess
import tempfile
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

import naming_registry as R

TOOLS = Path(__file__).resolve().parent
DUMP_SCRIPT = TOOLS / "naming_dump.py"
IDENT_SURFACES = {
    "cli_name",
    "mcp_tool",
    "mcp_field",
    "error_code",
    "json_field",
    "py_identifier",
    "ps_identifier",
    "env_var",
    "state_path",
    "config_key",
    "http_header",
    "relay_protocol",
}
SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")
HEADER = re.compile(r"(?i)^x-dot-bridge-[a-z0-9-]+$")
MARKER_PY = re.compile(r"#\s*naming:\s*allow\s+(\S+)(?:\s+--\s*(\S.*))?")
MARKER_MD = re.compile(r"<!--\s*naming:\s*(allow\s+(\S+)|off|on)(?:\s+--\s*(.*?))?\s*-->")
QUOTED_NAME = re.compile(r"(?<![\w'])'([A-Za-z_][\w.:/-]*)'(?![\w'])")
SPAN = re.compile(r"`+[^`\n]*`+")
ERROR_CLASS = re.compile(r"(Error|Exception|Failure|Refused|Exit)$")
TREES = ("released", "dogfood", "c10a", "rel020")


def blank_spans(text: str) -> str:
    """Blank code spans (single or multiple backticks), keeping offsets: a marker quoted in code font is text."""
    return SPAN.sub(lambda m: " " * len(m.group(0)), text)


class ExtractError(Exception):
    """The tree cannot be read (exit 2)."""


@dataclass
class Unit:
    surface: str
    text: str
    file: str
    line: int
    symbol: str
    kind: str = "prose"  # prose | identifier | fixture_key | mention
    lines: tuple = ()  # ((offset, line), ...) for a paragraph joined from several lines
    allow: frozenset = frozenset()  # allow words of a Markdown marker before this paragraph
    raw: str | None = None  # Markdown paragraph with its code spans, for upstream_in_code_font

    def line_at(self, offset: int) -> int:
        line = self.line
        for off, ln in self.lines:
            if off <= offset:
                line = ln
            else:
                break
        return line


@dataclass
class Marker:
    file: str
    line: int
    word: str
    reason: str
    applies: tuple  # line numbers (or ("block", start, end) for Markdown) the marker honours
    kind: str = "allow"  # allow | off | on
    surface: str = "marker"  # surface of the file the marker sits in (its severity applies)
    region: int = 0  # lines inside an off region (an off is fingerprinted with its size)
    problem: str = ""  # "", "no reason", "unclosed off", "on without off", "off inside an open off"


@dataclass
class Tree:
    name: str
    root: Path
    dump: dict | None = None
    dump_source: str = ""
    user_skills: Path | None = None
    t57: Path | None = None
    notes: list = field(default_factory=list)
    files: dict = field(default_factory=dict)  # surface -> number of files read
    markers: list = field(default_factory=list)
    line_allow: dict = field(default_factory=dict)  # file -> {line: set(words)}
    coverage_errors: list = field(default_factory=list)  # (file, line, problem): a source not read whole
    skipped: dict = field(default_factory=dict)  # surface -> files skipped as out of scope
    scope: tuple | None = None  # tree-relative path prefixes a tree scan may read ([checker].scope)
    never: tuple = ()  # tree-relative prefixes never read ([checker].never_scan)
    reads: tuple = ()  # tree names whose source patterns this tree reads under its root ([checker].tree_reads)
    surface_of_file: dict = field(default_factory=dict)  # rel -> surface it was read under (Markdown)
    _py: dict | None = None
    _parsed: dict = field(default_factory=dict)  # resolved path -> PyFile, one parse per file
    _locator: object = None

    def rel(self, path: Path) -> str:
        for base, prefix in ((self.root, ""), (self.user_skills, "user_skills/"), (self.t57, "t57/")):
            if base is None:
                continue
            try:
                return prefix + path.resolve().relative_to(base.resolve()).as_posix()
            except ValueError:
                continue
        return path.as_posix()


# ------------------------------------------------------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------------------------------------------------------


def brace_expand(pattern: str) -> list[str]:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    out = []
    for alt in m.group(1).split(","):
        out += brace_expand(pattern[: m.start()] + alt + pattern[m.end() :])
    return out


def _base_for(tree: Tree, prefix: str) -> Path | None:
    if prefix in TREES:
        return tree.root if prefix == tree.name or prefix in tree.reads else None
    if prefix == "user_skills":
        return tree.user_skills
    if prefix == "t57":
        return tree.t57
    return None


def in_scope(tree: Tree, rel: str) -> bool:
    """A tree-relative path the scan may read: under [checker].scope and never under [checker].never_scan."""
    if any(rel == n.rstrip("/") or rel.startswith(n) for n in tree.never):
        return False
    if tree.scope is None:
        return True
    return any(rel == s.rstrip("/") or (s.endswith("/") and rel.startswith(s)) or rel == s for s in tree.scope)


def set_scope(reg: dict, tree: Tree) -> None:
    checker = reg.get("checker", {})
    if "scope" in checker:
        tree.scope = tuple(checker["scope"])
    tree.never = tuple(checker.get("never_scan", ()))
    tree.reads = R.tree_reads(reg, tree.name)


def source_files(reg: dict, surface_id: str, tree: Tree, sources: list | None = None) -> list[Path]:
    """Files a surface reads in this tree, from the registry's [[surface]].sources and exclude patterns (or the
    given `sources` patterns), limited to the tree scope. Out-of-scope files are counted in tree.skipped."""
    surface = next((s for s in reg.get("surface", []) if s["id"] == surface_id), None)
    if surface is None and sources is None:
        return []
    surface = surface or {}
    found: dict = {}
    excludes = []
    for pat in surface.get("exclude", []):
        for p in brace_expand(pat):
            prefix, _, rest = p.partition("/")
            base = _base_for(tree, prefix)
            if base is not None:
                excludes.append((base, rest))
    skipped = 0
    for pat in sources if sources is not None else surface.get("sources", []):
        for p in brace_expand(pat):
            prefix, _, rest = p.partition("/")
            base = _base_for(tree, prefix)
            if base is None or not base.exists():
                continue
            for f in sorted(base.glob(rest)):
                if not f.is_file() or any(part in (".venv", "__pycache__", ".git") for part in f.parts):
                    continue
                if any(
                    f.resolve().is_relative_to(b.resolve())
                    and fnmatch.fnmatch(f.resolve().relative_to(b.resolve()).as_posix(), x)
                    for b, x in excludes
                ):
                    continue
                if prefix in TREES and not in_scope(tree, f.resolve().relative_to(base.resolve()).as_posix()):
                    skipped += 1
                    continue
                found[f.resolve()] = f
    if skipped:
        tree.skipped[surface_id] = tree.skipped.get(surface_id, 0) + skipped
    return [found[k] for k in sorted(found)]


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ------------------------------------------------------------------------------------------------------------------
# Runtime dump
# ------------------------------------------------------------------------------------------------------------------


def find_python(root: Path) -> Path | None:
    for rel in ("scripts/dot_bridge/.venv/Scripts/python.exe", "scripts/dot_bridge/.venv/bin/python"):
        p = root / rel
        if p.exists():
            return p
    return None


def child_env() -> dict:
    """Environment for the dump child: no CLAUDE*, RDV_* or DOT_BRIDGE_* inputs, and an empty profile home."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "RDV_", "DOT_BRIDGE_", "PYTHON"))}
    return env


def run_dump(root: Path, python: Path | None = None) -> tuple[dict, str]:
    python = python or find_python(root)
    if python is None:
        raise ExtractError(f"no venv python under {root}/scripts/dot_bridge/.venv")
    with tempfile.TemporaryDirectory(prefix="naming-dump-") as tmp:
        out = Path(tmp) / "dump.json"
        home = Path(tmp) / "profile-home"
        home.mkdir()
        env = child_env()
        env["CODEX_HOME"] = str(home)
        proc = subprocess.run(
            [str(python), "-I", "-B", str(DUMP_SCRIPT), "--out", str(out)],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        if proc.returncode != 0 or not out.exists():
            raise ExtractError(
                f"runtime dump failed with {python} (exit {proc.returncode}): {proc.stderr.strip()[-400:]}"
            )
        dump = json.loads(out.read_text(encoding="utf-8"))
    pkg = Path(dump.get("package_file", ""))
    src = (root / "scripts/dot_bridge/src").resolve()
    if not pkg.resolve().is_relative_to(src):
        raise ExtractError(f"the venv at {python} imports dot_bridge from {pkg}, not from {src}")
    return dump, f"runtime ({python})"


def load_dump(path: Path) -> dict:
    try:
        dump = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtractError(f"cannot read dump {path}: {exc}") from exc
    if dump.get("schema") != "dot-bridge-naming-dump/1":
        raise ExtractError(f"{path} is not a dot-bridge-naming-dump/1 file")
    return dump


# ------------------------------------------------------------------------------------------------------------------
# Python sources: one parse per file, reused by every Python surface and by the locator
# ------------------------------------------------------------------------------------------------------------------


@dataclass
class PyFile:
    rel: str
    identifiers: list  # (ident, line, symbol)
    comments: list  # (text, line, symbol, comment_only)
    docstrings: list  # (text, line, symbol)
    error_codes: list  # (code, line, symbol)
    headers: list  # (header, line, symbol)
    constants: list  # (text, line)
    arg_sites: list  # (text, line): constants inside argparse calls
    static_help: list  # (text, line, symbol): help=/description=/epilog= constants
    static_opts: list  # (opt, line, symbol): option strings of add_argument
    dict_keys: dict  # NAME -> [(key, line)] for module-level dict literals
    messages: list = field(default_factory=list)  # (text, line, symbol): print/_emit/raise ...Error(...) constants
    json_keys: list = field(default_factory=list)  # (key, line, symbol): dict literal keys, dict(k=), x["k"] = ...
    lease_hits: list = field(default_factory=list)  # (name, line, symbol, how): a worker name holding a lease handle
    const_lines: dict = field(default_factory=dict)  # (text, line) -> ((offset, line), ...) for wrapped constants
    parse_error: tuple | None = None  # (line, message) when the file does not parse
    sites_by_file: set = field(default_factory=set)


ARG_CALLS = {
    "add_argument",
    "add_parser",
    "add_subparsers",
    "add_argument_group",
    "add_mutually_exclusive_group",
    "_add",
    "ArgumentParser",
}
DEFAULT_MESSAGE_CALLS = ("print", "_emit", "error", "exit", "SystemExit")
JSON_KEY = re.compile(r"^[A-Za-z_][\w.-]{0,59}$")


def _const_text(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _const_text(node.left), _const_text(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def _message_text(node) -> str | None:
    """Constant text of a message argument: a string, an f-string with {} for each value, a concatenation of those,
    or the format string of a % or .format() call."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "{}" for p in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _message_text(node.left), _message_text(node.right)
        if a is None and b is None:
            return None
        return (a if a is not None else "{}") + (b if b is not None else "{}")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _message_text(node.left)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _message_text(node.func.value)
    return None


def _call_name(node) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _lease_like(node, handle: re.Pattern) -> str | None:
    """How an expression builds a lease handle (env-<32 hex>), or None."""
    text = _const_text(node)
    if text is not None:
        return "literal" if handle.match(text) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_text(node.left)
        if left is not None and left.startswith("env-"):
            return "'env-' + ..."
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.startswith("env-"):
            return "f'env-{...}'"
    return None


def _string_tokens(src: str) -> list:
    """STRING tokens of a source: (start, end, value) with value the literal's text, for wrapped constants (L1)."""
    out = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.STRING:
                try:
                    value = ast.literal_eval(tok.string)
                except (ValueError, SyntaxError):
                    continue
                if isinstance(value, str):
                    out.append((tok.start, tok.end, value))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return out


def parse_python(path: Path, rel: str, cfg: dict | None = None) -> PyFile:
    cfg = cfg or {}
    message_calls = set(cfg.get("message_calls", DEFAULT_MESSAGE_CALLS))
    lease_names = set(cfg.get("lease_handle_names", ("worker",)))
    handle = re.compile(cfg.get("lease_handle", r"^env-[0-9a-f]{32}$"))
    src = read_text(path)
    pf = PyFile(rel, [], [], [], [], [], [], [], [], [], {})
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        pf.parse_error = (exc.lineno or 1, exc.msg or "syntax error")
        return pf
    pf.identifiers.append((path.stem, 1, "<module>"))
    scopes: list = []  # (start, end, qualname)
    multi: list = []  # Constant nodes that span lines

    def lease(name: str, value, line: int, sym: str) -> None:
        if name in lease_names:
            how = _lease_like(value, handle)
            if how:
                pf.lease_hits.append((name, line, sym, how))

    def visit(node, stack):
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pf.identifiers.append((node.name, node.lineno, ".".join(stack) or "<module>"))
            name = node.name
            scopes.append((node.lineno, getattr(node, "end_lineno", node.lineno), ".".join(stack + [name])))
            doc = ast.get_docstring(node, clean=False)
            if doc and node.body:
                pf.docstrings.append((doc, node.body[0].lineno, ".".join(stack + [name])))
            if not isinstance(node, ast.ClassDef):
                a = node.args
                pos = a.posonlyargs + a.args
                for arg, default in zip(pos[len(pos) - len(a.defaults) :], a.defaults, strict=True):
                    lease(arg.arg, default, arg.lineno, ".".join(stack + [name]))
                for arg, default in zip(a.kwonlyargs, a.kw_defaults, strict=True):
                    if default is not None:
                        lease(arg.arg, default, arg.lineno, ".".join(stack + [name]))
        sym = ".".join(stack + ([name] if name else [])) or "<module>"
        if isinstance(node, ast.arg):
            pf.identifiers.append((node.arg, node.lineno, sym))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            pf.identifiers.append((node.id, node.lineno, sym))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            pf.identifiers.append((node.attr, node.lineno, sym))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            pf.constants.append((node.value, node.lineno))
            if getattr(node, "end_lineno", node.lineno) > node.lineno:
                multi.append(node)
            if HEADER.match(node.value):
                pf.headers.append((node.value, node.lineno, sym))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(t, ast.Name):
                    lease(t.id, node.value, t.lineno, sym)
                elif isinstance(t, ast.Attribute):
                    lease(t.attr, node.value, t.lineno, sym)
                elif isinstance(t, ast.Subscript):
                    key = _const_text(t.slice)
                    if key is not None:
                        lease(key, node.value, t.lineno, sym)
        elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            cname = _call_name(node.exc)
            if ERROR_CLASS.search(cname) or cname == "SystemExit":
                for a in node.exc.args[:1]:
                    text = _message_text(a)
                    if text and " " in text.strip():
                        pf.messages.append((text, a.lineno, sym))
        if isinstance(node, ast.Call):
            fname = _call_name(node)
            for kw in node.keywords:
                text = _const_text(kw.value)
                if kw.arg in ("code", "error_code", "reason") and text is not None and SNAKE.match(text):
                    pf.error_codes.append((text, kw.value.lineno, sym))
                if fname in ARG_CALLS and kw.arg in ("help", "description", "epilog") and text:
                    pf.static_help.append((text, kw.value.lineno, sym))
                if kw.arg:
                    lease(kw.arg, kw.value, kw.value.lineno, sym)
                if fname == "dict" and kw.arg and JSON_KEY.match(kw.arg):
                    pf.json_keys.append((kw.arg, kw.value.lineno, sym))
            if fname in ARG_CALLS:
                for a in list(node.args) + [k.value for k in node.keywords]:
                    text = _const_text(a)
                    if text is not None:
                        pf.arg_sites.append((text, a.lineno))
                if fname == "add_argument":
                    for a in node.args:
                        text = _const_text(a)
                        if text and text.startswith("-"):
                            pf.static_opts.append((text, a.lineno, sym))
                if fname in ("add_parser", "_add") and node.args:
                    text = _const_text(node.args[0])
                    if text:
                        pf.static_opts.append((text, node.args[0].lineno, sym))
            elif fname in message_calls or ERROR_CLASS.search(fname):
                for a in node.args[:1]:
                    text = _message_text(a)
                    if text and " " in text.strip() and re.search(r"[A-Za-z]{2}", text):
                        pf.messages.append((text, a.lineno, sym))
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    if JSON_KEY.match(k.value):
                        pf.json_keys.append((k.value, k.lineno, sym))
                    lease(k.value, v, k.lineno, sym)
                if isinstance(k, ast.Constant) and k.value in ("error_code", "code"):
                    text = _const_text(v)
                    if text is not None and SNAKE.match(text):
                        pf.error_codes.append((text, v.lineno, sym))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            key = _const_text(node.slice)
            if key is not None and JSON_KEY.match(key):
                pf.json_keys.append((key, node.lineno, sym))
        for child in ast.iter_child_nodes(node):
            visit(child, stack + ([name] if name else []))

    module_doc = ast.get_docstring(tree, clean=False)
    if module_doc and tree.body:
        pf.docstrings.append((module_doc, tree.body[0].lineno, "<module>"))
    for stmt in tree.body:
        target = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target = stmt.target.id
        if target and isinstance(getattr(stmt, "value", None), ast.Dict):
            pf.dict_keys[target] = [
                (k.value, k.lineno) for k in stmt.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
    visit(tree, [])
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    pf.constants.append((part.value, node.lineno))
    if multi:
        toks = _string_tokens(src)
        for node in multi:
            a, b = (node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)
            parts, off = [], 0
            for start, end, value in toks:
                if start >= a and end <= b:
                    line = start[0]
                    parts.append((off, line))
                    for k, ch in enumerate(value):
                        if ch == "\n" and k + 1 < len(value):
                            parts.append((off + k + 1, line + value[: k + 1].count("\n")))
                    off += len(value)
            if len({ln for _, ln in parts}) > 1 and off == len(node.value):
                pf.const_lines[(node.value, node.lineno)] = tuple(parts)

    def symbol_at(line: int) -> str:
        best = "<module>"
        best_size = None
        for start, end, qual in scopes:
            if start <= line <= end and (best_size is None or end - start < best_size):
                best, best_size = qual, end - start
        return best

    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                alone = tok.line.strip().startswith("#")
                pf.comments.append((tok.string, tok.start[0], symbol_at(tok.start[0]), alone))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass  # a file ast.parse accepted always tokenizes; this only guards odd encodings
    return pf


def parsed(reg: dict, tree: Tree, path: Path) -> PyFile:
    """One parse per file, shared by every surface that reads Python. A file that does not parse is recorded."""
    key = path.resolve()
    if key not in tree._parsed:
        rel = tree.rel(path)
        pf = parse_python(path, rel, reg.get("checker", {}))
        tree._parsed[key] = pf
        if pf.parse_error:
            tree.coverage_errors.append((rel, pf.parse_error[0], f"Python source does not parse: {pf.parse_error[1]}"))
    return tree._parsed[key]


def python_files(reg: dict, tree: Tree) -> dict:
    """Parsed Python files of the tree's package, keyed by relative path."""
    if tree._py is None:
        set_scope(reg, tree)
        files = source_files(reg, "py_identifier", tree)
        tree._py = {}
        for f in files:
            pf = parsed(reg, tree, f)
            tree._py[pf.rel] = pf
        tree.files["python"] = len(files)
        for rel, pf in tree._py.items():
            for text, line, _sym, alone in pf.comments:
                _note_py_marker(tree, rel, line, text, comment_only=alone)
    return tree._py


def _note_py_marker(tree: Tree, rel: str, line: int, comment: str, comment_only: bool, surface: str = "marker") -> None:
    m = MARKER_PY.search(blank_spans(comment))
    if not m:
        return
    word, reason = m.group(1).lower(), (m.group(2) or "").strip()
    applies = (line, line + 1) if comment_only else (line,)
    tree.markers.append(Marker(rel, line, word, reason, applies, "allow", surface, 0, "" if reason else "no reason"))
    if reason:
        slot = tree.line_allow.setdefault(rel, {})
        for ln in applies:
            slot.setdefault(ln, set()).add(word)


class Locator:
    """Find the file and line of a runtime string among the tree's Python string constants."""

    def __init__(self, pyfiles: dict):
        self.exact: dict = {}
        self.window: dict = {}
        self.sites: dict = {}
        self.lines: dict = {}
        for rel, pf in pyfiles.items():
            for text, line in pf.constants:
                self.exact.setdefault(text, []).append((rel, line))
                words = text.split()
                if len(words) >= 3 and len(text) >= 12:
                    self.window.setdefault(tuple(words[:3]), []).append((text, rel, line))
            for text, line in pf.arg_sites:
                self.sites.setdefault(text, []).append((rel, line))
            for (text, line), parts in pf.const_lines.items():
                self.lines[(text, rel, line)] = parts

    def name(self, text: str) -> tuple[str, int]:
        """An identifier such as an option string: prefer an argparse call site."""
        hits = self.sites.get(text) or self.exact.get(text)
        return hits[0] if hits else ("(runtime)", 0)

    def _pick(self, hits: list, near: str | None) -> tuple[str, int]:
        if near:
            for h in hits:
                if h[0] == near:
                    return h
        return hits[0]

    def text(self, full: str, start: int = 0, end: int = 0, near: str | None = None) -> tuple[str, int]:
        """A help or description string; `start:end` is the span of the finding inside it. An argparse call site
        wins over any other constant with the same text, then a constant in the file `near` (where the option or
        command is declared), so an unrelated duplicate constant elsewhere does not move the finding (red team M6)."""
        hits = self.sites.get(full)
        if hits:
            return self._pick(hits, near)
        hits = self.exact.get(full)
        if hits:
            return self._pick(hits, near)
        words = full.split()
        best = None
        for i in range(len(words) - 2):
            for const, rel, line in self.window.get(tuple(words[i : i + 3]), []):
                pos = full.find(const)
                if pos < 0:
                    continue
                covers = pos <= start and end <= pos + len(const)
                score = (covers, len(const), rel == near)
                if best is None or score > best[0]:
                    best = (score, rel, line)
        if best:
            return best[1], best[2]
        return self.slow(full)

    def line_parts(self, full: str, rel: str, line: int) -> tuple:
        """((offset, line), ...) of a constant written over several physical lines (implicit concatenation)."""
        return self.lines.get((full, rel, line), ())

    def slow(self, full: str) -> tuple[str, int]:
        """Last resort for text assembled at runtime (f-strings, joined fragments): the longest constant of at least
        eight characters that holds the text or is held by it."""
        best = None
        for const, hits in self.exact.items():
            if len(const) < 8:
                continue
            if full in const or const in full:
                score = (full in const, len(const))
                if best is None or score > best[0]:
                    best = (score, hits[0])
        return best[1] if best else ("(runtime)", 0)


def locator(reg: dict, tree: Tree) -> Locator:
    if tree._locator is None:
        tree._locator = Locator(python_files(reg, tree))
    return tree._locator


# ------------------------------------------------------------------------------------------------------------------
# Markdown
# ------------------------------------------------------------------------------------------------------------------

LIST_ITEM = re.compile(r"^\s*([-*+]|\d+[.)])\s+")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def _fence_lines(lines: list[str], ignore: set) -> tuple[set, int | None]:
    """Line numbers inside fences (fence lines included), and the line of a fence that never closes. A closing
    fence uses the opening character, at least as many times, and nothing else on its line (CommonMark)."""
    inside: set = set()
    opened = None  # (line, char, length)
    for i, raw in enumerate(lines, 1):
        m = FENCE.match(raw)
        if opened is None:
            if m and i not in ignore:
                opened = (i, m.group(1)[0], len(m.group(1)))
                inside.add(i)
            continue
        inside.add(i)
        if m and m.group(1)[0] == opened[1] and len(m.group(1)) >= opened[2] and not raw.strip().strip(m.group(1)[0]):
            opened = None
    return inside, (opened[0] if opened else None)


def markdown_units(tree: Tree, path: Path, surface: str) -> list[Unit]:
    rel = tree.rel(path)
    tree.surface_of_file[rel] = surface
    lines = read_text(path).splitlines()
    ignore: set = set()
    fenced, unclosed = _fence_lines(lines, ignore)
    if unclosed is not None:
        # A fence that never closes would hide the rest of the file: report it, then read the file as if that line
        # were text, so drift after it is still checked (red team H3).
        tree.coverage_errors.append(
            (rel, unclosed, f"unclosed code fence: {len(lines) - unclosed} lines after it would not be read")
        )
        ignore.add(unclosed)
        fenced, _again = _fence_lines(lines, ignore)

    # Pair off and on markers first: an off with no on after it is not honoured (red team H2).
    found = []  # (line, kind, word, reason)
    for i, raw_line in enumerate(lines, 1):
        if i in fenced:
            continue
        for m in MARKER_MD.finditer(blank_spans(raw_line)):
            kind = "allow" if m.group(1).startswith("allow") else m.group(1)
            found.append((i, kind, (m.group(2) or "").lower(), (m.group(3) or "").strip()))
    regions: dict = {}  # off line -> on line
    open_off = None
    problems: dict = {}
    for i, kind, _word, reason in found:
        if kind == "off":
            if not reason:
                problems[i] = "no reason"
            elif open_off is not None:
                problems[i] = "off inside an open off"
            else:
                open_off = i
        elif kind == "on":
            if open_off is None:
                problems[i] = "on without off"
            else:
                regions[open_off] = i
                open_off = None
    if open_off is not None:
        problems[open_off] = "unclosed off"
    for i, kind, word, reason in found:
        problem = problems.get(i, "" if reason or kind == "on" else "no reason")
        region = regions[i] - i - 1 if i in regions else 0
        tree.markers.append(Marker(rel, i, word or kind, reason, ("block", i), kind, surface, region, problem))
    skip: set = set()
    for a, b in regions.items():
        skip.update(range(a + 1, b))
    marker_lines = {i for i, *_ in found}
    allow_at: dict = {}
    for i, kind, word, reason in found:
        if kind == "allow" and reason:
            allow_at.setdefault(i, set()).add(word)

    units: list[Unit] = []
    heading = "(top)"
    buf: list = []  # (line_no, text)
    pending_allow: set = set()
    block_allow: frozenset = frozenset()

    def flush():
        nonlocal buf, block_allow
        if not buf:
            return
        text, parts, pos = "", [], 0
        for ln, t in buf:
            t = t.strip()
            if text:
                text += " "
                pos += 1
            parts.append((pos, ln))
            text += t
            pos += len(t)
        if text.strip():
            units.append(Unit(surface, text, rel, buf[0][0], heading, "prose", tuple(parts), block_allow, text))
        buf = []
        block_allow = frozenset()

    for i, raw_line in enumerate(lines, 1):
        if i in fenced:
            flush()
            continue
        pending_allow |= allow_at.get(i, set())
        if i in marker_lines and MARKER_MD.fullmatch(raw_line.strip() or "x"):
            if i in regions:
                flush()
            continue
        if i in skip:
            continue
        stripped = raw_line.strip()
        h = HEADING.match(raw_line)
        if not stripped:
            flush()
            continue
        if h:
            flush()
            heading = h.group(2).strip()
            block_allow = frozenset(pending_allow)
            pending_allow = set()
            buf = [(i, heading)]
            flush()
            continue
        starts_unit = stripped.startswith("|") or LIST_ITEM.match(raw_line) or stripped.startswith(">")
        if starts_unit:
            flush()
        if not buf:
            block_allow = frozenset(pending_allow)
            pending_allow = set()
        buf.append((i, raw_line))
        if stripped.startswith("|"):
            flush()
    flush()
    return units


def mention_units(units: list[Unit]) -> list[Unit]:
    """Code spans of Markdown paragraphs, checked as identifiers (spec section 4.3, mentions)."""
    out = []
    for u in units:
        for m in R.CODE_SPAN.finditer(u.raw or ""):
            name = m.group(0).strip("`").strip()
            if name and " " not in name and len(name) <= 80:
                out.append(Unit(u.surface, name, u.file, u.line_at(m.start()), u.symbol, "mention", (), u.allow))
    return out


def quoted_mentions(u: Unit) -> list[Unit]:
    """Quoted names inside help strings ('name'), checked as identifiers."""
    return [Unit(u.surface, m.group(1), u.file, u.line, u.symbol, "mention") for m in QUOTED_NAME.finditer(u.text)]


# ------------------------------------------------------------------------------------------------------------------
# PowerShell (cg_profile.ps1): a static read; stdlib has no PowerShell parser
# ------------------------------------------------------------------------------------------------------------------

PS_STRING = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"`]|`.)*\"")
PS_MESSAGE = re.compile(r"\b(Write-Host|Write-Warn|Write-Warning|Write-Error|Write-Display|Stop-CannotRun|throw)\b")
PS_FUNCTION = re.compile(r"^\s*function\s+([A-Za-z][\w-]*)")
PS_VARIABLE = re.compile(r"\$(?:(script|global|local|private|env):)?([A-Za-z_][A-Za-z0-9_]*)")
PS_KEYS = re.compile(r"^\s*\$script:(\w*Keys)\s*=\s*@\(")


def _ps_strings(line: str) -> list[str]:
    out = []
    for m in PS_STRING.finditer(line):
        s = m.group(0)
        body = s[1:-1].replace("''", "'") if s[0] == "'" else s[1:-1]
        if body.strip():
            out.append(body)
    return out


def powershell_units(tree: Tree, path: Path) -> list[Unit]:
    rel = tree.rel(path)
    lines = read_text(path).splitlines()
    units: list[Unit] = []
    symbol = "<script>"
    block = None  # name of a multi-line table being read
    in_comment_block = False
    in_param = False
    seen_idents: set = set()
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if in_comment_block:
            if "#>" in line:
                in_comment_block = False
                text = line.split("#>", 1)[0].strip()
            else:
                text = stripped
            if text and not text.startswith("."):
                units.append(Unit("code_comment", text, rel, i, symbol))
            continue
        if stripped.startswith("<#"):
            in_comment_block = "#>" not in stripped
            continue
        fm = PS_FUNCTION.match(line)
        if fm:
            symbol = fm.group(1)
            units.append(Unit("ps_identifier", fm.group(1), rel, i, "<script>", "identifier"))
        if stripped.startswith("#"):
            m = MARKER_PY.search(stripped)
            if m:
                _note_py_marker(tree, rel, i, stripped, comment_only=True)
            else:
                units.append(Unit("code_comment", stripped.lstrip("#").strip(), rel, i, symbol))
            continue
        if " #" in line:
            m = MARKER_PY.search(line)
            if m:
                _note_py_marker(tree, rel, i, line[line.index("#") :], comment_only=False)
        if stripped.startswith("param(") and symbol == "<script>":
            in_param = True
        if in_param:
            for m in re.finditer(r"\]\s*\$([A-Za-z_]\w*)", line):
                units.append(Unit("cli_name", "-" + m.group(1), rel, i, "cg_profile parameters", "identifier"))
            for m in re.finditer(r"ValidateSet\(([^)]*)\)", line):
                for v in _ps_strings(m.group(1)):
                    units.append(Unit("cli_name", v, rel, i, "cg_profile parameters", "identifier"))
            if stripped == ")":
                in_param = False
        if stripped.startswith("$script:CommandMap"):
            block = "map"
        elif stripped.startswith("$script:CommandSpec"):
            block = "spec"
        elif PS_KEYS.match(line):
            block = "keys"
        if block == "map":
            for m in re.finditer(r"'([^']+)'\s*=\s*'[^']*'", line):
                units.append(Unit("cli_name", m.group(1), rel, i, "cg_profile commands", "identifier"))
        elif block == "spec":
            m = re.match(r"\s*'([^']+)'\s*=\s*@\((.*)\)\s*$", line)
            if m:
                parts = _ps_strings(m.group(2))
                units.append(Unit("cli_name", m.group(1), rel, i, "cg_profile commands", "identifier"))
                for part in parts[:2]:
                    units.append(Unit("cli_help", part, rel, i, f"cg_profile {m.group(1)}"))
        elif block == "keys":
            for v in _ps_strings(line):
                units.append(Unit("config_key", v, rel, i, "cg_profile keys", "identifier"))
        if block and (stripped.endswith("}") or (block == "keys" and stripped.endswith(")"))):
            block = None
        if symbol == "Show-Help" and not stripped.startswith("function"):
            for s in _ps_strings(line):
                if s.strip() and not s.startswith("$"):
                    units.append(Unit("cli_help", s.strip(), rel, i, "cg_profile help"))
        elif PS_MESSAGE.search(line):
            tail = line[PS_MESSAGE.search(line).end() :]
            for s in _ps_strings(tail):
                units.append(Unit("cg_profile_text", s, rel, i, symbol))
        for m in PS_VARIABLE.finditer(line):
            if (m.group(1) or "").lower() == "env":
                continue  # $env:NAME is an environment variable, not a PowerShell identifier
            key = (symbol, m.group(2))
            if key not in seen_idents:
                seen_idents.add(key)
                units.append(Unit("ps_identifier", m.group(2), rel, i, symbol, "identifier"))
    return units


# ------------------------------------------------------------------------------------------------------------------
# Units of every surface
# ------------------------------------------------------------------------------------------------------------------


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n+", text) if s.strip()]


def runtime_units(reg: dict, tree: Tree) -> list[Unit]:
    d = tree.dump or {}
    loc = locator(reg, tree)
    units: list[Unit] = []
    seen_help: set = set()

    def help_unit(surface, text, symbol, near=None):
        if not text or (symbol, text) in seen_help:
            return  # a parser's description often repeats its help line in the parent: check it once
        seen_help.add((symbol, text))
        rel, line = loc.text(text, near=near)
        units.append(Unit(surface, text, rel, line, symbol, "prose", loc.line_parts(text, rel, line)))

    def name_unit(surface, text, symbol):
        rel, line = loc.name(text)
        units.append(Unit(surface, text, rel, line, symbol, "identifier"))
        return rel

    for node in d.get("cli", []):
        path = ("dot_bridge " + node["path"]).strip()
        help_unit("cli_help", node.get("description"), path)
        help_unit("cli_help", node.get("epilog"), path + " (epilog)")
        for sub in node.get("subs", []):
            sp = f"{path} {sub['name']}"
            near = name_unit("cli_name", sub["name"], sp)
            for alias in sub.get("aliases", []):
                name_unit("cli_name", alias, sp + " (alias)")
            help_unit("cli_help", sub.get("help"), sp, near)
        for a in node.get("args", []):
            opt = "/".join(a["opts"]) or a["dest"]
            sym = f"{path} {opt}"
            near = None
            for o in a["opts"]:
                rel = name_unit("cli_name", o, sym)
                if near is None and rel != "(runtime)":
                    near = rel
            if not a["opts"]:
                near = name_unit("cli_name", a["dest"], sym)
            for c in a.get("choices") or []:
                if isinstance(c, str):
                    name_unit("cli_name", c, sym + " (choice)")
            if a.get("metavar"):
                name_unit("cli_name", a["metavar"], sym + " (metavar)")
            help_unit("cli_help", a.get("help"), sym, near)
    for tool, rec in sorted(d.get("mcp", {}).items()):
        name_unit("mcp_tool", tool, f"mcp {tool}")
        for desc in rec.get("descriptions", []):
            help_unit("mcp_text", desc, f"mcp {tool}")
        for prop, row in sorted(rec.get("properties", {}).items()):
            leaf = re.split(r"\.|\[\]\.", prop)[-1]
            name_unit("mcp_field", leaf, f"mcp {tool}.{prop}")
            for v in row.get("enum", []):
                name_unit("mcp_field", v, f"mcp {tool}.{prop} (enum)")
            for desc in row.get("descriptions", []):
                help_unit("mcp_text", desc, f"mcp {tool}.{prop}")
    seen: set = set()
    for text in d.get("instructions", {}).values():
        for s in sentences(text):
            if s not in seen:
                seen.add(s)
                help_unit("mcp_text", s, "mcp server instructions")
    errors = d.get("errors", {})
    for table in ("ERROR_CODES", "ERROR_ALIASES", "FAILURES"):
        for code, text in sorted(errors.get(table, {}).items()):
            name_unit("error_code", code, f"{table} {code}")
            if table == "ERROR_ALIASES":
                name_unit("error_code", text, f"{table} {code} (target)")
            else:
                help_unit("mcp_text", text, f"{table} {code} (recovery text)")
    tables = d.get("tables", {})
    for name, row in sorted(tables.get("ENVIRONMENT", {}).items()):
        near = name_unit("env_var", name, "registry.ENVIRONMENT")
        for key in ("purpose", "reader"):
            if isinstance(row, dict) and row.get(key):
                help_unit("table_text", str(row[key]), f"registry.ENVIRONMENT {name} ({key})", near)
    for name, row in sorted(tables.get("FILES", {}).items()):
        near = name_unit("state_path", name, "registry.FILES")
        if isinstance(row, dict) and row.get("purpose"):
            help_unit("table_text", str(row["purpose"]), f"registry.FILES {name} (purpose)", near)
    return units


def static_units(reg: dict, tree: Tree) -> list[Unit]:
    """--static: help= strings, option strings and the module tables read from the source. Symbols start with
    "(static)": such a run is held by its own baseline (baseline-<tree>-static.json), never the runtime one."""
    units: list[Unit] = []
    for rel, pf in python_files(reg, tree).items():
        for text, line, sym in pf.static_help:
            parts = pf.const_lines.get((text, line), ())
            units.append(Unit("cli_help", text, rel, line, f"(static) {sym}", "prose", parts))
        for opt, line, sym in pf.static_opts:
            units.append(Unit("cli_name", opt, rel, line, f"(static) {sym}", "identifier"))
        for table, surface in (
            ("ERROR_CODES", "error_code"),
            ("ERROR_ALIASES", "error_code"),
            ("FAILURES", "error_code"),
            ("ENVIRONMENT", "env_var"),
            ("FILES", "state_path"),
        ):
            for key, line in pf.dict_keys.get(table, []):
                units.append(Unit(surface, key, rel, line, f"{table} {key}", "identifier"))
    tree.notes.append(
        "static fallback (--static): no runtime dump, so MCP surfaces, parser choices, server instructions and the "
        "purposes of the environment and file tables were not read; findings are held by the static baseline"
    )
    return units


def python_units(reg: dict, tree: Tree) -> list[Unit]:
    units: list[Unit] = []
    for rel, pf in python_files(reg, tree).items():
        seen: set = set()
        for ident, line, sym in pf.identifiers:
            if (sym, ident) in seen:
                continue
            seen.add((sym, ident))
            units.append(Unit("py_identifier", ident, rel, line, sym, "identifier"))
        for text, line, sym, _alone in pf.comments:
            body = text.lstrip("#").strip()
            if body and not MARKER_PY.search(blank_spans(text)):
                units.append(Unit("code_comment", body, rel, line, sym))
        for text, line, sym in pf.docstrings:
            lines, pos, joined = [], 0, ""
            for k, part in enumerate(text.splitlines()):
                part = part.strip()
                if not part:
                    continue
                if joined:
                    joined += " "
                    pos += 1
                lines.append((pos, line + k))
                joined += part
                pos += len(part)
            if joined:
                units.append(Unit("code_comment", joined, rel, line, sym, "prose", tuple(lines)))
        seen_codes: set = set()
        for code, line, sym in pf.error_codes:
            if (sym, code) not in seen_codes:
                seen_codes.add((sym, code))
                units.append(Unit("error_code", code, rel, line, sym, "identifier"))
        for header, line, sym in pf.headers:
            units.append(Unit("http_header", header, rel, line, sym, "identifier"))
    return units


def message_units(reg: dict, tree: Tree) -> list[Unit]:
    """cli_message: constant arguments of print, _emit, parser.error, sys.exit, SystemExit and raise ...Error(...)."""
    units: list[Unit] = []
    files = source_files(reg, "cli_message", tree)
    tree.files["cli_message"] = len(files)
    for f in files:
        pf = parsed(reg, tree, f)
        seen: set = set()
        for text, line, sym in pf.messages:
            if (sym, text) in seen:
                continue
            seen.add((sym, text))
            units.append(Unit("cli_message", text, pf.rel, line, sym, "prose", pf.const_lines.get((text, line), ())))
    return units


def py_prose_units(reg: dict, tree: Tree, surface: str, files: list[Path]) -> list[Unit]:
    """A .py source of a prose surface (reference.py, recipes.py, ...): its string constants that hold a space, one
    unit each, located at the constant (red team H5: these were silently skipped)."""
    units: list[Unit] = []
    for f in files:
        pf = parsed(reg, tree, f)
        seen: set = set()
        for text, line in pf.constants:
            if " " not in text.strip() or not re.search(r"[A-Za-z]{2}", text) or (text, line) in seen:
                continue
            seen.add((text, line))
            parts = pf.const_lines.get((text, line), ())
            units.append(Unit(surface, text, pf.rel, line, f"{Path(pf.rel).name} constants", "prose", parts))
    return units


PS_SCRIPT_MESSAGE = re.compile(r"\b(Write-Host|Write-Warning|Write-Error|Write-Output|Write-Verbose|throw)\b")
SH_MESSAGE = re.compile(r"\b(echo|printf|die|warn|fail)\b")


def script_units(reg: dict, tree: Tree) -> list[Unit]:
    """script_text: install and launcher scripts (PowerShell, POSIX shell, cmd). Messages are prose, comments go to
    code_comment, and allow markers in comments are honoured as in Python."""
    units: list[Unit] = []
    files = source_files(reg, "script_text", tree)
    tree.files["script_text"] = len(files)
    for f in files:
        rel = tree.rel(f)
        kind = {".ps1": "ps", ".cmd": "cmd", ".bat": "cmd"}.get(f.suffix.lower(), "sh")
        in_block = False
        for i, line in enumerate(read_text(f).splitlines(), 1):
            stripped = line.strip()
            if kind == "ps" and (in_block or stripped.startswith("<#")):
                in_block = "#>" not in stripped
                body = stripped.lstrip("<#").split("#>")[0].strip()
                if body and not body.startswith("."):
                    units.append(Unit("code_comment", body, rel, i, "<script>"))
                continue
            if kind == "cmd":
                low = stripped.lower()
                if low.startswith(("rem ", "::")):
                    units.append(Unit("code_comment", stripped.split(None, 1)[-1], rel, i, "<script>"))
                elif low.startswith("echo ") and not low.startswith(("echo off", "echo on")):
                    units.append(Unit("script_text", stripped[5:].strip(), rel, i, "<script>"))
                continue
            if stripped.startswith("#"):
                if MARKER_PY.search(blank_spans(stripped)):
                    _note_py_marker(tree, rel, i, stripped, comment_only=True, surface="script_text")
                elif not stripped.startswith("#!"):
                    units.append(Unit("code_comment", stripped.lstrip("#").strip(), rel, i, "<script>"))
                continue
            if " #" in line and MARKER_PY.search(blank_spans(line)):
                _note_py_marker(tree, rel, i, line[line.index(" #") + 1 :], comment_only=False, surface="script_text")
            rx = PS_SCRIPT_MESSAGE if kind == "ps" else SH_MESSAGE
            m = rx.search(line)
            if m:
                for s in _ps_strings(line[m.end() :]):
                    if re.search(r"[A-Za-z]{2}", s):
                        units.append(Unit("script_text", s, rel, i, "<script>"))
    return units


def relay_units(reg: dict, tree: Tree) -> list[Unit]:
    units = []
    files = source_files(reg, "relay_protocol", tree)
    tree.files["relay_protocol"] = len(files)
    for f in files:
        rel = tree.rel(f)
        for i, line in enumerate(read_text(f).splitlines(), 1):
            for m in re.finditer(r"X-Dot-[A-Za-z0-9-]+", line):
                units.append(Unit("relay_protocol", m.group(0), rel, i, "relay headers", "identifier"))
    return units


def json_field_units(reg: dict, tree: Tree) -> list[Unit]:
    """Keys of golden JSON fixtures of read-only commands (tests/fixtures/naming/*.json), and the string keys of
    JSON payloads in the Python sources the json_field surface lists (dict literals, dict(k=...), x["k"] = ...)."""
    units = []
    all_files = source_files(reg, "json_field", tree)
    files = [f for f in all_files if f.suffix == ".json"]
    py = [f for f in all_files if f.suffix == ".py"]
    tree.files["json_field"] = len(files)
    tree.files["json_field_py"] = len(py)

    def walk(obj, rel, path, text_lines):
        if isinstance(obj, dict):
            for k, v in obj.items():
                needle = json.dumps(str(k), ensure_ascii=False) + ":"
                line = next((n for n, t in enumerate(text_lines, 1) if needle in t.replace('": ', '":')), 0)
                units.append(Unit("json_field", str(k), rel, line, path or "(top)", "fixture_key"))
                walk(v, rel, f"{path}.{k}" if path else str(k), text_lines)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, rel, path + "[]", text_lines)

    for f in files:
        text = read_text(f)
        try:
            walk(json.loads(text), tree.rel(f), "", text.splitlines())
        except ValueError:
            tree.coverage_errors.append((tree.rel(f), 1, "golden JSON fixture is not valid JSON"))
    if not files:
        tree.notes.append("json_field: no golden fixtures under scripts/dot_bridge/tests/fixtures/naming yet")
    for f in py:
        pf = parsed(reg, tree, f)
        seen: set = set()
        for key, line, sym in pf.json_keys:
            if (sym, key) not in seen:
                seen.add((sym, key))
                units.append(Unit("json_field", key, pf.rel, line, sym, "identifier"))
    return units


def lease_handle_hits(reg: dict, tree: Tree) -> list:
    """(rel, line, symbol, name, how) for every worker name that holds a lease handle (rule lease_handle_in_worker),
    in the sources the rule lists (code and tests)."""
    rule = next((r for r in reg.get("rule", []) if r.get("id") == "lease_handle_in_worker"), None)
    if rule is None:
        return []
    out = []
    for f in source_files(reg, "py_identifier", tree, sources=rule.get("sources", [])):
        pf = parsed(reg, tree, f)
        out += [(pf.rel, line, sym, name, how) for name, line, sym, how in pf.lease_hits]
    return out


def extract(reg: dict, tree: Tree) -> list[Unit]:
    """Every unit of every surface the registry names for this tree."""
    set_scope(reg, tree)
    units: list[Unit] = []
    units += runtime_units(reg, tree) if tree.dump is not None else static_units(reg, tree)
    units += python_units(reg, tree)
    units += message_units(reg, tree)
    for surface in ("prose", "skill", "design", "registry_doc", "evidence"):
        files = source_files(reg, surface, tree)
        md = [f for f in files if f.suffix in (".md", ".html")]
        py = [f for f in files if f.suffix == ".py"]
        other = [f for f in files if f.suffix not in (".md", ".html", ".py")]
        tree.files[surface] = len(md) + len(py)
        for f in md:
            mu = markdown_units(tree, f, surface)
            units += mu
            units += mention_units(mu)
        units += py_prose_units(reg, tree, surface, py)
        if other:
            tree.notes.append(
                f"{surface}: skipped {len(other)} files of a kind this checker cannot read: "
                + ", ".join(sorted(tree.rel(f) for f in other)[:5])
            )
    ps_files = sorted(
        {f.resolve(): f for s in ("cg_profile_text", "ps_identifier") for f in source_files(reg, s, tree)}.values()
    )
    tree.files["powershell"] = len(ps_files)
    for f in ps_files:
        units += powershell_units(tree, f)
    units += script_units(reg, tree)
    units += relay_units(reg, tree)
    units += json_field_units(reg, tree)
    for u in [u for u in units if u.surface in ("cli_help", "mcp_text", "cg_profile_text") and u.kind == "prose"]:
        units += quoted_mentions(u)
    if tree.skipped:
        tree.notes.append(
            "out of scope (never read): "
            + ", ".join(f"{s}={n}" for s, n in sorted(tree.skipped.items()))
            + " files; scope is [checker].scope"
        )
    return units
