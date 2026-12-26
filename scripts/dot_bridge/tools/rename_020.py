# SPDX-License-Identifier: 0BSD
"""Apply the approved 0.2.0 names to one checkout in a single, repeatable step.

    python -I -B tools/rename_020.py check  [--root CHECKOUT]   what would change, and what the map cannot classify
    python -I -B tools/rename_020.py apply  [--root CHECKOUT]   write the change (nothing is written on a failure)
    python -I -B tools/rename_020.py finish [--root CHECKOUT]   format, regenerate documents, inventory and fixtures
    python -I -B tools/rename_020.py table                      the old and new names for users, as Markdown

Start from a clean checkout whose `docs --check` is green. `finish` runs every step with empty home folders. Undo with
`git checkout` and `git clean` of the changed paths, or by dropping the commit.

The names are in rename_020.toml beside this file. Rule kinds, in the order they run:

edit     One place in one file that needs a structural change. Exactly `count` matches, or the text of `done`.
command  A command path (`list` to `dot list`). Applied to command lines in text (after the launcher) and to argument
         vectors in Python (a list, or the arguments of a known command line helper), never to a bare word.
protect  Text that must keep an old name, for example the marker of an older installer.
pattern  A regular expression with enough context to select one meaning of a word, in the named files.
word     A name with a single meaning everywhere. Whole words only.
file     A new file.
move     A folder.
suspect  What must not be left over. Each hit that no `keep` row explains is reported and stops the run.

A second run changes nothing. An edit whose anchor is gone, a pattern that finds nothing at all (neither the old nor
the new text) and an unexplained suspect are failures: the list names the rule, the file and the line.
"""

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tokenize
import tomllib
from fnmatch import fnmatch
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAP = HERE / "rename_020.toml"
HOMES = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")
TEXT = {
    ".py",
    ".go",
    ".md",
    ".in",
    ".ps1",
    ".sh",
    ".cmd",
    ".json",
    ".toml",
    ".jsonl",
    ".txt",
    ".yaml",
    ".yml",
    ".conf",
    "",
}


class Checkout:
    """The files in scope, read once; edits stay in memory until `write`."""

    def __init__(self, root, scope):
        self.root = root
        self.before = {}
        self.edit_only = set(scope["edit_only"])
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            check=True,
            capture_output=True,
        ).stdout.decode("utf-8")
        for name in sorted(set(listed.split("\0")) - {""}):
            inside = any(fnmatch(name, g) for g in scope["include"]) and not any(
                fnmatch(name, g) for g in scope["exclude"]
            )
            if not inside and name not in self.edit_only:
                continue
            path = root / name
            if path.suffix not in TEXT or not path.is_file():
                continue
            try:
                self.before[name] = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue
        self.text = dict(self.before)
        self.notes = {}

    def select(self, globs, skip=()):
        for name in self.text:
            if name in self.edit_only and name not in globs:
                continue
            if any(fnmatch(name, g) for g in globs) and not any(fnmatch(name, g) for g in skip):
                yield name

    def note(self, name, rule, count):
        if count:
            row = self.notes.setdefault(name, {})
            row[rule] = row.get(rule, 0) + count

    def changed(self):
        return [name for name, text in self.text.items() if text != self.before[name]]

    def write(self, moves):
        for name in self.changed():
            (self.root / name).write_bytes(self.text[name].encode("utf-8"))
        for old, new in moves:
            source, target = self.root / old, self.root / new
            if source.is_dir():
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)


def line_of(text, offset):
    return text.count("\n", 0, offset) + 1


def globs(rule, key="files"):
    value = rule.get(key, [])
    return [value] if isinstance(value, str) else value


# ---- the rule kinds -------------------------------------------------------------------------------------------------


