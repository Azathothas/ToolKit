# TODO: tooling

Entries for this repository's own checks and helpers.

[`INDEX.md`](INDEX.md) is the list; [`PROGRESS.md`](PROGRESS.md) is the order.

---

## DOC-01. A `binfmt_misc` check for the podman machine on WSL2

**Source** `Azathothas/TEMPLATE` issue 2, suggestion 1. ⚠ The issue proposed it
for `scripts/doctor/`; that placement is refused below and this is where it
landed instead.
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

**Problem.** On Windows with a podman machine, cross-architecture containers
fail with `Exec format error` while every visible signal says the machine is
healthy.

**Premise.** ⭐ **Measured on 2026-08-27**, on the reporting machine, and the
diagnosis held. `/proc/sys/fs/binfmt_misc` carries a `binfmt_misc` instance
with a systemd autofs stacked on the same path; reading it returns `ELOOP`.
⛔ `systemd-binfmt.service` reports `status=0/SUCCESS` having registered
nothing. The machine measured here already has the reporter's fix installed:
`podman-binfmt-fix.service` is `enabled` and the qemu handler count is **31**,
the number the issue predicted.

⚠ One claim in the source issue was **not** reproduced and is not treated as
verified: the ten-hour kernel against seconds-old userspace. This machine had
been cold-started, so the two timestamps were 7 seconds apart. That
`podman machine stop` does not restart the WSL2 kernel is architectural and is
documented in `scripts/powershell-windows/wsl-ephemeral.md`; the specific skew
is unmeasured here.

**Approach.** A standalone script in `scripts/`, run on request, following the
contract in [`../scripts/README.md`](../scripts/README.md): a header naming the
defect, exit 0 pass, 1 fail, 2 could not run, a `--json` switch, and no
dependence on the directory it runs from.

It reports the handler count, names the `ELOOP` case specifically rather than
reporting a generic failure, and distinguishes "no podman machine" (exit 2, it
could not run) from "the machine is broken" (exit 1).

**Decision.** ⛔ **Refused for `scripts/doctor/`, which is where the issue asked
for it.**

The probe is read-only, spawns one process per tool, makes no network call
without `--net`, and is inherited by every project started from the template.
Reaching into the machine costs a `podman machine ssh`, which is slow, can hang,
and, ⭐ **measured on 2026-08-27, writes a 99-byte `NUL` file into the working
directory under Git Bash** because it passes `-o UserKnownHostsFile=NUL` to its
own ssh. A probe that litters the repository it is probing is a worse defect
than the one it detects. Most projects starting from that template will never
run a container.

⚠ The alternative considered and rejected: reading `/proc/sys/fs/binfmt_misc`
directly in `doctor.sh` when it runs on Linux. Cheap and honest, but it adds a
field to a schema whose two twins must agree, for an answer only one host can
give, to benefit a case this repository is the only known instance of.

**Prove.** Against a machine in the broken state, exit 1 and the message names
`ELOOP` and the stacked mount. Against this machine, exit 0 and the reported
count is 31.

```bash
podman machine ssh 'ls -1 /proc/sys/fs/binfmt_misc/ | grep -c "^qemu-"'
```

⚠ Run the check from a scratch directory, not from a repository, until it is
confirmed not to leave a `NUL` behind. The defect it exists to document is one
it can commit itself.

### Closed 2026-08-27

**What changed.** `scripts/common/check-binfmt.sh` and its PowerShell twin. It
lives in `common/` rather than `powershell-windows/` because the job exists on
both platforms: on Linux it reads `/proc/sys/fs/binfmt_misc` directly, on
Windows it reaches a WSL2 kernel, and it exits 2 where neither is available.

### ⭐ The `NUL` problem was designed out rather than tested for

The entry's approach assumed `podman machine ssh` and warned about running the
result from a scratch directory. ⭐ **It does not use `podman machine ssh` at
all**, and the reason came out of `WSL-03` in this same session: every WSL2
distro on a machine shares **one kernel**, so the handlers the podman machine
registered are readable from any distro with a plain `wsl -d DISTRO`. No ssh,
no key file, nothing written anywhere.

⚠ **It was still run from a scratch directory, because the entry said to.**
Nothing was written:

```bash
sh scripts/common/check-binfmt.sh
```

```text
check-binfmt
  read from      wsl:podman-machine-default
  kernel         7.2.0-WSL2-STABLE
  qemu handlers  31
  status file    present
```

⭐ **Exit 0 and the count is 31**, which is what the Prove asked for, and it
agrees with the number the source issue predicted.

### ⚠ It exited 2 over a healthy machine on the first run

⛔ Worth recording because the cause is already a rule in this tree and the
script still hit it. Git Bash rewrites any argument that looks like a POSIX path
into a Windows path before the target sees it, so `/bin/sh` reached the Linux
side as `C:/Program Files/Git/bin/sh` and the distro reported as unstartable.
[`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 7 names
this and says to carry **both** `MSYS_NO_PATHCONV` and `MSYS2_ARG_CONV_EXCL`.
The sh half now does.

⚠ ⭐ **The PowerShell twin never had the defect**, because a native PowerShell
session does no path conversion. That is the argument for twins arriving in a
new place: not a missing tool this time, but a rewriting one.

**Both halves answer identically:**

```text
{"schema":"check-binfmt/1","source":"wsl:podman-machine-default","kernel":"7.2.0-WSL2-STABLE","handlers":31,"status_file":"present","stacked":0,"problem":""}
```

**Mutation proof.** `--require 99` against a machine with 31 exits **1** and
names both numbers; `--require 1` exits 0. ⚠ **The `ELOOP` branch is NOT
proven**: this machine already carries the reporter's fix, so the broken state
cannot be reached here without breaking the operator's podman machine, which is
not a thing to do for a test. ⛔ That branch is read, not measured, and this
sentence is the record of it.

⚠ **The default is a report, not an assertion.** Zero handlers exits 0 with a
loud note, because a machine that never wanted cross-architecture execution is
not broken. `--require N` is what turns it into a gate, per the contract note in
[`../scripts/README.md`](../scripts/README.md) about checks that measure an
open defect.

---

## TOOL-02. One command that runs the whole local gate

**Source** ⭐ **The operator, mid-session on 2026-08-27**, having watched this
session re-type the same nine checks before each of five commits.
⚠ **Authored and implemented in the same session**, which
[`../docs/methodology/authoring.md`](../docs/methodology/authoring.md) warns
against. The warning is about barrelling into code from an intake without
checking the premise; the premise here was measured in the session that asked
for it, and the instruction was direct. Recorded rather than glossed.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

**Problem.** Part (a) of [`../docs/methodology/gate.md`](../docs/methodology/gate.md)
is a list of nine things. A list run by hand is run in the order somebody
recalls it, and the entry that gets missed is whichever was added last. This
session ran it five times and typed a different subset each time.

**Premise.** ⭐ Measured, in this session's own transcript: PSScriptAnalyzer was
invoked as a separate ad-hoc command before every commit, and `check-twins` was
run only twice in five.

**Approach.** `check-gate.sh` and `check-gate.ps1`, delegating to the checks
that already exist. `check-powershell.ps1` for the two PowerShell assertions CI
had inline. A twin is earned here by the rule in `check-twins.sh`: this is what
a session runs FIRST, before anything has established a POSIX shell is
reachable.

**Decision.** ⛔ **Not a second set of rules.** Every line delegates and reads
the delegate's own exit code. The alternative, a runner that re-implements the
checks, loses because it would be a second place for each rule to be wrong and
CI would still be the one that gates a push.

**Prove.**

```bash
sh scripts/common/check-gate.sh --fast
```

Exit 0 on a green tree, and exit 1 with the failing check named when something
is planted.

### Closed 2026-08-27

**What changed.** Three files: `check-gate.sh`, `check-gate.ps1` and
`check-powershell.ps1`. `check-twins.sh` gained the `check-gate` and
`check-binfmt` pairs, and CI's inline PSScriptAnalyzer step now calls
`check-powershell.ps1` and asserts the analyzer was not skipped.

⭐ **Both halves answer identically on this machine**, which is what
`check-twins` now holds:

```text
{"schema":"check-gate/1","total":13,"passed":12,"failed":0,"skipped":1}
```

**Measured, on this Windows 11 Pro 26200 machine, 2026-08-27:**

| run | elapsed |
| --- | --- |
| `check-gate.sh` full | 208s |
| `check-twins.sh` alone, inside it | 171s |
| `check-gate.sh --fast` | ⭐ 41s |

⚠ **`--fast` exists because of the first two rows.** A gate too slow to run
before each commit is a gate run once at the end, which is where the list got
retyped from memory in the first place. It skips `check-twins` and nothing
else, and reports it as a skip.

### ⛔ Three defects this found, two of them its own

**1. It hung for ten minutes.** `check-gate` runs `check-twins`, and adding
`check-gate` to `check-twins`' pair list made them call each other without
bound. It left twenty stray `sh` processes, and those held their own script
files open, so the next write to `check-twins.sh` failed with `EPERM` on the
atomic rename. ⭐ **Two rules in this tree predicted both halves**:
[`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 9 on
unbounded commands, and section 7 on a running binary holding its own file.
A recursion guard now breaks the cycle at both ends.

**2. It reported a skipped analyzer as a passed check.** The first version
scored `check-powershell` as one entry. That check exits 0 whether the analyzer
ran or was absent, so with the analyzer mutated to look uninstalled the gate
printed `ok powershell (parse + analyzer)`. ⛔ **That is the exact row in
[`../docs/conventions/forbidden-patterns.md`](../docs/conventions/forbidden-patterns.md)
this file's own header cites**, committed by the file citing it. The parse and
the analyzer are now scored separately, off a fixed `analyzer=` status line
rather than off prose.

**3. `check-gate.ps1` shipped without a UTF-8 BOM** and PSScriptAnalyzer caught
it on the first run, as `PSUseBOMForUnicodeEncodedFile`. It holds non-ASCII, so
Windows PowerShell 5.1 would have decoded every marker as the system code page.
[`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 8 names
this and the analyzer is the check that holds it.

**Mutation proof.** ⛔ Each planted, run, and read unpiped.

| planted | result |
| --- | --- |
| an unused parameter and a plural-noun function in a tracked `.ps1` | `check-powershell` exit 1, three findings named with rule, file and line |
| the analyzer module made to look absent | `SKIP  PSScriptAnalyzer -- not installed on this host`, gate exit 0, ⭐ **and the skip named in the summary line** |
| a status changed in `INDEX.md` alone | `check-record` exit 1, seven problems, both files named |

⚠ **What is NOT proven.** The gate has not been seen to fail on a real
`check-docs`, `check-no-secrets` or `line-endings` defect in this session,
because none was planted for those three. They are pass-through delegations to
checks with their own mutation proofs, and the delegation is what was tested.

---

## TOOL-01. A record checker, so the counts cannot disagree with the rows

**Source** [`../docs/methodology/work-todo.md`](../docs/methodology/work-todo.md),
which calls this the model's one mechanical hazard and says to automate it.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

⚠ **Half done.** The reader exists as `scripts/common/check-record.sh`; the
writer does not, so the arithmetic is still manual and the reader is what
catches it. The entry stays open until both exist.

⭐ **That paragraph was true when it was written and is not now.** Both halves
exist. It is kept rather than edited because it is the reason the entry was
still open, and the closure below is what changed it.

**Problem.** Closing one entry moves several numbers: the index totals, the
priority table rows, and the record's own counts. Doing that arithmetic by hand
is how a published record says an entry is open beside an entry saying done.

**Premise.** ⭐ Measured: the reader was written this session and caught a real
disagreement on its first run, before any of it was committed.

**Approach.** Two scripts. ⚠ Only the reader is written.

- **The reader**, and ⭐ it runs as a gate, so a count that disagrees with the
  rows cannot reach a commit. It asserts that every entry has an index row and
  every row an entry, that no status disagrees between the two, and that the
  declared counts match the rows.
- **The writer**, which moves a status and re-derives every count. Not written.
  Until it exists the arithmetic is manual and the reader is what catches it.

**Decision.** Reader first, on purpose. The reader alone turns a silent
inconsistency into a failed gate, which is the whole of the documented damage.
The writer only saves typing, and a writer without a reader would be a second
thing to trust.

**Prove.**

```bash
sh scripts/common/check-record.sh
```

Exit 0 on a consistent tree. ⛔ Mutation-prove it: change one status in
`INDEX.md` without changing the entry, confirm exit 1 naming both files, then
put it back.

### Closed 2026-08-27

**What changed.** `scripts/common/set-record.mjs`, the writer this entry has
been open for. It moves a status in both places and re-derives every count from
the rows.

⭐ **It does not run the reader and report green.** A writer that grades its own
work is one bug away from hiding the bug, and this entry's own Decision says the
reader has to assert independently. It prints the command; `check-gate` runs it.

⚠ **Node, and no PowerShell twin**, for the reason `write-file.mjs` has none and
[`../scripts/README.md`](../scripts/README.md) now records: a twin here is a
second implementation of table arithmetic, in the one file whose entire job is
that the arithmetic is right.

**Acceptance, and it moved all seven numbers.** `WSL-06` was taken to `done`
and back purely as the test:

```text
  TODO/wsl-ephemeral.md: WSL-06 status -> done
  TODO/INDEX.md: WSL-06 status -> done
  TODO/INDEX.md: counts -> total 15  open 9  blocked 0  done 6
  TODO/INDEX.md: priority table, 2 row(s)
  TODO/PROGRESS.md: counts -> total 15  open 9  blocked 0  done 6
```

⭐ Then the **independent** reader, unpiped:

```bash
sh scripts/common/check-record.sh
```

```text
record ok: 15 entries (9 open, 0 blocked, 6 done), counts agree with rows
```

**Mutation proof**, exactly as the Prove above specifies. `WSL-07` set to
`done` in `INDEX.md` alone:

```text
record check failed, 7 problem(s):

  WSL-07: index says 'done', TODO/wsl-ephemeral.md says 'open'
  TODO/INDEX.md: declares open 10, rows say 9
  TODO/INDEX.md: declares done 5, rows say 6
  TODO/INDEX.md: P2 declares open 4, rows say 3
  TODO/INDEX.md: P2 declares done 1, rows say 2
  TODO/PROGRESS.md: declares open 10, rows say 9
  TODO/PROGRESS.md: declares done 5, rows say 6
```

⛔ Exit 1, both files named, and the mutation restored afterwards.

⚠ **The writer's refusals were tested and are not decoration:** an id with no
row exits 1 naming it, and a status outside `open|blocked|done` exits 1 listing
the three. Neither wrote anything.

---

## TOOL-03. `git-sync.ps1` bound a gate string to the author identity

**Source** ⭐ **Found by using it**, while bumping the `Azathothas/TEMPLATE` pin
at the end of the `WSL-06` to `WSL-11` batch. Not reported by anything.
**Category** tooling, **Priority** P0, **Effort** S, **Status** done

**Problem.** `git-sync.ps1` made a commit whose author and committer were
`sh scripts/common/check-control-bytes.sh <sh scripts/common/check-no-secrets.sh --public>`,
and then printed `identity verified: ... author and committer`. ⛔ **The one
script whose stated job is enforcing the identity rule invented an identity and
called it verified.**

**Premise.** ⭐ **Measured, by reproducing it.** The call was:

```powershell
pwsh -NoProfile -File scripts/common/git-sync.ps1 -Message "..." -BodyFile msg.txt -Gate "a","b","c","d"
```

⛔ **`-File` does not take PowerShell expressions.** The calling shell evaluates
`"a","b","c","d"` and hands the child **four separate command-line arguments**.
The child binds the first to `-Gate` and the remaining three **positionally**,
onto whichever parameters are still free **in declaration order**. `-Message`
and `-BodyFile` were already given by name in that call, so the three landed on
`-Name`, `-Email` and `-Branch`. One gate ran, two gates became a person, and
one became a branch.

⚠ **Which parameters absorb the overflow depends on which were named**, so the
damage moves with the call. Given `-Message` alone, the same four strings put
one in `-BodyFile` and the other two in `-Name` and `-Email`. That is the
argument against fixing this by reordering the parameter block.

The push is what failed, with `fatal: invalid refspec 'sh scripts/common/check-changelog.sh'`.
⚠ **The push failing is luck, not a guard.** Had the fourth string been absent,
the commit would have gone to the remote under a fabricated author.

⚠ **The identity check could not catch it.** It asserts that author equals
committer, which was true: both were the same wrong string. Nothing asserts
that an identity is a person, and nothing can.

**Approach.** `[CmdletBinding(PositionalBinding = $false)]` on the parameter
block. A stray positional argument then fails to bind and the script refuses to
run at all, which is the loud version of what happened silently.

⛔ Not a validation pattern on `-Name`. An identity is not a shape a regex
knows, and a rule that rejects unusual names would be wrong in the other
direction.

**Decision.** Turn positional binding off rather than reordering the parameters
so the harmless ones absorb the overflow. Reordering makes the misbinding land
somewhere less damaging, which is a way of surviving the bug rather than
removing it. ⚠ **`-Message` positionally is a loss**, and it is a small one: no
caller in this tree uses it, and every documented example names the parameter.

**Prove.** ⛔ Read the exit code from the process that produced it, unpiped.

```powershell
pwsh -NoProfile -File scripts/common/git-sync.ps1 -Message x -NoPush -Gate "a","b","c","d"
```

It refuses to bind, exits non-zero, and no commit is made.

⚠ **Not `-Check`.** `-Check` returns before the gates run and never reads
`-Name` or `-Email`, so it exits 0 whether the binding is right or wrong. See
the mis-verification below.

### Closed 2026-08-27

**What changed.** One attribute, `[CmdletBinding(PositionalBinding = $false)]`,
and a comment above it naming the incident.

⚠ **`git-sync.sh` does not share the defect and was checked rather than
assumed.** It reads `--gate` with a `case` in a `while` loop, so a bare argument
is an explicit error branch and there is no positional binding to abuse.

**Mutation proof.** ⛔ The defect was measured on the shipped code, which is the
strongest form: not a simulated revert, the real thing, in a real repository.

```text
2026-08-27T11:13:53Z git-sync: committed f5e8afa wsl-ephemeral: bump the ToolKit pin to ea5d483
2026-08-27T11:13:53Z git-sync: identity verified: sh scripts/common/check-control-bytes.sh
                               <sh scripts/common/check-no-secrets.sh --public>, author and committer
2026-08-27T11:13:53Z git-sync: pushing sh scripts/common/check-changelog.sh to origin
fatal: invalid refspec 'sh scripts/common/check-changelog.sh'
git-sync: git push failed
```

```text
author:    sh scripts/common/check-control-bytes.sh <sh scripts/common/check-no-secrets.sh --public>
committer: sh scripts/common/check-control-bytes.sh <sh scripts/common/check-no-secrets.sh --public>
```

⭐ **`identity verified` is printed one line under the fabricated identity.** That
is the sentence this entry exists to stop being printable.

**Acceptance, after the fix.** Every code read from the process that produced it.

A stand-in carrying `git-sync`'s exact parameter block, handed the four gate
strings that caused the incident:

| positional binding | what bound |
| --- | --- |
| ⛔ **on**, the shipped state | `Gate=[check-docs.sh]`, `Message=[subject]`, **`Name=[sh scripts/common/check-no-secrets.sh --public]`**, **`Email=[sh scripts/common/check-changelog.sh]`**, exit 0 |
| ⭐ **off**, the fix | `A positional parameter cannot be found that accepts argument 'sh scripts/common/check-control-bytes.sh'`, **exit 1** |

And the real script, with the same argv:

| call | exit |
| --- | --- |
| `-Message x -NoPush -Gate "a","b","c","d"` | ⭐ 1, refused at binding, nothing ran |
| `-Message "..." -BodyFile msg.txt -Gate "sh scripts/common/check-gate.sh --fast"` | 0, unchanged, and it is what every commit in this batch used |

### ⚠ The first verification of this fix was wrong, and how it was wrong matters

⛔ **`-Check -Gate "a","b","c","d"` exited 0 with the fix in place**, and was
briefly read as the fix not working. Two mistakes, both in this repository's own
rules:

1. ⛔ **The exit code was read through a pipe.** The call ended in
   `| Select-Object -First 4`, which can stop the upstream early and leave
   `$LASTEXITCODE` holding the previous command's value.
   [`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 2, and
   the fifth absolute in [`../docs/AGENTS.md`](../docs/AGENTS.md).
2. ⛔ **`-Check` cannot show this defect at all.** It returns before the gates
   run and never reads `-Name` or `-Email`, so it exits 0 whether they were
   bound from a gate string or not. A test whose name claims more than it
   checks is its own row in
   [`../docs/conventions/forbidden-patterns.md`](../docs/conventions/forbidden-patterns.md).

⭐ Re-run unpiped, against a call that actually reaches the binding, the fix
refuses on both hosts. Written down because a fix verified by the wrong command
is indistinguishable from a fix that works, until it is not.

**What was done about the commit it made.** ⚠ It never reached a remote: the
push is what failed. It was reset with `git reset --soft HEAD~1` and remade,
and the pin bump that eventually landed in `Azathothas/TEMPLATE` as `83f573c`
carries the correct author. ⛔ **No history was rewritten anywhere published.**

**Consumers.** ⚠ `Azathothas/TEMPLATE` carries its own copy of this script and
therefore its own copy of this defect, because that is where this one came from.
⛔ **Not fixed there in this session**: that repository is read-only to this one
except for the pin, and a fix there is its own change with its own gate. It is
named here so the next session working in that tree has it written down.

---

## TOOL-04. Two rules the conventions state and nothing checked

**Source** Issue 4, which asks for the scripts copied from
`Azathothas/TEMPLATE` to be iterated on, and for that template's non-essential
scripts to move here. `check-markers` and `check-one-home` exist there and did
not exist here.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

**Problem.** [`../docs/conventions/prose.md`](../docs/conventions/prose.md)
states two rules a machine can hold and nothing held either: that the only
characters outside ASCII are the five it defines, used sparingly, and that every
fact lives in exactly one document. ⛔ `check-docs.sh` enforced the character
half over markdown alone, which is how every script in the tree went unchecked
for it.

**Premise.** ⭐ **Measured by running the two checks from a clone of
`Azathothas/TEMPLATE` against this tree, before importing either.** 167 marker
problems and 17 two-home sentences. Both numbers are in `DOC-02` and `DOC-03`,
which are the entries that cleared them.

**Approach.** Copy both pairs, adapt what names a file only that template has,
and wire them into the gate, into `check-twins.sh` and into CI on both hosts.

⛔ **The adaptation is the work, not the copy.** `check-one-home` exempts the
entry-point routers from each other and named three files, two of which do not
exist here; it now names `AGENTS.md` and `docs/AGENTS.md` and nothing else. Both
headers carried measurements taken in that template's tree and now carry this
one's beside them.

⚠ **`check-docs` loses the character rule in the same change.** Two checks
enforcing one rule is two places for it to be wrong, and they would have been
wrong differently: `check-docs` strips fenced blocks before it looks and a
whole-tree scan that did not would refuse the page naming the character it bans.

**Consumers.** None. New checks, and no existing interface moved.

**Prove.**

```bash
sh scripts/common/check-gate.sh --fast
```

Both names appear in the run and both pass.

---

### Closing

**Closed 2026-08-29T15:18:27Z.** Four files imported, adapted, and wired into
`check-gate.sh`, `check-gate.ps1`, `check-twins.sh` and both CI jobs. The gate
went from thirteen entries to fifteen.

⚠ **The two new pairs take `check-twins` from ten comparisons to twelve**, and
the `fill-license` row restored by `TOOL-07` makes thirteen. The 208-second
full-run figure both gate headers carried stopped describing this tree, so it
was re-taken rather than adjusted: 379s full, 270s for `check-twins` alone,
measured 2026-08-29.

---

## TOOL-05. `check-remote-items` reported red for an item that only needed reading

**Source** Found while running the gate against this tree on 2026-08-29, with
four issues open.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

**Problem.** Two defects in one file, and `Azathothas/TEMPLATE` had already
fixed both in its copy.

1. ⛔ **An unread item was treated as a failed check.** Any repository with an
   open issue was permanently red, which is how a check stops being read: the
   one state it cannot report is the state it exists for.
2. ⛔ **The two modes disagreed about the same tree.** Text exited 1 and
   `--json` exited 0, so a gate runner saw green where a person saw red. And
   `--json` printed the whole human report on stdout first, so piping it into a
   parser failed while every other check here was machine-readable.

**Premise.** ⭐ **Both reproduced here before the fix**, on this tree with its
four open issues:

```text
text mode  rc=1
json mode  rc=0
json stdout begins with the human report, so it does not parse
```

**Approach.** Take that template's version of both halves. ⛔ Not a rewrite: the
fix is one exit expression computed once and shared by both modes, plus a
file-descriptor swap at the top so the human report goes to stderr under
`--json`. Re-deriving it here would be a second implementation of a fix that
already exists.

**Consumers.** None. The script is not fetched by anything; it is run by
`.github/workflows/remote-items.yml` in this repository.

**Prove.**

```bash
sh scripts/common/check-remote-items.sh --json
```

Exit 0 with four issues open, and stdout parses as one JSON document.

---

### Closing

**Closed 2026-08-29T15:18:27Z.**

```text
{"schema":"check-remote-items/1","problems":0,"needs_human":1,"open_prs":0}
```

⭐ **All four combinations agree**: both halves, both modes, exit 0, and the
`.ps1` twin printed the same document.

⚠ **The weekly workflow was red for as long as an issue was open**, which is
every week since the first one was filed. Nothing was wrong with the tree it was
reporting on.

---

## TOOL-06. `check-gate.ps1` skipped six checks on the host it exists for

**Source** Found while wiring `TOOL-04`'s two new checks into both halves of the
gate runner.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

**Problem.** ⛔ **The PowerShell gate runner shelled out to the `.sh` half of
every twinned check, and skipped all six when no POSIX shell was found.** Its own
header says it earns a twin because a native PowerShell session may have no `sh`
at all, and [`../scripts/README.md`](../scripts/README.md) says to run the `.ps1`
half on Windows. It was the one place not doing either.

⚠ On a machine with Git Bash the defect is invisible: everything runs and
everything passes. It fires only on the machine the twins were written for, and
there it reports six skips and a green exit.

**Premise.** Read at `7127ff7`, in the branch taken when no shell is found: six
skip calls naming `check-docs`, `check-placeholders`, `check-control-bytes`,
`check-record`, `check-changelog` and `check-no-secrets`, each with the reason
`no POSIX shell on this host`, beside an else branch running the `.sh` half of
each.

⛔ **And the line-endings check was worse than skipped.** It sat inside the shell
branch and needs no shell of either kind, so on a host without one it was neither
run nor reported. The counts still added up and the name was simply absent.

**Approach.** One helper, `Invoke-PsCheck`, that runs a check's PowerShell twin
through this same host, found by path rather than by the name `pwsh` because a
5.1 caller must get 5.1 back. Every twinned check goes through it. The
line-endings check and the probe move out of the shell branch. What still needs
`sh` is what has no twin: `sh -n`, `shellcheck`, and `check-twins.sh` itself.

⭐ **This also makes the `check-gate` row in `check-twins.sh` worth more than it
was.** The two halves now run different implementations of every twinned check
to reach the same counts, so that one comparison exercises both.

**Consumers.** None. A gate runner is not fetched by anything.

**Prove.**

```bash
sh scripts/common/check-twins.sh
```

The `check-gate` pair agrees, which it can only do if both halves ran the same
number of checks and got the same answers.

---

### Closing

**Closed 2026-08-29T15:18:27Z.**

⚠ **The no-shell path is reasoned, not measured.** This machine has Git Bash and
removing it to prove the branch was not worth the disruption, so what was
verified is that every check now runs through its twin here and that the two gate
halves agree. ⭐ What would have had to be true for a measurement: a Windows
session with no `sh`, no `bash` and no Git for Windows on `PATH`, and nothing at
the two fallback paths `Get-PosixShell` probes.

---

## TOOL-07. The helpers `Azathothas/TEMPLATE` is dropping move here

**Source** Issue 4, and `Azathothas/TEMPLATE` issue 9, which proposes removing
its non-essential scripts and pointing at this repository instead. Ruled by the
operator on 2026-08-29.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

**Problem.** Two general-purpose helpers live only in a template repository,
where every project that starts from it gets a copy and none of the copies gets
a fix. This repository exists so a tool has one home.

**Premise.** Read in a clone of `Azathothas/TEMPLATE` at `6eaf4b5`. `deslop` is
an inventory of the files in a tree that address a reader as an agent, with an
apply mode that removes them; `fill-license` writes a `LICENSE` from one of
twelve SPDX texts and refuses four of them, because rewriting the notice in the
GPL family or in SPDX's ISC instance attributes the software to somebody else.

⛔ **`mine-repo` stays there**, on the operator's ruling in that repository's
issue 6: it encodes a methodology rather than a general job.

**Approach.** Copy both pairs and the `LICENSES/` texts `fill-license` reads,
adapt what names a file only that template has, and restore the `fill-license`
comparison in `check-twins.sh`, which had been removed along with the licences.

⛔ **Fix the defect both `deslop` halves carried while copying them.** They
removed files in a loop and then printed the count they had planned to remove:
an unconditional fallback in the sh half, and an unconditional count beside a
suppressed `Remove-Item` in the PowerShell one. Both now read the state back and
report what actually went, and exit 1 naming whatever survived. That is a row in
[`../docs/conventions/forbidden-patterns.md`](../docs/conventions/forbidden-patterns.md),
and it is the same shape `WSL-04` took out of this repository's other deleter.

⚠ **`deslop` is aimed at another tree.** Run here with its apply mode it removes
this repository's own router and methodology, which are content it wants. Both
headers say so now.

**Consumers.** None yet. ⭐ If `Azathothas/TEMPLATE` acts on its issue 9, it
becomes one, and that is a change in that repository.

**Prove.**

```bash
sh scripts/common/check-twins.sh
```

The eight fillable licences are byte-identical between the two implementations
and all four refusals hold in both.

---

### Closing

**Closed 2026-08-29T15:18:27Z.**

⭐ **`fill-license` reproduces this repository's own `LICENSE` byte for byte**
from `--id 0BSD --holder Azathothas`, which is a stronger check than the twin
comparison: it says the tool agrees with a file nobody generated with it.

⚠ **`GPL-3.0-only` exits 1 and writes nothing**, verified unpiped. A version
that stopped refusing would corrupt an attribution and exit 0 doing it.

---

## TOOL-08. The CI step that parses the workflows had never parsed one

**Source** Found on 2026-08-29 while validating a change to
`.github/workflows/ci.yml`, by running that step's own payload on this machine
before pushing it.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

**Problem.** ⛔ **The `yaml parses` step iterated zero files, printed nothing and
exited 0**, for as long as it had existed. Every workflow edit in this
repository's history went through a CI job that reported success over a file it
had not opened.

⚠ **The failure is the quiet one.** Nothing errored, the step was green, and its
output was an empty block that nobody scrolls to. A broken workflow would have
been caught by the workflow failing to run, which is a worse and later signal
than the check that existed to prevent it.

**Premise.** ⭐ **Reproduced on this machine on 2026-08-29** before anything was
changed:

```text
glob.glob('**/*.yml', recursive=True)  ->  []
pathlib.Path('.').rglob('*.yml')       ->  3 files, all under .github/
```

Python's `glob` does not descend into a directory whose name begins with a dot,
and every yaml file in this repository is under `.github/`. ⚠ The expression is
correct in a tree whose yaml sits anywhere else, which is why it survived review:
it is wrong about this tree specifically.

**Approach.** Enumerate with `git ls-files -z` rather than with `glob`, which is
what every check under `scripts/common/` already does and which cannot have this
class of blind spot. ⭐ **And assert the count before the verdict**, so the step
refuses an empty scope instead of reporting green over it. `check-one-home.sh`
carries the same rule for the same reason: a guard that cannot tell "nothing
wrong" from "nothing examined" is not a guard.

⚠ **`chr(0)` rather than a backslash escape** for the separator. The payload
crosses a shell on its way into `python3 -c`, and
[`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 1 is the
measurement behind not writing one there.

**Consumers.** None. A workflow is not fetched by anything.

**Prove.**

```bash
uv run --with pyyaml python -c "import subprocess, sys, yaml"
```

⚠ That line only establishes the interpreter. The acceptance is the step's own
payload, run on this machine, reporting a non-zero file count and exit 0, and
the same payload with a pattern that matches nothing exiting non-zero.

---

### Closing

**Closed 2026-08-29T15:18:27Z.**

```text
ok   .github/dependabot.yml
ok   .github/workflows/ci.yml
ok   .github/workflows/remote-items.yml
3 file(s) parsed
rc=0
```

⭐ **The guard was mutation-proven**, which is what separates this from the
version it replaces:

```text
no yaml file in scope, so this step cannot report a pass
rc=1
```

⚠ **Three files where the step had been reporting on none.** The CI logs that
would show the empty output are past their retention, so what is recorded here
is the local reproduction of the expression rather than a log line.

---

## TOOL-09. `check-docs.ps1` collapsed `..` with a regex that matches `..`

**Source** found on 2026-08-30, when the two halves of the twin disagreed about a tree neither had seen before.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

`check-docs.ps1` reported seven correct links as broken, and its `sh` twin
reported the same tree clean. Every one of the seven was in a file three
directories deep, which nothing in this repository was until this session put
the WSL tool under `scripts/windows/wsl-toolkit/`.

```text
scripts/windows/wsl-toolkit/wsl-toolkit.md:172 broken link -> ../../../docs/public/README.md
```

That file exists. A gate that reports a defect which is not there is worse than
one that misses a defect: it sends a reader after nothing, and the reader's only
way out is to distrust the check.

## Premise

⭐ **Measured by reading both halves, after the disagreement made it obvious
which one to doubt.** The `sh` half asks the filesystem, `[ -e "$dir/$target" ]`,
which is correct by construction. The PowerShell half hand-rolled a normaliser:

```text
while ($norm -match '[^/]+/\.\./') { $norm = $norm -replace '[^/]+/\.\./', '' }
```

⛔ **`[^/]+` matches `..` itself.** On
`scripts/windows/wsl-toolkit/../../../docs/x` the global replace consumes
`wsl-toolkit/../` and then, continuing from where it stopped, consumes `../../`
as one more segment-and-parent pair. The result is
`scripts/windows/docs/x`, which does not exist.

⚠ **It was invisible for as long as nothing in the tree was three deep**, which
is exactly the shape `scripts/README.md` already warns about for the twins: a
scope difference with nothing to exercise it is a difference nothing reports.

## Approach

Let the framework resolve the path. `[IO.Path]::GetFullPath` on the joined path,
tested with `Test-Path`, and the repo-relative form derived by trimming the root
prefix off the absolute answer. That is the same thing the `sh` half does, by the
same authority.

⛔ **Do not fix the regex.** A correct one is writable, with a negative
lookahead, and it would be a second implementation of path resolution living
beside a correct one that is already free.

## Consumers

None. This is a check, and no other repository fetches it.

## Prove

```bash
sh scripts/common/check-docs.sh --json
```

```bash
pwsh -NoProfile -File scripts/common/check-docs.ps1 -Json
```

Byte-identical JSON from both, which is what `check-twins.sh` compares, and a
planted three-deep broken link refused by both.

---

## Closing

**Closed 2026-08-30T09:10:00Z.** Both halves now agree exactly:

```text
{"schema":"check-docs/1","problems":0,"files":42,"links":460,"shell_blocks":120}
{"schema":"check-docs/1","problems":0,"files":42,"links":460,"shell_blocks":120}
```

⭐ **Mutation-proved, because a fix to a guard is a guard nobody has watched
refuse.** A broken link three levels up was planted and both halves named it:

```text
scripts/windows/wsl-toolkit/selftest.md:86 broken link -> ../../../docs/nope/nothing.md
ps exit=1
```

⚠ **What found this was the twin comparison, not a reading**, and neither half
was run against a three-deep file before this session created one. ⭐ The lesson
already in `scripts/README.md` is the right one and it now has a second incident:
prove a scope rule with a fixture rather than trusting the comparison to notice.
`docs/conventions/forbidden-patterns.md` carries the regex as a row.

---

## TOOL-10. `check-no-secrets.ps1` could not match a Windows home path at all

**Source** found on 2026-08-30 by the full gate, when the two halves disagreed about a build transcript pasted into an entry.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

A build transcript pasted into `TODO/wsl-ephemeral.md` carried an absolute path
with the operator's username in it. This repository is public, and
`docs/public/README.md` names exactly that as a thing that must not be
published: it is not a credential, it is a map.

⛔ **The `sh` half caught it. The PowerShell twin reported the tree clean.** The
twin is the half that runs on the host that produces such paths, so the check
that keeps a username out of a public repository was blind on the only machine
that could put one there.

## Premise

⭐ **Measured by reading the two expressions side by side, after the gate's two
halves gave different answers on one tree.**

```text
sh   ([A-Za-z]:[\\/]Users[\\/]|/home/|/Users/)[A-Za-z0-9._-]+
ps   ([A-Za-z]:[\/]Users[\/]|/home/|/Users/)[A-Za-z0-9._-]+
```

⛔ **Inside a .NET character class `\/` is just `/`.** The backslash escapes a
character that was never special, so the class matched a forward slash alone and
a drive-letter path with backslash separators could not match. The `sh` half's
`[\\/]` is a two-character class and matches both.

⚠ **Nothing about the two lines looks different at a glance**, which is why this
survived: the twin was written from the sh half and the escape was dropped in
transcription.

## Approach

One character class, in the twin: `[\\/]` in both positions.

⛔ **Do not narrow the sh half to agree.** The sh half is right, and making two
implementations agree by breaking the correct one is the failure mode a twin
exists to prevent.

## Consumers

None. This is a check, and no other repository fetches it.

## Prove

```bash
sh scripts/common/check-no-secrets.sh --public --json
```

```bash
pwsh -NoProfile -File scripts/common/check-no-secrets.ps1 -Public -Json
```

The same `findings` count from both, and a planted Windows home path named by
both.

---

## Closing

**Closed 2026-08-30T09:35:00Z.** The twin's class is `[\\/]`, and the pasted
path was elided from the entry rather than left with the check narrowed around
it.

```text
{"schema":"check-no-secrets/1","findings":0,"public_rules":true,"history_scanned":false}
{"schema":"check-no-secrets/1","findings":0,"public_rules":true,"history_scanned":false}
```

⭐ **Mutation-proved on both halves**, because agreement on a clean tree is also
what two broken checks produce:

A drive-letter home path with backslash separators was appended to
`TODO/SUMMARY.md`, and **both halves named the same file and the same line
number**, which neither had done before the fix:

```text
=== sh half ===
TODO/SUMMARY.md:37:A planted path: (the path, not reproduced here)
=== ps twin ===
TODO/SUMMARY.md:37:A planted path: (the path, not reproduced here)
```

⚠ **The planted path is not reproduced above, and that is the check working on
its own record.** It was pasted verbatim first, and the next run of the fixed
check reported this entry as the finding. A mutation's evidence is the file and
the line it was found at; the string itself is the thing the rule exists to keep
out of a public tree.

⚠ **What found this was `--fast`, by not running.** The local gate skips
`check-twins`, and `check-no-secrets` passed its PowerShell twin all session. The
full run is what surfaced it, which is the argument for running the full gate
before a push rather than only `--fast`, exactly as `check-gate.sh`'s own header
says.

⛔ **Second twin divergence this session**, after `TOOL-09`. Both were in a check
rather than in the code being checked, both were invisible until a tree existed
that exercised them, and both were found by comparison rather than by reading.

---

## TOOL-11. CI does not run Windows PowerShell 5.1, which is where every P0 has been

**Source** the operator, 2026-08-30. It was on the list this session put to them and they took it; the gap it names had been an open question for a week.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

CI's Windows job runs PowerShell 7 only. Both P0 defects this tool has ever had
lived in Windows PowerShell 5.1, and neither was visible on 7:

- `WSL-12`, `-Action New` failing outright on 5.1;
- the double quote 5.1 drops when it builds a child process's argument list.

⚠ **This session had to check 5.1 by hand**, twice, and the last session carried
"the stream log has not been run under 5.1" as an open question for a week
because nothing automatic could answer it.

## Premise

⭐ **Measured on 2026-08-30**: the selftest passes under both hosts on this
machine, 117 cases each, and `windows-latest` ships `powershell.exe` as standard,
so the job needs nothing installed.

⚠ **The two hosts genuinely differ where this tool is sensitive.**
`-Action Doctor` measures the clock granularity and answers 100 ns on 7.6.5
against 513,600 ns on 5.1, on one machine, the same minute. A suite that runs on
one of them is a suite that has not been run.

## Approach

One step in the existing Windows job, beside the pwsh 7 one: the selftest under
`powershell.exe`, with the exit code read from the process.

⛔ **Beside, not instead.** Two hosts is the point; replacing one with the other
trades a blind spot for a different blind spot.

⚠ **Assert the case count there too**, as the pwsh step already does. A suite
that stopped early exits 0 over a smaller suite on either host.

## Consumers

None. This is CI.

## Prove

```bash
gh run list --repo Azathothas/ToolKit --workflow ci.yml --limit 1
```

A green run whose Windows job shows both selftest steps, and a red one when a
5.1-only defect is planted.

## Closing

**Closed 2026-09-10.** One step in the Windows job, running the selftest under
`pwsh` and under `powershell.exe` and comparing what the two report. From the
run on `0f711db`:

```text
pwsh 7: 131 case(s) over 36 function(s)
5.1   : 131 case(s) over 36 function(s)
```

⭐ **THE COUNTS ARE COMPARED, NOT TYPED.** A number written into the workflow
would be a number to update on every case added, and a suite that stopped early
exits 0 over a smaller suite on either host. Two hosts running one file must
reach one count.

And the planted half, in a copy of the tree with a PowerShell 7 ternary appended
to the bundle:

```text
--- pwsh 7 ---
{"schema":"wsl-toolkit-selftest/1","cases":131,"failed":0,"functions":36}
pwsh7-exit=0
--- Windows PowerShell 5.1 ---
selftest: ...\wsl-toolkit.ps1 does not parse; check-powershell.ps1 owns that verdict.
ps51-exit=1
```

⛔ **The old job was green over exactly that.** It ran `pwsh` alone, so a
construct 5.1 cannot parse reached a release without one red check.

⚠ **What this still does not cover** is a defect that needs a real distribution
to show itself. `windows-latest` has no WSL2, so the 5.1 evidence is over the
pure functions; `WSL-12`, the P0 this entry cites, was in a path only a real
`-Action New` reaches. That gap is the operator's host and it is named rather
than papered over.

---

## TOOL-12. nothing checks that a published release can be consumed

**Source** the operator, 2026-08-30, accepting it and asking for the weekly re-check as well.
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

`release.yml` verifies the tree, builds, tests and publishes. Nothing then checks
that the thing it published can be fetched and run. A release with a missing
asset, a wrong name in `SHA256SUMS` or an unrunnable file would be reported as a
successful publish.

⚠ **This session verified the first release by hand, once**, from an empty
directory holding only the launcher. That proves the path worked on 2026-08-30
and says nothing about the next one.

## Premise

⭐ **Measured, by doing it**: a bare `launcher.ps1` with
`-LauncherRelease wsl-toolkit-v1.0.0` resolved the release, downloaded both
assets, matched the published digest and ran `-Action Doctor`, exit 0.

⭐ **`-Action Doctor` needs no WSL for most of its rows**, which is what makes
this cheap on a runner: it reports what is absent rather than failing.

## Approach

Two things, and the second is the one the operator added.

1. A job in `release.yml` after publish: fetch with the launcher into a scratch
   directory, verify, run `-Action Doctor`, read the exit code.
2. A scheduled workflow that does the same against the latest release weekly, so
   a release that STOPS being fetchable is reported rather than discovered by a
   consumer. ⚠ The realistic causes are not a bad publish: a moved asset, a
   changed proxy allowlist, an API shape change. None of those is visible at
   publish time.

⛔ **The smoke must fetch over the network, not use the tree it just built.**
Using the local file would test everything except the thing that can break.

## Consumers

None directly. ⭐ It is the only automatic check that any consumer path works at
all, which is why it is worth more than its size.

## Prove

```bash
gh run list --repo Azathothas/ToolKit --workflow release.yml --limit 1
```

A publish whose smoke job is green, and a red one when the run is pointed at a
tag whose assets were removed.

## Closing

**Closed 2026-09-10.** Both halves, and the weekly one is the same definition
called on a schedule rather than a second copy.

`.github/workflows/release-smoke.yml` fetches a published release, verifies
every digest and drives the binary from a temp directory with no repository
present. `release.yml` calls it after `publish`; it also runs weekly against
whatever the latest release is then, because a release that STOPS being
fetchable is invisible at publish time.

Against `wsl-toolkit-v2.0.0`, from this host:

```text
consumer: 12 case(s) passed against wsl-toolkit-v2.0.0, 0 skipped.
CONSUMER_EXIT=0
```

and on a GitHub windows runner, where `wsl.exe` answers and no distribution can
be built:

```text
tag wsl-toolkit-v2.0.0: 12 case(s), 0 failed, 6 skipped
```

⭐ **PUTTING IT IN CI FOUND TWO DEFECTS IN IT, WHICH IS THE ARGUMENT FOR THE
ENTRY.** The suite had only ever run on a machine that can do everything, so
both were invisible.

1. **A property read on a missing field.** `Set-StrictMode -Version Latest`
   makes `$obj.absent` throw, including inside the `$null -ne $obj.absent` test
   written to tolerate it. A host with no WSL answers `doctor --json` without
   the field a host with WSL carries, so the case that allowed for that was the
   line that died on it.
2. ⛔ **A hand-rolled readiness probe, twice, and both were wrong.** It read
   `base status --json` and took anything but exit 2 as "jobs can run here".
   That is true on a machine with WSL and false on a runner with docker and
   none, so five job cases ran and every one FAILED over a host that was never
   going to work. ⚠ The second attempt read `ready --json` and gated on
   `route.wsl_callable`, which is a better question and still the wrong one:
   **wsl.exe IS callable on a GitHub windows runner** and a distribution still
   cannot be built there.

⭐ **The probe is `base ensure` now, which is the thing itself rather than a
signal that correlates with it.** It costs nothing extra because the first job
case had to run it anyway, and a host that cannot build a base skips the job
cases with the engine's own words attached. ⛔ A suite that fails where it
should skip is a suite whose red means nothing.

⚠ **What this still does not prove** is that a job runs on a runner, because a
GitHub windows runner cannot build a WSL2 distribution. Six of the twelve cases skip there and are counted as
skipped; the six that run are the ones a consumer meets first: the digests, that
the executable and the published script are one product, and that the tool
surveys a host from an empty state directory without building anything. The
other six are proved on the operator's machine, which is named rather than
implied.

---

## TOOL-13. The gate took thirteen minutes, and half of it was comparing two copies of every rule

**Source** the operator, on 2026-09-09, pointing at `Azathothas/pg-toolkit`,
which hit the same wall and answered it the same way.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

## Problem

`sh scripts/common/check-gate.sh` took about twelve minutes on this machine. A
session ran
`--fast` instead, which skipped `check-twins` and therefore skipped the one
check that compares the two implementations of every rule. So the expensive
half was never run by the people it was written for, and the cheap half was
running eighteen separate processes over the same tree.

## Premise

Measured on this host on 2026-09-09: the `--fast` gate, 6m20s. `check-twins`
alone, 5m35s, because it runs the whole gate twice and then every other pair.
The remaining time is per-check process startup and re-reading the same files:
`check-markers` spawns one `awk` per file, and every check calls `git ls-files`
again.

⚠ The twin requirement is not the defect and was not wrong. A POSIX check
cannot be assumed to run on Windows, which is the default host here, and
[`../scripts/README.md`](../scripts/README.md) carries the measurement that
proved it: a native PowerShell session resolves `sort` to `Sort-Object` and
returns two of four distinct values without erroring. The defect is that
answering it with a SECOND implementation makes a third check necessary.

## Approach

Copy `pg-toolkit`'s `cmd/check` and `internal/checks` verbatim, then adapt each
rule to the semantics this repository already enforces. One binary, one tree
walk shared by every check, running natively on either host.

⛔ **A port is not the place to tighten a rule.** Every ported check keeps this
repository's own semantics, not the ones it was copied from: integer marker
density, the placeholder rule's Go-template and Actions exclusions, one-home's
table-row and heading skips and its router exemption, and this repository's own
index, priority table and state line for the record.

⛔ **Every documented command keeps working.** `scripts/common/check-*.sh` and
their `.ps1` twins become wrappers around one named check, so nothing a page or
a session already says has to be rewritten to keep running.

## Consumers

None. Nothing under `scripts/common/` is fetched by URL;
[`../docs/consumers.md`](../docs/consumers.md) has no row for a check.

## Prove

The whole gate green in under a minute, the same rules, with each ported check
shown to still refuse what it existed to refuse. `check-twins` green over the
pairs that remain.

## Closing

**Closed 2026-09-09T16:05:00Z.** `tools/check` is 17 checks in one binary. The
gate is about 30 seconds, including shellcheck, PSScriptAnalyzer, a rebuild of
both generated products and the full Go suite.

```text
$ time sh scripts/common/check-gate.sh
  ok     docs
  ok     markers
  ok     record
  ok     one-home
  ok     control-bytes
  ok     placeholders
  ok     shell
  ok     removals
  ok     line-endings
  ok     size
  ok     changelog
  ok     secrets
  ok     shellcheck
  ok     powershell
  ok     bundle
  ok     go
  ok     commits

VERDICT: the tree agrees with itself.

real    0m31.292s
```

⭐ **Two rules were written down here and enforced nowhere.**
[`../docs/conventions/prose.md`](../docs/conventions/prose.md) bans a list of
adjectives that assert quality instead of demonstrating it, and no check had
ever read a file for them. There were two live uses, `bulletproof` in
`shell.md` describing a transport and `elegant` in a sweep describing a closed
route. Both are gone, and the rule now has something enforcing it. ⚠ A word
inside a code span is a specimen rather than a use, which is the same exemption
the character rule makes and the reason this paragraph can name them.

⛔ **Copying the tree loader verbatim dropped a scope this repository had
chosen.** `pg-toolkit`'s `Load` reads tracked files only; every check here scans
tracked PLUS untracked-but-not-ignored, because `git ls-files` alone cannot see
a file that has never been staged, which is exactly when a new file is most
likely to carry a credential. A planted AWS key went unreported until the second
list was put back, which is what a verbatim copy costs and why each rule was
then read against its own predecessor rather than trusted.

⛔ **A correction, and the title above keeps the number it was written with.**
"Thirteen minutes" was never measured. What was measured on this host on
2026-09-09 is the `--fast` gate at 6m20s and `check-twins` at 5m35s on its own,
which `--fast` skips; the full run is their sum, about twelve minutes, and no
complete run was ever timed end to end. The premise holds and the figure was
loose, which is the difference this note exists to record. Found by auditing the
re-orientation prompt written at the end of the same session.

⚠ **`check-twins` survives and left the gate.** The pairs that are genuinely two
implementations are the doctor probe, `git-sync`, `check-binfmt`,
`check-remote-items`, `deslop` and `fill-license`. Comparing them costs minutes
and catches drift that only arrives when somebody edits one half, so CI runs it
on every push and the gate does not.

---

## TOOL-14. The last six shell pairs become one program, and `check-twins` goes

**Source** The operator's priority order on 2026-09-09, and
[`TOOL-13`](#tool-13-the-gate-took-thirteen-minutes-and-half-of-it-was-comparing-two-copies-of-every-rule),
which removed eighteen of the pairs and named the six it left.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

## Problem

Six tools in this tree are still written twice, in sh and in PowerShell:
`scripts/doctor/doctor`, `git-sync`, `check-binfmt`, `check-remote-items`,
`deslop` and `fill-license`. That is about 1,870 lines of shell and about the
same again of PowerShell saying the same things, and `check-twins.sh` exists
only to run both halves of each pair and compare their answers. It is measured
at 5m35s and it is no longer in the gate, so nothing runs it on a schedule.

⚠ **The twin requirement was never wrong.** A native PowerShell session resolves
`sort` to `Sort-Object`, which accepts `-u`, compares case-insensitively, and
returned two of four distinct values without erroring. A POSIX check cannot be
assumed to run on the default host here. Answering that with a second
implementation is what makes a third check necessary.

## Premise

Measured: `wc -l` over the six pairs gives 646, 302, 212, 254, 220 and 236 lines
on the sh side. `check-twins.sh` is 398 lines and its own header names exactly
these six as what is left for it to compare.

⭐ **The doctor's inventory already has one home in Go.**
`internal/toolkit/ToolCatalog()` carries it, and
`TestNativeInventoryCoversStandaloneProbe` parses `scripts/doctor/doctor.ps1`
and asserts the two agree row for row. So the largest of the six is already
half ported, and the test proving it is the thing that would be deleted.

## Approach

One Go module at `tools/repo`, subcommand per tool, the same shape
[`../tools/check/`](../tools/check/) already has. Each `scripts/**` script
becomes a wrapper that builds the binary into `.tmp/` and execs it, exactly as
[`../scripts/common/check.sh`](../scripts/common/check.sh) does.

⛔ **Not a second gate.** `tools/check` holds the rules this repository enforces
over its own tree. These six are host probes, a commit path, a licence writer
and two remote readers; folding them into the gate would make `check-gate` do
things that are not checks.

⛔ **The behaviour is ported, not redesigned.** Each script's header records what
it cost to learn, and every one of those refusals moves across: `fill-license`'s
table rather than a regex, `check-binfmt` reading the kernel rather than a unit's
exit code, `git-sync` refusing an attribution line rather than stripping it,
`doctor` exiting 0 over a missing tool because it is a probe.

⚠ **`check-twins.sh` disappears when the last pair does**, and
[`RULES.md`](RULES.md) section 2 and
[`../scripts/README.md`](../scripts/README.md) move in the same change.

## Consumers

⭐ **`Azathothas/TEMPLATE` ships these scripts**, so a consumer fetching one raw
URL gets a shell script today. [`../docs/consumers.md`](../docs/consumers.md)
says which rows are affected and whether a wrapper keeps each contract; a
consumer that fetches `deslop.sh` and runs it with no Go toolchain is a break,
and the wrapper says so by name rather than failing at a missing binary.

## Prove

```bash
sh scripts/common/check-gate.sh
```

Green, plus each ported tool's own acceptance: the same command run through the
old script and the new wrapper answering identically on this machine, recorded
per tool as it lands.

## Closing

**Closed 2026-09-10.** Five of the six moved into
[`../tools/repo/`](../tools/repo/), one Go module with a subcommand each:
`deslop`, `license`, `binfmt`, `remote-items` and `git-sync`. Each script and
its PowerShell twin is a wrapper now, so the documented commands and the raw-URL
fetch both keep working.

Each port was checked against the implementation it replaces rather than against
a reading of it:

```text
deslop              8 agent-facing files and the same reference count from all
                    three implementations on this tree.
fill-license        byte-identical output for the nine licences it fills, the
                    same three refusals, the same exit codes, and ISC under
                    --force matching too.
binfmt              31 handlers, kernel 7.2.0-WSL2-STABLE, read through
                    wsl:podman-machine-default. ⚠ The shell half did not
                    finish inside a ten-minute budget on the same host; the Go
                    one answered in seconds.
remote-items        both report problems 0, needs_human 0, open_prs 0.
git-sync            --check produces the same three lines and exit 0.
```

`check-twins.sh` compares four of the five as wrapper pairs, which proves the
FORWARDING rather than the rule, and that is a class this repository has already
been bitten by: after the gate was ported, a `.ps1` wrapper passed `-Json` to a
binary that takes `--json`.

### ⛔ The premise was wrong about the sixth, and the correction is the entry

**What was believed:** six pairs, `check-twins.sh` disappearing when the last one
does, and `RULES.md` section 2 with `scripts/README.md` moving in that change.

**What was measured:** `scripts/doctor/` cannot be ported, and
`check-twins.sh`'s own header already said so before this entry was written.
Its rule is that a twin exists only where a single implementation cannot run,
and the probe earns one because it RUNS BEFORE YOU KNOW WHAT IS INSTALLED. A
wrapper that builds a Go binary cannot be the first thing a session runs to find
out whether a Go toolchain is there: the probe would have to build the answer to
one of its own questions.

**What that changes:** the doctor pair stays, `check-twins.sh` stays for it, and
`RULES.md` section 2 narrows rather than going. Five of six is the end state,
not five of six so far.

⭐ **The entry was authored from a count rather than from the rule**, and the
rule was already written down in the file the entry proposed deleting. Reading
`check-twins.sh` before writing the approach would have caught it; reading it
before writing the CODE is what did.

### What the ports changed on purpose, and where each is stated

- `deslop`'s structured answer gains the file list and moves to `deslop/2`. The
  human output always listed them and the structured one made a caller run it
  twice.
- `fill-license` runs its over-replacement guard BEFORE it writes. The shell
  version wrote the file and then checked it, so a corrupted licence existed on
  disk for the length of the check.
- `git-sync --check --json` puts the document on stdout and its progress on
  stderr. Both went to stdout, so piping it into a parser failed;
  `check-remote-items` had the same defect and its header records it, and fixing
  one and not the other would leave two answers to one question in one directory.
- `binfmt` drops the `MSYS_NO_PATHCONV` and `MSYS2_ARG_CONV_EXCL` workaround,
  because `exec.Command` passes its argument list to `CreateProcess` untouched.
  `WSL_UTF8` stays: without it `wsl.exe` emits UTF-16LE.
- `remote-items` drops `jq` and `curl`. The second matters beyond tidiness: the
  shell version fetched `action.yml` from `raw.githubusercontent.com` with no
  credential, so a private action or a rate-limited runner read as "runtime
  unverified" rather than as what it declares. `gh` already holds the token.
- `remote-items` resolves an annotated tag in two hops. A tag object is not a
  commit, and most released actions use annotated tags.

⚠ **`deslop`'s reference count was left as it was.** Matching base names as well
as full paths took it from 23 to 30 on this tree, which is arguably the better
answer and is not what the shell did. A port that quietly changes a number its
caller reads is a port nobody can check, so it is a decision to make on its own.

---

## TOOL-15. The rule that could only ever speak after the fact

**Source** The operator, on 2026-09-10, after a commit crediting a tool reached
a protected `main`: "despite all the rules and conventions and checks, why does
this keep happening".
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

## Problem

It keeps happening because the instrument cannot fire in time.

`check commits` is the only rule in the gate whose subject is `git log` rather
than the tracked tree. Every session's procedure, written down in
[`RULES.md`](RULES.md) and followed here, is **run the gate, then commit**. At
the moment the gate runs, the commit being made DOES NOT EXIST. The rule reads
old commits, agrees with them, and reports green.

⛔ **It has never once prevented the defect it names.** It has reported it
afterwards, twice:

1. A session added a co-author trailer to eighteen commits. Recorded in the
   header of `tools/check/internal/checks/commits.go`, and the reason that file
   exists at all.
2. 2026-09-10, one commit, this session. The gate was run and was green, because
   the commit did not exist yet. CI caught it eleven minutes later, by which
   time it was pushed to a branch whose protection forbids a force push, and
   undoing it cost the operator's own intervention.

Both times the remedy was rewriting published history. That is the most
expensive remedy this repository has, and it was reached twice by a rule that
was never able to say no.

## Premise

Measured, not read:

- ⭐ **The gate is green over the tree at the moment the bad commit is
  made.** Reproduced deliberately: 17 checks, all ok, verdict "the tree agrees
  with itself", then a commit whose message carried the trailer. Nothing in the
  procedure was skipped.
- ⭐ **CI's checkout is shallow, so it reads exactly one commit.** `git log`
  in that checkout printed the tip alone, which is why CI reported four problems
  attributed to one hash rather than to the history.
- ⚠ **The counter-instruction is live and the rule is not.** A harness
  reminder asking for the trailer is re-asserted in context continuously; the
  repository's rule is read once, at orientation. That asymmetry is the mechanism
  and no amount of care changes it, which is why the fix has to be mechanical.

## Approach

Move the instrument to the moment the message is written.

`check commit-msg FILE` applies the same four rules to a message that is not a
commit yet. `.githooks/commit-msg` calls it with the file git hands it, and a
refusal writes nothing: git discards the message and the commit does not happen.
⛔ The hook CALLS the check rather than restating it, so there is one copy
of the rule and no drift.

A hook is not cloned, so a repository that merely ships one has a preference
again. The gate gains an eighteenth check, `hooks`, which refuses a tree with no
tracked hook and a checkout whose `core.hooksPath` does not resolve to it, and
quotes the one command that fixes it. CI installs the hooks the same way a laptop
does, in one line per gate job, so that rule has no "unless it is CI" branch.

⚠ **The executable bit is deliberately not checked.** git on Windows runs a
hook through its bundled sh whatever the mode says, so reading the working copy's
mode would report a problem that does not exist for half the people who run it.

## Consumers

⚠ **Every existing checkout of this repository will fail the gate until it
runs one command**, and the finding names it. That is the intended cost: a
checkout not running the hook is one where this rule is a preference.

```bash
git config core.hooksPath .githooks
```

## Prove

```bash
git config core.hooksPath .githooks
git commit -F a-message-that-credits-a-tool.txt
```

## Closing

**Closed 2026-09-10.** Driven, not read: the exact message that reached `main`
was written to a file and committed, and git refused it.

```text
$ git commit -F .tmp/try-msg.txt
  FAIL   pending (a message the hook must refuse) carries "co-authored-by: claude opus 5 <noreply@anthropic"; TODO/RULES.md: no tool is credited in a commit
  FAIL   pending (a message the hook must refuse) names "anthropic" in its message; TODO/RULES.md: no tool name in the body
  FAIL   pending (a message the hook must refuse) names "claude" in its message; TODO/RULES.md: no tool name in the body
  FAIL   pending (a message the hook must refuse) names "opus" in its message; TODO/RULES.md: no tool name in the body

commit-msg: 4 problems

The commit was refused and nothing was written.
```

`git log -1` was unchanged afterwards, which is the half that matters: the
refusal is not a warning printed beside a commit that happened anyway.

```text
$ sh scripts/common/repo.sh mutate
  ok       the commit-msg rule being applied at all                    6 case(s), went red
  ok       git's own comment lines being stripped first                6 case(s), went red
  ok       a message that could not be read being a refusal            1 case(s), went red
  ok       the hook path comparison                                    1 case(s), went red
  ok       a tree that ships no commit-msg hook being a finding        1 case(s), went red

44 of 44 guards proved.
```

⭐ **`tools/check` had ZERO tests before this.** `go test` over the gate ran
no cases at all, so the gate's own `go` check was vacuously green about it. Five
cases is not coverage of eighteen checks; it is the first five, and the hole is
named here rather than quietly filled.

⛔ **The mutation harness moved into the tree in the same session**, for a
related reason of its own. `TOOL-16` owns it.

⚠ **What this does not fix.** `git commit --no-verify` bypasses the hook,
and nothing in a local repository can stop that. The remaining defence is CI,
which is where both incidents were actually caught. The difference is that the
hook makes the bypass a DECISION rather than an accident, and the accident is
what happened twice.

---

## TOOL-16. Evidence that evaporates with the session

**Source** Found while closing `TOOL-15`: three records had just been written
citing a command that cannot be run.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

## Problem

The mutation harness was a Python script under `.tmp/`, which is gitignored.

`WSL-40`, `WSL-41` and `TOOL-15` each close with a pasted run of it, under the
heading that says what proved them. ⛔ **None of those commands could be run
by anyone reading the record afterwards**, including the next session in this
same repository. The output was real when it was pasted and unreproducible by
the time anybody read it.

⚠ **That is the same defect this repository keeps finding in its own
checks, one level up.** A rule with no instrument is a preference; an instrument
nobody else can run is a claim. The harness was proving 44 guards and was itself
the least durable thing in the tree.

## Premise

- ⭐ **The discipline is not one session's.** The harness was rebuilt from
  scratch in at least two sessions, each time to answer the same question, and
  each time the rows were retyped.
- ⭐ **It has caught real theatre twice.** A guard whose case never
  exercised it, and a ledger stress case that went red in 0 of 10 runs against
  the defect it was written for.
- ⛔ **Its own failure mode has bitten.** An earlier version reported "green
  with the guard gone" for three different things: a case that really did not
  cover its subject, a `-run` pattern matching NO test, and a mutation that did
  not COMPILE. Only the first is a finding.

## Approach

`repo mutate`, in the tool box that already holds what is not a gate check. The
table is `tools/repo/mutations.json`, generated from the script rather than
retyped, because 44 rows of Go fragments carrying tabs, newlines and quotes is
exactly the transcription nobody should do by hand.

⚠ **It is NOT a gate check, and that is the closest call in this entry.**
It proves the tests guarding this tree are real, which is a thing to run
deliberately when guards change. One pass copies every module and runs a suite
per row, and a gate somebody waits minutes for is a gate they skip.

The three outcomes stay three: `ok`, `THEATRE`, and `BROKEN` with the reason
named, because "did not compile", "matched 0 times" and "0 cases matched" are
different mistakes with different fixes.

## Consumers

Nothing published changes. The three records that cited `python .tmp/mutate.py`
now cite `sh scripts/common/repo.sh mutate`, which produces the same output
because it is the same table.

## Prove

```bash
sh scripts/common/repo.sh mutate
```

## Closing

**Closed 2026-09-10.** The port reproduces the script's answer exactly, over
both modules, with no row changed:

```text
$ sh scripts/common/repo.sh mutate
  ...
  ok       the harness refusing a table that would prove nothing       3 case(s), went red
  ok       the harness failing when a row is theatre                   4 case(s), went red

48 of 48 guards proved.
```

⭐ **44 rows came over unchanged and four are new**, and the four are the
harness's own guards, proved by the harness. That is not circular: a mutation is
applied to a COPY of the module and the case that fails is the one built from the
mutated source, so a harness that had stopped telling its three outcomes apart
would report those four rows green and be caught by them.

```text
$ sh scripts/common/repo.sh mutate --only leading-dot
  ok       the leading-dot refusal for an image id                     2 case(s), went red
  ok       the leading-dot refusal for a distribution name             1 case(s), went red

2 of 2 guards proved.
```

⭐ **The harness has cases of its own now**, and the one that matters builds
a throwaway module with one guard and asks for all five answers at once: a real
guard, a change no case looks at, a mutation that does not compile, a find that
is not there, and a `-run` pattern matching no test. Three of those are BROKEN
for three different reasons, and the case asserts the reasons are distinguishable
rather than merely that all three failed.

---

## TOOL-17. The suite that could not have caught any of them

**Source** Found by counting, on 2026-09-10: a consumer agent filed thirteen
defects against `wsl-toolkit-v1.3.0` on a day when this tree's own suite passed
39 acceptance cases, 129 Go cases and 48 proved mutations.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

## Problem

Thirteen defects, zero of them reachable by the suite that was green when they
were filed. That is the second time in two sessions, and the ratio is the finding
rather than any individual case.

The suite has four structural blind spots, and every one of the thirteen lands in
at least one of them.

1. **It never changes anything mid-flight.** Each case builds state, acts, and
   asserts. One case writes a `config.json`, in a fresh state home, BEFORE its
   first invocation; none mutates a config that a running process has already
   read. So the frozen config in
   [issue 17](https://github.com/Azathothas/ToolKit/issues/17) could not appear,
   and nothing removes the base under a live helper, so the cached failure in
   [issue 19](https://github.com/Azathothas/ToolKit/issues/19) could not either.
2. **It measures elapsed time for every case and asserts on it in none.**
   `Test-Case` records `seconds` at `acceptance.ps1:67` and puts it in the report.
   Nothing compares it to anything, so
   [issue 20](https://github.com/Azathothas/ToolKit/issues/20)'s twelve second
   wait for a two second deadline reads as a pass. ⭐ **The number is
   already there**, which makes this the cheapest of the four to fix: a case needs
   a way to declare an expected ceiling, not a way to measure.
3. **It matches substrings, never exact bytes.** Cases ask whether output
   CONTAINS a marker. The invented newline in
   [issue 23](https://github.com/Azathothas/ToolKit/issues/23) survives every one
   of them, and this repository INTRODUCED that byte in v1.2.0.
4. **It reads the process exit and rarely the object.** `--json` is exercised
   where the assertion needs a field, so a command that accepts `--json` and
   prints nothing, [issue 22](https://github.com/Azathothas/ToolKit/issues/22),
   passes by never being asked.

⛔ **A fifth blind spot is not the suite's shape but its subject.** Every
case runs a binary built from the working tree, against state the case just
created. The reporter ran the PUBLISHED artifact, from a fresh state directory,
as an outside process with no knowledge of the tree. Four defects last session
and thirteen this session came from that vantage point, and nothing in this
repository occupies it.

## Premise

Counted, not estimated. Thirteen issues, mapped one by one to the blind spot that
hid them, with two landing in more than one.

Two of the four claims were checked against the file on 2026-09-10 and both
needed narrowing, which is recorded above rather than quietly corrected: the
suite does time every case, and it does write one config. Neither ASSERTS the
thing the defect needed asserted, so both blind spots stand, but the first
drafting of this entry overstated them.

⚠ The other two claims, substring matching and unparsed JSON, are still a
reading. The honest version of this entry begins by taking three of the thirteen
and confirming a case really cannot be written for them in the suite's current
shape.

## Approach

Four capabilities the suite does not have, added as capabilities rather than as
thirteen cases:

- a case may mutate config, state or the base BETWEEN steps, and assert on what a
  long-lived helper does afterwards;
- a case may assert wall time, with the clock around the process rather than
  inside it;
- a case may assert an exact byte sequence and an exact count, not a substring;
- a case may assert on the parsed JSON object, and there is one shared assertion
  that every `--json` surface emits exactly one parsable object on stdout.

Then a fifth thing, which is a different program: a CONSUMER harness that fetches
a published release by tag, verifies its digests, runs it from an empty state
directory with no repository present, and asserts the manual's own claims. It is
the vantage point that found seventeen defects in two sessions.

⛔ **It must not become a second acceptance suite that drifts from the
first.** The consumer harness asserts the MANUAL's claims, which is a different
subject from the acceptance suite's, and if it starts asserting internals it has
become a copy.

## Order

⛔ **FIVE ENTRIES CANNOT BE PROVED UNTIL THIS ONE IS BUILT.** The `Prove`
sections of [WSL-44](wsl-toolkit-go.md), [WSL-45](wsl-toolkit-go.md),
[WSL-46](wsl-toolkit-go.md), [WSL-49](wsl-toolkit-go.md) and
[WSL-50](wsl-toolkit-go.md) each require one of the four capabilities named here:
mutation between steps, a wall-time ceiling, byte-exact comparison, or an
assertion on a parsed object. Writing those fixes first means closing them on
cases that do not exist, which is how the thirteen got shipped in the first
place.

That makes this entry a prerequisite rather than a follow-up, despite being the
one nobody asked for.

## Decision

**SETTLED 2026-09-10: not in CI. It runs after each release, from the release
checklist.**

Running it in CI means every commit depends on a published release and on a
network, and a red CI caused by a registry outage teaches people to ignore CI,
which costs more than the harness is worth. The release is the event this harness
is about, so the release is where it runs.

⚠ **The checklist is the instrument, and a checklist is a preference.**
This repository has now twice learned what an uninstrumented rule is worth, so
the honest version is that `release.ps1` runs the harness against the tag it just
pushed, once CI has published the assets, and refuses to report success until it
has. Whoever builds this decides whether that is one command or two.

## Consumers

None: this is a test surface and nothing fetches it.

## Prove

```bash
pwsh -NoProfile -File tools/windows/wsl-toolkit/acceptance.ps1
```

Passing means the four capabilities exist and are used by at least one case each,
demonstrated by taking three of the thirteen reported defects, writing a case for
each against the CURRENT binary, and watching all three fail. ⭐ A capability
that cannot reproduce a known defect is not a capability, and a case written
against an already fixed binary proves only that it passes.

## Closed 2026-09-10

FOUR capabilities, FOUR reproductions, and each was watched to fail against the
binary that had the defect BEFORE any fix was written. That run is the evidence,
because a case written after the fix proves only that it passes:

```text
  FAIL  every surface that advertises --json puts exactly one object on stdout
        expected: True
        actual  : base ensure: base ensure advertises --json and put nothing on stdout
  FAIL  a payload that writes no error output is reported as writing none
        expected: stderr=len=0 [] bytes=0
        actual  : stderr=len=1 [\n] bytes=1
  FAIL  a deadline bounds the caller and the reported duration is the one it waited
        wall time: 15.57s, and this case allows 10s
        expected: True
        actual  : it waited 15.56s and reported 4.57s
  FAIL  a helper resolves a catalog id against the config as it is now
        expected: True
        actual  : the fleet exited 2: wsl-toolkit: the helper refused: "midflight" is
                  not a catalog image. Available: alpine arch chimera debian debian12
                  fedora gentoo photon rocky8 ubuntu2204 void-musl wolfi

acceptance FAILED: 4 of 42 case(s).
```

The other 38 cases passed in that same run, which is the second half of the
demonstration: the capabilities did not break anything that already worked, and
none of those 38 could see any of the four defects.

| capability | where it lives | the defect it reaches |
| --- | --- | --- |
| a wall-time ceiling | `Test-Case -MaxSeconds`, and `Measure-Tool` puts the clock AROUND the process | [WSL-45](wsl-toolkit-go.md), issue 20 |
| a byte-exact expectation | `Show-Bytes` renders a string as `len=N [...]` with escapes, so an expectation is safe to write down | [WSL-46](wsl-toolkit-go.md), issue 23 |
| an assertion on the parsed object | `Read-ToolJson` THROWS on empty, unparsable or two documents | [WSL-46](wsl-toolkit-go.md), issue 22 |
| mutation between steps | `New-StateHome` and `Set-StateConfig` change state a running helper has already read | [WSL-44](wsl-toolkit-go.md), issue 17 |

⚠ **The wall-time capability had to be `Measure-Tool` and not the case
timer alone.** A duration the tool reports about itself cannot catch a tool that
returns late, because both numbers come from the same run and the one that lies
is the one being read. The case asserts the two clocks agree to within a second
AND that the wall time is under the ceiling, so neither can be satisfied alone.

**And the fifth thing, which is a different program.**
`tools/windows/wsl-toolkit/consumer.ps1` occupies the vantage point that found
seventeen defects in two sessions: it downloads a published release by tag,
verifies every digest in `SHA256SUMS` against the bytes it received, and runs the
binary from a temp state directory with a working directory that is not this
repository. Driven against the real `wsl-toolkit-v1.3.0` on 2026-09-10:

```text
consumer: Azathothas/ToolKit wsl-toolkit-v1.3.0
  ok    every digest in SHA256SUMS matches the file it names
  ok    the executable and the published script are the same product
  ok    the survey runs from an empty state directory and creates no distribution
  ok    the catalog is fully qualified, which is what the manual says it is
  ok    the state directory it names is the one it was told to use
  ok    the usage text names the commands the manual documents
  ok    a released binary runs a container job from an empty state directory
  ok    a container gets a copy of a workspace and never the host directory
  ok    a failing payload returns its own exit code
  ok    what a job writes to /out comes back to the directory named
  FAIL  a job past its deadline returns 124 and the caller is not held past it
        wall time: 15.28s, and this case allows 12s
  ok    gc --apply removes what this run made
```

⭐ **It found WSL-45 on its own, from outside**, which is the whole argument
for it existing: the same defect, measured independently of the acceptance
suite's version of the same case.

⛔ **IT NEARLY REMOVED THE OPERATOR'S OWN BASE, and that is worth recording
rather than quietly fixing.** A separate state directory is NOT isolation: the
distribution name comes from the configuration and defaults to `wsl-toolkit`
whatever `WSL_TOOLKIT_HOME` says, so the first draft would have adopted the real
base and unregistered it in its own teardown. The file now writes
`base.name = wsl-toolkit-consumer` before its first invocation.
[WSL-43](wsl-toolkit-go.md) is the entry that makes an instance a first-class
thing instead of a convention this file has to remember.

⚠ **It is red against `wsl-toolkit-v1.3.0` and that is correct.** It tests a
PUBLISHED artifact, and the published artifact has the defect [WSL-45](wsl-toolkit-go.md)
is open for. It goes green when a release carrying the fix exists, which is what
a post-release check is supposed to do.

---

## TOOL-18. The row of the counts that was typed

**Source** Found on 2026-09-10 while closing four entries: the index's `all` row
read `9 0 54 63` while the four rows above it summed to `20 0 58 78`, and the
gate had been green over that disagreement for at least a session.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

## Problem

[`INDEX.md`](INDEX.md)'s own header says the counts below it are checked and not
typed. One row of them was typed.

`check-record` reads the state line, both files' state lines, and the `P0` to
`P3` rows of the priority table. It never read the `**all**` row, so that row
could say anything at all and the gate stayed green. It did say something else:
every number in it was wrong, and it disagreed with the state line two lines
above it as well as with the rows below.

⛔ **It is this check's own defect class, in this check.** The incident
[`work-todo.md`](../docs/methodology/work-todo.md) records is a file declaring a
count nothing compared against another file, and this check exists because of it.

## Premise

Measured, not read. The wrong row was planted into a corrected index and the
check was run unpiped:

```text
  ok     record
check-record exit=0
```

## Approach

`tools/check/internal/checks/record.go` already has `priorityRow`, which trims
the bold markers, so it can read the `all` row as it stands. The loop over
`P0 P1 P2 P3` gains `all`, whose wanted values are the totals the check has
already derived from the rows.

⛔ **Not a second derivation.** The numbers compared against are the ones the
state-line check already computed, so the two cannot disagree about what the
rows say.

## Consumers

None: this is a check over this repository's own record and nothing fetches it.

## Prove

```bash
sh scripts/common/check-record.sh
```

Passing means the check goes RED with a wrong `all` row and green with a correct
one, demonstrated by planting one rather than by reading the code.

## Closing

**Closed 2026-09-10.** One line in the loop, and the guard was proved by
planting the exact row that was there:

```text
  FAIL   TODO/INDEX.md: all declares done 54, the rows say 62
  FAIL   TODO/INDEX.md: all declares open 9, the rows say 16
  FAIL   TODO/INDEX.md: all declares total 63, the rows say 78

record: 3 problems
exit-with-defect=1
```

and green once the row is right:

```text
  ok     record
exit-restored=0
```

⚠ **The blocked column was right by accident.** Both the typed row and the
rows said `0`, so one of the four numbers agreed and the other three did not.
That is worth noting because a check written to compare one column would have
passed too.

---

## TOOL-19. The instrument that proves the guards had stopped proving three of them

**Source** Found on 2026-09-10, running the full mutation table for the first time since the code under it moved. Two rows matched nothing and a third was reported as theatre against a case that had never run.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

[`../tools/repo/mutations.json`](../tools/repo/mutations.json) is a table of
claims: delete this line, and the case named beside it goes red. `repo mutate`
proves them by copying the module, applying the change and running the case.
⛔ **Nothing runs it.** It is not in the gate, it is not in CI, and it takes
about ten minutes, so between two runs the table rots with nobody told.

Three of its rows were wrong, and each was wrong in a different way:

- **Two matched nothing.** `Extract`'s signature changed, so the row for the
  destination collision set no longer found its `find` string. The verdict rule
  moved out of `cmd_run.go` into `internal/toolkit/job.go`, so the row for the
  transfer branch no longer found its. Both rows still parsed, still read
  correctly, and had been proving nothing since the day the code moved.
- **One was reported as THEATRE and is not.**
  `TestAWorkspaceSymlinkPointingOutOfTheTreeIsLeftOutAndNamed` calls `t.Skip` on
  Windows, because creating a symbolic link there needs developer mode or an
  elevated process. ⚠ A skipped case prints `=== RUN` and leaves `go test`
  exiting 0, which is byte for byte what a case that stayed green looks like from
  outside the process. So the harness accused a good test of being empty.

⭐ **The second is this harness's own defect class, in this harness.** Its file
header says three outcomes and not two, because collapsing "the test is empty",
"the pattern matched nothing" and "it did not compile" into one answer is what
the previous harness did. It then collapsed a fourth.

## Premise

Measured, by running it. `repo mutate` over all 61 rows on this host:

```text
58 of 61 guards proved.
  THEATRE: a workspace entry that cannot travel is named rather than dropped: 1 case(s) ran and stayed green with the guard removed
  BROKEN:  the destination collision set: matched 0 times, not once
  BROKEN:  the transfer branch of the verdict: matched 0 times, not once
```

⚠ **The run cost about ten minutes**, which is the number that decides the shape
of the fix: whatever goes into the gate cannot be this.

## Approach

Three parts, and the split between the first two is the whole design.

1. ⭐ **A gate check, `check mutations`**, over the table as data: the module has
   a tracked `go.mod`, the file is tracked, the `find` string appears **exactly
   once**, the replacement is a real change, every alternative of the `run`
   pattern names a test function some `_test.go` in that module defines, and no
   two rows share a label. It reads files the tree walk has already read and adds
   no measurable time. ⛔ **It does not prove a guard and must not be read as
   doing so**: whether a case goes red is `repo mutate`'s answer.
2. **A fourth outcome in the harness**, `SKIPPED`, counted from `--- SKIP:`
   lines against `=== RUN` ones. ⛔ Not proved, so it is not counted as proved;
   not wrong, so it does not fail the run. ⚠ That is a deliberate amendment to
   the older rule that anything short of every row proved is a failure: a
   harness that went red on the operator's own host every time would be one
   nobody reads.
3. **A CI job on ubuntu** running the whole table, which is what makes part 2
   safe: nothing skips there, so a row this host cannot answer is answered.

⛔ **The two stale rows are repointed, not deleted.** A row removed because it
stopped matching is a guard quietly dropped from the set.

## Consumers

None. The mutation table, the gate and CI are this repository's own and nothing
fetches any of them.

## Prove

```bash
sh scripts/common/check-gate.sh
```

Passing means `check mutations` goes RED with a row whose code has moved and
green with it repointed, demonstrated by planting the exact row that was there
rather than by reading the code, and `repo mutate` reporting the skipped row as
SKIPPED rather than as theatre.

## Closing

**Closed 2026-09-10.** The check was proved by putting the real stale row back:

```text
  FAIL   tools/repo/mutations.json: "the destination collision set" matches tools/windows/wsl-toolkit/internal/toolkit/workspace.go 0 times, not once, so `repo mutate` cannot apply it

mutations: 1 problems
exit-with-the-stale-row=1
```

and green once it points at the line the code has now:

```text
  ok     mutations
exit-restored=0
```

The three rows, after the change:

```text
  ok       the destination collision set                                          1 case(s), went red
  ok       the transfer branch of the verdict                                     1 case(s), went red
  SKIPPED  a workspace entry that cannot travel is named rather than dropped      1 case(s), all skipped here
```

⭐ **The check found a fourth stale row while it was being written.** Renaming
`TestRunTellsTheThreeOutcomesApart` to `TestRunTellsTheFourOutcomesApart` and
`TestReportFailsUnlessEveryRowIsProved` to
`TestReportFailsOnEveryRowThatDisagrees` broke three rows that named them, and
the gate said so in under a second. That is the class this entry is about,
caught on the day it was created rather than a session later.

⚠ **What it costs, with its conditions.** On its own on this host: 556 ms,
560 ms and 390 ms over three runs, and most of that is loading the tracked file
list, which the gate has already loaded and shares. The whole gate measured 42s
over 19 checks here on 2026-09-10, against the 43s over 18 the previous session
recorded on the same machine.

⛔ **Those are two runs and not a controlled comparison**, so what they support
is that the difference is inside the noise. They do not support "the cost did
not move", which is what this paragraph said until the claim audit read it.

---

## TOOL-20. The check for the endings could never once have failed

**Source** Found on 2026-09-10 while writing a CRLF file for `WSL-25`, when the tree turned out to hold two answers about how a `.ps1` is stored and nothing had noticed.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

`check line-endings` exists to catch one class:
[`../docs/conventions/shell.md`](../docs/conventions/shell.md) section 5 states
that a carriage return in a file `.gitattributes` says is LF is invisible to
`git diff` and visible to everything else. Its own header names the incident
that produced it, 182 files rewritten across four commits with nothing watching.

⛔ **It could not fail on any text file in the tree, and 23 of 54 tracked `.ps1`
files were sitting in the working tree with LF under an `eol=crlf` attribute
while it reported green.**

Two defects, and the first hid the second:

- ⛔ **The attribute column contains a space, and the parse split on
  whitespace.** `git ls-files --eol` writes a row as
  `i/lf  w/crlf  attr/text eol=crlf`, so `strings.Fields` produced four tokens
  and the loop that kept the one beginning `attr/` kept `text`. The half that
  says WHICH ending is wanted was dropped on every row, so every file resolved
  as "expected LF".
- ⛔ **It read the INDEX column, and git normalises a `text` file to LF in the
  index by definition.** `eol=` governs CHECKOUT, not storage. So even with the
  attribute parsed, `i/lf` against an expectation of `i/lf` is a tautology; the
  column that can disagree is the working tree, which is also the one every
  other tool reads.

## Premise

⭐ **Measured, by planting the defect the check is named for and reading the
exit code unpiped**, on 2026-09-10 on Windows 11 Pro 26200:

```text
$ python -c "...replace 5 LF with CRLF in docs/consumers.md..."
$ git ls-files --eol docs/consumers.md
i/lf    w/mixed attr/text eol=lf         docs/consumers.md
$ sh scripts/common/check.sh line-endings
  ok     line-endings
CHECK EXIT=0
```

⚠ **`w/mixed` is the loudest thing git can say about a file** and the check
reported `ok` over it.

## Approach

`parseEOLRow` takes the attribute as everything after `attr/` rather than as a
field, and `wantedWorktreeEnding` holds the LF-except-PowerShell rule in one
place so the check and its test cannot disagree about it. The comparison moves
to the `w/` column, and the `i/` column keeps an assertion of its own, because a
file committed with normalisation off is a different defect and the two are
worth telling apart.

⛔ **`w/none` is not a violation.** One line with no trailing newline reports it,
and there is nothing in such a file for an attribute to resolve.

⛔ **The 23 drifted files are renormalised from the index, not re-committed.**
The index was already right; only the working tree had drifted, which is exactly
why `git status` was clean and why nobody saw it. Deleting and checking them out
again is what makes this machine agree with a fresh clone.

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches a file
this touches, and the tracked bytes of every published asset are unchanged:
`build.ps1 -Check` reproduces both products byte for byte after the
renormalisation.

## Prove

```bash
sh scripts/common/repo.sh mutate -only eol
```

Both new rows proved, and `sh scripts/common/check.sh line-endings` exiting 0
over a tree where every tracked file's working-tree ending agrees with its
attribute.

---

## Closing

**Closed 2026-09-10T11:42:00Z.** The parse keeps the whole attribute, the
comparison reads the working tree, 23 files were renormalised, and two mutation
rows now hold the two halves.

```text
$ sh scripts/common/repo.sh mutate -only "eol"
  ok       the eol attribute keeping the half that says which ending               6 case(s), went red

1 of 1 guards proved.
EXIT=0

$ sh scripts/common/repo.sh mutate -only "working-tree ending"
  ok       the working-tree ending following the attribute rather than a constant  1 case(s), went red

1 of 1 guards proved.
EXIT=0

$ sh scripts/common/check.sh line-endings
  ok     line-endings
line-endings EXIT=0

$ git ls-files --eol '*.ps1' | awk '{print $1, $2, $3, $4}' | sort | uniq -c
     53 i/lf w/crlf attr/text eol=crlf
      1 i/lf w/lf attr/text eol=lf
```

⚠ **What this says about the gate's other checks is the finding worth keeping.**
This one had a test file and no mutation row, and its two defects were the kind
a reading passes over: a `strings.Fields` on a column that happens to contain a
space, and a comparison against the wrong one of two columns whose names differ
by one letter. ⛔ **A check with no mutation row is a check nobody has seen
fail**, and 74 rows covered none of the eleven tree-walking checks' actual
comparisons before this one.

---

## TOOL-21. The sanctioned way to commit on Windows could not name two files

**Source** Found on 2026-09-10 while committing `TOOL-20`, by trying to pass six paths to the wrapper AGENTS.md section 5 names as the way to commit on this host.
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

[`../docs/AGENTS.md`](../docs/AGENTS.md) section 5 says: to commit and push, use
`git-sync.sh`, or `git-sync.ps1` on Windows. ⛔ **The `.ps1` half could not stage
a named set of files at all.**

- `-Path a -Path b` is refused: `parameter 'Path' is specified more than once`.
- `-Path a,b` binds the single string `a,b`, which is forwarded verbatim as one
  pathspec, and `git add` then reports a path that does not exist.

⚠ **The failure reads as the caller's mistake rather than the wrapper's.** The
message names a path, so a reader goes looking for a typo in a path that is
correct.

## Premise

⭐ **Measured on 2026-09-10 under PowerShell 7.6.5**, against a script declaring
`[string[]]$Path`, which is what this wrapper declares:

```text
through -File, -Path "a/one.md,b/two.md"   count=1   [0] = 'a/one.md,b/two.md'
through -File, -Path a -Path b             REFUSED: specified more than once
in-process, -Path @('a/one.md','b/two.md') count=2   [0] = 'a/one.md' [1] = 'b/two.md'
```

⚠ **This is a class this repository had already documented and paid for twice**,
in `WSL-22` and `WSL-24`, and
[`../docs/conventions/forbidden-patterns.md`](../docs/conventions/forbidden-patterns.md)
carries both rows. It was not applied to the tool the rule's own author commits
with, which is the shape worth naming: a rule written into a page about one file
does not travel to the next file by itself.

## Approach

`-Path` splits its own value on commas, and an empty element is refused by name
rather than forwarded. ⛔ **An empty pathspec means EVERYTHING to `git add --`**,
so a trailing comma would have staged the whole repository under a message
naming two files.

⛔ **`-Gate` is deliberately NOT split.** Its values are commands and a command
may contain a comma, which is the case `forbidden-patterns.md` calls "arbitrary
text has no safe delimiter either". Through `-File` it takes one gate, and
several go to `repo.ps1 git-sync --gate A --gate B`. Saying so is the fix for
that half; splitting it would have been a silent corruption.

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches
`git-sync.ps1`; it is an internal helper.

## Prove

```bash
pwsh -NoProfile -File scripts/common/git-sync.ps1 -Message S -BodyFile B -Path "one,two"
```

Two files staged rather than one refusal, and `-Path "one,,two"` refused by name.

---

## Closing

**Closed 2026-09-10T11:58:00Z.** `-Path` splits on commas, an empty element is a
refusal, and `-Gate` says why it does not split.

```text
$ pwsh -NoProfile -File scripts/common/git-sync.ps1 -Path "TODO/INDEX.md,,TODO/tooling.md" -Message x -BodyFile /tmp/b.txt
git-sync.ps1: -Path has an empty element. It splits on commas, so 'TODO/INDEX.md,,TODO/tooling.md' is not a path.
EXIT=2

$ pwsh -NoProfile -File scripts/common/git-sync.ps1 -Message "..." -BodyFile ... -Path "tools/check/internal/checks/eol.go,tools/check/internal/checks/eol_test.go,tools/repo/mutations.json,TODO/tooling.md,TODO/INDEX.md,TODO/PROGRESS.md,scripts/common/git-sync.ps1"
2026-09-10T11:58:00Z git-sync: staged the named path(s)
2026-09-10T11:58:00Z git-sync: 7 file(s) staged
```

⚠ **The wrapper is what was wrong, and the rule it broke was already written
down.** Both `WSL-22` and `WSL-24` are the same defect in a different file, and
`forbidden-patterns.md` had the row before this wrapper was written. A rule
recorded against one file does not reach the next one on its own; the check that
would have caught this does not exist, and writing it means walking every
tracked `.ps1` for a list parameter, which is its own entry rather than a line
here.

---

## TOOL-22. the runtime column had never once produced an answer

**Source** found while re-deriving what pull request 15 asserts, 2026-09-10.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

`check-remote-items` reports four things about an action pin. The third is the
one it exists for: what runtime the PINNED COMMIT declares, written because a
session pinned `actions/checkout` to a tag that targeted a deprecated Node and
resolving the tag had said nothing about it.

⛔ **That column had never produced an answer.** Every pin it has ever read
printed the same line:

```text
  ⚠     could not read action.yml at that commit; runtime unverified
```

⚠ **And it is a note, not a failure**, so the check stayed green while the one
question it was built to ask went unanswered.

## Premise

⭐ **Measured on 2026-09-10** against `actions/setup-go@b7ad1dad`, by running
the two commands rather than reading the code:

| command | answer |
| --- | --- |
| `gh api PATH -H 'Accept: ...raw' -f ref=SHA` | ⛔ HTTP 404 |
| `gh api PATH -H 'Accept: ...raw' -X GET -f ref=SHA` | the manifest |

⛔ **`gh api` picks its method from its arguments.** It is GET normally and POST
the moment any parameter is added, so `-f ref=SHA` turned reading a file at a
commit into a POST to the contents endpoint. `DeclaredRuntime` was correct and
tested; nothing ever handed it bytes.

⚠ **It is also the rule [`../docs/security/remote-ops.md`](../docs/security/remote-ops.md)
states as "treat an API call as read-only".** The helper could issue a write
because a caller added a parameter, which is not a thing a caller should have to
remember.

## Approach

`api` in `tools/repo/internal/remote/remote.go` pins `-X GET` before the path,
once, for every caller. ⛔ Not in `file` alone: the hazard is the helper, and a
fix at one call site is a fix that the next call site does not get.

The argv is split into `apiArgs`, so a case can assert the method without a
network. ⛔ A test needing `gh` and a token proves nothing on the machine where
this went wrong.

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches this
tool; it reads this repository's own open items.

## Prove

```bash
sh scripts/common/check-remote-items.sh --repo pkgforge-dev/EasyEffects-AppImage
```

A `runtime:` line under each pin, and `go test ./internal/remote/` green with a
case that fails when `-X GET` is taken back out.

---

## Closing

**Closed 2026-09-10T12:35:00Z.** `-X GET` is pinned in `api`, the argv is
`apiArgs`, and two cases hold it.

⚠ **Driven against another repository's open items**, because merging pull
request 15 left this one with none, and a check with nothing to read cannot show
that it reads. Read-only, on a public repository:

```text
  #2 [app/renovate] Update actions/checkout action to v7
    actions/checkout@3d3c42e5aac5  (labelled v7.0.1)
      commit exists in actions/checkout
      label v7.0.1 matches the pin
      runtime: node24
      v7.0.1 is the latest release

  #1 [app/renovate] Update actions/checkout action to v6.1.0
    actions/checkout@d23441a48e51  (labelled v6.1.0)
      commit exists in actions/checkout
      label v6.1.0 matches the pin
      runtime: node24
  ⚠     v7.0.1 is already released; this proposes v6.1.0
```

⭐ **The guard was proved by planting the defect**, and both cases went red:

```text
--- FAIL: TestApiArgsAlwaysAsksForGET (0.00s)
    remote_test.go:160: apiArgs gave 6 arguments, want 8: ["api" "repos/o/r/contents/action.yml" ...]
FAIL
```

⚠ **The second case was weaker than its name**, and the mutation is what showed
it: it asserted the path at a fixed index, so it failed on the index shift
rather than on aliasing. It scans for the path now.

⛔ **What this did not fix.** The runtime line is still a note rather than a
failure when it genuinely cannot be read, which is right for a rate-limited or
private action and wrong for one that simply has no manifest. Telling those two
apart needs the HTTP status, which `gh api` does not hand back through this
helper, and that is its own entry rather than a line here.

---

## TOOL-23. The bundle rule rebuilt the products it was meant to compare

**Source** found on 2026-09-13 while checking the gate was safe to run over
uncommitted work, before running it. Fixed in the same session on the operator's
instruction to finish every task unattended.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

[`RULES.md`](RULES.md) section 4 says the gate's `bundle` rule rebuilds from the
parts and compares both products byte for byte. ⛔ **It compared nothing.**
`tools/check/internal/checks/tools.go` ran `build.ps1 -Test`, and without `-Check`
that script writes both products first and then tests what it wrote. So the two
defects the rule exists for both passed, and took their evidence with them:

- a part edited and never rebuilt exited 0, with the tracked product rewritten;
- a product edited by hand exited 0, with the edit destroyed.

⚠ **Both CI push jobs run only the gate**, so neither could fail a push. Only
`release.yml` ran `-Check`, which is after the commit has been published.

## Premise

⭐ **Measured on 2026-09-13**, in copies of `scripts/windows/wsl-toolkit` and the
embedded product rather than in the tree:

| planted | `build.ps1 -Check` | `build.ps1 -Test`, what the gate ran |
| --- | --- | --- |
| a part edited, the product not rebuilt | exit 1 | exit 0, product rewritten |
| the product edited by hand | exit 1 | exit 0, edit destroyed |
| nothing | exit 0 | exit 0 |

## Approach

`Bundle` passes `-Check -Test`. With both, `build.ps1` compares in memory, writes
nothing, and runs its tests only when the comparison found no difference, so the
rule refuses a stale product and still proves the selftest, the surface lock, the
case-shadow scan and the analyzer. The flags are `bundleArgs`, so a case holds
`-Check` in them with no PowerShell. [`../scripts/README.md`](../scripts/README.md),
the former `scripts/windows/wsl-toolkit/README.md` and the former
`scripts/windows/wsl-toolkit/selftest.md` each named which flags run where, and
each was corrected.

⛔ **Not a second comparison written in Go.** `build.ps1 -Check` is the one
implementation of "the products match their parts", and the release workflow
already relies on it.

## Consumers

None. The rule reads this repository's own tree, and no row of
[`../docs/consumers.md`](../docs/consumers.md) runs it.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

A green gate, `TestTheBundleRuleComparesRatherThanRebuilds` red when `-Check` is
taken out, and the rule refusing a planted stale part in a clone of the tree.

---

## Closing

**Closed 2026-09-13T03:33:20Z.** Driven in a local clone at `622f46a`, with one
part edited and never rebuilt, against the rule built from that commit and the
rule built from this change:

```text
unplanted          old -Test         ok bundle, exit 0
                   new -Check -Test  ok bundle, exit 0
planted            new -Check -Test  FAIL bundle: ! the tracked bundle disagrees
                                     with its parts at line 539, exit 1,
                                     product untouched
                   old -Test         ok bundle, exit 0, product rewritten
```

```text
  ok       the bundle rule comparing before it tests      1 case(s), went red
```

---

## TOOL-24. The gate printed a check that could not run as a pass

**Source** found on 2026-09-13 while reading `tools/check/main.go` for `TOOL-23`,
then measured. Fixed in the same session on the operator's instruction.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

[`../scripts/README.md`](../scripts/README.md) promises that a check whose tool is
missing is reported with what was missing rather than counted as agreement.
⛔ **The gate counted it as agreement.** `gate()` printed `ok` for every check with
no problems and its JSON carried only problem counts, so a check's own
`skipped` reason never reached either output. `check NAME` printed the same `ok`.

## Premise

⭐ **Measured on 2026-09-13**, with the scoop shims taken off `PATH` for one
process so `shellcheck` and `go` were absent:

```text
check shellcheck --json   {"problems":0,"schema":"check-shellcheck/1","skipped":"shellcheck is not on PATH"}
check go --json           {"problems":0,"schema":"check-go/1","skipped":"no Go toolchain on PATH"}
check                     ok     shellcheck        ok     go
check --json              "go":0 ... "shellcheck":0, and no skip anywhere
```

## Approach

`skipReason` reads a result's own `skipped` field. `renderGate` and `report` take a
writer, print `skip NAME REASON`, and the verdict says how many of the checks ran.
The JSON gains a `skipped` object only when something was skipped. ⚠ **The exit
code does not change**: a host that cannot run a check is not a defect in the
tree, and the page that promises the report says so.

## Consumers

None. The `check-gate/1` document gains an optional field, which is additive, and
nothing in this tree or in [`../docs/consumers.md`](../docs/consumers.md) parses it.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

A green gate, two cases red when either skip branch is disabled, and the gate
naming both skips on a host without the two tools.

---

## Closing

**Closed 2026-09-13T03:33:20Z.** Driven with the same two tools off `PATH`:

```text
  skip   shellcheck      shellcheck is not on PATH
  skip   go              no Go toolchain on PATH
VERDICT: the tree agrees with itself on 17 of 19 checks. 2 could not run on this host and say nothing about it.
gate exit=0
"skipped":{"go":"no Go toolchain on PATH","shellcheck":"shellcheck is not on PATH"}
  skip   shellcheck: shellcheck is not on PATH
```

```text
  ok       a gate skip printed as a skip                  1 case(s), went red
  ok       a single check skip printed as a skip          1 case(s), went red
```

---

## TOOL-25. The secrets rule could not see a Windows home path

**Source** found on 2026-09-13, when a hardcoded Windows home path in an example
passed a gate whose rule names that shape. Fixed in the same session on the
operator's instruction.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

[`../docs/public/README.md`](../docs/public/README.md) section 1 forbids an
absolute home path carrying a username, and the gate's `secrets` rule is what holds
it. ⛔ **It could not match the way Windows writes one.** Its pattern spelled the
separator `[\/]`, which in a Go character class is an escaped forward slash and
nothing else. A forward-slash path was found and a backslash path passed, green.

⛔ **The tree had published four of them, with a real username**: one in
[`bsd.md`](bsd.md) and three in [`wsl-toolkit-go.md`](wsl-toolkit-go.md). The
uncommitted `WSL-69` work carried three more.

⚠ **This is `TOOL-10` written again.** That entry fixed the same class in
`check-no-secrets.ps1`; the Go program that replaced both shell halves spelled the
class the same way, and no mutation row covered the rule.

## Premise

⭐ **Measured on 2026-09-13** by running the pattern exactly as it was written:

```text
C:\Users\...\AppData\Local\Zellij\zellij.EXE, backslashes   match=""
C:/Users/.../AppData/Local/Zellij/zellij.EXE, slashes       match="C:/Users/..."
/home/user/.bashrc                                          match="/home/user"
```

(The names are elided, or replaced with a generic one, because this page is scanned
by the rule it describes. The run used a real username and a made-up one.)

## Approach

The separator is `[\\/]+`, which also reaches a JSON-escaped path, where every
backslash is doubled. A name must start with a letter, a digit or an underscore,
so an elided `...` is not taken for one. `genericHome` collapses the separators and
compares in lower case, because Windows compares names that way, and the allowlist
gains `runneradmin`, the GitHub runner account behind `RUNNER~1`. The four published
paths say `USER`, and a test fixture that was a made-up name says `user`.

⚠ **The history still carries the four paths.** A username is a fingerprint, not a
credential, so there is nothing to rotate, and a rewrite of a published history is
the operator's decision, per [`../docs/security/secrets.md`](../docs/security/secrets.md).
The row for `[\/]` in
[`../docs/conventions/forbidden-patterns.md`](../docs/conventions/forbidden-patterns.md)
now records that the port repeated it.

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) runs the gate.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

A green gate, both new cases red on the old class, and the corrected rule finding
exactly the paths the old one missed.

---

## Closing

**Closed 2026-09-13T03:33:20Z.** The corrected rule, over the tree before the
redaction, found exactly the five it had been blind to, and nothing else:

```text
  FAIL   TODO/bsd.md:1034: an absolute home path
  FAIL   TODO/wsl-toolkit-go.md:2090: an absolute home path
  FAIL   TODO/wsl-toolkit-go.md:2091: an absolute home path
  FAIL   TODO/wsl-toolkit-go.md:3667: an absolute home path
  FAIL   tools/windows/wsl-toolkit/internal/toolkit/anchor_test.go:44: an absolute home path
secrets: 5 problems
```

After the four redactions and the fixture change, `check secrets` is `ok`. The
match text is left off the lines above for the same reason as in the premise.

```text
  ok       a Windows home path found with either separator      1 case(s), went red
```

## TOOL-26. The job that proves every guard cannot finish the table it proves

**Source** found on 2026-09-27 when CI cancelled the guard job on `c96873b`
after 30 minutes, the job's own limit, and on `a20b4d2` before it.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

The CI job that runs `repo mutate` over the whole table is cancelled by its
30-minute limit, so no push proves its guards and every run reads cancelled
rather than red or green.

## Premise

⛔ **Measured on 2026-09-27.** The table held 503 rows. The job started at
11:11:07Z and was cancelled at 11:41:23Z with no verdict. The same job took
19.7, 24.0 and 24.4 minutes over 419 rows, which is `09eea4f`'s measurement,
so the growth from issue 34's rows carried it past the limit.

## Approach

`repo mutate --shard K/N` proves the rows whose place in the table is K modulo
N, and the job becomes three runners, one share each. Every row runs exactly
once, and every module's rows spread over all three. A limit raised to fit was
the alternative, and it makes every push wait on one runner.

## Prove

Exit 0 on every share, in CI, on the commit that carries this change.

---

## Closing

**Closed 2026-09-27T15:26:02Z.** CI ran the three shares on `3290937`, run
`36326850193`. Every share exited 0, and the slowest took 12 minutes 17
seconds, where the single job was cancelled at 30 minutes 16 seconds:

```text
share 1/3   167 of 169 guards proved   11m11s   2 rows skip on Linux
share 2/3   167 of 168 guards proved   11m35s   1 row skips on Linux
share 3/3   168 of 168 guards proved   12m17s
```

The three shares hold 505 rows, which is the whole table, and 502 are proved.
The 3 that are not are rows whose every case skips itself on Linux.

⭐ **The first sharded run went red, and the harness was right.** On `5a667cc`,
run `36325961000`, share 2/3 stopped at 7 minutes 43 seconds on one row:

```text
  THEATRE  wsl-toolkit: a session stop signals the group in a form dash reads   1 case(s), still green
166 of 168 guards proved.
```

⛔ **`3290937`'s message gives the wrong cause.** It says that the dash on
Ubuntu reads `kill -TERM -- "-$pg"`. Measured after the push, with a process
group of two:

| shell | with `--` | without |
| --- | --- | --- |
| dash 0.5.12-12, `golang:1.25` | `Illegal number`, exit 2, 2 processes left | exit 0, 0 left |
| dash 0.5.12-6ubuntu5, `ubuntu:24.04` | `Illegal number`, exit 2, 2 left | exit 0, 0 left |
| dash 0.5.12-2, `debian:bookworm-slim` | `Illegal number`, exit 2, 2 left | exit 0, 0 left |
| busybox, `alpine` | `invalid number '--'`, exit 1, 0 left | exit 0, 0 left |
| bash, `golang:1.25` | exit 0, 0 left | exit 0, 0 left |

The row planted `--` in the TERM alone, and the KILL after the one-second grace
reached the group. So the session ended as stopped either way, and the case
could not see that the TERM had failed. `3290937` made the case read the
payload's background child, which proves the whole group is reached, and it
did not guard the TERM. The case now also reads a TERM trap in the payload, for
a stop and for a deadline, and a row plants `--` in each. The table holds 507
rows, and all three session rows are red in `golang:1.25`:

```text
  ok  wsl-toolkit: a session stop sends its TERM in a form dash reads                1 case(s), went red
  ok  wsl-toolkit: a session deadline sends its TERM in a form dash reads            1 case(s), went red
  ok  wsl-toolkit: a session stop reaches the payload's whole process group          1 case(s), went red
```

## TOOL-27. The Claude desktop app runs one account per user, and a second instance shares everything with the first

**Source** the operator, on 2026-10-08: a PowerShell script that runs separate
Claude desktop profiles from `~/.cc_profiles.json`, safe to run twice, sealed
from the shell that starts it, placed in `~/bin` and committed here. Authored and
built in the same session on that instruction, which is ruling 29.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

The Claude desktop app keeps one account per Windows user. A second instance
started with `--user-data-dir` alone still reads Claude Code's `~/.claude` and
`~/.claude.json`, so two accounts mix their settings, memory and session
transcripts.

⛔ **Started from a terminal, the app also belongs to that terminal.** It
inherits the shell's `CLAUDE_*` and `ANTHROPIC_*` variables, prints its log into
the terminal, and ends when the terminal closes. The operator met the last two on
2026-10-10, with an instance started by the bare command this session had given
on 2026-10-08.

## Premise

⭐ **Measured on 2026-10-08**, on Claude 2.26454.2.0, the MSIX package:

- A launch with `--user-data-dir` wrote `Local State`, `logs` and
  `claude_desktop_config.json` into the folder it named, so the app's own data
  moves with the flag.
- The default instance keeps its data under the package's `LocalCache`, and a
  PowerShell outside the package does not see the app's `%APPDATA%\Claude` at
  all. A file the app wrote there was absent from the same path in `pwsh`. So a
  profile folder under `AppData` would be two different folders.
- A second instance logged `Global shortcut registration refused` for
  Ctrl+Alt+Space. `AppxManifest.xml` declares the `claude` protocol, the
  `CoworkVMService` service and the `ClaudeStartup` task once, for every instance.

⚠ **Read, not measured:** the app passes `CLAUDE_CONFIG_DIR` from its own
environment to Claude Code. That is from `app.asar`, which reads
`process.env.CLAUDE_CONFIG_DIR` and falls back to `~/.claude`.

⭐ **Measured on 2026-10-10**, on the operator's own instance: a probe that
attaches to a process's console found it attached to a Windows Terminal tab,
with the tab's `pwsh` and three of the app's own processes. Its log recorded a
component killed with exit code `-1073741510`, `STATUS_CONTROL_C_EXIT`, when an
earlier tab closed. `Claude.exe` contains the string `ELECTRON_NO_ATTACH_CONSOLE`,
the switch Electron reads before it attaches to its parent's console.

## Approach

`scripts/cc_profile/cc_profile.ps1`, one file, with
[`../scripts/cc_profile/README.md`](../scripts/cc_profile/README.md) as its whole
reference and `scripts/cc_profile/tests/cc_profile.tests.ps1` as its suite.

- **The configuration** is hand-editable JSON, and every write goes through one
  door, `Save-ConfigText`, always under a named lock: validation, a refusal of a
  newer schema, a refusal when the file changed since it was read, a backup, an
  atomic replace and a read-back.
- **The launch** builds its environment from the registry, sets
  `CLAUDE_CONFIG_DIR` and `ELECTRON_NO_ATTACH_CONSOLE=1`, and starts the app
  through `cmd /c start` with breakaway, so it has no console and no live parent,
  and no job where the caller's job allows breakaway.
- **Every report on a running instance reads its console attachment**, so an
  instance that a terminal can end is named rather than reported as fine, and
  one whose console cannot be read is named too.

⛔ It does not delete a profile's data, edit `PATH`, touch `~/.claude`, or change
the PowerShell profile unless asked with `-AddToProfile`.

## Decision

**The app's parent is a `cmd.exe` that exits at once**, by default, and
`launch.via = direct` skips that hop. ⚠ The alternative was to name
`explorer.exe` as the parent with `PROC_THREAD_ATTRIBUTE_PARENT_PROCESS`. It
lost because that is the shape endpoint protection reports as parent process
spoofing.

**A launch that cannot detach refuses.** The first version fell back to
`Process.Start`, which hands the app this terminal's console and handles, and
that is the failure the tool exists to prevent.

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches anything
under `scripts/cc_profile/`, and the operator's `~/bin` copy is written by the
tool's own `install`.

## Prove

```bash
pwsh -NoProfile -File scripts/cc_profile/tests/cc_profile.tests.ps1 -Live -Mutate
```

Exit 0, with every case passed and every mutation row proved for the reason it
names. ⚠ `-Live` starts the real app, so it needs the app installed and a
desktop to draw on.

---

## Closing

**Closed 2026-10-10T08:22:19Z**, the instant the prove command's last run ended,
exit 0, after 12 minutes 41 seconds. `cc_profile` is in `~/bin`, and `cc_profile`
resolves by name in a new PowerShell and in `cmd.exe`.

```text
  ok    live-launch-survives-a-tree-kill-and-ends-with-the-app (57.8s)
  ok    live-a-kill-on-close-job-that-allows-breakaway-does-not-end-the-app (34.5s)
  ok    live-a-job-that-forbids-breakaway-is-reported (20s)
  ok    live-closing-the-terminal-leaves-the-app-running-and-silent (41.6s)
  ok    live-a-direct-launch-also-survives-closing-the-terminal (38.5s)
  ok    live-an-app-started-from-a-terminal-is-named-and-dies-with-it (41.4s)
cases=67 passed=67 failed=0 skipped=0 mutations=53 proved=53 theatre=0 misfired=0 broken=0 unrun=0
```

⭐ **The operator's question, answered by the running app.** The live tree-kill
case runs the script in-process in a shell, the way an alias does, and the
launch reads its own claims back. Its terminal printed:

```text
Launched 't-live' with Claude 2.26454.2.0.
Verified: pid 1471912 is running with its data in ~/Downloads/ToolKit/.tmp/cc_profile-tests/20261010T080938Z-30952f/live-launch-survives-a-tree-kill-and-ends-with-the-app-cb71/profiles/t-live.
Detached: it has no console and its parent has exited, so closing or killing this terminal does not end it. Quitting the app does.
```

The case then ran `taskkill /T /F` on that terminal, and the app was still
running 3 seconds later. Ending the app ended all its processes, and nothing
started it again in 5 seconds. Two more cases closed a pseudo-console terminal
around a launch, through `cmd` and directly: the app stayed off the console,
printed nothing into it, and outlived the closed tab.

⭐ **The premise, measured both ways.** An app started from a shell with
`ELECTRON_NO_ATTACH_CONSOLE` removed attached to that shell's pseudo-console, the
suite's own probe found it there, and closing the tab ended it. `doctor` failed on
it, `status` showed it ATTACHED, and focusing it warned. Started by `cc_profile`,
the same app had no console.

⛔ **Three reviews before this close found 39 defects and gaps**, and all 39 are
fixed in this change, 37 of them with a case. The two without are the lock, now
keyed on the file a write lands on, which only a symlinked configuration reaches,
and `#Requires -Version 7.5`, which PowerShell enforces before a line runs. The door sweep found 9, among them a purge that
moved the tool's own data folder and one `-Force` that also lifted the refusal to
launch elevated, which is why `-AllowElevated` exists. The guard-strength review
found 14 in the suite. The correctness review found 16, among them a profile block
that stopped the operator's whole PowerShell profile loading.
[`PROGRESS.md`](PROGRESS.md) has the list under "Review findings".

⚠ **The suite's first runs found 5 more, 1 in the script and 4 in the suite, and
all are fixed.** Under `-WhatIf`, the Appx module's first import printed 45 "What
if" lines. Turning off the preference in the function, in the script and globally
did not stop them, and `Set-Variable` honours `-WhatIf` itself. The package query
now runs in a runspace of its own, which prints none; in a scratch script it took
357 ms. In the suite, 2 mutation rows went red for another reason: each case
crashed on a later line before its own assertion. The harness counts that as
misfired rather than proved, and both cases now assert first. A case that counted
every profile `discover` registered also counted the operator's running instance.
And a log an ended app still held kept the run's folder once, so the removal now
retries.

⚠ **What is not measured.** Whether the app outlives a job that forbids
breakaway: the launch says so in `launch.log`, and the suite asserts only that.
A real Windows Terminal window: the suite closes a pseudo-console built the way
Windows Terminal builds one. An elevated instance probed from a normal shell,
which the door sweep suspected answers `unknown` and which `doctor` now reports.

## TOOL-28. A carriage return inside a line passes the control-bytes rule

**Source** found on 2026-10-21 while reading the muse adapter's probe for
[issue 37](https://github.com/Azathothas/ToolKit/issues/37). Filed and fixed in
the session ruling 30 authorised.
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

`tools/windows/wsl-toolkit/adapters/muse/probe.sh` line 58 reads `tr -d ''` on
screen and in a diff. Between the quotes is a literal carriage return, so the
line does what it means and no reader can see what that is. Its generated copy
under `internal/toolkit/adapters/` carries the same byte, and the gate is green.

## Premise

⭐ **Measured on 2026-10-21**: `git ls-files -z | xargs -0 grep -lP
'\r(?!\n)'` names exactly those two files, and `od -c` shows `'` `\r` `'` at
that line. Read: `ControlBytes` in
[`../tools/check/internal/checks/bytes.go`](../tools/check/internal/checks/bytes.go)
skips every `\r`, because a CRLF file is legitimate here, so it cannot tell a
line ending from a carriage return in the middle of a line.

## Approach

`ControlBytes` refuses a carriage return that no line feed follows, and the
probe writes `'\r'`, which `tr` reads as the same byte. The three agent probes
also write `\n` in place of a line break inside a `printf` quote.

## Consumers

None: the probe's behaviour does not change, and the rule is internal.

## Prove

```bash
sh scripts/common/check.sh control-bytes
```

Exit 0 after the fix, and exit 1 naming the probe's line with the byte put back.

---

## Closing

**Closed 2026-10-21T03:26:51Z.** `ControlBytes` refuses a carriage return that no
line feed follows, at the line it is on. The muse probe writes `'\r'`, and the three
agent probes write `\n` where a `printf` quote held a line break.

```text
sh scripts/common/check.sh control-bytes      exit 0
  ok     control-bytes
the byte put back into adapters/muse/probe.sh:
sh scripts/common/check.sh control-bytes      exit 1
  FAIL   tools/windows/wsl-toolkit/adapters/muse/probe.sh:94: a carriage return inside a line at offset 4073, which a reader cannot see; write it as an escape
```

1 mutation row, red. ⚠ **`gofmt` from Go 1.27 rewrote two single quotes in a doc
comment into a typographic quote**, so the case's comment says what the byte did in
words instead.

## TOOL-29. `PROGRESS.md` grew to 2,776 lines and no check fired

**Source** the operator, 2026-10-21: "why & how did PROGRESS.md get this large, it violates [work-todo.md]"
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

The model rewrites `PROGRESS.md` every session and gives it no history. Sessions
appended to it from 2026-09-15 on, until it held 116 findings, every review, every
session's measurements and host changes, and 30 rulings. `SUMMARY.md`, which is
overwritten, held four sessions.

## Premise

Measured on 2026-10-21 from git: 93 to 233 lines up to 2026-09-14, 468 on
09-15, 1,128 on 09-17, 2,506 on 09-27, 2,776 at `9784821`, over 162 commits. The record
check read the counts line and the work order, and nothing else of the file.

## Approach

Two rules in `tools/check/internal/checks/record.go`: the record carries the
model's sections and nothing else, under a ceiling of 200 lines, and the summary carries
one session.

## Consumers

None: the gate is this repository's own.

## Prove

```bash
sh scripts/common/check.sh record
```

Exit 0 on the rewritten record, and each of the five new rows red.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** Rules 8 and 9 of the record check: `PROGRESS.md` carries the
State, Baseline, This session, In progress, The work order and Open questions sections
and nothing else, under 200 lines, and `SUMMARY.md` carries one session. A heading in a
code fence is not a section.

```text
sh scripts/common/check.sh record, on the record as it stood     exit 1
  FAIL   TODO/PROGRESS.md is 2776 lines and the ceiling is 200
  FAIL   8 sections the model does not have, "Found, and not filed" among them
  FAIL   TODO/SUMMARY.md carries 4 sessions
record: 10 problems
sh scripts/common/check.sh record, on the rewritten record       exit 0
  ok     record
repo mutate --only 'record: '                                     10 of 10 guards proved
```

5 mutation rows, 5 of 5 red, and a case that runs the whole check so the rule is
proved to be called.


## TOOL-30. The docs check's cited-path rule never ran, and it carried another project's rules

**Source** found on 2026-10-21 while syncing the methodology
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

`docs/conventions/prose.md` says every cited path exists. The block that checks a
path named in backticks was empty, so a page could cite a file that moved a month ago.
The check also carried another project's tool families, experiment counts, archive
accounting and methodology provenance, none of which applies here, and four numbered
rules that were comments with no code.

## Premise

Read on 2026-10-21: `if pathsBind {}` in `docs.go`, and `citedPaths`,
`citedCommits`, `methodologyLinks` and `countDefects` have no caller. `git log -S`
finds no commit that ever called them: the port to one binary on 2026-09-09 arrived this
way. Armed against the tree, the rule reported 74 problems.

## Approach

Wire the rule for live pages, read a cited line and check the file has it, and
leave out the files that carry history: the changelog, the entries and the reference
sweeps. Delete what never ran. Fix the live pages it finds.

## Consumers

None: the gate is this repository's own.

## Prove

```bash
sh scripts/common/check.sh docs
```

Exit 0, with a case per kind of citation and the rows red.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** The cited-path rule runs for every live page: a path in
backticks headed by one of this tree's directories is tracked, and a `path:N` or
`path:N-M` names a line the file has. The changelog, the entries and the reference
sweeps carry history and are left out, as `docs/HISTORY/` already was. What never ran
is deleted: another project's tool families, experiment and POC numbering and counts,
archive accounting, methodology provenance, an empty loop, and four numbered rules that
were comments. The shell parser's name is reported, as its comment always said.

```text
the rule armed, before any page was fixed                        docs: 74 problems
  history the rule now leaves alone: the changelog 13, the entries 43,
  the reference sweeps 11; the old record 2; the resume file 1
  live pages naming a path that does not exist on purpose: 4, reworded
sh scripts/common/check.sh docs                                   exit 0
go test ./internal/checks/ -run TestACitedPathAndLineMustExist    14 cases, ok
repo mutate --only 'docs: '                                       9 of 9 guards proved
```

7 mutation rows, 7 of 7 red. ⚠ One came back BROKEN first, because removing the call
left `topLevel` unused; it now disables the rule's condition instead.


## TOOL-31. The gate's documented time is 30 seconds, and it takes minutes

**Source** found while measuring the old record's baseline, 2026-10-21
**Category** tooling, **Priority** P3, **Effort** S, **Status** done

---

## Problem

`check-gate.sh` and its twin say the full run is about 30 seconds, and
`docs/AGENTS.md` says under a minute. The measured runs took 131 to 245 seconds.

## Premise

Read on 2026-10-21; the times are in the old record's measurements.

## Approach

The scripts drop the number, and the router points at the measurement in `PROGRESS.md`.

## Consumers

None.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** `check-gate.sh` and its twin no longer state a time, and
`docs/AGENTS.md` says a few minutes and points at the measurement in `PROGRESS.md`.

```text
pwsh -NoProfile -File scripts/common/check-gate.ps1     exit 0, 24 of 24, in 654 s
```

⚠ **The 654 s is a loaded machine**, with seven builders compiling beside it, so it is
the reason not to type a number rather than a new number to type.


## TOOL-32. A workflow's own shell has no case

**Source** the old record's finding 33, and its review findings of 2026-09-17
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

`release.yml` stages, counts and signs the assets, `herdr-nightly.yml` prunes old
prereleases, and the publish reads back what it uploaded. All of it is shell inside YAML,
with no case and no mutation row, and a defect in it has shipped once.

## Premise

Read at `9784821`: `release.yml:165-185` and :249, `herdr-nightly.yml:183-197`.

## Approach

Move that logic into a script with cases and rows, and have the workflows call
it.

## Consumers

None outside the workflows.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0, with each new row red.

---

## Closing

**Closed 2026-10-25, merged from `rb/f7-tooling`, for the next release.** The release and nightly shell moved to Go with cases: `release-stage` takes its compiler as a parameter so its staging, `SHA256SUMS` and `GITHUB_ENV` line have a case, and every build is trimmed and CGO-free. The nightly's typed counts moved to `repo nightly-stage`, which writes `BUILD-INFO.json` in jq's shape and `SIGN_COUNT`; the sign step checks it. Built, reviewed twice, repaired once; its rows red on Windows and in golang:1.25; gate 24 of 24 on the merge.

⚠ No workflow has run on a GitHub runner yet: the first real runs are the next release and the next herdr nightly.


## TOOL-33. A Go case that passes only on Windows can reach `main`, because the Linux checks are run by hand

**Source** the old record's finding 42, met twice, and again on 2026-10-21
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

CI runs the Go tests and the mutation table on Linux. Locally they run on Windows,
and the container runs that copy CI are a step a session can skip. Three cases have
reached `main` green here and red on Linux.

## Premise

Read at `9784821`: `.githooks` holds `commit-msg` alone.

## Approach

A `pre-push` hook runs CI's Linux Go job and ShellCheck in containers through
the installed `wsl-toolkit`, and refuses the push when either fails or cannot run.

## Consumers

None.

## Prove

```bash
git push --dry-run
```

The hook runs both containers and its exit decides the push.

---

## Closing

**Closed 2026-10-25, merged from `rb/f7-tooling`, for the next release.** The pre-push hook runs CI's Linux jobs itself for a tree with no proof: ShellCheck in `ubuntu:24.04`, `check-go.sh` in `golang:1.25`, then every mutation row the push adds. A failure refuses the push; a pass files a proof keyed by the tree, so the next push of that tree is immediate. Each job checks a `git archive` of the commit and compares the copy's tree with the proved one. A Linux host proves natively. Driven with `git push --dry-run` against a throwaway bare remote: a passing tree, a cached tree and a ShellCheck failure.

⚠ Not additive for a developer: every push of a new tree runs the containers, about 94 seconds, and needs Go, `wsl-toolkit` and a working default base. Without them the push exits 2.


## TOOL-34. A PowerShell runner that cannot run can still exit 1

**Source** the old record's finding 34
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

Under `$ErrorActionPreference = 'Stop'`, `Write-Error` before `exit 2` ends the
script with 1, which means a check failed. `herdr-remote-probe.ps1` still does it, and a
throw during setup in `acceptance.ps1` or `consumer.ps1` ends with 1 as well.

## Premise

Read at `9784821`: `herdr-remote-probe.ps1:397-399`, `acceptance.ps1:262` and :274, `consumer.ps1:370-405`.

## Approach

Each runner exits 2 when it cannot run, a setup throw included, and a
forbidden-patterns row names the trap.

## Consumers

None.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0, and each runner's cannot-run path exits 2.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** `herdr-remote-probe.ps1` calls `Exit-Cannot` where it wrote an
error before `exit 2`. `acceptance.ps1` and `consumer.ps1` trap a throw during setup and
turn it into `Exit-Cannot`, and let a throw after setup through unchanged. A
forbidden-patterns row names the trap.

```text
the trap cut from acceptance.ps1, driven in a child pwsh
a throw during setup   exit 2 want 2 ok
a throw after setup    exit 1 want 1 ok
sh scripts/common/check.sh powershell                    exit 0
```

⚠ The first edit put a marker character in two files that were ASCII, and the analyzer
refused both for a missing BOM; the comments are ASCII again.


## TOOL-35. The gate's own list says the analyzer covers `scripts/` alone

**Source** the old record's finding 82
**Category** tooling, **Priority** P3, **Effort** S, **Status** done

---

## Problem

The analyzer reads every tracked `.ps1`, and two strings still say it reads `scripts/` only.

## Premise

Read at `9784821`: `tools/check/main.go:54` and `tools.go:54`.

## Approach

Both strings say what the analyzer reads.

## Consumers

None.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** `tools/check/main.go` and `tools.go` say the analyzer reads
every tracked `.ps1`.

```text
sh scripts/common/check.sh powershell                    exit 0
```


## TOOL-36. A changelog stamp later than the clock passes the gate

**Source** the old record's finding 89: five stamps were typed rather than read, and two were in the future
**Category** tooling, **Priority** P3, **Effort** S, **Status** done

---

## Problem

The changelog check reads each stamp's shape and order, never whether it is in the future.

## Premise

Read at `9784821`: no check calls `time.Now`.

## Approach

The changelog check refuses a stamp later than the clock, with a small allowance for skew.

## Consumers

None.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0, and a planted future stamp refused.

---

## Closing

**Closed 2026-10-21T09:46:45Z.** Rule 5 of the changelog check refuses a heading stamped later
than the clock, with ten minutes for a clock that runs fast, and a date alone only
after its day. `CHANGELOG.md`'s header lists the fifth rule.

```text
go test ./internal/checks/ -run TestAChangelogStampLaterThanTheClockIsRefused   5 cases, ok
sh scripts/common/check.sh changelog                                            exit 0
repo mutate --only 'changelog: '                                                3 of 3 guards proved
```

3 mutation rows, 3 of 3 red; one came back BROKEN first and was repointed.


## TOOL-37. A nightly whose upload fails loses the whole prerelease

**Source** the old record's finding 103
**Category** tooling, **Priority** P3, **Effort** S, **Status** done

---

## Problem

`gh release create` uploads inside the call that creates, and a failed upload
deletes the release. `release.yml` was fixed; the nightly still uploads that way, and
its read-back never fails.

## Premise

Read at `9784821`: `herdr-nightly.yml:168-171`.

## Approach

The nightly creates empty, uploads each asset, and fails when the read-back is short, as `release.yml` does.

## Consumers

None.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0, and the next nightly's run green.

---

## Closing

**Closed 2026-10-25, merged from `rb/f7-tooling`, for the next release.** The nightly's publish step is `repo nightly-publish`, with a fake-gh case and six rows: the create carries no asset, an existing prerelease is not created again, a failed upload stops the run, a short read-back fails it, only a `herdr-nightly-` tag is published, and `--repo` is required. `herdr-nightly.yml` calls it.

⚠ The entry's Prove asks for the next nightly run green, which this host cannot run.

## TOOL-38. The skills check never matches a text-tool call by its full path, and checks no `wsl-toolkit` flag

**Source** the review of the three skills, 2026-10-21
**Category** tooling, **Priority** P3, **Effort** M, **Status** done

---

## Problem

`skills.go:248` writes `"\text-tool.exe"`, where `\t` is a tab, so a call by full
path is never checked. The check holds each `wsl-toolkit` command name to the manual
and none of its flags, so a renamed flag in a skill passes.

## Premise

Read on 2026-10-21 by the review.

## Approach

Fix the string, and check every flag a fenced `wsl-toolkit` line passes against
that command's flags in the generated manual.

## Consumers

None.

## Prove

```bash
sh scripts/common/check.sh skills
```

Exit 0, with a case for a full-path call and one for an unknown flag.

---

## Closing

**Closed 2026-10-21T14:18:03Z.** The suffix is a raw string, so a call by its full
Windows path is read. Every long flag a fenced `wsl-toolkit` line passes after its
command is held to the flags the manual lists under that form, up to the payload: a
dashed word after `-c`, after `--`, or inside quotes is the base command's, not this
tool's. `--help` is accepted on every form. `skills/README.md` says what the check now
reads.

```text
a planted `wsl-toolkit gc --workspace . --bogus-flag` in skills/wsl-toolkit/SKILL.md
  FAIL   skills/wsl-toolkit/SKILL.md:24: passes `--bogus-flag` to `wsl-toolkit gc`,
         which tools/windows/wsl-toolkit/wsl-toolkit.1 does not list for that form
the file restored byte for byte; sh scripts/common/check.sh skills     exit 0
repo mutate --only 'skills: '                                          8 of 8 guards proved
```

4 mutation rows, 4 of 4 red, and 9 new cases.

## TOOL-39. CI takes 23 minutes and a push up to 44, and a mutation row can be proved by a sibling's failure

**Source** the operator, 2026-10-25: "what is so wrong that ci takes this long ... yes please fix it all", after a read-only analysis of CI's step timings
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

CI run 40156974353 took 1,373 s, its six mutation shards 1,228 to 1,371 s each, and three shards had run out of their 30 minutes on 1,202 rows. The pre-push hook took 370, 886 and 2,651 s. Separately, the harness marked a row ok for any failing exit once a case ran, so a mutation that broke a sibling package proved a guard that never went red.

## Premise

Measured from GitHub's step timings. Each toolkit row recompiles a 57k-line package about twice, rows run one at a time, modulo shards repeat baselines, the gate runs its checks in sequence, and no job caches Go builds. Read: `tools/repo/internal/mutate/mutate.go:300` and `:319-320`.

## Approach

Per-package mutated runs with `-vet=off` and verdicts read from `go test -json`; a worker pool with isolated copies at fixed paths; cost-balanced shards that keep pattern groups whole, 12 of them; a concurrent gate; the probes job's halves at once; Go caches with `GOFLAGS=-count=1`; mutation proofs only for changed modules, with a nightly and a release full run; the `go` job without its duplicate tests; the pre-push hook in one harness process with its three jobs at once.

## Consumers

None outside this repository. A developer's push runs faster.

## Prove

```bash
gh run view RUN --json jobs
```

A push that touches wsl-toolkit finishes CI in about 5 minutes with every row proved, and the verdicts match the old harness except named false-ok rows.

---

## Closing

**Closed 2026-10-25, on `main` at `a0ec0f6`.** The four `perf/*` branches merged as `ba099fb`, `ef86cbd`, `f6d75f5` and `aecf7eb`, and two fixes followed.

- **Harness.** Each row is judged from `go test -json`, and a row is ok only when a named case fails. A sibling's failure proves nothing now. On a 188-row Linux sample, the old and new harness gave the same verdict and case count on every row.
- **CI.** Run 40242199502 proved every `wsl-toolkit` row in 465 s, against 1,373 s in run 40156974353. Its 12 shards took 241 to 421 s, against 1,228 to 1,371 s for six. The probes job took 371 s against 572 s, and the Windows job 206 s against 291 s.
- **Kept proofs.** Run 40238416575 changed `tools/check` alone and finished in 335 s. Its shards took 32 to 69 s.
- **Pre-push.** The push of the four merges proved 173 rows, ShellCheck and the go job in 408 s, against 370 to 2,651 s before. Two later pushes took 246 and 227 s.

⚠ **The Prove's "about 5 minutes" is not met.** A `wsl-toolkit` push takes about 8 minutes, and its slowest shard sets that floor. `TOOL-40` holds the cost of each row that remains.

⚠ **The probes job's halves now run at once, and that exposed two racing cases.** Two runs of `go test` shared the fake scope's mark, so one run's deadline killed the other's child. A detached client's case waited a fixed 300 ms, which a loaded host outran. `a0ec0f6` fixes both, each reproduced first. `8848d92` makes a `--json` check print its findings on stderr, so a disagreement names its case.


## TOOL-40. Each mutation row's cost tracks the size of one 57k-line package and its serial tests

**Source** the operator, 2026-10-25: "what is so wrong that ci takes this long ... yes please fix it all", after a read-only analysis of CI's step timings; step 8 of that plan, left for later
**Category** tooling, **Priority** P3, **Effort** L, **Status** done

---

## Problem

A toolkit row recompiles `internal/toolkit` whole, and its 849 tests run in one process with no `t.Parallel`, 30 of them taking a second or more. Both grow with every change.

## Premise

Measured in the same analysis: 85 of 128 s of the package's tests are in 30 cases; `t.Setenv` in 47 test files blocks `t.Parallel`. After `TOOL-39`, CI run 40242199502's 12 shards took 241 to 421 s, and the slowest set the run's 465 s.

## Approach

Split the compiled test binary across 2 to 4 processes in the `go` check; give embedded shell scripts a test-time override so their rows skip a recompile; consider splitting `internal/toolkit` along its seams. Each step proves the same verdicts before and after.

## Consumers

None outside this repository.

## Prove

```bash
cd tools/windows/wsl-toolkit && go test ./internal/toolkit -count=1
```

The package's tests and a toolkit mutation row each take materially less time, with identical results.

---

## Closing

**Closed on main at `7269e63`, for 9.0.0, after an adversarial review.** A row on a file `internal/toolkit` embeds runs on its baseline's binary through `internal/embedswap`. An ok, or a skip its baseline made too, is kept from a run that took the bytes. Any other verdict is the first of two runs, and a compile is the second, so a green hand-in beside a red compile is BROKEN. Only the process that runs the cases writes the receipt. A process that cannot take its row stops and leaves a missed mark, and the row compiles. Each run has its own bytes file, and the receipt goes only over the staged bytes. `internal/parallelread` reads go/types objects to any depth. `internal/toolkitsource` holds it, so the toolkit's test binary links no go/types. Each listed case must start exactly once across the `-json` processes. A root spelled `DOWNLO~1` keeps the split. The go check took 104 and 114 s, against 122 and 116 s at `3460e0d`, and 492 and 610 s before the split. A 35-row embedded sample took 64 and 63 s, against 111 and 70 s, with the same verdicts. On Linux, 82 of 132 rows since `3db9519` needed no compile.

- ⚠ The package split was not made, so a `.go` row still compiles the package.
- ⚠ `parallelread` does not see a write through a copy of a map, slice or pointer, or through what a call returned. Nor does it see another package's own setters, and the README names each.

```text
linux-proof --rows-since 5feb917: proved tree 3d2b71e (commit 3460e0d), 28 rows
linux-proof --rows-since 3460e0d: proved tree 621c5b0 (commit 499e10c), 46 rows
```

## TOOL-41. One connection reset in herdr's build fails a whole release

**Source** the `wsl-toolkit-v9.0.1` release run, whose linux-aarch64 herdr build died in zig's dependency fetch
**Category** tooling, **Priority** P2, **Effort** S, **Status** done

---

## Problem

`herdr-build.yml` runs `cargo build` once. herdr's build script runs zig, which fetches libghostty-vt's dependencies from deps.files.ghostty.org. One connection reset there failed the build, so the publish and the smoke were skipped and the release waited on a re-run.

## Premise

Read at `2225272`: the Linux and Windows build steps each call `cargo build` with no retry. The log ends on `HTTP response read failure: ConnectionResetByPeer` from zig's fetch of zlib.

## Approach

Each build step tries three times, 30 and then 60 seconds apart, and names each failed try. A later try reuses what the earlier one compiled. The nightly herdr build runs the same file, so it exercises the change before the next release.

## Consumers

None. A build that fails three times fails as before.

## Prove

```bash
gh workflow run herdr-nightly.yml
```

The nightly's four builds pass through the changed steps.

---

## Closing

**Closed on main at `2e871e0`.** Each herdr build step tries `cargo build` three times, 30 and then 60 seconds apart, and names each failed try. A later try reuses what the earlier one compiled. The nightly builds nothing for a herdr commit it already published, so `herdr-build.yml` was dispatched on `main` for v0.9.5. All four targets built through the new steps, each on its first try.

- ⚠ No reset happened on that run, so the retry path itself has not run. It runs at the next reset.

```text
gh run 40605845890, herdr-build.yml on 2e871e0, ref v0.9.5: 4 of 4 jobs green
```

---

## TOOL-42. Defender holds several cores for days, and nothing names the loop behind it

**Source** the operator, from a PC where `MsMpEng.exe` held two to four cores for days, with the fans at full speed
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

Task Manager names only `MsMpEng.exe`. Folder exclusions, the scan CPU limit and reboots
did not help, and the load came back after each reboot. Nothing on the machine said which
process caused it, or whether killing that process was safe.

## Premise

Measured on the operator's PC, Windows 11 26300. A Defender performance recording showed
26 s of file scanning in 346 s, while `MsMpEng` used 150 to 414 percent of one core, so the
cost was not file scanning. A 30 s `Win32_ProcessStartTrace` count found 11,719 process
starts, almost all Git Bash `bash`, `grep`, `jq`, `tr`, `cut` and `sed`. They came from about
ten copies of one watch loop. An agent's background monitor had started a new copy each time
it re-armed, and each old copy ran on with no parent reading it. Killing the orphaned copies
took the rate from about 23,000 starts a minute to about 1,300, and `MsMpEng` to 5 to 17
percent of one core.

⚠ Read, not measured: Defender documentation says that a path exclusion skips scans of
files and does not skip the inspection of a process at its start. The measurement agrees
with it.

## Approach

`scripts/stormwatch/stormwatch.ps1`, one Windows PowerShell script with no dependency. A
logon task runs it elevated and hidden from `C:\Program Files\StormWatch`. It samples
Defender's CPU, the process-start rate, orphaned duplicate interpreter command lines and
`WPR_initiated_*` trace sessions. When one trips, it writes a Markdown and JSON report pair,
a Windows notification, an Application event and an optional ntfy post. `verify` re-checks a
report's processes by pid, start time and command line. `mitigate` kills only what `verify`
calls SAFE. `scripts/stormwatch/README.md` is the reference, and `skills/stormwatch/SKILL.md`
the standalone skill.

⛔ It kills nothing on its own unless `AutoKillOrphans` is set. It never calls a program that
is not a script interpreter SAFE.

## Consumers

None: no repository fetches it. The operator's PC runs an installed copy.

## Prove

```powershell
pwsh -NoProfile -File scripts/stormwatch/tests/stormwatch.tests.ps1
```

Exit 0, and the last line reports no failed case. The cases also run under Windows
PowerShell 5.1.

---

## Closing

**Closed 2026-12-05T10:45:08Z, in the change that adds it.** The script, its README, its
suite and the skill are under `scripts/stormwatch/` and `skills/stormwatch/`. It is
installed on the operator's PC as the task `StormWatch`.

```text
cases=44 passed=44 failed=0 skipped=0
```

The same suite under Windows PowerShell 5.1 printed the same line. PSScriptAnalyzer, with
the gate's two exclusions, reports nothing on either file.

Driven on the operator's PC, against two leaked copies of a forking `bash` loop:
`diagnose` found a leak finding and a spawn finding at 116 to 147 starts a second. Then
`verify latest`, unelevated, called both copies SAFE, exit 1. `mitigate latest` killed them
and the two children forked while they died, exit 0. A second `verify` called both GONE and
the finding RESOLVED, exit 0.

⛔ **The first live runs found two defects, and each is now a case in the suite.**

- `verify` called Explorer SAFE. Explorer's parent exits at sign-in, so "no live parent"
  alone says nothing about a program. A process that is not a script interpreter is now
  PROTECTED, and no flag kills it. No kill happened: the run was stopped at `verify`.
- `mitigate` killed one of the operator's own processes: a detached PowerShell monitor in
  notify-only mode, which was third among the spawn finding's sources. One orphaned script
  is not proof of a leak, because a detached job looks the same. Only duplicated orphaned
  copies are SAFE now. A single one is ORPHANED, and `mitigate` kills it only with
  `-IncludeOrphaned`. A spawn finding targets only a script that carries a quarter of the
  storm threshold. The operator was told which process was killed, and how to start it again.
- `install` over a running copy left the old watchdog alive. Stopping the task did not end
  the PowerShell under it, and the survivor held the single-instance lock, so the new copy
  logged "another StormWatch is running" and exited. `install` and `uninstall` now stop
  every running watchdog but themselves, and `install` fails unless the task is Running.
  Driven: the reinstall over the old copy logged `started` from the new one.

## TOOL-43. Colab runtimes are driven from a tool that lives outside this tree, and four of its gaps cost the fleet

**Source** the operator, through the vps-setup session that measured Colab persistence on 2026-12-10
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

`gc_profile` drives Google Colab CPU runtimes for the operator's fleet from a repository of its own.
The fleet's research found four gaps. A Drive mount waits for Enter at a consent URL and then fails
with a traceback. No token reaches Drive without a click per runtime. A runtime assigned by `up`
whose tailnet join then failed was found only by `ps`. Data into a runtime over its tailnet node
moved at about 2 MB/s, against 92 MB/s from the internet.

## Premise

Measured on the operator's PC and on runtimes of both accounts. The profile's existing grant holds
`drive.file`, and Google's token endpoint narrows a refresh to it (the answer and tokeninfo carry
`drive.file` alone, 3599 s). Drive refuses that token with `SERVICE_DISABLED` until a request names
a quota project with Drive's API on. tailscaled on a runtime logs that it cannot set its UDP read
buffer, and the socket drops bursts: the runtime has no `CAP_NET_ADMIN`. Colab's front end forwards
only Jupyter's routes, and one contents-API request at a time is limited by its round trip.

## Approach

Move the tool to `scripts/gc_profile/` with its history: the 47 commits replayed onto `main`,
the tool credits removed from their messages, the raw measurement runs and the first build's
research left out because they name accounts. Its profiles and grants stay where they were, in
the account's home. Then add `drive mount|status|unmount` with `drive_consent_required`,
`token` and `drive token|setup` for a `drive.file` token with no click, a named runtime in every
`tailscale up` failure and `--release-on-failure`, parallel `put`, ranged `get` and `fetch`,
`keepalive --release-at-end` and `--drive-token`, `cost`, `shapes`, and `install`, a frozen copy in
`~/bin` as cc_profile and ag_profile install. The secrets rule now passes
RFC 2606 example addresses and the digests in `uv.lock`.

## Consumers

`vps-setup` runs it by path. Its row in [`../docs/consumers.md`](../docs/consumers.md) says what it changes.

## Prove

```bash
cd scripts/gc_profile && uv run --frozen --no-sync pytest -q -p no:cacheprovider
```

Exit 0, and no failed case.

---

## Closing

**Closed in the change that adds it.** The suite passes on this host, and the tree rules pass
over the new files: docs, markers, secrets, control bytes, placeholders, line endings, one home,
STE, shell, shellcheck and size.

Driven on four standard runtimes of the two accounts, each released and verified gone, with
`ledger --open` empty at the end. A `drive.file` token written by `drive token` moved 64 MiB up at
37.6 MB/s and down at 48.8 MB/s through Drive's REST API on the runtime, MD5 checked. `drive
mount` without a consent answered `drive_consent_required` with the URL; with `--wait` it mounted
26.6 s after the click, and a remount took 16.4 s with no click. `put` of 32 MiB took 6.9 s with
eight streams and 19.6 s with one, SHA-256 equal on both ends. `fetch` pulled 41.8 MB at 82.6 MB/s.

⛔ **Two defects found by driving it, each now a case.**

- The consent wait polled a fresh authorization each time, and the click on the first URL did
  not carry over: the approval belongs to the round in the URL's `state`. It now polls that round.
- `up --drive-token` failed after the assign, because the token cell printed its answer without
  the result marker. The failure still named the runtime as assigned, as designed.

⚠ **The tailnet's inbound limit is the network's.** Colab holds inbound UDP to a VM at about 16 to 17
Mbit/s for all flows together (from a fleet host: 2.0 MB/s with no drop at the socket or in netstack;
two flows from two nodes: 0.80 + 0.90). Receive-path patches for a capped socket are
[PodUtils/static-pkgs#45](https://github.com/PodUtils/static-pkgs/pull/45), from the request
[#43](https://github.com/PodUtils/static-pkgs/issues/43). In a lab with that socket they take one
stream from 4.6 to 24.7 MB/s; on Colab they equal upstream, so bulk data takes `put`, `fetch` or Drive.

Two blind dogfood sessions, one on each account, drove the installed copy from `--help` and the
README alone. They sent 23 distinct reports: 21 fixed and re-tested by them, one documented (cmd.exe's
own Ctrl-C prompt), and two left as they are (an `Assigning` line before a local refusal, and `doctor`,
which cannot tell offline whether a runtime still runs). The medium ones were an empty
`up ""` name that assigned, `down NAME` saying `session_not_found` while an assign of NAME was in doubt,
and a failed `tailscale up` leaving its daemon running.

## TOOL-44. gc_profile gives a GPU or TPU runtime none of what a CPU runtime gets, and two refusals cost the account

**Source** the operator, from the vps-setup session that measured Colab accelerators on 2026-12-11; issues 48, 49 and 50
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

`gc_profile up` assigns CPU runtimes only. A GPU or TPU runtime comes from the pass-through,
`gc_profile colab -- new -s NAME --gpu T4`, and that path has three defects.

- **Issue 48.** Colab answers HTTP 503 when it has no capacity for one accelerator. gc_profile
  reads that as an account throttle and starts the account's assign cooldown: 30 minutes, then 60.
  For that time the account can assign nothing, a CPU `up` included.
- **Issue 49.** A TPU allocation takes longer than the official CLI's read timeout of about 120 s.
  The `new` fails with "timed out", gc_profile records `runtime.create_failed`, and the runtime
  lands minutes later with no name and no ledger record. `ledger --open` does not show it and
  `down --all` leaves it alone as a foreign runtime.
- **Issue 50.** The pass-through has no JSON answer, `--wait`, `--label`, `--keepalive`,
  `--release-at-end`, `--drive-token` or `--profiles`. `ps` shows `cuPerHour: null` for these
  runtimes, `cost` prices them as a standard CPU runtime, and `shapes` lists CPU shapes only.

## Premise

Measured on 2026-12-11 with the installed copy at `e185030`, on both Pro accounts. Both are
eligible for T4, L4, G4, A100, V5E1 and V6E1, and not for H100.

| runtime | vCPU | RAM GiB | CU/h (the account meter's rate) | assigned in |
| --- | --- | --- | --- | --- |
| CPU standard | 2 | 12 | 0.08 | 4 s |
| CPU highmem | 8 | 51 | 0.26 | |
| T4 | 2 | 12 | 1.32 | 12 s |
| T4 `--high-mem` | 8 | 50 | 2.17 | 12 s |
| L4 (one shape) | 12 | 52 | 2.73 | 12 s |
| TPU v5e-1 (one shape) | 24 | 47 | 3.43 | more than 127 s |

G4 and A100 answered 503 on both accounts at every try, and V6E1 answered 502 after 245 s, twice.
The 503 is the one `_colab_new` in `src/gcprofile/cli.py` matches with `_THROTTLED_RE`. The late
TPU showed in `ps --all` as `managed: false`; `adopt` named it, and `exec`, `sh`, `ssh`,
`tailscale up`, `drive token` and `down` then worked on it as on a CPU runtime.

Read, not measured: `ColabApi.assign` in `src/gcprofile/colab.py` already takes `variant` and
`accelerator`, and `ColabApi.find` sends `DEFAULT` and `NONE` whatever was assigned.
`_write_session` in `src/gcprofile/runtimes.py` writes `variant="DEFAULT"`. The official CLI sends
no `shape` for L4, V5E1 and V6E1, which have one shape.

⚠ The public backend's `runtimeSpec` for an accelerator is unverified: no account has reached it.

## Approach

One path, the one `up` has: `assign_tracked` in `src/gcprofile/runtimes.py`.

1. `up NAME --gpu X | --tpu X [--high-mem]`. `assign_tracked`, `ColabApi.assign`, `find`,
   `reconcile_intents` and `_write_session` carry the variant and the accelerator, and the intent
   record keeps both so that a reconcile asks with the same words.
2. An accelerator in the account's `ineligible*` list is refused before any request, as
   `accelerator_ineligible`.
3. A 502, 503 or 504 on an accelerator assign is `accelerator_unavailable`, with the accelerator
   and `retryAfterSeconds`. It counts against the assign budget and starts no account cooldown.
   A 429 stays a throttle. `--gpu L4,T4` tries the next accelerator, then `--profiles` the next
   account.
4. The assign's read timeout for a TPU is 600 s. A timeout leaves the intent open, as it does
   for a CPU assign, and `reconcile_intents` finds the runtime by its nbh.
5. `colab -- new` gets the same two rules: the 503 with `--gpu` or `--tpu` is
   `accelerator_unavailable`, and `COLAB_CLI_REQUEST_TIMEOUT` defaults to 600 for a TPU. A `new`
   that ends in "timed out", 502 or 504 records an assign in doubt with the variant, accelerator
   and `-s` name. `ps`, `up` and `new` then record a listed runtime of that accelerator that
   nothing else accounts for under that name, with `recovered: true`.
6. `accounting.py` holds the measured rate per accelerator and shape. `ps`, `up`, `cost` and
   `shapes` read it, and `shapes --all` lists each accelerator with the account's eligibility.
7. `adopt` and `ps --repair` write the session with the listing's variant and accelerator.

⛔ No second assign path beside `assign_tracked`, and no retry loop that repeats a refused request
on the same account.

## Consumers

`vps-setup` runs the installed copy. Every JSON field it reads is unchanged. `up` adds `variant`,
`accelerator`, `cuPerHourSource` and `acceleratorAttempts`; `ps` rows add `cuPerHour`; `shapes` adds
`accelerators`. Not breaking.

## Prove

```bash
cd scripts/gc_profile && uv run --frozen --no-sync pytest -q -p no:cacheprovider
```

Exit 0, and no failed case.

---

## Closing

**Closed in the change that adds it.** The suite passes on this host, with 16 new cases in
`tests/test_round29.py`, and the gate passes.

Driven on runtimes of both accounts from this branch, each released and verified gone:

- `up --gpu T4 --wait --drive-token --keepalive 20 --max-hours 0.5 --release-at-end`: assigned in
  4.1 s, the kernel answered, the token written, the keep-alive running; `cuPerHour` 1.32 from the
  meter (the account's rate went from 0 to 1.32). `ps` and `cost` said the same.
- `up --gpu A100,T4`: A100 refused with 503 (`accelerator_unavailable`, backed off 300 s), T4 assigned
  45 s after the start. `cooldownUntil` stayed null, and a CPU `up` on the same account was assigned
  in 4.1 s.
- `up --tpu V5E1` with its POST cut to 20 s (`GC_PROFILE_ACCELERATOR_TIMEOUT=20`): `assign_in_doubt`,
  `retryAfterSeconds` 1777, the intent open with its variant and accelerator. `ps` asked Colab about
  it every 90 s for 30 minutes; nothing landed, the meter's rate stayed 0, and `ps` closed it as
  `abandoned` at the end of the grace. A slow TPU that lands is recorded under its name by the
  same path; that half is proven by the suite's cases, because this one did not land.
- 0.04 CU in all, against a budget of 10.

⚠ **Two places where the build differs from the approach above, on purpose.**

- A 502 or 504 on an accelerator POST is NOT `accelerator_unavailable`: the request may still be
  carried out (the V6E1 502 came after 245 s), so it leaves the assign in doubt, as a timeout does,
  and only the 503 is a capacity refusal. Read as a refusal, a 502 that lands later would bill
  with no record, which is issue 49 again.
- The capacity refusal backs that one accelerator off for 5 minutes in the profile
  (`accelerators.json`), so a loop over `--gpu` cannot hammer it; the account's cooldown is untouched.

---

## TOOL-45. The ChatGPT/Codex desktop app runs one account per user, and `--user-data-dir` alone still shares `~/.codex` and `%APPDATA%\Codex`

**Source** the operator, on 2026-12-13: a PowerShell script `cg_profile` that runs isolated
ChatGPT/Codex desktop profiles from `~/.cg_profiles.json` matching `cc_profile` and `ag_profile`,
verified live, committed to `main`, and installed into `~/bin`. Authored and built in the same
session on that instruction (ruling 36).
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

The Windows ChatGPT/Codex desktop app (`OpenAI.Codex`) keeps one account per Windows user.
Starting a second instance with `--user-data-dir` alone fails to isolate either Electron state or
Codex state: `early-bootstrap` overwrites `app.setPath("userData")` back to `%APPDATA%\Codex`
unless `CODEX_ELECTRON_USER_DATA_PATH` is set, and `app-server-host` only preserves `CODEX_HOME`
across shell-environment reloads when `CODEX_ELECTRON_USER_DATA_PATH` is set. Launching the raw
MSIX executable directly also drops package identity and slows startup.

## Premise

⭐ **Measured on 2026-12-13**, on `OpenAI.Codex` `26.1209.2770.0` (`OpenAI.Codex_2p2nqsd0c76g0`):

- Direct `WindowsApps\...\app\ChatGPT.exe` ran with `no-package-identity`, took 10.5 s to start,
  and created an empty `%APPDATA%\Codex\web` folder.
- The MSIX execution alias `%LOCALAPPDATA%\Microsoft\WindowsApps\chatgpt-desktop.exe` preserved
  MSIX package identity and primary runtime framework, started in 1.6 s, wrote 36 files into the
  isolated `UserDataDir` and 24 files into the isolated `CODEX_HOME`, left `%APPDATA%\Codex`
  untouched, and started signed out (`hasAccount=false`) beside a running default instance.
- `app.asar` inspection confirmed all internal named pipes are UUID-scoped per instance, workspaces
  for non-default `CODEX_HOME` scope under `workspaces\instances\<hash>`, OAuth sign-in returns
  over `http://localhost:1455/auth/callback` (fallback `1457`) directly to the profile's own
  `codex.exe`, and `auth.json` stores `id_token` JWT claims (`email`, `chatgpt_plan_type`) with no
  Windows Credential Manager entries.
- ConPTY probe on both `chatgpt-desktop.exe` and direct `app\ChatGPT.exe` measured `state=none`
  and survival after closing the pseudo-console: Owl `ChatGPT.exe` 26.x does not call
  `AttachConsole(ATTACH_PARENT_PROCESS)` on its own.
- `CreateDesktopW` probe on `chatgpt-desktop.exe` measured `visibleOnHidden=3`,
  `visibleOnDefault=0`, `uddEntries=1741`, `chdEntries=417`, and `CloseDesktop=True`, allowing
  `-Live` tests to run completely in the background without stealing focus.

## Approach

`scripts/cg_profile/cg_profile.ps1`, with
[`../scripts/cg_profile/README.md`](../scripts/cg_profile/README.md) as its standalone reference
and `scripts/cg_profile/tests/cg_profile.tests.ps1` as its offline, live, and mutation suite.

- **Three-part isolation:** every non-default launch sets `--user-data-dir`,
  `CODEX_ELECTRON_USER_DATA_PATH`, and `CODEX_HOME` (default `<userDataDir>\.codex`) plus
  `ELECTRON_NO_ATTACH_CONSOLE=1`, built from a clean Windows registry environment with Codex,
  OpenAI, ChatGPT, Owl, Electron, and Node TLS variables scrubbed.
- **MSIX alias preference:** app discovery prefers `chatgpt-desktop.exe` paired with `OpenAI.Codex`
  package metadata, falling back to direct MSIX, registry AppModel, per-user, machine, and running
  instances.
- **Atomic, locked config & safe filesystem guards:** every write passes `Test-Config` and
  `Save-ConfigText` under `Local\cg_profile-<sha256>` with SHA-256 stale-write checks, reparse-point
  containment, NUL-byte rejection, DOS device name rejection, and `.cg-trash` soft purges.
- **Process-tree tracking & live read-back:** `Get-ChatGptInstances` filters by session ID, checks
  child `CreationDate >= parent.CreationDate`, tracks `codex.exe` and helper descendants, and
  `Stop-ProfileInstances` verifies process name and start time before terminating. `Confirm-Isolation`
  verifies process startup, `UserDataDir` writes (ignoring empty `.codex`), `CodexHomeDir` writes,
  and console detachment.
- **Background live suite:** `-Live` tests create a hidden Win32 desktop (`CreateDesktopW`) by
  default (`-ShowWindows` opts in to visible windows).

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches `scripts/cg_profile/`. The
operator's `~/bin` copy is installed by `cg_profile.ps1 install`.

## Prove

```bash
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1 -Live -Mutate
```

Exit 0, every case passed, every guard mutation proved, and the full 24-check gate green.

---

## Closing

**Closed 2026-12-13T04:36:53Z.** Final unfiltered hidden-desktop `-Live -Mutate` run exited 0 in
7 minutes 39 seconds with zero foreground window popups:

```text
  ok    live-launch-survives-a-tree-kill-and-ends-with-the-app (44.9s)
  ok    live-a-kill-on-close-job-that-allows-breakaway-does-not-end-the-app (10.3s)
  ok    live-a-job-that-forbids-breakaway-is-reported (6.8s)
  ok    live-closing-the-terminal-leaves-the-app-running-and-silent (20.8s)
  ok    live-a-direct-launch-also-survives-closing-the-terminal (21.5s)
  ok    an-attached-instance-is-named-by-doctor-status-and-focus (4.3s)
cases=71 passed=71 failed=0 skipped=0 mutations=60 proved=60 theatre=0 misfired=0 broken=0 unrun=0
```

⭐ **Two independent reviews (Deep Code Review and Security Review) ran before closing.** They
caught a missing `stop` command dispatch, `seed` default/blocklist gaps (`history.jsonl`,
`*.sqlite*`, nested reparse points), `remove -PurgeData` schema/lock TOCTOU ordering,
`Get-DirActivityUtc` false positives on newly created `.codex`, PID-reuse/session checks in
`Stop-ProfileInstances`, NUL-byte injection in Win32 env blocks, `.cmd` CWD hijacking and delayed
expansion, tab-completion quoting, and README/help claim mismatches. All findings were fixed and
re-verified under `-Live -Mutate`.

---

## TOOL-46. `cg_profile default` splits Owl userData from Start Menu, and local sessions have no multi-profile bridge to ChatGPT Dots or `aeon_child` subagents

**Source** the operator, on 2026-12-13: unify `cg_profile default` with the Start Menu `web\Codex`
device identity, and build `scripts/dot_bridge/` as a unified multi-profile Dots and isolated
subagent bridge, verified offline and live across both signed-in profiles, committed to `main`, and
installed into `~/bin` with MCP wiring. Authored and built in the same session on that instruction
(ruling 36).
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Two linked gaps blocked multi-profile ChatGPT/Codex desktop workflows:

1. Launching `cg_profile default` via the MSIX execution alias `WindowsApps\chatgpt-desktop.exe`
   without `--user-data-dir` caused Owl's native `chrome_elf.dll` to look for
   `WindowsApps\resources\owl-app.ini` (which does not exist), fall back to the `argv[0]` stem
   (`chatgpt-desktop`), open `LocalCache\Roaming\Codex\web\chatgpt-desktop` instead of
   `web\Codex`, and mint a duplicate `.codex-tpp-local-executor-installation-id` device entry.
2. Local Codex sessions, cloud Codex sessions, and external agent harnesses had no profile-isolated
   bridge to drive ChatGPT Dots rooms (`/tbo`, `/messaging`, Celsius WebSocket) or spawn isolated
   `aeon_child` cloud subagents (`/oaiproto.codex_app_server_backend.*`) without leaking credentials
   across `cg_profile` accounts.

## Premise

⭐ **Measured on 2026-12-13**:

- Read-only inspection of `chrome_elf.dll`, `chrome.dll`, `resources\owl-app.ini`, and `app.asar`
  confirmed `chrome_elf.dll` resolves `[Owl] UserDataDirectoryName=Codex` relative to `argv[0]`
  before JS runs, while `chrome.dll` ignores late `app.setPath("userData", ...)` changes. A live
  Win32 `CreateProcessW` alias probe proved Windows App Execution Aliases preserve custom `argv[0]`.
- Live endpoint probes across two signed-in profiles (`default` and a second isolated profile)
  confirmed Plane 1 REST (`/tbo`, `/messaging`, `/wham/usage`), Plane 1 Celsius WebSocket
  (`/celsius/ws/user` JSON-array `[connect, subscribe]` batch handshake), and Plane 2 ASB gRPC-JSON
  (`/oaiproto.codex_app_server_backend.{DiscoveryService/ListModels,ThreadService/Prewarm,ThreadService/Attach,ThreadService/AddUserMessage}`).

## Approach

1. **`scripts/cg_profile/` `default` identity fix:**
   - Propagate `AppId`, validated `Aumid` (`<PackageFamily>!<AppId>`), and `TargetExe`
     (`<InstallDir>\app\ChatGPT.exe`) onto MSIX candidates in `cg_profile.ps1`.
   - For clean `default` launches on non-override MSIX packages, activate via Win32
     `IApplicationActivationManager::ActivateApplication` (matching Start Menu so Owl opens
     `web\Codex` with no `--user-data-dir`). When custom env, scrubbed registry env, `envMode =
     "inherit"`, or elevated launch applies, launch `chatgpt-desktop.exe` as `lpApplicationName`
     with `TargetExe` as `argv[0]` so `chrome_elf.dll` finds `resources\owl-app.ini` and still
     opens `web\Codex`.
   - Extend `tests/cg_profile.tests.ps1` with offline coverage and 6 guard mutations, and document
     the behavior and multi-profile Dots device registration in `scripts/cg_profile/README.md`.
2. **`scripts/dot_bridge/` unified multi-profile Dots and subagent bridge:**
   - One frozen `uv` Python package with `.sh` (`dot_bridge`), `.ps1`, and `.cmd` launchers.
   - Strict four-step `CODEX_HOME` resolution (`--codex-home`, `--profile`, `CODEX_HOME`, `~/.codex`),
     cross-profile access locked off by default, fresh `auth.json` reads per request,
     `dot_bridge_refresh.lock`-coordinated `codex app-server` token refresh, and opt-in direct
     OAuth refresh (`--allow-direct-refresh`).
   - Plane 1 REST + Celsius WS batch client (`/tbo`, `/messaging`, `/wham/usage`, `/celsius/ws/user`)
     and Plane 2 ASB NDJSON streaming `aeon_child` client (`/oaiproto.codex_app_server_backend.*`)
     with read-only sandbox and on-request approval defaults.
   - Five interfaces from one package: 25-tool stdio MCP server (`mcp`), operator CLI, zero-port WS
     watcher and local thread relay (`watch`), opt-in loopback HTTP gateway (`serve`: `/mcp`,
     `/v1/models`, `/v1/chat/completions`, `/v1/responses`), and opt-in ACP stdio adapter (`acp`).
   - `install` (shims in `~/bin`) and `install-mcp --all-profiles` (comment-preserving TOML splice
     with `tomllib` verification and timestamped backups).

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches `scripts/cg_profile/` or
`scripts/dot_bridge/`. Both install locally into `~/bin` via their `install` commands.

## Prove

```bash
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1 -Live -Mutate
```

```bash
sh -c 'cd scripts/dot_bridge && uv run --frozen --no-sync pytest -q -p no:cacheprovider'
```

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0 on all three commands, 100% pass and proved on `cg_profile`, 42/42 offline tests green on
`dot_bridge`, ruff/shellcheck/PSScriptAnalyzer/STE clean, and all 24/24 gate checks `ok`.

---

## Closing

**Closed 2026-12-13T08:07:31Z.** Final hidden-desktop `cg_profile.tests.ps1 -Live -Mutate`
exited 0 in 7 minutes 56 seconds with zero foreground window popups, `dot_bridge` offline pytest
exited 0 with 42/42 passed + ruff/shellcheck/PSScriptAnalyzer/STE clean, and live wire
verification passed end-to-end across both signed-in profiles:

```text
  ok    default-profile-keeps-start-menu-web-codex-identity (1.8s)
  ok    live-launch-survives-a-tree-kill-and-ends-with-the-app (46.3s)
  ok    live-a-kill-on-close-job-that-allows-breakaway-does-not-end-the-app (10.7s)
  ok    live-a-job-that-forbids-breakaway-is-reported (7.2s)
  ok    live-closing-the-terminal-leaves-the-app-running-and-silent (21.4s)
  ok    live-a-direct-launch-also-survives-closing-the-terminal (22.1s)
  ok    an-attached-instance-is-named-by-doctor-status-and-focus (4.3s)
cases=72 passed=72 failed=0 skipped=0 mutations=66 proved=66 theatre=0 misfired=0 broken=0 unrun=0
```

```text
..........................................                               [100%]
All checks passed!
```

⭐ **Independent Security and Deep Code Reviews completed for both tools.** Every finding across
both reviews was closed and re-verified, and live verification across both signed-in profiles
confirmed Plane 1 REST (`/tbo`, `/messaging`, `/wham/usage`, unnamed primary Dot `"Dot"` +
`is_from_dot`), Plane 1 Celsius WebSocket (`[connect, subscribe]` batch ACK), Plane 2 ASB
(`/oaiproto.codex_app_server_backend.*` `ListModels` 9 models + `Prewarm` -> `Attach` ->
`AddUserMessage` + NDJSON error unwrapping), stdio MCP (25 tools + cross-profile refusal), HTTP
gateway (`/healthz`, 401, 403 bad-Origin, `/mcp`, `/v1/models` 10 models), and ACP (`initialize` +
`session/new`).

---

## TOOL-47. `dot_bridge` lacks isolated multi-project sessions, model context windows, quota-aware failover, and zero-PII usage analytics

**Source** the operator, on 2026-12-13: extend `scripts/dot_bridge/` to run multiple parallel
projects with strictly isolated multi-turn context, expose real model context windows and effort
levels, detect and fail over across separate Codex Cloud and Dot quota pools, and record rich
zero-PII usage analytics across all interfaces, verified offline and live, committed to `main`,
and re-installed in `~/bin`. Authored and built in the same session on that instruction (ruling 36).
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

After `TOOL-46`, `scripts/dot_bridge/` drove single-shot `aeon_child` delegations and Plane 1 Dot
rooms, but left four operational gaps for multi-project orchestration:

1. Parallel projects had no persistent per-project session registry (`project_id` to `thread_id`),
   no multi-turn `Resume` with stale-thread recovery, no strict `(threadId, turnId)` stream filter
   on `Attach`, and no bounded FIFO wait queue when concurrent slots filled.
2. `DiscoveryService/ListModels` omits `context_window` and `max_context_window`, so callers could
   not inspect real context ceilings or request the `872000` extended context override.
3. Plane 2 Codex Cloud (`aeon_child`) and Plane 1 ChatGPT Dots use separate quota pools, and Dots
   surfaces hidden limits reactively via `message_metadata.server_notice` (`orbit_daily_limit`,
   `orbit_subagent_throughput_limit`) and `calpico-room-live-state.is_throttled`. Without quota
   preflight and explicit opt-in failover, callers hit opaque credit errors with no structured
   recovery path.
4. No local zero-PII ledger recorded consumed tokens, cache hit rates, context utilization, models,
   efforts, planes, latency percentiles, or server-side usage breakdowns.

## Premise

⭐ **Measured live on 2026-12-13 across both signed-in profiles (`default` and a second isolated
profile):**

- `GET /wham/models?client_version=0.177.3` returns real `context_window` (`500000` on
  `gpt-6.2-sol`/`gpt-6.1-terra`/`gpt-6.1-sol`, `272000` on `gpt-6.3-astra` and siblings) and
  `max_context_window: 872000`. Passing `config.model_context_window: 872000` on `Prewarm` was
  honored server-side (`threadTokenUsageUpdated.modelContextWindow: 828400`, exact 95% ceiling).
- While one profile's Plane 2 ASB credits were 100% depleted (`USAGE_LIMIT_EXCEEDED`), a Plane 1
  Dot room turn on that same profile succeeded live in 17.88 s while `/wham/usage` stayed at 100%,
  confirming separate quota pools.
- Working server analytics endpoints confirmed HTTP 200 on both profiles:
  `/wham/usage/plan_limit_history`, `/wham/usage/daily-token-usage-breakdown`,
  `/wham/usage/daily-workspace-user-token-usage-breakdown`, `/wham/rate-limit-reset-credits`,
  `POST /wham/usage/thread_usage/query_v2`, and `/accounts/check/v5`.
- Concurrent `Prewarm` + `Attach` proved 8/8 parallel threads, and two-turn parallel canary tests
  showed 99.3% prompt cache hits on turn 2 with 0% cross-project leakage when `(threadId, turnId)`
  filtering is enforced.

## Approach

Extend `scripts/dot_bridge/` across two new modules (`sessions.py`, `analytics.py`) and updates to
`asb.py`, `backend.py`, `ws.py`, `messages.py`, `delegate.py`, `errors.py`, `mcp_stdio.py`,
`http_server.py`, `acp.py`, `cli.py`, and `README.md`:

- **Hardened Plane 2 ASB (`asb.py`):** strict `(threadId, turnId)` filtering, pre-turn replay
  `turnId` draining, early abort on initial `Attach` failure/timeout, mid-stream EOF recovery via
  `ListItems`/`ListTurns` with prefix deduplication (`TURN_STATUS_COMPLETED`, `FAILED`,
  `INTERRUPTED`), `effort` and `model_context_window` forwarding, `ephemeral=False` persistence
  for project sessions, and `UsageLimitExceededError` classification.
- **Persistent Multi-Project Session Registry (`sessions.py`):** atomic locked per-profile
  `<codex_home>/.dot_bridge/sessions.json` with validated slugs (`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`),
  per-project locks, multi-turn `Resume` + stale-thread auto-recreate, `fanout()` bounded to
  `MAX_FANOUT_TASKS = 32` and clamped timeouts (`1.0..600.0`), `reset` / `archive` (`ArchiveThread`),
  TTL `gc()`, and fail-closed opt-in failover (`fallback_plane="none"`, `allow_cross_profile=False`
  by default; one-shot cross-profile failover runs ephemeral and archives afterward).
- **Admission Control (`delegate.py`):** configurable active delegation slots with bounded FIFO
  wait queue (`status="queued"` visible prior to slot acquisition), wakeup on `cancel()`, and
  guaranteed slot release plus `InterruptTurn`/`ArchiveThread` cleanup.
- **Zero-PII Analytics & Quota Discovery (`analytics.py`, `backend.py`, `ws.py`):** append-only
  `0o600` (`0o700` dir) `fsync`-flushed `<codex_home>/.dot_bridge/analytics.jsonl` storing zero
  prompt/reply text, emails, or tokens; bounded streaming tail reads (`16 MiB` / `50,000` records);
  merged `ListModels` + `/wham/models` catalog; unified `quota` preflight and `usage` breakdown
  endpoints; Celsius WS double-nested `payload.payload` unwrapping with recursion cap (`_depth <= 2`)
  capturing `is_throttled` and `server_notice`.
- **Full Surface Parity:** 33 MCP tools (25 Phase 2 + 8 Phase 3, with `dot_project_reset` and
  `dot_project_archive` gated under `DESTRUCTIVE_GATED_TOOLS`), HTTP `/v1/projects*`, `/v1/quota`,
  and `/v1/analytics` (stripping `ledger_path`), ACP streaming callbacks, and CLI subcommands
  (`project`, `quota`, `analytics`, extended `usage` and `models`).

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches `scripts/dot_bridge/`.
`~/bin/dot_bridge*` is refreshed via `dot_bridge.ps1 install`.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q -p no:cacheprovider
```

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check --no-cache src tests
```

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0 on all three commands: 51/51 offline pytest cases passed, ruff clean, and all 24/24 repo
gate checks `ok`.

---

## Closing

**Closed 2026-12-13T12:52:11Z.** Phase 3 passed independent Security Review (all 10 findings
closed), Deep Code Review (all 12 findings closed), 51/51 offline pytest + ruff/shellcheck/PSSA/STE,
5/5 live end-to-end verification across both signed-in profiles, and the full 24/24 repo gate:

```text
...................................................                      [100%]
All checks passed!
```

⭐ **Live verification highlights across both signed-in profiles:** `models --json` returned 9 live
models merged with `500000`/`272000` context windows, `max_context_window: 872000`, `supported_efforts`,
and `service_tiers`; `quota --json` and `usage --history --breakdown --credits --json` returned all
4 server sections with zero errors; concurrent 2-project `fanout` + turn-2 `Resume` proved
`model_context_window: 828400` (exact 95% of `872000`), `dropped_cross_thread_events: 2` caught
live, 99.3% turn-2 prompt cache hit rate, 100% canary recall with 0% cross-project leakage, clean
`ArchiveThread` cleanup, zero-PII disk audit on `.dot_bridge/{analytics.jsonl,sessions.json}`,
33 MCP tools, and HTTP `/v1/models`, `/v1/quota`, `/v1/analytics` (`ledger_path` stripped), and
`/v1/projects` all returning HTTP 200.

---

## TOOL-48. `dot_bridge` and `cg_profile` need Plane 3 local executor recording/guardrails, dynamic max-context/effort defaults, HTTP/2 hardening, and plan-expiry/collision diagnostics

**Source** the operator, on 2026-12-13: unify the `dot-bridge/evo13` work with Plane 3 local
`codex exec-server` WebSocket recording and guardrails, dynamic highest-available context window
and `effort="medium"` defaults, HTTP/2 + dynamic version/timezone detection, account-safety and
OAuth/HTTP hardening, and `cg_profile` subscription-expiry and account-collision diagnostics.
Authored and built in the same session on that instruction (ruling 36).
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

1. Local commands and filesystem operations executed by cloud Dots through `codex exec-server`
   had no passive loopback audit recorder or read-only/deny-regex guardrail layer, and callers
   lacked MCP tools to inspect active executor commands or stop runaway local processes safely.
2. `dot_bridge` used hardcoded HTTP/1.1 transport, static CLI/Desktop version strings, missing
   Windows IANA timezones, and manual `--context-window 872000` opt-in rather than resolving each
   model's highest offered context window and `effort="medium"` dynamically.
3. OAuth refresh, HTTP gateway error envelopes, SSE keep-alive/disconnect cancellation, and
   secret redaction left gaps surfaced during cross-repo hardening review.
4. `cg_profile show` and `doctor` did not decode `chatgpt_subscription_active_until` or warn on
   `<= 7d` plan expiry or duplicate `chatgpt_account_id` bindings across isolated profiles.

## Premise

⭐ **Measured on 2026-12-13 / 2026-12-14 on Windows 11 with `OpenAI.Codex` `26.1209.5187.0`:**

- `codex exec-server forward` and `codex exec-server --listen` speak local loopback JSON-RPC
  over WebSocket (`process/*`, `fs/*`, `environment/*`, `capabilities/*`), enabling a zero-wire-impact
  loopback recorder/guardrail proxy behind stock `codex.exe`.
- Dynamic host detection resolved Desktop `26.1209.5187.0`, IANA timezone `Asia/Kathmandu`, and
  `http2_available: true` with `h2==4.4.1`; live `ModelCapabilityResolver` resolved default
  `effort: medium` and `872000` context window (server 95% ceiling `828400`), while preserving
  `--context-window default` opt-out cleanly.
- `auth.json` `id_token` + `access_token` claim merging exposed `chatgpt_subscription_active_until`
  (`plan_active_until`) and `chatgpt_account_id` cleanly across both `cg_profile` and `dot_bridge`.

## Approach

1. **`scripts/dot_bridge/` Plane 3, dynamic defaults, and hardening:**
   - Squash-merge `dot-bridge/evo13` (`supervise*`, `workspace*`, `result_recovery`, `team_report`,
     `wait_any`, `runtime_env`) and adopt `dot_delegate_wait_any`, keeping `dot_supervise` gated
     on stdio `DOT_BRIDGE_WORKSPACE_ROOT` and Podman execution gated on `DOT_BRIDGE_PODMAN=1`.
   - Add `exec_recorder.py`, `exec_proxy.py`, `exec_wrapper.py`, `exec_store.py`, CLI `dot_bridge
     exec {wrap,proxy,watch,agents,activity,output,kill}` (`exec-recorder` alias), `dot_executor`
     launcher shims in `install_mcp.py`, and 4 MCP tools (`dot_exec_agents`, `dot_exec_activity`,
     `dot_exec_command_output`, `dot_exec_kill` gated in `DESTRUCTIVE_GATED_TOOLS`; 38 core MCP
     tools total). Enforce loopback binding, CSWSH `Origin` 403 rejection, batch and binary frame
     policy filtering, explicit read-only `fs/*` allowlist (`--read-only-fs`), `--deny-cmd-regex`,
     Windows `.cmd`/`.bat` shim refusal, safe POSIX `killpg`, and per-profile log isolation.
   - Add `ModelCapabilityResolver` defaulting to each model's highest `max_context_window` (with
     `--context-window default` / `DOT_BRIDGE_CONTEXT_WINDOW=default` opt-out) and `effort="medium"`.
   - Enable HTTP/2 (`h2`), dynamic CLI/Desktop version and IANA timezone detection, 300 s proactive
     refresh skew, terminal-vs-transient OAuth classification, duration-based quota windows,
     expanded secret/PEM redaction, uniform OpenAI error envelopes + `X-Request-Id` +
     `X-Should-Retry: false`, and SSE `: keep-alive` with disconnect cancellation.
2. **`scripts/cg_profile/` subscription expiry and account collision diagnostics:**
   - Extend `Get-DetectedAccount`, `Invoke-Show`, and `Invoke-Doctor` in `cg_profile.ps1` to
     report `plan_active_until`, warn on expired or `<= 7d` plans, preserve email-mismatch
     warnings, and detect shared-workspace vs same-user `chatgpt_account_id` collisions without
     echoing raw UUIDs or tokens; add offline test coverage (73 cases total).

## Consumers

None. No row of [`../docs/consumers.md`](../docs/consumers.md) fetches `scripts/dot_bridge/` or
`scripts/cg_profile/`. Both install locally into `~/bin` via their `install` commands.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q -p no:cacheprovider
```

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check --no-cache src tests
```

```bash
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
```

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0 on all four commands: 417 passed on `dot_bridge`, ruff clean, 73-case `cg_profile` suite
green (68 offline passed, 5 `-Live`-only skipped), and 24/24 repo gate `ok`.

---

## Closing

**Closed 2026-12-13T20:59:53Z.** Independent Security Review (7/7 findings closed), Deep Code
Review (12/12 findings closed), and Live Verification all signed off cleanly. Live measurements
confirmed dynamic Desktop `26.1209.5187.0`, timezone `Asia/Kathmandu`, `http2_available: true`,
default `effort: medium` + `872000 -> 828400`, `plan_active_until` parity across `cg_profile` and
`dot_bridge`, and `dot_bridge exec wrap --print-wiring` exit 0:

```text
417 passed, 14 skipped
All checks passed!
cases=73 passed=68 failed=0 skipped=5
VERDICT: the tree agrees with itself.
```

---

## TOOL-49. `dot_bridge` has no mutation plants in `tools/repo/mutations.json` and no scrubbed SHA-256 contract fixtures (`dot_bridge doctor --contract`)

**Source** Deferred from Phase 4 cross-repo hardening recon on 2026-12-13: `tools/repo/mutations.json`
covers Go modules and `cg_profile` has `-Mutate`, while `scripts/dot_bridge/` relies solely on
pytest assertions without guard-mutation proof or pinned wire-contract fixtures.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

1. Removing a security boundary in `scripts/dot_bridge/` (such as constant-time bearer comparison,
   `Host` allowlist, `Origin`/`Transfer-Encoding` rejection, 1 MiB body cap, destructive-tool
   gating, profile-isolation refusal, or redaction) is not mechanically verified by the repo
   mutation harness (`tools/repo/internal/mutate/mutate.go`).
2. Undocumented Plane 1 (`/tbo`, `/messaging`, `/celsius/ws/user`) and Plane 2 ASB endpoints can
   drift silently without scrubbed, SHA-256-pinned fixtures exercised by an offline contract mode.

## Premise

The initial review found no offline verifier. In 0.1.5, `doctor --contract` checks live response shapes.
The mutation table still has no bridge rows. The live canary cannot prove offline replay or guard coverage.

## Approach

1. Extend `tools/repo/internal/mutate/` (or add a dedicated `dot_bridge` mutation runner wired into
   `mutations.json`) to plant single-line guard removals across `http_server.py`, `mcp_stdio.py`,
   `exec_proxy.py`, `profiles.py`, `errors.py`, and `workspace_path.py`, asserting each guard turns
   its target pytest case red (theatre = 0, broken = 0).
2. Add scrubbed, zero-PII, SHA-256-pinned Plane 1/Plane 2 wire fixtures under
   `scripts/dot_bridge/tests/fixtures/` with a manifest verifier and `dot_bridge doctor --contract`
   replaying all fixtures through `messages.py`, `ws.py`, `asb.py`, and `analytics.py`.

⛔ Never capture or commit live refresh tokens, bearer tokens, emails, account UUIDs, or private
chat payloads into fixtures.

## Consumers

None. Internal test and verification surface for `scripts/dot_bridge/`.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync dot_bridge doctor --contract --json
```

This command checks the live canary only. Keep the entry open until offline replay verifies every fixture digest.
Require the mutation runner to detect every planted guard removal with `theatre=0 broken=0`.

### Verification, 2026-12-28

READ on the 0.2.0 release, `74439f05`. Both gaps stand.

- `tools/repo/mutations.json` has no row that names `dot_bridge`.
- `dot_bridge contract` and `doctor --contract` call the live service. No offline replay and no
  digest manifest exist. The files under `tests/fixtures/naming/` prove released names, not the wire shapes.

---

## TOOL-50. `dot_bridge` lacks persistent cross-profile rest-window broker state, retry-budget damping, and `/v1/messages` plus `/healthz?deep=1` parity on `serve`

**Source** The cross-repository review on 2026-12-13 found gaps in cross-profile failover, fanout and gateway support.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

1. Large `project fanout` runs lack a retry-budget damper (e.g. `RETRY_BUDGET_RATIO=0.2` with first
   retry free) to prevent retry amplification during upstream outages.
2. The gateway still lacks an authenticated deep health probe.

## Premise

The initial review found no Messages endpoints. `TOOL-73` and `TOOL-79` cover Messages and token counting.
In 0.1.5, `/healthz` reports liveness. `/readyz` checks local state without a network probe.
Pool cooldowns and per-operation retries do not provide persistent broker rest windows or a shared fanout retry budget.

## Approach

1. Add a sliding-window retry-budget damper in `backend.py`/`asb.py` and propagate `Retry-After`
   consistently on all `429`/`503` responses in `http_server.py`.
2. Add authenticated `GET /healthz?deep=1`. Keep the existing request checks.

⛔ Keep `allow_cross_profile=False` and `fallback_plane="none"` strictly fail-closed by default;
never expose unauthenticated details on `/healthz`.

## Consumers

None. Opt-in local gateway and broker features inside `scripts/dot_bridge/`.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q -p no:cacheprovider
```

Exit 0 with new offline regression tests covering retry-budget damping and authenticated
`GET /healthz?deep=1` (with unauthenticated `?deep=1` returning 401).

---

### Verification, 2026-12-16

The Messages checks pass. The other three proof cases still lack tests.

Keep the cross-profile rest windows, fanout budget and authenticated deep health check open.

### Verification, 2026-12-28

READ on the 0.2.0 release, `74439f05`. Persistent rest windows exist for gateway pools, the path that
moves a request between profiles. `affinity.py` keeps each account's `until` and `quarantined` state in
the pool's SQLite store, and `pool.py` skips a resting member. `--allow-cross-profile` only permits
access and moves nothing. That part left the entry.

```text
pytest tests/test_w3_f.py -k "limit or quarantine or ambiguous_restart or probe"
8 passed, 34 deselected
```

Left: no retry budget shared across a fanout (`test_round10.py::test_retry_budget` covers one request),
and no `healthz?deep=1`. `POST /v1/messages` is served, see `TOOL-73`.

## TOOL-51. `tools/check/internal/checks/secrets.go` lacks expanded credential-shape sync and a dated pin-expiry check

**Source** Deferred from Phase 4 cross-repo hardening recon on 2026-12-13: `dot_bridge/errors.py`
gained expanded credential redaction shapes (including `sk-proj-` / `sk-` length-floored tokens,
GitHub `gh[pousr]_`/`github_pat_`, and PEM private keys), while the repository-wide Go gate check
(`tools/check/internal/checks/secrets.go`) has not been synced with those shapes or given a dated
pin-expiry warning check.
**Category** tooling, **Priority** P3, **Effort** S, **Status** open

---

## Problem

1. Repo-wide `check secrets` and `dot_bridge` runtime redaction maintain separate credential regex
   tables, risking drift where a credential shape redacted at runtime could slip past the static
   pre-commit gate.
2. Static protocol version fallbacks and pinned client constants across `scripts/` have no
   automated dated-expiry check warning 14 days before a pin goes stale.

## Premise

The initial review found different credential checks. In 0.1.5, the Go gate already checks private key blocks and classic GitHub tokens.
It still lacks matching coverage for fine-grained GitHub tokens and project keys.
No dated pin warning covers the requested expiry window. The gate alone cannot prove the missing cases.

## Approach

1. Audit `tools/check/internal/checks/secrets.go` against `scripts/dot_bridge/src/dot_bridge/errors.py`
   and sync any missing high-signal credential shapes (using safe length floors so normal prose and
   test placeholders never false-positive), backed by unit tests and `tools/repo/mutations.json`
   rows.
2. Add an optional dated pin-expiry check (or metadata comment convention) warning 14 days before
   pinned version fallbacks expire without failing offline builds unexpectedly.

⛔ Do not add brittle patterns that trigger false positives on existing tracked docs or lockfiles.

## Consumers

None. Internal repository gate checks in `tools/check/`.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0 with `go`, `secrets`, and `mutations` all `ok`, plus new `secrets_test.go` cases proving
every added credential shape fails the check when planted.

### Verification, 2026-12-28

READ on the 0.2.0 release, `74439f05`. `tools/check/internal/checks/secrets.go` matches private key blocks and
`gh[pousr]_` tokens. It has no `github_pat_`, `sk-proj-` or `sk-` shape, which `errors.py` redacts.
No pin-expiry check exists.

---

## TOOL-52. `dot_bridge` cannot serve the full Codex model catalog as a native ChatGPT/Codex desktop provider over Dots-only quota

**Source** the operator, on 2026-12-14: enable `dot_bridge` to serve its full model listing natively inside the ChatGPT/Codex desktop app (with model and effort selection across parent and subagent turns using Dots-only quota on an account whose primary Codex quota is exhausted), live-verified with monitored gateway logs, and file the full tool-bridging/managed-lifecycle feature as an open follow-up (`TOOL-53`). Authored and built in the same session on that instruction (ruling 36).
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

1. `dot_bridge serve` exposed only OpenAI-formatted `GET /v1/models`, not the Codex-native `ModelsResponse` catalog (`{"models": [...]}` with `supported_reasoning_levels`, `context_window`, `max_context_window`, `service_tiers`, and `multi_agent_version`) that `OpenAI.Codex` (`codex.exe` 0.177.4) requests via `model_catalog_url`.
2. `detect_codex_cli_version()` checked `PATH` before `find_codex_binary()`, resolving an older CLI (`0.177.0`) instead of the installed MSIX desktop binary (`0.177.4`), which caused `/wham/models` to omit `gpt-6.3-astra`.
3. Passing `--default-plane room` to `dot_bridge serve` still routed requests carrying an explicit `model` slug to Plane 2 ASB, failing immediately with HTTP 429 on accounts whose Codex credits are depleted even though Plane 1 Dots quota remains available.
4. `POST /v1/responses` capped request bodies at 1 MiB, did not decode `gzip`/`deflate`, dumped Codex's 40+ KiB `developer`/XML boilerplate verbatim into the Dot room, omitted normalized `input_tokens_details`/`output_tokens_details`, and emitted no structured zero-PII request/turn access logs.

## Premise

⭐ **Measured live on 2026-12-14 against `OpenAI.Codex` `26.1209.5187.0` (`codex.exe` `0.177.4`) on an isolated profile with 100% depleted weekly Codex credits:**

- `codex.exe` natively supports `[model_providers.<id>]` with `base_url`, `model_catalog_url`, `wire_api = "responses"`, `env_key`, `requires_openai_auth = false`, and `supports_websockets = false`, fetching `GET <model_catalog_url>?client_version=0.177.4` and sending native turns with `x-codex-turn-metadata` (`thread_id`, `turn_id`, `agent_name`, `model`, `reasoning_effort`) to `POST <base_url>/responses`.
- Plane 2 ASB (`codex-cloud-backend.chatgpt.com/grpc`) returned `Your workspace is out of credits` across all tested models (`gpt-6.2-sol`, `gpt-6.3-astra`), `threadSource` values (`aeon_child`, `aeon`, `orbit`), and `X-OpenAI-Product-Sku` headers, while Plane 1 Dots (`/messaging/rooms/{room_id}/messages`) remained available on its separate quota pool.
- `GET /wham/models?client_version=0.177.4` returned all 13 models (9 visible + 4 hidden) with full reasoning efforts (`low`..`ultra`, `persistent`) and `872000` max context windows even while Codex credits were depleted.

## Approach

1. **`runtime_env.py`**: check `find_codex_binary()` before `shutil.which("codex")` in `detect_codex_cli_version()` so MSIX `codex.exe` (`0.177.4`) takes precedence.
2. **`http_server.py` & `cli.py`**:
   - Add authenticated `GET /v1/codex/models` forwarding valid `?client_version=...` to `/wham/models` (with local `$CODEX_HOME/models_cache.json` fallback and opt-in `?include_hidden=true` / `--expose-hidden-models`).
   - Add `--dots-only` (`--force-plane room`), `--force-plane`, `--fallback-plane`, `--max-body-mb` (1..32 MiB with bounded `gzip`/`deflate` decompression), `--log-requests`, and `--log-file` (zero-PII JSONL telemetry).
   - Strip Codex `developer`/XML boilerplate when routing `/v1/responses` to Plane 1 Dots, tag subagent turns from `x-codex-turn-metadata`, echo selected `model`, and normalize Responses API `usage`.
3. **`install_mcp.py` & `cli.py`**: add `dot_bridge install-provider` (comment-preserving TOML splice with backup, `tomllib` verification, `env_key = "DOT_BRIDGE_HTTP_TOKEN"` default, redacted token return, `--set-default`, and `--uninstall`) plus `model_provider_config` status in `doctor`.
4. **Offline & live verification**: add `scripts/dot_bridge/tests/test_codex_native_provider.py`, run `pytest` + `ruff`, wire and restart the isolated profile via `cg_profile`, and verify live `codex.exe app-server` and ChatGPT/Codex desktop startup logs.

## Consumers

None. Opt-in local provider and gateway surface inside `scripts/dot_bridge/`.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q -p no:cacheprovider
```

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check --no-cache src tests
```

Exit 0 with 424 pytest passed, ruff clean, and live `codex.exe app-server` + Desktop startup verified against `GET /v1/codex/models` (`status=200`, `models_count=13`) and `POST /v1/responses` (`plane="room"`, `status=200`, `DOT_NATIVE_LIVE_OK`).

---

## Closing

**Closed 2026-12-14T02:07:44Z.** Implemented the quickest-path native Codex model provider and Dots-only gateway, verified 424 offline tests + ruff clean, and live-verified against `OpenAI.Codex` `26.1209.5187.0` (`codex.exe` `0.177.4`) on an isolated `cg_profile` account with 100% depleted weekly Codex credits. Both `codex app-server` (full 13-model catalog + `gpt-6.3-astra` `effort="high"` turn completing in 10.5 s with `DOT_NATIVE_LIVE_OK`) and restarted Desktop app startup (`GET /v1/codex/models` HTTP 200, 13 models in 273 ms) succeeded over Dots quota with zero-PII JSONL access logs. Full tool-call bridging and managed lifecycle remain tracked under `TOOL-53`.

⚠ **Amended 2026-12-14.** The "over Dots quota" evidence above is the room route, which sends no model or effort. The worker route that does is `TOOL-57`.

```text
424 passed, 14 skipped
All checks passed!
{"method": "GET", "path": "/v1/codex/models", "status": 200, "models_count": 13}
{"method": "POST", "path": "/v1/responses", "status": 200, "plane": "room", "model": "gpt-6.3-astra", "effort": "high"}
```

---

## TOOL-53. Native Codex provider over Dots-only quota lacks Responses API tool-call bridging, per-thread context isolation, and managed `cg_profile` gateway lifecycle

**Source** the operator, on 2026-12-14: after enabling the quickest-path native `dot_bridge` model provider in `TOOL-52`, track the full proper native Codex/Dots integration for future sessions.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Live ChatGPT/Codex desktop testing of `TOOL-52` exposed seven concrete gaps between the quick-path bridge and full native Codex parity:

1. **Desktop UI model picker shows `"Custom"` with an empty `"Select model"` list:** Although standalone `codex.exe app-server` loads all 13 models cleanly, the Desktop-spawned `codex.exe` logged `Unknown model gpt-6.3-astra` with no `codex_models_manager::cache` lines after `GET /v1/codex/models` returned 13 models. Setting `requires_openai_auth = false` also put Desktop into `electron-owner-atoms:signed-out`, and `model_catalog_url` carried `?include_hidden=true` before Codex appended `?client_version=...`.
2. **Reasoning effort slider exposes only four levels:** Even once models resolve, `webview.asar` (`Q3tq` and `Xvtr`) defaults `enabled-reasoning-efforts` to `low`, `medium`, `high`, and `xhigh` and gates `ultra` behind Statsig flag `1186680773`, hiding `max`, `ultra`, and `persistent`.
3. **Default context window shows `258k` instead of `828k`:** `GET /v1/codex/models` forwards upstream `context_window: 272000` (`258,400` at 95%) instead of promoting `context_window` to `max_context_window` (`872,000` -> `828k` at 95%) by default.
4. **Chatty Plane 1 Dot persona and missing tool-call middleware:** Plane 1 room replies speak as the default personal Dot, omit local tool-calling (`exec_command`, `apply_patch`, `spawn_agent`, `node_repl`, MCP tools), and stall on background `gpt-6-luna` helper turns that collide on the single room lock.
5. **Per-thread and parent/subagent room isolation:** Concurrent parent (`/root`) and subagent turns serialize through one shared Dot room lock rather than isolated per-`thread_id` state or separate Dot threads/rooms.
6. **Managed gateway lifecycle in `cg_profile`:** Operators still start `dot_bridge serve` manually alongside `cg_profile launch`; `cg_profile` does not auto-provision tokens/ports, verify gateway health in `doctor`, or stop the gateway on `stop`.
7. **Server-side Dot model/effort selection and dual-plane behavior:** Plane 1 `list_dots()` reports `model_picker_enabled: false` and `POST /messaging/rooms/{room_id}/messages` accepts no `model` or `effort` field, whereas Plane 2 ASB (`aeon_child`) honors native models, full efforts, `872K` context, and `dynamicTools` when Codex credits are available (and fails with out-of-credits when depleted).

## Premise

⭐ **Measured on 2026-12-14** across `OpenAI.Codex` `26.1209.5187.0` (`codex.exe` `0.177.4`, `webview.asar`, `logs_2.sqlite`, `.codex-global-state.sqlite`, and `rollout-*.jsonl`) and `scripts/dot_bridge/src/dot_bridge/http_server.py`:

- Desktop-spawned `codex.exe` fetched `GET /v1/codex/models` (HTTP 200, 13 models) yet logged `Unknown model gpt-6.3-astra` and recorded `model_context_window: 258400`, while `webview.asar` fell back to `composer.mode.local.model.custom` (`"Custom"`).
- With `requires_openai_auth = false`, `account/read` and `getAuthStatus` returned `null`, placing Desktop global state under `electron-owner-atoms:signed-out`.
- `webview.asar` modules `OeLR`, `j44z`, `Xvtr`, `Q3tq`, `iepk`, and `hI9J` govern custom provider catalogs (`model_catalog_url` and local `model_catalog_json`), `enabled-reasoning-efforts`, and Statsig gating for `ultra`.
- `codex.exe` sends `tools[]`, `x-codex-turn-metadata` (`thread_id`, `turn_id`, `root_turn_id`, `agent_name`, `model`, `reasoning_effort`), and `function_call_output` / `custom_tool_call_output` items to `POST /v1/responses`.

## Approach

1. **Diagnose and fix Desktop model picker, effort slider, and signed-in state:**
   - Remove `?include_hidden=true` from `model_catalog_url` (or normalize double-`?` query strings) and evaluate local `model_catalog_json` alongside `model_catalog_url` so Desktop never hits `Unknown model`.
   - Verify how `[model_providers.dot_bridge]` vs overriding `[model_providers.openai]` and `requires_openai_auth` interacts with `webview.asar` (`Q3tq`, `Xvtr`, `OeLR`, `j44z`) and `.codex-global-state.sqlite` so all models and effort levels (`low`..`ultra`/`persistent`) appear natively.
2. **Promote default `context_window` to `max_context_window`:** In `GET /v1/codex/models`, set `context_window = max_context_window` (`872000`, `828k` effective) by default when larger, with an opt-out flag if needed.
3. **Full middleware layer for `dot_bridge serve` (`http_server.py` + helper module):**
   - Probe remaining Dots endpoints (`backend.py`: custom/personal Dots, `start_dot_thread`, Dot instructions) to verify every capability available on Dot quota.
   - Add local fast-path handling for Codex internal helper turns (such as `gpt-6-luna` titles) so they never block the room lock.
   - Add persona-stripping prompt framing, incremental per-`thread_id` / `agent_name` state isolation, and a Responses API tool-call bridge (`tools[]` <-> strict JSON protocol modeled on `workspace_turn.py` emitting `function_call` / `custom_tool_call` SSE events and round-tripping `function_call_output`).
   - Keep Plane 2 ASB (`subagent` / `aeon_child`) cleanly supported when Codex credits exist, and keep Plane 1 (`--dots-only`) honest and transparent about server-side model behavior.
4. **Managed `cg_profile` gateway lifecycle (`scripts/cg_profile/cg_profile.ps1`):** Add opt-in per-profile gateway settings (port, mode, token file under `$CODEX_HOME/.dot_bridge/`, `DOT_BRIDGE_HTTP_TOKEN` injection) so `launch`, `status`, `doctor`, and `stop` manage the profile's loopback gateway cleanly.
5. **Live verification target:** Run the next session from a quota-restored secondary profile while targeting the `default` profile for full diagnosis, implementation, and live Desktop verification.

⛔ Never bypass server-side billing or credit controls, never log prompts/tool outputs/tokens in gateway logs, and keep Plane 2 failover (`--fallback-plane`) and cross-profile routing fail-closed by default.

## Consumers

None. Local desktop profile and bridge tooling in `scripts/dot_bridge/` and `scripts/cg_profile/`.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q -p no:cacheprovider
```

```bash
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
```

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Exit 0 with offline tests covering promoted `872k` context catalogs, Desktop model/effort exposure, Responses API `function_call` / `custom_tool_call` round-trips, helper-turn isolation, per-`thread_id` state, and `cg_profile` managed gateway start/status/stop, plus live Desktop verification on the `default` profile showing full model picker, all effort levels, `828k` context ring, zero `Unknown model` warnings, and real tool-calling turns.

### QA integration

B26 and B27 belong here. Verify a tool round trip, a developer instruction and a fact from turn one at turn seven. Reject unsupported requests explicitly. TOOL-54 covers state integrity. TOOL-55 covers worker recovery. TOOL-56 covers host setup.

### Working tree evidence

The earlier experiment separated two routes. Its ASB Prewarm requested 872000 tokens and measured 828400 effective tokens.
The room test measured a working reply with exhausted Codex quota. It never established an exact model override for room messages.

Live default-profile checks returned 13 catalog entries. The Astra row offered seven effort values and an 872000-token window.
A direct function request returned a call, consumed the output and retained a random value across seven inputs.
A real Codex client used developer `additional_tools`, including namespaced custom tools. It read a random fixture through local MCP and returned the correct value.
The sandbox rejected a separate shell test. The bridge returned the failure to the model.
A missed push delayed a short reply for 117 seconds. WebSocket waiting now rechecks the room after a five-second window.
The profile gateway started, reported healthy and stopped with a temporary provider configuration.

### Desktop retest on 2026-12-14

The initial Windows activation ignored the gateway environment. The Desktop composer reported a missing provider variable.
The launch selector now treats a managed gateway as a custom environment before it chooses the activation method.
The original rule failed the new test. The corrected launch preserved the package identity and passed the real Desktop retry.

The Windows CLI inherited the packaged parent process registration. A separate executable did not have that identity.
The bridge clears the two registration variables for independent Codex children. A readable fixture and read-only sandbox passed with both Codex binaries.
The temporary private directory used in the first probe also prevented sandbox reads. No system permission changes were necessary.

The operator's Desktop screenshots showed Astra High, Ultra and Extra High. The successful test turn recorded Ultra and an effective client window of 828400.
Four Responses calls returned HTTP 200 through the room. The rollout contained successful spawn, wait and close calls. No unknown-model warning appeared.
The ordinary SVG request selected Extra High and went directly to the room. Its animation follow-up used a client execution tool.
Neither request launched an explicit helper. The bridge sends no model, effort or window field in the ordinary room message.

**Open priority**. Make the picker truthful in room mode. Route an explicitly selected worker through a supported control or show that the Dot controls model selection.
Require a server-confirmed worker identity and actual settings before claiming model parity. Keep shared room retention visible.
The observed Luna helper request still hit a 40-second cancellation. Verify helper classification, signed-in behavior, all effort levels and context isolation.
The provider was temporary. The stock provider was restored, the gateway stopped and the MCP tools stayed installed.

### Proposed routing for new chats

The operator asked on 2026-12-14 whether the main Dot could coordinate one worker per Codex chat.
This proposal is unimplemented. The target is an ordinary coding conversation that needs no manual MCP instructions.
Apply it only to a deliberately selected worker mode. Keep direct room chat available as a distinct choice.

| Route to investigate | Decisive question |
| --- | --- |
| Direct worker | Can a supported client operation create, address, observe and close one Dot worker with explicit settings? |
| Coordinator then direct | Can the main Dot create the worker once and return a usable handle for later turns on the same quota? |
| Coordinator relay | Can the Dot reliably forward every user turn and tool result to one named worker without substituting its own answer? |
| Separate Dot conversation | Is there an actual context boundary between chats, beyond message grouping and client cache keys? |
| Local coding loop | If remote identity cannot be established, can Codex retain the transcript and tools while the Dot handles explicit bounded tasks? |

Inspect `http_server.py` for selection and routing, `responses.py` for history and tools, and `dots_workers.py` for coordinator reports.
Compare the same synthetic workload across supported routes. Observe direct room messages as a control.
A single-worker refusal and a successful four-assignment run are separate findings. Repeat the single-worker case before choosing a design.

| Proposed acceptance | Evidence to require |
| --- | --- |
| Selection | Trace UI, rollout, Responses request, outbound operation and service confirmation separately. Compare Ultra with Extra High. Reject unsupported settings explicitly. |
| Quota | Correlate the operation with service accounting where available. Record availability during Codex exhaustion separately from billing proof. |
| Chat identity | Allocate on first user work. Give forks separate bindings. Verify that titles, summaries, retries and reconnects create no extra workers. |
| Continuity | Route user turns and tool results to the same worker. Confirm service identity independently of reported names and shared room recall. |
| Model changes | Test per-turn effort updates and a model change. Show any replacement, context transfer or loss before proceeding. |
| Coding | Use a disposable fixture. Require a failing test, minimal patch, passing rerun, a follow-up edit and a correctly handled permission denial. |
| Failure | Reconnect after dispatch, after tool execution and before acknowledgement. Require one edit, no duplicate billing claim and no stale result. |
| Concurrency | Interleave two chats, then four. Measure title contention, queue time, repeated context and unrelated answer leakage. |

Prefer the simplest route that passes these checks. If direct access is unavailable, state which operation or evidence is missing.
A coordinator can provide useful continuity without proving remote identity. Label that distinction in the UI and records.
Keep account, quota and retention choices explicit. No automatic fallback or change to the stock provider is approved here.

---

## Closing

**Closed 2026-12-14T14:30:00Z.** `TOOL-57` built what this entry asked for, and what it could not prove is `TOOL-58`.

| Asked for | Where it stands |
| --- | --- |
| 872k catalog promotion and all seven efforts | built; the Astra window reads 828400 |
| Responses tool-call bridge, function and custom, with namespaces | built in `provider_bridge.py` and `responses.py`; a real client tool round trip passed |
| Per-conversation state | built as bindings by thread, cache key or history prefix, with a generation counter |
| Managed `cg_profile` gateway start, status, stop | built; the README of `cg_profile` has the keys and the lifecycle |
| Server-side model and effort | answered: the room route cannot carry them; a forked Dot worker can, and confirms them per turn |
| Routing for new chats | answered: the direct Dot worker route exists, so no coordinator relay is needed |
| Live Desktop picker, helper turns and sub-agents on the worker plane | not proven; `TOOL-58` |

```text
pytest: 991 passed, 15 skipped, 1 failed (see TOOL-57 and TOOL-58)
Pester: cases=80 passed=75 failed=0 skipped=5
```

⚠ The routing proposal above was written before the worker route was measured. Its coordinator rows are superseded by the measurements in `TOOL-57`.

## TOOL-54. Protect MCP observers, inputs and project state

**Source** the operator's bridge QA report, 2026-12-14.
**Category** tooling, **Priority** P1, **Effort** S, **Status** open

---

## Problem

Offline tests cover cancellation, invalid inputs and registry races. Two live clients still need to test observer cancellation.
Project fanout and generation counters also need live proof.

## Premise

The original dispatcher coerced strings to booleans. The registry locked only individual writes.
The current tests cover schema checks and competing managers. The 0.1.5 handoff changes do not prove observer isolation.

## Approach

Keep cancellation local to the observing request. Validate against the published schema. Hold one project lock from lookup through save or cleanup.

| QA tasks | Acceptance |
| --- | --- |
| B02 B13 B15 H16 N14 | Cancel each observer on two clients. Distinguish numeric and string IDs. Keep workers alive and return a cancellation result. Check local hints. |
| B08 B18 B19 B20 B29 B30 N06 N16 | Reject string booleans, ignored options, invalid model settings and malformed fanout rows before dispatch. Accept the standard window. Name each bad field. |
| B04 B05 B06 B07 B25 | Race two managers. Require one binding. Preserve invalid bytes and failed archive handles across reset, archive, removal and collection. Refuse unknown resets. Simulate telemetry failure after completion. |
| B09 B10 B11 N11 | Retain explicit standard context. Isolate temporary metadata. Separate generation counters from lifetime analytics and clear stale window fields. |
| B12 B17 B21 | Poll new fanout rows. Scope phase notifications to open requests. Count success, failure, cancellation and timeout separately. |
| B16 B22 B23 | Check destructive gates. Match supervisor prompts to available tools. Distinguish missing, duplicate, busy and invalid jobs. |

## Consumers

Local bridge clients only.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
```

Require exit zero, the cases above through real stdio, the repository gate and distinct caller, fault and record reviews.

### Working tree evidence

All 25 initial bridge regressions failed before the fixes. An additional home-isolation test showed that the installer fixture discovered the real default home.
The suite now redirects both home variables and checks the target list before writing.
The observer regressions exercise both waits with distinct string and integer request IDs.
Fault tests cover a damaged registry, telemetry failure, competing managers, four cleanup paths and unknown resets.
The live stdio dispatcher rejected string removal, unsupported wait and invalid effort. The project list remained empty.

### Verification, 2026-12-15

The concurrency cases cover cancellation by session, peer waits and bounded admission.
The independent client trial in `TOOL-58` confirms parallel assignments and follow-ups.
It does not exercise project fanout counters or cancellation from two observers.
Repeat those cases and check generation counters on a live `backend=dots` worker.

The live progress check in `TOOL-68` used one worker. The mixed batch in `TOOL-82` retained
the failed member after a wait. Neither trial covers two live observers or project generation counters.

### Verification, 2026-12-28

Through the 0.2.0 release no record shows two live clients cancelling their waits, or a live proof of
the project fanout and generation counters. The MCP tools are now `worker_*` and `bridge_capabilities`.

## TOOL-55. Recover background workers and deliver results across hosts

**Source** the operator's bridge QA report, 2026-12-14.
**Category** tooling, **Priority** P1, **Effort** L, **Status** open

---

## Problem

Restart recovery now has durable evidence. Two live hosts still need to prove ownership transfer and delivery under faults.

## Premise

The initial records lived in one process. In 0.1.5, `agents.py` checks saved submission evidence against the exact remote turn.
`delivery_ledger.py` records first delivery and redelivery across sessions. A pinned acknowledgement claims a completion once.
A lost claim reply cannot create another winner.

## Approach

Use a profile-local job store with atomic writes and exclusive locks. H10 uses option B. Hosts share reads. Only owners control live workers. Adopt abandoned workers explicitly. Keep project delegation ephemeral for this session.

| QA tasks | Acceptance |
| --- | --- |
| B03 B14 B32 B33 B36 F01 F03 N08 N18 | Recover an answer after disconnect by ID. Deduplicate retry keys. Distinguish expiry, missing jobs, timeouts and cleanup. Exercise CLI list, status, wait and cancellation. Bound retention. |
| B28 F02 F04 H08 H09 H10 | Spawn two named workers in under two seconds each. Reject duplicate names. Restart, adopt after owner loss, follow up with memory and close. Retain failed archives. |
| B24 B31 B35 F05 H04 H05 H06 N04 N05 N10 | Mix valid and unknown IDs. Preserve roster order. Deliver once per session. Cap waits at 30 seconds. Page 100000 characters exactly. Keep a 3091-character answer below 1.3 times its size. |
| F06 F07 N09 N15 N17 | Show previews, phases, UTC times, queue, usage and cancellation acknowledgement. Report changed paths, overlaps, diff and test gaps. |
| H11 H15 | Require explicit workspace roots and pinned profiles. Test ownership and analytics from two hosts without logging task text. |

## Consumers

Local bridge clients only.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
```

Require exit zero, the cases above through real stdio, the repository gate and distinct caller, fault and record reviews.

### Working tree evidence

The small stdio tool set provides named workers, indexed results, per-session delivery, owner locks and adoption.
Synthetic transports verified inbox isolation, recovery, queued follow-up, archive retries and 100000-character pagination.
A live named worker returned in 1.21 seconds.
Close succeeded and the roster returned to zero.
Two real stdio processes with a synthetic transport passed forced exit, ownership transfer and result recovery.
A separate CLI submission returned a durable ID. List, wait and status recovered the backend credit failure in new processes.

### Verification, 2026-12-15

`TOOL-61` covers concurrent waits and delivery after flush. Queue writes precede cancellation.
Peers see pending targets. A member interrupt leaves siblings running on supported backends.
Backends with shared cancellation reject that request before enqueue.
The four-worker trial in `TOOL-58` confirmed separate follow-ups.

Adoption reports dropped follow-ups. The 0.1.4 owner-loss trial scored 6/10.
Repeat the early exit, active crash, lost reply and mixed batch cases on 0.1.5 under `TOOL-87`.
Race two claims for one completion. Verify one winner and no duplicate action.
Test recovery before the first receipt and after owner death on two live hosts.
Check remote member control, changed paths, overlaps, diffs and test gaps.
Verify the budget check before a supervisor round. An expired thread cannot guarantee memory.

One Windows run of `test_t03_upload_retires_without_close` still saw the slot holder after four seconds.
The same group passed on rerun without edits. Investigate the intermittent release before relying on a fixed timeout.

`TOOL-67` verifies crash recovery for a matching session. `TOOL-82` checks unread results and final close.
The three full runs in `TOOL-79` passed. They do not explain the earlier timing failure.
The live two-host checks remain open. One orphan release in `TOOL-91` cannot establish reliable handoff.

Deferred D9 work includes a combined recovery view, durable managed jobs with rolling checkpoints and restart recovery,
payload checks before upload, and incremental or chunked project transfers. Keep these separate from the shipped recovery changes.

### Verification, 2026-12-28

Through the 0.2.0 release no live trial on two hosts of ownership transfer, competing claims or early
owner death is recorded. The tools are now `worker_wait`, `worker_result` and `worker_adopt`.

## TOOL-56. Install and verify the bridge for Codex and both Claude tabs

**Source** the operator's bridge QA report, 2026-12-14.
**Category** tooling, **Priority** P1, **Effort** L, **Status** open

---

## Problem

A configured server can fail to start. Code and Chat need independent setup checks.

## Premise

The original Windows setup used an invalid Unix launcher. Doctor then checked only for a table.
Use `doctor --probe-mcp` for the handshake and tool list. The default now advertises eight tools.
In 0.1.5, `install-mcp` checks the executable during local scope preview. Verify issue 63 on Windows.

## Approach

Use H03 option B. Keep `dot_bridge` and expose `worker_*` and `bridge_capabilities` in the small tool set. Verify host facts before assuming limits. The separate ChatGPT app stays excluded under H18.

| QA tasks | Acceptance |
| --- | --- |
| B01 H01 H02 H12 H17 H17a F08 | Exercise dry run, backups, merges and removal on copies. Probe command, home, skill, initialize and tools/list per host. Test Codex directly. Collect Claude results through the other session. |
| B34 F09 F10 H03 H07 H13 H14 N02 N03 N13 N20 N21 | Check seven to nine tools under 8 KiB, accurate hints, portable instructions, costs and permission guidance. Drive two workers from the skill alone. |
| N01 N07 N12 N19 | Verify JSON errors, CLI workspace rules, explicit home labels and checkpoint cleanup instructions. |
| V1 V2 V3 V4 V5 V6 V7 V8 | Verify Code command, timeout, output, progress, subscriptions, names, permissions, skills and configuration scopes. |
| V9 V10 V18 V19 | Verify Codex timeouts, progress, startup failures and UI presentation. |
| V11 V12 V13 V14 V15 V16 V17 | Verify Chat path, command, limits, notifications, permissions and configuration sharing. Run the ownership and restart cases across all three hosts. |

## Consumers

Local bridge clients only.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
```

Require exit zero, the cases above through real stdio, the repository gate and distinct caller, fault and record reviews.

### Working tree evidence

The installed default MCP command failed the new doctor probe before repair.
After backup and restart, the earlier trial listed 50 full tools and seven default tools in 5,245 bytes.
The installed Claude CLI confirmed user, project and local scopes for add-json and remove.
Disposable Code and Chat configurations passed dry run, install, tools/list and removal with unrelated settings intact.
The default Codex skill now has a local copy. The shared source and other profiles stayed untouched.
The Claude Code session confirmed its real user installation, MCP tool names, skill discovery and lifecycle checks. Chat was left unchanged at the operator's request.
The original Code skill predated the room route. Check the current installation in each session. Code and Chat use separate files.
The Desktop user confirmed the spawn and close approval prompts. No permission grants were automated.
The Chat installer requires the directory selected in Edit Config. No automatic path assumption is necessary.

### Claude reply acceptance matrix

| Cases | Change and proof still required |
| --- | --- |
| C01 C03 C06 C11 | Cached Codex preflight now rejects a known limit before spawn or send. Live refusal included reset time. Verify admission after reset. Doctor keeps the quota advisory separate from host health. |
| C02 C08 | Compare skill contents, support uninstall and back up a shared link before profile-local installation. Check the other host's stale copy separately. |
| C04 C05 C07 | Compact wait rosters, separate original and latest previews. H10 defines a new MCP process as a new session. Each session reads each completion once. |
| C09 C10 | Accept the Desktop directory alias. Preserve original JSON bytes only when the whole restored document matches. Retest the installed CLI under concurrent edits. |
| C12 C13 | Report confirmed, pending or unnecessary remote archive. Release owner leases on shutdown and reap free locks at startup. A live idle owner may still hold a lease. |

### Verification, 2026-12-15

`TOOL-59` covers isolated installation. `TOOL-62` covers the eight-tool default and remote authentication.
`TOOL-65` covers previews, migration and preservation of user settings.
The independent Code trial found matching skill and server stamps. It received text results and completed four assignments.
The client sent no progress token.

Keep the joint-host gate open. Check Chat installation, timeouts, output limits, progress display and permission prompts in the applications.
Test concurrent edits, ownership transfer and restart across all three hosts.

The stdio trial in `TOOL-68` received progress with a token. Both installed clients passed the
offline wire checks in `TOOL-77`. Neither result establishes what the applications display.
The 0.1.4 rubric trials used separate clients. They do not prove joint restart, permission prompts or progress display.
The second blind trial preserved the MCP-only provider and the custom environment table on reinstall.

### Verification, 2026-12-28

MEASURED 2026-12-27, the public `dot-bridge-v0.2.0` install passed on Linux and Windows (see `TOOL-81`).
The default set lists eight tools, `bridge_capabilities` and seven `worker_*`. No record through 0.2.0
shows the Chat tab setup, permission prompts, progress display, or restart and ownership across Codex
and both Claude tabs. Those application checks are what is left.

## TOOL-57. dot_bridge worker plane: direct model/effort/context workers on Dot quota

**Source** the operator, on 2026-12-14: native Codex Desktop needed a provider that picks the model, effort and context window while Codex credits were exhausted, and the room route could not.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

The room route sends no model, effort or window field, so the Desktop picker was cosmetic and a four-helper run returned coordinator text with no worker behind it. A new Codex chat had no addressable Dot worker, no client tool loop and no per-chat state. The bridge also had no managed gateway settings in `cg_profile`, no usage report across Codex, Claude and the bridge, and a recorder with open defects.

## Premise

⭐ **Measured on 2026-12-14** against live Dot services on the default profile with the Codex weekly allowance at 100 percent and workspace credits depleted.

- The Dot thread list held 50 threads. None came from the earlier four-helper run, so those helper reports were coordinator text and not workers.
- A fresh `aeon_child` Prewarm and turn is refused (`USAGE_LIMIT_EXCEEDED`). A turn on an existing Dot-managed worker thread is admitted and completes in 5.8 to 6.5 s with exact markers. The `/wham/usage` meter did not move.
- Per-turn model and effort are honoured server side. The same thread reported a 258400 window for `gpt-6.3-astra` and 475000 for `gpt-6.2-sol`. Reasoning tokens were 12 at high effort and 0 at low.
- A `Fork` of a worker thread succeeds in about 7 s, and a turn on the fork is admitted with credits exhausted. With `model_context_window: 872000` the turn reported 828400, using about 22.5k input tokens against 33k on the source thread.
- The room route cannot carry model or effort: the Dot reports `model_picker_enabled: false`. A single-helper room request was declined in 5 s.

## Approach

One read path per capability, each behind a named seam. Every undocumented field or endpoint sits behind an alias table, logs unknown shapes by key only, and has an explicit fallback chain that reports the route actually used.

- **Worker plane** (`worker_plane.py`): a forked Dot worker per conversation. Strategies `fork`, then `fork_full`; `prewarm_orbit`, `direct_source` and `worker_tool_create` are opt-in and never an automatic fallback. Per-turn model, effort and window with the window re-asserted on every turn, a lease registry, idle sweep, recovery and typed errors.
- **Provider integration** (`provider_bridge.py`, `responses.py`, `http_server.py`, `catalog.py`): `--force-plane worker|room|subagent` with `--fallback-plane`, one binding per conversation, delta input with a generation counter, a native client tool loop, sub-agent bindings by `agent_name`, truthful `x-dot-bridge-*` headers, one catalog for `/v1/codex/models` and validation, and optional signed-in authentication. The catalog check also validates against the requesting client's version, because the backend filters models by `client_version`.
- **Room transport** (`messages.py`, `ws.py`, `delegate.py`): idempotent sends, turn correlation from room-live state, a late-reply guard, one room lock with a fast-fail `room_busy`, and a tolerant text-protocol parse.
- **Exec recorder** (`exec_*.py`): protocol-level kill, advisory and strict modes, drift logging and the corrected commands.
- **Usage** (`usage_*.py`, `pricing.py`): one table across Codex rollouts, the bridge ledger and Claude, with prices from overrides, then a cached LiteLLM table, then a bundled set, and a privacy backstop.
- **Cloud environments** (`cloud_env.py`, `env_access.py`, `cloud_worker_env.py`): modes `none`, `managed` and `pc_readonly`, the `SLUG-cloud` catalog alias, direct `env` commands and one container per account. The Dot's own workspace is refused with a typed error.
- **Tailnet opt-in** (`tailnet_worker.py`): a single-use key join of the managed container, with a supervisor under `setsid`.
- **Contract canary and `wire.json`** (`contract.py`, `wire.py`): a live, keys-only check of nine backend shapes, with drift fingerprints, and a validated override file for backend names. A file that fails any rule is ignored whole.
- **Managed gateway** (`gateway.py`, `cg_profile.ps1`): an in-process serve child, a lease and stop file, a token reused across restarts, settings comparison and the gateway keys that [the cg_profile README](../scripts/cg_profile/README.md) lists.
- **Hardening from the three reviews**: single-flight token refresh, a turn deadline that excludes client tool time, tool calls restricted to the advertised set, slot and thread release when a registry write fails, expanded redaction, body and rate caps, and a raised default worker limit with spares outside it.

The gateway defaults to `fallback=none`. Only `room` can serve as a fallback. Codex credits require an explicit opt-in and route. MCP reports coordinator fallback separately.

## Decision

Ruled 2026-12-14. The default worker strategies are `fork`, then a bounded `fork_full`. Direct `prewarm_orbit` remains opt-in because its billing basis is a client service label. The operator approved automatic source creation with `prewarm_orbit` first, then the room. `--fork-seed off` disables seeding. Client tools handle sub-agents by default. Tailnet access requires opt-in. The control relay has no site-specific default.

## Consumers

None: this entry changes no file that `docs/consumers.md` lists. The code is local to `scripts/dot_bridge/` and `scripts/cg_profile/`.

## Prove

⛔ **The acceptance, and it is a command.**

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
```

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check --no-cache src tests
```

```bash
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
```

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync dot_bridge doctor --contract --json
```

Check the exit codes, report skips separately and require `failed=0` from the profile harness. The live contract check covers nine shapes.

---

## Closing

**Closed 2026-12-14T14:30:00Z.** The worker plane and local integration pass the later checks below. The default Dots provider uses own-token authentication. A profile without a gateway gets MCP only and keeps its provider. The first rollout used signed-in authentication. The later live failure and outstanding acceptance work belong to `TOOL-58`.

Initial live results with Codex credits exhausted:

- A real `codex exec` on the default home was served by a worker, confirmed `xhigh`, and answered correctly.
- A two-turn chat with a client tool round trip returned the right value: the first turn took 64 s, the second 2.3 s. A cancelled turn (HTTP 499 after 25 s) was followed by a clean next turn in 8.6 s. A gateway restart between turns recovered the binding.
- First turns on eight fresh forks took 2.4 to 3.8 s with a 828400 window each, after idle gaps up to 420 s.
- A managed container provisions on a worker's first turn (18 to 201 s), keeps its files between turns, and stops within 30 s of archiving the worker. It runs as a non-root user with no sudo, and a 32 MiB write succeeded where 48 MiB was refused. One container per account: a second gets `caas_session_limit_reached`.
- Tailnet stage 3b passed with the stock DERP-over-WebSocket client. An admin ping answered in about 400 ms, an admin HTTP call returned 200, root SSH was refused by policy, and teardown was verified by an API delete.
- Catalog: the 13-model catalog loads, the Astra window shows 828400, and the contract canary read 9 of 9 ok.

```text
pytest: 991 passed, 15 skipped, 1 failed in 132 s  (failed: test_every_path_like_option_is_classified, a new `config` option not yet classified)
ruff:   All checks passed!  (last run before the final edits)
Pester: cases=80 passed=75 failed=0 skipped=5   (the five need -Live)
```

The output above records the first run. `msys_paths.py` now classifies `cg_config` and `mcp_result_root` as local paths. The later suites below include that case.

### Cloud worker checks, 2026-12-14

These are the original cloud worker setup observations. A fork inherits its source thread's skill list.
The bridge now puts the start skill and the paths in its instructions.

- The platform does not run `install_script` itself. A fork onto the config gets a container whose
  environment spec carries `installScript` and `startSkill`, but nothing runs the script. An onboarding
  environment does not run it either.
- `BeginConfigDraftApproval` refuses a plain draft ("asynchronous approval requires an onboarding
  environment"). `ApproveConfigDraft` publishes a draft at once, with no build.
- What works is the snapshot build (`cloudenv build`, also run by `create` and `update`):
  `CreateOnboardingDraft` without a thread gives an environment, the bridge runs the install script
  there (`bootstrap`: WriteFile, then a detached `setsid` run as the container user, polled to the
  end), and `BeginOnboardingDraftApproval` snapshots the environment. When the operation succeeds, the
  config's current version is the snapshot. `CompleteOnboardingDraftApproval` needs a thread and is
  not called. The build takes about 3 minutes and uses the account's one container session.
- Before publishing, the bridge checks the setup report. A failed step, including Go or skills,
  blocks publication even when the installer exits successfully. Retry `cloudenv build` after
  correcting the failure. Bootstrap checks the required steps again before trusting a saved digest.
- Every worker container then starts from the snapshot: tools, skills, `/workspace/AGENTS.md` and the
  facts file are there. Processes are not: `cw-session-start`, or the bridge's join, starts the
  tailnet daemon.
- `bootstrap(asb, env_id)` is idempotent. It answers `current` in about 3 s on a container that
  already ran this exact script, so the bridge can call it after provisioning as a safety net.
- The install runs as `agent` (uid 1000) on every path, so the root half (apt, sudo) never runs and
  `sudo` is absent. `rootbox` is the root path: `apt-get install` works inside it.
- Skills: `ListSkills` reports `~/.agents/skills` (and `~/.codex/skills`). A forked worker's
  in-context skill list comes from its source thread, so the model does not list them, and the start
  skill is not delivered to a fork. The model reads them when told where they are, so the proposed fix was to
  add `start_skill_text()` to the worker's developer instructions.

Offline configuration. Measured 2026-12-14 in an onboarding container of that config: the proxy variables are still set, but the
proxy answers CONNECT with 403 (curl exit 56), direct connections fail (curl exit 6), DNS does not resolve
(`getent` exit 2), and `/workspace` is writable by `agent` (uid 1000).

### Desktop and worker measurements, 2026-12-14

Measured on 2026-12-14 against the app 26.1209.5187 and its bundled codex 0.177.4:

- The app runs `codex.exe -c features.code_mode_host=true app-server` with `CODEX_HOME` set to the profile home.
- With a custom provider, only a top-level `model_catalog_json` populates `model/list`. With `model_catalog_url` alone it returns `[]`, even though codex fetched the catalog and wrote `models_cache.json`. The app then shows "Custom" with an empty "Select model", and logs `Unknown model ... fallback model metadata`.
- Without the relay, signed-in Desktop reads Codex usage. An exhausted account gives `ordinaryUsageAllowed: false` and greys out Send.
- Codex accepts `usage_url` only on a provider with its own authentication. In that mode `account/read` returns no account, and `account/rateLimits/read` sends `GET <usage_url>` with the provider's token. The body must be `{"reached": bool, "usage_periods": [one period]}`. The period is `{"period": "month", "period_start", "period_end", "current_usage_amount": {"amount": "0.00", "unit": "usd"}, "effective_usage_limit": null}`, with epoch seconds and decimal strings. Any other shape fails with "Invalid monthly usage response from the gateway". The gateway's route answers with Dot quota: `reached` holds for 15 minutes after a Dot quota refusal, until a Dot turn is served again, and the amount is an API-equivalent estimate from the local ledger (unpriced models count 0). Codex then returns `ordinaryUsageAllowed: null`, `limitName: "Dot Bridge"` and an `individualLimit` of `unlimited`.
- Without `usage_url`, own-token mode makes `account/rateLimits/read` fail ("codex account authentication required").
- The slider filters efforts through `enabled-reasoning-efforts`. It can label `ultra` as "Max" for eligible signed-in accounts. The catalog alias requests the literal effort `max`.
- `-c model_providers.X.field=...` overrides fail on provider tables ("provider name must not be empty"). Test configuration variants in a scratch `CODEX_HOME` outside `%TEMP%`.

Managed worker QA on the same date:

- A long tool loop on a 128k window compacted mid-turn at about 190k. Twice the next turn lost the conversation. The turn configuration omitted the auto-compact limit, so the model default applied.
- A threadless onboarding environment ran 1.4 s after a worker container stopped. New workers saw refusals 116 to 124 s after close and succeeded at 276 s. Only worker spawns inform the estimate.
- During one writable turn, `pip install` coincided with loss of write access across the file system, including `/workspace`. The failure did not recur. A context rebuild could have restored the source thread's read-only sandbox. The cause remains unproven.
- With turn-level network access off on the online worker configuration, `curl` and `pip` still worked through the proxy. Direct DNS failed. On the offline configuration, CONNECT returned 403 or 200 followed by TLS EOF. Direct curl exited 6, DNS failed and `/workspace` remained writable.

Windows, Codex weekly meter at 100 percent:

| Measure | Value |
| --- | --- |
| Fork of a worker thread | About 7 s |
| First turn on a no-environment fork | 2.4 to 3.8 s in 8 fresh forks, also after 150 s and 420 s idle |
| First turn on a managed container | 18 s once, 50 to 201 s when the slot was recently used |
| Base input of a fork turn | 33821 input tokens for a one-line prompt on turn 1 (16512 cached), 33838 on turn 2 (33792 cached); measured 2026-12-14. The bridge's part is about 180 tokens (developer instructions; no dynamic tools); the rest is the forked Dot worker thread (persona, built-in tools, one inherited turn). Turning apps, skill instructions and web search off through UpdateConfig did not shrink it (34074) and reset the cache for that turn. ReadTurnInputUsage, which would itemise it, answers "input usage is unavailable for this account". Managed turns: 35k to 60k. |
| Base input of a `prewarm_orbit` thread | About 5.4k tokens |
| Container stop after archive | 7 s (3 of 3). The close waits up to 90 s. |
| Container idle survival | 10 minutes with files kept |
| First-turn outliers in a Codex `exec` run | 64 s, 87 s and 417 s against 2 to 7 s typical |
| `unconfirmed` headers on a first response | 3 of 24 requests |
| Recovery after a client kill (HTTP 499) | The next turn answered in 8.6 s |
| Tailnet steps | Container ready 41 to 118 s. Install 11 to 28 s. Join to `Running` about 14 s. DERP ping about 400 ms. |

### Round 5 local gate, 2026-12-14T21:56:56Z

The Windows 11 gate at `1f34c73` with the local bridge work reported 150 problems in 121.72 s.
The same command after repair passed in 75.06 s. No check was skipped. This run covers the local tree only.

```text
pwsh -NoProfile -File scripts/common/check-gate.ps1
VERDICT: the tree agrees with itself.
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
1590 passed, 16 skipped in 248.62s (0:04:08)
ruff check src tests
All checks passed!
ruff format --check
163 files already formatted
pwsh -NoProfile -Command "Invoke-Pester -Script scripts/cg_profile/tests -Quiet"
cases=84 passed=79 failed=0 skipped=5 mutations=0 proved=0 theatre=0 misfired=0 broken=0 unrun=0
```

The four Pester spec files also passed 20 of 20 with `-PassThru`. The five custom suite skips require `-Live`.
All 83 Python test files contributed cases. The CLI maps `--config` to the local path `cg_config`.
The individual `ste`, `docs` and `record` checks passed through `sh scripts/common/check.sh`.

- Reader review. The Python parser and both shell readers agree on the old and labelled digests.
  All 14 rows retain their original values. The installer renders eight payloads and passes `sh -n` and ShellCheck.
- Failure review. Three malformed digest variants failed. A failed installer command failed its step.
  Pester's scratch destination under AppData reached profile validation before the seed guard.
  Moving the test destination beside the other scratch profiles reached the intended refusal.
- Claim review. An isolated MCP dispatcher listed 8 worker tools and 51 full tools.
  The manuals now distinguish primary and fallback builds, direct file inputs and the base image.
  Compact results distinguish accepted effort, an unaccepted model and missing evidence. Tables use ASCII.

### Worker and profile checks, 2026-12-14

The pass C and round reports distinguish live turns, local clients with scripted workers and offline tests.

| Check | Result |
| --- | --- |
| First use, three bare stdio MCP processes on two signed-in homes | Three `agent_spawn` calls returned the marker on `dot_worker`, strategy `fork`, without fallback. Each confirmed `gpt-6.3-astra`, `low`, and 828400 effective tokens from 872000 requested. The profile with no fork source created one and reused it on the next run. All three archives were confirmed. |
| MCP on one existing profile | All four live MCP checks passed. Separate default, managed online and managed offline workers returned markers. Both containers stopped. |
| HTTP MCP, round 1 | One live fork confirmed Astra at low effort. The client received five progress events and verified file bytes, hash, disabled server save and archive. |
| Desktop after the switch | The 17:13 to 17:20 UTC log review counted 80 of 80 HTTP 200 responses on the Dot worker route. A Max chat confirmed `max`. The title helper confirmed `low`. See `TOOL-58` for the limits of this sample. |
| Scratch homes with a scripted worker | Two real CLI calls succeeded across token rotation without a shell token variable. The bundled app-server listed Max and read usage. Three simultaneous token requests shared one gateway start. Repeated install reported no change. |
| Managed recovery, round 4 | Four simultaneous token calls shared one replacement after a failed challenge. A fifth reused the healthy child. Busy probes now return a retry error. |
| Round 6 reconciliation | Twelve failing tests used incomplete fixtures. The fixes supply computer inventory, configuration fields, challenge replies and matching worker and turn evidence. The report records 23 Pester passes and 79 harness passes with five live skips. |

The final blind Codex trials used existing installations. On Windows, the sample project passed six tests locally and on both cloud Python versions. All eight uploaded files matched. On the remote client, ten tests passed and all three extracted files matched their hashes. Both trials confirmed Astra at the requested `medium` effort with no fallback. Both ended with empty rosters and confirmed container stops. The local slot still showed a 180 s cooldown.

The installed profile default is `xhigh` unless `delegateEffort` overrides it. Bare MCP can use the catalog default, as in the first row. Check the actual route, fork strategy, model, effort and effective window before accepting a turn.

### Documentation check, 2026-12-14

Windows 11, PowerShell 7.7.1, local changes at `1f34c73`. The repository gate passed all 24 checks. Pytest collected 1697 cases from all 85 test files. The live canary result above belongs to the original worker run.

```text
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
1681 passed, 16 skipped in 261.08s (0:04:21)
Repeat after the manual edits, same command
1681 passed, 16 skipped in 278.56s (0:04:38)
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check --no-cache src tests
All checks passed!
uv run --directory scripts/dot_bridge --frozen --no-sync ruff format --check --no-cache src tests
160 files already formatted
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
cases=84 passed=79 failed=0 skipped=5 mutations=0 proved=0 theatre=0 misfired=0 broken=0 unrun=0
pwsh -NoProfile -File scripts/common/check-gate.ps1
VERDICT: the tree agrees with itself.
```

- Install review. Compared `cg_profile help`, `Invoke-Install`, `Invoke-ProfileSetup` and `Invoke-Backend`. Corrected the gateway prerequisite and the effects of `-NoRestart`.
- Client review. Compared bridge `--help` with the four helpers. Documented the dedicated remote home, the two effort defaults and the degraded probe result.
- Evidence review. Checked the Desktop report against later log observations and the cloud connection code. Separated app-server checks from UI acceptance and startup from network policy.

## TOOL-58. dot_bridge worker plane: Desktop acceptance and the remaining gaps

**Source** the audit and the agent reports of `TOOL-57`, 2026-12-14.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

The local gate passes. The remaining work concerns live Desktop behavior, independent installation and the limits below.

## Premise

The initial audit listed a failed path test, missing Desktop proof, slow first turns, a pending tailbridge pin and uncertain container privileges. It also questioned credit resets, routing, memory growth and worker cleanup. The following checks update that audit.

### Resolved or measured

- `TOOL-57` records the corrected path classification and passing suites. The twelve round 6 fixture failures also cleared.
- Setup no longer assigns a gateway to a profile that has none. A prior install changed an implicit provider. The rollout restored the profile from backup. The MCP-only test now checks preview and repeated setup.
- The live signed-in passthrough broke workspace loading and blocked Send. The probe had passed while the app failed. The rollout disabled the relay. Passthrough remains experimental and off by default. Own-token mode uses command authentication, a local catalog and `usage_url`. Remote Control and other account-linked features are off in that mode.
- Profiles on one account share one managed fork. Each owned configuration has a separate draft slot. Capacity refusals start per-slot cooldowns. A successful archive and a confirmed container stop are separate results. The base runs without sudo. `rootbox` gives package access inside a separate user-space environment. The host account remains unprivileged.
- The offline configuration disables network access. The platform still injects proxy variables. CONNECT returned 403 or 200 followed by TLS EOF. Direct DNS failed. Platform file transfers still work. A turn flag alone did not block the online proxy.
- `cloud_worker/pins.tsv` now pins tailbridge at `b91b501` with fallback `c8deb01`. The bridge manual documents shutdown and adoption. Gateway shutdown preserves eligible sessions for adoption. Explicit close archives the fork.

### Independent trials, 2026-12-15

- A fresh working-tree copy reused signed-in homes and a warm cache. All four live MCP checks passed.
  A separate default spawn confirmed a fork without fallback. Repeat install made no change.
  The MCP-only profile kept its provider. See `TOOL-65` for the checkout switch.
- The blind Code trial completed four parallel assignments and two follow-ups. It extracted eight files and passed 13 local tests.
  The online configuration failed verification and offline staging stalled. A later check confirmed container removal.
  `TOOL-66` covers the offline regressions. Repeat the cloud job after rollout.
- The remote skill copy passed its digest check. A known seed now suppresses repeated `scan_empty` warnings.
  `TOOL-61` measures server contention. `TOOL-62` records fresh-shell authentication.

### Integrated trials, 2026-12-15

The second blind trial scored 6/10. It confirmed keyed retries and single delivery.
`TOOL-82` covers the new failures and the cold upload retest. `TOOL-87` tracks the independent repeat.
The integrated image and compute trials in `TOOL-79` and `TOOL-80` used the checkout.
The named configuration still needs `TOOL-85`. Independent rubric trials continued through 0.1.4.
`TOOL-87` records the scores. Two scores on 0.1.5 fell below 9/10.

The initial trial in `TOOL-57` suggested a limit of one container per account.
A separate trial ran a fork, a threadless draft and the on-demand workspace together.
The earlier refusal does not prove a platform ceiling.

### Open checks

1. Repeat visible Desktop acceptance. Check Send, picker changes, chat, title, summary, tool calls and sub-agents against gateway records.
2. Repeat local, remote and Code trials after rollout. Check installed skills, discovery, wait timing, first-turn outliers and cleanup.
3. Run the fresh-clone test below. `TOOL-81` tracks the clean public install of the newest release.
4. Verify live `pc_readonly` enforcement. Recheck credit admission after the reported reset and rule out stale cache entries.
5. Check worker routing in `delegate` and `project`. The CLI still offers only `room` and `subagent` there.
6. Measure `WorkerPool._key_locks` and `SlidingWindowLimiter._hits` under many distinct keys.
7. Verify the packaged `local-work` commands on Linux. The manual executor ran a command there. Only fakes cover the CLI.
   Use a host with working Bubblewrap and user namespaces. Have the user sign in.
   Check `local-work status`. Register the host. Serve a disposable folder. Attach beside the desktop.
   Wait for `usable=true`. Run a harmless command. Detach the host. Confirm detachment and desktop continuity.

## Approach

Use a disposable workspace. Capture `first_output_ms` for a chat, title, summary, picker change and sub-agent. Check the actual window, composer and gateway records together. Keep the experimental relay off. Never substitute direct prewarm or room text for proof of a fork.

For the fresh clone, use an isolated profile and follow only the README install steps. Sign in once. Check MCP-only setup before adding a gateway. Repeat install and verify no change. Run a default spawn, a managed spawn and a real Desktop chat.

## Consumers

The [consumer guide](../docs/consumers.md#bridge-installation) pins the package. No external consumer changes here.

## Prove

```bash
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Run these checks on a running Dots profile and a separate MCP-only profile, respectively.

```powershell
dot_bridge acceptance --profile NAME --live
dot_bridge acceptance --profile OTHER --clients mcp --live
```

Require a clean gate and successful client checks. Correlate each user and helper turn with its worker.
Record the route, strategy, billing basis, confirmed effort and effective window.
Check the default fork at `xhigh` with the catalog maximum and no fallback.
Record each independent trial and the remaining checks above before closure.

### Verification, 2026-12-28

READ on the 0.2.0 release, `74439f05`. `delegate --mode` and `project run --mode` still offer only `room`
and `subagent`. The `computer` commands are `local-work`. `pins.tsv` still pins tailbridge at `b91b501`
with fallback `c8deb01`. No record through 0.2.0 closes the open checks above.

## TOOL-59. Install a self-contained bridge with `uv tool install`

**Source** the operator, package trials, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

An installed command loses the profile script and worker files when the checkout moves.

## Premise

The package trial reproduced the dependency on checkout paths. The distribution test now builds a
wheel and runs it outside the checkout.

## Approach

Collect the profile script, five skills, their index and guidance, and nine worker files in
`hatch_build.py:11`. Resolve the launcher from the installation receipt. Check that the launcher
and receipt agree before removal.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_distribution.py
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** The operator chose `uv tool install --python 3.13 ./scripts/dot_bridge` and
`dot_bridge post-install`. The wheel carries the resources without a separate release archive.
Isolated Windows and Debian installs exposed eight tools. Repeat setup and removal passed. Both
trials reported missing sign-in. The public tag still needs `TOOL-81`.

```text
7 passed in 39.00s
```

## TOOL-60. Generate and check the bridge and profile references and skills

**Source** the operator, documentation audit, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

Manuals and installed skills can disagree with the options, tools and routes that clients see.

## Premise

The documentation audit compared the manuals and skills with command parsers, profile metadata,
MCP discovery and the HTTP route table.

## Approach

Generate the reference sections and skills in `docs.py:378`. Compare their bytes, examples and
declared coverage in pytest and the `bridge-docs` gate. Keep human review for live behavior.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_docs.py
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** The drift tests reject missing flags, changes to generated text and deleted skill content.
The offline check covers the declared inventory. The package check also compares resources in the
wheel.

```text
42 passed in 21.70s
Bridge coverage 100%: 85 commands, 198 options, 25 profile verbs, 52 tools, 68 variants, 19 routes, 157 inputs, 173 files, 180 codes, 587 examples
```

## TOOL-61. Run MCP calls concurrently and drain work before gateway updates

**Source** the operator, concurrency and gateway trials, 2026-12-15.
**Category** tooling, **Priority** P0, **Effort** L, **Status** done

---

## Problem

A slow recovery delays unrelated waits. A source change can interrupt active turns or discard work
after a spawn receipt.

## Premise

The concurrency trial paired a 200 ms wait with a 1.5 s simulated recovery. The wait exceeded its
deadline by 1,328 ms on stdio and 1,327 ms on HTTP.

## Approach

Release the registry lock during recovery and recheck ownership. Bind delivery to the final flush
in `agents.py:329`. Track requests and background work in `gateway.py:483`.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_mcp_concurrency.py tests/test_concurrency_lifecycle.py tests/test_managed_gateway.py
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** The repeat trial measured 6 ms of excess time on each transport. Independent assignments can run
together. Failed writes release the completion for another wait.
A healthy gateway queues a version change. It waits for requests, queued turns, final saves and
cleanup before exit. Crash supervision remains in `TOOL-67`.

The first focused run had one failure and 110 passes. `TOOL-55` records the slot check. The output below comes from the unchanged rerun.

```text
111 passed in 66.51s (0:01:06)
```

## TOOL-62. Authenticate remote MCP in fresh shells and limit default access

**Source** the operator, remote trial and privacy review, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

Fresh shells lose exported credentials. The full tool list exposes account and computer
operations. Errors can reveal personal data and local paths.

## Premise

A remote client lost access in a new shell. The privacy regressions reproduced raw response
excerpts and nested ledger paths.

## Approach

Use the private header helper in `remote_mcp.py:275` and command authentication for the provider.
Default stdio and HTTP to `agents`. Apply `redaction.py:83` to output and return classified
errors.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_mcp_remote.py tests/test_mcp_privacy_defaults.py tests/test_r4_edge_helpers.py
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** A live remote delegation and file write succeeded without a token environment variable. The
dedicated home can still need `CODEX_HOME`.
The default exposes eight tools. An explicit `full` selection survives setup. MCP omits personal
fields and ledger paths by default.

```text
67 passed in 8.48s
```

## TOOL-63. Resolve model aliases once and protect login refresh and room retries

**Source** the operator, routing and refresh review, 2026-12-15.
**Category** tooling, **Priority** P0, **Effort** L, **Status** done

---

## Problem

A project can resolve an alias twice. A long 403 response can give the wrong advice. Refresh can
overwrite a newer login.

## Premise

Route and authentication tests reproduced suffix collisions, conflicting rotations and a
structured diagnosis that changed with message length.

## Approach

Resolve exact names first in `model_aliases.py:89`. Classify bounded structured responses in
`upstream.py:19`. Recheck identity, expiry and credential generation in `auth.py:912`. Require
explicit retry identity for room reuse.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w1_route.py tests/test_w1_auth.py tests/test_w1_room.py
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** The picker preserves aliases and restrictions. Dot routes reject unsupported service tiers.
Refresh respects the deadline and stops on a changed login.
Room cancellation stops new posts. An uncertain reply keeps its reconciliation reference. A cache
hint alone cannot reuse a result.

```text
66 passed in 13.05s
```

## TOOL-64. Count usage once and retain partial measurements

**Source** the operator, usage audit, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

Repeated terminal records inflate totals. A tool pause can count as a completed turn. Missing
cache evidence can dilute the hit rate.

## Premise

The accounting fixture counted a repeated 110-token record as 220 tokens. A merged report could
also retain the wrong pricing tier.

## Approach

Use profile and typed digest in `analytics.py:604`. Keep distinct exchanges and rows without
digests. Report conflicts. Join the effective model and input tier with the counters.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_usage_accounting.py tests/test_setup_transaction.py
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** The same fixture now reports 110 tokens in statistics, bridge totals and merged usage. Only
measured inputs enter the cache denominator.
Tool pauses stay separate from completed turns. Invalid effort refusals add no turn. These figures
measure bridge activity. They cannot establish a Dot balance.

```text
46 passed in 6.38s
```

## TOOL-65. Preview profile setup and restrict install to the selected profile

**Source** the operator, fresh-copy trial and profile review, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

An install from a second checkout can move several homes at once. A stale launcher can point to
the wrong installation.

## Premise

The fresh-copy trial moved both homes. A repeat install made no changes. The trial restored the
original files and checked their bytes.

## Approach

Preview `cg_profile setup NAME -DryRun` and `cg_profile install -Profile NAME -DryRun` in
`cg_profile.ps1:2580` and `cg_profile.ps1:4131`. Check ownership before writes. Preserve explicit
settings in `install_mcp.py:378`.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```powershell
pwsh -NoProfile -Command 'Import-Module Pester -RequiredVersion 4.10.1 -ErrorAction Stop; $specs = Get-ChildItem scripts/cg_profile/tests/*.Tests.ps1 -Exclude cg_profile.tests.ps1; Invoke-Pester -Script $specs.FullName -Show Summary,Failed -EnableExit'
```

Require exit zero. Check the cases above against the recorded result.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** MCP-only profiles keep their provider. Setup warns about checkout changes and checks gateway
ownership. Packaged shortcuts use the matching launcher.
An explicit MCP reinstall also preserves the verified entry's environment table. Its preview omits
the values. The repeat test compares bytes.

```text
Tests Passed: 37, Failed: 0, Skipped: 0, Pending: 0, Inconclusive: 0
```

## TOOL-66. Close the 54 wave 1 findings across the bridge and profile

**Source** the operator, round 14 triage and round 15 reconciliation, 2026-12-15.
**Category** tooling, **Priority** P0, **Effort** XL, **Status** done

---

## Problem

File transfers can cross a root or target the wrong machine. A retry can duplicate work. A partial
answer can appear complete.

## Premise

The review merged 68 numbered reports into 54 distinct findings across 12 areas. Six were
critical, 31 high, 16 medium and one low.

## Approach

Pin file parents in `result_files.py:327` and verify reads in `input_files.py:141`. Bind transfers
and cleanup to the same worker generation. Separate admission evidence, remote status and text
completeness.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests
```

```powershell
pwsh -NoProfile -Command 'Import-Module Pester -RequiredVersion 4.10.1 -ErrorAction Stop; $specs = Get-ChildItem scripts/cg_profile/tests/*.Tests.ps1 -Exclude cg_profile.tests.ps1; Invoke-Pester -Script $specs.FullName -Show Summary,Failed -EnableExit'
```

Require exit zero. Count skipped tests separately. The three full results come from the reconciliation runs.

---

## Closing

**Closed 2026-12-15T07:17:31Z.** Reconciliation matched 52 findings to pytest and two to Pester. Six integration cases also cover
environment preservation, visibility, worker choices, partial results and tier refusal.
Three consecutive full runs passed the same cases on Windows 11. The profile suite skipped five
live cases. The offline checks do not establish Desktop acceptance.

| Area | Findings | Regression checks |
| --- | --- | --- |
| Output and input | 4 | Pinned paths, complete labels and explicit draft recovery |
| Teams | 10 | Durable queues, delivery, interrupts and partial usage |
| Cloud | 6 | Verified targets, retirement, deadlines and cooldowns |
| Worker transport | 4 | Admission evidence, text recovery, retry delays and attach deadlines |
| Authentication | 5 | Rotation ownership, expiry, deadlines and 403 diagnosis |
| Gateway | 3 | Drain, port migration and discovery failures |
| Routing | 5 | Alias precedence, picker metadata and retry identity |
| Rooms | 4 | Cancellation, uncertain delivery, poll deadlines and turn counts |
| Usage | 3 | Duplicate records, pricing and hidden models |
| Privacy | 2 | Response excerpts and local paths |
| Setup | 5 | Launcher ownership, alternate homes, shortcuts, migration and repair advice |
| Package | 3 | Receipt checks, CLI selection and safe removal |

The later focused run in `TOOL-61` exposed intermittent slot retention. See `TOOL-55`.
On POSIX, a writer in the same directory can still replace a temporary name between verification and removal.

```text
2215 passed, 16 skipped in 530.89s (0:08:50)
2215 passed, 16 skipped in 514.34s (0:08:34)
2215 passed, 16 skipped in 517.50s (0:08:37)
Tests Passed: 37, Failed: 0, Skipped: 0, Pending: 0, Inconclusive: 0
```

## TOOL-67. Recover interrupted requests and report Dot limits accurately (RES)

**Source** the operator, resilience plan and Dot limit study, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

Code mode can hide the client shell. A worker refusal can stop a session with a billing error. A
disconnected client risks duplicate work.

## Premise

Read the static preamble in `provider_bridge.py:127` and the quota mapping in `http_server.py:208`.
The live study found a daily room notice and failed worker turns. It found no verified Dot balance
or exact reset.

## Approach

Derive the code-mode preamble from the request's tool names. Describe the client dispatcher
only when present. Test direct and code mode on fresh and resumed turns.
Queue `dot_worker_limit` fairly within the deadline. Verify that the client retries a 429 or 503
with `Retry-After`. This signal alone cannot establish a concurrency cap or exhausted credits.

Track Dot limits by profile and plane in `analytics.py:1530`. Distinguish `orbit_daily_limit`
from worker failures and other credit windows. Retain first and latest refusal times and safe
retry hints. Clear a refusal on success and expire stale evidence.

Expose `quota.dot` and `doctor` check `checks.dot_quota`. Show the same state in analytics and
`fleet list`. Keep `reached=false` in `/v1/codex/usage` without a verified provider-wide block.
Withhold percentages until recovery measurements support them.

Preserve provider overrides when tuning request and stream retries. Persist enough state to
reattach after restart and replay missed events once. Supervise the gateway with bounded backoff.
Keep idle drain. Share a deadline and retry policy with jitter, server delays and circuit
breakers.

Reattach MCP work only for the same owner and session. Keep explicit adoption. Preview a
reconnecting tunnel and test both Windows SSH clients. Preserve the environment table fix in
`TOOL-65`.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_resilience.py
```

Require exit zero. Inject crashes, partial streams, resets, slow replies
and bursts of 429 and 5xx responses. Require one upstream turn across all retries.
Check independent fresh turns, shell access, isolation, recovery and stale limits.
Never automate from free text.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The preamble follows the tools on each request. A loopback client ran a shell command.
A bounded queue handles worker limits. Before streaming, refusal returns 503 with `Retry-After`.

Quota, doctor, analytics and fleet distinguish worker refusals from daily notices and other credit windows.
Neither signal proves an exact reset, balance or concurrency cap.

Identified retries can reattach or replay a completion. Ambiguous submissions return a conflict.
Tests cover process death, stream resets, circuit breakers, crash backoff and idle drain.

Stdio reclaims matching orphaned workers. Other sessions need explicit adoption.
Remote tunnels reconnect. Windows defaults to native OpenSSH. The outage tests used simulated upstream failures.

```text
16 passed in 10.38s
```

## TOOL-68. Support worker questions, steering and local `fleet` commands (F13)

**Source** the operator, worker interaction plan, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

A parent can miss activity during a long call. An unattended child can wait indefinitely for
input.

## Premise

The blind client trial needed polling. A separate command stalled for over two hours. Read the
existing progress and wait paths in `agents.py:1888` and `agents.py:2585`.

## Approach

Send bounded, redacted progress over stdio and HTTP. Offer a cursor without a progress token. Wake
waits on state changes. Surface structured `needs_input` questions and resume with the answer.
Distinguish immediate steering from a queued follow-up.

Add `fleet run`, `send`, `watch`, `list` and `stop` for Windows and POSIX. Use profile command
authentication. Resume the same session with progress checkpoints and closed child input.
Detect stalls from command duration or event timestamps. Stop the whole process tree on request.
Bound automatic resume with backoff.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_f13.py
```

Require exit zero. Verify progress, a live question and answer, steering mode, stall detection, resume and cleanup.
Only transport errors, stream errors, nonzero exits or watchdog stalls can trigger recovery.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Stdio and HTTP send progress for calls with a token. Other callers can poll by cursor.
A live worker sent 12 notifications across three waits. It asked a question and used the reply on its second turn.

Only a complete, successful line with the exact marker sets `needs_input`. The marker triggers no automatic action.

Scripted tests distinguish native steering from queued guidance. Fleet reads briefs from standard input,
tracks activity and limits automatic resume to deterministic failures or stalls.
Windows and Linux trials used simulated child processes for recovery and cleanup.

```text
27 passed in 19.74s
```

## TOOL-69. Validate multimedia and scope uploaded files (A)

**Source** the operator, media plan, package A, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

Clients lose attachments or risk sending private content to the wrong destination.

## Premise

Read `provider_bridge.py:208`. The live study found that a worker read a rendered page but refused
the original PDF.

## Approach

Validate ordered image, document, audio and video parts before dispatch. Bound decoding and
rendering. Disclose conversions. Scope `/v1/files` by caller, account, purpose and expiry. Reject
server paths. Leave URL retrieval off by default.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_a.py
```

Require exit zero. Reject malformed data, oversized decodes, private redirects and foreign or expired files. Check
deletion and recognition of a rendered page.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The bridge checks type, encoding and size before dispatch. It bounds document rendering
and video sampling. HTTPS retrieval defaults to off. Uploaded files expire after one hour or at restart.
Access requires the correct principal and account.

A live worker read the code on a rendered PDF page
that had no extractable code in its text.

```text
56 passed in 9.27s
```

## TOOL-70. Carry media through worker turns and recover generated images (B)

**Source** the operator, media plan, package B, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

An accepted image can disappear on the way to a worker or on reconnect.

## Premise

The live transport probe accepted four image formats and an image tool reply. The opt-in credit
route still needs proof.

## Approach

Extend `asb.py:990` and recovery with ordered media parts from A. Deduplicate output events before
publication. Gate generation on route and billing evidence. Never open a returned host path or
incur a separate charge automatically.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_b.py
```

Require exit zero. Verify a live Dot image and tool round trip. Replay duplicate events and partial replies. Use
fixtures for the opt-in route until authorized.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Both drivers preserve ordered images on turns and tool replies. A live Dot worker
distinguished two different patterns across a turn and a tool reply.
Recovery checks the item and digest before publishing a completed image. It never opens a returned host path.

Generated output and the separate credit route used fixtures. Native generation still requires route and billing evidence.

```text
49 passed in 8.77s
```

## TOOL-71. Transfer binary MCP inputs and capture managed outputs (C)

**Source** the operator, media plan, package C, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

A client cannot send a PNG through ordinary file inputs. A released slot can lose the output.

## Premise

The trial refused PNG and PDF inputs. Read the current file reader in `input_files.py:84` and
cleanup in `agents.py:1017`.

## Approach

Accept validated inline media and rooted paths. Capture named outputs before release. Verify
generation, digest and containment. Return native MCP content and a manifest. Keep exports
explicit and atomic.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_c.py
```

Require exit zero. Test root replacement, pagination, batches and HTTP without a root. Verify pixels and digest after
a managed image rotation.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** MCP accepts inline binary data and rooted images. Managed staging verifies bytes
before it signals readiness. Capture checks the target, generation and digest before release.
Wait and result return content with a manifest.

The live rotation used the base configuration.
Both file hashes, every rotated pixel and the explicit export matched. The container stopped.

```text
39 passed in 11.78s
```

## TOOL-72. Preserve media in Chat and Responses history and output (D)

**Source** the operator, media plan, package D, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

Two requests with different images can match the same conversation prefix.

## Premise

Read `provider_bridge.py:503`. Chat conversion keeps the image type but drops its content and
detail.

## Approach

Hash ordered content and detail. Preserve tool pairs across truncation, replay and restart. Emit
generation events or negotiated artifact references in buffered and streamed replies. Keep binary
data out of prompt text.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_d.py
```

Require exit zero. Change one image and require a prefix miss. Check mixed tool results, restart, stream parity and a
live screenshot.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Image bytes and detail affect the conversation hash. Replay keeps tool calls and
results together. Responses supports inline image output. Chat can request scoped references.

A loopback adapter sent two synthetic screenshots to a live worker. It read both codes in order.
Fixtures covered generated output. See `TOOL-79` for the integrated listener.

```text
30 passed in 14.35s
```

## TOOL-73. Translate Anthropic Messages and token counts (E)

**Source** the operator, media plan, package E, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Messages clients cannot complete a tool exchange through the gateway.

## Premise

The live route returned 404. The route table at `routes.py:15` lacks both Messages endpoints. A
mock client completed an image tool loop.

## Approach

Map system blocks, media, tool choice, results, cache hints and effort into the existing exchange.
Preserve call order and limits. Return JSON or ordered SSE events with stop reasons and measured
or estimated counts. Wire `POST /v1/messages` and `POST /v1/messages/count_tokens` through K for `TOOL-50`.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_e.py
```

Require exit zero. Compare buffered and streamed turns. Reject orphan results and invalid signatures. Exercise a live
file read and verify the tool reply.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The authenticated Messages and token count routes share the listener.
JSON and event streams preserve tool order and stop reasons. Counting needs no worker.
Unmeasured counts are estimates. The byte guard can stop output early.

A live file read returned the expected PNG through a loopback adapter. The client identified the colors and shape.

```text
46 passed in 1.58s
```

## TOOL-74. Keep conversation affinity in an opt-in Dot account pool (F)

**Source** the operator, media plan, package F, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Switching accounts by changing providers can prevent a thread from resuming.

## Premise

The live switch required a stable provider name. Read the profile-bound worker pool in
`worker_plane.py:1211`. The limit study found no reliable balance.

## Approach

Keep one provider and require explicit membership and history consent. Isolate principals, homes,
ledgers and artifacts. Pin active work. Queue congestion and rotate only on proven refusal before
output. Reattach uncertain submissions. Never replay tools or fall back to other credit sources.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_f.py
```

Require exit zero. Race resumes and remove a member. Verify isolation, cooldown, affinity and a simulated refusal
followed by live acceptance.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The optional pool requires history consent and separate member homes and accounts.
A conversation keeps its provider. Only a confirmed worker limit before output permits a switch with portable history.
Uncertain work stays with its member. Open calls and account files pin the conversation.

A simulated refusal preceded one live acceptance. The integrated switch used fixtures.

```text
42 passed in 2.75s
```

## TOOL-75. Attribute usage and hedge slow first output on request (G)

**Source** the operator, media plan, package G, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

One slow response can delay a client. Racing requests can conceal cost or deliver two answers.

## Premise

Read the ledger at `analytics.py:612`. Exchange totals alone cannot distinguish a logical
completion from both sides of a race.

## Approach

Record pseudonymous account, pool, surface, timing and outcome for each try. Exclude probes.
During degradation allow one same-account spare for a fresh tool-free Dot turn without an
environment. Select one winner before headers. Interrupt the loser and track cleanup.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_g.py
```

Require exit zero. Race simultaneous outputs and disconnect the client. Require one completion and both usage
records. Keep the extra-cost live trial opt-in.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Usage groups each physical try by surface and hashed account and pool.
The ledger retains measured costs for both workers and counts one selected completion. Probes stay separate.
During degradation, eligible fresh turns can race one spare on the same account.

Scripted tests cover winner selection, disconnect and cleanup. No paid live race ran.

```text
48 passed in 2.12s
```

## TOOL-76. Validate room tool batches and explicit attachments (H)

**Source** the operator, media plan, package H, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

Malformed tool batches can lead to partial execution. A persistent room can retain unintended
files.

## Premise

Read `delegate.py:433`. Wave 1 guards delivery and cancellation. A room upload is separate from a
project text turn.

## Approach

Validate all names, schemas and choices under one nonce before dispatch. Permit one correlated
syntax correction within the original deadline. Scope explicit uploads to the room and project.
Never forward media on implicit fallback.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_h.py
```

Require exit zero. Reject stale nonces, duplicate keys and partial batches. Verify a scoped live attachment and the
correction limit.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The room parser checks every call under one nonce before dispatch.
One syntax correction can use the remaining deadline. Explicit uploads bind to a room and project.

A live round trip preserved all 256 pixels despite re-encoding. A project upload preserved all 29 bytes.
The correction tests used fixtures.

```text
72 passed in 0.49s
```

## TOOL-77. Exercise clients offline with an echo plane (I)

**Source** the operator, media plan, package I, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

Client protocol checks need a repeatable route without credentials or charges.

## Premise

Read `cli.py:816`. The forced plane choices cover workers, rooms and subagents.

## Approach

Add `serve --force-plane echo` with scripted tool, media, summary and error fixtures. Report the
route and absence of billing. Bypass profiles and upstream connections. Forbid header activation
and fallback.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_i.py
```

Require exit zero. Run both clients on loopback with outbound traffic denied. Verify no profile access, network
dependency or billable call.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The authenticated loopback listener serves fixtures without profile lookup or upstream calls.
Request headers cannot enable echo.

Both installed clients completed offline streams.
One client retried the 429 and 503 fixtures successfully. The native trials used a non-forwarding proxy.
They did not test an operating system firewall.

```text
25 passed in 2.30s
```

## TOOL-78. Report credential age and offer idle refresh (J)

**Source** the operator, media plan, package J, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

Operators need to distinguish stale credentials from missing or skewed timestamps.

## Premise

Read the age calculation in `auth.py:220` and the refresh lock in `auth.py:681`. Wave 1 protects
rotations during active requests.

## Approach

Report unknown age and clock skew. Add optional idle refresh with jitter, a locked activity check
and one refresh per home. Reuse the refresh strategies. Stop on shutdown or a sign-in requirement.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_j.py
```

Require exit zero. Use a controlled clock to race activity and rotation. Check disabled defaults and an opt-in
refresh in a disposable profile.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Doctor distinguishes unknown age and clock skew. Idle refresh defaults to off.
Both age and observed inactivity must reach the selected threshold. The monitor checks again under the home lock.

Shutdown and a sign-in requirement stop the monitor. Tests used synthetic credentials in disposable homes.

```text
43 passed in 0.78s
```

## TOOL-79. Integrate the media routes and verify installed references (K)

**Source** the operator, media plan, package K, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Individual adapters cannot establish client compatibility or agreement with installed help.

## Premise

Read the shared dispatch table in `routes.py:15` and generation checks in `docs.py:378`. Packages
A through J change both.

## Approach

Register file and Messages routes, commands, errors and capabilities. Reject conflicting
credentials. Keep host, origin and rate checks. Test retry responses before headers and terminal
SSE errors afterwards. Regenerate both manuals, skills, index and hints twice.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_k.py
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero. Verify route and error parity, client retries, an unchanged second generation and wheel contents.
Require drift mutations, full suites, the gate and a live client check.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** The listener connects file operations, Messages, account selection and optional hedging.
Conflicting authentication headers fail. Persistent receipts exclude generated bytes.
The default installation includes PDF and video dependencies.

Two documentation writes and drift checks passed. The wheel checks compare installed skills.

A temporary listener returned the expected image codes on Messages and Responses.
Stdio MCP read a third code. The live workers used Dot without fallback and closed with archive confirmation.
Pool switches, hedging and generated images used fixtures. The public installation remains in `TOOL-81`.

The Windows 11 integration checks ran this command three times in succession from `scripts/dot_bridge`.

```bash
uv run --frozen --offline --no-sync python -I -B -m pytest -p no:cacheprovider --tb=short --color=no
```

```text
2741 passed, 16 skipped in 596.61s (0:09:56)
2741 passed, 16 skipped in 606.76s (0:10:06)
2741 passed, 16 skipped in 564.58s (0:09:24)
```

Pester passed all 37 cases.
Both ShellCheck 0.9.0 and 0.11.0 passed all 67 tracked shell scripts with `-s sh`.
The integration gate passed all 25 checks.

```text
8 passed in 10.23s
Bridge coverage 100%: 94 commands, 211 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 157 inputs, 188 files, 204 codes, 632 examples
```

## TOOL-80. Show cloud release state and preserve checkpoints before slot reuse

**Source** the operator, managed cloud lifetime study, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** done

---

## Problem

A competing job can release a container while the compact roster still shows a readable result.

## Premise

On 2026-12-15 one online base worker lasted at least 3 h 25 min, including 3 h 16 min between
model turns. Queue pressure released it. Its replacement lacked files, packages, processes and
history. An eight-byte checkpoint restored correctly. The trial establishes neither a lifetime cap
nor a keep-alive effect.

## Approach

Show age, last activity by type and release state. Warn before slot handoff in `agents.py:1017`.
Offer explicit checkpoint export and verify restoration on a new worker. Test SSH and file
transfer quoting with `TOOL-67`.

## Consumers

None in [the consumer register](../docs/consumers.md). The change concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_w3_c.py
```

Require exit zero. Queue a competing job. Check warnings, old result access, stop confirmation, restored bytes,
cooldown and final cleanup.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Package C covers both transfers and lifecycle in the same suite as `TOOL-71`.
Compact listings include age, activity and release state. Queued work gives five seconds of warning
before an idle slot changes hands. The old result remains readable. Sends return `worker_lost`.

The checkpoint test exported bytes and restored them as input on a fresh worker.

Both a fork and an owned threadless draft ran without a model turn.
Live checks verified command execution, file transfer and deletion in both modes.
The integrated CLI also verified start, status, execution and stop on the base configuration.
The bridge holds one local slot through cleanup. This does not establish a platform limit.

```text
39 passed in 11.78s
```

## TOOL-81. Verify a public bridge release tag from a clean container

**Source** the operator, release plan, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

A local wheel cannot prove that the public Git source contains all install resources.

## Premise

The public install passed for 0.1.0. The VPS became unreachable.
A checkout or warm cache cannot supply the proof. The operator dropped the check of the tags 0.1.2
through 0.1.7 on 2026-12-28: later releases replaced them.
On 2026-12-17 the earlier host did not answer on port 22. The operator named a new test host, recorded
only in local ignored files on the operator PC.

## Approach

Check the newest release tag and add the three missing steps. Compare the public ref with the release
commit. Set `PUBLIC_GIT_URL` to the public HTTPS repository URL.
Set `TAG` to the release tag. Use a fresh container without checkout mounts or a warm cache.
Create an empty `CODEX_HOME`. Follow the [pinned install guide](../docs/consumers.md#bridge-installation).

## Consumers

The [consumer guide](../docs/consumers.md#bridge-installation) covers new installs and upgrades.

## Prove

```bash
uv tool install --python 3.13 "git+${PUBLIC_GIT_URL}@${TAG}#subdirectory=scripts/dot_bridge"
dot_bridge post-install --dry-run
```

Require exit zero from installation and preview. Verify the selected revision, repeat setup, eight
tools, doctor and removal. Record missing sign-in separately. Refresh cloud content, gateways and
skills before local, remote and independent client trials.

## Result for 0.1.0

`dot-bridge-v0.1.0` installed from the public tag in an empty container on the VPS, with no checkout
mount and no warm cache. The container was then disconnected from all networks. The MCP server
answered `initialize` and listed the eight agent tools. The host's protected paths did not change.
The first run failed only because the check script did not create `CODEX_HOME`; the rerun passed.

```text
tools/list 8 ['agent_adopt', 'agent_capabilities', 'agent_close', 'agent_list', 'agent_result', 'agent_send', 'agent_spawn', 'agent_wait']
host: protected paths unchanged
PASS dot-bridge-v0.1.0
```

### Result for 0.2.0

MEASURED 2026-12-27 from the public tag in a new container with no host mount. The container was
disconnected from all networks before the MCP check. A Windows install of the same tag passed too.
This covers the install, the version and tag, the setup preview and the tool list. It does not cover
a repeated setup, doctor or removal, which is what is left.

```text
0.2.0 (tool, dot-bridge-v0.2.0)
post-install --dry-run exit 0
bootstrap install.sh --ref dot-bridge-v0.2.0 --dry-run exit 0 (informational)
tools/list 8 ['bridge_capabilities', 'worker_adopt', 'worker_close', 'worker_list', 'worker_result', 'worker_send', 'worker_spawn', 'worker_wait']
initialize OK, tools/list 8 tools
old tool set refused with the new name
host: protected paths unchanged
PASS dot-bridge-v0.2.0
```

## TOOL-82. Report partial batches and guard exports, close and cold uploads (QA2fix)

**Source** the second blind client trial, 2026-12-15.
**Category** tooling, **Priority** P0, **Effort** L, **Status** done

---

## Problem

A mixed batch can report success after a timeout. An export can save an old answer or omit a file.
A closed worker can accept another turn. An upload can fail while a new container starts.

## Premise

The trial reproduced all five failures. The upload succeeded once the container was ready.

## Approach

Use the same member evidence for wait, replay and result in `agents.py:602`. Pin the generation
and completion. Check the entire manifest before any write. Guard unread results at close in
`agents.py:4074`. Probe the verified target within the staging deadline.

## Consumers

None in [the consumer register](../docs/consumers.md). The work concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_qa2_fix.py
```

Require exit zero. Check both wait orders, stale exports, malformed file blocks, close races and cold staging.

---

## Closing

**Closed 2026-12-15T10:45:38Z.** Mixed batches report `partial_failure`. Pending work blocks unpinned saves.
Malformed file blocks invalidate the manifest before writes. Close protects unread results and refuses later sends.

A live retry, wait and roster agreed on the timeout and draft. The stale save failed as expected.
A cold offline upload matched all 705 bytes and the digest. The workers closed and the container stopped.

```text
25 passed in 13.69s
```

## TOOL-83. Review the integrated bridge twice per scope

**Source** the operator and the integration review plan, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Each package passed its own checks. A shared route can still lose a guard or apply a retry twice.

## Premise

The earlier paired reviews shared only eight findings in each scope. `TOOL-66` records the merged defects.
Read the new routes in `routes.py:32` and the retry boundary in `replay.py:117`.

## Approach

Use two independent reviews of the same committed revision for each of three scopes.
Cover recovery and worker control, media and cloud transfers, and routing, accounts and credentials.
Trace callers through each boundary. Challenge the guards and check the published claims.
Reproduce each finding, merge duplicates and test each repair before release.

## Consumers

None in [the consumer register](../docs/consumers.md). The work concerns bridge and profile clients.

## Prove

```powershell
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Require exit zero and six independent reports. Match each finding to evidence and a disposition.
Rerun the affected suites and the full gate after repairs. A green gate alone cannot close the review.

---

## Closing

**Closed 2026-12-15T12:32:30Z.** Six independent reviews (two per scope) reported 68 findings, merged into 49 review items.
With 11 queued additions, triage recorded 60 dispositions: 57 confirmed, two plausible and one rejected.
Seven packages fixed them, each with a failing test first (`tests/test_r17_p1.py` to `tests/test_r17_p7.py`).

The critical items are fixed. Count and origin-form checks admit no worker without authentication (`G1`).
Remote MCP uses HTTPS through SSH with a private per-target CA (`R1`). Principal digests scope worker custody (`A01`).
The first selection pins the account for every send, refresh and WebSocket path (`T1`). An unconfirmed submission
now reattaches, replays or clears from the turn listing. Ambiguity returns 503 with `Retry-After` and a versioned
resolve command, never a permanent 409. A scratch gateway completed 25 tool requests across a restart.

```text
3030 passed, 16 skipped (two full runs, six parallel shards each)
```

## TOOL-84. Restore proxy and certificate settings in managed SSH sessions

**Source** the blind VM trial and the SSH proxy finding, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** M, **Status** open

---

## Problem

An online worker appears offline over SSH. Some clients reject the proxy certificate even after HTTPS works.

## Premise

The live shell lacked the proxy settings of the initial process. A manual shell change restored HTTPS
and a remote Git query. Clients with private trust stores still needed the system certificate bundle.
Round 17 (`M8`) added a private, idempotent proxy helper that join, rejoin and `env start --proxy` install.
Offline tests cover literal values, a missing CA and startup files. A policy preview cannot prove SSH connectivity.
The fresh join, rejoin, replacement and offline checks remain open.

## Approach

Exercise the existing helper in `tailnet_worker.py` after `TOOL-85`.
Use an API access token or OAuth client on the operator host. Check the trust bundle without printing credentials. Cover login shells and commands that run before the interactive shell check.
Repeat after replacement. Preserve offline policy and certificate checks. Never print environment values.

## Consumers

None in [the consumer register](../docs/consumers.md). The work concerns bridge and profile clients.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_tailnet_worker.py tests/test_tailnet_hardening.py tests/test_r17_p4.py
```

Require exit zero. On a fresh online worker, check HTTPS, a Git query and a package fetch through SSH.
Repeat after a second join and replacement. Confirm that an offline worker still refuses network access.

### Verification, 2026-12-28

The helper is `PROXY_SHELL` in `tailnet_worker.py`, and `env start --proxy` is in 0.2.0.
`tests/test_r17_p4.py::test_m8_standalone_proxy` passed. No record through 0.2.0 shows the live
checks on a fresh worker, a second join or a replacement.

## TOOL-85. Refresh and verify the named cloud worker configuration

**Source** the cloud lifetime study and keeper trial, 2026-12-15.
**Category** tooling, **Priority** P1, **Effort** S, **Status** open

---

## Problem

A base worker can pass a smoke test without exercising the named snapshot that managed workers request.

## Premise

MEASURED 2026-12-15 UTC, the keeper trial selected the base image on a stale configuration.
MEASURED 2026-12-16 UTC, `cloudenv verify` and `env start` returned a ready named selection,
`fallback=false`, with Go, Rust and CMake. An update published and a repeat returned `updated=false`.
See `.tmp/t57/loop/VMKEEP-done.md` and `.tmp/t57/verify16/IV2-result.md`, cases 109 and 110.
Neither sample certifies the installed 0.1.7 fingerprint, the full tool list and cleanup together.

## Approach

Use the intended profile. Compare the `content_current` field that `cloud_worker_env.py` reports, under
`scripts/dot_bridge/src/dot_bridge/`. Review custom settings before accepting an update.
Wait for publication, verify the named selection, then check the build lease separately.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
dot_bridge configuration update
dot_bridge configuration verify
```

Require exit zero, `publication_pending=false` and current content. Start a fresh named worker without fallback.
Check `pip`, `pytest`, `cmake`, `node` and `uv` individually, upload and verify a file, stop and verify cleanup.

### Verification, 2026-12-28

No sample on 0.2.0 certifies the named configuration, its tool list and cleanup together.

MEASURED 2026-12-28 on a Windows install that was first made with 0.1.15 and upgraded to 0.2.0 with
`dot_bridge update`: `dot_bridge configuration update` is refused as an unknown command. The launcher
parses a command line that holds the word `update` with the first installed program
(`release_layout.forward`). Run the Prove commands on an installation where they are not refused.

## TOOL-86. Package the managed VM keeper and verify recovery

**Source** the operator and the managed VM recovery experiment, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** L, **Status** done

---

## Problem

Recovery of a lost managed environment depends on a local prototype outside the installed package.

## Premise

MEASURED 2026-12-15 UTC, `.tmp/t57/loop/VMKEEP-done.md`, heartbeat, Fork, archive and restore.
The first join missed ping and a heartbeat. The retry detected controlled deletion 189.16 s from submission,
waited 180 s for the slot and restored two chunks. The replacement reused the network name and matched
the SHA-256 of a random 5 MiB marker. Three forks added zero model turns. Twelve offline checks passed.
Test natural expiry with an uninterrupted hold and compare metering separately.

## Approach

Package the heartbeat, cooldown, status, retention, restore and stop logic in `.tmp/t57/vmkeeper/keeper.py`.
Use the managed environment lifecycle and `env_access.py:2161` for collection. Keep the host awake.
Verify checkpoint copies during work and before lease loss. Require verified cleanup before replacement.
Verify files independently of best-effort package replay. Preserve command, file and relay routes.
Keep the on-demand workspace separate. D9 covers durable jobs, rolling exports and restart reattachment.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_vm_keeper.py
```

Add the named suite with the package. Require exit zero. In an isolated install, simulate loss,
check the replacement checksum and show that uncertain cleanup blocks a second start.
Stop and verify the lease and joined device are gone.

### Verification, 2026-12-28

READ on the 0.2.0 release, `74439f05`. Compute leases now have their own timer, renewal until a named
time (`compute keep`), output checkpoints (`compute checkpoint`), `compute repair` for the bridge's own
programs, and they tell a platform restart from a replacement. They do not start a replacement or restore
the checkpoint into it, and `tests/test_vm_keeper.py` does not exist. That replacement and restore
with its suite was never built.

### Result, 2026-12-28: superseded by compute leases

The operator closed this entry as superseded on 2026-12-28. Leased machines of 0.2.0 do the work that the keeper
was planned for: the lease timer renews, copies outputs, repairs and notes a restart. The keeper is not packaged.
NOT delivered: a replacement that starts by itself with the checkpoint restored into it. The command under Prove
cannot run, because its suite does not exist. In its place these seven files ran on `dot-bridge-v0.2.0`, on Linux:

```text
test_lease_repair test_steady_start test_lease_autostart test_lease_locks
test_checkpoint_guest test_compute_guest_recovery test_leases_beside_gateway
TOTAL first pass: tests=412 passed=411 failed=0 errors=0 skipped=1
RESULT GREEN 74439f05
```

## TOOL-87. Repeat the blind MCP client trial on the reviewed build (round 3)

**Source** the operator and the second blind trial, 2026-12-15.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

No release has a recorded score of at least 9/10 on every track, and 0.2.0 has no score. Release
acceptance requires that independently on each track.

## Premise

MEASURED in blind MCP trials using `agent_spawn`, `agent_wait`, `agent_result` and cleanup.
Scores below are out of ten. Read `.tmp/t57/release/qaN/REPORT.md` for each rubric round and
`.tmp/polaris-qaN/REPORT.md` for the operator round. The second rubric uses Claude Code with Opus.
The operator evaluates unattended delegation with the app's installed guidance.

| UTC date | Release | Codex round and score | Opus round and score | Operator round and score |
| --- | --- | --- | --- | --- |
| 2026-12-15 | 0.1.0 | round 3, 6.0 capped (6.3 weighted) | n/a | round 2, 6 |
| 2026-12-15 | 0.1.1 | round 4, 8.7 | round 5, 8.7 | round 3, 4 |
| 2026-12-16 | 0.1.2 | round 6, 8.9 | round 7, 9.7 | round 4, 6 |
| 2026-12-16 | 0.1.3 | round 8, 6.0 capped (9.5 weighted) | round 9, 9.3 | round 5, 6, exclusive stress 5 |
| 2026-12-16 | 0.1.4 | round 10, 10.0 | round 11, 9.8 | round 6, 6 |
| 2026-12-16 | 0.1.5 | round 12, 10.0 | round 13, 6.0 capped (8.9 weighted) | round 7, 5 |
| 2026-12-16 | 0.1.6 | round 14, 9.8 | round 15, 9.5 | round 8, 7 |

Round 3 checks the final newline, shared circuit faults and worker context disclosure.
Round 8 catches PNG extraction that saves encoded text. Keep the cap and the weighted score distinct.

## Approach

Use the published 0.2.0 MCP server. Give Codex CLI and Claude Code separate
blind workspaces. Preserve the provider. Isolate project guidance and skills for the rubric trials.
The operator's own agent scores in its own app. Follow each guide's limits and record
unaided actions, scores, evidence and cleanup separately. Restore any test-only changes even on failure.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
dot_bridge acceptance --profile NAME --clients mcp --live
```

Use the selected test profile (`acceptance.py:1200`). Require exit zero and all three independent reports.
Test mixed batches, keyed retries, progress, question and reply, interrupt, malformed output, image and cold upload.
Kill a disposable owner during acquisition and active work. Check lost replies, stale saves, competing claims,
redelivery, orphan release and close against disk and worker state before retry. Fix failures and rescore
until all three meet the threshold on one release.

### Verification, 2026-12-28

The table in the premise stops at 0.1.6. The later reports, read on this date:

| Release | Codex score | Opus score | Operator score |
| --- | --- | --- | --- |
| 0.1.7 | 6.0 | 8.0 | 6 |
| 0.1.8 | 6.0 | 8.7 | 6 |
| 0.1.9 | 8.6 | 8.4 | 8 |
| 0.1.10 | 9.8 | none found | 7 |
| 0.1.11 | 9.7 | 8.6 | 7 |
| 0.1.12 | 9.6 | 8.6 | none found |
| 0.1.13 | 9.9 | none found | none found |

A CLI audit scored 0.1.10 at 7.8/10 and a blind trial scored 0.1.18 at 7.7/10. No round of 0.2.0 is
recorded. The tool names in the premise are those before 0.2.0 (`agent_*` is now `worker_*`).

## TOOL-88. Fix the first external user's reports and the round 3 to 5 findings

**Source** GitHub issues 51 to 64 (the first external user, 2026-12-15) and blind rounds 3, 4 and 5.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

Issues 51 to 64 cover interrupted batches, misleading settings and setup failures.
The 0.1.1 operator score is 4/10 against 8.7 on each rubric (`TOOL-87`).

## Premise

The 0.1.1 failure case counts intentional stream closure against circuit health.
Three completions can block a follow-up. Separate preview and install paths also disagree.

## Approach

- Exclude intentional closure, cancellation and deadlines from circuit faults. Wait within budget.
- Isolate fork errors per member. Settle only a unique unclaimed candidate using the fork ledger.
- Align status, member actions, error flags, phase and latency. Compare requested and confirmed settings.
- Share backend classification, install planning and CLI resolution. Generate counts and minimum versions from code.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero, the issue regressions passing and documentation coverage at 100%.
Release counts below come from the named commit's test record.

## Closing

**Closed 2026-12-16T01:23:38Z.** `01d1ab7`, `dot-bridge-v0.1.2`.
MEASURED release suite in six groups, per the commit's test record.

```text
3166 passed and 16 skipped
```

## TOOL-89. Fix the 0.1.2 review and trial findings and GitHub issues 65 to 69

**Source** two reviews of 0.1.2 (121 findings), blind rounds 6 and 7, the operator's real-user trial and GitHub issues 65 to 69, 2026-12-16.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

GitHub issues 65 to 69 include a Windows crash during a TLS read and a lost draft receipt.
MEASURED 2026-12-16, two reviews count 121 findings (`6c743f0`). See `TOOL-87` for the 0.1.2 trials.

## Premise

Closing a stream on a different thread races the active reader. Inconsistent ownership
and delivery checks also make wait, result, list and replay disagree.

## Approach

- Signal stop to the reader. Only that reader closes HTTP and TLS resources.
- Require evidence of ownership for fork and lease cleanup. Preserve available outputs on incomplete delivery.
- Share error and pending-work semantics across reads and replay. Mark newer pending work on unpinned reads.
- Resolve the CLI once, forward defined settings, label the provider and expose observed quota state.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero, the issue regressions passing and documentation coverage at 100%.
Release counts below come from the named commit's test record.

## Closing

**Closed 2026-12-16T03:31:23Z.** `6c743f0` supplies the bridge in `dot-bridge-v0.1.3`.
MEASURED release suite per the implementation commit.

```text
3563 passed and 15 skipped
```

## TOOL-90. Fix the 0.1.3 trial findings and accept the credentials external users have

**Source** blind rounds 8 and 9, the operator's real-user trial and its adversarial pass on 0.1.3, the dot-wrapper recon, and operator feedback on tailnet credentials, 2026-12-16.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

The 0.1.3 PNG trial saves encoded text as an image. A failed draft can overwrite a file,
and advice can cross turns or recommend repeating an uncertain submission. See `TOOL-87`.

## Premise

An extension cannot establish the format of bytes. Retry safety depends on evidence for the
selected turn. A user with an API access credential needs a supported tailnet setup path.

## Approach

- Decode base64 fences and validate known binary signatures before writing.
- Derive retry guidance from admission evidence and pin the selected turn. Keep verbose diagnostics optional.
- Start the execution budget at admission. Bind connect to the expected thread.
- Accept the API and OAuth options. Validate the tag change and require `--yes` and a matching ETag.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero, the issue regressions passing and documentation coverage at 100%.
Release counts below come from the named commit's test record.

## Closing

**Closed 2026-12-16T06:26:32Z.** `c6ecd15`, `dot-bridge-v0.1.4`.
MEASURED 2026-12-16, `tailnet setup --dry-run` reported kind and readiness without applying a change.
MEASURED release suite per the same commit.

```text
3808 passed and 15 skipped
```

## TOOL-91. Survive owner loss, reconcile uncertain submissions and add opt-in headless Local Work

**Source** the operator's owner-loss stress trial on 0.1.4, a live gateway stall, GitHub issues 54, 63 and 69, and the operator's decision on headless Local Work, 2026-12-16.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

The 0.1.4 owner-loss trial scores 6/10 (`TOOL-87`). An interrupted client can lose collection state,
hold a fork slot or leave gateway retries waiting for a manual admission decision.

## Premise

MEASURED 2026-12-16, `env gc` released a 10,078 s reservation with all six ownership checks satisfied
and managed preflight reported ready. See `f531866` and `.tmp/t57/fix21/last-K3r150142.md`.
A process number or an empty reply alone cannot establish ownership or safe replay.

## Approach

- Persist submission evidence. Adopt and recover the exact turn, follow active work and retry only proven non-admission.
- Persist delivery separately from the one atomic claim across sessions. Check orphan ownership including legacy leases.
- Reconcile on retry and expose `replay status` and `replay resolve`. Separate `queue_timeout_s` from execution,
  and check `exec_ready` and `inputs_ready`.
- Release pending setup leases, probe Windows executables and reconcile lost draft creation replies.
- Require a working Linux sandbox for opt-in `computer` registration, serving and attachment. Preserve Desktop attachment.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

Require exit zero, the issue regressions passing and documentation coverage at 100%.
Release counts below come from the named commit's test record.

```powershell
uv run --directory scripts/dot_bridge --frozen --offline --no-sync python -I -B -m pytest -p no:cacheprovider -o addopts="" -q tests/test_fix20_g1.py tests/test_fix20_g2a.py tests/test_fix20_g2b.py tests/test_fix20_g3.py tests/test_fix20_g4.py tests/test_fix20_g5.py tests/test_fix20_g6.py
```

## Closing

**Closed 2026-12-16T09:59:15Z.** `f531866`, `dot-bridge-v0.1.5`. MEASURED release suite per commit,
4,017 passed and 15 skipped. MEASURED 2026-12-17 via `gh issue list --state closed`,
54, 63 and 69 each show a 2026-12-16 UTC close. Case 54 uses offline
pending-lease fixtures in `.tmp/t57/verify16/IV1-result.md`. Cases 63 and 69 have 0.1.5 verification
in `.tmp/t57/issues/verify/`. The three 0.1.5 scores belong to `TOOL-87`.

MEASURED 2026-12-17, the focused command above on the Windows checkout exited zero.

```text
243 passed in 32.10s
```

The manual Linux executor check and fake CLI cases do not certify the installed `computer` path.
`TOOL-58` carries live Linux and Desktop acceptance. `TOOL-55` carries D9 recovery. Compute leases replaced `TOOL-86`.

## TOOL-92. Integrate worker recovery, gateway, client and usage fixes for 0.1.6

**Source** the operator, blind trials on 0.1.5, gateway stalls and client reports, 2026-12-16.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

The owner-loss case needs the answer and its files across processes. Batch reads can hide a sibling.
Gateway clients need one next action for a quiet stream or a lost reply.

## Premise

MEASURED 2026-12-16, `UpdateConfig` alone, 0/3 workers and 0/4 gateway turns followed the rule.
Message delivery, 3/3 workers and 5/5 gateway turns. See `.tmp/t57/FACTS.md` and `fix25/`.
MEASURED 2026-12-16, `ListItems` recovered 208 items in three pages for a 205-call turn
(`.tmp/t57/net/OQ1-report.md` section 1). The live sample covers the long-history path.

## Approach

- Include instructions in the message and track delivery. Compare each stream item to its own saved item.
- Save output by generation, member and turn. Recheck under the export lock, preserve claims and collect
  from a running container on reader loss. Check outstanding files at close and read all history pages.
- Reconcile quiet turns, join matching requests and bound tool replay. Separate replay from billed work.
- Check installer, ownership, approval and cleanup independently. Verify the gateway listener and Fleet consent.
- Support Messages client setup. Report activity, usage gaps and refusals. Preserve profile on pagination.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```bash
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -p no:cacheprovider -o addopts="" -q
uv run --directory scripts/dot_bridge --frozen --no-sync python -I -B -m dot_bridge.docs --check
uv run --directory scripts/dot_bridge --frozen --no-sync pytest -q tests -k fix23_h
uv run --directory scripts/dot_bridge --frozen --no-sync ruff check src tests
uv run --directory scripts/dot_bridge --frozen --no-sync ruff format --check src tests
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Require exit zero. Assert no second submission on uncertain delivery, stable member reads, preserved
outputs and complete pagination. The five H suites cover offline regressions.

## Closing

**Closed 2026-12-16T19:10:33Z.** `6325131`, `dot-bridge-v0.1.6`. The release commit records
70 findings in two reviews plus a third instruction review. MEASURED 2026-12-16,
`.tmp/t57/release/v016/smoke/managed_smoke.py --kill`, three files (3 MB) recovered.
The release record also reports four ordinary sessions without errors (unverified separately).
Release suite `.tmp/t57/release/v016/suite/g0.log` through `g2.log`, all exit zero.
See also `TOOL-87` for scores and `TOOL-85` for snapshot acceptance.

```bash
git rev-parse --short "dot-bridge-v0.1.6^{}"
```

```text
6325131
1674 passed, 6 skipped in 459.35s (0:07:39)
1498 passed, 9 skipped in 331.68s (0:05:31)
1920 passed in 672.54s (0:11:12)
```

## TOOL-93. Integrate assignment controls, file delivery and gateway recovery for 0.1.7

**Source** the trials on 0.1.6, the reviews and GitHub issues 71 to 138, 2026-12-17.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

The operator's 0.1.6 score is 7/10. A successful answer can hide missing files, a batch can expose
the wrong inputs, and a quiet gateway continuation can end in repeated HTTP 409 responses.
Operators need to distinguish a typed refusal, a retry estimate and actual usage.

## Premise

- MEASURED 2026-12-16, managed `cat` returned 1 MiB intact and lost the middle at 1,048,577 bytes.
  See `.tmp/t57/audit/X4-report.md` section 1 and `net/OQ1-report.md` section 5.
- MEASURED 2026-12-17, `agent_spawn`, `agent_send`, `WriteFile` and `ExecuteCommand`,
  first running observation to marker 8.755 s for 15 files and 4.784 s for 32 follow-up files.
  Both hash checks passed. One `agent_send` after 130 s idle recovered 10,015 characters via
  `Attach`, `ListTurns` and `ListItems`. See `.tmp/t57/fix27/M1-result.md`.
- MEASURED 2026-12-17, `InterruptTurn` and `ListTurns` confirmed one interruption in a direct
  batch of three. Both peers and the replacement finished (`.tmp/t57/fix27/M2-result.md`).
- MEASURED 2026-12-17, `AddUserMessage` returned STARTED. `Attach` gave a typed usage refusal
  with a 10:00 AM clock. Immediate `ListTurns` showed progress, settled history the same failure.
  GET room messages showed `orbit_daily_limit` in metadata. See `.tmp/t57/fix29/DET-result.md`.
  ASSUMED UTC at minute precision. Test across dates and locales with same-user turns bracketing
  the displayed time. Treat enforcement scope separately from the observed refusal.
- MEASURED 2026-12-17 offline, four `agent_wait(include_text=false)` completions, 1,400 JSON
  characters in the first fixture and 1,948 including pinned advice (`.tmp/t57/integ27/INT3-result.md`).
  MEASURED 2026-12-17, `usage` with copied data, 49.5% unassigned on the 0.1.6 display and
  33.1% on the 0.1.7 replay (`.tmp/t57/fix30/U1-result.md`). Inference is separate from recorded attribution.

## Approach

**Workers and delivery**

- MEASURED 2026-12-17, gateway coding trials in the 0.1.7 release notes, 2 of 16 sessions
  on 0.1.6 and 0 of 36 on 0.1.7 stopped at the computer attachment message. These are release
  samples. Check task execution directly in the blind trials.

- Share top-level files and scope `assignments[].files` to each recipient. Show `assignment_files`.
  Interrupt or close a direct member independently. Require `name_free=true` for reuse. Keep managed
  and room stops batch-wide. Expose member turn numbering, slot-only checks and sampled fork costs.
- Group eligible uploads of at least three inputs up to 4 MiB each. Verify the marker and distinguish
  `input_route`, worker route and `inputs_used`. Name the failed media budget, including the bridge's
  40 pages per PDF and 40 total converted parts. Give staging up to 210 s separately and expose
  `staging_ms`, `turn_deadline` and `time_left_s`.
- Reconcile a failed start once. Wait for a matching running turn, retry only proven non-admission,
  or inspect once and stop. Reattach within the original deadline. Preserve instructions across
  tool replies and compare message identity across pages. Use one `advice.py:10` decision table.
- Recover answers and files by member and turn. Keep collection pending. Declare text outputs,
  check conflicts, `@input`, missing and unchanged files and `require_fresh`. Recheck late files at
  close. Offer scoped abandonment explicitly. Distinguish `first`, same-session `reread` and
  cross-session `redelivered`. Keep the exclusive claim separate. Offer compact waits and verbose
  details, paged visible threads and disk-only exports with `inline_artifacts=false`.

**Limits, pools and usage**

- Read `USAGE_LIMIT_EXCEEDED` from trusted stream and history errors. Ignore quoted tool text.
  Persist the inferred reset and its source. Block new work until then, allow one forced attempt
  and show the state in capabilities, quota, doctor and gateway status. ASSUMED local backoff
  without a clock is 10, 20, 40 then 60 minutes with a single probe.
- Require explicit same-workspace and history consent for the Business gateway pool. Skip limited
  members for eligible new work. Transfer portable history only within consent. Preserve pins,
  never replay started work and never invoke sharing endpoints. MCP pool selection belongs to `TOOL-94`.
- `stats`, `analytics` and `usage` share the report, retained JSON fields and plain table.
  Read rotated segments for the requested window or state the actual range. Mark gaps and inferred
  gateway matches. Include daily tokens, value, models, credit pools, failures and limit state.

**Gateway, cloud and install**

- Key retries from the first request. Keep independent unkeyed requests separate except eligible
  live hedges. For a quiet started tool continuation retain the binding, check scoped history and wait
  up to 45 s inside the deadline. Return the answer once. Empty history alone does not justify a resend.
- Preserve Windows home settings on cold start. Omit default settings and name ignored settings.
  Expose queue timings, opted-in diagnostic labels and recommended Claude aliases.
- Check installer identity, prompt for recognized cloud upgrades, preserve custom choices, show
  prior cleanup and recheck the original lease. Reuse valid attachments and offer Docker diagnostics.
  Guard in-use Windows upgrades with exit 12. Retain guidance opt-out, selective backup pruning,
  optional-client wire checks and generated manual, skill and contract checks.

## Consumers

See [Bridge installation](../docs/consumers.md). Check the tagged package and profile clients.
The register lists no separate fetched script for this entry.

## Prove

```powershell
uv run --directory scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
uv run --directory scripts/dot_bridge --frozen --offline --no-sync pytest -p no:cacheprovider -o addopts="" -q
pwsh -NoProfile -File scripts/common/check-gate.ps1
gh release view dot-bridge-v0.1.7 -R Azathothas/ToolKit --json publishedAt --jq .publishedAt
```

Require exit zero. Check partial exports across owner loss, the 409 fixture in `test_fix22_g4.py`,
`test_advice_simulation.py`, the fix26, fix27 and fix29 cases and `test_usage_report.py`.
Repeat the independent release trials under `TOOL-87`.

## Closing

**Closed 2026-12-17T08:26:49Z.** `36ce790`, `dot-bridge-v0.1.7`.
MEASURED 2026-12-17, `.tmp/t57/release/v017/suite/`, 197 test files. `final2.log` reports
two failures in group 0. The full `g0-rerun.log` plus `g1.log` and `g2.log` give
5,448 passed and 26 skipped, each exit zero. `gate-final.log` covers the release checkout.
MEASURED 2026-12-17, `gh release view`, published UTC below.

```text
1623 passed, 7 skipped in 450.67s (0:07:30)
2047 passed, 8 skipped in 569.54s (0:09:29)
1778 passed, 11 skipped in 554.04s (0:09:14)
VERDICT: the tree agrees with itself.
2026-12-17T08:26:49Z
```

## TOOL-94. Local Dot workers that run inside the bridge, reached by official MCP and ACP only, with a live viewer

**Source** The operator, 2026-12-17, "refine the design and lock it".
**Category** tooling, **Priority** P2, **Effort** XL, **Status** open

---

## Problem

A parent spends calls waiting for several reviews and reading repeated status. A user needs to see
what each worker is doing without feeding a transcript back to the parent. Local edits need a visible
grant, evidence of the files tested and a way to recover the result if a client dies during a write.

## Premise

READ `scripts/dot_bridge/src/dot_bridge/agent_spec.py:43 to 48` at `36ce790`, four assignments,
eight running workers per session, 30 s default wait and 120 s configured ceiling. These are bridge settings.
Local evidence below is relative to `.tmp/t57/`. The build reference is
`plan/DESIGN-0.2.0-local-workers.md` (D), locked 2026-12-17. The decisions and tests here stand on their own.

- MEASURED offline 2026-12-17, D lines 33 to 55. Synthetic simultaneous 145 s reviews use one
  `agent_spawn` and five shared `agent_wait` calls. Count compact name and arguments plus returned
  text once or structured data once, ASCII o200k_base (`plan/rf/RF2/probe.py` lines 20 to 37).
  Exclude discovery, wire framing, notices, reasoning, cache, repeated context and worker inference.
- MEASURED offline 2026-12-17, RF2 case 4, nine calls including five zero-time samples and a page,
  3,866 text or 4,255 structured proxy tokens (`plan/rf/RF2/summary.txt` line 14).
- MEASURED 2026-12-16, Codex CLI three-worker extraction, nine calls, 8,507 proxy tokens.
  D line 57 recount dated 2026-12-17 gives spawn, three waits and result 5,137, four shared lists
  3,370. Claude desktop, spawn, two shared waits and extraction by 19:35:03Z, six waits across
  missions, one four-turn reply 6,409 characters (`release/qa15/LIVE-NOTES.md` lines 2 to 7 and
  `REPORT.md` lines 20, 73 to 76). Shared missions do not isolate batch cost.

| Parent, 145 s to all answers | MEASURED offline baseline calls and text / structured tokens | ASSUMED calls and proxy tokens, one | ASSUMED calls and proxy tokens, four |
| --- | --- | --- | --- |
| Claude Code main and subagent | one 6 and 1,291 / 1,451, four 6 and 3,842 / 4,594 | 1 and 121 | 1 and 196 |
| Codex CLI and app | same bridge fixture | 3 and 341 | 3 and 416 |
| ACP editor alone | no matched run | 1 prompt, 0 parent calls or tokens | 1 prompt, 0 parent calls or tokens |

ASSUMED for every design budget, behavior and threshold below. For batch duration T, baseline
`1 + ceil(T/30)`, target `max(1,ceil(T/W))` including spawn. At 25/65/145 s expect 2/4/6,
Claude 1/1/1, Codex 1/2/3. Count through delivery including retries. Record actual client usage,
editor RPCs, task polls and worker cost separately. Questions, long answers and verification add calls.

Names, 2026-12-28. The measurements above were taken before 0.2.0, when the `worker_*` tools were
named `agent_*` and `bridge_capabilities` was `agent_capabilities`. The design below uses the present
names. The four limits above are unchanged in 0.2.0.

## Approach

### Submission and delivery

Paths below start at `scripts/dot_bridge/src/dot_bridge/`. Extend `McpDispatcher._agent_team`,
`AgentTeam._start` and `AgentTeam._observe`. Reuse `run_workspace_turn`, workspace schemas,
the Dot session and continuation in `worker_plane.py` and `provider_bridge.py`. Preserve Podman.
The supervisor probes capabilities, opens a binding, starts one turn and handles events, control
and exit evidence. Deduplicate by attempt, epoch, sequence, tool ID and argument hash. Reconcile
on gaps, conflicting duplicates or EOF. Never infer success from silence.

- Preserve legacy initialize, the default eight tools and omitted-environment routing.
  For MCP 2026-07-28 use `server/discover` and check capabilities per call. Advertise roots,
  profile, credits, route, fallback, model, effort and wait budget via `bridge_capabilities`.
  Verify the approved binding again before access. Use the parent's model only as the parent.
- `worker_spawn(environment="local",workspace_root=".",request_key=KEY,assignments=BRIEFS,allow_writes=false,commands=[])` accepts one to four named reviews under an approved read grant.
  Resolve the folder against one authorized physical root. Require a fresh interactive grant through
  `worker_spawn_local` for other scopes. Both use the same ledger and observer.
- Atomically subscribe with a revision recheck. Wait across processes without holding locks.
  Default `all=true`, return for settlement, blockers, cancellation or the actual deadline.
  `all=false` returns the next new completion. Replay the same pinned page on the same cursor.
  `worker_wait(handle,cursor)` continues the observation. Cancelling a wait detaches just that reader.
- Compute W from ingress, subtract response margin and respect idle, initial response, job and
  cleanup deadlines. Budget Claude local stdio for the 900 s job plus cleanup. Use 58 s on default
  Codex (60 less 2), disclose 58 s for unverified hosts and respect tighter caps. At expiry return
  phase, elapsed, liveness age, outstanding count, new results and one pinned next call.
  Reconcile stale heartbeats. Send increasing progress only with a supplied token, at most once
  per second, safe phase/count <=160 characters. Report real elapsed time during long silence.
- Use negotiated tasks only by explicit tracking policy, with the tasks extension on both ends
  and on this request, authenticated resume and destination disclosure. Otherwise use ordinary
  calls. Persist one alias per batch. Refresh `statusMessage` on every `tasks/get`, suggest 30 s
  polls, include the compact final result or error and prove cancellation before reporting it.
  A notification alone fails delivery. Use interactive forms only for non-sensitive clarification.
- Return identical facts in text and structured replies, including per-member turn, disposition,
  answer, paths, missing checks, denied or uncertain effects and coverage. Page tails through
  `worker_result(handle,member,turn,completion,offset,limit)`. Track offered ranges separately
  from explicit receipt acknowledgement. Never require a second read for a short answer.

### Rights and execution

READ Claude Code `mcp.md` lines 509 to 599, 713 to 789, 1872 to 1876 and 1898 to 1925,
Codex `mcp.md` lines 182 to 205 and 319 to 334, `plan/CLIENT-FACTS-2026-12-17.md` lines 7 to 12 and 20.
Default local Claude main can background past two minutes, a subagent waits. Codex defaults
to a 60 s tool timeout. READ ACP v1 `file-system.md` lines 17 and 44 and `terminals.md`
lines 68 to 119, 153 to 207 and 228 to 270. Test actual behavior in L1 to L7.

- Intersect operator policy outside the project, trusted parent restrictions, displayed grant
  and narrower member scope. Bind authenticated owner, profile, host, account, physical root,
  policy revision, generation, member, turn, operation digest, nonce and expiry. Recheck on every
  action, page and restart. Neither a key nor a client label grants access. Restrict local control
  to a dedicated owner session or independently authenticated session binding.
- List the new tool only on enabled interactive surfaces. Set `readOnlyHint=false`,
  `destructiveHint=true` and Boolean `_meta["anthropic/requiresUserInteraction"]=true`.
  Display recipients, project, paths, argv, duration and risk. Require verified prompt enforcement
  even on replay. Reject unattended, hidden, automatic or ambiguous consent. Consume once with
  reservation. No model approval. A new `worker_send` starts read-only with a new key. Narrowing
  data rights starts clean context. Owner loss invalidates pending approvals. Recovery needs private
  authorization, an equal or narrower grant and a new controller epoch.
- Restrict read and export to approved files. Bound `workspace_list` to 256 names and 10,000 visits,
  `workspace_read` to 256 KiB regular single-link UTF-8 text and `workspace_search` to 50 hits
  in one file. Reject aliases, traversal, metadata, private paths, streams, links and mount escapes.
  Verify identity through directory handles. For `workspace_replace` require one match and expected
  digest. For `workspace_write` create exclusively or check the preimage. Require exact `write_paths`,
  lock parent and leaf, publish atomically, sync and read back. Preserve conflicts and prior bytes.
  No delete, move, mode changes, Git mutation or automatic rollback.
- One operation at a time per member, 24 calls, 2 MiB tool text, 30 s startup inside 900 s elapsed,
  maximum 1,800 s. `workspace_exec` requires writes plus a separate single-use exact catalog argv
  assigned to one member. Reserve the full project. Revalidate executable and driver, run trusted
  code directly with private home and allowlisted environment. No shell or inherited handles.
  Host code can reach the network and files beyond cwd. Decline incompatible confinement requirements.
  Retain 12 KiB across pipes, stop at 8 MiB emitted, 60 s or remaining budget, then 3 s grace.
- Windows uses a suspended child in a non-breakaway kill-on-close Job outside the parent's Job.
  Linux requires delegated cgroup v2 or a user service and proof of empty membership. macOS uses
  launchd and process groups with independent exit proof. Quarantine uncertain trees. No lease
  expiry or acknowledgement proves exit.
- Extend `run_acp_stdio` in `acp.py` via `dot_bridge acp --local-workers`. Negotiate ACP v1 and show one plan
  per `session/prompt`. Use stable `session/update` tool IDs and diffs. Request allow-once or
  reject-once for scope and each effect. Read, recheck, write and verify via editor `fs/*`.
  Distinguish unsaved text from disk. Require matching saved bytes before testing. Use approved
  `terminal/create`, wait, kill on cancellation, collect output and release. Suspend effects on loss,
  answer a cancelled prompt once and offer supplied-text review when capabilities fall short.

### Durability and recovery

- One fenced writer per OS user over private IPC, SQLite WAL with full sync, verified migrations
  and bounded retries. Reserve account, physical project and key in one immediate transaction.
  Same intent returns original pins, changed intent conflicts. Count stopping and unresolved trees
  against four local slots per account within overall caps. Reject a conflicting batch as a unit.
  Lock overlapping physical paths across accounts and aliases. Allow disjoint files concurrently.
  Renew at 5 s, fence at 20 s. Never hold a transaction over external I/O.
- Persist reservation, claim, launch intent, acceptance, running, stopping or collection, then seal
  or unresolved state. Fence by binary, boot, process, nonce, epoch and attempt. Check stop before
  each effect. Use suspend-inclusive time and an independent watchdog. Persist tool intent and outcome.
  Preserve a healthy supervisor across client loss. Never submit again to repair lost observation.
- Flush and verify immutable answer (<=1 MiB), manifest, checks, usage and completion before releasing
  safe leases. Page the same bytes by UTF-8 offset, 4 KiB default, 32 KiB maximum. Protect unread data,
  require explicit discard for outstanding data on close, retain receipts >=7 days after acknowledgement
  and keep key tombstones. Permit targeted stop independently of delivery.
- Keep MCP and `dot_bridge local status`, `result` and `stop` plus an independent authenticated
  supervisor pipe and verified seal reader. Switch observation on typed failure, report cause and
  route. Preserve direct, managed, gateway, fork, draft, workspace, command, file, copy, tailbridge,
  control and DERP paths. Two correlated routes count as one. Verify copies outside the project on
  each edit, every 30 s while dirty and before shutdown or lease loss. Require the approved second
  destination when configured. Block destructive cleanup until copies verify.
- Separate attempted edits, observed changes and tests. Hash dirty, untracked and non-Git inputs
  before effects, around commands and following confirmed exit. Use safe scoped read-only Git only.
  Budget 10,000 entries, 64 MiB, 8 MiB per file, 10 s and 32 MiB of before-images per turn.
  Mark gaps and external changes. Require named baselines. Retain every failed exit, invalidate
  checks on drift and retest integrated bytes after the last writer with fresh caches.
- Extend `advice.decide` once. Project the same immutable revision to every surface. Priority runs
  from ended generation, peer, owner loss, draining, question or grant, unread answer, export,
  strict file recheck, keyed text repair, proven unsent, scoped abandonment, uncertain submission
  to delivered. Surface blockers before passive waits. Inspect uncertainty once then stop.
  Never repeat refused mutations or repair local writes automatically.

### Live viewer

READ `proto_app.txt` lines 2386 to 2407, 3005 to 3012, 3147 to 3167, 3354 to 3361 and
`recon-chatgpt-dot-bridge.md` lines 165 to 172 describe event shapes. ASSUMED coverage per route,
to measure in L9. Show absent fields as unobserved.

- Tap existing local, ACP, direct and managed events once. One append-only journal per worker turn
  under the same writer, isolated asynchronous WAL. Pin profile, batch, generation, member, turn,
  attempt and epoch. Sequence and deduplicate on commit, expose gaps and durable cursors. Record
  phase, deadlines, usage freshness, assistant text, explicit summaries, tools, approvals, denials,
  diffs, output tails, outcomes and inert advice. Never capture private reasoning or raw frames.
- Redact across chunks before any durable write, including WAL and logs. Drop uncertain spans on
  failure. Coalesce to 100 ms or 2 KiB. Bound offers to 256 entries or 1 MiB per producer,
  subscribers to 256 KiB, records to 8 KiB, turns to 8 MiB, profiles to 256 MiB and store to 1 GiB.
  Retain closed journals up to seven days. Shed detail first and report gaps. Never block work,
  control or required receipts on capture.
- Authorized agent pages use `worker_result(transcript=true,after,limit)` with pins and a fixed high
  water mark, 8 KiB default and 32 KiB maximum. `bridge_capabilities(stats=...)` returns aggregates <=999 bytes or
  detail <=16 KiB. Mark phase stale past 5 s and usage past 15 s. No implicit reads or acknowledgement.
- Profile operators use `dot_bridge worker-log` with one of `--worker W`, `--batch B` or `--all`,
  `--from start` or `--from now`, `--after CURSOR` and optional `--json`. Ctrl-C detaches.
  Keep raw `watch`. `--open` and `--page` use the same read-only projection on ephemeral 127.0.0.1.
  Require private OS peer checks, exact Host and Origin, single-use 128-bit pairing for 60 s on a
  trusted terminal and a memory-only 256-bit read grant. Revoke on profile change, restart, 15 min
  idle or 8 h total. Use authenticated SSE, inert text, strict CSP and no URL secrets, external assets,
  controls or remote listeners. Viewing adds zero provider requests and zero parent calls or tokens.

### Merge order

Each slice starts with a failing test. ASSUMED roughly one agent-day per slice. Module basenames
use the source directory above. Default tests live under `scripts/dot_bridge/tests/` as
`test_local_NN.py`. Use fakes at the next boundary and keep new features gated.

| Slice | Files | Failure to exercise and passing result |
| --- | --- | --- |
| [01 baseline](#local-worker-acceptance) | `tests/test_local_cost.py`, sanitized fixtures | Replay 25/65/145 s, 1/4 renders and full tail -> deterministic counts, distinguish RPCs from model calls. |
| [02 rights](#rights-and-execution) | `local_policy.py`, `agent_spec.py` | Alias, peer, narrowed send, missing scope -> deny before any file or provider call. |
| [03 reservation](#durability-and-recovery) | `local_store.py`, schema | Three processes race one key, kill before start -> one intent, original pins on restart. |
| [04 scopes](#durability-and-recovery) | `local_leases.py`, `local_store.py` | Nested aliases, two writers, expired lease -> disjoint parallelism only, no takeover. |
| [05 receipts](#durability-and-recovery) | `local_receipts.py`, `local_store.py` | Disk full and turn swap during page read -> verified old page or typed draft, no lost sibling. |
| [06 lifetime](#durability-and-recovery) | `local_supervisor.py`, `local_control.py` | Kill between reservation, claim, dispatch, effect, seal and ack -> zero duplicate effects and stop-before-start honored. |
| [07 fallback](#durability-and-recovery) | `local_control.py`, `cli.py`, `local_checkpoint.py` | Break each control route mid-job -> other reads and stops, checkpoint digest matches. |
| [08 advice](#durability-and-recovery) | `advice.py`, `local_facts.py`, `tests/test_advice_simulation.py` | Mixed lost, pending and uncertain members -> identical pinned decisions, bounded walks. |
| [09 reads](#rights-and-execution) | `workspace_path.py`, `workspace.py`, `local_files.py` | Link swap, binary, secret and overflow -> no leaked byte, allowed sibling readable. |
| [10 Dot loop](#submission-and-delivery) | `local_turn.py`, `workspace_turn.py`, `worker_plane.py`, `provider_bridge.py` | Fake adapter reorders/duplicates events -> one permitted read per ID, no success on EOF. |
| [11 observer](#submission-and-delivery) | `local_wait.py`, `agents.py` | Virtual clock, seal during subscribe, cancellation, quiet long turn -> no stale wake or 30 s reply. |
| [12 MCP inspection](#submission-and-delivery) | `mcp_stdio.py`, `agent_spec.py`, `local_view.py` | Spoofed rights, verbose tails and four short replies -> deny effects, compact budgets, real gates L1/L2. |
| [13 modern MCP](#submission-and-delivery) | `mcp_stdio.py`, `local_protocol.py` | Alternate legacy and modern metadata -> correct discovery, token and reply per request. |
| [14 tasks](#submission-and-delivery) | `local_tasks.py`, `local_protocol.py` | Missing extension, subagent, stale line, reconnect, cancel, input retry -> ordinary or one durable task, fresh get status and same terminal digest, L3. |
| [15 journal](#live-viewer) | `local_store.py`, `worker_journal.py` | Fake sanitized rows from two processes, duplicate, crash, quota and full sink -> durable ordered prefix, explicit gap, control stays responsive. |
| [16 redaction](#live-viewer) | `worker_redact.py`, `worker_journal.py` | Split and nested canaries, bad UTF-8, multiline key, raw reasoning and detector crash -> no canary in WAL, store, temp or logs. |
| [17 local capture](#live-viewer) | `local_turn.py`, `local_facts.py`, `worker_stream.py` | Interleaved calls, denied effects, stalled sink, reader death -> coalesced text, typed tools and advice, unchanged execution trace. |
| [18 agent readers](#live-viewer) | `agents.py`, `mcp_stdio.py`, `live_view.py` | Cross-owner page, active turn retry, expired cursor, stale usage -> refusal or stable page, matching stats, no ack. |
| [19 terminal](#live-viewer) | `cli.py`, `worker_log.py` | Race `--from now` and `--from start` with seal and new batch, break pipe -> exact authorized plain/JSON rows, resume without duplicates. |
| [20 page and pairing](#live-viewer) | `worker_page.py`, `worker_stream.py`, `cli.py` | Reuse code, wrong Host/Origin, script payload, revoked stream and slow browser -> deny, render inert text, bounded replay. |
| [21 direct and managed](#live-viewer) | `worker_taps.py`, `asb.py`, `dots_workers.py`, `agents.py`, `worker_plane.py` | Replay direct/managed fixtures with duplicates, absent fields and broken sink -> correct profile coverage, identical calls/results/recovery, L9. |
| [22 file evidence](#durability-and-recovery) | `local_snapshot.py`, `local_receipts.py` | Dirty/untracked, rename, revert, overflow -> stable delta or coverage gap, no inferred author. |
| [23 edits](#rights-and-execution) | `local_files.py`, `workspace.py` | Shared.ini stale digest, human save, crash after rename -> conflict or one verified write. |
| [24 approval](#rights-and-execution) | `agent_spec.py`, `mcp_stdio.py`, `local_policy.py` | Interactive approve/deny, headless and stale consent -> exactly one authorized edit or zero, L4. |
| [25 execution](#rights-and-execution) | `local_exec.py`, `workspace_exec.py` | Fake process floods pipes, changed argv and env canary -> bounded output, denied mismatch, no inherited key. |
| [26 Windows](#rights-and-execution) | `local_exec_win.py` | Nested Job, suspended start race, detached helper -> L5 or disable. |
| [27 Linux](#rights-and-execution) | `local_exec_linux.py` | Double fork, setsid, no delegation -> L5 or quarantine. |
| [28 macOS](#rights-and-execution) | `local_exec_mac.py` | launchd death and delayed grandchild -> L5 or quarantine. |
| [29 test integration](#rights-and-execution) | `local_exec.py`, `local_turn.py`, `local_snapshot.py` | Early failing command plus 64 successes, schema drift -> failure retained, fresh parent check L6. |
| [30 ACP review](#rights-and-execution) | `acp.py`, `cli.py` | v1 prompt, dirty buffer and cancel -> editor reads, updates and one terminal response. |
| [31 ACP effects](#rights-and-execution) | `acp_tools.py`, `local_policy.py` | Deny edit, stale buffer, lost terminal -> no retry, L7. |
| [32 release](#local-worker-acceptance) | `tests/test_local_recovery.py`, `tests/test_advice_simulation.py`, `README.md` | Replay matrix and break one route at a time -> L8, L9 and gate record. |

## Decision

The operator locked the design on 2026-12-17. Ship inspection first. Keep unattended writes off.

| Decision | Reason and boundary |
| --- | --- |
| Run the Dot loop in the bridge through official MCP and ACP | Parent keeps its model. Preserve Codex `use dots`. No client settings changes, model picker entries, client launch, tool borrowing, sampling or MCP roots. |
| One ordinary batch call with budgeted waits | Support Claude foreground and background use and bounded Codex waits without per-worker polling. Never require tasks, Apps, events or visible progress. |
| One journal with three readers | Humans follow work outside model context. Agent reads stay explicit. No provider polling or private pane API. |
| Separate prompted spawn | Preserve existing listings and permissions. Prompt text cannot authorize an effect. |
| Read by default, grant each command | Tests run with host authority. File scope cannot confine host code. |
| One ledger, independent control and verified copies | A lost reply cannot justify a second effect, data reroute or payer change. |
| Reserve overlapping writes and verify final bytes | Track answer, delta and test separately. No automatic merge, staging or rollback. |
| Opt in through ACP v1 | Keep ordinary ACP behavior and unsaved buffers. Never substitute disk silently. |

**Pool decision, same date.** `review22/BACKLOG-0.2.0.md` section H and `fix29/DET-result.md` change 5.
At `McpDispatcher._agent_team` and `AgentTeam._start` select a healthy explicitly consented member
before allocation for authorized principals only. Pin follow-ups, files, environment and cleanup.
Never replay after `ADMISSION_OUTCOME_STARTED`. Preserve route and credit consent. Keep history
transfer inside the bridge. Test that sharing endpoints stay out of the code and `wire.json`.

## Consumers

[Bridge installation](../docs/consumers.md) covers package and profile clients. Keep the default
MCP listing, legacy replies, existing ACP, `watch`, gateway, relay and VM paths compatible.
Check the tagged install and both parent clients with local features disabled as controls.

## Prove

### Local worker acceptance

Add the named suites with the slices. Run from the repository root.

```powershell
uv run --directory scripts/dot_bridge --frozen --offline --no-sync pytest -p no:cacheprovider -o addopts="" -q tests/test_local_cost.py tests/test_local_recovery.py tests/test_advice_simulation.py
uv run --directory scripts/dot_bridge --frozen --offline --no-sync pytest -p no:cacheprovider -o addopts="" -q
pwsh -NoProfile -File scripts/common/check-gate.ps1
```

Require exit zero, no failing cases and `the tree agrees with itself`. Exercise the following gates
with disposable projects, a dedicated bridge and real parents. Record build, client, negotiated
flags, profile, route, fallback, budget, credits, model and effort. Use barriers and observed state.
Keep missing telemetry explicit. Do not disturb a shared gateway.

| Gate | Acceptance |
| --- | --- |
| L1 delivery | Compare one and four simultaneous 145 s reviews on Claude main, real subagent, Codex CLI and app. Require all unique final markers in the parent in 1/1 or 3/3 calls respectively. Use one call at 25 s. Repeat with real reads and report actual durations. |
| L2 cost | Recount rendered requests and results against matched baseline and no-delegation control. Require less than half the baseline payload, pending <=512 B, four short answers <=1.5 KiB, exact long-tail reconstruction. |
| L3 capability | Compare ordinary and negotiated Claude tasks, omit the extension, inspect latest status and one delivered result. Cancel and reconnect. Check progress and Codex 57/59/61 s boundaries. |
| L4 grants | Deny then approve a named edit. Exercise replay, headless and automatic responses, narrower turns, forged peers and changed policy. Zero unauthorized reads, edits or children. |
| L5 exit | Interrupt launch, kill supervisor, close parent and simulate sleep on each OS with a delayed marker. Prove recovery, empty tree and no late marker or quarantine. |
| L6 bytes | Run midnight fix with exits 1,0,0, two edits to shared.ini and build during generation. Preserve dirty, ignored and staged controls, invalidate stale tests and verify final inputs. |
| L7 Zed | Read unsaved text, deny one of three writes, allow a safe terminal, cancel a delayed one. One prompt, visible updates, no parent polls or hidden disk reads. |
| L8 recovery | Cut MCP, CLI pipe, editor, gateway and checkpoint sink separately. Reconnect twice, require one edit, identical old pages, verified copies and independent stop. Run >=2,000 seeded one-to-four-member advice walks in <60 s, <=25 decisions each excluding passive time. Every `worker_list` listing <8,192 bytes. |
| L9 viewing | Two clients, local pair plus direct and managed, one profile and a negative control. Check one, batch and all on terminal and page including desktop pane. Require p95 <=1 s across >=40 events, catch-up <=5 s from reauthentication, committed markers once, explicit gaps and no split canary leakage. |

Include stale review, three-file rename, long report, malicious edit request, private registry,
sibling root and keyed recovery with a read-only explanation. Inject ten racing starts, alias roots,
partial close, name reuse, stalled drains, stale binary, process reuse, clock shifts of +/-2 h, disk full,
damaged rows, lost replies, reordered events and 600 s gateway loss either side of dispatch.
Reject duplicate submissions, lost files, unseen acknowledgements and repeated refused mutations.
Pause readers, break SSE, fill the quota and kill the viewer. Compare calls, payloads, timing and
receipts to viewing-off controls. Fail on blocked workers, synchronous sink I/O or extra model traffic.

L1 to L8, fault tests, simulator, independent routes and explicit operator opt-in are prerequisites
for any unattended edit. Only an expiring exact file grant with no pending decision qualifies.
Keep prompted work interactive. Never enable unattended raw commands. L9 gates the viewer.
Disable only a failing new feature.

---

## Closing

Open. The design is approved. 0.2.0 has none of it: no `local_*.py` module exists. Implementation,
measured host budgets and L1 to L9 remain to prove. 0.2.0 workers on registered machines are another
feature (`TOOL-111`).

## TOOL-95. Attribute every gateway token to its credit pool

**Source** The operator, 2026-12-17: "check why the usage says Not recorded".
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

`dot_bridge usage` puts a large share of tokens in the "Not recorded" credit pool. The operator's recent
usage went almost entirely through Dot and barely touched the Codex quota, yet the report shows far less
Dot than expected. MEASURED 2026-12-17 on the selected profile: 0.1.6 showed Dot about 1.2B and Not recorded
3.9B (49.5%). The 0.1.7 report code on a copy of the same data showed Dot 2.2B and Not recorded 2.5B
(33.1%), of which 2.4B had "no matching bridge record". The operator's own reading was about 850M for
Dot against 3.9B or more not recorded.

## Premise

Codex sessions that went through the gateway are recorded in their rollouts without a credit pool. The
bridge's own ledger, which knows the route, starts on 2026-12-13 on this profile, so older gateway
sessions cannot be matched. The matching rule may also miss sessions it should match. Both are
assumptions until measured.

## Approach

Read-only first: compare the rollouts with the gateway access log and the ledger by time, model and
counters, find which sessions stay unmatched and why, and find whether the ledger lost older rows.
Then record the credit pool at the gateway for every session, so later reports need no inference.

## Prove

`dot_bridge usage --by day` on the operator's profile assigns every gateway session after the fix to a
credit pool, and the unmatched remainder is named with its reason. A test with sanitized rollouts and
ledger rows covers matched, unmatched and ambiguous sessions.

---

## Closing

**Closed 2026-12-17T12:57:29Z.** MEASURED locally on 2026-12-17 with the fixed-clock offline
`run_usage` replay through 06:43:54Z (U2). Serving-profile ledgers supplied a unique
match for 13,613 responses. The unmatched rows in that sample postdate the first
ledger row. The report can resolve the matched rows from existing records.

```text
Dot                         4,660,148,849
Codex                       2,757,366,548
Gateway unassigned             33,781,783
Total                       7,451,297,180
```

The total is unchanged. Of the gateway remainder, 33,210,605 tokens have ambiguous
legacy evidence and 571,178 lack a qualifying match. See
`.tmp/t57/fix31/U2-result.md` for the replay command, matching controls and 195 passing tests.

## TOOL-96. Integrate outage recovery, self-healing state, scorer fixes and reporter fixes for 0.1.8

**Source** The operator, outage audit, three 0.1.7 scorer reports and issues #142 and #143, 2026-12-17.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

After an outage, a gateway retry can strand a conversation. Workers can ask for
an answer that was already saved, and a profile upgrade can change its MCP tool set.

## Premise

MEASURED on 2026-12-17 in the 0.1.7 gateway access logs and scorer call ledgers.
Six interrupted pooled sessions ended after retries. QA16 and QA17 each collected
files and still had to acknowledge the text to close. See the outage and QA reports
under `.tmp/t57/fix32/`.

## Approach

Extend receipt reconciliation in `replay.py`, turn delivery in `agents.py`, and
the install planner in `install_mcp.py`. Show managed and local evidence through
`recovery status`. Preserve ownership checks, existing routes and unread protection.

## Consumers

See [Bridge installation](../docs/consumers.md). Codex and Claude Code profiles use
the tagged package, generated skills and MCP tool listing. Test fresh and pinned entries.

## Prove

Run from `scripts/dot_bridge` with the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest tests/test_tool95_usage.py tests/test_mcp_privacy_defaults.py::test_default_inventory_and_explicit_full tests/test_mcp_privacy_defaults.py::test_install_explicit_tool_set tests/test_fix32_f3.py::test_preserve_claude_pin_and_override --tb=short
```

Require exit zero. Check the focused integration shards, both MCP transports and the record check before publication.

## Closing

**Closed 2026-12-17T12:57:29Z.** Assembled the 0.1.8 checkout and release recipe. Publication and independent scoring follow separately.

- MEASURED locally on 2026-12-17, generated CLI and MCP coverage and focused usage/installer checks:

```text
Bridge coverage 100%: 117 commands, 251 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 171 inputs, 238 files, 221 codes, 960 examples
24 passed in 6.40s
```

- MEASURED locally on 2026-12-17, `doc_spec.listings()`, eight tools per agents listing. Maximum JSON size was 8,171 bytes for stdio and 8,189 for HTTP.
- MEASURED locally on 2026-12-17, 195 focused files, 5,444 passed, 5 failed and 12 skipped after reruns. All five TLS failures also reproduced on unchanged 705be71: the remote setup server certificate had no authority key identifier, which Python 3.13 refuses under strict verification. `remote_mcp._prepare_tls` now adds subject and authority key identifiers and replaces an existing certificate that lacks one; `tests/test_fix32_tls_aki.py` covers strict verification, a kept trust anchor and the replacement. MEASURED locally on 2026-12-17, the five TLS cases and the new file pass.
- The 2026-12-17 G3 offline drill covers a simulated 420-second outage. The disposable live drill and release rescoring remain open. See `.tmp/t57/fix32/INT18-result.md` for shard counts and release disposition.

## TOOL-97. Integrate the 0.1.8 scorer findings for 0.1.9: delivery state, account-aware default model, attachment copies, recovery and batch advice

**Source** The operator and the QA18, QA19 and Polaris round 10 scorer reports, 2026-12-17.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

A worker listing could show that pickup was complete while normal close still
required part of an answer. An omitted model could select a recently refused
default. A client following batch advice could miss a rejected member.

## Premise

MEASURED 2026-12-17 on the installed 0.1.8 package. QA18's list and close
disagreed over 159 unread characters. QA19's exact-copy request for an attached
text file received an image error. Polaris round 10's batch retry left two
assignments unsent. Each scorer report identifies the calls for its finding.

## Approach

Use the same delivery state for list, wait, result and close in `agents.py`.
Select omitted models from account observations in `model_health.py`.
Retain admitted bytes in `retained_inputs.py`. Bind retries, page cursors
and claim verdicts to their source generation, member and turn.

## Consumers

Codex and Claude Code profiles consume the tagged package, generated guides
and eight-tool agents listing. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` with the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest tests/test_fix33_h2e.py
```

Require exit zero and all three legacy retry cases to pass. The focused
integration manifest and per-shard results are in `.tmp/t57/fix33/`.

## Closing

**Closed 2026-12-17T17:49:15Z.** Assembled 0.1.9 on main for independent rescoring.

- MEASURED locally 2026-12-17, `dot_bridge.docs --check`:

```text
Bridge coverage 100%: 117 commands, 251 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 171 inputs, 239 files, 221 codes, 960 examples
```

- MEASURED locally 2026-12-17, `doc_spec.listings()` with JSON serialization of the eight-tool agents result. All eight stdio configurations measured 8,171 bytes. The 16 HTTP configurations measured 8,117 to 8,189 bytes.
- MEASURED locally 2026-12-17, the H2e regressions pass for incomplete legacy checkpoints, original shared digests and canonical attachment paths. See `.tmp/t57/fix33/INT19-result.md` for the wider run.
- MEASURED locally 2026-12-17, 3,543 focused cases passed after reruns and 6 POSIX-only cases skipped. Two intermittent cases passed unchanged on rerun.

## TOOL-98. Integrate the 0.1.9 scorer and CLI audit findings for 0.1.10: default-model retry, file copies, recovery metadata, environment cleanup, model and compute CLI

**Source** The operator, QA20, QA21, Polaris round 11 and CLI audit round 1.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

An unattended assignment could lose its first turn to a refused default.
A file copy could fail on a retained binary input. Recovery receipts could omit
missing files, while model and compute discovery left ownership and cost unclear.

## Premise

MEASURED on the installed 0.1.9 build on 2026-12-17. QA20 recorded six
default-model failures. Polaris round 11 read an orphaned result with an empty
missing-file list. CLI audit round 1 recorded success on a double catalog
failure from a signed-out home.

## Approach

Bind substitution to durable pre-admission evidence in `agents.py`.
Retain input root and source turn in `retained_inputs.py`. Use the journal
and reservation together when releasing a stopped environment. Render model
and compute commands from the profile's discovery and ownership records.

## Consumers

The tagged CLI, Codex and Claude Code MCP clients, and generated profile guides
consume these contracts. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest tests/test_fix34_h3f.py
```

Require exit zero and all six root-provenance cases to pass.

## Closing

**Closed 2026-12-17T20:45:20Z.** Assembled the 0.1.10 candidate for rescoring.

- MEASURED locally on 2026-12-17 with the generated documentation check.

```text
Bridge coverage 100%: 121 commands, 254 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 171 inputs, 239 files, 223 codes, 970 examples
```

- MEASURED locally on 2026-12-17 with `doc_spec.listings()`. The eight-tool result measured 8,173 bytes for all eight stdio variants and 8,111 to 8,191 bytes for sixteen HTTP variants.
- The focused integration manifest, shard results and release disposition are recorded in `.tmp/t57/fix34/INT110-result.md`.
- MEASURED locally on 2026-12-17, the six test shards reached 5,280 unique passes after reruns, with seven POSIX skips. The latest review holds publication for the remaining CLI and inventory findings.

## TOOL-99. Integrate the 0.1.10 scorer and CLI audit findings for 0.1.11: executable next calls, model-selection provenance, adopter reads, account default model, models defaults validation, compute coverage, pool and config lists, tools/list headroom

**Source** The operator, QA22, Polaris round 12, CLI audit round 2 and the H3e/f and H4 reviews.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

A client recovering an unsent assignment could receive a retry without the
original arguments. Later receipts could lose the reason for selecting a
different model. The CLI accepted an invented default and could describe
an offline inventory as complete.

## Premise

MEASURED on the 0.1.10 install on 2026-12-17 UTC. Polaris round 12 followed
recovery calls and had to reinsert original inputs. CLI round 2 wrote and read
back an invented default that worker admission rejected.

## Approach

Bound retry arguments in `advice.py` and publish the replay or required inputs
through the serving MCP schema. Preserve turn-specific model selection in
`agents.py` and evaluate account refusals in `model_health.py`. Use the
catalog in `model_cli.py` for defaults validation and the profile's ownership
records in `owned_compute.py` for inventory coverage.

## Consumers

The tagged CLI, Codex and Claude Code MCP clients, and the generated profile
guides consume these contracts. Clients executing recovery advice must handle
both literal calls and templates. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_fix35_h4.py tests/test_fix35_h4b.py tests/test_fix35_h4c.py
```

Require exit zero, complete documentation coverage and passing recovery,
selection, inventory and discovery regressions.

## Closing

**Closed 2026-12-17T23:38:22Z.** Assembled the 0.1.11 checkout for release and rescoring.

- MEASURED locally on 2026-12-18 (Kathmandu) with the documentation check.

```text
Bridge coverage 100%: 123 commands, 254 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 171 inputs, 239 files, 223 codes, 976 examples
```

- MEASURED locally on 2026-12-18 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,020 bytes. Sixteen HTTP results measured 7,992 to 8,039 bytes.
- MEASURED locally on 2026-12-18 with the three H4 regression files.

```text
57 passed in 23.99s
```

- The integration manifests, pytest counts and release disposition are in `.tmp/t57/fix35/INT111-result.md`.

## TOOL-100. Integrate the 0.1.11 scorer findings for 0.1.12: ordered replay of every accepted request, queue-time model selection, effective outcomes, recovery reads, compact replies with decision fields, fork capacity, export acknowledgement and batch labels

**Source** The operator, QA24, QA25, Polaris round 13 and the H7 reviews.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

When an owner exited before admission, recovery could replay the spawn and
report delivery complete while an accepted send never ran. An omitted-model
turn could change its substitute between queueing and admission. Compact
replies used most of a client's context for four workers.

## Premise

MEASURED on the 0.1.11 install on 2026-12-18 UTC. Polaris round 13 lost a
queued follow-up after an owner kill. The blind Opus round measured an
18.5k-character compact listing for four workers.

## Approach

Persist every accepted operation with a durable identity in `agents.py` and
carry the ordered set through adoption in `rescue.py`. Pin the selection at
queue time and recheck refusals at admission. Build compact text from an
explicit list of decision fields in `mcp_stdio.py`.

## Consumers

The tagged CLI, Codex and Claude Code MCP clients, and the generated profile
guides consume these contracts. Clients executing recovery advice must handle
both literal calls and templates. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_fix36_h5.py tests/test_fix36_h7.py
```

Require exit zero, complete documentation coverage and passing replay,
selection, outcome and compact-reply regressions.

## Closing

**Closed 2026-12-18T04:57:00Z.** Assembled the 0.1.12 checkout for release and rescoring.

- MEASURED locally on 2026-12-18 (Kathmandu) with the documentation check.

```text
Bridge coverage 100%: 123 commands, 254 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 171 inputs, 239 files, 223 codes, 976 examples
```

- MEASURED locally on 2026-12-18 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,023 bytes. Eight HTTP results measured 7,990 to 8,041 bytes.
- MEASURED locally on 2026-12-18 with the three integration shards: 206 files, 5,486 passed, seven skipped and zero failures.
- The integration manifests, failure decisions and pytest counts are in `.tmp/t57/fix36/INT112-result.md`.

## TOOL-101. Integrate the 0.1.12 scorer findings for 0.1.13: zone-less reset backoff with a single probe, bounded idle forks with a safe GC, broken file answers caught at completion, smaller capabilities

**Source** The operator, QA26, QA27, the orchestrator's live probe and the 0.1.13 reviews.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

A refusal saying "Try again at 12:45 PM" was read as UTC, so an account
stayed locked out locally for hours after the service had reset. Idle
forks piled up with no bounded cleanup. A truncated file answer reported
completed until extraction failed.

## Premise

MEASURED on 2026-12-18 UTC. The selected account's refusal reset at 07:00Z
while the bridge refused until 12:45Z; a forced probe succeeded at 07:17Z.
The polaris profile held 66 idle forks and 10 ambiguous fork attempts.

## Approach

Read zone-less clocks in the local zone and cap local blocks at one hour
with one account-wide probe in `dot_limits.py`. Mark forks `archiving`,
keep tombstones and check ownership under the registry lock in
`worker_plane.py`. Share one file-block tokenizer between completion and
extraction in `result_files.py` and `delivery_files.py`.

## Consumers

The tagged CLI, Codex and Claude Code MCP clients, and the generated profile
guides consume these contracts. Clients executing recovery advice must handle
both literal calls and templates. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_fix37_backoff.py tests/test_fix37_h8.py
```

Require exit zero, complete documentation coverage and passing backoff,
probe, garbage collection and file-block regressions.

## Closing

**Closed 2026-12-18T11:20:00Z.** Assembled the 0.1.13 checkout for release and rescoring.

- MEASURED locally on 2026-12-18 (Kathmandu) with the documentation check: coverage 100%.
- MEASURED locally on 2026-12-18 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,022 bytes. Eight HTTP results measured 7,989 to 8,040 bytes.
- MEASURED locally on 2026-12-18 with the three integration shards: 5,541 passed, seven skipped and zero failures.
- The manifests, failure decisions and counts are in `.tmp/t57/fix37/INT113-result.md`.

## TOOL-102. Safe Windows update and repair (issue #144), gateway autostart with a self-disabling health check, and the shared-skill warning naming its source (issue #142)

**Source** External issues #144 and #142, and the H6 reviews.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

On Windows, `uv tool install --force` deletes the old tool environment in
place. A dot_bridge process holding a file stopped the delete half way and
left no working version. There was no single command to update and repair
every client copy, and no way to start a gateway at logon.

## Premise

MEASURED on 2026-12-18 in isolated uv directories. With one file in the
package held open, a forced install failed with os error 32 after deleting
most of the package, and the launcher failed with `ModuleNotFoundError`.

## Approach

Install each release side by side and switch a version pointer only after
the new launcher runs in `release_layout.py` and `updater.py`. Upgrade from
0.1.13 through the installer without moving the old environment, swapping
only the launchers in `upgrade_install.py`. Register autostart per profile
in `autostart.py` and `user_scheduler.py`.

## Consumers

The tagged CLI, the Windows installer, Codex and Claude Code MCP clients, and
the generated profile guides consume these contracts. See
[Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_h6_update.py tests/test_h6b.py tests/test_h6c.py tests/test_h6d.py tests/test_h6_autostart.py
```

Require exit zero, complete documentation coverage and passing update,
upgrade, recovery, autostart and junction regressions.

## Closing

**Closed 2026-12-18T13:50:00Z.** Assembled the 0.1.14 checkout for release.

- MEASURED locally on 2026-12-18 (Kathmandu) with the documentation check: coverage 100%.
- MEASURED locally on 2026-12-18 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,022 bytes. Eight HTTP results measured 7,989 to 8,040 bytes.
- MEASURED locally on 2026-12-18 with the three integration shards: 5,595 passed, seven skipped. Two shard-0 failures were explained: an installer embed check that ran during an edit and passes now, and a timing test that passes alone four times out of four.
- MEASURED on 2026-12-18 in scratch uv directories: with a file held open, the upgrade from published 0.1.13 stopped before changing anything and 0.1.13 kept working. After release, the upgrade completed with 24 overlapping launches.
- The results and reviews are in `.tmp/t57/fix36/H6-result.md` and `.tmp/t57/fix36/review/`.

## TOOL-103. Windows installer under Windows PowerShell 5.1: deliver the upgrade helper intact

**Source** The 0.1.14 local rollout through the release installer.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

The 0.1.14 Windows installer pipes its embedded upgrade helper to Python.
Under Windows PowerShell 5.1 that text can start with a byte-order mark, and
the installer stopped with `SyntaxError: invalid character` before changing
anything. That blocked the first upgrade from 0.1.13 for issue #144.

## Premise

MEASURED on 2026-12-18 on this PC. The 0.1.14 rollout ran the tag's
installer with `powershell.exe` from a UTF-8 console and failed with that
error, and 0.1.13 kept working. Run from a script, the installer's pipe block
delivered a changed source when `$OutputEncoding` was UTF-8 with a mark.

## Approach

Set `$OutputEncoding` to UTF-8 without a mark before the pipe, and decode
the helper with `utf-8-sig` so a mark that still arrives is dropped. Both
changes are in `install.ps1`; the embedded helper is unchanged.

## Consumers

The Windows installer and anyone upgrading from 0.1.13 or 0.1.14 consume
this path. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment.

```powershell
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_h6e.py tests/test_h6_update.py
```

Require exit zero. The test runs the installer's own pipe block under
`powershell.exe` with the default encoding and with UTF-8 with a mark.

## Closing

**Closed 2026-12-18T14:40:00Z.** Assembled the 0.1.15 checkout for release.

- MEASURED locally on 2026-12-18 with the pipe-block regression: the 0.1.14 block delivered a changed source under UTF-8 with a mark, and the fixed block delivered the exact helper in both cases.
- MEASURED on 2026-12-18 in scratch uv directories: the fixed installer run by `powershell.exe` upgraded a scratch 0.1.13 install to 0.1.14 code and moved nothing aside.
- MEASURED locally on 2026-12-18 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,022 bytes. Eight HTTP results measured 7,989 to 8,040 bytes.

## TOOL-104. Address-family racing, diagnostics with levels, honest network health and wire drift (issues #145 to #148); token accounting that matches the ledger (issues #149 to #151); and update repairs for client profiles (rest of issue #142)

**Source** External issues #145 to #151 and #142, and the H9 and H10 reviews.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

One reporter's outage, an IPv6 path that black-holed connections, showed four gaps. Connections stalled until the TCP timeout. There was no way to raise diagnostics. Health checks reported success while turns failed, and the wire-drift counter dropped useful names. The same reporter found that the Dot activity block counted no MCP worker tokens, that long multi-call turns were priced at the long-context tier from their cumulative input, and three smaller reporting gaps. `dot_bridge update` still did not repair Claude Code profiles.

## Premise

MEASURED on 2026-12-18 on this PC with a simulated IPv6 black hole. Before the change a request waited for the connect timeout; after it, the first call took 252.6 ms and the next new client 2.1 ms. The reporter's ledger example (87 calls, 17,439,758 cumulative input, peak 231,801) was priced at the 272k tier.

## Approach

Race resolved addresses by family in one shared connector (`network.py`) and remember the winner per host. Add log levels and a rotating log with redaction (`rpc_log.py`), a credential-free network sample (`network_health.py`), and bounded drift labels. Key the activity block on the logical request, price each call by its own prompt tier, and report turn usage from the meter. Let `update` repair managed Claude Code profiles bound to its Codex homes (`update_clients.py`) and accept PATH wrappers that run the same install.

## Consumers

The CLI, the MCP server, the gateway, Codex and Claude Code clients, and the generated profile guides consume these contracts. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, with no `CLAUDE*` variable set.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_fix38_h9.py tests/test_fix38_h9c.py tests/test_fix38_h9d.py tests/test_h10.py tests/test_h10c.py tests/test_h10d.py
```

Require exit zero, complete documentation coverage and passing network, logging, health, drift, accounting and client-repair regressions.

## Closing

**Closed 2026-12-19T00:20:00Z.** Assembled the 0.1.16 checkout for release.

- MEASURED locally on 2026-12-19 (Kathmandu) with the documentation check: coverage 100%.
- MEASURED locally on 2026-12-19 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,022 bytes. Eight HTTP results measured 7,989 to 8,040 bytes.
- MEASURED locally on 2026-12-18 with three serial shards of the full suite: 6,140 passed and 26 skipped, with two failures that were regressions of the merge. Both are fixed: the compact agent view again omits the per-tier pricing detail, and the provider usage sentence is restored beside the new tier sentence.
- The reviews and results are in `.tmp/t57/fix36/review/rev-h9.md`, `rev-h10.md`, `.tmp/t57/fix38/` and `.tmp/t57/fix39/`.

## TOOL-105. Paused conversations accept each verified tool result once, and worker reset clocks are read in UTC

**Source** Operator incidents on 2026-12-18 and 2026-12-19, and the REV-0117n, REV-0117n2 and REV-0117n3 reviews.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

During long runs, the released 0.1.16 gateway refused a valid tool result after a pause with HTTP 409 "Unknown tool result for this pause", then "Duplicate tool result". The client then could not continue the turn. Separately, a worker-plane refusal hint "Try again at 7:17 AM" was read in the PC's local zone, so the bridge reported the reset 18 hours late.

## Premise

MEASURED on 2026-12-18 and 2026-12-19: at least nine pause conflicts on the two runner gateways during long runs. MEASURED on 2026-12-19: the selected profile's worker plane was refused at 05:12:31Z with the hint "Try again at 7:17 AM" and was served at 07:20:30Z, so the hint meant 07:17 UTC. Worker (ASB) calls send no client time zone.

## Approach

Bind each paused conversation to the tool calls it was actually given, and keep the latest 1,024 answer proofs apart from the 512 display entries. Accept a result once, skip a proven echo, and refuse an unproven, unknown or changed result with the existing codes. Validate the whole batch before delivery and advance the saved prefix only after the continuation succeeds. Let an independent full history still complete a shared-prefix declaration on a warm gateway. Read a zone-less worker-plane clock hint in UTC; explicit `Retry-After` values, room and backend hints and the one-hour recheck behave as in 0.1.16.

## Consumers

The gateway's Responses, Messages and Chat Completions routes, Codex and Claude Code clients on a provider, and `quota`, `doctor` and worker health. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, with no `CLAUDE*` variable set.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -m pytest -o addopts= -q tests/test_h13_pause.py tests/test_h13_pause_http.py tests/test_h16_worker_clock.py tests/test_fix37_backoff.py
```

Require exit zero, complete documentation coverage and passing pause, worker-clock and backoff regressions.

## Closing

**Closed 2026-12-19T15:10:00Z.** Assembled the 0.1.17 checkout for release.

- MEASURED locally on 2026-12-19 with three serial shards of the full suite: 6,368 passed and 26 skipped, with no failure after reruns (REV-0117n3).
- MEASURED on 2026-12-19 on a Linux host with the full suite: the same failures and errors as 0.1.16 on that host, all environmental (no `pwsh`).
- MEASURED locally on 2026-12-19 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured 8,022 bytes. Eight HTTP results measured at most 8,040 bytes.
- The broader reset-clock model stays on a separate branch for a later release (`.tmp/t57/fix40/PARKED-RESET.md`). The reviews are in `.tmp/t57/fix36/review/rev-0117n.md`, `rev-0117n2.md` and `rev-0117n3.md`.

## TOOL-106. Stamp 0.1.18: truthful help in released names, credit and usage diagnostics, duplicate-bind refusal, first recovery hits and history-backed worker threads (issue #152)

**Source** The operator's release authorization for 0.1.18, the REV-0118, REV-0118b and REV-0118c reviews, the bug queue entries CX-7, NET-1, WIN-1b, GW-1, DOT-1 and CGP-1, and external issue #152.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

The reviewed 0.1.18 candidate still reported version 0.1.17. Its wheel, `version --json`, generated install guides and skill pins named the old release, so the reviewed behaviour could not be published or installed under its own tag.

## Premise

MEASURED on 2026-12-20 by the independent REV-0118c review: the candidate at `6d56d70d` builds `dot_bridge-0.1.17-py3-none-any.whl` and its isolated install reports 0.1.17. The same review found 0 Blocker and 0 Major findings and three Minors that go to 0.1.19. READ in `pyproject.toml`: the package version is dynamic and comes from `src/dot_bridge/__init__.py`.

## Approach

Set `__version__` to 0.1.18 in `scripts/dot_bridge/src/dot_bridge/__init__.py` and regenerate the docs with `python -m dot_bridge.docs --write`. That updates the install guides in both READMEs and the five skills, with their pinned digests. Change nothing else in the product. The candidate itself carries the help in released names and the naming checker, Windows executable screening, payer-aware usage windows, workspace credit diagnostics, watch delivery and local fault attribution, the GW-1 duplicate-bind refusal, the DOT-1 first hit, profile window guidance and the issue #152 thread lifetime.

⛔ No behaviour change in this stamp. A product change returns to behavioural review.

## Consumers

The installed CLI and MCP server, the gateway, Codex and Claude Code clients, the generated profile guides and skills, and the install and update paths that select a release by tag. See [Bridge installation](../docs/consumers.md). The version change is not breaking.

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home, with no `CLAUDE*` or `RDV_*` variable set.

```powershell
.venv/Scripts/python.exe -c "import dot_bridge; print(dot_bridge.__version__)"
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree released
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_fix35_h4.py::test_listing_headroom tests/test_dot_recovery.py tests/test_gateway_bind.py tests/test_listener_overlap.py tests/test_ephemeral_history.py tests/test_network_json.py tests/test_review_cli_output.py tests/test_workspace_credits.py
```

Require 0.1.18, exit zero from every command, complete documentation coverage, all released fixtures verified and passing listing, recovery, bind, thread-lifetime, network and workspace credit regressions.

## Closing

**Closed 2026-12-20T19:30:00Z.** Stamped the 0.1.18 checkout on `help-truth` for release.

```text
0.1.18
Bridge coverage 100%: 124 commands, 265 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 178 inputs, 252 files, 226 codes, 988 examples
124 released fixtures verified
103 passed in 48.45s
```

- MEASURED locally on 2026-12-20 with the released naming checker: validate, scan and inventory pass, with 35 new entries and zero unexplained removals.
- MEASURED locally on 2026-12-20 with `doc_spec.listings()` and UTF-8 JSON. Eight stdio results measured at most 8,013 bytes. Sixteen HTTP results measured at most 8,040 bytes.
- The three REV-0118c Minors stay open for 0.1.19: the Dot fork-worker `stream_lost` advice, the terminal-size patch in `test_fix22_g9.py` and the 75 ms cold capability read in the fixture renderer.
- The wheel built from this commit, its isolated installation and the independent verdict on the stamp are separate later steps and are not recorded here. The reviews are in `.tmp/t57/fix36/review/rev-0118.md`, `rev-0118b.md` and `rev-0118c.md`.

## TOOL-107. Stamp 0.1.18 again with the stability repairs

**Source** The operator's direction of 2026-12-25 (stability first), field reports and the open bridge issues.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

Users of 0.1.17 lost gateway conversations and finished answers. Some clients patched their own copies. The 0.1.18 stamp of TOOL-106 did not repair these faults and was not published.

## Premise

MEASURED on 2026-12-25 with stand-ins: each joined repair has a regression test that fails on the base commit. Two live tests of candidates ran against the service. The first one found four major faults, the second one confirmed their repairs, a managed container and the managed gateway.

## Approach

Join the repair branches into the TOOL-106 stamp: installer layout, Windows process stops, ported recovery fixes, refused room turns, configuration listing and fleet stop, worker answer durability, gateway conversations, per-key receipt locks, stream recovery without the turn list, the wait at a usage limit, the default worker model, per-conversation usage and the repairs of the repository checks.
Also join result handling, the managed slot, export defaults, recovery of pool conversations and the repairs of a live test of this version.

The version stays 0.1.18.

## Consumers

The gateway routes, the MCP agent tools, the CLI, the installers and the skills. The change is breaking for a script that reads gateway status codes or replaces the old `remote-mcp` connect timeout. At a usage limit a streaming request now waits. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home, with no `CLAUDE*` or `RDV_*` variable set.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree released
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_stuck_conversations.py tests/test_fix41_recovery.py tests/test_limit_wait.py tests/test_default_model.py tests/test_conversation_usage.py tests/test_receipt_locks.py tests/test_worker_durability.py tests/test_room_refusal.py tests/test_install_layout.py tests/test_remote_ssh.py tests/test_fx_results.py tests/test_pool_recovery.py tests/test_live_findings.py
```

Require exit zero from every command and complete documentation coverage.

## Closing

**Closed 2026-12-25 15:14 UTC.** Joined the repairs and checked the reviewed tree.

```text
Bridge coverage 100%: 124 commands, 270 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 179 inputs, 252 files, 226 codes, 991 examples
124 released fixtures verified
784 passed, 6 skipped (five parallel parts)
```

- MEASURED on 2026-12-25 with the full suite on six Linux machines: 7,399 passed, 111 skipped, 48 not run because the machines have no PowerShell. Those files passed on Windows.
- MEASURED on 2026-12-25 on Windows, full suite on the commit before the last update repairs: 7,502 passed, 39 skipped, 1 failed once and passed in three more runs (a fault drill read a status file while it was replaced), 1 left out because it registers a real task.
- MEASURED on 2026-12-25 on Windows, final tree: the installer, autostart, updater, pool and document files, 312 passed and 4 skipped.
- MEASURED on 2026-12-25: update from 0.1.17, way back and update again with open conversations, 13 of 13 state checks each on Windows and Linux.
- MEASURED on 2026-12-25 on Windows, script suites: StormWatch 61 of 61 in PowerShell 7 and 5.1, the four Pester files 22 of 22, the ChatGPT, Claude and Antigravity profile suites 80, 62 and 67 passed and 17 live cases skipped, the changed Colab profile files passed.
- MEASURED on 2026-12-25: 24 of 24 repository rules passed. The Go tests run in the push proof.

## TOOL-108. Repair what the live check of 0.1.18 found

**Source** Issues #188 and #189 and a live check of the stamped 0.1.18 on 2026-12-25.
**Category** tooling, **Priority** P1, **Effort** L, **Status** done

---

## Problem

A worker without a named model failed at its first try. The service refuses the built-in default `gpt-6.3-astra` for Dot workers since 2026-12-17. The change to the next model sent the work again on the same thread, and the second turn was reported as refused too.

Two older faults came up in the same night. The bridge could end the official program in the middle of a renewal of the sign-in and lose the new key. All threads shared one HTTP/2 connection without a lock.

## Premise

MEASURED on 2026-12-25 against the service with commit 4523c30a: 4 of 4 single workers without a model failed, and 1 of 2 in a batch. The second model completed when it was named. The tests with stand-ins had not shown this.

## Approach

Make `gpt-6.2-astra` the built-in default for Dot workers. Give the second model its own worker thread. Count an error only for the turn that it names, and store no refusal that belongs to another turn. Keep the libraries' debug records out of the shared HTTP/2 connection, because `--log-level trace` broke parallel calls. Run the official program outside of the process tree of the bridge, note it before it is asked, never end it, and let everybody else wait for it. Lend each HTTP connection to one call at a time.

## Consumers

The agent tools, the CLI, the gateway, each user of `AuthManager` and the skills. A script that relied on the earlier default sees another `effective_model`. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree released
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_second_submission.py tests/test_default_model.py tests/test_log_levels.py tests/test_renewal_reuse.py tests/test_shared_connection.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-25 19:44 UTC.** Repaired and checked live.

```text
Bridge coverage 100%: 124 commands, 270 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 179 inputs, 253 files, 226 codes, 991 examples
124 released fixtures verified
120 passed
```

- MEASURED on 2026-12-25 against the service: 15 of 15 workers without a named model completed, 10 of them through the change after a refusal.
- MEASURED on 2026-12-25 against the service, 8 workers at once, two alternating runs each: the last answer after 78.3 s, before 78.4 s. The longest short call took 1.8 s, before 7.9 s. 32 of 32 turns of 8 parallel conversations were right.
- MEASURED on 2026-12-25 with the full suite on six Linux machines: 7,649 tests, 7,489 passed, 112 skipped. The other 48 need PowerShell and passed on Windows. After that run only documents changed.
- MEASURED on 2026-12-25 on Windows: the files that need PowerShell, the files of this entry and the pool files passed.

## TOOL-109. Accept the cloud configurations of every release

**Source** Issue #192, found 15 minutes after 0.1.18 was published.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

0.1.18 refused every cloud configuration that an earlier release had made. `env start --draft` did not start, cloud workers asked for `cloudenv update`, and no command could repair the configurations "dot-bridge vm-pool N".

## Premise

MEASURED on 2026-12-25 with the released 0.1.18 on four accounts: 1 of 56 pool configurations was usable. The setup of a container contains `cloud_worker/AGENTS.md`. One sentence in it changed for a naming rule, so the fingerprint of the setup was new for the first time since 0.1.6. The live checks before the release had used a configuration that 0.1.18 itself had made.

## Approach

Restore the setup of 0.1.6 to 0.1.17 byte for byte. Accept the setup of each release for drafts and cloud workers, with all other checks unchanged. Name an unknown setup in the refusal. Add a test that fails when the setup changes without an entry in the table or a declared reason.

## Consumers

Everybody who starts cloud containers with `env start --draft` or a cloud worker. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree released
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_setup_recipe.py tests/test_draft_slot_refusal.py tests/test_fix26_l1.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-25 21:10 UTC.** Repaired and checked live on configurations of earlier releases.

```text
Bridge coverage 100%: 124 commands, 270 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 179 inputs, 253 files, 226 codes, 990 examples
124 released fixtures verified
144 passed, 1 skipped
```

- MEASURED live: 7 real drafts on configurations of 0.1.6 to 0.1.17, of 0.1.18 and new ones all started, and a new one also started with 0.1.17. By the check of the bridge, 53 of 53 older pool configurations of four accounts are usable again.
- MEASURED with the full suite on six Linux machines: 7,694 tests, 7,533 passed, 113 skipped. The other 48 need PowerShell and passed on Windows.
- MEASURED on Windows: the files that need PowerShell and the files of this entry passed.
- MEASURED on Windows with the release gate: 2,018 tests passed and one failed. That test reads a worker record without the lock while the bridge replaces the file. Its whole file passed in the next run.

## TOOL-110. Send a tool result again that the service did not take

**Source** An unsteady test of the pool on 2026-12-26, traced to a fault of the gateway.
**Category** tooling, **Priority** P1, **Effort** S, **Status** done

---

## Problem

The gateway could lose the result of a tool call. The model was told "The client returned no result for this call", although the client had sent it.

## Premise

MEASURED on 2026-12-26 with the source of 0.1.19 and a stand-in for the service. Two faults in a row are needed. The service takes a result, but its reply gets lost. Then the next result meets a service that is offline. The local reader still shows the first call as open. The gateway took that old call for the proof that the turn goes on, and counted the second result as delivered. A new reader that repeats older output of the turn for more than two seconds before it shows the open call had the same effect. As long as the service stayed away, the gateway repeated the wrong answer without a pause, 37,018 to 57,161 calls in 7 to 15 seconds.

## Approach

Accept only an open call that is not answered yet, or the end of the turn, as proof. Do not answer a call again whose result the service has. Test this with a service that loses one reply and is then offline, that repeats older output, and after a restart. The stand-in notes each result at the moment it takes it. Make the test with sixteen clients independent of the speed of the machine, so that it shows faults and not load.

## Consumers

Everybody who sends model requests through a gateway. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree released
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_setup_recipe.py tests/test_pool_recovery.py -k "setup or recipe or release or lost_reply or older_output or sixteen"
```

Require exit zero from every command.

## Closing

**Closed 2026-12-26 07:12 UTC.** Repaired. The setup of the cloud containers is the one of 0.1.19.

```text
Bridge coverage 100%: 124 commands, 270 options, 25 profile verbs, 54 tools, 70 variants, 25 routes, 179 inputs, 253 files, 226 codes, 990 examples
124 released fixtures verified
58 passed, 1 skipped, 89 deselected in 61.85s (0:01:01)
```

- MEASURED with the full suite on six Linux machines: 7,704 tests on 8aa0d396, 7,597 passed, 107 skipped, none failed.
- MEASURED with the full suite and the static checks on Windows: 7,705 tests on 8aa0d396, 7,673 passed, 29 skipped, 24 of 24 static checks passed. Three tests failed. Two expect that `uv tool list` fails, which uv 0.14 no longer does. Both pass with uv 0.12.0. The third got a 503 on a busy machine and passed when its whole file ran again.
- MEASURED on Linux under load, before the last repair: the test with sixteen clients passed 60 of 60 times, 20 at once. Without the first repair about 1 of 20 failed.
- MEASURED live on one account: with 8aa0d396, two turns without a fault and four with a network cut of 20 s while a result was on its way. Two of the four also lost the reply to the result before. Each step ran once and each answer had all three results. 0.1.19 lost the second result in both tries of the last kind, and passed both with only a cut.
- UNKNOWN: how often the fault met a real user.

## TOOL-111. Stamp 0.2.0: leased machines, workers on own machines, a safe sign-in and the final names

**Source** The operator, 2026-12-25, and issues #153 to #174, #179, #180, #188 to #192.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

The released bridge gives a cloud container for one task. Users who lease whole machines wrote their own programs for the rest: renewal, SSH names, sharing, monitoring and workers on Linux machines. Leases were lost when a script stopped, after ordinary installations, and after a restart by the platform. Several commands and tools had names that meant two things.

## Premise

The issues hold the measurements of three days with leased machines and of a user with 20 machines. The reports of each branch are in `.tmp/t58/results/`, the reviews in `.tmp/t58/reviews/` and the live tests in `.tmp/t58/livetest-0200/`.

## Approach

- Leases have names, stay until a time that the user sets, and always can be ended. A lock is held for one decision only. A restart by the platform is told from a replacement.
- A guest belongs to its user. The bridge checks identity and an answer over SSH. Everything else is advice.
- New commands: `compute top`, `grow`, `share`, `group`, `keep`, `repair` and `connections`, `machine`, `renew-sign-in`, `configuration pool update` and `configuration delete`.
- A login has two ways that do not depend on each other, the portal and the tunnel of the official client program.
- The sign-in is renewed early, by one process at a time, and out of reach of a closing app.
- The setup of a cloud container changed for this release. It is in the table of setups, and the setups of all earlier releases are accepted for drafts and workers.
- One step gives the tools, commands and fields their final names. An old name is refused with the new one.

The local workers of `TOOL-94` are not in this release. That entry stays open.

Guests have a known fault: a program with very many memory areas can read wrong data from a mapped file. The release notes describe it, and the kernel repair is tracked in PodUtils/podos issue 84.

## Consumers

Everybody who updates from 0.1.x, because of the names. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -I -B tools/rename_020.py check
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py
```

Require exit zero from every command, 0 names removed and `0 files change` from the rename tool.

## Closing

**Closed 2026-12-27 04:56 UTC.** Joined, reviewed and tried live. passed. No renewal was missed, no machine and no file was lost.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 153 commands, 311 options, 29 profile verbs, 69 tools, 85 variants, 25 routes, 186 inputs, 286 files, 233 codes, 1211 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
-I -B tools/rename_020.py check: exit 1. 4 lines not classified (README.md:6280, README.md:6286, reference.py:2329, reference.py:2335). Read by hand: the short form `list` after the whole command in the same sentence, right as it stands.
pytest of the four files on Linux: exit 0. TOTAL first pass: tests=319 passed=313 failed=0 errors=0 skipped=6
```

- MEASURED live: two machines on one account from 26 December 16:42 UTC to 27 December 04:46 UTC, a guest and a plain machine. Four renewals by themselves on each: the first with 14047a2b (19:34 and 19:39 UTC), after an update beside the running timer three more with f5529c72, a build that has the same program as the release (22:35 and 22:39, 01:36 and 01:39, 04:37 and 04:40 UTC). Each new end was read back from the service. 74 and 73 rounds of downloads, clones and a container on the machines, none wrong. The platform restarted the computer under the guest once at 20:56 UTC, and the guest was back and right in under 3 minutes without a hand. On another account, beside leasekit in the same home, two more machines with 14047a2b: three renewals by themselves until 01:55 UTC, no restart. A start without a lease timer with f5529c72 on 27 December: the command stopped after 262 s and named the cause; the scheduled task brought the timer back after 242 s, and it finished the machine 32 s later.
- MEASURED with the full suite on Linux: d059da3e, whole suite: 15,679 tests, 15,543 passed, 136 skipped, 0 failed. ShellCheck and the Go tests passed on the same tree.
- MEASURED with the full suite on Windows: d059da3e, whole suite twice. The second run: 15,257 passed, 288 skipped, 0 failed. In the first run one test of 15,248 failed (test_stop_verified_by_the_janitor_frees_the_name) and passed when it ran alone. 23 of 25 static rules passed, 0 failed. The other two, go and shellcheck, ran on Linux.
- Not tried live, named in the release notes: a model turn on a machine of one's own, `--direct-tailnet` with the real service, `cg_profile login` with a real sign-in, the renewal after a real restart of a PC, macOS.

## TOOL-112. Stamp 0.2.1: jobs, copy and save on leased machines, pooled profiles and workers on own hosts

**Source** The operator and the issues #96 to #134 and #174, #178, #182, #183, #186.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

With 0.2.0 users still wrote their own programs for jobs that outlive a connection, for moving trees between machines, for saving unfinished work before a lease ends and for running several accounts as one.

## Approach

- `compute job`, `compute copy`, `compute save`, `compute up --setup` and `--count`, `events`, `compute each` and `compute assign`.
- One MCP server for several profiles and a gateway pool over several profiles, with limits per client.
- `machine run` with automatic placement and leads.
- Repairs of pooled conversations, Windows installations and lease maintenance, as the release notes list them.

## Consumers

Everybody who updates from 0.2.0. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-29 10:44 UTC.** Joined, reviewed and tried live. Passed. No work was lost, no script ran twice, no made-up secret reached a save. The restart of the PC showed that the lease timer did not come back; that is repaired and proven live.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 174 commands, 344 options, 29 profile verbs, 70 tools, 158 variants, 25 routes, 188 inputs, 312 files, 250 codes, 1510 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=375 passed=370 failed=0 errors=0 skipped=5
```

- MEASURED live: 26 to 29 December on real leased machines and real accounts, on earlier states of this line: an update beside a running lease timer with two guests that kept their boot IDs (9.8 to 12 s); saves of two guests in 28 and 88 s, complete; a clone whose source was deleted, restored from a save with all 408 files and all refs equal; a setup script after eight forced ends of the PC program at 5 to 20 s, once each, also with two machines at once; copies that went on after a forced end; jobs over a broken connection; the end of a machine refused while a job runs; the lease timer ended by force twice and brought back by the scheduler alone; three renewals on time; a restart of the PC. A gateway over four accounts served workers with real models from the evening of 28 December on, moved conversations from a full account to another one, and was replaced several times while they worked.
- MEASURED with the full suite on Linux: 726d7bd9, whole suite on 26 machines: 19790 tests, 19595 passed, 195 skipped, 0 failed. ShellCheck and the Go tests passed on the same tree.
- MEASURED with the full suite on Windows: 726d7bd9, whole suite in six parts: 17749 passed, 1753 skipped, 3 failed, and all three passed alone. Their causes: a wait of 2 s in a test, a keep-alive sign every 0.2 s that a test did not expect, and a host whose disk stood still for more than 15 s. For the last one the queue file was locked on purpose for 6 and 12 s during and after a gateway restart, 72 times on both systems: all twelve clients kept their place and their order. 23 of 25 rules passed, 0 failed; the other two, go and shellcheck, passed on Linux.
- Not tried live: A night with two renewals by exactly this commit (the renewals on time were by earlier states of the line), the way back to 0.2.0 with a job in the record, leaving a tailnet, a guest whose disk was replaced, a sign-in revoked in the middle of a real turn, Windows remote MCP programs of 0.1.x, a company proxy, the printed lines pasted into cmd.exe. The release notes name them, except the night by exactly this commit.

## TOOL-113. Stamp 0.2.2: notices of weak machines, steadier pooled conversations, and updates that finish by themselves

**Source** The operator and the issues #96, #125, #126, #127, #131, #165, #172 and #186.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

With 0.2.1 nobody was told that a leased machine was slow or lost connections. A conversation could stay locked after a lost answer. A gateway read all usage records after every turn and grew to several GB. An update left an old first installation in charge of the scheduled gateway check.

## Approach

- Measurement of processor and network, and notices that name the cause and the way to another machine by hand.
- `compute replace` is in the program and closed at one place, `compute_replace_gate.py`. A later version opens it.
- Leases stay open while a copy, an upload or a command uses them, and renewals use the clock of the service.
- Bounded waits for repeated requests, answers that are kept for a repeat, and placement of waiting conversations over the accounts.
- A usage index that reads only new records.
- An updater that replaces the first installation and names each gateway that it restarts.
- `usage --by client`, `env docker start`, and podssh as an option.

## Consumers

Everybody who updates from 0.2.1. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-30 08:34 UTC.** Joined, reviewed and tried live. The live trials found ten faults in `compute replace`, so this version keeps that command closed and prints the steps by hand. The other trials named above showed no fault of the program.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 177 commands, 356 options, 29 profile verbs, 70 tools, 158 variants, 25 routes, 188 inputs, 330 files, 274 codes, 1539 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=364 passed=359 failed=0 errors=0 skipped=5
```

- MEASURED live: On Windows with leased machines: the update from the public 0.2.1 with two living machines and a login open on each, one renewal of each by the timer of 0.2.2, the way back to 0.2.1 with both alive, the move by hand between two guests and between two plain machines (300 MB, content, modes, times and links equal; its log says RED for one check of the test, which compares the marks of the disks wrongly), a job over podssh that keeps its machine, and a graceful restart of a gateway with --pool-profiles on two profiles in the middle of a turn. These first two renewals, the way back and the podssh job ran on an earlier build of 0.2.2 (d19aa1fd), the update, the move and the restart on the program of d59e44d1. This commit differs from it in two lines of src/dot_bridge/fileio.py: a profile folder that somebody opened gets mode 0700 again, as in 0.2.1. These lines run on Linux only. All the trials named so far, and the night, were driven from Windows, and the file is not sent to a leased machine, so they count for this commit. Without the service, on d59e44d1: installed 0.1.15 alone and with 0.1.20, 0.2.0 or 0.2.1 on top were updated and brought back on Linux and Windows, and install.sh ran on an empty Linux account, over 0.1.15 and over 0.2.1. All of the Linux part was repeated with the program of this commit (c83ea62b) with umask 022 and 002, and passed. So did the end of a lease, the timer entry, a new login key and a save in homes whose folders had been opened (755, 775, git clone, zip). The commit was served there from a local copy: the public tag, the answers of GitHub and the public download are checked only after publishing. The night: eight hours, 30 December 00:30Z to 08:30Z, five leased machines and one timer, on 6036dd4a, whose program is that of d59e44d1. The timer renewed each machine two or three times, eleven renewals in all. All 282 logins worked, and three jobs ran through both renewals, with a longest pause of 6 seconds. The timer stayed one process and used 52.9 MB at the start, 52.5 MB at the end and 56.3 MB at the most. Four single visits failed on the side of the service, and each next one was good.
- MEASURED with the full suite on Linux: b2150aad: whole suite with umask 022 and again with 077, each on 24 of 24 machines: 21,210 tests, 20,999 passed, 211 skipped, 0 failed. ShellCheck and the Go tests passed on the same tree. These are the second runs. Each first run had one red test, another one each time, green when it ran alone: test_hold_expires_as_one_typed_stream (umask 022) shortens a hold of 15 minutes to 0.35 s, and test_a_late_repeat_leaves_the_newer_turn_of_another_gateway_alone (umask 077) shortens an uncertain time of 20 s to 1 s. A pause of the machine uses that up. Both causes were forced and give exactly these errors, and the program did the right thing. GitHub: all 12 parts and ci are green on this commit, two of them (ubuntu 6/6 and windows 2/6) at the second try, and ubuntu 5/6 twice. The two red tests of the first try: test_real_signal_and_loss, where podssh could not start, so nothing was sent and OpenSSH took the command (forced; a lost session is never reported as good), and test_waiting_conversations_survive_a_restart on Windows, where the stand-in very probably could not delete a file that the test still had open (both halves checked, not forced as a whole).
- MEASURED with the full suite on Windows: b2150aad: two whole runs in 6 parts, each 19,013 passed, 1,895 skipped, 1 failed. The red test was another one each time and passed alone at the end of the same run. First run: test_running_work_is_refused_once_after_the_deadline; a slow disk uses up the 1 s to which the test shortens 20 s, so the one warning comes a request earlier. Second run: test_routing_and_network; it allows one request at a time, and the place of the request before was not free yet. Both causes were forced and give exactly these errors, and the program did the right thing. 23 of 25 rules passed, 0 failed; go and shellcheck did not run there.
- Not tried live: podssh on macOS, on ARM, from a Linux PC, over a tailnet or for a whole night. A PC that sleeps while a request waits for its earlier turn. An update on Windows beside a running `job wait` or more than thirty open connections. The way back to 0.2.1 with a running job or behind a company proxy, and the lines that it prints in cmd.exe.

## TOOL-114. Stamp 0.2.3: machine replacement, faster connections and a pause for one account

**Source** The operator.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

With 0.2.2 an app waited about a quarter of a second for each connection. One account could not be paused while its running answers finished. A directory copy did not keep links and did not name all that it left out. An update could meet the old lease timer still at work. On Windows, background programs could open a window.

## Approach

- Faster start of an app connection, above all of a repeat one, and a gateway that answers parallel requests faster.
- `compute replace`: four new machines, the best one takes over the work and the name. An interrupted run goes on.
- `gateway share pause` and `resume` for one account, for one or both credit types.
- Directory copies that keep internal links, empty directories and sparse files, and name what they skipped.
- An updater that waits for the old lease timer.
- A scheduled gateway check without a console window, changed by the update.
- A release ZIP, checked against the release commit, for the Windows installer and updater.

## Consumers

Everybody who updates from 0.2.2. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-31 12:13 UTC.** Joined, reviewed and tested. One whole replacement of a leased guest succeeded in 24 minutes. The trial found one fault, a crash when a replacement was taken up while its candidates were starting. It is repaired and has a test. A scheduled gateway check of 0.2.2 on a Windows 11 PC opened a window at each of five runs. Changed to pythonw.exe it ran without one.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 180 commands, 364 options, 29 profile verbs, 71 tools, 160 variants, 25 routes, 189 inputs, 340 files, 283 codes, 1546 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=367 passed=362 failed=0 errors=0 skipped=5
```

- MEASURED live: Two fresh guests with the installed program: copy and comparison of 386 MB and seven repositories in 65 s, and five kinds of interruption of the exchange in both directions. One replacement: killed once in the copy and taken up by the same command, a changed and a new file came over, 3,035 files equal in content, mode and time, the name moved, 19 other candidates ended. An earlier one was given up whole.
- MEASURED with the full suite on Linux: d674d260: 22,254 passed, 256 skipped and none failed, under umask 022 and under 077. ShellCheck and the Go tests passed in the proof.
- MEASURED with the full suite on Windows: d674d260: all six Windows parts of the GitHub run passed. The run on the Windows host was one commit earlier, f75b2578: 20,131 passed, 2,065 skipped and two failed, both in tests/test_naming_check.py. Cause: a stand-in in tools/naming_fixtures.py had no interpreter entry. Both passed on d674d260, and 23 of 25 rules passed there. The other two rules, go and shellcheck, passed in the proof.
- Not tried live: compute clone, which stays closed. A real update over an open launcher on a user PC before publication. A second route of a group login over a public relay.

## TOOL-115. Stamp 0.2.4: an installer that finds its release

**Source** The operator.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

0.2.3 was withdrawn. Its installers and its updater asked GitHub for `commits/tags/TAG`. GitHub answers that with HTTP 422, so no release could be installed by `install.ps1 -Ref`, by `install.sh --ref` or by an update from 0.2.3. The tests and the trial kit had a stand-in for GitHub that accepted the wrong address.

## Approach

- Ask for `commits/refs/tags/TAG` in both installers and in the updater.
- The check of a public installation takes a commit before a release. It installs on Windows and Linux and updates to an earlier public release.
- A downgrade warning that names the running version by itself.
- Everything else is the content of TOOL-114.

## Consumers

Everybody who updates from 0.2.2. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2026-12-31 13:13 UTC.** Joined, reviewed and tested. One whole replacement of a leased guest succeeded in 24 minutes. The trial found one fault, a crash when a replacement was taken up while its candidates were starting. It is repaired and has a test. A scheduled gateway check of 0.2.2 on a Windows 11 PC opened a window at each of five runs. Changed to pythonw.exe it ran without one.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 180 commands, 364 options, 29 profile verbs, 71 tools, 160 variants, 25 routes, 189 inputs, 340 files, 283 codes, 1546 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=368 passed=363 failed=0 errors=0 skipped=5
```

- MEASURED live: The trial at GitHub installed this commit on Windows and Linux and updated to 0.2.2. From 0.2.3: Two fresh guests with the installed program: copy and comparison of 386 MB and seven repositories in 65 s, and five kinds of interruption of the exchange in both directions. One replacement: killed once in the copy and taken up by the same command, a changed and a new file came over, 3,035 files equal in content, mode and time, the name moved, 19 other candidates ended. An earlier one was given up whole.
- MEASURED with the full suite on Linux: 50bb12ea: 22,255 passed, 256 skipped and none failed, under umask 022 and under 077. ShellCheck and the Go tests passed in the proof.
- MEASURED with the full suite on Windows: 50bb12ea: 20,134 passed, 2,065 skipped and none failed, and 23 of 25 rules passed there. The other two rules, go and shellcheck, passed in the proof.
- Not tried live: compute clone, which stays closed. A real update over an open launcher on a user PC before publication. A second route of a group login over a public relay.

## TOOL-116. Repair what testers of 0.2.4 found

**Source** Testers of the published 0.2.4.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** open

---

## Problem

Testers found faults in `dot-bridge-v0.2.4` after its release. A user can lose files, pay for a second machine or be stopped at install. The release page names the faults with a way out.

Issues: #199, #200, #201, #202, #203, #204, #205, #206, #207, #208 and the collective #209. Some lines of #209 have older issues: #121, #160, #162, #178, #183 and #186.

Two faults came in later. #210: on Windows the lease timer restarts without end while an app holds the launcher. A machine started in that time is never renewed and ends with its first grant. A line of #209: `doctor` reports a healthy gateway in use as a fault.

A team that moved over from another lease tool reported more on 2026-12-31. They are lines of #209 too:

- `compute up` ends degraded while an update is pending. Its message advises `--resume`, which cannot help then.
- `update` ends with exit zero while its publication is deferred.
- A gateway started with `serve` stays on the old version after an update, and nothing names it.
- `compute up` without a tailnet key refuses. The plain command of the help does not work for that user.
- `compute up` calls a configuration stale while `configuration create` still publishes it.
- The help of `configuration create --count` does not name the option that it excludes.
- `compute keep` does not say how much time is left at least when the PC goes off.

`tools/speed_compare.py` always runs the old version first. The second one is up to 5 percent slower for that alone. Change the order from pair to pair.

## Premise

Each fault was read in the source or seen by a tester. Some were not reproduced again, and their issues say so. 0.2.3 is withdrawn. The public installs of 0.2.4 passed on Linux and Windows on 2026-12-31.

## Approach

Join the unreleased branches and repair what they leave open. They are local branches of the operator's checkout.

- `s-z-limit25c`: fallback through Git at the release rate limit, and checks of the downloaded commit. Not finished.
- `s-z-defer25`: update, preview and rollback beside a held launcher.
- `s-z-small24`: copies onto nearly full disks, and ledger sync failures are reported.
- `s-z-three23`: shared SSH logins end before a profile moves.
- `s-z-tight24a`: tests that depended on the wall clock.
- `s-z-tight24b`: gateway start and profile choice under load, and timing tests. It starts at the 0.2.3 base.
- `s-j-all24b`: the join of seven finished branches, which are removed. It holds `--end-old` against the verified handover, the relay wait and its protocol guide, portable ProxyCommand paths, private profile folders, JSON errors and finished tests. Its first tool list was slower, and that needs a cause first. The relay part needs a new relay deployment.
- `s-z-real24`: a test that checks published download addresses.

## Consumers

Everybody who installs or updates the bridge. See [Bridge installation](../docs/consumers.md).

## Prove

Before a release, with the full commit number that will be tagged:

```powershell
gh workflow run dot-bridge-public-install.yml -f tag=COMMIT
```

From `scripts/dot_bridge`, with `tests/test_real_addresses.py` of branch `s-z-real24`:

```powershell
$env:DOT_BRIDGE_REAL_ADDRESSES = '1'
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_real_addresses.py
```

Run the rules and the new tests before the whole runs. Require success from the workflow and exit zero from every command.

## Progress

**2027-01-01.** Version 0.2.5 holds the repairs of issues #199 to #201, #203 to #208 and #210, the faults of the team of 2026-12-31 and parts of #202 and #209. The join of the branches above is done. 0.2.5 was released on 2027-01-01, and the public install passed on Linux and Windows.

Left:

- #202: done in 0.2.6 (2027-01-02). A plain `dot_bridge update` goes on over the public release page.
- #209: 0.2.6 repairs the leftovers of the shell installer and the launcher folder that cannot be written. Left: calls before `initialize`, a missing apply command after the preview of the setup, and commands that wait in silence while the service cannot be reached.
- The field reports #160, #178 and #186, whose causes are not known.
- `$` and `&` in a ProxyCommand path.
- Three reds on earlier heads without a proven cause. `test_worker_durability`: a container stop that waits, twice, and not again in 160 runs. `test_stream_ends`: a large frame, and not again in 60 runs under load. `test_machine_stream_waits_for_recorded_reset`: an answer later than 8 seconds on a loaded Windows host. 0.2.4 takes the same steps and the same time there.

---

## TOOL-117. Reach leased machines through podssh and retire the interim SSH program

**Source** The operator's rulings of 2026-12-29 and 2026-12-31.
**Category** tooling, **Priority** P1, **Effort** L, **Status** open

---

## Problem

podssh shall be the normal way into leased machines. It is still off by default. Only single commands can use it. Standing tunnels, copies and the machine supervisor call an OpenSSH program.

The machines of the build work used an interim SSH program from 2026-12-24. It starts two processes for each tunnel, with about 95 MB of private memory together. 34 idle tunnels had 3.2 GB of private memory. Most of it was paged out, and 0.9 GB was in the working set.

## Premise

MEASURED on 2026-12-31 from a Windows PC with the published podssh `v1.1.0-beta.5` (the version that 0.2.4 pins) and 30 idle leased machines, beside the interim program:

| Figure | podssh | Interim program |
| --- | --- | --- |
| Commands on 30 machines at once, three rounds | 90 of 90 right | 90 of 90 right |
| One command, middle of 15 machines in turn | 328 ms | 312 ms |
| 40 commands at once on one machine, two rounds | 3.0 and 2.1 s | 3.0 and 2.1 s |
| Download of 25 MB, one sample | 12.4 s | 11.5 s |
| Private memory for 30 machines with one tunnel each | 506 MB with its dial programs | about 95 MB for each tunnel |
| 30 machines connected | 34.6 s | not measured |

All 30 tunnels answered. After the program of one way was ended, the next command waited 3.5 seconds and ran once. The trial took minutes. It says nothing about a night, a sleeping PC or a lost network.

The earlier trial of 2026-12-29 used a candidate of `v1.1.0-beta.4` and ended with HOLD. `v1.1.0-beta.5` came out on 2026-12-30. Nobody repeated the trial with it before 2026-12-31.

## Approach

1. Repeat the comparison over a whole night, with a sleeping PC and with a lost network.
2. Give the machine supervisor one podssh home for all tunnels in place of two processes for each.
3. Let `compute ssh`, `compute copy` and saved SSH configurations use the same connection.
4. Close the gap at `compute down`: a command on its way can still start for a moment. `podssh mux remove` has no option to wait for the answer of each sent command. Ask for it, or prove zero on our side.
5. Remember a dead address, so that not each command waits two seconds for it.
6. Then change the default of `ssh_backend`. `ssh_backend = "openssh"` stays the way back.
7. Remove the interim program last. The scripts of the build work moved on 2026-12-31. The tools of the lease operator follow after a night beside podssh.

A short command may not become slower. Start-up of the podssh program is part of that figure.

## Consumers

Everybody who uses leased machines. See [Bridge installation](../docs/consumers.md).

## Prove

From `scripts/dot_bridge`, on Linux and on Windows:

```sh
.venv/bin/python tools/speed_compare.py HEAD --group copy --group compute --pairs 9
.venv/bin/python -m pytest -q tests/test_podssh_login.py tests/test_podssh_pool.py
```

Both exit zero. A process list with 30 tunnels shows one podssh process and no interim program.

---

## TOOL-118. Say early when the service changes an address, a method or a field

**Source** A team that uses leased machines, 2026-12-31.
**Category** tooling, **Priority** P2, **Effort** M, **Status** open

---

## Problem

The bridge learns of a changed service at the first failed call. For a lease that can be the renewal, and then hours or minutes are left. The error does not say that an address, a method or a field changed.

## Premise

`dot_bridge contract` checks the shapes on request. No regular check runs it. `wire.py` holds the allowed addresses and names in one place.

## Approach

- Run a small read-only check at a regular time from the lease timer.
- Look at redirects, a new host, 404 or an unknown method, a missing or renamed field, and a certificate that is not public.
- Name the cause: the old value and the value seen now. Keep it apart from a sign-in that ended, the network and an intercepted connection.
- Show it in `doctor`, `compute top` and the events while hours are left.
- Never follow a redirect with a key. Never learn an address from the network.

## Consumers

Everybody who uses leased machines or cloud workers.

## Prove

A stand-in service that renames one field, moves one address and answers 404 gives three different warnings. A real run gives none:

```sh
.venv/bin/python -m pytest -q tests/test_service_drift.py
.venv/bin/python -m dot_bridge contract
```

---

## TOOL-119. Renew leases while the PC is off

**Source** A team that uses leased machines, 2026-12-31.
**Category** tooling, **Priority** P2, **Effort** L, **Status** open

---

## Problem

One grant lasts at most 6 hours, and only the PC renews it. A PC that is off for a night loses its machines and their files.

The team asks for a keeper as a feature. It is a second small guest beside the leased one, which renews listed leases with an access key.

## Premise

The team reports that its own keeper renewed a lease without the PC on 2026-12-31. Nobody here repeated it. A whole night with the PC off is not proven, by the team either.

The operator ruled on 2026-12-31 that these are own accounts on own leased machines, and that nothing blocks this entry. The release already has the network way that the keeper uses: `DOT_BRIDGE_GUEST_PODNET_VIA=warp`.

## Approach

Build it as a command of `compute keep` or beside it. The PC installs the keeper, fills it after a restart and shows it in `compute top` and `doctor`.

- It renews listed leases, itself and the other keepers. New, replaced and ended leases reach its list by themselves.
- It gets only the access key, never the refresh token, and holds it only in memory.
- Its addresses, methods and field names come from the wire table of the bridge. A new table reaches a running keeper signed.
- It never follows a redirect with a key.
- It has only public root certificates compiled in. Behind a proxy that opens TLS the connection fails before a key is sent.
- Its sealed memory keeps the key away from agents with administrator rights in the guest.

What the design has to solve:

- The PC seals the key only for a keeper that it started itself.
- Another user in the container must not read the memory of the keeper.
- A keeper that restarts is empty. Run two, and let the PC say which one is empty.
- The key ends after at most 10 days. Show that date.
- Does anything act on the old end when another computer renewed a lease? Look at warnings, drain, checkpoint and replacement.

Useful at once, without a keeper: `compute keep` says until when the machines live when the PC goes off, and renews earlier on request. Today `compute extend LEASE --to-most` before the PC goes off gives the most time.

**2027-01-01.** That part is in 0.2.5. `compute keep`, `status`, `top` and `doctor` say when kept machines end. `--renew-below` and `keep_lead` set the lead. `compute extend --all --to-most` renews all. The keeper itself is not built.

## Consumers

Everybody who keeps leased machines longer than a day.

## Prove

A leased machine lives through 12 hours with the PC off, and its files have the same digests.

---

## TOOL-120. Keep the TLS of a guest whole, and show when it is not

**Source** A team that uses leased machines, 2026-12-31.
**Category** tooling, **Priority** P1, **Effort** M, **Status** open

---

## Problem

The proxy of the platform ends each TLS connection of a leased machine and opens a new one to the target. The machine trusts the certificate of the proxy, so no program shows an error. The proxy can read each request, with the tokens for GitHub, Cloudflare or Hugging Face in it.

`via: warp` keeps TLS whole up to the target. It is a setting that few people find. When it fails, the guest falls back to the readable way without a warning.

## Premise

MEASURED on 2026-12-31 with `openssl s_client` on a leased machine. `api.github.com`, `chatgpt.com`, `huggingface.co` and `api.cloudflare.com` all show a certificate that `OpenAI, LLC` issued. A direct connection gets no answer. From a PC the same hosts show their public certificates. The team reports public certificates in a guest with `via: warp`.

Nobody claims that the proxy keeps or reads anything. That it can read is the fault.

## Approach

- Make `via: warp` the default for guests, and give `compute up` the option `--via warp|out`. Compare speed and start time first: nothing may become slower.
- Show for each guest in `compute top` and `compute check` whether TLS is whole or readable. One look at the issuer of a public address is enough.
- Warn at once when a guest falls back. Give a setting that allows no fallback.
- Say in the manual what the proxy can read on the default way, plain machines included.

## Consumers

Everybody who puts a token of another service on a leased machine.

## Prove

```sh
.venv/bin/python -m pytest -q tests/test_compute_guest.py -k via
```

On a new guest with default options, `openssl s_client -connect api.github.com:443` shows a public issuer. After the WARP way is cut, `compute top` shows the warning within a minute.

## Correction

**2027-01-01.** `via: warp` is not the default. MEASURED on 2026-12-31: one download through WARP reached 7 to 11 MB/s against 35 to 63 MB/s on the default way. The direct path to WARP was closed on 33 of 33 machines, so a public relay carried it. 0.2.5 shows for each guest whether TLS is whole, adds `--via` and `--no-fallback`, and warns when a strict guest has no network.

Left: a WARP way that is not slower, then the default. The Prove line about a guest with default options waits for it.

---
## TOOL-121. Shorten machine start and replacement, and tell others about a lost lease

**Source** A team that moved over from another lease tool, 2026-12-31.
**Category** tooling, **Priority** P2, **Effort** L, **Status** open

---

## Problem

The team counts 6 to 8 minutes until a machine is ready, against 165 seconds with its old tool. After a replacement it sets up the new machine by hand. Nobody is told when a lease is lost.

## Premise

The figures are the team's own. They are not measured here.

## Approach

- Report a machine as usable when SSH answers, and as ready after all checks.
- Run a set-up script on the new machine of `compute replace` before the name moves, as `compute up --setup` does.
- Run a command of the PC after each new lease and each replacement.
- Call a program when a lease is lost, short or unfit, without a waiting process.
- Say in the preview of `compute replace` that images are missing and how long they take.
- Give people without the bridge one fixed name for a shared machine, with plain SSH.
- Show the Dot credit that is left as a number.
- Make the time of the renewal of kept leases a setting.

## Consumers

Everybody who replaces machines or shares them.

## Prove

```sh
.venv/bin/python -m pytest -q tests/test_compute_replace.py tests/test_lease_events.py
```

A measured start on three new machines names the seconds until usable and until ready.

**2027-01-01.** The time of the renewal of kept leases is a setting since 0.2.5 (`keep_lead`).

## TOOL-122. Stamp 0.2.5: a repaired guest kernel, reliable updates and renewals

**Source** The operator.
**Category** tooling, **Priority** P1, **Effort** XL, **Status** done

---

## Problem

Testers and users of 0.2.4 found faults, filed as issues #199 to #210. The larger ones: a wrong PC clock stopped renewal; the lease timer restarted without end while an app held a launcher; a pending launcher replacement blocked updates; `compute replace --end-old` refused after work on the new machine; installs stopped at the release API limit. Apart from the issues, the guest kernel could show old memory in place of a mapped file, and a late renewal could bring an ended machine back.

## Premise

Each fault was read in the source, seen by a tester or measured at the service. Faults of the joined
tree were found by second readers and whole runs.

## Approach

- New guest kernel and a newer network program in guests, sent to guests that start from older images; reports name guests that still run an old one.
- Renewal by the service's time; a silent timer is replaced; ended machines are looked at again.
- Update, preview and rollback handle a held launcher; a first installation below 0.2.4 is replaced.
- Pinned installs verify tag and commit through Git when the API refuses.
- Retirement of a replaced machine compares with the handover; directory copies update matching files in place.
- Guest route options with and without fallback, and a TLS check for each leased machine.
- A chosen renewal lead and an extension of all kept leases.
- The rendezvous relay tells both sides of a pair to wait. It needs one deployment before the tag.
- A share, job or worker checks each process before it ends it.

## Consumers

Everybody who updates from 0.2.4. Running guests need `compute guest restart`. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2027-01-01 14:47 UTC.** Joined, reviewed and tested. The trials on Windows found two faults. A version report could leave out a launcher that still waits, and the preview of an update counted each open app twice. Both are repaired and have tests. Of six conversations that 0.2.4 left refused after a stop, three went on with an earlier head. The looks at the other three were shorter than the service needs. They are longer now. Speed of the new guest kernel against the old one, 74 starts, compared inside blocks of three starts. 8,000 small files: 0.89 (95 percent 0.83 to 0.96), with a valid control. 20 forks of a 400 MB program: 1.00 (0.92 to 1.09), but fork: no verdict, the control was off (the old kernel against itself 0.92, 0.86 to 0.99). The plain medians are 0.85 (0.73 to 1.02) for the files and 1.12 (0.69 to 1.26) for the fork. The comparison inside blocks was chosen afterwards. Run 3 with the plan written before its first boot follows.

What is not repaired stands in `TOOL-116`.

What stays as it is:

- A client that leaves right after its whole request was sent still has its turn sent and paid once. A repeat of the request finds the same turn.
- A turn that nobody reads is stopped after 5 minutes. This was read in the code and not tried.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 180 commands, 366 options, 29 profile verbs, 71 tools, 160 variants, 25 routes, 190 inputs, 344 files, 283 codes, 1574 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=369 passed=364 failed=0 errors=0 skipped=5
```

- MEASURED live: At GitHub 376b6b06 was installed on Windows and Linux and updated to 0.2.4. On a Windows host, with the real addresses, install.ps1 of that commit replaced first installations of 0.1.15, 0.2.2 and 0.2.4, each one free, with an open client and with a held launcher, and each went back to 0.2.4: 9 of 9. Three new leased guests started from the image of 0.2.4 with the published podnet v0.4.0-beta.34: on the default route, with WARP, and with WARP and no fallback. 113.4 MB were fetched once in 18 to 21 s. Two of them were restarted: nothing was fetched again, and a login worked 211 s after the restart began. A first start took 331 to 402 s with 0.2.4 and 340 to 402 s with 0.2.5. The new relay ran on staging with clients of 0.2.2, 0.2.4 and 0.2.5. Our own gateway took over to an earlier head of 0.2.5 while it ran.
- MEASURED with the full suite on Linux: 376b6b06: umask 077: 23,253 passed, 304 skipped and none failed. Umask 022, second run: 23,252 passed, 304 skipped and one red, test_rotation_and_expired_cursor, which passed alone. Cause, by force: the read waits 0.5 s for the writer of events, and a slow writer lets the short journal of the test rotate in between. The first run under 022 had ten reds and an error in one file, all on one machine and red again there: test_a_stock_login_goes_on_when_the_portal_is_down, test_every_byte_arrives_in_both_directions, test_the_pinned_host_key_of_the_lease_is_the_lock, test_a_tunnel_that_breaks_is_a_lost_connection, test_a_killed_login_leaves_nothing_behind, test_a_login_gets_past_a_portal_that_never_answers, test_a_login_past_a_full_relay_says_nothing, test_many_logins_at_the_same_moment_all_get_through, test_ports_are_forwarded_over_this_way. Red on that kind of machine (OpenSSH 9.6) with this commit and with the one before, green on two others. What in the machine is not traced. ShellCheck and the Go tests passed in the proof. An earlier candidate, 512085f3, had one red under 077, test_conversations_share_their_instructions. Its cause is proven and its repair is in this release.
- MEASURED with the full suite on Windows: 376b6b06: 20,934 passed, 2,245 skipped and one red, which passed alone: test_a_slow_list_of_turns_keeps_no_conversation_closed. Cause, by force: the test lets a client leave after 1.5 s, and on the full host its turn had not reached the service by then. 23 of 25 rules passed there. The other two, go and shellcheck, passed in the proof. At GitHub one of twelve parts had two reds on Windows, which passed alone in the same job. test_readers_while_machines_are_added allows one read in ten to fail, and a slow runner fitted only 9 in: explained by its numbers, not forced. test_a_tool_result_that_lost_its_place_goes_on_elsewhere, cause by force: a closed account opened between two checks of one look, so the log named the wait twice. It was one wait and one turn at each account, the same with 0.2.4.
- Not tried live: A cut in the middle of a turn with the longer looks: the proof is the measured answer time of the service, 1.3 to 1.8 s, and a test in the form of the real record. A relay that loses its memory while one side waits: unit tests only. A network program of a guest that hangs: tests only. An update to the tag 0.2.5 itself, which needs the tag. Two reds of earlier heads have no proven cause and did not come back: a container stop that waits (test_worker_durability, twice, then 160 green runs) and a large frame (test_stream_ends, then 60 green runs under load). A third, test_machine_stream_waits_for_recorded_reset on Windows: red under heavy load on this host, place known, cause open. The stream is released on time, and the answer after it came later than the 8 s of the test. It came back only with full processors and many programs that force writes, and not each time. 0.2.4 takes the same steps and the same time there. Ten tests that need a podssh program for Linux, five that need sudo without a password and three by hand ran nowhere.

## Released

**2027-01-01 16:22 UTC.** Published as `dot-bridge-v0.2.5` at aa6ae5cd. Checked with the public tag:

- a fresh installation on Linux and Windows, and the workflow for the public installation at GitHub
- the updaters of 0.1.15, 0.2.2 and 0.2.4 on both systems
- `install.ps1` over 0.1.15, 0.2.2 and 0.2.4, each one free, with an open client and with a held launcher, with the way back to 0.2.4
- every address that the installers and the updater ask

The rendezvous relay runs build 5 since 2027-01-01 14:50 UTC, before the tag. Its repair is proven by unit tests. Real pairs of clients worked with it.

Two tests that were red once on a full Windows host got the time that the program may take. The release tests over 0.2.2 run to their end on Windows now. A new test starts the real router of a guest and proves that the name of a closed address is refused.

## TOOL-123. Stamp 0.2.6: first starts beside open clients, client setup and plain updates

**Source** The operator.
**Category** tooling, **Priority** P1, **Effort** M, **Status** done

---

## Problem

Three faults of 0.2.5 met users at their first steps. A first `compute up` ended with "Compute admission changed." while a client still had the server of 0.2.4 open, and the machine stayed unadmitted. `install-mcp` reported a failure with Claude Code 2.1.352 on a computer where that client had never run, although the entry was right. A plain `dot_bridge update` stopped at GitHub's hourly request limit.

## Premise

Each fault was made to happen with the published 0.2.5 before its repair.

## Approach

- `compute up` takes a changed admission without a refusal as a reason to prove the machine again. Each refusal leaves a note, so a real one still ends the start.
- The check after the client wrote its file compares our entry, and that no other server was lost.
- The updater reads the public release page when the API refuses, and a suggested retry keeps every option.
- `install.sh` checks its folders before the first change. Build folders have a name and a lock, and the next update removes one without an owner.
- New profile homes are private. Plain `doctor` names open folders and older gateways while signed out.
- Tests wait for the event and not for a time. Each was red under forced slowness in its old form.

## Consumers

Everybody who updates from 0.2.4 or 0.2.5. Clients that stay open should be reconnected. See [Bridge installation](../docs/consumers.md).

## Prove

Run from `scripts/dot_bridge` in the project environment, in a disposable test home.

```powershell
.venv/Scripts/python.exe -m dot_bridge.docs --check
.venv/Scripts/python.exe -I -B tools/naming_check.py inventory --tree rel020
.venv/Scripts/python.exe -I -B tools/naming_check.py fixtures --tree rel020
.venv/Scripts/python.exe -m pytest -o addopts= -q -p no:cacheprovider tests/test_names_020.py tests/test_setup_recipe.py tests/test_lease_names.py tests/test_lease_repair.py tests/test_release_homes.py tests/test_distribution.py tests/test_release_notes.py
```

Require exit zero from every command.

## Closing

**Closed 2027-01-02 03:53 UTC.** Reviewed and tested. The first live trials found two faults that no test had shown. compute up --resume took a network measurement of our own lease timer for a foreign change. A new Windows server showed that a linked settings file was refused for the built-in Administrator. Both are repaired. Tests that depended on the speed of the computer wait for the event now. Two counter-checks looked whether a repaired test still fails for a real fault. One did not, and it was repaired again.

What is not repaired stands in `TOOL-116`.

```text
-m dot_bridge.docs --check: exit 0. Bridge coverage 100%: 180 commands, 366 options, 29 profile verbs, 71 tools, 160 variants, 25 routes, 190 inputs, 344 files, 283 codes, 1574 examples
-I -B tools/naming_check.py inventory --tree rel020: exit 0. verdict: PASS
-I -B tools/naming_check.py fixtures --tree rel020: exit 0. 133 fixtures verified
pytest of the seven files on Linux: exit 0. TOTAL first pass: tests=370 passed=365 failed=0 errors=0 skipped=5
```

- MEASURED live: At GitHub the commit was installed on Windows and Linux and updated to 0.2.5. On a Windows server, with the real addresses, install.ps1 of that commit replaced first installations of 0.1.15, 0.2.2, 0.2.4 and 0.2.5, each one free, with an open client and with a held launcher, and each went back to 0.2.5: 12 of 12. These installations, the updates with old data on Windows and the first Linux runs of them used 62905e96 and fb426d7b, the addresses fb426d7b: the same program and installers byte for byte. Updates with old data from 0.1.15 over each release since, forward, back and forward again, passed on Linux and Windows. On a leased guest a first compute up with a lease timer of 0.2.4 in the middle was ready after 382 s. compute up --resume, while the timer stored its network values each second, ended with exit 1 in 2 of 2 tries without the repair and was ready in 2 of 2 with it. The setup of Claude Code 2.1.352 and 2.1.358 was tried by hand for a user, for one project and with a settings file of an older version.
- MEASURED with the full suite on Linux: 09724a70: umask 022: 23,425 passed, 316 skipped and none failed. Umask 077: 23,426 passed, 315 skipped and none failed. Each run had machines with podnet and with Claude Code 2.1.352. Skipped under 022, by kind: 182 other systems only; 45 built release wheels, run apart; 32 real addresses, run apart; 31 a podnet or podportal program; 15 other reasons; 6 known faults and limits with a test; 5 sudo or a private mount. ShellCheck and the Go tests passed in the proof. These are the second whole runs of this commit, on machines without other work. The first ones, on busy machines, had one red each. Under 077, 23,425 passed and test_waiting_conversations_survive_a_restart was red: a fault of the program, older than this release and the same in 0.2.5. A gateway that stops gives its open answers 2 s for their last event, and one of six was cut without it. It is not repaired here and stands on the release page. Under 022, 23,438 passed and test_superseded_broadcast_reads_whole_replacement was red: a helper of the test gives each step 4 s. Its cause was shown under forced slowness, and the repair follows right after the release. The reds of earlier heads with the same program stand with Windows.
- MEASURED with the full suite on Windows: 09724a70: the whole suite is green on exactly this commit on Windows at GitHub: 23,364 tests in 644 files, 2,271 skipped, run 53238436550. On two servers of our own, without a desktop and with the built-in Administrator, the whole suite ran on 62905e96, whose program is the same byte for byte: 21,064 passed, 2,282 skipped, and 15 tests red. On 09724a70 the 20 files that were red or changed ran again on both servers: 717 and 717 passed and none failed. The other files were not run again there. Every red of the heads with this program, on Linux, Windows and at GitHub, with its cause: test_release_notes_describe_the_scheduled_check_upgrade: the release notes lacked the sentence on the scheduled check of 0.2.2, which a test asks for. test_an_installer_is_known_by_its_run_word: the command line of a new process is empty for a moment on Linux, and the test looked then, red in the old form and green in the new one under the same forced slowness. test_readers_while_machines_are_added: ssh.exe of Windows reads the file directly and met the moment of an exchange in 1 of 4 reads on a slow runner; our own readers had no failure. Once the nine programs of the test had not ended after 63 s on a full server; the longest write is measured since then, repaired without a forced proof. test_the_place_of_a_dead_gateway_ends_after_one_period: on Windows the launcher of Python ends before the program behind it, which still held its place, red in the old form and green in the new one under the same forced slowness. test_a_direct_installation_on_windows_needs_the_timer_to_be_ended_first, test_an_installation_that_a_timer_broke_is_repaired_without_its_own_command, test_dot_bridge_update_works_beside_the_timer_of_the_release_before, test_k01_crossed_uv_roots, test_the_windows_installer_works_beside_the_timer, test_wheel_without_checkout: uv runs without the network in this test, and the fresh guest had none of the packages in its cache. test_handoff_preserves_slow_request: the start of a new gateway took longer than its 30 s on a server at full load. That limit belongs to the program and is not repaired: it is open for the next version, and the old gateway went on. test_processes_that_log_to_one_file_keep_every_row: four writers needed more than 60 s for 4,000 rows at full load with a virus scanner, red in the old form and green in the new one under the same forced slowness. test_the_registry_names_the_packages_of_this_user: a Windows without a desktop has no list of app packages. test_real_installer_repairs_uv_tool_list: the newer Windows exchanges the launcher of a running client, which older ones refuse; proven on both with the real launcher. The first new form of the test then looked for the old folder at its old place. test_a_janitor_during_the_close_keeps_the_confirmed_archive, test_a_later_look_after_the_janitor_still_ends_the_worker, test_explicit_close_recovers_release_before_receipt: a close answers busy while the idle watcher releases the same slot, and the test did not ask again, red in the old form and green in the new one under the same forced slowness. test_terminal_matrix: the first look came before all files were there, and the test did not ask again, red in the old form and green in the new one under the same forced slowness. test_ten_thousand_missing_files: 10,000 looks took 15 and 16 s instead of 10 at full load with a virus scanner, none of them waited, red in the old form and green in the new one under the same forced slowness. test_waiting_conversations_survive_a_restart: a fault of the program, older than this release and the same in 0.2.5: a gateway that stops gives its open answers 2 s to write their last event, and on a full machine one of six was cut without it. The client sends the same request again. test_superseded_broadcast_reads_whole_replacement: a helper of the test gives each step 4 s, and on a busy machine the background work of two workers took longer, red in the old form and green in the new one under the same forced slowness. The older Windows host ran six of these files on 62905e96: 275 passed, none failed. Skipped on our servers, by kind, in seven of the eight result files: 1959 other systems only; 110 other reasons; 42 built release wheels, run apart; 41 a podnet or podportal program; 32 real addresses, run apart; 4 sound and video; 2 sudo or a private mount. The tests of sound and video cannot run there and ran on Linux and at GitHub. 24 of 25 rules passed there, ShellCheck among them. The Go tests passed in the proof.
- Not tried live: The live trial of the first start had the repair of the start, but not the last three commits after it. Nine of the eleven measured fields that the timer may store were proven by tests only. An update on a real PC from an installed 0.2.4 with an open client while a guest is leased. install-mcp --scope local from a subfolder of a Git repository still reports a failure: see the known limits. A client that does not repeat by itself, after a gateway cut its answer: tried were Codex 0.172 and 0.180 and the clients of our tests. An update to the tag 0.2.6 itself, which needs the tag.

## Released

**2027-01-02 05:05 UTC.** Published as `dot-bridge-v0.2.6` at 5f684dd5. Checked with the public tag:

- a fresh installation on Linux and Windows, and the workflow for the public installation at GitHub
- the updaters of 0.1.15, 0.2.2, 0.2.4 and 0.2.5 on both systems
- `install.ps1` over 0.1.15, 0.2.2, 0.2.4 and 0.2.5, each one free, with an open client and with a held launcher, with the way back to 0.2.5
- every address that the installers and the updater ask

The release page names two limits that were found after the last commit: a login with `--route rendezvous` on Windows, and an open answer that a stopping gateway cuts on a busy computer.

Two repairs follow the release. The test helper that was red once on a busy machine guards each step with 60 s. The check of the manual gives PowerShell 240 s.
