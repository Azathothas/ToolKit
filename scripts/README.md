# scripts

The probe, the checks, and the helpers a project inherits.

| directory | what is in it |
| --- | --- |
| [`doctor/`](doctor/) | ⭐ the environment probe. Two implementations, one schema. Every project keeps this. |
| [`common/`](common/) | the checks and the helpers, and one configuration file a helper installs. ⛔ Every CHECK has a POSIX sh implementation AND a PowerShell twin; a helper and a data file have neither and the twins table below says why. |
| [`cc_profile/`](cc_profile/README.md) | the Claude desktop app as isolated profiles, one per account, with its own suite. A Windows helper, not a check |
| [`ag_profile/`](ag_profile/README.md) | the Antigravity desktop app as isolated profiles, one per Google account, with its own suite. A Windows helper, not a check |
| [`cg_profile/`](cg_profile/README.md) | the ChatGPT/Codex desktop app (`OpenAI.Codex`) as isolated profiles, one per account, with its own suite. A Windows helper, not a check |
| [`dot_bridge/`](dot_bridge/README.md) | a local gateway and MCP server that gives Codex, Claude Code or any OpenAI-compatible client a real GPT worker for each conversation on ChatGPT Dot quota, with route and fallback details. Check server evidence for model, effort and window when available. It also has Codex Cloud subagents, private cloud containers, a usage and cost report, a backend contract canary, local `exec-server` recording, worker and full MCP tool sets, CLI, watch/relay, opt-in HTTP gateway and ACP, with its own pytest suite. A Python helper run through uv, not a check |
| [`stormwatch/`](stormwatch/README.md) | a resident watchdog for what keeps Microsoft Defender busy, with its own suite. A Windows helper, not a check |
| [`gc_profile/`](gc_profile/README.md) | Google Colab runtimes from the command line, one isolated profile per account, with its own pytest suite. A Python helper run through uv, not a check |
| [`../tools/windows/wsl-toolkit/`](../tools/windows/wsl-toolkit/README.md) | the native Windows product, in Go. ⛔ Not a script, so nothing in this file's check contract applies to it; [`common/check-go.sh`](common/) is what the gate runs over it. |
| [`../LICENSES/`](../LICENSES/README.md) | the SPDX texts [`common/fill-license.sh`](common/) reads. ⛔ Not scripts, and four of them must never be edited. |

---

## ⭐ The rules are ONE program, and it is not shell

⭐ **[`../tools/check/`](../tools/check/) holds every rule this repository
enforces over its own tree.** One binary, one tree walk, native on either host.
`common/check-*.sh` and their `.ps1` twins are wrappers around one named check of
it.

⛔ **A POSIX sh check cannot be assumed to run on Windows**, which is why the
rules are not shell. From a native PowerShell session with Git Bash NOT on
`PATH`, on a Windows 11 machine:

| tool a shell check needs | native PowerShell resolves it to |
| --- | --- |
| `sed` | ⛔ nothing. Not installed. |
| `sort` | ⚠ PowerShell's own `Sort-Object` alias, not the coreutils binary |
| `awk`, `grep`, `tr`, `comm`, `xargs` | present only because scoop and a coreutils package happen to be installed |

⚠ **The second row is the dangerous one.** A
missing tool fails loudly and somebody fixes it. An ALIASED one succeeds and
returns a different answer. Over the five values `b A a B a`:

| | result |
| --- | --- |
| `LC_ALL=C sort -u` | `A B a b` |
| `Sort-Object -u` | ⛔ `A b` |

⛔ **It drops two of the four distinct values**, comparing case-insensitively and
keeping whichever it saw first. A check that deduplicates a file list that way
does not crash, does not warn, reports on a smaller set than it was asked about,
and reports success.

[`../docs/HISTORY/scripts.md`](../docs/HISTORY/scripts.md) carries how the tree
got here, including what the twin gate cost before the port.

### ⛔ Wherever a twin still exists, `check-twins.sh` covers it

[`common/check-twins.sh`](common/) runs BOTH halves of every remaining pair on
one tree and compares the `--json` answer and the exit code.

⭐ **ONE PAIR IS AN IMPLEMENTATION, AND THE REST ARE WRAPPERS.** The probe under
[`doctor/`](doctor/) is genuinely written twice; `git-sync`, `check-binfmt`,
`check-remote-items`, `deslop` and `fill-license` are entry points onto one Go
subcommand each, under [`../tools/repo/`](../tools/repo/). What a wrapper row
proves is narrower: not that two implementations of a rule agree, but that two
entry points FORWARD the same thing. ⚠ That is a real class: a `.ps1` wrapper
that passes `-Json` straight through to a binary that takes `--json` fails, and
this check reports it.

⛔ **THE PROBE CANNOT BECOME A WRAPPER.** It RUNS BEFORE YOU KNOW WHAT IS
INSTALLED, which is its whole job, and "is there a Go toolchain" is one of the
questions it answers. A wrapper that had to build one first could not report that
it was missing.

⚠ **It is not part of the gate.** It costs minutes and catches drift that only
arrives when somebody edits one of those halves; CI runs it on every push.

⭐ **Both halves of a pair run at once, and the two probes run beside the
pairs.** It builds the gate and the tool box once, into its own temporary
directory, and hands both to every half through `TOOLKIT_CHECK_BIN` and
`TOOLKIT_REPO_BIN`. ⛔ What it compares is unchanged: each half's `--json`
answer and exit code, read from that half's own process.

⚠ **It compares ANSWERS on the tree it is run against, not the rules.** A scope
difference with nothing in the tree to exercise it is invisible: dropping `.py`
from one twin's extension list changes no number here, because this repository
has no `.py` file. ⭐ Prove a scope rule with a fixture, not by trusting the
comparison to notice.

### The things that do NOT have twins, and why

⭐ **The question is whether the JOB exists on the other platform, not whether
the language does.**