def run_edits(tree, rules, failures):
    for rule in rules:
        name = rule["file"]
        text = tree.text.get(name)
        if text is None:
            if not rule.get("optional"):
                failures.append(f"edit {rule['id']}: {name} does not exist")
            continue
        find, to = rule["find"], rule["to"]
        flags = re.M | (re.S if rule.get("dotall") else 0)
        found = list(re.finditer(find, text, flags)) if rule.get("regex") else text.count(find)
        count = len(found) if rule.get("regex") else found
        want = rule.get("count", 1)
        done = rule.get("done")
        if done and (re.search(done, text, flags) if rule.get("regex") else done in text):
            continue
        if count != want:
            if rule.get("optional") and count == 0:
                continue
            failures.append(f"edit {rule['id']}: {name} has {count} matches of the anchor, expected {want}")
            continue
        text = re.sub(find, to, text, flags=flags) if rule.get("regex") else text.replace(find, to)
        tree.text[name] = add_import(text, rule["import"]) if rule.get("import") else text
        tree.note(name, rule["id"], count)


def run_patterns(tree, rules, failures):
    for rule in rules:
        flags = re.M | (re.S if rule.get("dotall") else 0)
        find = re.compile(rule["find"], flags)
        total = 0
        for name in list(tree.select(globs(rule), globs(rule, "skip"))):
            text = tree.text[name]
            if rule.get("unless") and rule["unless"] in text:
                continue
            new, count = replace_within(text, rule.get("within"), find, rule["to"])
            if count and new != text:
                if rule.get("import"):
                    new = add_import(new, rule["import"])
                tree.text[name] = new
                tree.note(name, rule["id"], count)
                total += count
        if total and rule.get("expect", total) != total:
            failures.append(f"pattern {rule['id']}: {total} matches, expected {rule['expect']}")
        if not total and not rule.get("optional"):
            done = rule.get("done")
            if done and any(
                re.search(done, tree.text[n], flags) for n in tree.select(globs(rule), globs(rule, "skip"))
            ):
                continue
            failures.append(f"pattern {rule['id']}: no match in {', '.join(globs(rule))}")


def replace_within(text, region, find, to):
    """Every match, or only those inside the first match of `region`."""
    part = re.search(region, text, re.M | re.S) if region else None
    if not region:
        return find.subn(to, text)
    if not part:
        return text, 0
    new, count = find.subn(to, part[0])
    return text[: part.start()] + new + text[part.end() :], count


def add_import(text, statement):
    """After the last import of the module's head; `ruff --fix` puts it into its sorted place."""
    name = statement.rpartition(" ")[2]
    last = 0
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == name:
            return text
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            break
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any(alias.name == name for alias in node.names):
                return text
            last = node.end_lineno
    lines = text.split("\n")
    if last and lines[last - 1].endswith("# noqa: E402"):
        statement += "  # noqa: E402"  # A file that sets its path before it imports.
    lines.insert(last, statement)
    return "\n".join(lines)


def word_regex(word):
    # `mcp__server__tool` joins names with a double underscore. A hyphenated name must not end inside a longer one.
    edge = "A-Za-z0-9_-" if "-" in word else "A-Za-z0-9_"
    return re.compile(rf"(?:(?<![{edge}])|(?<=__)){re.escape(word)}(?![{edge}])")


class Protected:
    """Text that keeps an old name on purpose. It is out of reach while patterns and words run."""

    def __init__(self, tree, rules, failures):
        self.tree, self.held = tree, []
        for rule in rules:
            # `moved` is the path of the file after the first run.
            name = rule["file"] if rule["file"] in tree.text else rule.get("moved", rule["file"])
            text = tree.text.get(name)
            if text is None:
                failures.append(f"protect: {name} does not exist")
                continue
            find = re.compile(rule["find"], re.M | (re.S if rule.get("dotall") else 0))
            new, count = find.subn(self.hold, text)
            if not count:
                failures.append(f"protect: {name} no longer holds {rule['find']}")
            tree.text[name] = new

    def hold(self, match):
        self.held.append(match[0])
        return f"\ue000{len(self.held) - 1}\ue001"

    def release(self):
        for name, text in self.tree.text.items():
            if "\ue000" in text:
                self.tree.text[name] = re.sub("\ue000(\\d+)\ue001", lambda m: self.held[int(m[1])], text)


