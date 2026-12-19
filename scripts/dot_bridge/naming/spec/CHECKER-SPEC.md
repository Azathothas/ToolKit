# Naming checker specification

Stage: naming round 6 (spec v3). Date: 2026-12-19. This is the spec for the drift-free naming checker. The parts that
exist today as prototypes in `checks/` are marked **built (prototype)**; the rest is the build plan.

## 1. Purpose and placement

- Keep code, help, MCP text, error codes, JSON fields, identifiers, docs, skills and design docs on one vocabulary,
  and keep every feature, fallback and alias inventoried.
- Ships as `scripts/dot_bridge/tools/naming_check.py` with the registry at `scripts/dot_bridge/naming/terms.toml` and
  baselines at `scripts/dot_bridge/naming/baseline-<tree>.json`. The prototypes in this folder are the reference.
- Runs in the docs check and in the `git-sync -Gate` focused checks. No network, no profile writes, no live Dot or
  Codex call. Python runs with `-I` from a neutral folder (a `dot_bridge.py` in Downloads shadows the package, IA 0.2).

## 2. Inputs

| Input | Source | Notes |
| --- | --- | --- |
| Registry | `terms.toml` (schema `dot-bridge-terms/2`, documented at its top) | One per repo; the compute line uses the same file after merge-020 |
| Trees | `[roots]`: released, dogfood, c10a, user_skills, t57 | Each tree is checked with its own baseline |
| Runtime dumps | `checks/dump_cli.py` (parser walk), `checks/dump_tools.py` (MCP listings, FAILURES) run in each tree's venv | Cached per commit id; read-only |
| Code tables | `agent_spec.ERROR_CODES`, `ERROR_ALIASES`, `registry.FAILURES`, `registry.ENVIRONMENT`, `registry.FILES` | Imported, never executed beyond import |
| Output shapes | doc_spec output shapes, `compute/1`, golden JSON fixtures of read-only commands in tests | The only source of `json_field` names |
| cg_profile | PowerShell `Parser::ParseFile` of `cg_profile.ps1` | `$script:CommandMap`, `CommandSpec`, key lists, messages |
| Baselines | `baseline-<tree>.json` | Fingerprints, counts, reasons |

## 3. What it scans, per surface

| Surface | Extraction | Context | Built today |
| --- | --- | --- | --- |
| `cli_name`, `cli_help` | Parser walk: paths, options, aliases, choices, defaults, metavars, help, description, epilog; cg_profile CommandSpec | identifier / prose | dump: yes (`dump_cli.py`); scan: prototype (`scan_help.py`) |
| `mcp_tool`, `mcp_text`, `mcp_field` | `doc_spec.listings()` for every mode and combination; server instructions per tool set | identifier / prose | dump: yes (`dump_tools.py`); scan of descriptions: prototype |
| `error_code` | ERROR_CODES, ERROR_ALIASES, FAILURES, `code=`/`reason=` literals | identifier | planned |
| `json_field` | declared shapes and golden fixtures | identifier | planned (fixtures to add) |
| `py_identifier` | AST: module names, defs, classes, args, stored names and attributes | identifier (tokens) | prototype (`baseline_v2.py`) |
| `ps_identifier` | PowerShell AST variables, functions, parameters | identifier (tokens) | planned |
| `env_var`, `state_path` | `registry.ENVIRONMENT`, `registry.FILES` | identifier | planned |
| `config_key` | cg_profile key lists; config.toml keys the bridge writes; `[dot_bridge.compute]` | identifier | planned |
| `http_header`, `relay_protocol` | string literals `x-dot-bridge-*`, `X-Dot-*` | identifier | planned |
| `code_comment` | Python tokenize comments and docstrings; PowerShell comments | prose (warning) | planned |
| `prose`, `skill` | Markdown paragraphs (joined lines) minus fences, code spans, URLs, paths; README hits mapped to `reference.py`, `recipes.py`, `agent_spec.py` | prose | prototype (`baseline_v2.py`) |
| `cg_profile_text` | string arguments of Write-* , throw, Show-* | prose | planned |
| `design` | t57 design docs and briefs (not results, reports or naming docs) | prose (warning) | planned |
| `registry_doc` | `t57/naming/**` outside code spans, quotes and allow blocks | info | planned |
| `evidence` | ledgers, friction logs, results | info only | planned |