| | |
| --- | --- |
| [`../tools/check/`](../tools/check/) | ⛔ **It cannot have one and must not.** It IS the answer to why twins existed: one implementation that runs natively on both hosts. A second one would recreate the drift it removed. |
| [`../tools/repo/`](../tools/repo/) | ⛔ **The same answer, for the tools that are not rules.** `deslop`, `license`, `binfmt`, `remote-items`, `git-sync`, `mutate` and `release` live here as subcommands; the scripts named after the first five are wrappers. ⭐ **`mutate` and `release` have no wrapper and need none**: `repo.sh mutate` and `repo.sh release` reach them. The same holds for `linux-proof` and `pre-push`, which `.githooks/pre-push` calls. It also holds for the steps the release workflows call: `release-stage`, `release-readback`, `nightly-stage`, `nightly-publish` and `nightly-prune`. And for the three `ci.yml` mutation steps: `mutate-keys`, `mutate-plan` and `mutate-keep`. ⚠ It is deliberately NOT `tools/check`: that binary holds what this repository enforces over its own tree, and `check-gate` runs all of it. A commit path and a licence writer are not rules. |
| [`common/set-record.mjs`](common/) and [`common/write-file.mjs`](common/) | ⛔ **Neither needs one.** They are node, and node is the same program on every host: no `sed`, no `sort`, no shell built-ins, no aliases. ⚠ A twin for `set-record` would be a second implementation of table arithmetic, in the one file whose whole job is that the arithmetic is right. ⚠ What they need instead is node, which is the one dependency anything under `scripts/` has. |
| [`common/check-twins.sh`](common/) | ⛔ **It cannot have one.** It works by running both halves of every pair, so it needs a POSIX shell no matter what language it is written in. |
| [`common/bootstrap.sh`](common/), [`common/tmux.conf`](common/) and [`common/shell-profile.sh`](common/) | ⛔ **No twin.** The job is to drive a Unix package manager inside a Unix userland, and to configure a Unix shell. A PowerShell half would have nothing to install and nowhere to install it, and none of the three is a check. |
| [`common/host.sh`](common/) | ⛔ **No twin.** Its job is the system state of a Linux server: sshd, a firewall, swap, sysctls and services under systemd. Windows has none of them, and it is not a check. |
| [`../tools/windows/wsl-toolkit/`](../tools/windows/wsl-toolkit/README.md) | ⛔ **Not a check and not a script.** It is a Go module, and the gate's `go` check is the check OVER it. Its release refusals are `repo release`, under [`../tools/repo/`](../tools/repo/). |
| [`cc_profile/`](cc_profile/README.md) | ⛔ **No twin.** Its job is the Claude desktop app on Windows: an MSIX package, `CreateProcess`, consoles, jobs and shortcuts. A POSIX half would have no such app to start. |
| [`ag_profile/`](ag_profile/README.md) | ⛔ **No twin.** Its job is the Antigravity desktop app on Windows: isolated user data, `CreateProcess`, consoles, jobs and shortcuts. A POSIX half has no Windows desktop app to launch. |
| [`cg_profile/`](cg_profile/README.md) | ⛔ **No twin.** Its job is the Windows ChatGPT/Codex MSIX app (`OpenAI.Codex`): isolated Owl/Electron data, `CODEX_HOME`, `CreateProcessW`, consoles, jobs and shortcuts. A POSIX half has no Windows desktop app to launch. |
| [`gc_profile/`](gc_profile/README.md) | ⛔ **No twin.** It is one Python program, and its three launchers (`gc_profile`, `.ps1`, `.cmd`) each start that program through uv. They differ only in how each shell passes arguments, and its suite drives all three |
| [`dot_bridge/`](dot_bridge/README.md) | ⛔ **No twin.** It is one Python program run through uv, with Unix, PowerShell and CMD launchers (`dot_bridge`, `dot_bridge.ps1`, `dot_bridge.cmd`) that can use installed packages after a failed sync, plus its own pytest suite |
| [`stormwatch/`](stormwatch/README.md) | ⛔ **No twin.** Its job is Microsoft Defender, a scheduled task, WMI process events and Windows notifications. A POSIX half would have none of them to watch. |

## The check contract

⛔ **Every check in this repository, and every check a project inherits from it,
satisfies all five.** A script that does not is not a check; it is a script
somebody has to remember to interpret.

1. **A header comment saying what defect it exists to catch.** Not what it
   does: what goes wrong without it. ⭐ This is the field that decides whether a
   future session keeps it, deletes it, or writes a second one that overlaps.
2. **Exit 0 pass, 1 fail, 2 could not run.** ⚠ Those are three different facts.
   "The check failed" and "the check could not run" mean opposite things about
   whether you can ship, and a script that returns 1 for both hides the
   difference.
3. **A json switch**, so a gate runner can consume it.
4. **No dependence on the directory it is run from.** Resolve paths from the
   script's own location.
5. **Read only, unless a fix flag is passed.** A check that repairs things by
   default is a check nobody can use to find out whether something is wrong.

⚠ **A check that measures an open defect must not fail the build for that
defect alone.** Record the count and judge it only past a stated ceiling.
⭐ The other half of that rule is that the exemption comes off when the item
closes. An exemption nobody removes is a check that stopped checking.

---

## ⛔ An exit code is read from the process that produced it, unpiped

```bash
sh scripts/common/check-no-secrets.sh
```

Not `check | grep`, not `check | Select-String`, not `check | tee`. A pipeline
reports the **last** command's status, so a check that failed reads as green.

---

## What is here

### `doctor/`

The environment probe. Read [`doctor/README.md`](doctor/README.md) for what it
answers, the schema, and what a run costs.

⭐ It is a **probe, not a gate**: a missing tool is data, so it exits 0 whether
or not anything is missing. Nothing here belongs in a gate chain.

### `common/check-no-secrets.sh`

Does any file in this tree carry something that must not be published.

⚠ **Tracked plus untracked-but-not-ignored, not tracked alone.** A file that
has never been staged is exactly when a new file is likeliest to carry a
credential, and exactly what the next `git add -A` would take.

⛔ **It finds the shapes it knows, and a green run is not a clearance.** It
cannot find a password that looks like a word or a page of correct-looking
examples that happens to describe a real system.