def run_words(tree, rules):
    for rule in rules:
        find = word_regex(rule["old"])
        for name in tree.select(globs(rule) or ["*"], globs(rule, "skip")):
            text = tree.text[name]
            if rule["old"] not in text:
                continue
            new, count = find.subn(rule["new"], text)
            if count:
                tree.text[name] = new
                tree.note(name, f"word {rule['old']}", count)


class Commands:
    """Command paths, in the two shapes a command line has: text after the launcher, and an argument vector."""

    def __init__(self, cli, rules):
        self.flags = set(cli["flag_options"])
        self.values = set(cli["value_options"])
        self.launchers = set(cli["launchers"])
        self.callees = set(cli["argv_calls"])
        self.names = cli["argv_names"]
        self.files, self.other = cli["argv_files"], cli["argv_other"]
        self.rules = sorted(((r["old"].split(), r["new"].split()) for r in rules), key=lambda rule: -len(rule[0]))
        self.heads = {old[0] for old, _ in self.rules}
        opt = "|".join(re.escape(o) for o in sorted(self.flags, key=len, reverse=True))
        val = "|".join(re.escape(o) for o in sorted(self.values, key=len, reverse=True))
        word = r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"'`]+)"
        self.prefix = (
            r"(?P<pre>(?<![\w./-])(?:"
            + "|".join(re.escape(x) for x in cli["launchers"])
            + r")(?:\.cmd|\.exe|\.ps1)?['\"]?"
            rf"(?:[ ]+(?:{opt})|[ ]+(?:{val})[= ]+{word})*[ ]+)"
        )

        old = "|".join(" ".join(map(re.escape, words)) for words, _ in self.rules)
        self.line = re.compile(self.prefix + rf"(?P<old>{old})(?![\w-]|\.\w)")
        self.new = {" ".join(words): " ".join(new) for words, new in self.rules}

    def in_text(self, text):
        return self.line.subn(lambda m: m["pre"] + self.new[m["old"]], text)

    def vector(self, elements, direct):
        """The index of the command word in a sequence, or None. `direct`: arguments of a command line helper."""
        i, launched = 0, direct
        while i < len(elements):
            node = elements[i]
            value = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
            if value is None:
                i += 1
                continue
            if value in self.launchers:
                launched, i = True, i + 1
            elif value in self.flags or value.partition("=")[0] in self.values and "=" in value:
                launched, i = launched or value in self.flags, i + 1
            elif value in self.values:
                launched, i = True, i + 2
            elif value.startswith("--"):
                return None  # An option of a command that a spread argument already named.
            elif value.startswith("-"):
                i += 1
            else:
                return (i, launched) if value in self.heads else None
        return None

    def in_python(self, name, text, unknown):
        """Replace command words inside argument vectors; report a vector that looks like one but cannot be named."""
        try:
            module = ast.parse(text)
        except SyntaxError as exc:
            unknown.append(f"{name}:{exc.lineno}: does not parse")
            return text, 0
        parents = {child: node for node in ast.walk(module) for child in ast.iter_child_nodes(node)}
        starts = [0]
        for line in text.split("\n"):
            starts.append(starts[-1] + len(line.encode("utf-8")) + 1)
        raw = text.encode("utf-8")
        edits = {}
        for node in ast.walk(module):
            if isinstance(node, (ast.List, ast.Tuple)):
                elements, direct, certain = node.elts, False, self.is_vector(node, parents)
            elif isinstance(node, ast.Call) and self.callee(node) in self.callees:
                elements, direct, certain = node.args, True, True
            else:
                continue
            hit = self.vector(elements, direct)
            if hit is None or name in self.other:
                continue
            at, launched = hit
            words = [e.value if isinstance(e, ast.Constant) else None for e in elements[at:]]
            for old, new in self.rules:
                if words[: len(old)] != old:
                    continue
                if not (certain or launched):
                    options = any(isinstance(w, str) and w.startswith("--") for w in words)
                    if not options:
                        break
                    if name not in self.files:
                        unknown.append(f"argument vector: {name}:{node.lineno}: {words[:4]}")
                        break
                first, last = elements[at], elements[at + len(old) - 1]
                a = starts[first.lineno - 1] + first.col_offset
                b = starts[last.end_lineno - 1] + last.end_col_offset
                edits[a, b] = ", ".join(json.dumps(w) for w in new).encode("utf-8")
                break
        for (a, b), new in sorted(edits.items(), reverse=True):
            raw = raw[:a] + new + raw[b:]
        return raw.decode("utf-8"), len(edits)

    def callee(self, call):
        f = call.func
        return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None

    def is_vector(self, node, parents):
        """Whether a list literal is a command line because of the place it is used in."""
        up = parents.get(node)
        while isinstance(up, (ast.Starred, ast.BinOp, ast.List, ast.Tuple)):
            up = parents.get(up)
        if isinstance(up, ast.Call):
            return self.callee(up) in self.callees
        if isinstance(up, ast.Assign):
            return any(isinstance(t, ast.Name) and re.fullmatch(self.names, t.id) for t in up.targets)
        return False