### 3.1 Scope (RT-17)

- **Scanned:** `scripts/dot_bridge/**`, `scripts/cg_profile/**`, the five bridge skills (repo and installed copies)
  and `.tmp/t57/**` design docs. Nothing else in the repo: the whole `docs/` folder is out of scope (357 of 2445 error
  findings sat there in the round 5 run, report-main.txt, for example WSL docs where "VM" and "account" are right).
- **Evidence, info only:** `docs/HISTORY*`, ledgers, friction logs, results, reports, and the naming rounds `r1`-`r5`.
- **Read-only, info only:** the operator's global CLAUDE.md
  (`C:/Users/AjamX/claude-profiles/avalyn/.claude/CLAUDE.md`). Stale names there (`agent_spawn`, `agent_capabilities`,
  `dot-bridge-cloud`) are reported with the replacement lines of RENAME-PLAN.md section 9 (RT-18). The checker never
  writes that file.
- **JSON fields:** golden JSON fixtures of read-only commands are a prerequisite (dependency `golden-fixtures`) of
  every group with `json_field` renames (G02, G04, G08, G09, G15). Until they exist the `json_field` surface reads 0
  files and the inventory check for those groups cannot pass.
- **N5 type tags:** lease handles match `env-[0-9a-f]{32}`. In tests, any stored field, MCP field or parameter named
  `worker` (or any name of a term other than lease) that receives a value of that shape fails. This makes
  `one_term_per_name` mechanical for the lease-versus-worker case (the slot hold `worker` field, RN-0808).
- **Implementation:** these are checker-code and checker-table changes. They belong to the checker worktree
  (`ToolKit-wt\naming`); this spec states the requirement, and r6 `terms.toml` leaves `[roots]`, `[[surface]]` and
  `[[rule]]` scope fields unchanged (CHANGES.md, "checker tables").

## 4. Checks

### 4.1 Registry validation (built: `checks/validate.py`)

Schema and ids (unique across terms and phrases; canonical unique, case-insensitive); owners, kinds, statuses,
relation types; closed `forms` keys; `value_of` resolves to an enum value; form spellings unique per namespace;
`needs_all`, `needs_any`, `needs_free` resolve and the prerequisite graph has no cycle; confusable pairs resolve, no
self or duplicate pair; every banned and retired regex compiles and no pattern appears twice; every `say` id is a term
or phrase, or a `hint` is given; surfaces, roots, dependencies and enforce levels are known; renames have ids that
match their group, known terms, surfaces, statuses and dependencies, paired `from`/`to` (or `split`/`merge`), a
migration on every `state_path` and `config_key` rename, and `approved` on every merge; renamed MCP tools are
`<registered prefix>_<registered action>`; renamed error codes have a registered prefix or are generic; rule `after`
lists and decision `affects` lists point at real renames; a rename target is not already a name today (`[inventory]`
env vars, or another row's old name; RT-07); one setting has one stem across its surfaces (`stem_exception` with a reason
otherwise); no lease class value says Dot (decision D05); every help finding that names a rename target lists that
rename in `requires`, and `requires` ids resolve (RT-16); fallbacks, aliases, commands, upstream literals, shared args
are well formed; every `[commands]` row that starts a turn or a container carries a credits statement; coverage of
round 1 conflicts C1-C55.

**Self-ban** (critique D2, H1): every string the registry prescribes is run through every banned and retired entry on
its surface: canonicals, definitions, phrases, forms, enum values and help, shared argument and shared text templates,
settings, rename targets, command paths and first sentences, and the 115 proposed help texts of
`checks/help_audit.toml`. Any hit is an error. Entries scoped to an old tree (`roots`, `until`) are skipped.