`--public` adds the rules that only matter for a repository that will be
public: emails, absolute home paths, long hex identifiers. In a private project
those are legitimate content, which is why they are not the default.

### `common/check-placeholders.sh`

Did a template placeholder survive into a real file. Run at the end of a
bootstrap, and as a gate afterwards.

### `common/check-docs.sh`

Do the documents still resolve, and are they written the way this
repository writes documents. Relative links, fenced shell blocks that
parse, shell-unsafe placeholders, control bytes, em dashes, and the three
defined markers.

⚠ The template directories are exempt from the **link** check only: their
links are written relative to where the file will live in a project. The
prose rules still apply to them.

⭐ **Every fenced shell block is parsed at once**, one `sh -n` per block, before
any page is read. Each answer is read back for its own page and block, so a
broken block is named at its own line.

### `common/check-markers.sh`

Are the only characters outside ASCII in this tree the five this repository
defines, and does any one page carry so many of them that they have stopped
meaning anything.

⛔ **It covers every tracked text file, not markdown alone**, which is the whole
reason it exists beside `check-docs.sh` rather than inside it: that one reads
markdown alone, and a `.ps1` or a `.sh` carries the same characters.

⭐ **The density ceiling is 30 markers per 100 non-blank lines**, and it is a
constant rather than a flag: a ceiling anybody can raise from a command line is
a ceiling that gets raised instead of met.

⚠ **A specimen inside a code span or a fenced block is permitted in markdown.**
Without that, a page that bans a character cannot show a reader which one.

### `common/check-one-home.sh`

Does any sentence of twelve words or more appear in two documents.

⭐ [`../docs/conventions/prose.md`](../docs/conventions/prose.md) owns the rule
that one fact lives in one document; this is what enforces it.

⛔ **It carries no exemption for a second router**, because there is one router,
`docs/AGENTS.md`. ⭐ An exemption for a file that does not exist grants itself to
whatever lands at that path next, so none is kept.

⚠ **Two skills may share a sentence**, because an agent is handed one skill and
nothing else. A sentence a skill shares with any other page is still refused,
`skills/README.md` included. `DOC-11`

⚠ **It compares sentences**, so a fact restated in different words passes here
and fails a review instead. That is the same split every other prose rule has.

### `common/check-twins.sh`

Do the two probe implementations still answer the same way. It runs both on
one machine and compares the schema, the section keys, and the host and repository
facts that describe that machine.

⚠ It compares the SHAPE and the FACTS, not the tool-by-tool verdicts. Each
twin reports what its own host can reach, and on a Windows machine with msys
installed `bash`, `tar` and `zsh` genuinely differ between them.

⭐ **It also compares the CLI surface, which the schema cannot show.** Every
comparison above reads what the probes OUTPUT; none of them reads what the
probes ACCEPT. A flag one twin takes and the other refuses passes every
comparison of their output, so the flags are compared too.

### `common/check-remote-items.sh`

What is open against the repository, and does it say anything that survives
being checked. For every pinned action a pull request proposes: the commit
exists in the repository the ref names, the tag comment resolves to that same
commit, and ⭐ the runtime it DECLARES is not one the platform has deprecated.

⛔ **It never merges, closes, comments or approves.** It reports, and deciding
is the operator's.

⚠ It cannot tell you whether a change is a good idea. It checks the facts an
item asserts about the world; whether you want the change is a reading.

⭐ **A pinned action can target a Node runtime the platform has deprecated**,
and the warning sits in a log nobody reads. A dependency bot is right almost
every time, and that is what makes the wrong one expensive.

### `common/check-control-bytes.sh`

Is there a literal control byte in any text file in the tree.

⭐ **It covers every text file, not only markdown.** A rule over `.md` alone
leaves every `.ts`, `.py`, `.rs`, `.sh` and `.yml` unchecked for the one defect
that makes a file invisible to both review tools at once: `grep` calls it binary and skips it, and `git diff`
prints "Binary files differ" so a code review shows no diff at all.

⚠ The runtime value is identical either way, so only reviewability is ever at
stake. That is exactly why it survives unnoticed.

### `common/check-go.sh`

Does the `wsl-toolkit` executable still build, vet and pass its own tests.

⭐ **Four steps, one exit code**, and the failing one is named: gofmt, `go vet`,
`go build`, `go test`. ⛔ It is one check rather than four inlined commands in two
gate runners, so both halves run the same thing and `check-twins.sh` compares
their answers.

⚠ **No `go` on PATH is exit 2, not exit 0.** A machine without a toolchain has
not proved this tree builds.

⭐ **Every module is checked at once, and each module's steps stay in order.**
A module that does not build is not vetted or tested. The findings come back
in module order, whichever module finished first.

⭐ **`internal/toolkit`'s cases run in 2 to 4 processes at once.** Most of its
cases set a variable, so one process ran them one after another. The check
lists the cases from the package's own binary, by any name Go accepts, and
deals them out as `-run` patterns. A package is split only where its cases
keep their state to their own process. `splitTests` in
`tools/check/internal/checks/gotest.go` names each one and why. `TOOL-40` has
the figures.

⛔ **Each listed case runs exactly once.** A case that no pattern matches, or
that two match, fails the check. Each process runs with `-json`, and a listed
case that did not start exactly once across them fails it too. So does a case
that started and was not listed. A root spelled short, as `DOWNLO~1`, or
through a link keeps the split.

⚠ **Each process runs with `-count=1`, as CI's `GOFLAGS` does.** On Windows
Go's test cache cost these cases two to seven times what they cost without it.

⚠ **On four CPUs with an empty build cache, as CI has, this is slower.** The
slowest module sets the floor, and the others compete with it. Pinned to four
CPUs in `golang:1.25`, the `go` check took a median of 107 s against 103 s one
module after another. A second set gave 171 s against 139 s. Building the
shared standard packages first did not shorten it either. Whether it helps a
host with spare CPUs is not measured.

⛔ **The module is not at the repository root** and this resolves it. `go build
./...` from the root finds no module and exits 1, which reads as a broken build
and is a wrong directory.

### `common/check-gate.sh`