def run_commands(tree, cli, rules, unknown):
    if not rules:
        return
    engine = Commands(cli, rules)
    for name in tree.select(["*"], cli.get("skip", [])):
        text, count = tree.text[name], 0
        if any(launcher in text for launcher in engine.launchers):
            text, count = engine.in_text(text)
        if name.endswith(".py"):
            text, more = engine.in_python(name, text, unknown)
            count += more
        tree.text[name] = text
        tree.note(name, "command", count)


def run_suspects(tree, rules, keeps, unknown):
    used = set()
    for rule in rules:
        find = re.compile(rule["find"], re.M)
        for name in tree.select(globs(rule), globs(rule, "skip")):
            text = tree.text[name]
            for match in find.finditer(text):
                start = text.rfind("\n", 0, match.start()) + 1
                end = text.find("\n", match.end())
                line = text[start : end if end >= 0 else len(text)]
                for i, keep in enumerate(keeps):
                    if keep["suspect"] != rule["id"] or not any(fnmatch(name, g) for g in globs(keep)):
                        continue
                    if re.search(keep.get("line", ""), line):
                        used.add(i)
                        break
                else:
                    unknown.append(f"{rule['id']}: {name}:{line_of(text, match.start())}: {line.strip()[:150]}")
    return [k for i, k in enumerate(keeps) if i not in used]


# ---- commands -------------------------------------------------------------------------------------------------------


def load(path):
    return tomllib.loads(path.read_text(encoding="utf-8"))


def transform(root, rules):
    tree = Checkout(root, rules["scope"])
    failures, unknown = [], []
    run_edits(tree, rules.get("edit", []), failures)
    run_commands(tree, rules["cli"], rules.get("command", []), unknown)
    protected = Protected(tree, rules.get("protect", []), failures)
    run_patterns(tree, rules.get("pattern", []), failures)
    run_words(tree, rules.get("word", []))
    protected.release()
    idle = run_suspects(tree, rules.get("suspect", []), rules.get("keep", []), unknown)
    for name in tree.changed():
        if name.endswith(".py"):
            try:
                ast.parse(tree.text[name])
            except SyntaxError as exc:
                failures.append(f"{name}:{exc.lineno}: the result does not parse: {exc.msg}")
    for rule in rules.get("file", []):
        content = (HERE / rule["source"]).read_text(encoding="utf-8") if "source" in rule else rule["text"].lstrip("\n")
        path = root / rule["path"]
        tree.before[rule["path"]] = path.read_text(encoding="utf-8") if path.is_file() else ""
        tree.text[rule["path"]] = content
        tree.note(rule["path"], "new file", int(tree.before[rule["path"]] != content))
    moves = [(m["old"], m["new"]) for m in rules.get("move", []) if (root / m["old"]).is_dir()]
    for old, new in moves:
        if (root / new).exists():
            failures.append(f"move: both {old} and {new} exist")
    return tree, moves, failures, unknown, idle