**Docs drift** (`--docs DIR`): every `<!-- generated:NAME -->` section in the naming docs equals `gen_docs.py` output.

### 4.2 Inventory checks (planned; exact set comparisons, no false positives)

Against the runtime dump of the same tree:

1. Every `[enums]` row's `used_by` options exist with exactly the enum's values (minus `planned` and `proposed`
   values; `reserved` and `refused` values must be present).
2. Every `[aliases]` row exists in the dump, `ERROR_ALIASES` or the environment table; every alias found there has a
   row.
3. Every `[fallbacks]` row with status `built` has its setting present (option, environment variable or cg_profile key).
4. Every `[commands]` row with `lines` containing the tree exists; its help starts with the registry sentence once its
   group is applied.
5. Every error code has a registered prefix or a generic name, or is in the baseline.
6. Every bridge-owned environment variable starts with `DOT_BRIDGE_`.

Against the previous commit's dump of the same tree:

7. Capability counts (commands, options, choice values, MCP tools, fallbacks, aliases) never go down, except by a merge
   row with `approved = true`.
8. Every changed name is explained by a rename whose status is `applied` in this commit.

### 4.3 Word checks (prototype: `registry_lib.entry_hits`)

- **Prose context:** remove code spans, URLs and paths; remove every upstream literal (exact, longest first); then
  match the entry's `pattern` on the paragraph. `except` regexes that match the paragraph allow it. Qualifier
  lookbehinds accept space, hyphen and underscore (`(?<!turn[ _-])`), and case-sensitive ones list both cases
  (`(?<![Tt]ailnet[ _-])`).
- **Identifier context:** an identifier equal to an upstream literal is allowed. Otherwise split it into word tokens
  (snake, kebab, camel, Pascal, dots, slashes) and apply the entry's `token` rule: the token sequence matches (last
  token may be plural) unless the token before is in `allow_prev` or the token after is in `allow_next`. Regex
  entries with `check = regex|token` also run on the identifier with literals removed.
- **String literals** that are not registered output are not checked.
- **Mentions** (code font, quoted names in help) are checked as identifiers, and a retired identifier fails there only
  after its rename is applied.

### 4.4 Rules (`[[rule]]` in the registry)

| Rule | Check | Enforce | Built |
| --- | --- | --- | --- |
| `limit_kind` | sentence with a numeric cap or per-scope count names bridge limit or service limit | baseline | prototype in `scan_help.py` |
| `no_account_scope` | no "per account" scope in user text | strict | via retired `account` |
| `credits_statement` | commands that start turns or containers state the credits | after RN-0101 | registry side built |
| `resource_statement` | creates, lists, removes named | review | planned |
| `no_empty_help` | every option, positional and MCP property has help | baseline | prototype (379 entries found) |
| `refused_choice_explained` | refused and reserved values stay offered and say why | baseline | planned |
| `enum_value_case`, `flag_case` | value and flag spelling | baseline | planned |
| `mcp_tool_shape` | registered prefix and action | after RN-0201 | registry side built |
| `error_code_shape` | registered prefix | after RN-0301 | registry side built |
| `one_recovery_text` | one recovery text per code | baseline | planned |
| `env_var_prefix` | bridge-owned prefix | after RN-0705 | planned |
| `shared_arg_help` | parsers use the rendered template | after RN-0101 | planned |
| `shared_text_copies`, `installed_skill_equals_repo` | byte compare after removing the bridge-sha256 marker | baseline | planned |
| `readme_is_generated` | README equals generator output | baseline | exists in the docs check |
| `registry_docs_generated` | naming docs equal `gen_docs.py` output | strict | built (`--docs`) |
| `upstream_in_code_font` | upstream identifiers in code font | review | planned |
| `one_term_per_name` | a name holds one concept | review; lease-handle type tag strict in tests | type-tag check (section 3.1); the rest needs dataflow |