⭐ **Run every local gate this host can run, in one command.** Part (a) of
[`../docs/methodology/gate.md`](../docs/methodology/gate.md) is a list, and a
list run by hand is run in the order somebody recalls it, missing whichever
entry was added last.

```bash
sh scripts/common/check-gate.sh
```

⛔ **It is not a second set of rules.** It builds
[`../tools/check/`](../tools/check/) and runs it, so there is no list of checks
here to fall out of step with the list there. When it and
`.github/workflows/ci.yml` disagree about what runs, CI gates the push and this
one is the defect.

⛔ **Two callers at once are safe.** `check.sh` builds into a copy of its own
and moves it over `.tmp/check` whole, so no caller runs a binary another is
writing. A caller that already built the gate hands it down in
`TOOLKIT_CHECK_BIN`, and `repo.sh` reads `TOOLKIT_REPO_BIN` the same way.

⚠ **A skipped check is not a passed check.** `shellcheck`, `pwsh` and
PSScriptAnalyzer are not on every machine. A missing one is reported with what
was missing rather than counted as agreement, and the exit code is still 0,
because "this host cannot run that one" is not a failure of the tree.

⭐ **The checks run at once, and the verdict prints them in list order.**
Nothing is printed until every check has returned, so the output for a tree
is the one a serial run gave. ⛔ Every child process a check starts holds one
of a fixed number of slots, one per CPU, so the host bounds how much runs
together. ⚠ A `go test` or a pwsh session holds one slot and can use more
than one CPU.

⚠ **A CI run does not finish sooner for it.** Every CI job starts at once, and
a run waits on its slowest job. In three runs on `main`, that was a mutation
shard of 21 to 25 minutes. The serial gate's step took a median of 175 s on
ubuntu and 195 s on Windows.

⚠ **On four Linux CPUs it saves nothing.** The runs were pinned to four CPUs in
`golang:1.25`, with an empty build cache as a runner has. Both gates took about
as long as the `go` check alone. The old gate's medians were 106 s and 137 s
in two sets of three alternating runs. The new gate's were 109 s and 143 s.

⚠ **On four Windows CPUs it finishes sooner.** The median of three alternating
runs was 254 s for the old gate and 187 s for the new one.

⚠ **Every figure here comes from a host that other work loaded.** Runs of one
binary spread by up to half. No CI run has timed the new gate yet.

⭐ **`shellcheck` reads each script in a process of its own, all at once.**
Each finding is the text a run over that script alone gives, and the findings
come in file order.

⛔ **A script is never linted beside another.** `shellcheck` follows a `.` or
`source` only to a file that is also on its command line. Alone, a script that
sources a sibling reports SC1091. Beside that sibling, the same script passes.
Batches dealt by file size and CPU count could pass a tree on one host and fail
it on another.

⚠ **The lone runs cost little more than batches did.** On four CPUs in
`golang:1.25`, the check took 1.7 s, against 1.5 s in batches and 4.6 s one
script after another. A second set gave 5.5 s, 4.1 s and 16.3 s. On four CPUs
of a Windows host, it took 3.4 s, 2.3 s and 7.5 s. Each figure is the median of
three runs.

⛔ **`--fast` is refused with a message.** The rules are one program, so there
is nothing to skip. Accepting the flag and doing something different is how a
caller comes to believe they ran less than they did.

### `common/check-powershell.ps1`

Does every tracked `.ps1` parse, and is PSScriptAnalyzer clean over every one of
them at Error and Warning.

⛔ **The analyzer covers every tracked `.ps1`, like the parse loop.** A guard on
one of several paths into the same thing is the commonest hole there is.

⚠ **Two rules are excluded and each exclusion is a decision.**
`PSUseShouldProcessForStateChangingFunctions` wants `-WhatIf` on `New-*` and
`Set-*` helpers inside a test harness, which no caller ever passes;
`PSUseSingularNouns` would rename `Get-ReleaseAssets`, which downloads all of
them, to a name that is less true. ⛔ Everything else it reports is a finding
this repository fixes rather than excludes.

⚠ **`-Path` takes ONE path.** Handing it the file list refuses with `Cannot
convert System.Object[] to System.String`, so the walk is one call per file.

⭐ **A few sessions share the files and run at once.** There are as many as
keep each share below the heaviest file, which sets the floor whatever the
split. Every session's count is added, and the check refuses a total that is
not the number of tracked scripts.

⚠ **The analyzer is a module, not part of PowerShell.** Without it this reports
`SKIPPED` and exits 0. ⛔ **It never installs it**: a check that installs
software changes the machine it is measuring, and this one runs before a commit.
CI installs it explicitly and then asserts it was not skipped.

⭐ Its last line is a fixed `analyzer=clean|skipped|issues:N`, which is what
`check-gate` reads. ⛔ Parse that, never the prose above it.

### `consumer`, the gate's drive of the released-binary contract

⭐ **It builds `tools/windows/wsl-toolkit` and runs
[`../tools/windows/wsl-toolkit/consumer.ps1`](../tools/windows/wsl-toolkit/consumer.ps1)
over the result with `-Exe`.** That file is the only thing here that drives the
tool the way somebody outside this repository does.

⛔ **It drives a build of this tree on every commit**, so a refusal added to the
tool is caught before a tag is cut, not by a release's own smoke job. `WSL-91`

| on a `-Exe` run | what happens |
| --- | --- |
| the four cases that need a release | skipped, each carrying that as its reason |
| the six cases that need a distribution | skipped, unless `-WithJobs` is passed |
| everything else | run against the working tree, in about a second |

⛔ **A skip is accounted for, never dropped.** `consumer.ps1` declares its cases
by name, compares the names REACHED against them both ways, and answers
`complete`; the check refuses a run that is not complete. That is what stops a
local drive quietly becoming a smaller suite than a release drive.

⚠ **`-WithJobs` builds a whole distribution and removes it again.** It is for a
session driving the full suite by hand, not for the gate: on a host that CAN
build one it costs minutes and about a gigabyte.

### `common/check-binfmt.sh`