def report(tree, moves, failures, unknown, idle, verbose):
    changed = tree.changed()
    counts = {}
    for name in changed:
        for rule, count in tree.notes.get(name, {}).items():
            row = counts.setdefault(rule, [0, 0])
            row[0] += count
            row[1] += 1
    if verbose:
        for rule, (count, files) in sorted(counts.items()):
            print(f"  {rule:42} {count:5} in {files} files")
        for keep in idle:
            print(f"  note: keep row matched nothing: {keep['suspect']} {keep['files']} {keep.get('line', '')}")
    print(f"{len(changed)} files change, {sum(c for c, _ in counts.values())} replacements, {len(moves)} folders move")
    for title, rows in (("FAILED RULES", failures), ("NOT CLASSIFIED", unknown)):
        if rows:
            print(f"{title} ({len(rows)})")
            for row in rows:
                print("  " + row)


def python_of(root):
    base = root / "scripts/dot_bridge/.venv"
    for name in ("Scripts/python.exe", "bin/python"):
        if (base / name).is_file():
            return str(base / name)
    raise SystemExit(f"No environment in {base}. Run uv sync --frozen there first.")


def in_block(text):
    """The line numbers inside a string that spans lines. Such a string holds prose or Markdown."""
    lines = set()
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in (tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1)) and token.end[0] > token.start[0]:
            lines.update(range(token.start[0], token.end[0] + 1))
    return lines


def split_long(text, before, limit=120):
    """Break string literals, comments and paragraphs that a longer name pushed over the line limit."""
    out = []
    block = in_block(text)
    kept = {line.strip() for line in before.split("\n") if len(line) > limit}
    for number, line in enumerate(text.split("\n"), 1):
        if line.strip() in kept:
            out.append(line)
            continue
        if len(line) > limit and number in block and not line.lstrip().startswith("|"):
            spaces = (i for i in range(limit, 40, -1) if line[i] == " " and line.count("`", 0, i) % 2 == 0)
            if at := next(spaces, 0):
                indent = " " * (len(line) - len(line.lstrip()))
                out.append(line[:at])
                line = indent + line[at + 1 :]
        while len(line) > limit:
            literal = re.match(
                r"""(\s*)((?:[\w.]+=|"[\w.-]+": |return |\w+ = )?)(f?)"((?:[^"\\]|\\.)*)"([,)]*)$""", line
            )
            comment = re.match(r"(\s*)# (.*)$", line)
            if comment:
                at = line.rfind(" ", len(comment[1]) + 3, limit)
                if at < 0:
                    break
                out.append(line[:at])
                line = f"{comment[1]}# {line[at + 1 :]}"
                continue
            if not literal or literal[2].startswith("return ") or literal[2].endswith(" = "):
                break
            indent, name, prefix, body, tail = literal.groups()
            room = limit - len(indent) - len(name) - len(prefix) - 2
            at = next(
                (
                    i + 1
                    for i in range(min(room, len(body)) - 1, 0, -1)
                    if body[i] == " " and body.count("{", 0, i) == body.count("}", 0, i)
                ),
                0,
            )
            if not at:
                break
            out.append(f'{indent}{name}{prefix}"{body[:at]}"')
            line = f'{indent}{prefix}"{body[at:]}"{tail}'
        out.append(line)
    return "\n".join(out)