### 4.5 Rename lifecycle

`proposed` -> `confirmed` (operator) -> `applied` (same commit as the code). On `applied`: entries with
`after = [that id]` become strict for the old spelling; the old spelling is absent everywhere except evidence,
migration code and upstream literals; the new spelling is present in the runtime dump; every `requires` dependency is
closed; a state or key rename has its migration and test. `rejected` keeps the row for history.

### 4.6 No-removal checks

Items 2, 3, 7 of section 4.2, plus: a new fallback or alias in the dump with no registry row fails; a `[fallbacks]`
row's `documented` field must point at text that exists (file and line, or a count the grep reproduces).

## 5. Enforcement and severity

| Level | Meaning |
| --- | --- |
| strict | Zero hits allowed now. A fingerprint never excuses a strict hit: the ratchet must fail on any (round 5 passed `no_account_scope` with 15 hits, RT-17). |
| baseline | Existing hits are fingerprinted; a new fingerprint or a higher count fails; the baseline only shrinks. |
| after | Reported as pending until every rename in the entry's `after` list is applied; then strict for the old spelling. |
| review | Reported in diff mode only (lines changed against the merge base), and on help, MCP text and skills; never fails. |
| info | Evidence and registry docs. |

Severity by surface: help, MCP text, error recovery text, skills and shared texts are errors; the generated README is
an error at its source file; design docs and comments are warnings; identifiers follow the entry's enforce level;
evidence is info.

## 6. Baseline and ratchet

- One baseline file per tree. A fingerprint is `sha256(rule or entry id, surface, file, enclosing symbol or heading,
  normalised matched text)`; line numbers are not part of it, so unrelated edits do not churn it.
- `naming_check baseline --shrink` removes entries that no longer match. Adding entries needs
  `--accept ENTRY --reason TEXT`; the reason is written into the file and shows in review.
- When the compute line merges, the merged baseline is the shrink-only union of the two.
- Allow markers (`# naming: allow <word> -- <reason>`, `<!-- naming: allow ... -->`, `<!-- naming: off/on -->`) are
  counted per file and baselined like hits, so a new marker shows in review.
- Today's scale on the released tree (prototype `baseline_v2.py`, `checks/baseline-released-v2.txt`): 963 baseline,
  57 after and 514 review hits over 8,444 unique identifiers and 3,200 paragraphs of the READMEs and repo skills. The
  largest: retired `managed` 205, `account` 117, bare `Codex` 90, bare `backend` 72, `plane` 57, `environment` 53.
  Help strings (all three lines): 150 distinct strings flagged by strict, baseline or after entries
  (`CLI-HELP-AUDIT.md` appendix A), 129 distinct options with no help.

## 7. Command line and exit codes

```
naming_check validate [--docs DIR] [--json]                 registry and generated-doc checks
naming_check scan --tree NAME [--surface S ...] [--diff BASE] [--json]
naming_check inventory --tree NAME [--against PREV_DUMP]    section 4.2
naming_check baseline --tree NAME (--shrink | --accept ENTRY --reason TEXT)
naming_check docs --write DIR                               regenerate the naming docs
```

| Exit | Meaning |
| --- | --- |
| 0 | Clean: no failing finding (warnings, review and info may be printed). |
| 1 | Findings that fail: registry invalid, self-ban hit, doc drift, a new or higher baseline fingerprint, a strict or applied-rename hit, an inventory mismatch, a capability count that went down. |
| 2 | Cannot run: bad arguments, unreadable or unparsable registry, missing venv or dump, a tree path that does not exist. |

`--json` prints one object: `ok`, `counts`, `errors`, `warnings`, and for scans `findings` with entry id, surface,
file, symbol or heading, text, suggested ids.

## 8. How to add a term

1. Add the `[[term]]` (or a `[phrases]` row) with id, canonical, kind, status, definition, owner, `needs_all`,
   `needs_any`, `needs_free`, relations and forms from the closed list. Add `[confusables]` pairs with a reason.
