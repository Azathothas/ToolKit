# Naming registry and checker

This folder holds the vocabulary of everything Dot and Codex in this repository, and the ratchet that keeps code,
help, MCP text, error codes, docs and skills on it.

| File | What it is |
| --- | --- |
| `terms.toml` | The registry, schema `dot-bridge-terms/2`. The source of truth for terms, banned and retired words, rules, enums, renames, fallbacks and aliases. Its header documents the schema. |
| `help_audit.toml` | The judged help findings and their proposed texts. `validate` runs every proposed text through the registry (self-ban). |
| `baseline-released.json` | Naming debt of the released line (this checkout), held by the ratchet. |
| `baseline-dogfood.json` | Naming debt of the compute line (`compute-dogfood`), held by the ratchet. |
| `inventory-released.json`, `inventory-dogfood.json` | Every command, alias, option, choice value, MCP tool, property and enum value, error code, environment variable and state path of each line. A name may be renamed; it may never just disappear. |

The checker is `scripts/dot_bridge/tools/naming_check.py`. It uses only the Python standard library (3.11 or later).
`naming_registry.py`, `naming_extract.py`, `naming_scan.py` and `naming_dump.py` beside it are its parts.

## Run it

Run Python isolated, from any folder. A `dot_bridge.py` in a parent folder cannot shadow anything under `-I`.

```
python -I -B scripts/dot_bridge/tools/naming_check.py validate
python -I -B scripts/dot_bridge/tools/naming_check.py scan
python -I -B scripts/dot_bridge/tools/naming_check.py scan --tree dogfood --root C:/Users/AjamX/Downloads/ToolKit-wt/dogfood
python -I -B scripts/dot_bridge/tools/naming_check.py scan --show error --report naming-report.txt
```

| Command | What it does |
| --- | --- |
| `validate [--docs DIR] [--json]` | Checks the registry: schema, ids, prerequisites (no cycle), confusable pairs, regexes, renames (migration on every state or config rename, `approved` on every merge, registered MCP and error prefixes), fallbacks, credits statements, coverage of conflicts C1-C55, and the self-ban. `--docs` also checks the generated sections of the naming documents in DIR. |
| `scan` | Scans one tree and applies the ratchet. `--tree`, `--root`, `--baseline` pick the tree and its baseline. `--show failing\|error\|pending\|warning\|review\|info\|all\|none` picks what is listed. `--report FILE` also writes the report. `--diff BASE` lists review findings on lines changed since BASE. `--json` prints one object. `--surface S` limits the scan. `--user-skills DIR` adds installed skills and compares them with the repo copies; their error findings are not in the tree baseline, so give such a run its own `--baseline FILE`. `--t57 DIR` adds design documents, evidence and naming documents (warning and info only; slow: hundreds of evidence files). |
| `baseline --init --reason TEXT` | Writes the first baseline from the current error findings. Refused if the file exists. |
| `baseline --shrink` | Removes or lowers entries that no longer match. Never adds. |
| `baseline --accept KEY --reason TEXT` | Adds the current error findings of one rule id, entry key (`B-...`, `R-...`) or fingerprint, with the reason written into the file. |
| `inventory [--write]` | Compares the tree's capabilities with its inventory file. Anything missing fails unless an applied rename (or an approved merge) explains it. `--write` saves the current inventory; `--inventory FILE` picks another one, for example the released inventory against the compute line before a merge. |
| `dump --out FILE` | Writes the runtime dump of a tree, for `scan --dump FILE`. |
| `docs --write DIR` | Rewrites only the generated sections of the naming documents in DIR. |

Exit codes: 0 clean (warnings, pending, review and info may be printed); 1 failing findings; 2 cannot run (bad
arguments, unreadable registry, baseline or dump, a missing tree, an empty scan scope).

Read-only, except `baseline` (writes the baseline file) and `docs --write`. No network call, no profile write, no Dot
turn, no Codex turn.

## Where the text comes from

- The registry decides what is scanned: each `[[surface]]` lists `sources` patterns per tree (`released`, `dogfood`,
  `c10a`, `user_skills`, `t57`). A tree reads only the patterns of its own name.
- CLI and MCP surfaces come from a runtime dump. `naming_dump.py` runs with the tree's own interpreter
  (`scripts/dot_bridge/.venv`), builds the parser with `cli._build_parser()`, lists the MCP tools of every tool set
  and mode with `doc_spec.listings()`, renders the server instructions, and copies `ERROR_CODES`, `ERROR_ALIASES`,
  `FAILURES`, `ENVIRONMENT` and `FILES`. It starts no turn and changes nothing. A failing section is reported and the
  others still run.
- Fallback when a tree has no venv, or with `--static`: help, description and epilog strings, option strings and the
  module tables are read from the source with `ast`. MCP text, parser choices and server instructions are then not
  read, and the report says so.
- Python identifiers, comments, docstrings, `code=` and `reason=` literals and `x-dot-bridge-*` headers come from
  `ast` and `tokenize`. Markdown is read as paragraphs (joined lines), table rows and list items, minus fenced blocks.
  cg_profile is read with a static PowerShell reader: command tables, parameters, `ValidateSet` values, key lists,
  `Show-Help` lines and the strings of `Write-*`, `throw` and `Stop-CannotRun`.