def contract(root, stale=False):
    """Record the reviewed bindings again. Runs in the environment of the checkout, after `apply`.

    Only bindings of files that the rename changed may differ: a contract that was stale before stops here."""
    from dot_bridge import doc_audit, doc_spec

    path = root / "scripts/dot_bridge/src/dot_bridge/doc_contract.json"
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    changed = set(changed_files(root))
    stems = {Path(name).stem for name in changed}
    sources = doc_audit.surface()
    foreign = [
        key
        for key in sources.keys() | data["sources"].keys()
        if sources.get(key) != data["sources"].get(key)
        and not key.startswith("registry.")
        and key.rpartition(" ")[0] not in changed
        and key.removeprefix("claim ").partition(".")[0] not in stems
    ]
    spec = doc_spec.extract()
    if stale:
        data["errors"] = sorted(spec.errors)
    elif foreign or sorted(spec.errors) != data["errors"]:
        print("The contract differs for a reason other than the rename:", foreign or "error codes")
        return 1
    count = sum(sources.get(k) != data["sources"].get(k) for k in sources.keys() | data["sources"].keys())
    data["sources"] = sources
    data["options"] = {key: [row[0] for row in command.options] for key, command in spec.cli.items()}
    data["tool_list_bytes"] = {k.replace("/agents", "/workers"): v for k, v in data["tool_list_bytes"].items()}
    path.write_bytes((json.dumps(data, indent=2, sort_keys=True, ensure_ascii="\\u" in raw) + "\n").encode("utf-8"))
    sizes = doc_audit.tool_list_sizes()
    over = [k for k, v in data["tool_list_bytes"].items() if k in sizes and sizes[k] > v]
    print(f"{count} bindings; tools/list bytes " + ", ".join(f"{k} {v}" for k, v in sorted(sizes.items())))
    if over:
        print("Over the byte budget:", over)
    return int(bool(over))


def new_command(rules, line):
    """A recorded `dot_bridge ...` line, or the name of a tool, in the new names."""
    engine = Commands(rules["cli"], rules["command"])
    line, _ = engine.in_text(line)
    line = re.sub(r"compute guest-up (\S+) (up|stop|restart|kill|status|ident)\b", r"compute guest \2 \1", line)
    for word in rules["word"]:
        line = word_regex(word["old"]).sub(word["new"], line)
    return line


def record(root, **parts):
    """The table that tools/naming_check.py and its tests read to compare older records with the new names."""
    path = root / "scripts/dot_bridge/naming/renames-020.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    path.write_text(json.dumps(data | parts, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def capabilities(root, rules):
    """Prove that the rename removed nothing, then record the new inventory.

    Each command, option, choice, tool, argument, error code, variable and state path of the committed inventory must be
    there now, under its old name or under the one that the map gives it."""
    path = root / "scripts/dot_bridge/naming/inventory-rel020.json"
    old = json.loads(at_head(root, path))["items"]
    argv = [sys.executable, "-I", "-B", str(root / "scripts/dot_bridge/tools/naming_check.py")]
    subprocess.run([*argv, "inventory", "--write"], check=True, stdout=subprocess.DEVNULL, cwd=root)
    new = {kind: set(items) for kind, items in json.loads(path.read_text(encoding="utf-8"))["items"].items()}
    table = rules["capabilities"]
    paths = {r["old"]: r["new"] for r in rules["command"]} | table["commands"]
    tools = {w["old"]: w["new"] for w in rules["word"]}
    lost, renamed = [], 0

    def command(item):
        words = item.replace(" (alias)", "").split()
        for size in range(len(words), 0, -1):
            if (head := " ".join(words[:size])) in paths:
                return " ".join([paths[head], *words[size:]])
        return " ".join(words)

    def option(item):
        head, _, value = item.partition("=")
        *path, flag = head.split()
        item = " ".join(filter(None, (command(" ".join(path)), flag))) + ("=" + value if value else "")
        # An option entry has no value, a choice entry has one: both are named by the longest key of the table.
        for old, new in sorted(table["options"].items(), key=lambda row: -len(row[0])):
            if item == old or item.startswith(old + "="):
                return new + item[len(old) :]
        return item

    def tool(item):
        name, dot, rest = item.partition(".")
        item = tools.get(name, name) + dot + rest
        for old, new in table["properties"].items():
            if item == old or item.startswith((old + "=", old + "[")):
                return new + item[len(old) :]
        return item

    how = dict(commands=command, options=option, choices=option)
    how.update(dict.fromkeys(("mcp_tools", "mcp_properties", "mcp_enum_values"), tool))
    for kind, items in old.items():
        for item in items:
            target = how.get(kind, str)(item)
            if target in new[kind] or item in new[kind]:
                renamed += target != item
            elif target not in table["gone"]:
                lost.append(f"{kind}: {item} (expected as {target})")
    # The inventories of the earlier lines keep the old names. This table compares them with the new one.
    moved = {}
    for name in ("released", "dogfood", "c10a", "rel020"):
        text = at_head(root, path.with_name(f"inventory-{name}.json"))
        for kind, items in json.loads(text)["items"].items() if text else ():
            for item in items:
                target = how.get(kind, str)(item)
                if target != item and item not in new[kind]:
                    moved.setdefault(kind, {})[item] = "" if target in table["gone"] else target
    record(root, capabilities=moved)
    print(f"{sum(map(len, old.values()))} capabilities before, {renamed} renamed, {len(lost)} lost")
    print("\n".join(lost[:40]))
    return int(bool(lost))