Are `binfmt_misc` handlers actually registered in the kernel containers run
against, and can that directory be read at all.

⭐ **It reads the kernel, not a unit's exit code.** `systemd-binfmt.service` can
report `status=0/SUCCESS` having registered zero handlers, with an autofs stacked
on the mount so every read returns `ELOOP`: a green unit, a complete
configuration, installed emulators, and no cross-architecture execution at all.

⛔ **It does not use `podman machine ssh`.** On Windows that command passes `-o UserKnownHostsFile=NUL` to its own
ssh, and under Git Bash `NUL` is a filename rather than the null device, so it
writes a 99-byte file called `NUL` into the directory you ran it from. ⭐ It is
also unnecessary: every WSL2 distribution shares one kernel, so `wsl -d DISTRO` reads
the same handlers with nothing written anywhere.

⚠ **`--require N` is what turns it from a report into an assertion.** Without
it, zero handlers is reported and exits 0, because a machine that never wanted
cross-architecture execution is not broken.

### `common/check-changelog.sh`

Does `CHANGELOG.md` still obey the four rules a machine can hold: newest first,
every heading dated, every entry naming its record, every entry saying whether
it deployed.

⭐ [`../docs/conventions/docs.md`](../docs/conventions/docs.md) states those four
rules, and each is mechanical enough to check.

⚠ **No `CHANGELOG.md` is exit 2, not exit 0.** A project without one has
neither broken these rules nor satisfied them, and reporting green over an
absent file is how a check quietly stops applying.

---

## The helpers, which are not checks

⚠ **A helper writes; a check reports.** The five-point contract above is for
checks. The ones below are held to the header rule and the exit-code rule, and
deliberately not to "read only": writing is what they are for.

⚠ **`deslop` and `fill-license` are documented above, among the checks, because
that is where a reader looking for them will be.** Neither is a check by this
contract: `deslop` writes under `--apply` and `fill-license` writes a licence.
⛔ Both refuse rather than writing when they are unsure, which is the property
that matters more than which list they appear in.

### `cc_profile/cc_profile.ps1`

Run the Claude desktop app as one isolated profile per account, each started so
that its terminal can close without ending it.
[`cc_profile/README.md`](cc_profile/README.md) is the whole reference.

⚠ **It is a helper, so it holds the header rule and the exit-code rule, and not
the five-point check contract.** It writes a configuration file and starts an app,
which a check must never do. ⭐ Its suite is
`cc_profile/tests/cc_profile.tests.ps1`, and the gate's `powershell` check
parses and analyses both files like every other tracked script.

### `ag_profile/ag_profile.ps1`

Run the Antigravity desktop app as separate isolated profiles, one per Google
account, with detached launches and file-based keyring isolation.
[`ag_profile/README.md`](ag_profile/README.md) holds the full reference.

⚠ **As a Windows desktop helper, it follows the header and exit-code rules rather
than the check contract.** Its test and mutation suite lives at
`ag_profile/tests/ag_profile.tests.ps1`, and the gate's `powershell` check parses
and analyses both scripts.

### `stormwatch/stormwatch.ps1`

A resident watchdog that finds what keeps Microsoft Defender busy, writes a report, and
checks that each process it names is still safe to kill.
[`stormwatch/README.md`](stormwatch/README.md) is the whole reference.

⚠ **A helper, so it holds the header rule and the exit-code rule, and not the five-point
check contract.** It registers a scheduled task and kills processes on request, which a
check must never do. ⭐ Its suite is `stormwatch/tests/stormwatch.tests.ps1`, and the gate's
`powershell` check parses and analyses both files.

### `common/text-tool.sh` and `common/text-tool.ps1`

Write and edit a file without the shell touching the payload. ⭐ **Prefer this to
`write-file.mjs`**, which it supersedes: it needs no node, it takes line and range
operations, and it keeps a file that is not valid UTF-8 exactly as it is.

⭐ **Use your harness's own write and edit tools before either of them.** They put
bytes on disk with no shell in the path at all, which is strictly better. This is
for a harness that has none, and for what those tools cannot express.

```bash
sh scripts/common/text-tool.sh --help
sh scripts/common/text-tool.sh write PATH --b64 BASE64
sh scripts/common/text-tool.sh edit PATH --replace FIND --text NEW --expect 1
sh scripts/common/text-tool.sh edit A.md B.md --after "## Heading" --text NEW --expect 2
sh scripts/common/text-tool.sh eol PATH --lf
```

```powershell
pwsh -NoProfile -File scripts/common/text-tool.ps1 edit PATH --line 42 --b64 BASE64
```

| it takes | and it means |
| --- | --- |
| `--b64`, `--from`, `--text`, stdin | the payload. ⭐ Base64 is the one encoding no shell interprets |
| `--replace`, `--replace-b64`, `--replace-from` | the search. ⚠ It has the same three channels as the payload, because a search string carries the same quoting |
| `--line`, `--insert-after`, `--insert-before`, `--delete` | by line number, and a number outside the file is refused |
| `--after FIND`, `--before FIND` | put the payload beside the line matching FIND and KEEP that line. ⭐ Use these rather than a substitution that has to retype its anchor: a `--replace` whose replacement forgets to put the anchor back DELETES it |
| `--between A B` | from the line matching A to the line matching B, which is what `sed` and `awk` address. ⚠ TWO arguments: an anchor may hold a comma. ⛔ `--expect` is required, and the report names the SPAN it took, because an anchor that appears twice pairs with the first copy and that is still one match |
| `--regex` | read the search as a regular expression |
| `--count`, `--dry-run` | report and write nothing |
| `--expect N` | ⛔ how many matches you believe are there, across every file named |
| `--allow-unmatched` | permit a named file that matched nothing |
| `--files-from FILE` | read paths from a file, one per line |
| `--bom` | the UTF-8 byte order mark: `keep`, `strip` or `add`, for the `eol` mode |

⭐ **IT TAKES AS MANY FILES AS YOU LIKE**, and all of them change or none do:
every file is read and checked before any is written. ⛔ **A named file that
matched nothing refuses the whole call**, because a path with a typo and a file
that has drifted look identical from inside the tool and both answer zero.

