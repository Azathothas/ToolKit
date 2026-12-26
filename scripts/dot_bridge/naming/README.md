# Naming registry and checker

This folder holds the vocabulary of everything Dot and Codex in this repository, and the ratchet that keeps code,
help, MCP text, error codes, docs and skills on it.

| File | What it is |
| --- | --- |
| `terms.toml` | The registry, schema `dot-bridge-terms/2`. The source of truth for terms, banned and retired words, rules, enums, renames, fallbacks and aliases. Its header documents the schema. |
| `help_audit.toml` | The judged help findings and their proposed texts. `validate` runs every proposed text through the registry (self-ban). |
| `baseline-released.json` | Naming debt of the released line (this checkout), held by the ratchet. |
| `baseline-dogfood.json`, `baseline-c10a.json` | Naming debt of the compute line (`compute-dogfood`, `compute-c10a`), held by the ratchet. |
| `baseline-rel020.json` | Naming debt of the 0.2.0 tree (`release/0.2.0`, tree `rel020`): the compute line with main merged, where the G02-G19 renames are applied. |
| `inventory-released.json`, `inventory-dogfood.json`, `inventory-c10a.json`, `inventory-rel020.json` | Every command, alias, option, choice value, MCP tool, property and enum value, error code, environment variable and state path of each line. A name may be renamed; it may never just disappear. |

| `renames-020.json` | Each command, option, tool, field and recorded answer that has a new name in 0.2.0. The checker reads records with older names through it. Written by `scripts/dot_bridge/tools/rename_020.py`. |

The checker is `scripts/dot_bridge/tools/naming_check.py`. It uses only the Python standard library (3.11 or later).
`naming_registry.py`, `naming_extract.py`, `naming_scan.py` and `naming_dump.py` beside it are its parts.

## Run it

Run Python isolated, from any folder. A `dot_bridge.py` in a parent folder cannot shadow anything under `-I`.

```
python -I -B scripts/dot_bridge/tools/naming_check.py validate
python -I -B scripts/dot_bridge/tools/naming_check.py scan
python -I -B scripts/dot_bridge/tools/naming_check.py scan --tree dogfood --root ../ToolKit-wt/dogfood
python -I -B scripts/dot_bridge/tools/naming_check.py scan --show error --report naming-report.txt
```