def fixtures(root, rules):
    """Move the recorded answers to their new names and record them again. The checker compares every field."""
    folder = root / "scripts/dot_bridge/tests/fixtures/naming"
    names = {w["old"]: w["new"] for w in rules["word"]} | rules["recorded"]["names"]
    table = dict(rules["recorded"], names=names, fixtures={})
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--name-only", "HEAD", folder.relative_to(root).as_posix() + "/"],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.splitlines()
    for name in listed:
        path = root / name
        line = json.loads(at_head(root, path))["_fixture"]["command"]
        new = new_command(rules, line)
        if new != line:
            slug = re.sub(r"[^a-z0-9]+", "-", new.removeprefix("dot_bridge ").removesuffix(" --json")).strip("-")
            slug = slug if new.startswith("dot_bridge ") else new
            table["fixtures"][re.sub(r"env-\d{32}", "*", path.stem)] = re.sub(r"env-\d{32}", "*", slug)
            path.unlink(missing_ok=True)
    record(root, **table)
    argv = [sys.executable, "-I", "-B", str(root / "scripts/dot_bridge/tools/naming_check.py"), "fixtures", "--write"]
    result = subprocess.run(argv, capture_output=True, encoding="utf-8", cwd=root)
    print(f"{len(table['fixtures'])} renamed; " + (result.stdout + result.stderr).strip()[-3000:])
    return result.returncode


def at_head(root, path):
    """The committed text of a file, or nothing for a new one."""
    argv = ["git", "-C", str(root), "show", f"HEAD:{path.relative_to(root).as_posix()}"]
    return subprocess.run(argv, capture_output=True).stdout.decode("utf-8")


def lint(root, files):
    """Findings of the project's linter on lines that the rename wrote. Older findings are not this step's business."""
    argv = [python_of(root), "-m", "ruff", "check", "--output-format", "json", *map(str, files)]
    result = subprocess.run(argv, cwd=root / "scripts/dot_bridge", capture_output=True, encoding="utf-8")
    new = []
    for row in json.loads(result.stdout or "[]"):
        path = Path(row["filename"])
        lines = path.read_text(encoding="utf-8").split("\n")
        line = lines[row["location"]["row"] - 1].strip().strip('"')
        if not line or line not in at_head(root, path):
            new.append(f"{path.relative_to(root).as_posix()}:{row['location']['row']}: {row['code']} {row['message']}")
    print("\n".join(new) or "no new findings")
    return int(bool(new))


def changed_files(root):
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames"],
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    return [row[3:] for row in status.split("\0") if row]