⭐ **The `eol` mode is `dos2unix` and `unix2dos`.** `text-tool eol PATH --lf` and
`--crlf`, with `--bom` for the byte order mark. The count it reports is endings
CONVERTED, so a file already in the wanted ending answers 0.

⚠ **The wrappers build from source; the RELEASE ships the binary.** Each release
publishes `text-tool-windows-amd64.exe`, `text-tool-windows-arm64.exe`,
`text-tool-linux-amd64` and `text-tool-linux-arm64`, each with a signature
bundle. An agent outside this checkout downloads one and needs nothing else;
[`../skills/text-tool/SKILL.md`](../skills/text-tool/SKILL.md) is the page to
hand it.

⛔ **A substitution whose match count differs from `--expect` is REFUSED and the
file is left untouched.** A silent no-op reporting success is the failure this
exists to remove.
⚠ `--replace` without `--expect` is refused outright; use `--count` first.

⭐ **What it keeps:** a file's CRLF endings, a file with no trailing newline,
bytes that are not UTF-8, and the file's mode. The same base64 given from bash and
from PowerShell produces byte-identical files.

⚠ **It interprets no escape.** A `\n` in `--text` is a backslash and an `n`,
because interpreting one is the mangling it exists to avoid. It says so when it
sees one, and writes what you gave it. Use `--b64` or `--from` for a newline.

### `common/write-file.mjs`

Write, append to, or patch a file without the shell touching the payload.

⚠ **SUPERSEDED by `common/text-tool.sh` and `common/text-tool.ps1` above**, which need no
node and do more. This is kept because other repositories fetch it and because a
machine with node and no Go toolchain can still use it.

⭐ **The payload channel is base64**, which is the one encoding no shell
interprets: not bash, not PowerShell, not `cmd`. A quote, a backtick, a dollar
sign, a percent and an emoji all survive it unchanged.

⛔ **A substitution whose match count differs from the number you declared is
REFUSED and the file is left untouched.** A silent no-op reporting success is
the failure this exists to remove. ⚠ A CRLF file whose LF search string matches
nothing is the case it refuses most.

⚠ It needs `node`. That is the only thing under `scripts/` that does, and it
is the reason this is a helper a project may decline rather than a check every
project inherits. [`../docs/conventions/shell.md`](../docs/conventions/shell.md)
section 1 is the reasoning.

### `common/set-record.mjs`

Move an entry's status and re-derive every count from the rows.
[`../docs/methodology/work-todo.md`](../docs/methodology/work-todo.md) calls the
counts the model's one mechanical hazard and says to automate **both** halves;
`check-record` is the reader and this is the writer it names.

```bash
node scripts/common/set-record.mjs status WSL-06 done
```

Closing one entry moves seven numbers: the index count line, the priority
table's four figures for that priority, that table's **all** row, and the
record's own count line.

⛔ **It does not run `check-record` and report green.** A writer that grades its
own work is one bug away from hiding the bug, and the reader has to assert
independently. It prints the command; `check-gate` runs it.

⚠ **Closing an entry can also mean editing the work order by hand.** `check-record`'s rule 7 refuses a work order item that is not marked
Closed when every entry it names is done, and this writer moves the numbers
alone - it does not touch prose and is not going to start. So the gate is what
tells you the order is now behind the work, which is the whole point of the
rule.

⚠ **It needs `node`, and has no PowerShell twin for the same reason
`write-file.mjs` has none.** A second implementation of table arithmetic is a
second place for that arithmetic to be wrong.

### `common/git-sync.sh`

Commit and push with the rules in
[`../docs/conventions/git.md`](../docs/conventions/git.md) enforced rather than
remembered.

⭐ **`git-sync.sh` and `git-sync.ps1` are two entry points onto one Go
subcommand**, `repo git-sync`. ⚠ On Windows prefer the `.ps1`: it drives the
native `git.exe` rather than one inside an msys layer.

⛔ **An AI-attribution line is refused, never stripped.** Rewriting somebody's
commit message is worse than declining it: the author never learns the rule.

⛔ **A CI-skip marker is refused unless the flag was passed.** A message that
merely mentions one skips CI, because the platform does not read the sentence
around it.

⚠ **It knows nothing about who you are.** Identity comes from the flags or from
`git config`, and if neither has one it refuses rather than guessing.

### `common/deslop.sh`

Which files in a tree address a reader as an agent.

⭐ **An inventory, not a gate**, and it exits 0 whether it finds twenty such
files or none. ⛔ **It is aimed at ANOTHER tree.** Run with `--apply` here it
would remove this repository's own router and methodology, which are content it
wants rather than content it regrets.

⛔ **It never touches history, never deletes without `--apply`, and `--apply`
refuses on a dirty tree.** ⭐ It reads the state back after removing and reports
what is actually gone, never the number it planned to remove.

### `common/fill-license.sh`

Write `LICENSE` from one of the texts in [`../LICENSES/`](../LICENSES/), with
the holder filled in.

⛔ **Four of the twelve are refused rather than filled**, and that refusal is
the feature. The GPL, AGPL and LGPL texts open with the Free Software
Foundation's copyright on the licence document itself; SPDX's ISC text is a
licence instance carrying Internet Systems Consortium's own notice. Rewriting
any of those attributes your software to somebody else.

⚠ **Compared on its OUTPUT by `check-twins.sh`, not on a status line**, because
a corrupted licence exits 0. An over-replacement writes a valid-looking file
with a mangled warranty clause.

### `common/bootstrap.sh`

Bring a Unix userland up to a named set of tools, and report what it actually
resolved.

⭐ **It is general-purpose, so it lives here rather than under one tool.** Nothing
in it is about `wsl-toolkit`: it runs in a container, in CI, on a laptop, in a WSL
guest, and in a BSD guest.

⭐ **Twelve package managers.** apk, apt, dnf, emerge, pacman, tdnf, xbps, yum and
zypper on Linux; `pkg` on FreeBSD and DragonFly, `pkgin` on NetBSD, `pkg_add` on
OpenBSD. `nix` is the user-level provider when an account has neither root nor
passwordless sudo. ⛔ **It never installs nix**, because installing it means piping
a remote script into a shell.