| Command | What it does |
| --- | --- |
| `validate [--tree T] [--docs DIR] [--json]` | Checks the registry against the inventory of the tree the renames apply to (this checkout's tree unless `--tree` names one: a proposed rename whose target already exists there fails): schema, ids, prerequisites (no cycle), confusable pairs, regexes, renames (migration on every state or config rename, `approved` on every merge, registered MCP and error prefixes), fallbacks, credits statements, coverage of conflicts C1-C55, and the self-ban. `--docs` also checks the generated sections of the naming documents in DIR. |
| `scan` | Scans one tree and applies the ratchet. Only reads (`--report FILE` writes the report). `--tree`, `--root`, `--baseline` pick the tree and its baseline. `--show failing\|error\|pending\|warning\|review\|info\|all\|none` picks what is listed. `--report FILE` also writes the report. `--diff BASE` lists review findings on lines changed since BASE. `--json` prints one object. `--surface S` limits the scan. `--user-skills DIR` adds installed skills and compares them with the repo copies; their error findings are not in the tree baseline, so give such a run its own `--baseline FILE`. `--t57 DIR` adds design documents, evidence and naming documents (warning and info only, never failing, allow markers and broken sources there included; slow: hundreds of evidence files). `--static` reads help and tables from the source with no runtime dump: it sees no MCP text and no parser choices and is held by its own `baseline-<tree>-static.json`. Without a venv, `--python` or `--dump`, and without `--static`, the scan cannot run (exit 2). `--baseline-base REV` picks the merge base the baseline is compared with (default `[checker].tree_baseline_base` of the tree, else `main`; `release/0.2.0` for `rel020`). |
| `baseline --init --reason TEXT` | Writes the first baseline from the current error and pending findings, with the coverage (units per file and surface). Refused if the file exists. |
| `baseline --shrink` | Removes or lowers entries that no longer match. Never adds. Refused on a partial scan (`--surface`, `--static`, `--t57`, `--user-skills`) and when units dropped since the coverage was recorded: then findings were lost, not fixed. |
| `baseline --accept KEY [--all] --reason TEXT` | Adds the current error and pending findings of one fingerprint, or, with `--all`, of a rule id, entry key (`B-...`, `R-...`) or a glob of them. Lists every accepted finding with `file:line`. Never accepts a `strict` or `frozen` rule or `rename_applied`. |
| `baseline --coverage --reason TEXT` | Records the current units per file and surface (accepts a coverage drop, listed). |
| `baseline --rekey --reason TEXT` | Moves entries whose findings changed only heading, symbol or file (same rule, surface, match and count, paired one to one), keeping their reasons. |
| `inventory [--write]` | Compares the tree's capabilities with its inventory file. Anything missing fails unless an applied rename (or an approved merge) explains it. `--write` saves the current inventory; `--inventory FILE` picks another one, for example the released inventory against the compute line before a merge. |
| `dump --out FILE` | Writes the runtime dump of a tree, for `scan --dump FILE`. Exit 1 when a section failed. |
| `fixtures [--write]` | Renders this checkout's CLI and MCP read surfaces over synthetic inputs and compares complete JSON responses with `tests/fixtures/naming/` (trees `released` and `rel020`: each checkout holds the replies of its own code). On the compute line it also renders the compute read commands against one seeded lease that waits for cleanup (`compute status`, `compute reap --dry-run`, `compute guest-up ... status|ident` refusals, MCP `compute_list`, `compute_status`, `compute_reap` dry run); a nonzero exit code is part of the contract (`_fixture.exit_code`). Use `--write` to record reviewed changes. A removed field requires an applied field rename at its original depth, also against the committed copy and the first capture. |
| `docs --write DIR` | Rewrites only the generated sections of the naming documents in DIR. |

Exit codes: 0 clean (warnings, pending, review and info may be printed); 1 failing findings; 2 cannot run (bad
arguments, unreadable registry, baseline or dump, a missing tree, an empty scan scope).

Files are written only when asked: `baseline` (the baseline file), `inventory --write`, `fixtures --write`,
`dump --out FILE`, `scan --report FILE` and `docs --write DIR`. Everything else only reads. No network call, no profile
write, no Dot turn, no Codex turn.

Every `--reason` must be a real reason: at least `[checker].reason_min_chars` (15) characters and `reason_min_words`
(3) words.

## Where the text comes from

- The registry decides what is scanned: each `[[surface]]` lists `sources` patterns per tree (`released`, `dogfood`,
  `c10a`, `user_skills`, `t57`). A tree reads only the patterns of its own name, plus, for a merged tree, the
  patterns of each line in `[checker].tree_reads` under its own root (`rel020` reads `released`, `dogfood` and
  `c10a`: skills and cg_profile as well as the relay sources), and only paths under
  `[checker].scope`: `scripts/dot_bridge`, `scripts/cg_profile`, the five skills (`dot-bridge`, `dot-bridge-cloud`,
  `dot-bridge-operator`, `dot-bridge-remote`, `cg-profile`) and `skills/AGENTS.md`, `skills/CAPABILITIES.md`. The
  repo-wide `docs/` folder is never read. History and evidence files (`[checker].info_paths`, `docs/HISTORY/**`
  among them) are info only wherever they sit. The report counts the files skipped as out of scope.
- `gc_profile`, `cc_profile` and `ag_profile` hold no Dot or Codex text (their only "Dot" is PowerShell
  dot-sourcing), so none of them is a source.
- CLI and MCP surfaces come from a runtime dump. Run `uv sync` in `scripts/dot_bridge` to create its `.venv` directory.
  With that interpreter, `naming_dump.py` builds the parser with `cli._build_parser()`, lists the MCP tools of every tool set
  and mode with `doc_spec.listings()`, renders the server instructions, and copies `ERROR_CODES`, `ERROR_ALIASES`,
  `FAILURES`, `ENVIRONMENT` and `FILES`. It starts no turn and changes nothing. A failing section is reported and the
  others still run.
- With `--static` only: help, description and epilog strings, option strings and the module tables are read from the
  source with `ast`. MCP text, parser choices and server instructions are then not read, the report says so, and the
  run is held by its own baseline. A runtime dump with a failed section is refused (exit 2), never used partly.
- More surfaces: `cli_message` (constant arguments of `print`, `_emit`, `write`, `parser.error`, `sys.exit`,
  `SystemExit` and `raise ...Error(...)`; f-strings keep their constant parts), `json_field` (golden fixtures and the
  string keys of dict literals, `dict(key=...)` and `x["key"] = ...` in the package, minus modules that build
  upstream request bodies), `table_text` (purposes and readers of `registry.ENVIRONMENT` and `registry.FILES`),
  `script_text` (messages of `install.ps1`, `install.sh`, `dot_bridge.ps1`, `dot_bridge.cmd`, `dot_bridge`; their
  comments are `code_comment`). A `.py` source of `prose` (`reference.py`, `recipes.py`, `agent_spec.py`,
  `capabilities.py`) is read as its string constants that hold a space; a source of a kind the checker cannot read is
  named in the notes, never skipped silently.
- Python identifiers, comments, docstrings, `code=` and `reason=` literals and `x-dot-bridge-*` headers come from
  `ast` and `tokenize`. Markdown is read as paragraphs (joined lines), table rows and list items, minus fenced blocks.
  cg_profile is read with a static PowerShell reader: command tables, parameters, `ValidateSet` values, key lists,
  `Show-Help` lines and the strings of `Write-*`, `throw` and `Stop-CannotRun`.
- Every finding carries `file:line`. A runtime string is located among the tree's Python string constants: an argparse
  call site first, then a constant in the file that declares the option or command, so an unrelated duplicate
  constant elsewhere does not move it. A help string written over several physical lines maps each word to its own
  line, so a marker on that line works. One that cannot be located says `(runtime)`.
- Every source is read whole or the loss fails (`extraction_coverage`, strict): an unclosed Markdown fence (the rest
  of the file is then read as text anyway) and a Python file that does not parse. Units per file and per surface are
  recorded in the baseline (`coverage`); a drop of more than `[checker].coverage_drop_share` (20 %) and more than
  `coverage_drop_min` (5) units fails until `baseline --coverage --reason TEXT`.

## Outcomes

| Outcome | When | Fails? |
| --- | --- | --- |
| error | A `strict`, `frozen` or `baseline` entry or rule on help, MCP text, CLI messages, prose, skills, cg_profile messages, scripts or identifiers | `strict`: always. Otherwise yes, unless the baseline holds it |
| warning | The same, on code comments, docstrings, design documents and anything under `--t57` | No |
| pending | An `after` rule or entry whose renames are not applied yet; a code-font mention or quoted name that is a real identifier of the tree a proposed rename will change | Only when it is new or above its baseline count (pending is ratcheted too) |
| review | A `review` entry or rule | No; `--diff BASE` lists those on changed lines |
| info | Evidence and the naming documents | No |

Keys from released response fixtures count toward extraction coverage. Vocabulary findings on those keys are informational because the fixture must reproduce the formatter. An applied JSON field rename fails the scan if the fixture still contains the old key. The `fixtures` check separately verifies the entire response and checks field loss.

An applied rename (`status = "applied"`) turns its `after` rules strict and adds `rename_applied` findings wherever
the old spelling is still present.

A quoted word in help or a code span in Markdown that is not a real identifier of the tree (the runtime dump, the
package AST, the registry forms), or that no proposed rename changes, is checked like any other text: `'account'`
and `` `VM` `` fail.

Levels: `strict` fails on every hit and is never baselined or accepted. `frozen` (today `no_account_scope`) holds its
existing hits in the baseline, but they can never be accepted, added or raised; the entries only shrink.

## Baseline and ratchet

- The renames are postponed, so `rel020` is an advisory tree (`[checker].advisory_trees`): `scan` lists new vocabulary
  findings and coverage drops there and exits 0. Strict rules, baseline integrity, `inventory` and `fixtures` still
  fail. The points below about failing describe the other trees.
- A fingerprint is `sha256(rule, surface, file, symbol or heading, matched text)`. Line numbers are not part of it,
  so unrelated edits do not churn it. A baseline entry holds a count.
- `scan` fails on an error or pending fingerprint the baseline does not hold, or on a count above the baseline.
  Fewer findings fail only through the coverage floor; `baseline --shrink` then records the lower count.
- The baseline is checked on every scan: each entry has every field and a fingerprint that recomputes, its `tree` is
  the scanned tree (else exit 2), and every entry added or raised since the merge base of HEAD and `main` (for
  `rel020`: `release/0.2.0`, `[checker].tree_baseline_base`) has a real
  reason and is not a `strict` or `frozen` rule. Grown entries are listed in the report (all of them in
  `--report FILE`), so a hand edit shows in review.
- A count ratchet cannot see a swap inside one fingerprint: a word removed from one row and added to another row under
  the same heading keeps the count, and passes.
- The round 6 checker re-recorded the baselines for scope, new surfaces, mentions and pending findings.
  The `reason` field in the [released baseline](baseline-released.json) records the date of that run.
  `no_account_scope` is strict on the released tree and frozen on the compute lines.

## Allow markers

- Python or PowerShell: `# naming: allow WORD -- REASON` allows WORD on that line, and on the next line when the
  comment stands alone.
- Markdown: `<!-- naming: allow WORD -- REASON -->` allows WORD in the next paragraph; `<!-- naming: off -- REASON -->`
  and `<!-- naming: on -->` skip what is between them.
- WORD is a retired word (`managed`), an entry key (`B-workspace-1`, `R-route-bare`) or a rule id (`limit_kind`).
- A marker with no reason is not honoured and is reported. Every marker is a finding of `allow_marker`, counted per
  file and word, so a new marker fails until `baseline --accept allow_marker --all --reason TEXT` records why. An off
  region carries its size, so a longer region is a new finding.
- Markers inside code spans and fences are text, not markers. An `off` with no `on` after it, an `on` with no `off`, a
  second `off` inside an open one and a word that is no retired word, entry key or rule id are strict
  `allow_marker_valid` findings; an unclosed `off` is not honoured.
- A `strict` or `frozen` rule honours only a marker that names its own rule id, never a word marker.
- Text is normalised before matching (NFKC, no zero-width characters, no-break spaces as spaces, Latin look-alikes
  inside mixed words), and a word that mixes ASCII with Cyrillic or Greek letters or hides a zero-width character is a
  `mixed_script_word` finding.

## Matching

- Prose: code spans, HTML comments, URLs, link targets, paths and upstream literals are blanked (offsets kept), then
  the entry's pattern runs on the paragraph. An entry's `except` regex allows a match only inside the sentence that
  holds it, never the whole paragraph, so an allowed phrase cannot hide a banned word in another sentence.
- Identifiers: an upstream literal is allowed. Otherwise the identifier is split into word tokens (snake, kebab,
  camel, Pascal, dots, slashes) and the entry's `token` rule applies with its `allow_prev` and `allow_next`.
- Entries with `roots` apply only to those trees, and to a merged tree that continues one of them
  (`[checker].tree_lines`: `rel020` takes the compute-line entries, not the released-only `B-guest-1`).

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
| `upstream_in_code_font` | Upstream identifiers of its fixed list outside code font in Markdown. Review. |
| `upstream_identifier_code_font` | Every identifier-like `[upstream]` literal outside code font in Markdown. Baseline. A multi-word literal ("managed settings") is blanked in prose only when its owner ("Claude Code") is named in the same sentence. |
| `upstream_wrong_pairing` | Known wrong pairings in one sentence: `EnvironmentConfig` with container or lease, `account_id` with member or user. Review. |
| `error_code_case` | Error codes are lower snake case now (the part of `error_code_shape` that need not wait for RN-0301). |
| `lease_handle_in_worker` | N5 type tag: a name, key, keyword or default named `worker` holding a lease handle (`env-<32 hex>`, `'env-' + ...`), in code and tests. |
| `mixed_script_word`, `allow_marker_valid`, `extraction_coverage` | See above. |
| `installed_skill_equals_repo` | With `--user-skills DIR`: installed copies equal the repo skills after removing the bridge-sha256 line. |
| `registry_docs_generated` | `validate --docs DIR`. |
| `readme_is_generated` | Left to the existing docs check (`tests/test_docs.py`). |
| `shared_text_copies` | Not compared yet: every `[shared_texts]` row is proposed and its copies are prose references. |
| `one_term_per_name` | Needs dataflow: review by a person or agent; its worker-holds-a-lease case is `lease_handle_in_worker`. |

Inventory (section 4.2 of the round 4 checker spec): built as `inventory`, by name rather than by count, so a removal
hidden behind an addition still fails. Options a parser shares with its parents are listed under every command path.
A removal is explained only by an applied rename whose `from` names exactly that item within its own kind (no
substring match) and whose `to` spelling is present. Not built yet: the `[enums]`, `[aliases]`, `[fallbacks]` and `[commands]`
presence checks (items 1 to 4), because their rows still use proposed names.

## A rename round on release/0.2.0 (G02-G19)

Each group of `spec/RENAME-PLAN.md` runs on `release/0.2.0` (or a branch cut from it) as tree `rel020`. The checker
detects the tree from the worktree path, the branch `release/0.2.0`, the folder name `rel020` or, under any other name,
from a file only that line has (`[checker].tree_markers`). Clear `CLAUDE*` and `RDV_*` from the environment first.

1. Before editing: `validate`, `scan`, `inventory` and `fixtures` pass on the tree. Note the baseline count.
2. Rename the code, help, docs, skills and tests of the group. In the same commit set `status = "applied"` on each
   `[[renames]]` row of the group in `terms.toml`. From then on `rename_applied` fails wherever the old spelling is
   still present (fixture keys included), the group's `after` rules turn strict, and `inventory` accepts the removal
   of exactly the old names because the new ones are present.
3. `validate --docs scripts/dot_bridge/naming/spec` must print `OK`; regenerate with `docs --write` if only the
   generated tables changed.
4. `inventory` must pass with zero unexplained removals. Then `inventory --write` records the renamed names (the
   committed file is the floor of the next round).
5. `fixtures`: a renamed JSON or MCP field must appear under its new key at the same depth; then `fixtures --write`.
   A field that disappears without an applied rename fails, also against the committed copy and the first capture.
6. `scan` must pass. Then `baseline --shrink` removes the debt the round fixed (never `--init` again). A new finding is
   fixed, not accepted; if one must be held, `baseline --accept FINGERPRINT --reason TEXT` names why, and the round's
   baseline diff shows it against `release/0.2.0`. `--rekey` moves entries whose heading or file changed.
7. Run the checker's tests (`tests/test_naming_check.py`) and ruff on `tools/` before the focused suites of the group.

A group that adds a capability (G19) marks its `kind = "additive"` rows applied once the new names exist in the tree;
`validate` refuses a proposed rename whose target the tree already has.

## Add a term

1. Add the `[[term]]` (or a `[phrases]` row) and its `[confusables]` pairs, and any `[enums]`, `[settings]`,
   `[commands]`, `[fallbacks]`, `[aliases]` or `[renames]` rows it needs.
2. Run `naming_check.py validate`. It must print `OK`. Fix a self-ban hit by changing the new text.
3. Run `naming_check.py scan` on each tree (`rel020` on release/0.2.0). Shrink the baselines when findings went away.

Validate the generated specification with `naming_check.py validate --docs scripts/dot_bridge/naming/spec`. Regenerate it with `naming_check.py docs --write scripts/dot_bridge/naming/spec`.