def finish(root, rules):
    """The steps after `apply`, each with its time. Every command is the project's own tool."""
    home = root / "scripts/dot_bridge"
    python = python_of(root)
    files = [root / name for name in changed_files(root) if name.endswith(".py")]
    files = [str(f) for f in files if f.is_file() and home in f.parents]
    ruff = [python, "-m", "ruff"]
    subprocess.run([*ruff, "check", "--fix", "--quiet", "--select", "I", *files], cwd=home)
    subprocess.run([*ruff, "format", "--quiet", *files], cwd=home)
    for path in map(Path, files):
        text = path.read_bytes().decode("utf-8")
        if (new := split_long(text, at_head(root, path))) != text:
            path.write_bytes(new.encode("utf-8"))
    steps = [
        ["format", [*ruff, "format", "--quiet", *files]],
        ["lint", [python, str(Path(__file__).resolve()), "lint", "--root", str(root)]],
        ["contract", [python, str(Path(__file__).resolve()), "contract", "--root", str(root)]],
        *([name, [python, *argv]] for name, argv in rules["finish"]["steps"]),
        ["capabilities", [python, str(Path(__file__).resolve()), "capabilities", "--root", str(root)]],
        ["fixtures", [python, str(Path(__file__).resolve()), "fixtures", "--root", str(root)]],
    ]
    bad = []
    for name, argv in steps:
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="rename-020-", ignore_cleanup_errors=True) as empty:
            # The package reads its profile from these. No step may see the profile of the person who runs this.
            env = {**os.environ, **dict.fromkeys(HOMES, empty), "PYTHONUTF8": "1"}
            result = subprocess.run(argv, cwd=home, capture_output=True, encoding="utf-8", errors="replace", env=env)
        print(f"{name:12} exit {result.returncode}  {time.monotonic() - started:6.1f} s")
        if name in ("contract", "capabilities", "fixtures") and not result.returncode:
            print("             " + result.stdout.strip().replace("\n", "\n             "))
        if result.returncode:
            bad.append(name)
            print("\n".join((result.stdout + result.stderr).strip().splitlines()[-25:]))
    return bool(bad)


def user_table(rules):
    out = []
    for group in rules["group"]:
        rows = [r for kind in ("name",) for r in rules.get(kind, []) if r["group"] == group["id"]]
        if not rows:
            continue
        out += [f"### {group['title']}", "", "| Until 0.1.x | From 0.2.0 | Note |", "| --- | --- | --- |"]
        cells = ([f"`{r['old']}`", f"`{r['new']}`", r.get("note", "")] for r in rows)
        out += ["| " + " | ".join(c.replace("|", "\\|") for c in row) + " |" for row in cells]
        out.append("")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument(
        "action", choices=("check", "apply", "finish", "lint", "contract", "capabilities", "fixtures", "table")
    )
    parser.add_argument("--root", type=Path, default=HERE.parents[2], help="Checkout to change (default: this one).")
    parser.add_argument("--map", type=Path, default=MAP)
    parser.add_argument("--stale", action="store_true", help="contract: accept a contract that was stale before.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Count the replacements of each rule.")
    args = parser.parse_args(argv)
    rules = load(args.map)
    if args.action == "table":
        sys.stdout.write(user_table(rules))
        return 0
    root = args.root.resolve()
    if args.action == "lint":
        return lint(
            root, [root / name for name in changed_files(root) if name.endswith(".py") and (root / name).is_file()]
        )
    if args.action in ("capabilities", "fixtures"):
        return globals()[args.action](root, rules)
    if args.action == "contract":
        return contract(root, args.stale)
    if args.action == "finish":
        return int(finish(root, rules))
    tree, moves, failures, unknown, idle = transform(root, rules)
    report(tree, moves, failures, unknown, idle, args.verbose)
    if failures or unknown:
        print("Nothing was written. Add a rule or a keep row to rename_020.toml for each line above.")
        return 1
    if args.action == "apply":
        tree.write(moves)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