⭐ **An installed Nix is found and used whole.** A Nix outside the shell's `PATH`, in
the account's profile or the daemon's default profile, is put on `PATH` without
sourcing any profile script. A new profile installs with `nix profile install` and
flakes, and one `nix-env` made stays on its channel. The account's own `nix.conf`
gains `experimental-features = nix-command flakes` when it names no experimental
features. Every Nix command the run starts gets the four `NIXPKGS_ALLOW_*`
variables, a source build when a substitute fails, bounded network waits, and
`GITHUB_TOKEN` as `access-tokens` through `NIX_CONFIG` when it is set, never
printed or written. A caller's own `NIX_CONFIG` comes last and wins. The table's
`nix` key names each nixpkgs attribute.

⭐ **The package table is the feature, and adding a distribution changes no
code.** One row per LOGICAL name, a default package name, then only the places
that spell it differently. ⚠ An override key may be a package manager OR
`os:<ID>`, and `os:` wins, because Alpine, Chimera and Wolfi all use `apk` and
disagree about half the names.

⚠ **The table sits between two marker lines because a generated copy of that
block lives in `wsl-toolkit`'s provisioner package**, and the base provisioner
resolves its `developer` names through it. The gate's `package-table` check refuses
the two disagreeing, and `sh scripts/common/check.sh package-table --fix` rewrites
the copy. [`../TODO/RULES.md`](../TODO/RULES.md) section 4 carries the rule.

⛔ **IT DEPENDS ON THE SHELL AND THE PACKAGE MANAGER AND ALMOST NOTHING ELSE.**
Not `awk`, `tr`, `find`, `grep`, `sed`, `install` or `dirname`. Across the image
catalogue, Photon has neither `awk` nor `tr`, openSUSE has neither `awk` nor
`find`, and Void and Rocky 8 have no `find`. ⚠ **A bootstrap whose job is to
install the missing tools cannot require them to be there already.**

⚠ **NO DIGEST IS WRITTEN INTO IT, and that is weaker on purpose.** Where it
verifies a download the expected value is read from the same registry as the bytes
at run time, which proves transport rather than authorship. A digest written
into the file goes stale the day the registry moves. ⭐ `--expect-integrity` and `--expect-sha256` put the
stronger check back for a caller who holds a value; the run prints every version
and digest it resolved so that caller can. ⚠ CodeGraph is fetched with `npm pack
--pack-destination`, which needs npm 7.18.0 or later, and an older npm is named as
that rather than tried. ⚠ It publishes a Linux package only, so a BSD is named as
that before any fetch rather than offered the linux-x64 one.

⛔ **The report is read from the machine.** A name that was asked for, whose
install command exited 0, and that is not on `PATH` afterwards is a failure and
exit 1. ⚠ **One transaction first, then one package at a time**: a bulk install
that fails installs nothing and names nothing, so one absent package would report
every name as missing.

Exit codes: 0 done, 1 something asked for could not be installed, 2 could not run.

```sh
sh scripts/common/bootstrap.sh --toolset agent --dry-run
```

### `common/host.sh`

Turn a Debian or Ubuntu server into a host that coding agents and a person share
over SSH. Each run checks, applies and reports, so a second run changes nothing.

⭐ **Thirty-one units, in a fixed order.** Each one runs in its own subshell. A
unit that fails is reported, and the next unit still runs. `--list-units` prints
them, and `--only` and `--skip` take their names.

⭐ **`--check` changes nothing and exits 1 on drift.** A full apply that fails
nowhere keeps its arguments in `/var/lib/host/args`. `--check --saved` then asks
whether the host still matches what it was provisioned as.

⛔ **It does not lock its caller out on purpose.** It refuses to turn password
login off while root has no key. A port move keeps the old port open until a
second run closes it. `--firewall-rollback MIN` turns the firewall off again
unless `--confirm-firewall` runs first.

⭐ **OpenSSH is a route of its own, not a fallback.** `--user-keypair`,
`--peer-keys` and `--ssh-peers` let the hosts of a fleet reach each other on the
OpenSSH port over the tailnet. A peer key logs in only from a tailnet address.
`--tailscale-ssh no` then turns Tailscale SSH off and loses no access.

⭐ **A provider's cloud-init cannot undo it.** `--cloud-init off`, the default,
purges cloud-init and leaves `/etc/cloud/cloud-init.disabled`, and the ssh unit
removes any drop-in that turns passwords back on.

⚠ **Long apt runs die with the SSH session that started them.** Start it under
`systemd-run` when it runs over SSH. The upgrade and the release units can each
take many minutes.

⚠ **Docker and Podman cannot share one image store.** Neither engine reads the
other's. The containers unit installs both, starts Docker only on first use and
prunes both daily.

⭐ **`--incus` adds throwaway machines.** Docker runs inside its containers and VMs.
The bridge's ACL keeps every instance off the tailnet, the host and private
ranges. VMs need `/dev/kvm`; elsewhere the unit installs the container-only
package.

It needs root, apt and systemd. Anything else exits 2 with the reason.

Exit codes: 0 done, 1 a unit failed or drift was found, 2 could not run.

```sh
sudo sh scripts/common/host.sh --check --hostname 2v4g-example --ssh-port 8022
```

### `common/tmux.conf`

A long-running session that survives its terminal closing and cannot be quit by
one wrong key. `bootstrap.sh` installs it as `~/.tmux.conf` when it finds it
beside itself.

⭐ **Both `M-g` and `C-b` are the prefix**, so whichever one a reader remembers
works. ⭐ **The three keys that matter are on the status line**, which is the whole
answer to not wanting to learn a multiplexer.

⛔ **`x` and `&` are unbound.** Both are one key away from keys used all day and
both end something that took hours; the deliberate kill is a capital letter and
still asks. ⚠ `remain-on-exit` keeps a pane whose command has ended, so `prefix R`
respawns one.