2. If it adds a surface, add `[enums]`, `[settings]`, `[commands]`, `[fallbacks]` or `[aliases]` rows; if it replaces a
   name, add a `[renames]` row in the right group with `requires` and `migration` where needed; add banned entries for
   wrong phrases about it (with `say` ids).
3. `python -I checks/validate.py terms.toml --docs .`: it must print `OK`. Fix every self-ban hit by changing the new
   text, not by weakening a pattern, unless the pattern was wrong (then fix the pattern and rerun).
4. `python -I checks/gen_docs.py terms.toml --write .` and commit registry and docs together.
5. `python -I checks/test_validate.py`, then the tree scans; shrink baselines.

## 9. Tests (built: `checks/test_validate.py`)

32 tests, all passing on 2026-12-19 (run time a few minutes because the self-ban loop runs over 4,385 strings):

| Group | Tests |
| --- | --- |
| Registry valid | registry has no errors; counts (terms, fallbacks, zero self-ban hits) |
| Tokens | identifier splitting; neighbour rules |
| Matching | qualified route forms; upstream literals stripped; code spans are mentions; window case rules |
| Validator catches | self-ban, unresolved `say`, state rename without migration, bad MCP tool shape, unregistered error prefix, unknown confusable, prerequisite cycle, duplicate pattern, merge without `approved`, unknown forms key, missing credits statement, missing coverage |
| Spec v3 checks | rename target already an env var today (RT-07); rename target is another row's old name (RT-07); help finding missing `requires` (RT-16); unknown `requires` id; a G01 text with today's names passes; one setting one stem; no lease class says Dot (D05); Desktop names banned (D03); managed AGENTS.md is not a worker (RT-17); split error codes need registered prefixes (RT-01) |
| Docs | generated section round trip, and drift detection |
| Exit codes | usage error 2, unreadable registry 2, valid registry 0 |

Still to write with the real checker: inventory diff fixtures, baseline fingerprint stability, allow-marker counting,
paragraph matching across wrapped lines, PowerShell AST extraction, JSON golden fixtures, per-parser `{choices}`
rendering, the lease-handle type tag, the strict ratchet failing on fingerprinted hits.

Latest validator output (`python -I checks/validate.py terms.toml --docs .`):

```
terms=143 proposed_or_planned=3 phrases=40 confusable_pairs=103 retired=34 banned=128 rules=19 enums=24
shared_args=15 shared_texts=4 settings=21 upstream_literals=48 renames=182 rename_groups=19 fallbacks=51 aliases=20
commands=31 decisions=15 regexes=183 registry_strings_checked=4385 help_findings=115 help_findings_with_requires=23
self_ban_hits=0
WARN alias gateway --mode dots-only: merge approved
WARN alias cg_profile gateway.mode dots-only: merge approved
WARN alias compute up --config: merge approved
WARN alias cg_profile adopt: merge approved
OK
```

## 10. Files in `checks/`

| File | Role |
| --- | --- |
| `registry_lib.py` | Load, expand surfaces, tokenize, strip prose, match entries, list registry strings |
| `validate.py` | Registry validation, self-ban, docs drift; exit 0, 1, 2 |
| `gen_docs.py` | Generate the registry-derived doc sections; `--write` updates them in place |
| `help_audit.toml` | The 115 judged help findings (current text, proposed text, `requires`) behind CLI-HELP-AUDIT.md section 3 |
| `scan_help.py` | Prototype help scan over parser and MCP dumps (CLI-HELP-AUDIT.md appendix A) |
| `baseline_v2.py` | Prototype context-aware baseline over one tree |
| `baseline-released-v2.txt` | Raw output of `baseline_v2.py` on the released tree, 2026-12-19 |
| `dump_cli.py`, `dump_tools.py` | Read-only extractors run inside a tree's venv (from round 1) |
| `test_validate.py` | The tests above |