- Every finding carries `file:line`. A runtime string is located among the tree's Python string constants; one that
  cannot be located says `(runtime)`.

## Outcomes

| Outcome | When | Fails? |
| --- | --- | --- |
| error | A `strict` or `baseline` entry or rule on help, MCP text, prose, skills, cg_profile messages or identifiers | Yes, unless the baseline holds it |
| warning | The same, on code comments, docstrings and design documents | No |
| pending | An `after` rule or entry whose renames are not applied yet; a code-font mention of an identifier in prose or a quoted name in help | No, until the rename is applied |
| review | A `review` entry or rule | No; `--diff BASE` lists those on changed lines |
| info | Evidence and the naming documents | No |

An applied rename (`status = "applied"`) turns its `after` rules strict and adds `rename_applied` findings wherever
the old spelling is still present.

## Baseline and ratchet

- A fingerprint is `sha256(rule, surface, file, symbol or heading, matched text)`. Line numbers are not part of it,
  so unrelated edits do not churn it. A baseline entry holds a count.
- `scan` fails on a fingerprint the baseline does not hold, or on a count above the baseline. Fewer findings never
  fail; `baseline --shrink` then records the lower count.
- The first baselines hold every error finding of 2026-12-19, including the few hits of `strict` entries
  (`no_account_scope`), so the gate starts green and new drift fails. Strict debt is listed like the rest.

## Allow markers

- Python or PowerShell: `# naming: allow WORD -- REASON` allows WORD on that line, and on the next line when the
  comment stands alone.
- Markdown: `<!-- naming: allow WORD -- REASON -->` allows WORD in the next paragraph; `<!-- naming: off -- REASON -->`
  and `<!-- naming: on -->` skip what is between them.
- WORD is a retired word (`managed`), an entry key (`B-workspace-1`, `R-route-bare`) or a rule id (`limit_kind`).
- A marker with no reason is not honoured and is reported. Every marker is a finding of `allow_marker`, counted per
  file and word, so a new marker fails until `baseline --accept allow_marker --reason TEXT` records why.

## Matching

- Prose: code spans, HTML comments, URLs, link targets, paths and upstream literals are blanked (offsets kept), then
  the entry's pattern runs on the paragraph. An entry's `except` regex allows a match only inside the sentence that
  holds it, never the whole paragraph, so an allowed phrase cannot hide a banned word in another sentence.
- Identifiers: an upstream literal is allowed. Otherwise the identifier is split into word tokens (snake, kebab,
  camel, Pascal, dots, slashes) and the entry's `token` rule applies with its `allow_prev` and `allow_next`.
- Entries with `roots` apply only to those trees.

## Rules

| Rule | How it is checked here |
| --- | --- |
| `limit_kind` | Per sentence: a cap or per-scope count without "bridge limit" or "service limit". |
| `no_account_scope` | Pattern on prose. |
| `credits_statement` | `[commands]` rows that start a turn or a container, found by their `today` path in the dump. Pending until RN-0101. |
| `resource_statement` | Help of a `[commands]` row with `creates` names each resource. Review. |
| `no_empty_help` | Options, positionals and MCP properties with no help. |
| `refused_choice_explained` | An offered choice that an `[enums]` row marks refused or reserved (also under its pre-rename spelling) needs "refused" or "reserved" in the option help. |
| `enum_value_case`, `flag_case` | Choice values, MCP enum values and long options. |
| `mcp_tool_shape`, `error_code_shape`, `env_var_prefix` | Registered prefixes and actions. Pending until RN-0201, RN-0301, RN-0705. |
| `one_recovery_text` | Codes in both `ERROR_CODES` and `FAILURES` with different text. |
| `shared_arg_help` | Options named by `[[shared_arg]]` whose help does not follow the template. Pending until RN-0101. |
| `upstream_in_code_font` | Upstream identifiers outside code font in Markdown. Review. |
| `installed_skill_equals_repo` | With `--user-skills DIR`: installed copies equal the repo skills after removing the bridge-sha256 line. |
| `registry_docs_generated` | `validate --docs DIR`. |
| `readme_is_generated` | Left to the existing docs check (`tests/test_docs.py`). |
| `shared_text_copies` | Not compared yet: every `[shared_texts]` row is proposed and its copies are prose references. |
| `one_term_per_name` | Not mechanized: it needs dataflow. Review by a person or agent. |

Inventory (section 4.2 of the round 4 checker spec): built as `inventory`, by name rather than by count, so a removal
hidden behind an addition still fails. Not built yet: the `[enums]`, `[aliases]`, `[fallbacks]` and `[commands]`
presence checks (items 1 to 4), because their rows still use proposed names.

## Add a term

1. Add the `[[term]]` (or a `[phrases]` row) and its `[confusables]` pairs, and any `[enums]`, `[settings]`,
   `[commands]`, `[fallbacks]`, `[aliases]` or `[renames]` rows it needs.
2. Run `naming_check.py validate`. It must print `OK`. Fix a self-ban hit by changing the new text.
3. Run `naming_check.py scan` on each tree. Shrink the baselines when findings went away.