⚠ **Every option in it is one tmux 3.0 accepts, and window and server options are
spelled `setw -g` and `set -s`.** A bare `set -g` over a window option is an error
on an older tmux, and the configuration then loads PARTIALLY: tmux starts, that
line did nothing, and the session looks configured.

⛔ **The one exception is behind a version test, and without it an agent cannot
type a newline.** tmux strips modifier information by default, so `Shift+Enter`
arrives as plain `Enter` - and pi binds `Enter` to submit and `Shift+Enter` to
insert a newline, so under an unconfigured tmux the second one submits. The fix is
`extended-keys on` with `extended-keys-format csi-u`, and the second needs tmux
**3.5**. The file tests the version in the shell's own `case`, because `sort -V`
and `awk` are not on every image this repository installs into. On tmux 3.5a both
options read back set, tmux starts with exit 0 and **empty stderr**, and the rest
of the configuration still applies. The test skips 2.9 through 3.4b and sets 3.5,
3.5a, 3.6, **3.10** and 4.0, which a numeric comparison gets wrong.

⛔ **tmux is the fallback, not the agents' multiplexer.** herdr's agent detection
does not inspect a tmux session launched inside one of its panes: it sees `tmux`
as the pane process and the agent behind it becomes invisible. A shell framework
that auto-enters tmux therefore breaks agent state entirely.
[`../docs/reference-sweeps/usable.md`](../docs/reference-sweeps/usable.md) carries
the sweep that read it.

### `common/shell-profile.sh`

A login-shell profile that does three things, and every one of them only for an
**interactive** shell. `bootstrap.sh` installs it under the prefix and adds one line
that reads it to `~/.profile`, and to `~/.bash_profile` or `~/.bash_login` where the
account already has one.

| what | when |
| --- | --- |
| a shell whose working directory is a Windows drive WSL mounted moves to the account's home, and says so once | the directory is one level under the automount root |
| duplicate entries come out of the `PATH` it inherited | the list has a repeat, or an empty element |
| shell history gets a home that survives | the shell itself gave it none |

⛔ **Interactive, not login, and the difference is the whole guard.** `wsl-toolkit
distro run -c` and `matrix -c` send every command to a LOGIN shell, so a profile
that changed one would silently change what every command any caller runs sees.
`$-` carries `i` only for a shell a person is typing at.

⭐ **`WSL_TOOLKIT_NO_PROFILE=1` turns all of it off**, which is the one named way.

⛔ **NOTHING HERE ADDS A DIRECTORY TO `PATH`.** `bootstrap.sh` writes the line for
the prefix and one fact has one home. This file only removes a repeat of something
already there, keeping the first occurrence in its place so which binary wins does
not change. ⚠ **An empty element is dropped**, because `PATH=/bin:` searches the
current directory for every command typed; that is the one change here that alters
what a command resolves to, and it is deliberate.

⚠ **History is four plain variables and nothing else.** `HISTFILE`, `HISTSIZE`,
`HISTFILESIZE` and `HISTCONTROL`, each set only where nothing set it, so the
account's own choice always wins. `shopt -s histappend` is bash's and is not POSIX,
so it is not here. bash already has a history file and keeps it; the sh, dash and ash
family had none and gain one.

⛔ **A granted directory is not a Windows drive for this purpose.** The guard
matches one level under the automount root - `/mnt/c`, and the root itself is read
from `/etc/wsl.conf` rather than assumed - so `/workspaces/project` and `/mnt/wsl`
are left alone. A guard that matched the whole of `/mnt` would move a shell out of
the directory it was granted.

⭐ **`wsl-toolkit base shell --here` marks its own shell** with `WSL_TOOLKIT_HERE`,
named in `WSLENV`, and the profile leaves a marked shell where it started. From
inside the guest a shell that asked for the Windows directory and one that merely
inherited it are otherwise identical.

⛔ **It fetches nothing and has no aliases and no prompt.** A profile that updates
itself puts a network fetch in front of every shell start and makes its own content
untrackable; an alias for a tool the toolset did not install is an error on every
shell start.

⚠ **The `.sh` extension is the constraint, not a label.** CI runs `shellcheck -s
sh` over every tracked `*.sh`, which is exactly what this file needs: no arrays, no
`local`, no `[[`.

| `matrix --images all`, each image driven without the profile and then with it. `WSL-71` | result |
| --- | --- |
| images, and shells found on them | 13 and **28** |
| shells that add a byte to stderr, login or interactive | ⭐ **0**. ⚠ The assertion is the DELTA, because Photon's own `dircolors.sh` writes 66 bytes either way |
| shells that de-duplicate a planted repeat for an interactive shell | **28 of 28** |
| shells that leave a non-interactive shell's `PATH` exactly as it was | **28 of 28** |
| shells that gained a history home | **13**, every `sh`, `dash` and `ash`; the other 15 kept their own |
| shells that honour `WSL_TOOLKIT_NO_PROFILE` | **28 of 28** |

⛔ **`-ic` is not the flag to drive this with.** An interactive NON-login shell reads
`~/.bashrc` or `$ENV` and never `~/.profile`, so a driver that uses it reports
failures over code that never ran. ⛔ **And a planted `PATH` cannot be
read back through `/etc/profile`**, which every image but arch replaces `PATH` in.
---

## Adding one

1. **Name the defect first.** If you cannot say what goes wrong without this
   script, it is not a check.
2. **Follow the contract**, all five points.
3. ⭐ **Mutation-prove it.** Plant the defect it exists to catch, run it, and
   read the exit code unpiped. **A guard that has never been seen to refuse is
   a guard nobody knows works.**

   ⚠ A licence filler that asks only whether a placeholder *survived* reports
   success over a licence whose warranty clause it corrupted. Only a planted
   defect shows that.

4. **Wire it into the gate**, if it can fail.
5. **Document it**: here, and in the project's own tool table.

⚠ **A script that lives only in a transcript is re-derived every session.**
When a scratch helper does something a future session will also need, promote
it: write it into `scripts/` with the contract above, document it where agents
are told to look, and wire it into the gate if it is a check rather than a
one-off.
