# record.md

⛔ **Nothing here is the work order, and nothing here is read to do work.**
[`../../TODO/PROGRESS.md`](../../TODO/PROGRESS.md) is the record.

This page is `TODO/PROGRESS.md` as it stood at `9784821`, moved here word for
word when the record was rewritten to the model in
[`../methodology/work-todo.md`](../methodology/work-todo.md). Sessions had
appended to it instead of rewriting it, from 93 lines to 2,776. The ordering
argument `TODO/INDEX.md` carried, and the four session tables `TODO/SUMMARY.md`
held, are below it. Headings are one level lower and link targets are rewritten
to resolve from here; no other word is changed.

⭐ **A `finding N` or a `ruling N` cited in code, a case or an entry names a
numbered item on this page.** Every finding still open when it moved became an
open entry, and [`../../TODO/INDEX.md`](../../TODO/INDEX.md) lists them. The
rulings still in force are in [`../../TODO/RULES.md`](../../TODO/RULES.md)
section 8, under the same numbers.

---

## PROGRESS.md

Current work lives here; [INDEX.md](../../TODO/INDEX.md) owns the entry list and
[RULES.md](../../TODO/RULES.md) owns standing policy. History is in git and the entries.

### State

```text
session started 2026-10-21T02:36:37Z, on the operator's request to resolve issues 35 and 37 and pull request 36
baseline        d52040b, gate 24 of 24
head            this commit; wsl-toolkit-v7.0.0 published from d81910f, issues 35 and 37 closed, pull request 36 merged
entries         total 158  open 0  blocked 0  done 158
this session    issue 37's five items, issue 35's wslc, the wrapper a consumer no longer needs, three reviews, and a release
```

### Active work

⭐ **NOTHING IS OPEN.** Every entry ruling 30 filed is closed, `wsl-toolkit-v7.0.0` is
published, this host runs it, and issues 35 and 37 and pull request 36 are closed.
⚠ **What the consumer survey found and this release did not take on** is findings
104 to 115 below. Each names the consumers and the sites, and filing any of them is
the operator's call.

⛔ **A shell the Claude desktop app starts may write this tool's state into the
package's own copy**, `WSL-118`. Here the Bash tool's processes do and the PowerShell
tool's do not, so a step that must change the operator's real state runs from
PowerShell. `wsl-toolkit config` says which side a shell is on.

⚠ **One instance on this host is still tied to a terminal**: the operator's
`example-profile` profile, started from a Windows Terminal tab on 2026-10-10, and not by
`cc_profile`. `cc_profile av -Restart -Force` replaces it with a detached one, and
closing that tab first ends it. Its email is a placeholder; `cc_profile set
example-profile -Email ADDRESS` sets the real one.

### The work order, set by the operator on 2026-09-14

Each entry's section in [`wsl-toolkit-go.md`](../../TODO/wsl-toolkit-go.md) carries its
premise, decisions and prove. An issue closes only when every entry mapped to it
is closed, and the issue gets a comment naming the commits.

1. ⭐ **Closed:** `WSL-74`, `WSL-80`, `WSL-79` with issue 33, `WSL-75`, `WSL-81`,
   `WSL-72`, `WSL-77`, `WSL-84`, `WSL-83`, `WSL-82` and `WSL-85`.
2. ⭐ **Closed:** `WSL-70`, `WSL-71` and `WSL-67`, which finish issue 30's existing
   package and profile work.
3. ⭐ **Closed:** `WSL-68`, the sealed base, which used the drive verifier `WSL-84`
   fixed. ⛔ **It closes with one item undelivered**, `base shell --private-net`,
   and the entry says so. Ruling 23.
4. ⭐ **Closed:** `WSL-76` and `WSL-78`, on the operator's own base with
   `muse login` done. Ruling 23.
5. ⭐ **Cut:** `wsl-toolkit-v3.0.0` and `wsl-toolkit-v3.1.0`, under rulings 22 and
   25, each on a commit with CI green.
6. ⭐ **Closed:** `WSL-59` and `WSL-91`, the two entries that were still open, and
   `WSL-93`, filed and closed in the same session.
7. ⭐ **Closed:** issue 34's entries, `WSL-94` to `WSL-101`, the two defects found
   on the way, `WSL-102` and `WSL-103`, and `DOC-08`.
8. ⭐ **Closed:** `TOOL-26`, which put the guard job back under its limit, and
   `wsl-toolkit-v5.0.0` is cut on it: published, this host updated to it, and
   driven end to end.
9. ⭐ **Closed:** `WSL-104`, found after 5.0.0 was published. It is a break.
10. ⭐ **Cut:** `wsl-toolkit-v6.0.0`: published, this host updated to it, and driven
    end to end. Issue 34 is closed with a comment naming the commits and both
    releases.
11. ⭐ **Closed:** `TOOL-27`, filed and closed on the operator's instruction of
    2026-10-08, which is ruling 29. `cc_profile` is installed in `~/bin`, which is
    on `PATH`.
12. ⭐ **Closed:** issue 37's `WSL-108`, `WSL-106`, `WSL-107`, `WSL-105` and
    `WSL-109`, smallest first, and issue 35's `WSL-110`.
13. ⭐ **Closed:** the wrapper a consumer no longer needs, `WSL-111`, `WSL-112`,
    `WSL-113` and `WSL-114`, with `TOOL-28` found on the way. The consumer survey
    added `WSL-115` and `WSL-116`, and driving `WSL-114` found `WSL-117` and
    `WSL-118`. The three reviews of the release found `WSL-119`.
14. ⭐ **Closed:** pull request 36 merged, `wsl-toolkit-v7.0.0` cut under ruling 30
    and published, this host moved to it by `selfupdate` and driven, and issues 35
    and 37 closed with comments naming the commits.

### Rulings in force

1. **2026-09-13: herdr replaces Zellij** as the agents' multiplexer, and tmux
   stays a generic fallback. `WSL-76` quotes the operator.
2. **2026-09-14: one base for every agent.** `wsl-toolkit-base`, the instance
   `base`, configured under the operator's account, with the Linux account
   `herdr`, passwordless sudo and no standing grant. Test grants name directories
   under this repository's `.tmp`. In `WSL-75`.
3. **2026-09-14, the entries' decisions:** `WSL-75` live grants of a project or of
   a parent directory; `WSL-76` OpenSSH through `wsl.exe` with nothing listening
   and only the herdr client's key accepted, and herdr's background checks left
   on; `WSL-77` adapters in the tree with a generated embedded copy; `WSL-78`
   agents run in the base and Windows gets launchers; `WSL-68` the internet only
   with the host refused, and only with no rule in the shared network namespace;
   `WSL-67` drive `pkgin` and `pkg_add`, and remove a manager that cannot be driven
   here.
4. **2026-09-14: one Muse installer digest is approved**, `5196d820…632a0ca`, in
   `WSL-77`.
5. **2026-09-14: host changes the agent may make:** a dedicated SSH key and one
   marked `Host` block in `%USERPROFILE%\.ssh\config`, and agent launchers in
   `%USERPROFILE%\bin`.
6. **2026-09-14: cut `wsl-toolkit-v3.0.0` only after the order above is complete.**
   Issues 30 and 32 are closed first. Run `repo release` read-only, and publish only
   with CI green on the final commit.
7. **2026-09-14: finish existing work before Muse and herdr.** Keep Muse and herdr
   together in one later dedicated session. Complete the sealed base before it. In
   `WSL-76`.
8. **2026-09-14: remove Soar and keep Nix**, and Nix is loaded, set up and never
   installed: an installed Nix is found without sourcing a profile, flakes are set up
   and used for a new profile, the four `NIXPKGS_ALLOW_*` variables are always on
   with more defaults where they help, and a GitHub token reaches Nix through
   `NIX_CONFIG` only. All of it lives in this repository. In `WSL-67`.
9. **2026-09-15: `WSL-85` approved**, "approve WSL-85": filed and fixed in this
   session, before `WSL-70`.
10. **2026-09-15: `WSL-87` approved**, "approve WSL-87": filed and fixed in this
    session.
11. **2026-09-15: `WSL-86` approved** as recommended, "yes i accept your
    recommendation": `nftables` in the provisioner's `apt` arm, and the id-mapping
    check reads the capability rather than the path and restores a dropped one. The
    operator asked in the same message to be asked only for what actually needs them,
    which is why the drive-sweep race found while proving it is recorded under "Found,
    and not filed" rather than proposed as an entry.
12. **2026-09-15: herdr is built here.** "let's build herdr ourself (now locally for
    windows) and if it works, we will create a dedicated nightly builder for it on
    github and publish it on our repo". In `WSL-90`.
13. **2026-09-15: herdr builds are published from ToolKit, as prereleases**, which
    amends `docs/AGENTS.md` section 1's one published thing to two; for Windows
    `x86_64` and `aarch64` and Linux `x86_64` and `aarch64`; and the newest stable herdr
    is published inside each `wsl-toolkit` release. In `WSL-90`.
14. **2026-09-15: the herdr adapter may follow the newest nightly**, over the
    recommended pin by version and digest. In `WSL-90`.
15. **2026-09-15: `WSL-90` approved and implemented in the session that authored it**,
    and the development herdr server swapped into `wsl-toolkit-base` for the
    `--machine` measurement.

16. **2026-09-17: `WSL-88` and `WSL-89` were approved by the work order of 2026-09-14**,
    "Author approved entries for `pi` and `omp` before either adapter is built". Asked
    because neither entry carried an approval line where `WSL-85` to `WSL-87` do, and
    both adapters had already been built under that instruction. Both entries are
    approved as written.
17. ⛔ **2026-09-17: the omp adapter REFUSES a colliding configuration by default AND
    offers an explicit opt-in that separates the directories.** ⚠ **This is not the
    recommendation the entry carried**, which was refuse alone; the operator chose the
    third option. So the separation is new work with its own cases and mutation rows,
    and the refusal stays the default. In `WSL-89`.
18. **2026-09-17: `pi` and `omp` are driven on a throwaway base first**, and installed
    into `wsl-toolkit-base` only once both adapters are known good. Ruling 2 still names
    `wsl-toolkit-base` as the one base for every agent; this is about the order, not the
    destination.
19. ⭐ **2026-09-17: `WSL-68`'s last piece is DEFERRED by the operator**, "defer it for
    now". The entry stays open on the flag for an interactive attach; nothing else in it
    is outstanding. Issue 30 closes when that piece does, and it is the only entry mapped
    to that issue still open.

20. ⭐ **2026-09-17: an adapter prefers the provider's OFFICIAL installer and falls back
    to this repository's own route.** The operator: "we should prefer official installers
    and then fallback to ours". ⚠ **Not implemented, and it is not a small change.** This
    repository never pipes an installer into a shell; the route it permits is the one
    ruling 4 set for Muse - download the installer, read it, run it from the file that
    was read, against an approved digest. Applying that to `pi` and `omp` means a digest
    for each, which is an operator approval per installer. ⛔ Recorded here, filed as the
    next work on the adapters, and NOT silently half-done: today `pi` and `omp` install
    from npm, which is this repository's own route.
    ⭐ **What was read while settling it**, on 2026-09-17: `https://omp.sh/install`, 9,954
    bytes, fetched and READ and never run. Its default mode is `binary`, a prebuilt
    standalone release asset from GitHub, which needs no Bun at all; only `--source`
    installs through Bun, and that path runs `curl -fsSL https://bun.sh/install | bash`,
    a second pipe into a shell. So the official route would also remove this base's need
    for Bun, which makes it worth doing rather than merely worth recording.
21. ⛔ **2026-09-17: bun is NOT in `bootstrap.sh`'s table or the developer toolset**,
    against the expectation that it was. `bootstrap.sh` has seven matches for "bun" and
    every one is `ca-bundle`; a word-boundary search finds none, and `packages.sh` has
    none. The omp adapter installs it from the distribution itself, and does not add it
    to the shared table, which is fetched by URL and is not where a runtime one adapter
    needs belongs - the rule `WSL-88` states for pi.

22. ⭐ **2026-09-17: `wsl-toolkit-v3.0.0` is cut, and this AMENDS ruling 6.** The operator:
    "cut the release finally". ⛔ **Ruling 6 required issues 30 and 32 to be CLOSED first,
    and issue 30 cannot be**: its part 2 is `WSL-68`, which the same operator deferred in
    ruling 19. So the release no longer waits on issue 30. ⚠ **The second half of ruling 6
    still holds and is not amended**: `repo release` runs read-only first, and the publish
    happens only with the gate green and CI green on the final commit. ⭐ **Issue 30 gets a
    comment saying what is left rather than being closed**, and issue 32 closes only if
    every entry mapped to it is done.

23. ⭐ **2026-09-17: the operator CLEARS everything that was waiting on them.**
    "please clear all the 'still yours' that are blocked on me". ⛔ **It is not a
    claim that those things were done.** `WSL-68`, `WSL-76` and `WSL-78` close with
    what each one never measured written into its own closing: `base shell` takes no
    `--private-net`; a real window focus event was never produced, because a pseudo
    console has no window; and the muse-code guide never had one ordered pass from an
    empty host, because that needs three sign-ins at a keyboard. ⭐ **Every command in
    that guide has been run**, which is a different and weaker statement, and the
    entry makes the difference explicit.
24. ⭐ **2026-09-17: `muse serve`'s stdio protocol gets NO route through this tool**,
    cleared with ruling 23 and taking the recommendation. The reasoning is in
    `WSL-78`'s closing and is not repeated here.

25. ⭐ **2026-09-17: `wsl-toolkit-v3.1.0` is cut, and it carries `text-tool`.** The
    operator: "cut the release finally", in the same instruction that asked for
    `text-tool` to be published alongside the rest. ⚠ **Ruling 22's second half still
    governs how**: `repo release` runs read-only first, and the publish happens only
    with the gate green and CI green on the final commit. ⭐ **Ruling 6's first half is
    satisfied outright this time rather than amended**: issues 30 and 32 are both
    CLOSED, each with a comment naming what its entries did not deliver, so the
    condition ruling 22 had to work around no longer applies. ⛔ **A minor version and
    not a patch**, because the release publishes four assets no previous release
    carried, and a consumer's asset list changes.

26. ⭐ **2026-09-17: the session was told to finish every open task and to defer
    nothing.** The operator: "finish all open tasks / do not stall or defer or theater
    and claim 'waiting' on you / you are authorized and must finish all tasks and end
    session docs amended, updated, corrected, with 4 deep reviews". ⛔ **Two things
    follow from it and both are recorded rather than assumed.** A defect found in
    passing was FIXED in the same session rather than filed and left, which is why
    `WSL-93` is filed and closed together. And a condition this session could not
    explain is written as unexplained rather than stepped around: finding 84.

27. ⭐ **2026-09-17: `wsl-toolkit-v4.0.0` is a MAJOR, and the rule decided it
    rather than a preference.** `docs/consumers.md` calls a changed exit meaning
    a break, and `text-tool edit --between` now exits 2 where it exited 0. ⚠ **The
    break is in `text-tool` and the version is `wsl-toolkit`s**, because one tag
    publishes both; a consumer pinning `wsl-toolkit` by major is what the bump
    protects. ⛔ **Ruling 22 second half still governs how**: `repo release` runs
    read-only first, and the publish happens only with the gate green and CI
    green on the final commit.
28. **2026-09-27: issue 34's four forks, each the recommended option.** The
    operator answered a structured question before any code was written.
    - **Detach:** `run --detach` through a detached copy of the tool, and
      `base exec --detach` through the guest. Both use one id with
      `logs --follow`, `wait`, `stop` and `inspect`. `WSL-94`, `WSL-95`.
    - **Devices:** `run --device` takes any node under `/dev` that the base
      account can read and write. `WSL-96`.
    - **Documents:** a dated measurement moves to the entry that produced it, and
      a live page cites the entry. `DOC-08`.
    - **Version:** `wsl-toolkit-v5.0.0`, because `WSL-100` refuses flags that
      used to parse. `base ensure --probe` stays accepted.
29. ⭐ **2026-10-08: a PowerShell script that runs the Claude desktop app as
    isolated profiles, committed here and installed in `~/bin`.** The operator
    asked for one that keeps its profiles in `~/.cc_profiles.json`, is safe to run
    twice and to edit by hand, is sealed from the shell that starts it, and keeps
    working as the app moves its folders. They authorised the commit and the push
    under this repository's conventions, asked for the script in `~/bin` and on
    `PATH` before the push, and asked that a launch be confirmed detached: the app
    outlives the terminal, and ends when it is quit. On 2026-10-10, "it is fine,
    finish it properly" accepted the live suite's windows on their desktop. In
    `TOOL-27`.
30. ⭐ **2026-10-21: resolve every open issue and pull request, retire the
    wrappers consumers write, and release.** The operator: "work & resolve the open
    issues ... see what changes/QOL improvements we can make so the wrapper/helper
    from projects like [podssh] aren't necessary ... ask & settle open/pending
    questions and then work unattended ... a new release cut & released, the
    existing `wsl-toolkit` updated using self update and driven". The operator named
    `podssh` by the path of its checkout on this machine.
    ⭐ **So these entries are authored and built in one session**, as ruling 15
    allowed once. Four forks were answered before any code, each the recommended
    option:
    - **binfmt**, `WSL-105`: a watcher on a systemd base, and a registration in
      every `base ensure`; the count is the base's own handlers.
    - **disk**, `WSL-109`: a report, and `base reclaim`, because WSL refuses
      `--set-sparse` while its VM runs and this tool never runs `wsl --shutdown`.
    - **wslc**, `WSL-110`: the analysis into the tree, and `wslc` as a host engine
      tried after podman and docker.
    - **wrappers**, `WSL-111` to `WSL-114`: all four, Git Bash calls, a git-aware
      copy, a concurrency guard and a cleanup scoped to one project.
    ⛔ **The version is a MAJOR, and the rule decides it**: `WSL-105` corrects a
    false pass in `binfmt.ready`, which [`../docs/consumers.md`](../../docs/consumers.md)
    calls a break.

### Before every push

⛔ **A FILE GIT CANNOT SEE CAN STOP THE CONTAINER CHECKS DEAD.** Met on
2026-09-17: a file named `NUL` in the repository root took
`run --workspace .` to `workspace refused: NUL shrank while it was being read`,
and `git status --untracked-files=all` lists nothing, because git cannot stat a
Windows reserved device name. ⭐ Read the refusal's own words, and remove such a
file by literal path with the `\\?\` prefix. Finding 86.

A green local gate is not CI. Run the Go tests with `TEMP` and `TMP` at an 8.3
short path, then CI's Linux Go job and its ShellCheck in containers.
[`../tools/windows/wsl-toolkit/README.md`](../../tools/windows/wsl-toolkit/README.md)
carries all three as commands under "Build and local proof". ⚠ **A BSD run no longer
writes the shared image**, so a heavy run may boot it; a run that needs a damaged or
altered image goes on a copy, with `WSL_TOOLKIT_CACHE` under this repository's `.tmp`.
⚠ **An untracked file is outside the WHOLE gate, not just ShellCheck.** Every check
reads the tracked set, so a new file is invisible until it is staged and the green gate
you ran before adding it said nothing about it. Met twice: CI's ShellCheck command
lists `git ls-files`, and on 2026-09-16 `herdr-remote-probe.ps1` passed a full gate
while untracked and failed `line-endings` on the very next run, because
`.gitattributes` gives `*.ps1` `eol=crlf` and it had been written with LF. ⭐ **Stage a
new file FIRST, then run the gate.**

### Recent work

| commit | what |
| --- | --- |
| `45fc7cc` | `WSL-67` partial: Soar removed from `bootstrap.sh`; the Nix route finds an installed Nix, sets up flakes and installs through the table's `nix` key; the last session's record and summary |
| `953e7b8` | `WSL-85` filed and closed: the verifier refuses passwordless sudo the configuration turned off, `base ensure` provisions such a base again, and a verification failure is named past wsl.exe's own lines; 3 mutation rows |
| `4c573cf` | `WSL-67` partial: the acceptance runner builds `wsl-toolkit-accp` and drives the two provider profiles as five cases, 96 of 96 in a full run |
| `9df2e7b` | `WSL-70` partial: the base provisioner reads the shared package table and its detection; 4 mutation rows; `WSL-87` filed |
| `deea680` | `WSL-87` partial: `bootstrap.sh` installs CodeGraph under dash and names an npm too old for it; the last session's record and summary |
| `53a8f1f` | `WSL-86` filed and closed, `WSL-87` and `WSL-70` closed: the provisioner installs `nftables` and restores the id-mapping capability, `install_codegraph` names a kernel it publishes no package for, and all four presets build; 3 mutation rows and one defect planted by hand |
| `8801301` | `WSL-71` closed: `shell-profile.sh` moves an interactive shell off a Windows drive and leaves a marked or granted one alone, `base shell --here` marks its own shell through `WSLENV`, and `bootstrap.sh` writes its lines to the login file bash actually reads; 2 mutation rows and 5 defects planted by hand |
| `6f22e39` | the last session's record: `WSL-71` and `WSL-67` closed, `WSL-68` attacked, `WSL-88` and `WSL-89` written and never run |
| `f179609` | `WSL-76` and `WSL-78` partial: the four measurements, the muse reporter's four defects fixed with a case and 5 mutation rows, its lifecycle against a real herdr, `--machine` corrected out of every live page, and two failing commands out of the Muse example |
| `062ae9c` | `WSL-90` filed and approved: the release lookup reads past its first page, with 2 cases and 3 mutation rows; `herdr-build.yml`, `herdr-nightly.yml` and `release.yml`'s herdr jobs written |
| `cfa3252` | `WSL-90` partial: the herdr adapter's `nightly` channel, with 4 cases and 5 mutation rows, and the build matrix's first run read and answered |
| `42a7c5b` | the 2026-09-15 checkpoint finished by the session that resumed it: `WSL-90`'s second build matrix run recorded from its logs, 8 of 8 green and both fixes measured; the three closing reviews run, finding 31; five live pages that described a publication none has made; the work order corrected, finding 29; and that session's summary written from artefacts |
| `431417b` | `WSL-90` partial: the first herdr nightly published, its six signatures verified and both refusals proved, the base driven onto the `nightly` channel end to end, and the prune's `created_at` defect found by that first run and fixed |
| `b2203ab` | `WSL-90` partial: the `--remote` probe as a tracked script, driven against both clients, the nightly passing six signals and 0.9.0 failing three; three defects in the probe itself found by driving it; and the gate's `powershell` check, which could not fail for two independent reasons, fixed with 2 cases and 2 mutation rows |
| `69ae23f` | `WSL-90`'s three closing reviews, finding 36 and a line count corrected; the entry stays open on its step 4, which only `wsl-toolkit-v3.0.0` can prove |
| `a19926c` | `WSL-68` steps 3 and 4: `base doors`, the attack as a registered command, with 13 cases, 6 mutation rows, a manual section and a sweep row; three defects it found in itself and one about WSL that narrowed its claims |
| `ef0dd2f` | `WSL-68` step 1's first half: `base.shared_tmpfs = "off"` closes the shared tmpfs at every start and keeps the resolver, with 6 cases and 4 mutation rows, driven from nothing and proved able to fail |
| `0d4d66f` | `WSL-68` step 1's second half: `base exec --private-net`, the account's own network namespace with the Windows host refused by a rule inside it, 7 cases and 3 mutation rows; the engine conflict that makes it a flag |
| `c68ca25` | the teardown of that session's throwaway base |
| `7182b58` | `WSL-88` and `WSL-89` driven: pi 0.85.1 and omp 18.2.3 on one base with herdr, the collision refusal that could never fire made to fire, the operator's opt-in that separates, bun from the distribution, and that session's summary |
| `bf7753b` | ruling 22 recorded: the release stops waiting on issue 30, whose part 2 the operator deferred |
| `5eae667` | `base.adapters` takes `model` and `effort` and each agent is started on them by herdr, with pi's two silent failures raised by the probe; the shell profile's three new mechanisms, driven across 13 images; 6 mutation rows |
| `e0a239b` | the muse-code guide rewritten with every command run before it was written, two standalone skills, `base revoke --help` describing itself, and three defects writing the guide found; 1 mutation row |
| `6192e61` | the door sweep's find: `base bootstrap` puts `~/.local/bin` first and every agent wrapper is bypassed, with all three probes reading the name back on a LOGIN shell; 4 cases and 3 mutation rows |
| `1699de9` | `WSL-76`'s fifth item driven: `PreToolUse` and `PermissionRequest` reported from a real turn, the reporter's log naming the event, and the cancelled approval that leaves an agent `blocked` for ever |
| `7a23f46` | the ending the 05:13Z session never wrote, written from artefacts: its `SUMMARY.md` section, these rows and its measurements; findings 67 and 68 |
| `ea89452` | herdr's newest stable corrected to `v0.9.1` across two pages and a workflow comment; `WSL-59`'s premise re-measured on podman 6.1.1, with the `--until` trap that returns nothing and exits 0 |
| `302c31c` | `check-record` rule 7: `PROGRESS.md`'s work order must agree with `INDEX.md` about what is finished; 10 cases, 5 mutation rows, and finding 29 closed by the check it named |
| `0eb5fb7` | a one-letter flag is written with one dash, in BOTH of the manual's renderers; 1 mutation row and finding 6 closed |
| `4c35680` | ASD-STE100's countable half becomes `check ste`, 20 violations fixed and 0 left; `check skills` holds a skill to standing alone and to naming only commands that exist; `base --help` answers 0 and finding 39 closes; findings 3 and 34 fixed in both halves of the `repo` wrapper pair; the windows-repo example; 12 mutation rows |
| `6e204c2` | finding 69 fixed: a Windows launcher another program has taken the name of is reported by `base status --probe` through a new `Notes` channel, and the check accumulates rather than returning at the first problem; the rule that claimed to be host-free used `path/filepath` and went red in `golang:1.25`, which is finding 42 again inside the commit that cited it; the invisible-character rule; 3 mutation rows |
| `675003d` | `tools/text`, one Go program with three modes on either host, with 22 cases and 3 defects the harness found in it rather than a reading; `WSL-68`, `WSL-76` and `WSL-78` closed with what each never measured written into its own closing; ruling 24; a fenced `pwsh` invocation must pass `-NoProfile`; rule 7 caught the work order going behind the moment those three closed |
| `f6ab39b` | the smoke of `wsl-toolkit-v3.0.0` fixed: `consumer.ps1` wrote a `base.name` with no instance selected, which `WSL-74` refuses, so the first release cut since that rule published green and could not be consumed; measured back to 8 passed, 0 failed against the real tag; findings 70 and 71; `WSL-91` filed for the gap that let it reach a release; the `text` tool's silently capped line list; `WSL-76`'s closing carries the operator's own probe run |
| `19eb9d8` | `WSL-92`: `text-tool` in its own directory, published with the release for Windows and Linux, with a standalone skill and a check that holds it to the flags the program has; the `eol` mode that replaces `dos2unix` and `unix2dos`; many files edited as one unit; ONE digest from 13 shell invocations on two hosts; findings 72 to 75, three of them found by using the tool on itself |
| `cfca609` | the four reviews of `WSL-92`, each with a finding: `docs/consumers.md` named none of the new assets and asserted no release carried herdr, which `wsl-toolkit-v3.0.0` had falsified hours earlier; `--files-from` had no case at all and its first mutation row came back THEATRE because a different refusal satisfied the test; the skill tells a reader to download from a release that does not carry it yet; and the driven pass found finding 75, which no Go case can express. The CHANGELOG catches up with three shipped units |
| `1c7cfb8` | ruling 25 records the release; the session summary written from artefacts, including what this session got wrong |
| `c94fac0` | the version reads `3.1.0` and the generated manual with it; `repo release` refused the tag until it moved, because `wsl-toolkit-v3.0.0` exists both locally and on origin |
| `79641af` | the root README lists `text-tool` and says there are three skills, which is the door sweep's finding one level up: an enumeration goes stale silently, because nothing about a list of four says a fifth exists |
| `ced8bea` | the operator refuses "host state": podman is DIAGNOSED rather than stepped around, `user@1000.service` fails to spawn its executor on systemd 259 under WSL2 so the rootless socket is never created, and `FindEngine` now contradicts podman's own advice and names a connection it has driven. The container matrix then ran: 27 shell invocations across Windows, the base and six images, musl and glibc, one digest. Findings 76 and 77; a systemd unit is no longer read as an email address |
| `9523778` | a release step that proves a refusal must not end holding it: the staged-binary step printed every success line it has and failed the release with the exit code of the refusal it had just proved on purpose |
| `a5b2fd9` | the number of published assets has one home rather than three: staging writes `SIGN_COUNT` from the list it already asserts against, and the signing and verifying steps read it |
| `105dfdc` | `wsl-toolkit-v3.1.0` published, 22 assets and BOTH jobs green; `WSL-90` closed on a release that is consumable rather than merely cut; the end-to-end pass driven from a consumer's side, which found that this repository's own documented verification command fails in Git Bash; findings 78, 79 and 80 |
| `29ca209` | ⭐ **the last two open entries closed.** `WSL-59`: the observation layer reaches a container through an `Observer` seam, and the resource feed reports ABSENT rather than the nonsense podman answers. `WSL-91`: the gate drives `consumer.ps1` over a working-tree build, so finding 70's shape is caught before a tag. `WSL-93` filed and closed: `--between` was the one edit operation with no required count, in a PUBLISHED binary. The gate's analyzer widened from one directory to three, which is where its only real finding was. 13 mutation rows, 13 of 13 red; findings 81 to 88 |
| `9660143` | the claim audit own catch: five timestamps in this record were typed rather than read and two were in the future, corrected to the commit instant; finding 89 |
| `02182bb` | ⛔ **the operator refused the handover, and it was right to.** The session had ended by listing findings with a named fix and no entry, which is the deferral the prompt forbade. ⭐ **A default deadline on EVERY host-engine call**, with a separate STALL deadline so a pull that has stopped is given up in minutes rather than waited out for half an hour; driven against a real child both ways. Then the findings themselves: the mutation harness runs a case unmutated first (finding 1, the oldest in the record), sweeps a killed run staging (32, and the first run removed the real 122 MiB), and says what the compiler said (41); 29 error messages name the guest own line (12, 13, 15); a case that answered differently alone and in company agrees with itself (37); the two readers of the automount root agree (23); a host-wide repair names the other instances (67); and the consumer runner tests the smaller fetch the register documents (31). ⛔ **Finding 14 closes as a check that CANNOT exist**, because driving the one written for it contradicted a measurement this repository already had. Findings 90 to 99 |
| `09eea4f` | the guard job stops paying for the same copy 419 times: one staged module copy with a verified byte-exact restore and the duplicate compile dropped, **6.40 to 2.01 s per row**, and CI from 26.4-27.2 min to **19.7, 24.0 and 24.4**, which is a mean of about 26.7 against 22.7 rather than a single number; three lenses the session had not used, which found the call-site count wrong, the cost nobody had asked about, and a refusal sending a reader to the wrong place; findings 100 to 102 |
| `48b95d0` | ⭐ **`wsl-toolkit-v4.0.0` IS PUBLISHED**, 22 assets, all three release jobs green including the consumer smoke. ⛔ **A MAJOR because a published binary changed how it exits**, which `docs/consumers.md` calls a break in its own words. ⛔ **The first attempt destroyed its own release**: `gh release create` uploads inside the call that creates, and a retried upload collided with itself and took the release with it; the publish is idempotent and resumable now, and reads back what is actually on the release. Nine review passes over the documents, the record and the skills; findings 103 |
| `d8b47d7` | issue 34 becomes eight entries and six are built: a redaction reaches every copy of a job's output, a device and an input file reach a container, the base64 channel reaches every job command, a Git Bash rewrite is refused by name, a workspace copy names its file, and the `base` group refuses a flag a subcommand does not read |
| `a20b4d2` | `WSL-94` and `WSL-95` built, `WSL-102` and `WSL-103` found and fixed, `DOC-08` applied to every live page, and the acceptance runner takes `-Instance`; 32 mutation rows |
| `c96873b` | the three review passes and what they found: a session's `logs` and `resources`, the preassigned id, the ownerless stop verdict; 5 more mutation rows; the entries closed on 101 of 101 |
| `5a667cc` | `TOOL-26`: `repo mutate --shard K/N`, and the guard job runs as three shares; its first run found one THEATRE row |
| `3290937` | the session stop case reads the payload's background child, which proves the whole group is reached; `wsl-toolkit-v5.0.0` is tagged on this commit |
| `f9560bb` | `WSL-104`: one parser for every group whose subcommands share a flag set, so `helper` and `config` refuse what they never read, and `--help` and the manual list only what a command reads, `base revoke` included; the TERM a stop or a deadline sends is proved by the payload's own trap; `TOOL-26` closed; 5.0.0's publish recorded; 7 mutation rows added and 3 moved with their code, 512 in the table; `wsl-toolkit-v6.0.0` is tagged on this commit |
| `8a7e03e` | ⭐ **`wsl-toolkit-v6.0.0` IS PUBLISHED**, 22 assets, all 7 release jobs green; verified, installed by `selfupdate` and driven, 102 of 102; issue 34 closed with its comment; the scratch instance removed; the session summary |
| `d52040b` | ⭐ **`TOOL-27`: `cc_profile`, the Claude desktop app as isolated profiles**, with its suite. Each profile has its own app data and its own Claude Code folder, and a launch has no console and no live parent, and leaves a job that allows it, which the live cases prove by closing a pseudo-console terminal, killing a terminal's tree and closing a kill-on-close job. Three reviews found 39 defects and gaps, all fixed, 37 with a case; the suite 67 of 67 cases with `-Live` and 53 of 53 mutation rows proved |
| `c2c619a` | issue 37's `WSL-108`, `WSL-106` and `WSL-107`: `shipped cat NAME`, a gone grant that loads marked and can be revoked, and every adapter applied; `TOOL-28`, a carriage return inside a line; ruling 30 recorded |
| `19e34f4` | `WSL-105`, `WSL-109` and `WSL-110`: the QEMU handlers recorded and watched, `base reclaim` and the disk facts, and `wslc` as the third host engine with its analysis in the tree |
| `54547dd` | `WSL-111` to `WSL-118`: Git Bash calls the tool directly, `--gitignore`, `--exclusive`, `gc --workspace`, `gc --job` that refuses an id it does not hold, hints that name the instance, a removal that works in a redirected state directory, and the copies `doctor` and `config` name. CI found two rows THEATRE on Linux |
| `4361680` | three reviews of the release, each finding fixed with a case; `WSL-119`, git never run in a tree a job or a client wrote; the helper protocol at version 6; the version 7.0.0 and the consumers' breaks table |
| `d81910f` | pull request 36, squashed: `upload-artifact` v7.0.2 and `download-artifact` v8.0.2, each pin re-derived. `wsl-toolkit-v7.0.0` is tagged on this commit |
| this commit | ⭐ **`wsl-toolkit-v7.0.0` IS PUBLISHED**, 22 assets, 8 of 8 release jobs green; verified, installed by `selfupdate` and driven; issues 35 and 37 closed with their comments; the scratch instances removed; the session's record and summary |

### Measurements

On Windows 11 Pro 26300, PowerShell 7.6.7, WSL 3.0.3.0, git 2.55.0.windows.3, Go
1.27.0 here and Go 1.25.0 in the release, in the session that started on 2026-10-21:

- **At the start:** the gate 24 of 24 at `d52040b`, in 245 s.
- **The gate:** 131 s at `54547dd` once its 17 problems were fixed, and 145 s at
  `4361680`. **`check-go.ps1`:** 72 s and 75 s, with `TEMP` at the 8.3 path of
  `.tmp\go-tmp`.
- **CI's Linux jobs in containers, before each push:** `golang:1.25` check-go 68 s
  and 82 s; ShellCheck 0.9.0, 30 s and 43 s.
- **The acceptance suite, quick:** 98 of 102 on `s110`, whose own configuration
  outranks the config cases' project files; 101 of 102 on a fresh `accp7` while the
  machine also ran mutation rows; 102 of 102 on it idle, in 611 s; and 102 of 102
  with the installed 7.0.0, in 399 s.
- **The mutation table:** 512 rows at the start and 600 at the end. Each row this
  session added went red here, and its 89 rows ran in `golang:1.25` in 837 s with
  none THEATRE. CI on `54547dd` found two THEATRE on Linux; `4361680` and `d81910f`
  are green on all 8 jobs.
- **The release:** `wsl-toolkit-v7.0.0` at 2026-10-21T07:56:49Z, 22 assets, 8 of 8
  jobs green. The Windows amd64 executable is `84b2cee663e6…`, its digest in
  `SHA256SUMS`, and cosign answers `Verified OK`.
- **On this host:** `selfupdate` 6.0.0 to 7.0.0 in 2 s; `base ensure` on
  `wsl-toolkit-base` in 8 s, reading 8 of its 8 QEMU handlers held and the watcher
  active; on the jobs base in 3 s, 8 of 8 and no watcher.
- **`WSL-118`:** from the Bash tool and from the PowerShell tool alike,
  `GetCurrentPackageFullName` answers 15700. A write under `%LOCALAPPDATA%\wsl-toolkit`
  from the first lands in the package's copy, and from the second does not.

On Windows 11 Pro 26200, PowerShell 7.6.6 and Claude 2.26454.2.0, in the session
that started on 2026-10-08:

- **At the start:** the doctor stamped `2026-10-08T13:15:39Z`; the gate 24 of 24
  at `8a7e03e`.
- ⭐ **`cc_profile.tests.ps1 -Live -Mutate`**, from 2026-10-10T08:09:38Z to
  08:22:19Z: 67 of 67 cases, 6 of them live, and 53 of 53 mutation rows proved, 0
  THEATRE, 0 misfired. The run before it proved 51 and misfired 2, which the suite
  then fixed.
- ⭐ **A launch read back from the running app**: no console, and a parent that
  had exited. `taskkill /T /F` on the launching terminal left the app running, and
  so did closing a kill-on-close job that allows breakaway, and closing a
  pseudo-console tab, through `cmd` and directly.
- ⛔ **The app started straight from a shell attached to that shell's console**,
  and ended when the tab closed. On the operator's own instance, which printed its
  log into their tab, the same probe found pid 1581096 attached to a Windows
  Terminal tab with its `pwsh` and three of the app's processes.
- ⛔ **`-WhatIf` and the Appx module.** The module's first import printed 45 "What
  if" lines. In a scratch script, turning off the function's preference alone left
  45, and the global one alone through `Set-Variable` left 45; `Set-Variable` itself
  answers `-WhatIf`. Inside the tool, with the function's, the script's and the
  global preference all reading off at the call, it still printed 45. A runspace of
  its own printed 0, and its query took 357 ms in a scratch script.

On Windows 11 Pro 26200, WSL 2.7.12, on 2026-09-27, in the 04:41Z session:

- **At the start:** the doctor stamped `2026-09-27T04:41:27Z`, 61 tools found and
  26 missing; the gate 24 of 24 at `6ec3fbc`.
- **The guard job in CI:** one job over 503 rows was cancelled at its 30-minute
  limit. Three shares on `3290937`: **11m11s, 11m35s and 12m17s**; on `f9560bb`,
  **9m58s, 11m14s and 11m31s** over 512 rows, 509 proved and 3 that skip on
  Linux.
- ⛔ **`kill -TERM -- "-$pg"` in five shells**, with a process group of two: the
  dash of `golang:1.25`, `ubuntu:24.04` and `debian:bookworm-slim` refuse it, exit
  2, and signal nothing. busybox prints `invalid number` and exits 1 and signals
  the group. bash signals it. Without `--`, all five signal it.
- **The acceptance suite, quick:** 101 of 101 with the installed 5.0.0 in 6.4
  minutes; 102 of 102 with a build of `f9560bb` in 6.1 minutes, and with the
  installed 6.0.0 in 6.2 minutes.
- **The releases:** `wsl-toolkit-v5.0.0` published at `15:10:21Z` and
  `wsl-toolkit-v6.0.0` at `16:28:38Z`, 22 assets each, 7 of 7 release jobs green
  each. The 6.0.0 Windows `amd64` executable is `18a9d7a2…65bb6c`, the digest in
  `SHA256SUMS`, and cosign answers `Verified OK`.
- **The pre-push checks at the end:** the gate 24 of 24 in 87 s; `check-go.sh` in
  `golang:1.25` exit 0 in 69.6 s; ShellCheck 0.9.0 in `ubuntu:24.04` over 51
  scripts, exit 0, run through the 6.0.0 build.
- **The teardown:** `wsl-toolkit-s34` unregistered; 70.3 MiB under `.tmp/s34`
  and a 190.0 MiB clone under `.tmp/ref-podbox` removed.

On Windows 11 Pro 26200, WSL 2.7.12, on 2026-09-17, in the 14:42Z session:

- ⭐ **THE SECOND HALF OF THE SESSION, after the operator refused the handover.**
  Every host-engine call is bounded at one door: a default ceiling of 2 minutes,
  a transfer ceiling of 30, and a STALL deadline of 4. ⭐ **Driven against a real
  child**: a process printing one line then sleeping for ever was given up after
  **3.2 s** against a 2 s limit and named the stall; a process talking every
  second for **6 s**, three times the stall window, was untouched.
- **The mutation harness, re-measured with the unmutated baseline in it:** the
  21 `text-tool` rows in **30.3 s**, 21 of 21 proved. ⛔ **Its first full run
  reported 2 BROKEN over a flake**, which a single retry on a failure removes;
  the same rows passed alone seconds later with no code between the runs.
  ⭐ **The sweep removed 122 MiB** of a staged copy left since 2026-09-14.
- **The mutation table:** 412 rows to **419**. ⭐ **8 rows written, 7 red, 1
  THEATRE and deleted with the code it guarded** - the noise filter in
  `guestFailure`, which every measured capture makes unreachable.
- **29 call sites** now name a guest failure by the guest own last line, counted
  by the conversion and by `git diff`.
- ⛔ **A check written for finding 14 reported the operator own base
  `usable false` on its first run**, and `WSL-68` measurement of the same signal
  across three utility-VM lifetimes is why it was removed rather than kept.
- ⛔ **The container check went RED and the local gate did not**, on
  `TestTheVerifierReadsTheDrivesItPromises`, which skips on Windows. Finding 42
  class, caught before a push. Green in `golang:1.25` after the fix, **36.0 s**.
- **The three pre-push checks at the end:** Windows Go over all four modules
  exit 0; `check-go.sh` in `golang:1.25` exit **0 in 36.0 s**; ShellCheck 0.9.0
  in `ubuntu:24.04` clean over 51 tracked scripts, exit **0 in 18.7 s**.
- **The gate: 24 of 24**, 65.4 s with the new files staged.
- **At the start:** the doctor exit 0, its report stamped `2026-09-17T14:42:39Z`,
  61 tools found and 26 missing; the gate exit 0, **24 of 24 in 35.9 s**; the tree
  clean at `105dfdc`; `wsl -l -v` five distributions, matching the host state.
  ⚠ **The recorded baseline said 21 of 21** and the gate has 23 checks at that
  commit and 24 with this session's; the figure in the record was stale rather
  than the gate having grown three in a session.
- **At the end, the three pre-push checks:** Windows Go with `TEMP` at the 8.3
  short path over **all four** modules, every one exit 0 in **24.5 s** total;
  `check-go.sh` in `golang:1.25` exit **0 in 27.5 s**; ShellCheck 0.9.0 in
  `ubuntu:24.04` clean over **51** tracked scripts, exit 0 in **33.6 s**.
  ⚠ **51, and the record's last figure was 49.** This session added no shell
  script and `git ls-tree -r HEAD` also answers 51, so the 49 was already wrong
  when it was written.
- **The gate at the end: 24 of 24 in 48.3 s**, with `consumer` as the new check.
  ⚠ The four new files were STAGED before that run, because an untracked file is
  outside the whole gate.
- **The mutation table:** 399 rows at `105dfdc` to **412**. ⭐ **13 new rows, 13 of
  13 red**, each case green unmutated first. ⚠ **One came back `BROKEN, does not
  compile`** - deleting `math.Round` left the import unused - which is finding 41,
  and it was rewritten to `math.Trunc` so it could go red properly. ⛔ **And the
  gate's `mutations` check caught three EXISTING rows whose code this change
  moved**, in under a second, which is `TOOL-19` doing its job.
- **For `WSL-59`, the podman feeds, read on `wsl-toolkit-base` against a container
  running `sleep`:** `.State.CgroupPath` **`/`**, the root cgroup;
  `podman stats` **`35048.23%`** and **`0B / 33.44GB`**;
  `.HostConfig.LogConfig.Type` **`journald`**; a container that is gone answers
  `Error: no such container`.
- **For `WSL-59`, the acceptance**, the same payload through both paths with the
  same flags: `run` reported `container running | resources absent (this container
  is in the ROOT cgroup...)` and `distro new` reported `distro running | disk 76.0
  MiB | resources absent (WSL does not account for a distribution separately...)`.
  Both exited **5**, the payload's own. The two transcripts are in the entry.
- ⭐ **For `WSL-59`, the log driver, driven end to end:** a job's container is
  created `k8s-file`, and `podman logs` on it answered **6 bytes on stdout and 52
  on stderr**. ⛔ **The same call answered 0 and 0 before this change**, which is
  what the manual had been claiming was already fixed.
- **For `WSL-91`, the local drive:** `consumer.ps1 -Exe` over a working-tree
  build, **14 cases reached, 4 passed, 10 skipped, exit 0 in 1.25 s**; the gate's
  `consumer` check **2.4 s** including the Go build. With `-WithJobs`, which
  builds a real distribution and removes it: **10 passed, 4 skipped, 0 failed**.
- **For `WSL-91`, the guard planted twice:** a refusal in `cmdConfig` took the
  check to exit **1** naming the case and the tool's own words; one case wrapped
  in `if (-not $script:Local)` took it to exit **1** on completeness. Exit 0
  restored both times.
- **For `WSL-93`, `--between` measured against the published 3.1.0 behaviour:**
  two ranges with no `--expect` exit **0** writing nothing; no range with no
  `--expect` exit **0**; `--expect 1` over an anchor appearing twice replaced **8
  lines of 10** and reported `1 match(es)`. After the fix: **2**, **2**, and
  `lines 2-9 (8 line(s))` on the line.
- ⭐ **`repo mutate --only 'text-tool:'` reports 21 of 21 guards proved.**
- **The analyzer, over every tracked `.ps1`:** **24 files**, 12 findings before
  this session's fixes and **0** after, in **3.2 s**. ⛔ **Zero of the 12 were
  under `scripts/`**, which is the only directory it used to walk. Planting the
  byte order mark defect back took the check to exit **1** naming the file.
- ⛔ **A `podman pull` STALLED DEAD FOR 28 MINUTES**, then the same pull finished
  in **221 s**. Measured over a 25-second window while it was stuck: **0 bytes
  read, 0 written, 0 processor time**. Finding 84.
- **`$LASTEXITCODE` after a pipe, measured three ways** because finding 63 states
  the rule more broadly than it holds: a native command with no pipe answers
  **1**; piped to a CMDLET, `Out-Null`, still **1**; piped to another NATIVE
  command, **0**. Finding 85.

On Windows 11 Pro 26200, WSL 2.7.12, on 2026-09-17, in the 10:01Z session:

- **At the start of the 10:01Z session:** the doctor exit 0, its report stamped
  `2026-09-17T10:02:53Z`; the gate exit 0, **21 of 21**; `wsl -l -v` five
  distributions, matching the host state below, ⚠ with `podman-machine-default`
  **Running** where that list says Stopped; `repo release` read-only exit 0,
  `wsl-toolkit 3.0.0 -> wsl-toolkit-v3.0.0`, ready. ⛔ **Three commits the previous
  session had committed were never pushed**; CI run 35187005197 was green on
  `5eae667`, so they went at 10:03:30Z as run 35208465569.
- ⛔ **THE DEFAULT BASE'S PODMAN BOOT ID WAS STALE AND NOTHING SAID SO.** The first
  container check of this session exited **2** at `current system boot ID differs from
  cached boot ID; an unhandled reboot has occurred`, from the `wsl-toolkit` base rather
  than `wsl-toolkit-base`. `base ensure --repair` cleared it, exit 0, and both checks
  then passed. ⚠ **It is the same damage the previous session recorded and repaired on
  `wsl-toolkit-base` after running `wsl --shutdown` twice** - and the sibling base,
  which every `run` and `matrix` uses, was left behind. Finding 67.
- **The three pre-push checks at the END of the 10:01Z session:** Windows Go with
  `TEMP` at the 8.3 path over all three modules, **378, 21 and 33 top-level results,
  358 + 21 + 33 passed, 20 skipped, 0 failed, exit 0**; `check-go.sh` exit 0 in
  `golang:1.25`; ShellCheck 0.9.0 in `ubuntu:24.04` clean over **49** tracked scripts
  in 20.5 s. ⚠ **The `wsl-toolkit` figure is 378 against 377 earlier in the same
  session**, because `TestAOneLetterFlagIsWrittenWithOneDash` is new.
- **The three pre-push checks, on `1699de9`:** Windows Go with `TEMP` at the 8.3 path,
  **377 top-level results, 357 passed, 20 skipped, 0 failed, exit 0**; `check-go.sh`
  exit 0 in `golang:1.25` in **27.9 s**; ShellCheck 0.9.0 in `ubuntu:24.04` clean over
  **49** tracked scripts, exit 0 in 22.6 s. ⚠ The Windows figure is 377 against the 363
  of the previous session's first commit and the 365 of its last, because
  `agent_default_test.go` and `shell_profile_test.go` are new.
- **The mutation table:** 327 rows at `bf7753b` to **338** at `1699de9`, 11 added by
  the previous session and all 11 reported red by it. ⭐ **`repo mutate --only
  release:` 7 of 7 guards proved on Windows** before the tag was cut, each row's cases
  green unmutated first.
- **For `WSL-59`, the premise re-measured on podman 6.1.1:** every row of the
  2026-09-10 table still holds, and the lifecycle feed carries a trap that returns
  nothing and exits 0. Both are in that entry's amendment of 2026-09-17 with their
  invocations; they are not repeated here.
- ⭐ **A second herdr nightly published at 10:12:44Z**,
  `herdr-nightly-20260917-e7e3dfa60e35`, 6 of 6 jobs green, resolved from a
  development head that had moved since `18061191fdc0`. ⚠ **It is the first time the
  prune has had more than one nightly to keep**, and it keeps seven, so nothing was
  removed. Finding 36, the prune that only runs on the write path, is unchanged by it.
- **At the start of the 02:52Z session:** the doctor exit 0 in 55 s at 02:53Z; the gate exit 0,
  21 of 21 in 70 s; `wsl -l -v` matched the host state, five distributions; CI run
  35070882239 for `485252c` green. ⭐ **A second `herdr-nightly` run, 35078871134, is
  green with build and publish SKIPPED** - herdr's head had not moved, so the workflow's
  idempotency path ran for real for the first time and published nothing. Finding 30
  said a green matrix does not cover what the nightly builds; this is the other half,
  and it worked.
- **For `WSL-68`'s `base doors`, on `wsl-toolkit-base`:** exit 0, 30 doors, 0 problems,
  6 open, **12 s** with the distribution up and 19 s including its start. The first
  driven run took **277 s** and reported a false CLOSED; both are in the entry's
  amendment with their causes. `--json` answers `wsl-toolkit-base-doors/1`.
- **For `WSL-68`'s interop measurement:** readings of
  `/proc/sys/fs/binfmt_misc/WSLInterop` across two distributions and three utility-VM
  lifetimes, with **both values on the same distribution and the same configuration**.
  The table is in the entry's amendment of 2026-09-17 and the manual's safety model.
- **For `WSL-68`'s `base.shared_tmpfs`, on the throwaway arch base `wsl-toolkit-b68b`:**
  `base recreate` from nothing exit 0 in **110 s**, the resolver written with 1
  nameserver before the door shut and the boot script installed; after the restart the
  account found `/mnt/wsl` not mounted, a write refused and `getent hosts` OK; `base
  doors` exit 0 with `fs.mnt-wsl-shared closed`, and **four** doors still open. ⚠ Not a
  delta against the six `wsl-toolkit-base` reports, which differs by more than this
  setting; the claim audit caught that conflation. ⛔ With
  the unmount removed from the boot script by hand, `base doors` exit **1** and `base
  status --probe` exit **1**, `usable false`; restored, both exit 0. ⚠ **The first plant
  was defeated by its own shell**, `false && umount ... || umount -l ...`, which still
  runs the fallback. ⚠ The podman machine was started to export the rootfs, which is
  what a base build from an OCI image needs.
- **For `WSL-68`'s private network namespace, on `wsl-toolkit-b68b`:** inside
  `pasta --config-net` the namespace is its own and `CapEff` is `000001ffffffffff`, so
  the account loads `nft` rules with no privilege; with them the Windows host goes from
  answering ICMP to **refused** while `1.1.1.1:443` and DNS stay up, and the shared
  `net:[4026531833]` is unchanged with a ruleset the account cannot even read. ⛔ **No
  container runs inside**, measured three ways, each failing on a path podman chooses
  because it reads itself as rootful. `base exec --private-net` forwards 0, 7 and 42
  exactly and adds **zero** stderr bytes, 116 against 116.
- **For `WSL-88` and `WSL-89`, on the throwaway arch base `wsl-toolkit-b89`:** herdr on
  the nightly channel, pi and omp together, `base ensure` exit **0**, all three healthy:
  herdr 0.9.0, pi **0.85.1**, omp **omp/18.2.3** with bun **1.4.2** from the distribution.
  `herdr integration status` reads `pi: current (v9)` and `omp: current (v10)` in
  different directories. ⛔ The collision refusal fired for the first time ever, exit 3
  naming both paths and the variable; with `"separate_agent_dir": true` the same
  collision gives exit 0, a wrapper that wins on PATH, and omp resolving to its own
  directory while the account's value and pi are untouched; a second ensure is
  idempotent. ⚠ **`base ensure` cannot be driven from Git Bash**: MSYS translates the
  guest path in herdr's SSH ProxyCommand and it fails with
  `execvpe(C:/Program Files/Git/usr/local/lib/...)`. From PowerShell it works.
- **The three pre-push checks, at the end of the session:** Windows Go with `TEMP` at

  the 8.3 path, **363 top-level results, 343 passed, 20 skipped, 0 failed, exit 0**; `check-go.sh` exit 0 in `golang:1.25` in 29 s; ShellCheck 0.9.0 in
  `ubuntu:24.04` clean over **49** tracked scripts, two more than last session because
  `doors.sh` and `private-net.sh` are new. ⚠ At the first commit the Go figure was 343.
- **The mutation table:** 312 rows to **327**. Every one of the fifteen new rows went
  red, in four runs, and every case was green unmutated first - which finding 1 says
  `repo mutate` does not do for itself. ⚠ Three rows reported `BROKEN, does not
  compile` before they were rewritten; finding 41.
- ⭐ **The throwaway base `wsl-toolkit-b68b` was built under `.tmp` and removed**, with
  its 1.2 GiB, and `podman-machine-default` was started to export a rootfs and stopped
  again. Five registered distributions at the start and five at the end. ⚠ Rebuilding it
  takes 110 s and its configuration is in the entry.
- ⚠ **`wsl --shutdown` was run twice**, to measure the interop handler across utility-VM
  lifetimes. It stopped every distribution, which is what the manual says it does; all
  five were Stopped at the start of this session and none was started by it except
  `wsl-toolkit-base` and `wsl-toolkit`. ⛔ **It invalidated the base's podman boot id**,
  and `base ensure --repair` cleared it, exit 0, the base usable with podman 6.1.1.

On Windows 11 Pro 26200, WSL 2.7.12, on 2026-09-15:

- **At the start of that session:** the doctor exit 0 in 39.71 s at 10:21:35Z; the gate
  exit 0, 21 checks green in 33.81 s at 10:22:19Z; `wsl -l -v` matched the host state
  of the last session; CI run 34955394330 for `6f22e39` green in all six jobs.
- **For `WSL-76` and `WSL-78`, on `wsl-toolkit-base`:** the four ordered measurements,
  the reporter's four defects and its lifecycle, the two herdr builds and the launcher
  from a granted project are in each entry's amendment of 2026-09-15, with their
  conditions. The Windows Go proof with the 8.3 `TEMP`: **324 results, 304 passed, 20
  skipped, 0 failed, exit 0 in 19.1 s**.
- **For `WSL-71`, the shell profile:** `matrix --images all` with a payload that drives
  every shell on the image twice, `--no-shell-profile` then with it, exit 0, **13 ran, 0
  failed, 0 unreached, 0 timed out, in 1m53s**; **28 shells, 0 that add a byte to
  stderr**, and all 28 read the profile. ⚠ The same command against the FIRST driver read
  13 ran, 2 failed, and both failures were the driver: chimera's `wc -c` pads its answer
  with spaces so a count of zero read as non-zero, and photon's own
  `/etc/profile.d/dircolors.sh` writes 66 bytes to every login shell with or without this
  file.
- **For `WSL-71`, on the throwaway arch base `wsl-toolkit-b71`**, automount `rw`, interop
  off, no systemd, the profile installed by `bootstrap.sh` from the mounted checkout: a
  non-interactive login shell on a Windows drive stayed with 0 bytes of stderr, an
  interactive one moved to the home with one 174-byte line, a shell carrying the `--here`
  mark stayed, and one already in the home stayed. `base ensure` exit 0 in 66.07 s. ⚠ **The
  first attempt failed in 57.34 s** at `geo.mirror.pkgbuild.com : Operation too slow`, and
  rolled the distribution back: finding 10 below, met for the third time.
- **For `WSL-71`, the login file bash reads:** `/etc/skel` ships `.bash_profile` and no
  `.profile` on arch, fedora and rocky 8, `.profile` and no `.bash_profile` on debian, and
  neither on alpine. On the arch base, with a fresh account each time: `HEAD` left the
  prefix off a bash login shell's `PATH` and the tree put it there, and both put it on an
  `sh` login shell's. In debian and fedora containers, the same result with a
  `~/.bash_profile` present, and no difference with none.
- **For `WSL-71`, WSLENV measured with `wsl.exe --exec /usr/bin/printenv`:** the variable
  set without being named in `WSLENV` did not reach the guest, in three spellings; named
  as `hereEnv` builds it, and appended to a caller's own list, it did.
- **For `WSL-71`, the five defects planted by hand** in copies cut by `write-file.mjs
  replace --expect 1`: each changed exactly one column of a six-column drive, and the
  restored file matched the unmutated row. 2 Go mutation rows red in `golang:1.25`.
- **For `WSL-68`, on the throwaway zero-grant base `wsl-toolkit-b68`**, arch, automount
  and interop off, no systemd, no sudo, no grant: `base ensure` exit 0 in 40.23 s. Every
  door tried as the account: drives, drvfs mounting, interop and passwordless sudo all
  refused; `/usr/lib/wsl/drivers` present and read-only; the internet reachable; the
  Windows host refused on 445 and 3389 and answering ICMP; `unshare -n` refused and
  `unshare -Un` granted. ⛔ `/mnt/wsl` written from the base and read from
  `wsl-toolkit`, and the reverse. Root's `umount /mnt/wsl` exit 0 in that distribution
  alone, the account's exit 32, and the mount back after `wsl --terminate`.
  `/etc/resolv.conf` resolves to `/mnt/wsl/resolv.conf`, so a new session after the
  umount answered `getent hosts` exit 2. `pasta --config-net` ran the probe in
  `net:[4026532318]` with the shared `net:[4026531833]` unchanged; inside it the internet
  answered and so did a ping to the Windows host, with and without `--no-map-gw`.
- **The suites, on this session's tree:** 315 top-level `wsl-toolkit` results on Windows
  with `TEMP` at the 8.3 path, 299 passed, 16 skipped, 0 failed, exit 0 in 16.5 s;
  `check-go.sh` exit 0 in `golang:1.25` in 32.15 s; ShellCheck 0.9.0 in `ubuntu:24.04`
  clean over **35** tracked scripts, one more than last session because
  `shell-profile.sh` is new. ⚠ It was clean by name BEFORE it was staged, because CI's
  command lists `git ls-files` and an untracked file is outside it.
- **For `WSL-86`, on throwaway instances under `.tmp` with automount and interop off:**
  arch exit 0 in 77.3 s and alpine in 172.9 s with `toolset developer`; debian exit 0 in
  94.0 s, where it had failed at `nft`, with `newuidmap` and `newgidmap` setuid; fedora
  exit 0 in 48.4 s with `toolset none`, its `newuidmap` and `newgidmap` arriving without
  their capability and given it. ⚠ Fedora's `developer` build installed all thirteen
  commands and ran a container in 420 s from a mirror answering in tens of KiB/s, then
  failed verification on `/mnt/e`; a second took the whole 30-minute budget. Three
  mutation rows red in `golang:1.25`, each green unmutated first.
- **For `WSL-87`:** the agent matrix `--images all --toolset agent`, 13 ran, 3 failed, 0
  unreached, 0 timed out, in 1184.45 s: debian, debian 12, ubuntu 22.04 and void-musl each
  `codegraph=1.6.0` and `failures=0`, rocky 8 naming npm 6.14.11 as too old, and chimera
  and gentoo failing as they did before. The kernel guard planted by hand in `golang:1.25`:
  unmutated exit 0, planted exit 1, restored exit 0. ⛔ The first plant read exit 0
  over the removed guard, because `go test` served a cached result for a shell file the
  build cache does not track; `-count=1` made it fire.
- **For `WSL-85`:** on the throwaway `wsl-toolkit-p67`, a sudo drift made `base status
  --probe` exit 1 in 0.5 s and `base ensure` provision again in 15.9 s and 16.0 s; a
  rule the tool did not write made `base ensure` exit 2 in 14.5 s. The Go suites green:
  305 top-level `wsl-toolkit` cases on Windows with `TEMP` at the 8.3 path, 297 passed,
  8 skipped; 304 in `golang:1.25`, 303 passed, 1 skipped. ShellCheck 0.9.0 in
  `ubuntu:24.04` clean over 34 tracked scripts.
- **For `WSL-67`'s provider profiles, on `wsl-toolkit-p67`:** a build from nothing with
  automount and interop off, systemd, the developer toolset and one read-write grant
  under `.tmp` took 67.3 s. As the account: the grant the one DrvFS mount beside WSL's
  own `/usr/lib/wsl/drivers`, a sentinel read and a file written back to Windows, no
  `/mnt` drive, no interop, systemd PID 1, `mount -t drvfs C:` refused. Zero grants: the
  probe exit 1 naming the stale mount, and `base ensure` removed it in 20.4 s. `base
  grant` and `base revoke` 0.31 s and 0.29 s.
- **For `WSL-67`'s acceptance cases:** the five alone 5 of 5 in 105.1 s, and red over a
  build with `WSL-85`'s check taken out; the full runner exit 0, 96 of 96 cases in
  465.3 s from 01:33:26Z.
- **For `WSL-70`:** with the developer toolset, arch built in 51.5 s and alpine in 44.2 s;
  debian failed at the `nft` its podman reaches for, as `4c573cf`'s build did with no
  toolset in 33.6 s, and fedora at `newuidmap`'s missing capability. The agent matrix with
  `--codegraph none`: 13 ran, 2 failed, in 340.6 s; with CodeGraph on, 7 failed in 517.3 s.
- **For `WSL-87`:** npm 6.14.11 and 7.17.0 have no `--pack-destination` and 7.18.0 has;
  both cases green under dash in `golang:1.25` and red with each defect planted by hand;
  over the fix, debian, debian 12, ubuntu 22.04 and void-musl install CodeGraph 1.6.0.
- **For `WSL-67`'s Nix work, on 2026-09-14:** in `docker.io/nixos/nix:latest`, Nix
  2.35.2, a new unprivileged account installed 16 names through flakes in 24 s and again
  in 10 s; a `nix-env` account through channels in 9 s; 25 of 25 table attributes
  evaluate.
- **WSL networking:** NAT mode, host address `172.23.96.1`, read by `wsl-toolkit
  hostaddress`. Two distributions share one network namespace, in `WSL-68`.
- **herdr:** ⭐ **`v0.9.1` is the newest stable release**, published
  2026-09-16T18:40:01Z, read from `repos/herdrdev/herdr/releases/latest` on
  2026-09-17. ⚠ **It supersedes the reading of 2026-09-13**, which had 0.9.0 of
  2026-09-07 as the newest with `herdr-linux-x86_64` at 24,644,488 bytes and
  `herdr-windows-x86_64.zip` at 9,054,745 bytes; those two figures are 0.9.0's and are
  not 0.9.1's. ⭐ **v0.9.1 asks for Zig 0.16.0 and Rust 1.96.1**, read from its own
  `vendor/libghostty-vt/build.zig.zon` and `rust-toolchain.toml` on 2026-09-17, and
  `herdr-build.yml` pins a digest for 0.16.0 on both architectures - the same one the
  nightly built with twice on 2026-09-17. ⛔ **Whether v0.9.1 carries the `#4038`
  repaint fix is NOT measured here**; `herdr-remote-probe.ps1` is what would settle it.
- **Muse:** Meta's installer at `dev.meta.ai` still has the approved digest, 9,314
  bytes, on 2026-09-14; the public channel serves `1.2.1-R2847.1`, a 299,251,896-byte
  Linux x86 build that answers without credentials.
- **For `WSL-71`:** on the throwaway `m71`, with automount off WSL starts a command in
  the account's home; with it on, in the Windows directory.
- **For `WSL-67`'s BSD drives:** NetBSD 11.0 and OpenBSD 7.9 are the current releases,
  read from the mirrors on 2026-09-14. QEMU 11.1.0 here has no `sga` device; with no
  disk, SeaBIOS's banner and boot messages reached `-serial stdio` under `-M
  q35,graphics=off` and under an `etc/sercon-port` fw_cfg file, and nothing did under a
  plain `-M q35`, on 2026-09-15.

### Found, and not filed

1. ⛔ `repo mutate` never runs a row's cases unmutated, so a case already red
   reports "went red".
2. ⭐ **Fixed on 2026-09-16, and it was worse than this entry said.** The
   separator mismatch was real - the child writes `PARSE|` and the reader looked
   for `PARSE\t` - but repairing it alone left the check still unable to fail,
   because of a **second, independent** defect this entry never named: the file
   list was passed as arguments after `pwsh -Command`, which does not reach
   `$args` at all. Measured: that invocation answers `ARGS_SEEN|0` and echoes the
   file names as output. So the loop ran zero times over zero files and reported
   ok over every broken script in the tree, for as long as the check has existed.
   The list now arrives in the environment, the child returns how many files it
   actually parsed, and the caller refuses any count that is not the number it
   handed over. **2 cases and 2 mutation rows, both red when planted**, and a
   syntax error planted by hand in a tracked `.ps1` takes the check to exit 1
   naming the file. ⚠ The cases need a real PowerShell and are in their own test
   function, so a host without one reports SKIPPED rather than passing.
3. ⭐ **CLOSED ON 2026-09-17, AND IT WAS BOTH HALVES OF THE PAIR.** This finding
   named `check.ps1`; `check.sh` resolved the repository the same way, with a bare
   `git rev-parse --show-toplevel`. Both take it from `$0` / `$PSScriptRoot` now.
   ⛔ **Driven from a git repository with no `tools/check`, under `.tmp`:** before,
   `check.sh` exit **2** `the gate did not build` and `check.ps1` exit **1**; after,
   both exit **0** and check THIS repository. ⚠ **Neither ever reported a false
   green**, which is better than this finding implied and is why the entry is
   corrected rather than quoted. ⛔ **The `1` was finding 34 in a file finding 34
   said had not been swept**: `Push-Location` onto a missing directory is
   terminating under `'Stop'`, so the documented `exit 2` was never reached. It is
   tested rather than thrown now, and a COPY of each wrapper placed inside that
   repository answers **2** from both.
   ⛔ **AND THE SWEEP FOUND A SECOND PAIR, which this finding never named.**
   `git ls-files "scripts/**"` against `rev-parse --show-toplevel` turned up
   `repo.sh` and `repo.ps1` with the identical defect, and the identical
   disagreement: from that same repository `repo.sh` exited **2** and `repo.ps1`
   exited **1**. Both resolve from their own location now and both answer about
   THIS repository, `tag wsl-toolkit-v3.0.0 already exists`. ⭐ **So it is finding
   34 three times, in two pairs.**
   ⭐ **`doctor.sh` matches the same pattern and is CORRECT as it stands**, which
   is why the sweep was read rather than applied: a host probe reporting which
   repository you are standing in is doing its job, and "fixing" it would have
   broken it. ⚠ **Nothing compares a pair's exit codes** since `check-twins` was
   removed by `TOOL-14`, and there are four wrappers now rather than two, which is
   the third occupant that justifies the rule this finding said would need one.
4. `bootstrap.sh --dry-run --toolset agent --codegraph none --json` exits 1 on
   Debian 13; its cause has not been read.
5. A deterministic regression for pre-marker base rollback is still owed. ⚠ **Met again on 2026-09-15:** a fedora build stopped mid-provisioning left `wsl-toolkit-t86fedora` registered, and `base remove` refused it with `carries no wsl-toolkit identity marker`, so `wsl.exe --unregister` was used by hand.
6. ⭐ **CLOSED ON 2026-09-17.** The generated manual printed a one-letter flag as
   `--c`, which the parser accepts and no example writes, so the page was wrong
   in **six** places and every command still worked. `flagDashes` writes one dash
   for a one-character name, the page is regenerated, and the six read `\fB-c\fR`.
   ⛔ **The door sweep on the fix found a SECOND renderer**: `cmd_manual.go` writes
   flags twice, once as roff and once as plain text for the readable manual, and
   fixing the roff half left `    --c` in the other. Both are fixed and the one
   case asserts both, in both directions - a rule that only checked the short
   flags would pass over a generator that dropped a dash from every flag. 1
   mutation row, red when planted.
7. ⭐ **Closed on 2026-09-15.** `examples/common/zellij.md` is deleted, the manual's
   link to it now names `herdr.md`, `examples/muse-code/README.md` is rewritten from
   eleven commands to three, and `examples/common/README.md` no longer tells a reader
   the agents' durable session is tmux. No live document names Zellij; the entries
   that do are recording a decision, and [`ENTRY.md`](../../TODO/ENTRY.md) forbids rewriting a
   title or a premise after the fact.
8. ⚠ **An ephemeral job says its output is kept, and it is not.** `run
   --container-lifecycle ephemeral` against `golang:1.25` printed `the complete
   output is kept: wsl-toolkit logs 4e94faa38b4c9c1c`; `logs` on that id answered
   exit 2, `no transcript`, and `jobs\4e94faa38b4c9c1c` was not in the state
   directory. Measured on 2026-09-14.
   ⚠ **RE-MEASURED ON 2026-09-17 AND IT DOES NOT REPRODUCE.** Two
   `--container-lifecycle ephemeral` runs against `golang:1.25` and `ubuntu:24.04`
   both printed the line, `logs` answered **exit 0** on each with the container's own
   output, and each job directory holds `stdout.log` and `stderr.log`. ⛔ **The
   original id can no longer be checked**: `jobs\4e94faa38b4c9c1c` is still absent, so
   whether it was ever there is unanswerable now. ⭐ **The code was read**, which the
   finding said had not been done: `transcriptHint` in `cmd_run.go` prints the line
   only when `res.Transcript` is non-empty, and ⛔ **that guard has been there since
   `cdb7c9c` on 2026-09-10, four days BEFORE the observation** - so the cause was not
   an unconditional hint, and what it was is unidentified. The finding stays open,
   narrowed to that.
9. ⚠ **A cancelled `bsd run` is reported as a budget that ran out.** Read in
   `bsd.go` on 2026-09-14 and not measured: a cancelled context ends the boot's wait
   with `the guest did not reach a login prompt within` the budget, and a command's
   with `the guest did not finish the command within the budget`, both exit 2, where
   `distro run` answers a cancellation with 130.
10. ⚠ **A base build fails when one Arch mirror stalls, and nothing retries.** Two
    `base ensure` builds from nothing on 2026-09-14 failed in `pacman` with
    `geo.mirror.pkgbuild.com : Operation too slow`, and each rolled its distribution
    back; the next attempt passed.
11. ⚠ **`wsl-toolkit-podbox` has every drive mounted `9p rw`**, read on 2026-09-14,
    and no configuration of its own, so it answers to the default `ro`. Its next
    `base ensure` provisions it again. It is not this session's to change.
12. ⚠ **23 more lines in nine files name an error by the first line of a guest
    command's stderr**, where wsl.exe can write a line of its own first: `adapters.go`,
    `base.go`, `cleanup_run.go`, `engine.go`, `inspect.go`, `job.go`, `matrix.go`,
    `resources.go` and `throwaway.go`, found by `WSL-85`'s door sweep on 2026-09-15.
    `WSL-85` fixed the verifier's; none of the others was measured naming a wsl.exe
    line.
13. A base built from nothing with automount and interop off printed 93 `wsl: Failed
    to translate` lines between provisioning and its restart, measured on 2026-09-15.
    Read, not measured: `appendWindowsPath=false` takes effect at that restart.
14. The verifier's `interop on` checks nothing, so a base configured with interop on
    over a guest without it verifies. Read on 2026-09-15, not measured, and it grants
    no authority.
15. ⚠ **A verification that fails is named by the FIRST guest line, and podman writes a
    warning before its error.** `verifyError` in `base.go` takes `firstLine` of the guest's
    output, so fedora's `newuidmap: write to uid_map failed: Operation not permitted` sat
    behind podman's shared-mount warning and needed a diagnostic build to read, on
    2026-09-15. It is finding 12's family from the other side: not wsl.exe's line but the
    engine's own first one. Found by `WSL-86`'s door sweep.
16. `fetch_verified_npm` in `bootstrap.sh` calls `split_on`, which lives inside the shared
    package table block and is generated into `packages.sh` for the provisioner, so a
    change to `split_on` made for the table changes the npm work directory's name. Read on
    2026-09-15 by `WSL-87`'s door sweep, not measured, and nothing is built on it.
17. `bootstrapSource` in `bootstrap_npm_test.go` reads five levels above its package, which
    is outside the Go module, so a `repo mutate` row naming one of those cases would report
    the file unreadable rather than a guard's verdict. No row names one. Read on 2026-09-15.
18. ⚠ **The provisioner sweeps the automount mount points once, and a Windows drive that
    appears after that sweep is left behind.** Measured on 2026-09-15: this host carries
    ten fixed drives; the arch, alpine and debian builds each removed ten mount points and
    the fedora build, which ran for 420 s, removed **nine**, and its verification then
    refused the base with `/mnt/e exists even though automount is off`. E: is an external
    HDD. The sweep at `provision.sh:494` runs before the restart that applies `automount
    off`, so a drive WSL mounts between the sweep and that restart leaves an empty 0777
    directory the verifier is right to refuse. Found by `WSL-86`'s driven pass.
19. `bootstrap.sh --dry-run --toolset agent --codegraph none --json` exits 0 in
    `golang:1.25` and 1 in `debian:latest`, measured on 2026-09-15, which narrows finding 4
    to what the image carries rather than to Debian.
20. ⚠ **`base ensure` does not install the shell profile, and nothing says it should.**
    `provision.sh` and `verify.sh` write no login file at all, so a base built by `base
    ensure` alone carries no `~/.profile` line and `base shell --here`'s mark has nothing
    to mark for. `bootstrap.sh` run inside the base is what installs it. Found by
    `WSL-71`'s door sweep on 2026-09-15, recorded in the manual, and deliberately not
    changed: merging the two would put a URL-fetched file inside `base ensure`.
21. ⚠ **`--here` and `--root` together mark root's shell, and root has no profile to
    read it.** `base shell --root --here` takes the same branch and gets
    `WSL_TOOLKIT_HERE`, but `bootstrap.sh` installs the profile into the managed
    account's home, not root's. Harmless - the mark is read by nothing - and read rather
    than measured, on 2026-09-15.
22. ⛔ **`/dev/kvm`, `/dev/dxg` and `/dev/vsock` are `crw-rw-rw-` in a zero-grant base**,
    read on 2026-09-15 while attacking `WSL-68`'s doors. None was attacked, so what any
    of them reaches from an unprivileged account is unmeasured; they are named here
    because a sealed base's threat model has to answer for them and this session's
    enumeration did not.
23. ⛔ **The verifier's `automount off` check cannot fire on a guest whose automount
    root is not `/mnt`.** `verify.sh:34` hardcodes `drive_root=/mnt`, while
    `shell-profile.sh`, written this session, reads `[automount] root` from
    `/etc/wsl.conf`. So the two disagree about what "a Windows drive" is. ⚠ A base this
    tool BUILDS is unaffected: `provision.sh:473` writes an `[automount]` block with no
    `root` key, so the default holds. A distribution adopted with a hand-set root would
    have its drives mounted where the verifier does not look. Read on 2026-09-15 by
    `WSL-71`'s door sweep, not measured, and it is a value in two places with no check
    that they agree - they cannot be merged, because one is embedded in the executable
    and the other is fetched by URL and must work with no executable at all.
24. ⚠ **`base status --probe` reports no cgroup delegation on every base built this
    session**, arch at two different configurations, so a memory or cpu limit is accepted
    and not enforced. The remediation says the tool cannot repair it. That is `WSL-60`'s
    known condition and is recorded here only because two more builds met it.
25. ⭐ **Fixed on 2026-09-15:** `base attach` printed `base exec -c 'herdr agent list'` as
    the line for an agent, the quoted shell string `base herdr` exists to avoid. It
    prints `base herdr -- agent list`, and its case asserts the prefix.
26. ⚠ **The muse probe proves the reporter's registration by reading the file the
    install wrote, not by Muse running the hook**, which is the class
    [`../docs/conventions/forbidden-patterns.md`](../../docs/conventions/forbidden-patterns.md)
    now has a row for. The registration was measured against Muse by hand on
    2026-09-15; nothing re-measures it when Muse changes its settings file again.
    Muse's `--provider echo` runs `SessionStart` with no credential, which is the
    candidate check.
27. ⚠ **herdr's Muse manifest `2026.08.26.1` matches no rule on Muse Code 1.3.0's input
    screen**, measured on 2026-09-15, so without the reporter herdr shows a Muse pane as
    `idle` whatever it is doing, and `agent prompt --wait` depends on the reporter's
    `working` to pass its five-second activity gate. Upstream's to fix.
28. ⚠ **A build of herdr's development branch answers `herdr 0.9.0`**, because the
    branch has not moved `Cargo.toml`. Any build this repository makes or ships cannot be
    told from the release by `--version`; its digest is the only identity.
29. ⛔ **The work order outlived the work by a session, and misrouted a resuming
    session.** Item 2 above still read "`WSL-67` has left: driving `pkgin` and
    `pkg_add`, which waits for the operator's approval of the two downloads" after
    `6f22e39` closed the entry on a driven NetBSD guest. A session resumed on
    2026-09-16 was sent to re-ask for an approval the operator had already given and
    to re-drive two package managers already driven. ⚠ **`INDEX.md` and the entry both
    read `done` throughout**, so the record disagreed with itself and only the work
    order was wrong; the three-way reconciliation the methodology asks for is what
    caught it.
    ⭐ **CLOSED ON 2026-09-17: the check is written and it is rule 7 of
    `check-record`.** An item marked Closed may not name an entry `INDEX.md` calls
    open, and an item that is not marked Closed must name at least one entry it
    does not call done; an item naming no entry is exempt, because item 5 of the
    real order is a release. ⛔ **It met the defect a second time first**: the
    prompt that opened the session of 2026-09-17T10:01Z sent it to `WSL-68`'s
    "four remaining items, which need nobody" after three had closed and the
    operator had deferred the fourth. 9 cases and **4 mutation rows, 4 of 4 red**,
    each green unmutated first. ⚠ **One case reads the message and not the count**,
    because with the heading guard off a second guard reports one problem too and
    a count could not tell the two apart.
30. ⚠ **A green `herdr-build.yml` matrix does not cover what the nightly builds.** The
    matrix was dispatched against a pinned ref, `052779c4159ed851`, while
    `herdr-nightly.yml` resolves herdr's development head at run time; by 2026-09-16
    that head had moved to `18061191fdc0`. So the first nightly built a commit no
    matrix run had ever built. Read on 2026-09-16, and it is the design working as
    written rather than a defect - recorded because "the matrix is green" is not the
    same sentence as "the nightly will build".
31. ⛔ **`consumer.ps1` downloads every asset a release carries, and from
    `wsl-toolkit-v3.0.0` that includes herdr's four builds.** `Get-Release`'s `gh` path
    is `gh release download` with no `--pattern`, and its no-`gh` fallback reads
    `SHA256SUMS` and fetches every name in it plus a `.cosign.bundle` for each;
    `release.yml` writes herdr's four builds into that same `SHA256SUMS`. So this
    repository's own reference runner, and the weekly release smoke that drives it,
    will fetch four herdr binaries neither uses, while
    [`../docs/consumers.md`](../../docs/consumers.md) tells a consumer to download only
    the executable for its architecture and `SHA256SUMS`. Found by `WSL-90`'s door
    sweep on 2026-09-16. ⚠ **Now sized from the first nightly's own assets**, which are
    what `release.yml` would add: 26,235,080 + 24,100,240 + 9,635,803 + 8,348,489 =
    **68,319,612 bytes, about 65 MiB**, plus four bundles. `release-smoke.yml` runs
    `consumer.ps1` every Monday at 07:00 UTC, so that is the recurring cost from
    `wsl-toolkit-v3.0.0`. ⚠ It is a cost and a page disagreeing with a script, not a
    consumer break: no consumer in the register fetches `consumer.ps1`.
32. ⚠ **A killed `repo mutate` leaves its whole staged copy behind, and nothing sweeps
    it.** `.tmp\g\mutate-432424907`, **127 MiB**, has been there since 2026-09-14.
    `mutate.go:157` stages with `os.MkdirTemp("", "mutate-")` and `mutate.go:162` removes
    it with a `defer`, which a killed process never runs, so the copy survives in
    whatever `TEMP` named at the time - here `.tmp\g`, the 8.3 directory that session
    used. It is the same class as the killed matrix `wsl-toolkit gc` exists for, and
    `gc` does not cover it because the directory is not this tool's job state. Found on
    2026-09-16; the directory is left in place as evidence and is safe to delete by
    literal path.
33. ⛔ **A workflow's own logic has no harness here, and a real defect shipped inside
    one.** `herdr-nightly.yml`'s prune sorted by the wrong date field and would have
    deleted the newest nightly; it is fixed and driven by hand against a crafted list,
    and it has **no case and no mutation row**, because nothing in this tree runs a
    workflow's shell the way `repo mutate` runs Go and `check.sh` runs the tree. The
    gate's `mutations` check cannot point at a `jq` expression inside a YAML `run:`
    block. `consumer.ps1` has the same gap for the same reason - the amendment of
    2026-09-15 already noted it has no case harness - so this is one gap with two known
    occupants, and both are load-bearing: one publishes, one deletes. Found on
    2026-09-16 by `WSL-90`'s driven pass.
34. ⚠ **A `.ps1` under `$ErrorActionPreference = 'Stop'` cannot exit through
    `Write-Error`.** The preference makes it a terminating error, so an `exit 2` written
    after it never runs and pwsh ends **1** - which silently merges "could not run" into
    "a check failed". Met on 2026-09-16 in `herdr-remote-probe.ps1` and fixed there with
    `[Console]::Error.WriteLine`. ⛔ **MET AGAIN ON 2026-09-17, IN `check.ps1`, AND IN
    A SECOND SHAPE**: not a `Write-Error` but a `Push-Location` onto a missing
    directory, which is terminating under the same preference, so the file's
    documented `exit 2` was never reached and pwsh ended **1** where its sh twin
    ended 2. ⭐ Fixed by testing the directory rather than throwing, and proved by
    running a copy of each wrapper inside a repository that has no `tools/check`:
    both answer 2. ⚠ **`acceptance.ps1` and `consumer.ps1` are STILL not swept**,
    and the shape is wider than `Write-Error`: any terminating operation between a
    refusal and its `exit` has it.
35. ⚠ **A guard that reads a field can be defeated by the read itself throwing.**
    `herdr-remote-probe.ps1` read a workspace id from the wrong property; StrictMode
    made the missing property a terminating error, which jumped past the assignment, so
    the id the cleanup path needed was exactly what had failed to be read, and the
    workspace leaked. Fixed by reading through a helper that returns null rather than
    throwing. ⚠ It is a general shape under StrictMode, not a fact about this file:
    anywhere a cleanup handler depends on a value assigned from a property read, the
    read's own failure disarms the handler.
36. ⚠ **The old herdr client is pruned only when a new one is WRITTEN.** The loop that
    removes every other `herdr-nightly-*` directory lives inside the function that
    installs a client, so a `base ensure` that finds the current client already matching
    its digest short-circuits and never reaches it. Driven on 2026-09-16: a decoy
    `herdr-nightly-20260901-aaaaaaaaaaaa` and an unrecognised `not-a-nightly-dir` were
    planted under the instance's herdr directory, `base ensure` exited 0 printing
    `herdr ... is installed and matches its pinned digest` and no `removed the herdr
    client` line, and **both survived**. ⚠ **The amendment of 2026-09-15 says the host
    half "removes older ones"**, which is true of the write path and not of an ensure;
    the correction is here rather than in that premise. ⚠ It self-corrects at the next
    nightly, each directory is about 9.6 MiB extracted, and the loop is deliberately
    conservative - it only ever removes a name matching the nightly tag, so the
    unrecognised directory surviving is correct behaviour and not part of the finding.
    Both decoys were removed by literal path afterwards.

37. ⚠ **A case's verdict depends on what ran before it.** `jsonSurfaces` in
    `sweep_test.go` reads `flagSets.byName`, a package-level registry that
    `collectManualFlagSets` resets and repopulates, and it adds to whatever is
    already there rather than building its own. So `go test . -run
    TestEveryJSONSurfaceReachesTheSweep` reports four `sweptElsewhere` rows as stale
    - `base grant`, `base revoke`, `bsd fetch`, `bsd run` - and a full package run
    reports none, because a manual case ran first and registered every HelpForm. Met
    on 2026-09-17 while adding `base doors`: the isolated run's message sent this
    session looking for a defect that a full run does not have. ⚠ The case is right in
    a full run, which is how CI and the gate call it; it is the isolated invocation
    that lies. Not fixed, and nothing is built on it.
38. ⛔ **`base doors` reports `/dev/kvm`, `/dev/dxg` and `/dev/vsock` and still does
    not attack them**, which is finding 22 carried forward rather than closed. All
    three read `crw-rw-rw-` again on 2026-09-17. What an unprivileged account reaches
    through any of them is unmeasured, and the manual's safety model says so in the
    row rather than leaving the reader to infer it.

39. ⛔ **`baseUsage` and the manual's `HelpForms` disagree about what `base` has, in
    BOTH directions, and no check asserts they agree.** Found on 2026-09-17 by
    `WSL-68`'s door sweep, grepping for every base subcommand named anywhere rather
    than reading either list. `cmd_base.go`'s usage text names `herdr` and `bootstrap`,
    which `main.go:119` does not, so neither reaches `wsl-toolkit.1` or `man` and
    neither has its flags documented anywhere; `main.go:119` names `agent`, which the
    usage text does not, so a reader of `base` with no arguments never learns it
    exists. ⚠ Three subcommands, one tool, two lists written from memory at different
    times. `base doors` was added to both, which is how the disagreement was seen at
    all. Not fixed: documenting three more commands is its own unit of work with its
    own proof, and this is where it is tracked.

40. ⚠ **`base agent`, `base herdr` and `shipped write` build their own request as the
    account and none takes `--private-net`.** So an agent started through `base agent`
    runs in the shared network namespace whatever a sealed base intends. Found on
    2026-09-17 by `WSL-68`'s door sweep, grepping every builder of an `ExecRequest`
    rather than reading the two the task named. ⛔ Not closed, because closing it is
    the same design question the operator is asked in question 3: whether a base may
    declare the namespace for ALL of the account's processes and give up running
    containers as that account.
41. ⛔ **A `repo mutate` row that stops the module compiling reports `BROKEN`, which is
    neither red nor green.** Met three times on 2026-09-17: deleting a guard left the
    variable it read unused, and the row read `does not compile`. ⚠ **It is easy to
    read as proved** in a run where other rows say `ok`, and the exit code is 1 for
    both a broken row and a guard that failed to go red. A mutation that keeps the
    variable referenced, by comparing it against a value the setting never takes, goes
    red properly. The table has no rule that a row must compile, and nothing checks it.

42. ⛔ **A case that only runs on one host was written, passed here, and PUSHED RED.**
    `TestTheStatusReportCarriesTheSharedTmpfsSetting` built a `Base` to read a setting
    back, and `NewBase` binds to the host through `FindWsl`, which on Linux answers
    `wsl.exe was not found on this host: this host is linux`. It passed on Windows, the
    local gate ran `go test` on Windows and passed, and `check-go.sh` in `golang:1.25`
    is the check that would have caught it - which was run BEFORE that case existed and
    not again after. It went out in `0d4d66f`. ⚠ **The case never needed a host at all**:
    it asserts a normalizer and a JSON tag, both facts about the types, and it does that
    now. ⛔ **The rule this breaks is already written**: PROGRESS's own "Before every
    push" says a green local gate is not CI, and the three container checks exist for
    exactly this. Running them once at the start of a change and not again at the end is
    the gap, and nothing enforces the order.
    ⛔ **MET AGAIN ON 2026-09-17, IN THE COMMIT WHOSE OWN COMMENT CLAIMED TO HAVE
    APPLIED THIS LESSON.** Finding 69's fix put its rule in a function so its case
    would run on any host, and said so in the code. That function used
    `filepath.Clean`, `filepath.Abs`, `filepath.Separator` and `filepath.Dir`,
    every one of which answers about the host it runs on, over paths that are
    Windows paths wherever they are compiled. It passed here and went **red in
    `golang:1.25`**. ⭐ **What differed from the first time is the ORDER**: the
    container check ran BEFORE the push, so it cost a rewrite rather than a red CI
    run and a fixing commit. The rule decides Windows path equality in-package now
    and is green on both hosts. ⚠ **"I put the rule in a pure function" and "the
    function is pure" are different claims**, and only the second is checkable.

43. ⛔ **THE `wsl-toolkit` ON THE OPERATOR'S PATH CANNOT READ THE BASE THIS TREE
    WRITES.** `%USERPROFILE%\bin\wsl-toolkit.exe` is **2.0.2**, built 2026-09-11, the
    last cut release; the configuration carries `automount`, added after it, and the
    loader uses `DisallowUnknownFields`, so every command the operator types as
    `wsl-toolkit ...` exits 2 with `json: unknown field "automount"`. Met on 2026-09-17
    when the operator ran `wsl-toolkit --instance base base shell` to sign in to Muse
    and could not. ⚠ **Neither half is wrong**: ruling 6 forbids cutting `v3.0.0` yet,
    so the released binary is correctly old, and the tree is correctly ahead of it. ⛔
    **What is wrong is that every page and entry writes the command as `wsl-toolkit`**,
    which is the binary that fails, rather than the build under `.tmp`. A reader
    following this repository's own documented commands on this host gets an error about
    their configuration being unreadable, which is the opposite of what is true.
    ⚠ Not fixed. The narrow fix is a sentence; the real one is `v3.0.0`, which ruling 6
    gates on issues 30 and 32.

44. ⛔ **`base shell` attached to `/bin/sh` with no profile read, on a base that has
    bash.** `wsl.exe -d N -u U` runs the account's passwd shell and the provisioner
    leaves that at `/bin/sh`, so an interactive attach had no line editing, no history
    and no login profile. Measured 2026-09-17 on `wsl-toolkit-base`: passwd shell
    `/bin/sh`, bash at `/usr/sbin/bash`, `BASH_VERSION 5.3.15`. Reported by the operator.
    ⭐ Fixed in `base shell`: the guest is asked, in the same call, to exec bash as a
    LOGIN shell and to fall back to `/bin/sh -l`, so a guest with no bash still gains the
    login half. ⚠ **The deeper fix is not done**: the provisioner still creates the
    account with `/bin/sh`, so every other route in - a herdr pane, `base exec`, an SSH
    session - still lands in sh. Changing the account's shell is a change to a base that
    already exists and is its own unit of work.
45. ⚠ **`wsl-toolkit --instance base base shell` says "base" twice, and both are right.**
    `--instance base` names the instance and `base` names the command group; the clash is
    only that ruling 2 named the instance the same word as the group. ⭐ **There is a way
    out and it is documented but unused**: `WSL_TOOLKIT_INSTANCE=base` makes it
    `wsl-toolkit base shell`. Raised by the operator on 2026-09-17. Not changed: renaming
    either half now would break ruling 2 or every page that names the command.
46. ⚠ **herdr's `tab create --cwd PATH` is ignored by the published nightly.** Measured
    2026-09-17 on `herdr-nightly-20260916-18061191fdc0`: a tab created with
    `--cwd /workspaces/proj` and another with `--cwd /tmp` both reported `cwd` and
    `foreground_cwd` as the account's home. ⛔ It is upstream's, not this tree's, and it
    is why `WSL-76`'s drive could not place the agent's pane in the granted project.

47. ⛔ **A FILE'S SHAPE WAS INVENTED FROM A TRUNCATED READ, AND IT BROKE THE
    OPERATOR'S AGENT.** The muse adapter's new trust step wrote `{"workspaces":{}}`.
    Muse's store is `{"schema_version": 1, "projects": {...}}` - **two** things wrong,
    the key and the required field - and Muse then refused to start at all:
    `malformed trust store at ~/.config/muse/trust.json: missing field schema_version`.
    The operator hit it in their own terminal. ⛔ **The cause is exactly the claim-audit
    lens's own subject**: the shape was taken from a `cat` whose output had been cut by a
    `Select-Object -Last`, so the parent key was never actually seen and was assumed.
    ⭐ **Fixed and driven three ways**: an existing store is EDITED with `jq` so
    `schema_version` and every other project survive; a store that does not parse as one
    stops the adapter, exit 3, `it is left exactly as it is`, proved by planting the
    exact malformed file and reading it back unchanged; and a store that is absent is
    created in Muse's own shape. ⚠ **The operator's file was restored from the backup the
    step itself had taken**, which is the only reason this cost minutes rather than a
    re-authentication.
48. ⛔ **Muse ENFORCES A SANDBOX AND THE BASE HAD NONE, so a signed-in agent ran
    nothing.** Measured 2026-09-17: with no `bwrap`, every command Muse was asked to run
    came back `The execution environment is broken: the command was never started ...
    sandbox enforcement unavailable (muse-bin under writable root, no usable bwrap)`, and
    `herdr agent prompt --wait` returned **exit 0** with that refusal as the answer. ⭐ **A
    green run where the work never happened**, which is the shape this repository hunts.
    Arch carries `bubblewrap 0.12.0`; the adapter installs it now and the probe reports
    `sandbox bwrap 0.12.0` as a fact, so a base without it is a problem rather than a
    healthy base that refuses everything. ⚠ **The check is made at Muse's startup**, so an
    agent already running does not pick it up and has to be started again.

49. ⛔ **AN AGENT npm PUTS IN `$HOME/.local/bin` CANNOT BE STARTED BY herdr AT ALL, AND
    THE ADAPTER'S OWN CHECK COULD NOT SEE IT.** herdr launches an agent by running its
    canonical name in a pane, and that pane is a LOGIN shell whose PATH is
    `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:...` with no `~/.local/bin`;
    `/etc/profile` appends `/usr/local/bin` and nothing else. Measured 2026-09-17 on the
    operator's base: `pi` and `omp` both installed healthy, both answered a version, and
    `herdr agent start` timed out on each because the pane said `command not found`. ⭐
    `muse` was the only one that worked, because it has had a root-owned wrapper at
    `/usr/local/bin/muse` since it was built. Both adapters write one now.
    ⛔ **And the first guard written for it was THEATRE.** It read the name back through
    `as_account`, whose PATH puts the npm prefix first, so it resolved `~/.local/bin/pi`
    and would have passed with no wrapper at all. It uses `runuser -l`, a real login
    shell, which answers `/usr/local/bin/pi` - proved by removing the wrapper and
    watching `base status --probe` go to exit **1** naming it, and back to 0 restored.
    ⭐ The contract is in `adapters/README.md` so the next adapter does not repeat it.
50. ⚠ **`herdr agent prompt` answers `agent_prompt_stalled` for an agent with no
    credential**, `no observed working or blocked state within 5000 ms; current status is
    idle`. Met on 2026-09-17 for `pi` and `omp`, which are installed, integrated and
    started but reach no model. ⭐ It is the right answer and not a defect: the agent
    never moved, and herdr says so rather than waiting out the full timeout.

51. ⛔ **AN AGENT herdr STARTS INHERITS THE herdr SERVER'S ENVIRONMENT, NOT A LOGIN
    SHELL'S.** So an `export` in the account's `~/.profile` never reaches it. Measured
    2026-09-17 on the operator's base: the variable was set and 51 characters long in a
    login shell, `pi auth check` answered `ready` under `runuser -l`, and **not one**
    shell in a herdr pane had it - read from `/proc/PID/environ` for every pane process.
    herdr runs as `wsl-toolkit-herdr.service`, a systemd unit, which reads no profile at
    all, and its panes inherit from it. ⛔ **So a credential an agent needs cannot be
    delivered by a shell startup file**, and the guide must not tell anyone to try. It
    belongs in the agent's own credential store - `~/.pi/agent/auth.json` for pi, which
    pi reads whatever the environment is. ⚠ **This tree has no way to give an agent an
    environment variable**, and `base agent` carries none either; that is the gap behind
    both, and it is not filled.
52. ⚠ **pi picks a built-in model when one is not named, and sends the configured key to
    it.** Started with no `--model`, pi chose `claude-opus-4-8` and answered
    `401 authentication_error: API key is invalid` - it had used the `anthropic` entry in
    `auth.json` against the real Anthropic API. Started with `--model
    muse-gateway/spark-max` the status line reads `spark-max` and the provider is the
    gateway. ⭐ Not a defect, and worth writing down: an agent adapter that configures a
    custom provider has to pin the model too, or the agent silently uses another one.

53. ⛔ **A STARTUP MODEL PI CANNOT RESOLVE IS NOT AN ERROR TO PI, and this is finding 52
    made worse rather than the same finding.** `~/.pi/agent/settings.json` carried
    `defaultProvider muse-gateway` and `defaultModel muse-spark-1.3-contributor`, both
    correct and both what the operator asked for, and pi's own status line still read
    `(anthropic) claude-opus-4-8`. ⭐ **The cause: pi resolves a startup model against
    its own catalogue, and `models.json` declared four `spark-*` ids and not that one.**
    The gateway serving a model and pi's catalogue knowing it are two different facts -
    `GET /v1/models/muse-spark-1.3-contributor` answers HTTP 200 on the gateway, and pi
    could not select it. ⚠ **Nothing is printed when this happens**, which is why
    `base status --probe` now reads the startup model back through `pi --list-models`
    and raises a problem. Proved by removing the id and watching the probe go to exit 1.
54. ⛔ **`max` CLAMPS TO `high` WITH NOTHING SAID, unless the model declares a
    `thinkingLevelMap` that exposes it.** pi's own `docs/models.md`: with the map
    omitted, "Standard levels through `high` use the provider's default mapping;
    extended `xhigh` and `max` levels are unsupported". So a base configured for `max`
    started every session at `high`, and the status line said `high` while the settings
    file said `max`. ⭐ Adding `"thinkingLevelMap": {"xhigh": "xhigh", "max": "max"}` to
    the gateway's models made the same session read `max`. The probe raises a problem
    for this too.
55. ⭐ **`spark-max` WAS NOT AN INVENTED ID.** The lens "what did I measure but never
    verify" went after last session's `models.json`, because the gateway's `/v1/models`
    listing does not contain `spark-max`, `spark-hi`, `spark-lo` or `spark-min`.
    ⚠ Asking for each one by name answers **HTTP 200**, so they are aliases the gateway
    serves and does not list. The entry stands; what was missing was the check.
56. ⛔ **MUSE REFUSES A ROOT OPTION IN FRONT OF A SUBCOMMAND, AND REFUSES A REPEATED
    ONE.** `muse --model M config status` exits 2 with `unknown argument config`,
    because a root option makes the whole line a TUI line; `muse --model a --model b`
    exits 2 with `cannot be used multiple times`, so "the last one wins" is false here.
    ⚠ And `muse how do I use exec mode` exits 2 with `unknown argument how`: Muse takes
    exactly one positional. ⭐ All three together are why the wrapper reads the line
    before it adds anything, rather than putting the defaults in front of every call.
57. ⛔ **AN INTERACTIVE NON-LOGIN SHELL NEVER READS `~/.profile`.** The first driver for
    the profile's new mechanisms used `sh -ic` and reported **six of thirteen images as
    failing** over code that had not run: `-ic` reads `~/.bashrc` or `$ENV`. ⚠ **And a
    `PATH` planted in the environment cannot be read back through `/etc/profile`**,
    which every image but arch replaces `PATH` in, so the count read 0 whatever the
    profile did. The driver sources the file inside the shell instead, which tests the
    file rather than the plumbing.
58. ⛔ **PHOTON CARRIES NO `tr`.** A counter written as `tr ':' '\n' | grep -c` answered
    0 for every case on that image - including the cases with the profile switched OFF,
    which is what gave it away, because a real failure could not have made the switch
    stop working too. ⚠ This is the same shape as chimera's padded `wc`, which the last
    driver hit: **the assertion must not need a program the image may not have.**
    Splitting on the colon with parameter expansion needs none.
59. ⭐ **THE MUTATION HARNESS CAUGHT REDUNDANT CODE, not a weak case.** A row that
    deleted `tk_model=; tk_effort=;` from the Muse wrapper's non-agent-subcommand arm
    stayed green, and the case was right: `tk_after=none` alone already stops the
    injection, so the two assignments could never change an outcome. ⚠ The fix was to
    delete the redundancy rather than to strengthen the case. A guard that cannot be
    made to matter is not a guard.

60. ⛔ **`base revoke --help` DESCRIBED ITSELF IN `base grant`'S WORDS.** Both subcommands
    register one flag set, so revoke's help offered `--source: the Windows directory to
    grant` and `--mode: ro or rw` over a command that REFUSES both. ⚠ **It was found by
    writing the guide from the help and then running what the guide said**, which is the
    claim audit working on a page that had not been published yet: the command answered
    `base revoke takes --target alone`. ⭐ The flags stay registered, so that refusal
    still fires rather than becoming an unknown-flag error; only the wording is revoke's
    now. 1 case, 1 mutation row, red when planted.
61. ⭐ **THE GUIDE ITSELF FOUND THE DEFECTS, because every command in it was RUN.** Three
    things it says were wrong when first written: pi's credential type is `api_key` and
    not `api`, a grant is taken away with `base revoke --target` rather than by hand, and
    `printf '\n'` inside a generated block lost its escape. ⚠ **None would have been
    caught by reading.** A guide whose commands have not been run is a list of guesses.
62. ⛔ **`base bootstrap` SILENTLY BYPASSES EVERY AGENT WRAPPER, AND THE PROBE CALLED
    THAT HEALTHY.** `bootstrap.sh` writes `export PATH="$HOME/.local/bin:$PATH"` into the
    account's profile, so after it runs a LOGIN shell finds the vendor's own launcher
    first and `/usr/local/bin/NAME` is never reached. Measured on 2026-09-17 by planting
    that one line: all three names moved from `/usr/local/bin/*` to
    the account's own `~/.local/bin`, and the resolved `muse` was Meta's own bash launcher.
    ⛔ **Muse Code has no settings key for a model or an effort**, so what is lost is
    BOTH, on every session, with nothing said. ⚠ pi and omp keep theirs, which live in
    their own configuration; what they lose is the account guard.
    ⛔ **And the muse probe's existing wrapper check could not see it**: it asked
    `as_account`, whose PATH is curated and carries no `$HOME/.local/bin`. That is
    finding 49's shape a second time, in the guard written to answer finding 49.
    ⭐ All three probes now read the name back on a LOGIN shell and refuse a resolution
    that is not this tool's wrapper. Driven both ways: with the line planted the probe
    exits 1 and names the cause for each of the three; with it gone and `base ensure`
    run, exit 0.
63. ⚠ **`$LASTEXITCODE` AFTER A PIPE IS THE PIPELINE'S, and it said 0 over a probe that
    had just exited 1.** Seen while proving finding 62, in the same session whose own
    rules say to read an exit code from the process. The reading was redone unpiped.

64. ⭐ **`PreToolUse` AND `PermissionRequest` ARE DRIVEN FROM A REAL TURN**, which is
    `WSL-76`'s fifth outstanding item and had been registered and never fired, because the
    echo provider calls no tool. On the operator's base on 2026-09-17, with Muse on
    `muse-spark-1.3-contributor` at `max`:
    `reported working on UserPromptSubmit`, `reported working on PreToolUse`,
    `reported idle on Stop`; and for a command outside the workspace,
    `reported working on PreToolUse` then `reported blocked on PermissionRequest`, with
    the pane showing the approval request and the exact command.
    ⭐ **The log names the event now.** It used to print only the state, so two reports of
    `working` in one turn could not be told apart and `PreToolUse` could not be shown to
    have fired at all.
65. ⛔ **A CANCELLED APPROVAL LEAVES THE AGENT `blocked` FOR EVER, AND herdr THEN REFUSES
    EVERY PROMPT.** Measured 2026-09-17: the approval was denied with `escape`, the pane
    printed `tool approval cancelled`, the file was never written - and Muse fired **no
    hook at all**, so the reporter's last word stayed `blocked` and
    `herdr agent prompt` answered `agent_blocked`. ⚠ **Two more hook events were tried and neither
    fired**; `WSL-76`'s amendment of the same date names them and what they did. ⭐ **The recovery is to submit through the PANE
    rather than through the agent**: `pane send-text` plus `pane send-keys enter` reached
    Muse, herdr's own screen detection moved the agent to `working`, and `agent prompt`
    was accepted again. ⚠ **That recovery came from herdr and not from the hook** - the
    reporter logged nothing new - which is the screen-derived fallback herdr keeps even
    under full lifecycle authority.
66. ⚠ **`agent wait --until idle` timed out over an agent that was ALREADY idle.** The
    turn finished before the wait began. Not a defect, and worth knowing before treating
    a timeout as a failure.

67. ⛔ **`wsl --shutdown` INVALIDATES THE PODMAN BOOT ID IN EVERY BASE, AND ONLY ONE
    WAS REPAIRED.** The previous session ran it twice, met the damage on
    `wsl-toolkit-base`, repaired that one with `base ensure --repair`, and recorded
    exactly that. ⚠ **The default `wsl-toolkit` base was never touched**, and it is the
    one every `run` and `matrix` uses, so the first container check of 2026-09-17T10:07Z
    exited **2** on `current system boot ID differs from cached boot ID` before anything
    else could run. `base ensure --repair` cleared it in one command. ⛔ **The record
    said the base was repaired, and a reader would take that to mean the host was** -
    the host state names five distributions and does not say which of them carry an
    engine. ⭐ **The mechanical half is cheap and is not written**: a `wsl --shutdown`
    is a host-wide event and the tool knows which instances it manages, so `base status`
    could answer for all of them rather than for the one named. Not built, and tracked
    here.

68. ⛔ **`bootstrap.sh` AND `remote.go` READ NO RELEASE OF THIS REPOSITORY AT ALL, and
    `WSL-90`'s door sweep said they did.** That sweep, on 2026-09-16, listed both as
    reading `/releases/latest` and reasoned that "the API defines latest as excluding
    prereleases, so no nightly can reach them". ⚠ **The conclusion is true and the
    reason is not.** `bootstrap.sh` has exactly two release URLs and both are
    `github.com/PowerShell/PowerShell`; the only owner it names anywhere is PowerShell.
    `latestRelease` in `remote.go` takes an `OWNER/NAME` argument and is called to pin
    third-party GitHub Actions, never for `Azathothas/ToolKit`. So a nightly cannot
    reach either of them because **neither looks**, not because of what `latest` means.
    ⛔ **It is a reason that would survive a change that broke it**: if either file ever
    did read this repository's releases, the recorded argument would still read as
    settled. Found on 2026-09-17 by re-running that sweep with
    `git ls-files | xargs grep -l` rather than reading the sentence.

69. ⛔ **A WINDOWS LAUNCHER THIS TOOL WROTE IS SHADOWED BY A NATIVE INSTALL, AND
    NOTHING SAYS SO.** `base ensure` writes `%USERPROFILE%\bin\NAME.exe` for each
    agent, and typing that name on Windows runs the agent INSIDE the base at the
    granted project. Measured on 2026-09-17: `muse.exe`, `pi.exe` and `omp.exe`
    all exist there, all **14,817,280 bytes** and all one digest, `8074069F…`,
    which is this tool under three names. ⛔ **`omp` does not reach any of them.**
    `C:\ProgramData\scoop\persist\bun\bin` is at `PATH` position **3** and
    `%USERPROFILE%\bin` at **66**, so `omp` resolves to a native Windows build.
    Driven both ways: the launcher by full path exits **2** with the `base grant`
    refusal, and the native one exits **0** answering `omp/18.1.19` - while the
    base holds `omp/18.2.3`. ⚠ **So the operator types the agent's name, gets a
    different program AND a different version, and it can see neither the base nor
    the grant.** ⭐ **This is finding 62's shape on the other side of the bridge.**
    That one made all three probes read the name back on a LOGIN shell inside the
    guest; nothing reads the name back on **Windows**, which is where the operator
    types it. ⚠ `muse` and `pi` work here by luck - nothing else claims those two
    names on this `PATH` - and the same accident breaks them the day a native one
    is installed.
    ⭐ **FIXED on 2026-09-17, on the operator's instruction.** `base status --probe`
    resolves each agent's launcher name the way Windows would and reports what it
    reached. Driven on the operator's own machine at the first run: `omp` carries a
    note naming both programs and the two directories to reorder, and `muse` and
    `pi` carry none, because their names do resolve. ⚠ **It is a NOTE and not a
    problem**, so a base whose launcher is shadowed is not reported `not-ready` over
    a `PATH` order that `base ensure` cannot fix; `AdapterState` gained a `Notes`
    channel for it, which is the rule `TestANoteDoesNotChangeTheVerdict` already
    holds `ready` to. ⛔ **Restructuring it found a second defect**: the note sat
    behind four early returns, so it could only ever have fired on a machine where
    everything else was already right, which is a guard for the case nobody needs.
    `check` accumulates now. 7 cases and **3 mutation rows, 3 of 3 red**. ⭐ The rule
    is a function with no host in it, so its case runs on Linux too, which is
    finding 42's lesson. The example at
    [`../tools/windows/wsl-toolkit/examples/windows-repo/README.md`](../../tools/windows/wsl-toolkit/examples/windows-repo/README.md)
    tells a reader to check with `Get-Command` and gives the full-path fallback,
    which is a page doing a check's job.

70. ⛔ **THE CONSUMER SMOKE WROTE A CONFIGURATION ITS OWN TOOL REFUSES, AND ONLY A
    RELEASE COULD SHOW IT.** `consumer.ps1` set `base.name` to
    `wsl-toolkit-consumer` and selected no instance. `WSL-74` made exactly that
    pairing a refusal: one distribution acted on while another's state is written.
    The file said so itself - "`WSL-43` is the entry that makes an instance a
    first-class thing; **until it lands**, the name is set here" - and `WSL-43`
    landed. ⛔ **Run 35213476786 is where it surfaced**: `publish wsl-toolkit`
    succeeded and `the published release can be consumed` FAILED, 14 cases, 2
    failed, on `images --json` and `config --json`, both exiting 2 with the
    mismatch refusal. ⭐ **This is the job doing its work**: the first release cut
    since `WSL-74` carried the new refusal to a consumer, and the smoke caught it
    before any reader did.
    ⭐ **FIXED 2026-09-17.** `Invoke-Released` sets `WSL_TOOLKIT_INSTANCE`, beside
    the `WSL_TOOLKIT_HOME` it already set and for the same reason the comment there
    gives: a flag one call forgets acts on the operator's own distribution, and an
    environment variable has no call site to forget it. ⚠ **The configuration is
    written at BOTH paths, deliberately.** `-Tag` accepts any published tag and
    nine exist; the ones before instances ignore `WSL_TOOLKIT_INSTANCE` and read
    `<home>/config.json`, so writing only the instance's copy would leave them with
    no configuration, defaulting to `wsl-toolkit`, which is the operator's base,
    which this file's teardown removes. One document, two files.
    ⭐ **MEASURED against the published `wsl-toolkit-v3.0.0`**, not asserted: **8
    passed, 6 skipped, 0 failed**, and the two that failed in CI now pass. The 6
    skip because podman would not answer on this host, which is what CI does too.
    ⛔ **NO GUARD, AND THE OBVIOUS ONE IS WRONG.** A textual rule refusing a `.ps1`
    that names a non-default distribution without selecting the instance was
    designed and REJECTED: `acceptance.ps1` writes `wsl-toolkit-nobase` on purpose,
    to drive the refusal, so the rule would refuse a correct file. The gap is
    structural - `consumer.ps1` only ever runs against PUBLISHED binaries, so the
    gate cannot reach it and a refusal added to the tool cannot be detected until
    after a release is cut. `WSL-91` carries the design.
71. ⛔ **THE `text` TOOL CAPPED ITS LINE LIST AT TWENTY AND SAID NOTHING.** Found by
    driving it on finding 70's own edit the day after it shipped: `--delete 250,270`
    answered `matches: 21` beside a list of **20** line numbers, and a reader has to
    guess which number is wrong. Neither was: `linesAt` and `applyDelete` each held
    a bare `20`. ⭐ **A report whose two halves disagree is a defect even when every
    number in it is correct** - the same class as the refused edit that printed
    `wrote`, fixed the day before. Fixed: one named `maxReportedLines`, a
    `lines_truncated` field, and the human line names where the list starts. 1 case
    with 3 assertions, **3 mutation rows, 3 of 3 red**, including one that drops the
    emptiness guard so a `write` - which names no lines at all - would read as a
    truncation.

72. ⛔ **`--between` CUT ITS TWO ANCHORS AT THE FIRST COMMA, so an anchor holding
    one silently became two different anchors.** Found on the first real use:
    `--between "// Report is what one call did, or would have done.,^}$"` took
    `// Report is what one call did` and ` or would have done.,^}$` and matched
    nothing. ⭐ **The refusal is what surfaced it** - `--expect 1` answered 0 and
    wrote nothing - so the guard worked and the interface was the defect.
    ⚠ **A separator that appears in the data is not a separator.** Ordinary prose
    and most Go declarations hold a comma. Fixed by taking TWO arguments,
    `--between START END`, which has no separator to get wrong. 1 case and 1
    mutation row that restores the `strings.Cut`.
73. ⛔ **AN OPERATION THAT TAKES NO PAYLOAD READ STDIN AND HUNG.**
    `text-tool edit F --delete 73,187` never returned, and the harness timed it
    out at 120 s. `loadPayload` guards against a TERMINAL by looking for a
    character device; the stdin an agent harness hands a child is a PIPE whose
    writer never writes and never closes, which is not a character device, so
    `io.ReadAll` waited for ever. ⭐ **THE GUARD RECOGNISED SHAPES WHEN IT SHOULD
    HAVE ASKED A QUESTION**: `--delete`, `--count` and the `eol` mode all REFUSE a
    payload, so none of them should reach stdin at all, whatever it is. That rule
    needs no knowledge of pipes. ⚠ **Nothing was written**, because the hang came
    before any apply. 3 cases and 1 mutation row.
    ⛔ **And the first case for it HUNG THE MUTATION RUN.** Its fake reader
    blocked for ever, faithfully reproducing the real pipe, so the mutated build
    never failed - it waited, and `repo mutate` waited with it. A guard whose
    failure mode is a hang teaches nobody anything. The reader records the read
    and returns an error now, and the row goes red in microseconds.
74. ⛔ **A SUBSTITUTION THAT HAS TO RETYPE ITS OWN ANCHOR DELETES THAT ANCHOR WHEN
    YOU FORGET, AND I FORGOT THREE TIMES IN ONE SESSION.** Twice it removed a Go
    function's declaration and left the body orphaned - `lineEnding` and
    `Invoke-Released` - and once a section heading. ⚠ **This is already a written
    memory in this project** and it still happened three times, which is the
    evidence that a note is not a fix. ⭐ **FIXED BY ADDING THE OPERATION THAT
    CANNOT EXPRESS THE MISTAKE**: `--after FIND` and `--before FIND` put the
    payload beside the matching line and KEEP that line. `--expect` is required,
    as for `--replace`, because a pattern names no place of its own. 9 cases and
    4 mutation rows.
75. ⚠ **A QUOTED EXECUTABLE PATH AT THE START OF A POWERSHELL COMMAND IS AN
    EXPRESSION, NOT AN INVOCATION**, and answers `Unexpected token`. Measured by
    `shell-matrix.ps1` on its first run: the same line PASSED in `cmd` and FAILED
    in both PowerShell 7 and Windows PowerShell 5.1, which is the shape that
    points at the host rather than the tool. The call operator `&` is what runs
    it. ⭐ **A bare name found on `PATH` needs none**, so this only bites the
    caller who quoted a full path - which is the caller following a document that
    showed one. Written into the skill because an agent will meet it.
76. ⛔ **THIS TOOL RELAYED PODMAN'S ADVICE FOR A STATE THAT ADVICE CANNOT FIX, AND
    A CONSUMER WOULD BLAME US FOR IT.** `FindEngine` reported podman's own words
    and stopped: "try `podman machine init` and `podman machine start`". ⚠ **The
    machine was already Running**, so `start` does nothing and `init` would build
    a SECOND machine. A reader runs both, neither helps, and the program that
    handed them that advice is the one they came from.
    ⛔ **THIS SESSION CALLED IT HOST STATE TWICE AND STEPPED AROUND IT**, once to
    skip six consumer cases and once to abandon the container matrix, recording
    the second as a standing gap in a review. ⭐ **The operator refused that reading**, in the
    question recorded against lens 4 of `WSL-92`. That is the correction, and it
    is about a habit rather than a line of code: "not ours" is a CONCLUSION, and it
    was reached without measuring whether this tool could say anything useful.
    ⭐ **DIAGNOSED ON THE FAILING HOST, 2026-09-17, because it was here.** The
    chain: `podman info` exits 125 with `ssh: rejected: connect failed (open
    failed)`; `podman machine ssh` works, so SSH is healthy and the CHANNEL to the
    socket is what fails; `/run/user/1000/podman/podman.sock` does not exist;
    `systemctl --user` answers `Failed to connect to user scope bus`;
    `user@1000.service` is **failed**, with `Failed to spawn executor: Device or
    resource busy` on **systemd 259** under WSL2, repeated until `Start request
    repeated too quickly`. ⚠ **`Linger=yes` and the cgroup layout are both
    healthy**, which is what rules out the two usual causes. So the ROOTLESS
    socket is never created, while the ROOTFUL one is served by system systemd and
    answers perfectly.
    ⛔ **A full terminate and a fresh boot did not fix it**, so it is not a latch;
    it reproduces from boot. The recovery that works is one command:
    `podman system connection default podman-machine-default-root`.
    ⭐ **FIXED IN THE TOOL, not in a document.** `DiagnosePodman` runs ONLY on the
    failure path and adds two sentences it has MEASURED: that the machine reports
    Running so start will not help and init would build a second one, and the name
    of a registered connection it has just DRIVEN successfully, with the command
    to make it the default. Where nothing answers it names `user@1000.service`
    instead of inventing a command. 15 cases and **5 mutation rows, 5 of 5 red**.
    ⛔ **Two of those rows came back THEATRE first.** The cases asserted only that
    the diagnosis stayed SILENT for a nil or unrelated error and never that it
    SPOKE, so removing the whole guard left them green. The sentence-building is a
    function with no process in it now, so what a consumer reads is driven
    directly on a host with no podman at all.
    ⭐ **And the gap it was blocking closed the same hour**: 27 shell invocations
    across Windows, the base and six container images, musl and glibc, one digest.
77. ⛔ **GIT BASH ON WINDOWS ATE A LEADING SLASH FROM `--text`, AND IT ATE IT
    TWICE IN THIS SESSION BEFORE I SAW IT.** `--text '// a comment'` reached the
    program as `/ a comment`, so a Go file got `/ Name is what...` and a test file
    got `/ at builds...`, both of which stopped the package compiling. ⚠ **Neither
    call returned non-zero.** The write succeeded and the bytes were wrong, which
    is the exact failure this tool was built to remove, arriving through the one
    door it cannot close.
    ⭐ **MEASURED 2026-09-17, both halves.** `--text "//double-slash"` writes
    `/double-slash`; the same payload through `--b64` writes `//double-slash`.
    ⚠ **The mangling is MSYS's path translation and it happens BEFORE the program
    starts**, so nothing in the tool can detect or undo it: by the time `main`
    runs, the argument it was given is simply the shorter string.
    ⛔ **SO THE FIX IS NOT CODE, IT IS THE CHANNEL**, which is what the tool has
    always said and what its author did not do. Written into the skill with both
    commands, because an agent writing Go, C or JavaScript comments from Git Bash
    meets this on its first file.
    ⚠ **I diagnosed it as "a mystery" the first time** and retyped the line rather
    than asking why, which is how the second one happened four hours later.
78. ⛔ **A RELEASE STEP THAT PROVES A REFUSAL ENDED HOLDING THAT REFUSAL, AND
    FAILED THE WHOLE RELEASE AFTER PRINTING EVERY SUCCESS LINE IT HAS.** The step
    runs the staged `text-tool` and asserts it REFUSES a wrong `--expect`, because
    a build with that guard compiled out would pass every other line. Proving a
    refusal means running a command that exits 1 on purpose, and a pwsh step takes
    its status from `$LASTEXITCODE`. The log reads `the staged text-tool wrote,
    edited and refused` and then `##[error]Process completed with exit code 1`.
    ⚠ **Nothing published**, so no consumer saw it: the publish job failed before
    creating the release. The tag was not moved and the version was not bumped -
    `release.yml` takes a `workflow_dispatch` with an existing tag and checks THAT
    tag out, while the workflow FILE comes from the ref it is dispatched on.
    ⭐ Fixed with an explicit `exit 0` and the comment beside it: a step that
    asserts a command FAILS has to say how it itself ended.
79. ⛔ **THE NUMBER OF PUBLISHED ASSETS WAS WRITTEN DOWN IN THREE PLACES AND I
    UPDATED ONE.** The second attempt at `wsl-toolkit-v3.1.0` built every asset
    correctly and failed at `expected 7 assets to sign and found 11`. The staging
    step COMPUTES its list, so adding `text-tool` moved it there; the signing step
    and the verifying step each carried a literal `7`.
    ⭐ **This is the door sweep's own finding for the third time in one session**:
    an enumeration goes stale silently, because nothing about a list of seven says
    an eleventh exists. It found `docs/consumers.md` naming no `text-tool` asset,
    and the root README listing no `text-tool` at all, before this.
    ⭐ Fixed by giving the count one home: staging writes `SIGN_COUNT` to
    `GITHUB_ENV` from the list it already asserts against, and both later steps
    read it. The assertion still means something - it catches `dist` holding a
    different number of files than staging produced.
80. ⛔ **OUR OWN DOCUMENTED VERIFICATION COMMAND FAILS IN GIT BASH ON WINDOWS.**
    `docs/consumers.md` tells a consumer to verify a signature with
    `--certificate-identity-regexp '^https://github\.com/...\.yml@'`, and Git Bash
    rewrites every `\.` to `/.`, so cosign is asked for
    `^https://github/.com/...release/.yml@` and answers `no matching
    CertificateIdentity found`. ⚠ **The signature is fine and the command is
    right**; the shell changed it in between, which is finding 77 reaching a page
    a consumer follows. Measured 2026-09-17 against the published
    `text-tool-windows-amd64.exe`: PowerShell answers `Verified OK`, Git Bash with
    `MSYS2_ARG_CONV_EXCL='*'` answers `Verified OK`, plain Git Bash does not. The
    page says so now, with the working spelling for each.
    ⭐ **Found by running the documented command rather than reading it**, in the
    end-to-end pass, which is the only way this class is ever found.

81. ⛔ **A PAGE CLAIMED A BEHAVIOUR THE TOOL DID NOT HAVE, AND THE ENTRY THAT
    WOULD HAVE BUILT IT AGREED WITH THE PAGE.** `wsl-toolkit.md`'s known limits
    said "the default log driver is `journald` ... The tool names `k8s-file` on
    the runs it owns". ⛔ **`git grep log-driver` over HEAD's code answers ZERO.**
    `containerScript` named no driver at all, so every job's container took the
    base default and `podman logs` on one answered 0 bytes on both streams and
    exited 0. ⚠ **`WSL-59`'s approach listed the same rule as a thing to do**, so
    the page said it was done and the entry said it was planned and the code did
    neither; the two documents agreed with each other and nothing compared either
    with the tree. ⭐ Found by the door sweep grepping for `log-driver` rather
    than reading the page. Fixed and DRIVEN: the container is `k8s-file` now and
    `podman logs` answers 6 bytes and 52.
82. ⛔ **THE GATE'S ANALYZER WALKED ONE DIRECTORY OF THREE, AND THE ONLY REAL
    FINDING IN THE TREE WAS IN THE HALF IT SKIPPED.** `checks.PowerShell` parsed
    every tracked `.ps1` and then ran `Invoke-ScriptAnalyzer -Path 'scripts'
    -Recurse`. Measured: **24 tracked files, 12 findings, 0 of them under
    `scripts/`**. ⭐ Widened to every tracked file, and proved by planting the
    defect back. ⚠ **`-Path` takes ONE path** and refuses an array with `Cannot
    convert System.Object[] to System.String`, which is why it is a loop.
83. ⛔ **`consumer.ps1` DECLARED ITSELF ASCII-ONLY AND HELD THREE NON-ASCII BYTES
    WITH NO BYTE ORDER MARK.** Its own header names the hazard: Windows
    PowerShell 5.1 decodes a mark-less file as the system code page. Measured:
    5.1 reads the character as `â›”`. ⚠ **It parses anyway**, because the byte is
    inside a comment, so the cost today is a false sentence rather than a broken
    file. ⭐ **It was the ONLY tracked `.ps1` with non-ASCII and no mark**; the
    other seven all carry one. Finding 82 is why nothing saw it.
84. ⛔ **A `podman pull` STALLED DEAD FOR 28 MINUTES AND THE SAME PULL THEN TOOK
    221 SECONDS.** `base ensure` inside `consumer.ps1 -WithJobs` reached
    `podman pull --platform linux/amd64 ghcr.io/pkgforge-dev/archlinux:latest` and
    stopped. Measured over a 25-second window while it was stuck: **0 bytes read,
    0 written, 0 processor time**. The process tree was alive and idle.
    ⛔ **THE STALL IS NOT DIAGNOSED AND IS NOT REPRODUCIBLE**, and saying so is
    the point: the registry answered normally minutes later, on the same engine,
    with the same reference. ⚠ **The first suspicion was wrong and reading the
    code corrected it**: the pull IS bounded, at 30 minutes, in `ExportRootfs`.
    ⭐ **What WAS ours is the silence.** `base ensure` printed `pulling <ref>` and
    then nothing at all, so a stalled pull and a slow one were the same picture
    for up to half an hour. That is `WSL-18`'s own rule - never emit nothing,
    render silence with a time on it - unapplied here. Fixed with a heartbeat
    every 30 s carrying the elapsed time, 2 cases.
85. ⚠ **FINDING 63 STATES ITS RULE MORE BROADLY THAN IT HOLDS, and the difference
    would send a reader to fix a correct line.** It says `$LASTEXITCODE` after a
    pipe is the pipeline's. Measured three ways on pwsh 7.6.6: no pipe **1**;
    piped to a CMDLET, `Out-Null`, **1**; piped to another NATIVE command, **0**.
    ⭐ So it is a pipe to a native command that loses it. `release.yml`'s staged
    `text-tool` assertions read `$LASTEXITCODE` after `| Out-Null` and are
    correct. ⚠ The safe habit is still to read it unpiped; what changes is that
    the existing `| Out-Null` lines are not defects.
86. ⛔ **A FILE NAMED `NUL` IN THE REPOSITORY ROOT BLOCKED THIS REPOSITORY'S OWN
    PRE-PUSH CHECK, AND GIT COULD NOT SEE IT.** `run --workspace .` refused with
    `workspace refused: NUL shrank while it was being read (0 of 198 bytes)`.
    ⚠ `git status --untracked-files=all` lists nothing, because git cannot stat a
    Windows reserved device name, so the file was outside every check this
    repository has. It held two SSH host-key lines for two ephemeral localhost
    ports, which is a `known_hosts` fragment the previous session's herdr
    remote-probe work wrote to a path called `NUL` expecting the null device.
    ⭐ Dated 2026-09-17T12:32Z, BEFORE this session, so the previous session's
    three container checks were the last that could have run. Removed by literal
    path with the `\\?\` prefix, which is the only way to touch a reserved name,
    and a copy is under this session's scratch as evidence.
87. ⚠ **`gc --apply` SWEPT ABOUT 250 HOST JOB DIRECTORIES from earlier sessions.**
    It is `gc` doing exactly what it documents, and it was run to clean up this
    session's own jobs. ⭐ Nothing tracked was touched and no distribution was
    removed. It is recorded because the host holds less than it did and a later
    session reading `resources` should not read that as a loss.
88. ⛔ **A CASE IN `acceptance.ps1` ASSERTED HALF OF WHAT ITS NAME CLAIMED.**
    `gc --job leaves every other job alone` computed `$named`, the entries the
    plan names for the job asked for, and never read it; the verdict was
    `$other.Count -eq 0` alone. ⛔ **So a `gc --job` that removed NOTHING would
    have passed it.** `WSL-91`'s closing carries the reading that settles it.
    Both halves are asserted now. ⚠ It is the "a test whose name
    claims more than it checks" row, found by an analyzer rule
    (`PSUseDeclaredVarsMoreThanAssignments`) rather than by a reading, in the
89. ⛔ **FIVE TIMESTAMPS WERE TYPED RATHER THAN READ, AND TWO OF THEM WERE IN
    THE FUTURE.** Three entry closings, a changelog heading and the summary's
    elapsed row: `16:20:00Z`, `16:40:00Z`, `15:05:00Z`, `16:55:00Z`, and "about
    2h 23m". The commit landed at **15:43:52Z** and the session had run **71
    minutes**. ⚠ **Every one of them is plausible**, which is the whole hazard: a
    reader has no way to tell a stamp that was read from one that was guessed,
    and two of these described work as finishing after the commit that carried
    it. ⭐ **The claim audit caught it on this session's OWN record**, in the last
    pass before printing, by asking the machine for the time instead of reading
    the file. ⛔ **The previous session recorded the same class** - "a commit body
    carried a timestamp typed rather than read from the machine" - and it
    happened again one session later, which is the evidence that a note is not a
    fix. All five are the commit's own instant now.

90. ⭐ **EVERY HOST-ENGINE CALL CARRIES A DEADLINE NOW, AND A STALL IS A
    SEPARATE ONE.** Finding 84 left a real gap: the pull was bounded at thirty
    minutes, which is the right ceiling and useless against a pull that has
    STOPPED. ⛔ **The deadline was also chosen at each of EIGHT call sites** -
    90 seconds for `info`, five minutes for `create`, thirty for `pull`, and
    whatever the caller held for the rest - which is the guard-at-many-call-sites
    shape `RULES.md` section 3 already names.
    ⭐ **`engineCall` is the one door**, with a total ceiling defaulting to two
    minutes and an optional STALL deadline of four for a transfer. A pull moving
    bytes over a slow link is never stopped; one that has produced nothing for
    four minutes is given up, and the refusal SAYS it was a stall rather than
    reporting a slow link.
    ⛔ **The guard that keeps it found an EIGHTH call site on its first run.**
    `TestEveryEngineCallCarriesADeadline` reads `engine.go` and refuses a reach
    for the host engine through the raw process helpers; the connection probe
    inside `podmanWorkingConnection` was not one this session enumerated. ⚠ **This
    said SEVEN until lens A counted them**; there are eight. Finding 100.
    ⭐ **DRIVEN AGAINST A REAL CHILD, both directions**: a process that printed
    one line and slept for ever was given up after **3.2 s** against a 2 s
    limit, naming the stall; a process talking every second for six seconds,
    three times the stall window, ran to completion untouched.
91. ⛔ **THE MUTATION HARNESS NEVER ASKED WHAT A CASE DID BEFORE THE MUTATION,
    AND THAT IS FINDING 1, THE OLDEST IN THE RECORD.** It deleted a guard, ran
    the case, saw red and reported "went red". A case that was ALREADY FAILING
    therefore certified every guard it was named by. ⭐ **It runs the cases
    unmutated first now**, cached per module and pattern so a table where twenty
    rows name one case pays once; a row over a red case is BROKEN and says so.
    ⚠ **The cost is measured: 21 rows in 30.3 s**, because the cache collapses
    the repeats.
    ⛔ **AND THE FIRST FULL RUN FLAKED.** Two rows reported BROKEN over a
    baseline that passed alone moments later, with no code between the two runs.
    The staging churns a temporary directory hard and a Windows delete is
    asynchronous. ⭐ A single retry ON A FAILURE only: a genuinely red case
    fails twice, so it cannot mask one, and retrying a PASS would be the
    dangerous direction and is not done.
92. ⛔ **A BROKEN MUTATION ROW DISCARDED THE COMPILER OUTPUT.** Finding 41: the
    reason read "does not compile" with the output assigned to nothing one line
    below it, met three times in one day, every time forcing a session to
    reproduce the build by hand. It carries the compiler first line now and
    names the ROW as the thing to rewrite rather than the tree.
    ⚠ **The reporter first attempt picked the wrong line**, the one
    `go test ./...` prints for a module whose root package holds no tests, so a
    reason naming the wrong thing existed for about ten minutes and was caught
    by reading its own output.
93. ⭐ **A KILLED `repo mutate` SWEEPS ITS OWN LEFTOVERS NOW.** Finding 32. The
    staged copy is removed by a `defer` a killed process never runs, so it
    survived in whatever `TEMP` named at the time. ⛔ **The first run of the new
    sweep removed the real one: 122 MiB, left since 2026-09-14**, which the
    record had been carrying as safe to delete by literal path. ⚠ An age
    threshold of an hour, because a concurrent run staging is live.
94. ⛔ **A CASE VERDICT DEPENDED ON WHAT RAN BEFORE IT, AND BOTH ANSWERS WERE
    REPRODUCED.** Finding 37. Run alone the case reported four rows of its own
    exemption list as stale; the full package passed. Measured both ways on
    2026-09-17 before anything changed.
    ⭐ **The cause was a package-level registry it ADDED to rather than built**,
    and it builds its own now. ⛔ **Making it consistent then made it fail
    consistently**, which is the honest half: `base grant`, `base revoke`,
    `bsd fetch` and `bsd run` were named in the exemption list and never built
    by the walk, so they could never be seen to take `--json`. All four are
    built now, and the case agrees with itself isolated and in a full run.
95. ⭐ **TWENTY-NINE ERROR MESSAGES NAME THE GUEST OWN LINE NOW.** Findings 12,
    13 and 15. A failed guest command was named by the FIRST line of its output,
    and the first line is regularly a wrapper line: a base built with automount
    off printed 93 translation lines, and a fedora `newuidmap` failure sat
    behind a podman warning and needed a diagnostic build to read. ⛔ **The
    knowledge already existed and was applied once**: `WSL-85` wrote
    `guestLines` and used it at the verifier alone. `guestFailure` is that
    filter with one home and 29 callers.
    ⛔ **AND THE MUTATION HARNESS DELETED HALF OF WHAT WAS WRITTEN.** A noise
    filter skipping warning and progress prefixes came back THEATRE: in every
    capture measured the noise comes BEFORE the error, so taking the LAST guest
    line already steps over it. Finding 59 says the fix is to delete the
    redundancy rather than strengthen the case, and it is deleted. ⚠ What would
    bring it back is a capture where a warning comes last, which is plausible
    and has not been measured here.
96. ⛔ **A CHECK WRITTEN FOR FINDING 14 CONTRADICTED A MEASUREMENT THIS
    REPOSITORY HAD ALREADY MADE, AND DRIVING IT IS WHAT CAUGHT THAT.** The
    verifier `interop on` arm was empty, so a base configured with interop on
    over a guest without it verified cleanly. A check reading the binfmt handler
    was written, and on its first run against the real `wsl-toolkit` base it
    reported **usable false**.
    ⚠ **`WSL-68` had measured that reading across two distributions and three
    utility-VM lifetimes**: the handler is PRESENT on a distribution configured
    off and ABSENT on one configured on, both values on the SAME distribution.
    It is misleading in both directions, which is why `base doors` already
    reports it as an info row with no verdict.
    ⭐ **So the check was removed and the empty arm carries the reason instead.**
    The real attempt lives in `base doors`, which places a two-byte MZ file and
    RUNS it. ⛔ **The finding closes as no check being possible from inside the
    guest, with the measurement beside it**, rather than as a check.
97. ⭐ **THE TWO READERS OF THE AUTOMOUNT ROOT AGREE NOW, AND A CASE HOLDS THEM
    TO IT.** Finding 23. The verifier hardcoded `/mnt` while the shell profile
    read the key from `/etc/wsl.conf`, so a distribution adopted with a hand-set
    root had its drives mounted where the verifier was not looking. ⚠ **They
    cannot be merged**: one is embedded in the executable and the other is
    fetched by URL and must work with no executable at all, which is exactly the
    shape that needs a check rather than a shared function. Six rows, including
    a quoted value, a trailing slash and two keys.
    ⛔ **The container check caught the fallout and the local gate did not.**
    The drives case skips on Windows and drives a real POSIX shell on Linux, so
    a substitution anchor this change deleted showed up only in `golang:1.25`.
    That is finding 42 class, caught before a push by the check that exists for
    it.
98. ⭐ **A HOST-WIDE REPAIR NAMES THE OTHER INSTANCES NOW.** Finding 67
    mechanical half, which the record said was cheap and unwritten. A stale boot
    id is caused by `wsl --shutdown`, which invalidates it in EVERY distribution
    holding an engine; the remediation now names the other instances this state
    directory manages and gives the exact command for each.
    ⚠ **It says LIKELY and unprobed**, because nothing probed them, and a note
    asserting damage it never measured would be the fabricated-number row.
    ⛔ **NOT DRIVEN AGAINST A REAL STALE BOOT ID.** Planting one by writing a
    `bootid` file under the runtime directory did not reproduce the condition:
    podman keeps it in its own state database, and corrupting that to force the
    message was not worth what it would cost. The note is proved by five case
    rows over a pure function, and this sentence is the part that was not
    measured.
99. ⭐ **THE CONSUMER RUNNER FETCHING EVERY ASSET IS A DECISION NOW, NOT AN
    OVERSIGHT.** Finding 31 read it as a page disagreeing with a script: the
    register tells a consumer to take the executable and `SHA256SUMS`, and that
    file takes all 22 assets including 65 MiB of herdr. ⛔ **Removing the fetch
    would delete the only check anywhere that herdr four builds are signed and
    match their digests**, and nothing would replace it, so it stays and says
    why. ⭐ **What was missing was the other half**: nothing tested that the
    SMALLER set the page describes is actually enough. A case now copies just
    those two files into an empty directory, checks the digest the way a
    consumer would, and RUNS the tool from there.
    directory finding 82 says was never analysed.
100. ⛔ **THE RECORD SAID SEVEN ENGINE CALL SITES AND THERE ARE EIGHT.** Finding
     90, the commit body and the review pass all said the deadline had been
     chosen at seven places and that the new guard found a seventh.
     `grep -c "engineCall{"` over `engine.go` answers **8**: `info`, `pull`,
     `create`, `rm`, `export`, `machine list`, `connection list` and the
     per-connection probe. The guard found the EIGHTH. ⚠ **Nothing was built on
     the wrong number**, which is why it is a correction rather than a rebuild;
     what it cost was a sentence a later reader would have counted and
     disbelieved. Found by lens A, which starts from a number rather than a
     sentence.
101. ⭐ **THE MUTATION JOB WAS 26 MINUTES ON EVERY PUSH, AND IT IS THE COPY.**
     Measured across four CI runs: **26.4, 26.6 and 27.2 minutes**, the last two
     carrying the baseline this session added, so that addition is about **45
     seconds** and the rest predates it. ⭐ **The phases, measured rather than
     guessed**: one `tools/windows/wsl-toolkit` row is **6.40 s**, of which the
     module copy is **3.13 s**, `go build ./...` **1.34 s** and `go test`
     **1.49 s**. That module holds **332 of 419 rows**, so the copy alone is
     about 17 minutes of the pass.
     ⭐ **Two changes, each measured on the same 20 rows.** One staged copy per
     module rather than one per row, with the mutated file restored byte for
     byte and the restore VERIFIED, and the copy dropped where it does not take
     so a dirty tree can never poison the next row: **6.40 to 2.85 s**. Then the
     separate `go build ./...` removed, which the baseline makes unnecessary
     because it has already proved the module compiles: **2.85 to 2.01 s**.
     ⚠ **20 of 20 proved at each step.** ⭐ **The whole table then ran on the
     finished harness: 390 ok, 0 THEATRE, 0 BROKEN, 29 platform SKIPPED, in
     18.4 minutes on this Windows host.** ⛔ **That is NOT a like-for-like
     speedup figure**: the 26 minutes was CI on ubuntu and no full-table run
     was timed locally before the change, so the comparable number is the
     per-row one above and CI own next run is what settles the rest.

     ⚠ **CI MEASURED THREE TIMES AND ONLY THE FIRST WAS DRAMATIC**: 19.7, 24.0
     and 24.4 minutes, against 26.4, 26.6 and 27.2 before. That is a mean of
     about 26.7 against 22.7, on a shared runner, and two of the three sit close
     to the old range. ⛔ **So the record does NOT claim a CI percentage**: the
     firm figure is the per-row one measured on the same 20 rows, and the CI
     numbers are given in full so a reader can judge them.
102. ⛔ **REMOVING THE DUPLICATE COMPILE MADE A BRANCH UNREACHABLE, AND CI
     CAUGHT IT AS THEATRE.** With the baseline refusing a pattern that matches
     no case BEFORE anything is mutated, and a mutation changing source rather
     than test names, a post-mutation run that started no case can only be a
     module that stopped compiling. So `case v.Cases == 0:` could no longer
     decide anything, and the row aimed at it came back **THEATRE** on the
     ubuntu runner: **416 of 419**, with two platform SKIPPED beside it.
     ⭐ **Reproduced locally, then diagnosed by planting the mutation BY HAND
     and printing the verdict**, which is what showed the baseline had already
     answered. The dead branch is deleted and the row points at the guard that
     does the job now. ⚠ **This is finding 59 for the third time in one
     session**, and the third time it was the harness catching redundant code
     rather than a weak case.
103. ⛔ **`gh release create` UPLOADS INSIDE THE CALL THAT CREATES THE RELEASE,
     AND DELETES THE RELEASE WHEN AN UPLOAD FAILS.** The first attempt at
     `wsl-toolkit-v4.0.0` built every asset, signed and verified all 22, and then
     ended:

     ```text
     HTTP 422: Validation Failed (.../releases/390943600/assets?name=herdr-0.9.1-linux-x86_64)
     ReleaseAsset.name already exists
     ```

     ⚠ **The asset had landed and gh retried it**, over about 65 MiB of herdr
     builds and seven minutes of uploading, and the collision took the whole
     release with it: release 390943600 answers **404** now, so there was nothing
     to resume from. ⛔ **AND THE STEP WAS NOT RE-RUNNABLE**: running it again met
     the same shape.
     ⭐ **FIXED IN THE WORKFLOW, not by retrying until it worked.** The release is
     created EMPTY, the assets go up one at a time with `--clobber`, and the step
     READS BACK what is on the release and refuses a count short of what staging
     produced. An upload that already landed is replaced rather than refused, so
     the step can be run again against a tag until it completes.
     ⚠ **The publish that actually landed used the OLD step**, on a re-dispatch,
     which is what says the 422 was transient rather than deterministic. The fix
     is what stops it costing a release next time, and it has not itself
     published anything yet.


104. ⚠ **IDS AND ANSWERS ARE STILL HARD TO USE, survey P3.** 7.0.0 refuses a shortened
     `gc --job` id and names the instance in every hint. A unique prefix, the `wtk-`
     container form, one-line JSON and structured `gc` entries are not taken. podbox
     carries the workarounds.
105. ⚠ **RETENTION, P5.** An ephemeral job still keeps its host record, and a killed
     client leaves its job running. A cancel-on-exit option is the ask, with open
     records closed when the owner lock is free.
106. ⚠ **NOTHING IS CACHED BETWEEN JOBS, P7.** Each job installs its toolchain again.
     A named cache, `--cache NAME:/path`, would save about 25 s and 53 MB a podbox job.
107. ⚠ **NON-ROOT JOBS, P8.** The `--user` account must exist in the image, `/work` is
     root's, and `base exec` has no `--user`. A `--create-user` and a `base exec
     --user` are the asks.
108. ⚠ **`base exec` LACKS WHAT `run` HAS, P9.** No `--input`, artifacts, `--user` or
     stdin, and `--dir` takes guest paths only. 7.0.0 added `--env` and `--env-file`.
109. ⚠ **A 9P GRANT IS SLOW, P10.** pg-toolkit copies its checkout into ext4 by hand.
     A git-aware `base sync` is the ask.
110. ⚠ **`stop` DOES NOT REACH A SESSION'S ESCAPED CHILDREN, P13.** podbox runs its own
     watchdog. A cgroup or a systemd scope per session would let `stop` and a deadline
     end all of it.
111. ⚠ **THE TOOL'S EXIT 2 IS A JOB'S EXIT 2, P14.** Without `--json` a caller cannot
     tell "could not run" from a job that exited 2. A distinct code is the ask, and it
     would be a break.
112. ⚠ **AN INPUT FILE KEEPS CRLF AND NO EXECUTABLE BIT, P15.** Wrappers write a runner
     that picks a shell. An executable input form that normalises line endings is the
     ask.
113. ⚠ **A VERSION FLOOR, P16.** Every wrapper checks the tool is on `PATH`, and
     pg-toolkit gates its version. A `requires` floor in a project's configuration is
     the ask.
114. ⚠ **ENGINES INSIDE A BASE, P18.** Root podman needs cgroupfs, `/dev/kvm`
     permissions reset at each boot, and host images are loaded by hand.
115. ⚠ **JOB DEFAULTS IN A PROJECT'S CONFIGURATION, P20.** 7.0.0 added `jobs.exclude`
     and `jobs.gitignore`. Image, timeout, env, user and a version floor are still set
     in each wrapper.
116. ⚠ **TWO ACCEPTANCE CASES ARE NOT ISOLATED FROM WHAT THEY RUN BESIDE.** The tick
     case failed while the machine also ran mutation rows and `check-go`, and passed
     idle. The marker case writes the instance's own `config.json`, so on an instance
     whose configuration asks for systemd it left the base booted without it, and
     `ready` then failed. A fresh scratch instance passes 102 of 102.

### Review findings

⭐ **2026-10-21, three reviews of the 7.0.0 change set**, everything since
`d52040b`: correctness, safety, and the contract with the documents. Each finding was
read back against the code before it was fixed, and each fix carries a case and a
mutation row where a case could hold it. Every entry a finding touched carries a
dated amendment.

- **Correctness, six and one plausible, all real.** Two gone grants blocked each
  other's revoke. `--exclusive` was dropped on a helper route the process chose. A
  `stop` was not read while a job waited for its name. `gc --job` exited 0 on an
  instance with no base. A `wait` named the wrong instance. `--gitignore=false` was
  overruled, and a gone grant's mount failed the verifier.
- **Safety, four.** git ran in a tree a container or a helper client wrote, which is
  `WSL-119` and dates from `d67c1e6`. A nested repository's own ignore rules were not
  read. An empty narrowing value cleaned every job, and a grant gone mid-ensure could
  cost the base.
- **Contract.** Six claims of the manual the code did not keep, JSON fields the manual
  never named, `ready` naming `base reclaim` for a base whose engine refused, and the
  breaks table, which it completed.

⛔ **Two rows came back THEATRE in CI's Linux run of `54547dd`, and red here.** Their
cases asserted on Windows alone. Both assert on every host now, and this session's
rows ran in `golang:1.25` before the next push.

⭐ **2026-09-18, three reviews of the DOCUMENTS, three of the RECORD and three
of the SKILLS**, asked for by name. ⚠ **Each set uses lenses suited to its
subject**, because a door sweep over a document is not a door sweep.

#### The documents

**Does a rule this session learned have a home?** ⛔ **No, and
`forbidden-patterns.md` says in its own words to grow it.** Three classes were
met today and none had a row: a total deadline used as the guard against a hang,
a guard chosen at each call site rather than at one door, and two documents
agreeing with each other about code neither was compared against. All three are
rows now, each with what it caused. ⭐ `reviews.md` gained the three things the
guard-mutation lens learned: a case already red proves nothing, a mutation that
stops the module compiling is neither red nor green, and a THEATRE verdict may
be telling you the CODE is redundant.

**Does the router still route to things that exist?** ⭐ **Yes.** The 21 tools
`AGENTS.md` names were resolved against the disk, and every cited path in every
document resolves, which the gate also asserts.

**What did this session change that a page still describes the old way?**
⭐ **Nothing.** The observation flags are in the generated manual, which carries
`log-profile` in seven places, and no page still says `run` carries `--tick`
alone. ⚠ **What would have made this fire** is a page describing `run` written
before today; the usage page was moved and rewritten in the same change, which
is why it did not.

#### The record

**Does it contradict itself?** ⛔ **It did, in three places.** The engine call
sites were written as seven and there are eight; two of the three were passages
QUOTING the wrong claim, which are correct as they stand, and the third was a
live sentence and is corrected. ⭐ **The changelog is amended in place with a
dated note** rather than edited silently, which is rule 4 of its own page.

**Do the cross-references resolve?** ⭐ **Yes, and this is checkable rather than
readable**: every `finding N` in the record names a finding that exists, the
numbering runs 1 to 102 with no gaps, and the counts agree with the rows.

**Do the closings still describe what the code does?** ⭐ **Yes, and one was
deliberately left alone.** `TOOL-19`'s closing says the harness asks for five
answers at once, which is still true although the no-case answer now comes from
the baseline rather than from the branch after the mutation. ⛔ **`ENTRY.md`
forbids rewriting a closing**, and it is not misleading, so it stands.

#### The skills

**Does each one match what the tool now does?** ⛔ **The text-tool skill had a
stale row.** Its troubleshooting table said `needs --expect N` comes from
`--replace`, `--after` or `--before`; `--between` joins them, and the tool's own
message names all four. The `--json` section named no `op` field. Both fixed,
and ⭐ **the `op` was verified by running the binary rather than by reading the
code**.

**Would a cold reader end up somewhere wrong?** ⛔ **Yes.** The skill states the
`--between` refusal unconditionally, and a reader holding a 3.1.0 binary will
not see it, because the flag is optional there. A measurement carries its
conditions or it is not a measurement, so the section names the version and
points at `--help` for what the reader's own copy requires.

**What has this session learned that a skill does not say?** ⛔ **Two things,
both operator-facing.** A `wsl --shutdown` breaks every instance holding an
engine and the remediation now names the others, so repairing the one that
complained is not enough. And a stalled engine call is given up in minutes with
a line that says STALL rather than hanging. Both are rows in the skill's
when-it-is-broken table now.
⭐ **2026-09-17, three MORE reviews, asked for after the second half.** ⛔ **They
are three lenses the session had not used**, because four more passes of the
door sweep, the guard mutation and the claim audit would be one sweep written up
three times, which `reviews.md` refuses by name.


**Lens A, what was measured but never verified** - it starts from a number taken
on trust rather than from a sentence. ⛔ **One of this session own claims was
wrong.** The record and the commit body say the engine deadline was chosen at
SEVEN call sites and that the new guard found a seventh; `grep -c` over
`engine.go` answers **EIGHT** constructions, so the guard found the EIGHTH.
⭐ **Two other numbers held when checked**: `guestFailure` has **29** call sites
outside the tests, the definition excluded, which is what was claimed; and the
sweep 122 MiB against finding 32 recorded **127 MiB** is two measurements taken
a day apart by different methods, which is named here rather than left as a
contradiction between two live lines.

**Lens B, what does this cost and who pays it** - the resource lens, and nothing
else this session had asked the question. ⛔ **The mutation job runs 26 minutes
on every push**, measured across four runs: 26.4, 26.6 and 27.2 minutes, the
last two carrying the baseline this session added, so that addition costs about
45 seconds and the other 26 minutes predate it.
⭐ **The phases were measured rather than guessed.** One `tools/windows/wsl-toolkit`
row takes **6.40 s**: the module copy **3.13 s**, `go build ./...` **1.34 s**,
`go test` **1.49 s**. That module holds **332 of the table 419 rows**, so the
copy alone is about 17 minutes of the pass.
⭐ **Two changes, each measured on the same 20 rows.** One staged copy per module
instead of one per row, with the mutated file restored byte for byte and the
restore VERIFIED: **6.40 to 2.85 s per row**. Then the separate `go build ./...`
removed, which the baseline makes unnecessary because it has already proved the
module compiles: **2.85 to 2.01 s per row**. 20 of 20 still proved at each step.
⛔ **AND CI CAUGHT A REGRESSION FROM THIS LENS OWN FIX**, which is the best
argument for the lens. Removing the duplicate compile made
`case v.Cases == 0:` unreachable - the baseline refuses a pattern that matches
nothing BEFORE anything is mutated - so the row aimed at that branch came back
THEATRE. The dead branch is deleted and the row points at the guard that does
the job now. Finding 59 for the third time in one session.

**Lens C, what would a fresh reader do wrong with what I wrote** - it starts
from the reader rather than from the code, and both findings are in text this
session had already committed. ⛔ **A refusal sent a reader to the wrong place.**
One stall sentence was shared by every engine call, so a ROOTFS EXPORT that
stalled told the reader to go and check the registry, which an export never
touches. Each call carries its own hint now. ⛔ **And the page a consumer
actually reads said nothing about the break.** `WSL-93` named the `--between`
change in its own Consumers section, which is the entry; `docs/consumers.md` is
the register, and a consumer on 3.1.0 had no way to learn from it that a call
which exited 0 now exits 2. It carries the before-and-after and what a caller
does about it.

⚠ **What a quiet pass would have needed here.** None was quiet. Lens A came
closest to it: two of the three numbers it checked were right, and what it
bought was the third plus the reading that a 122 and a 127 are two measurements
rather than a mistake.
⭐ **2026-09-17, the reviews of the second half.** The operator refused the
handover, so these are reviews of the work that followed it.

**Pass 1, the door sweep** - "what else reaches the host engine, the mutation
harness and a guest failure message?" It enumerated by grep rather than from
memory, and ⛔ **it is the only pass here that was turned into a CHECK.**
`TestEveryEngineCallCarriesADeadline` reads `engine.go` and refuses a reach for
the engine through the raw process helpers, and it found an EIGHTH call site on
its first run, inside `podmanWorkingConnection`, which the sweep by hand had
missed. ⚠ **This passage said SEVENTH until lens A counted the constructions**;
finding 100. ⭐ The same lens over `firstLine` found 29 error messages naming a
wrapper line rather than the guest, where the record had counted 23.

**Pass 2, the guard mutation** - "can each new guard actually fail?" 8 rows, 7
red, each case green unmutated first. ⛔ **The eighth came back THEATRE and the
code it guarded was DELETED**, which is finding 59 rather than a weak case: in
every capture measured the noise a filter would skip comes BEFORE the error, so
taking the last guest line already steps over it. ⭐ **And this pass improved
the instrument it runs on**: the harness now runs a case unmutated first, which
is finding 1 and the oldest in the record.

**Pass 3, the claim audit** - "which sentence about to be published is not
backed by an artefact?" ⛔ **Two failed, and one of them was a check written
this session.** The interop guard asserted that a missing binfmt handler means
interop is unavailable; `WSL-68` had measured the same reading as PRESENT on a
distribution configured off and ABSENT on one configured on. The guard was
removed rather than the measurement re-argued. ⚠ The second was the reporter in
the mutation harness, which named `[no test files]` as the reason a case failed.

**Pass 4, what the driven pass showed that the suite could not.** ⛔ **Four.**
The interop check reporting the operator own base unusable, which only a run
against a real base could show. The baseline flake, which only a 21-row pass
could produce. The 122 MiB sweep, which only ran because the code ran. And
`TestTheVerifierReadsTheDrivesItPromises` going red in `golang:1.25` while the
local gate stayed green, because it skips on Windows.

⚠ **What a pass with nothing to report would have needed.** None was quiet. The
closest was the door sweep over the mutation harness: its three findings were
already written down as 1, 32 and 41, so what it added was the reading that they
live in one file and are one change rather than three.

⭐ **2026-09-17T14:42Z, the closing session's four reviews.** Each pass names
what it looked at that the others did not.

**Pass 1, the door sweep** - "what else reaches the observation layer, the
consumer runner and the edit tool?" It enumerated by
`git ls-files | xargs grep -l` rather than from the task list, over four
subjects: every construction of a `JobSpec`, every reader of an `Event`, every
caller of `consumer.ps1`, and everything naming a container log driver.

⭐ **Four doors it settled.** `Replay` renders `e.Text`, the already-rendered
line, so the new structured fields on `TICK_FACTS` are additive and a recorded
log still replays. `cmd_ready.go` builds a `JobSpec` and was not on the task
list; it passes no relay, so it is unaffected. `release.yml` drives the staged
`text-tool` with `--replace` and never `--between`, so the release check is not
broken by requiring `--expect`. And `provision.sh` already writes
`events_logger = "file"` for the same reason the log driver needed naming, which
is the tree having met this class before.

⛔ **And it found finding 81, which is the best of the session.** Grepping for
`log-driver` rather than reading the page turned up ZERO occurrences in HEAD's
code, under a manual row asserting the tool named `k8s-file` and an entry
listing the same rule as work to do. ⭐ **Two documents agreed with each other
and nothing compared either with the tree.**

⛔ **It also found the inference the fix then invited.** `inspect` renders
`logs journald` from `Host.LogDriver`, which is the ENGINE'S default and true;
with a job's container now on `k8s-file`, a reader of `inspect JOB` would draw
the wrong conclusion from a correct fact. The row names its scope now.

**Pass 2, the guard mutation** - "can each new guard actually fail?" 13 new
rows, **13 of 13 red**, each case green unmutated first, and the three live
plants a row cannot reach: a refusal in `cmdConfig`, a case dropped from the
local consumer path, and the byte order mark put back under `tools/`.

⚠ **One row came back `BROKEN, does not compile`** before it could go red,
which is finding 41 met again: deleting `math.Round` left the import unused.
Rewritten as `math.Trunc`, which keeps the reference and changes the answer.

⛔ **The lens's real find was a guard it refused to write.** The pull heartbeat
has two cases and NO row: the only mutation available is removing the
`if log == nil` early return, and with it gone the case still passes, because a
goroutine that writes to a nil log is not observable from the call site. ⭐ A row
that cannot go red is theatre, so none is written and this sentence is the
record of why.

**Pass 3, the claim audit** - "which sentence about to be published is not
backed by an artefact?" It read every page this session touched, and every
number in this record, against the command that produced it.

⛔ **Six failed, and the sixth was in this record.** The manual's `k8s-file` claim, finding 81, which is the one
that mattered. `consumer.ps1`'s ASCII-only header, finding 83. The record's
baseline of "gate 21 of 21" against a gate with 23 checks at that commit. The
record's "49 tracked scripts" against **51** at the same commit, which this
session did not change. And `applyBetween`'s own comment, which said a file with
two ranges "refuses rather than silently changing the first" over a guard that
was optional. ⛔ **And five timestamps in THIS record, typed rather than read,
two of them in the future**, caught by asking the machine for the time in the
last pass before printing. Finding 89.

⭐ **One existing finding was narrowed rather than repeated.** Finding 63 says
`$LASTEXITCODE` after a pipe is the pipeline's. Measured three ways: it is a
pipe to a NATIVE command that loses it, and a pipe to a cmdlet does not. Acting
on the broad wording would have sent a reader to "fix" correct lines in
`release.yml`. Finding 85.

**Pass 4, what the driven pass showed that the suite could not.** ⛔ **Five, and
no case could have produced any of them.**

- ⛔ **`run` PANICKED AT STARTUP** with `flag redefined: tick`, on the first
  invocation, because `jobFlags` and `logFlags` each bind a `--tick` and the two
  had never met. A suite that never runs the binary cannot see a flag set built
  at registration time.
- ⛔ **The heartbeat said `disk unreadable` about a container**, which claims a
  figure was sought over a thing with no disk to seek.
- ⛔ **The renderer wrote the adapter's sentence.** `no per-container cgroup
  here` was rendered for a DISTRIBUTION too. ⭐ Found by running the same command
  both ways, which is `WSL-59`'s own acceptance: neither side alone shows it.
- ⛔ **A `podman pull` stalled for 28 minutes**, finding 84, and the silence
  around it was ours.
- ⛔ **A file named `NUL` blocked the pre-push container check**, finding 86, and
  git cannot see it, so no check in this repository could have.

⚠ **What the suite's own lens would have needed to fire.** No case in
`observe_test.go` failed after it was written, which means every one was written
against a defect already understood. The four things that were NOT understood
came from running the command.

⭐ **2026-09-17T10:01Z, the release session's four closing reviews.** Each pass names
what it looked at that the others did not.

**Pass 1, the door sweep** - "what else reaches a published release, and what else
reaches the things I changed?" It enumerated the release's readers with
`git ls-files | xargs grep -l`, which found **21** files naming a release URL or API,
rather than listing the two or three anyone would name from memory. ⭐ Three answers
the sweep settled: `release.go` picks its asset by exact name and reads its
`SHA256SUMS` line by name, so a file with seven lines instead of three changes
nothing; `consumer.ps1` fetches every asset by design and is **the only thing that
verifies herdr's four files in a `wsl-toolkit` release are signed and match their
digests** - ⚠ it does NOT assert they are PRESENT, because its presence assertion
names the two `wsl-toolkit` executables alone and `release.yml`'s staging count is
what refuses a release missing one of herdr's, which is the right split because a
consumer does not need herdr; and the nightly's tag
regex cannot match `wsl-toolkit-v*` while `LatestRelease` skips prereleases, so the
two lookups cannot shadow each other in either direction. ⛔ **And it found finding
68**: `WSL-90`'s own door sweep listed `bootstrap.sh` and `remote.go` as release
readers a prerelease cannot reach, and neither reads this repository's releases at
all - `bootstrap.sh` names exactly one owner anywhere and it is PowerShell. The
conclusion was right and the reason was not, which is a reason that would survive the
change that broke it.
⭐ **The same lens on this session's own changes found three more.** The manual has
**two** flag renderers and fixing the roff one left the plain-text one publishing
`--c`. `set-record.mjs` moves counts and touches no prose, so the new work-order rule
can now be tripped by closing an entry - said in `scripts/README.md` where somebody
closing one will read it. And finding 3 named `check.ps1` where the defect is in both
halves of the pair.

**Pass 2, the guard mutation** - "can each new guard actually fail?" `repo mutate
--only release:` **7 of 7 red before the tag was cut**, over the code the release was
about to exercise. Five new rows for the work-order rule, **5 of 5 red**; one for the
manual, red. Every case green unmutated first.
⭐ **Two things a row could not have reached.** One case had to assert the finding's
MESSAGE rather than the count, because with the heading guard disabled a *different*
guard also reports exactly one problem - so that row would have read as proved over a
guard that does nothing. And the rule was planted BY HAND in the real
`TODO/PROGRESS.md`, both halves, because a fixture cannot show what the message looks
like against the actual record: it read `(WSL-84, WSL-84)`, one entry named twice by
one item, which no fixture covered. Restored byte-identical by SHA-256, exit 0 again.
⛔ **The gap that remains is finding 33 with a third occupant**: `release.yml`'s
staging, counting and signing guards have no harness, and the release run is the only
thing that exercises them.

**Pass 3, the claim audit** - "which sentence about to be published is not backed by
an artefact?" ⛔ **Four failed.** herdr's newest stable is `v0.9.1` and two pages plus
a workflow comment said 0.9.0, which mattered because the release carries whatever
that lookup returns. This session's own `WSL-59` amendment conflated two containers'
events into one claim and quoted "50 lines" as though it were a property of a
container when it is a property of the window - re-measured as six records for one
container. Finding 8 does not reproduce and is narrowed rather than closed, with the
reason its original observation can no longer be checked. And a commit body carried a
timestamp typed rather than read from the machine; the commit was redone.
⚠ It also caught "at the start of this session" in a record that a later session
reads, which is a sentence that stops being true the moment it is committed.

**Pass 4, what the driven pass showed that the suite could not.** ⛔ Three, and no
suite could have found any of them. The default `wsl-toolkit` base was still carrying
the stale podman boot id `wsl --shutdown` leaves, so the first container check exited
2 before anything ran - the previous session repaired the sibling base and recorded
exactly that. `podman events --since 5m --until 0s` returns **zero lines and exits
0**, and `--until 1h` blocks until killed, because `--until` is an instant rather than
a duration. And `check.sh` answered 2 where `check.ps1` answered 1 for the same
condition, which is a fact about PowerShell's error preference rather than about
either file.

⭐ **2026-09-17, the 05:13Z session's FOUR closing reviews.** Each pass names what it
looked at that the others did not.

**Pass 1, the door sweep** - "what other door reaches an agent's startup model?" It
enumerated every route that starts an agent by name: `base agent`, the Windows launcher
`NAME.exe`, `herdr agent start`, a person typing the name in `base shell`, and
`base exec -c`. ⭐ All five resolve through `/usr/local/bin/NAME`, measured on both
`base exec`'s cleared environment and a login shell's. ⛔ **Then it grepped for the door
it had not enumerated, and found one**: `bootstrap.sh` writes
`export PATH="$HOME/.local/bin:$PATH"` into the account's profile, so after
`base bootstrap` every one of those names resolves to the VENDOR's launcher and the
wrapper is never reached. Muse then starts with neither the model nor the effort, and
`base status --probe` called that base healthy. Finding 62. ⚠ **The guard that should
have caught it was finding 49's shape a second time**: the muse probe did check the
wrapper, through `as_account`, whose PATH is curated and carries no `$HOME/.local/bin`.
All three probes now read the name back on a LOGIN shell and refuse a resolution that is
not this tool's wrapper; driven both ways, exit 1 planted and exit 0 restored.

**Pass 2, the guard mutation** - "can each new guard actually fail?" 11 rows, **11 of 11
red**, and each green unmutated first. ⛔ **Its first real find was redundant code rather
than a weak case**: a row deleting `tk_model=; tk_effort=;` from the Muse wrapper stayed
green, because `tk_after=none` alone already stops the injection. The redundancy was
deleted rather than the case strengthened. Finding 59. ⭐ **And it found a gap no row
could cover**: the shell profile's three new mechanisms were proved only by
`matrix --images all`, which nobody runs on a commit, so a regression would have reached
a release with the gate green. Four cases now drive the SHIPPED copy under `sh`, and
three rows prove them.

**Pass 3, the claim audit** - "which sentence about to be published is not backed by an
artefact?" It read the guide, the two skills, the manual's new sections and
`scripts/README.md` against the tree and the live base. ⛔ **Four sentences failed.**
`base ensure takes about 80 seconds` was carried from a 2026-09-14 measurement of a base
with TWO adapters and was not re-measured, so the number is gone and the manual's
measured table is named instead; pi's credential type is `api_key` and the guide said
`api`; a grant is taken away with `base revoke --target` and the guide said to edit the
file by hand, which came from `base revoke --help` describing itself in `base grant`'s
words, finding 60; and a generated block had lost a backslash. ⭐ **The numbers that
passed were recounted from the artefacts**: 13 transcripts, 28 `shells_seen`, 28
`deduplicated`, 13 `gained-a-home`, and `base doors --json` reporting 30 doors.

**Pass 4, what was measured but never verified** - naturally distinct from pass 3,
because it starts from a number taken on trust rather than from a sentence. ⭐ **Three
results.** `spark-max` and its three siblings are absent from the gateway's `/v1/models`
listing, which looked like last session had invented them; asking for each by name
answers **HTTP 200**, so they are aliases the gateway serves and does not list, and the
entry stands. Finding 55. Each agent's effort vocabulary had been read from its `--help`
and never exercised: driven word by word, pi refuses `ultra` and `auto`, omp refuses
`ultra` and `off`, muse refuses `auto` and takes `ultra`, and all three take `max`.
⛔ **And pi only WARNS on a level it does not know and continues at exit 0**, so an
unvalidated effort would be silently ignored rather than refused - which is why this
tool validates the word before sending it.









⭐ **2026-09-17, `WSL-88`'s and `WSL-89`'s closing reviews**, run over the two adapters
together because they were driven together on one base.

**The door sweep** went after the setting rather than the scripts: every reader of
`separate_agent_dir`, and every place a configuration field can be lost. ⛔ **It found
that the field is inside `BaseAdapter`, which the reflect walk guarding the rest cannot
see.** `TestEveryStoredBaseFieldSurvivesLoading` says so in its own comment - it walks
`BaseConfig` and stops at the adapter - and `base.adapters` itself was once decoded,
validated as empty and dropped. A case now writes the setting out, reads it back through
`LoadConfig` and asserts it survived. ⚠ It also confirmed the flag is refused on every
adapter but omp, which is the rule `installer_sha256` and `channel` already keep.

**The guard mutation** ran two new rows, 2 of 2 red. ⭐ **But the lens's real find came
before any row existed**: the collision refusal this entry was written around **could
never fire**. `account_env` read the account's variables under `env -i`, which clears the
environment on purpose, so every variable read as unset and the refusal was dead code on
every base that has ever existed. ⚠ **A row could not have caught it**: the guard was
reachable in Go, correct in the shell, and answered a question nobody could make true. It
took exporting the variable on a real base, in a login shell, to see the two disagree.
⭐ Three more defects came out of the same driving, each named in `WSL-89`'s amendment:
bun, the unconditional override, and a wrapper guard that read a path where npm's own
shim lives.

**The claim audit** read the two amendments against the runs. ⛔ **It caught a claim in a
CASE rather than a page**: `TestBunComesFromTheDistributionAndNotFromNpm` asserted the
installer does not run `npm install -g bun`, and failed - over the COMMENT that explains
why it must not. A negative assertion that reads comments fails on the sentence stating
the rule; it strips comment lines and reads what runs. ⚠ It also rejected a first draft
of `WSL-88`'s amendment that called the entry's premise "correct": correct is what it
was, and worth stating only because `WSL-89`'s premise, written the same day from the
same sweep, was wrong about exactly the thing that mattered. ⛔ **And it caught six
absolute home paths** carrying an account name in the amendments and two scripts, which
the gate's `secrets` rule then refused; they are the class `examples/common/zellij.md`
published three times once.

⚠ **What a pass with nothing to report would have needed.** None of these three was
quiet. The one that came closest was the door sweep on `pi`, which found nothing to
change: pi is a Node program, `--ignore-scripts` is what its own project documents, and
its premise held in every particular. It would have fired if pi had needed a runtime the
base lacks, which is exactly what omp turned out to need.

⭐ **2026-09-17, `WSL-68`'s reviews for approach step 1**, run over the shared tmpfs and
the private network namespace together.

**The door sweep** grepped for every builder of an `ExecRequest` that runs as the
account rather than trusting the two the task named, and for every reader of the new
setting. ⛔ **It found that `base status` could not report `base.shared_tmpfs` at all**:
`BaseAccessState` carried automount, interop, systemd, sudo and toolset and nothing
else, so a caller could read the configuration of a base and not learn whether it
closes the directory every distribution shares. `base doors` answers about the DOOR and
`base status` about the CONFIGURATION, and a base that should close it and does not is
only visible by comparing them. Added, with a case. ⚠ **And it found a gap that is
left**: `base agent`, `base herdr` and `shipped write` each build their own request as
the account and none takes `--private-net`, so an agent started through `base agent` is
not in a private namespace. That is named in the entry rather than closed, because
closing it is the same design question the operator is asked.

**The guard mutation** ran seven new rows through `repo mutate`, 7 of 7 red, each case
green unmutated first. ⚠ **Two had to be rewritten before they could go red at all**:
deleting a guard left its variable unused and the row reported `BROKEN, does not
compile`, which is neither red nor green and would have been easy to read as proved.
⭐ **And two live plants on a real base, which no row can reach:**

- the unmount taken out of the boot script: `base doors` **exit 1** naming the claim,
  `base status --probe` **exit 1**, `usable false`, naming the setting. ⚠ **The FIRST
  plant was defeated by its own shell** - `false && umount ... || umount -l ...` still
  runs the fallback, the door stayed closed, and the row would have read as a guard
  that does nothing. Printing what the script actually contained is what caught it;
- the ruleset flushed inside the namespace: the Windows host went from `closed` back to
  **open** while the internet stayed open. ⭐ So it is the RULE that refuses the host,
  not pasta and not the namespace, which is the thing the entry's premise rests on and
  the one a reading could not have settled.

**The claim audit** read every number in the two amendments, the manual and this record
against the run that produced it. ⛔ **It caught a conflation**: "four open doors, down
from six" put a figure from `wsl-toolkit-base` under a table headed by the throwaway
base, and those two differ by passwordless sudo and by the tmpfs as well as by this
setting. ⛔ **The honest reading is worse than the correction**: the throwaway base with
its tmpfs OPEN and the CORRECTED probe was never measured at all, because the probe was
corrected first, so no before-and-after for that door on that base exists. Both pages
say so now. ⚠ It also confirmed what the entry may claim: the ruling's condition, "no
rule in the shared namespace", is backed by three readings - the namespace id differs,
the shared id is unchanged before and after, and the shared ruleset is not readable to
the account at all.

⭐ **The fourth lens, "what did the driven pass show that the suite could not":** all
four defects in the shared-tmpfs work and the whole engine conflict came from running
it. The suite could not have found any of them - a `command=` wsl.conf silently ignores,
a resolver that reads empty that early, a door that cannot say `closed`, and podman
taking itself for rootful inside a user namespace are all facts about WSL and podman
rather than about this code.

⭐ **2026-09-17, `WSL-68`'s three closing reviews for steps 3 and 4.**


**The door sweep** did not read either list of `base` subcommands; it grepped for every
one named anywhere, in `cmd_base.go`, `main.go` and `helper.go`. ⛔ **That found finding
39**: the usage text and the manual registry disagree in both directions, so `base herdr`
and `base bootstrap` are in no manual and `base agent` is in no usage text. It also
enumerated the reaches into the new code rather than trusting the task list - the
dispatch, the `--json` surface, the acceptance sweep, the man page registry, the helper
route, and `shipped`, which does not carry `doors.sh` and should not. ⭐ **Two refusals
were driven, not read**: an unregistered instance exits 2 naming `base ensure`, and it
created no state directory, which is `NewBase`'s rule holding. ⚠ **The helper refusal was
NOT driven**: no helper is running on this host, so `--via-helper` exits 2 at
`no helper has been started` before the refusal in `cmd_base_doors.go` is reached. It is
read, not measured, and saying so is the point.

**The guard mutation** ran the six new rows through `repo mutate`, 6 of 6 red, each case
green unmutated first. ⭐ **And then the one the rows cannot reach**: the contract between
`doors.sh` and its reader is two files, so the defect was planted in the SHELL half - the
row separator changed from `|` to `\t`, the executable rebuilt, and the command driven
against the live base. Unmutated first: exit 0, 30 doors. Mutated: **exit 2, `the probe
says it reported 30 doors and 0 were understood here`**, which is finding 2's whole
defect class refused out loud instead of an empty table and a zero. Restored and verified
byte-identical, exit 0 again. ⛔ **`TestEveryRequiredDoorIsEmittedByTheEmbeddedProbe`
stayed GREEN over that mutation**, correctly - it asserts the emitting calls exist, not
the format - so the Go suite alone would not have caught it and the live count comparison
is what did.

**The claim audit** read every number in the amendment, the manual and this record
against the artefact that produced it, and **three were invented**: "12 cases" where
`grep -c '^func Test'` reads **13**; "a reader with four guards" where nothing counted
four; and "six readings" of the interop handler where the session took **seventeen**
across two distributions and three utility-VM lifetimes. All three are corrected, and
the interop claim now carries the table rather than a total. ⚠ It also caught
`wsl-toolkit.md` placing the new section under **"Reaching herdr, and through it the
agents"**, where `base doors` is not a herdr topic; it is a top-level section before the
safety model now. ⛔ **And it caught the record contradicting itself twice**: a
`PROGRESS.md` line still calling the `--remote` probe "a draft outside the tree" three
paragraphs above the one saying it is tracked, and `WSL-68`'s own 2026-09-15 "Still open"
list still naming items 3 and 4 as open above the amendment that closes them. Both are
finding 29's shape inside one file, both corrected in place.

⚠ **What a fourth lens would have had to be.** The driven pass is not listed separately
here because it is not separable: this whole unit was built by driving it, and the three
defects in the probe and the one in WSL all came from runs rather than from reading. The
lens with nothing to report is the suite's own - no case in `doors_test.go` failed at any
point after it was written, which means every one of them was written against a defect
already understood, and the things that were NOT understood were found by the command
running against a real base.

Each closed entry carries its three reviews. `WSL-85`'s door sweep found 23 more
error messages named by a guest's first stderr line, recorded above; its claim audit
corrected the manual's first draft, which said a disagreeing base "answers exit 1" and
named no command. `WSL-67`'s checkpoint: the claim audit found the Nix version probe
outside `nix_run`, where the documentation said every Nix command gets the settings, and
the probe now goes through it. ⭐ **2026-09-15:** `WSL-87`'s guard mutation found a
defect in its own method - a hand-planted defect in a file outside the Go module read as a
green pass, because `go test` served a cached result and only `-count=1` made the guard
fire; `repo mutate` already passes it. Its claim audit found `presets.go` publishing a
build figure for a preset that had not built since, now corrected with both dates and both
sets of conditions. `WSL-86`'s driven pass found the automount sweep race, and its door
sweep found that a verification failure is named by the engine's first line. ⛔ **CI
then failed one of its own mutation rows as THEATRE**, because the case proving it can only
be staged where no `getcap` exists and `ubuntu-latest` carries one: the row is now its own
case, which skips there and goes red in `golang:1.25`. `WSL-67` still owes its closing
reviews.

⭐ **2026-09-15, `WSL-71`.** Its door sweep found that a `base.mounts` grant is a DrvFS
mount exactly like an automounted drive, which is why the profile's guard is a path test
and not a filesystem-type test: the type test would have moved every shell out of the one
directory the caller was granted. It also found the `PATH` line that never reached a bash
login shell, fixed in the same change. ⛔ **Its guard mutation found a defect in its own
method for the second session running.** The first planting script used `awk`'s `sub()`,
whose first argument is an ERE, against anchors full of `*`, `$`, `{`, `?` and `|`; every
substitution silently failed, and all five rows read identically to the unmutated one -
which looks exactly like five guards that do nothing. Printing the unmutated row FIRST is
what made it legible, and `write-file.mjs replace --expect 1` cannot fail that way. ⛔ Its
claim audit rejected the entry's own first passing condition: "writes nothing to stderr"
is unmeetable on photon, whose `/etc/profile.d` writes 66 bytes to every login shell with
or without the file, so the assertion is now the DELTA between a run without the profile
and one with it. It also put the conditions back on a byte count that had been quoted as
though it were a constant.

⭐ **2026-09-15, `WSL-68`'s driven pass**, which is a fourth lens and started from the
attacker rather than from the code. It found the shared `/mnt/wsl` the entry's own door
list did not contain, and it found two of its own readings to be wrong before they were
written down - both because a check read a PIPELINE's status instead of the process's,
which is the absolute this repository states first and the one a scratch probe keeps
breaking. Its door sweep found finding 23, that this tree now holds two disagreeing
definitions of "a Windows drive under /mnt". `WSL-68` is a checkpoint and owes its three
closing reviews.

⭐ **2026-09-16, `WSL-90`'s checkpoint reviews**, owed by the session that was
checkpointed on 2026-09-15 and run by the one that resumed it.

**The door sweep** enumerated every release lookup in the tracked tree rather than the
two the entry named, with `git ls-files | xargs grep -l releases`: `LatestRelease` in
`release.go`, the nightly's in `herdr_nightly.go`, `Resolve-LatestTag` and `Get-Release`
in `consumer.ps1`, `remote.go`, `bootstrap.sh`, `release.yml` and `herdr-nightly.yml`.
⭐ Two of those are not exposed and the entry never said why: `bootstrap.sh` and
`remote.go` both read `/releases/latest`, which the API defines as excluding
prereleases, so no nightly can reach them. The nightly's own lookup is the mirror image
of `LatestRelease` - same hundred-a-page, same ten-page bound, and
`^herdr-nightly-[0-9]{8}-[0-9a-f]{12}$`, which is exactly the tag
`herdr-nightly.yml` builds - so the symmetric hazard, this tool's releases hiding the
nightlies, is closed too. ⛔ **It found one the entry's Consumers section missed:
`consumer.ps1` downloads EVERY asset a release carries.** Its `gh` path is `gh release
download` with no `--pattern`, and its fallback walks `SHA256SUMS` and fetches each
name plus a bundle. `release.yml` stages herdr's four builds into that same
`SHA256SUMS`, so from `wsl-toolkit-v3.0.0` this repository's own reference runner will
fetch four herdr binaries it never uses, where `consumers.md` tells a consumer to
download only "the executable matching the host architecture and `SHA256SUMS`". The
entry called the herdr files "additive", which is true of the release and not of the
fetch. Filed as finding 31.

**The guard mutation** took the guards in `herdr-nightly.yml`, which had never been
driven at all, and planted the defect each exists to catch, unmutated row printed
first: the development head's shape refused an empty string, 39 characters, uppercase,
a shell payload and an API error string; the prune refused this tool's own release,
an upstream tag, and a release standing behind a nightly; the staging refused a missing
target and a `SHA256SUMS` one line short. **14 rows, 14 as wanted, 0 red.** ⚠ **It
proves the logic and not the deployed step**: the harness transcribes each guard's
control flow into a function returning 1 where the workflow exits 1, so it is a reading
of the workflow rather than the workflow. The dispatched nightly is what drives the
steps themselves, and only their passing half.

**The claim audit** read the five corrected pages against `gh run list` and `gh release
list` rather than against the checkpoint's description of them, and the corrections
hold: `herdr-nightly` appears in no run listing and no `herdr-nightly-*` tag exists.
⛔ **The enumeration "five live pages" was right by luck.** A grep for the claim found
**six** files; the sixth, `CHANGELOG.md:28`, is a dated `**Deployed:**` line that the
changelog's own rule 4 requires and its "do not delete an entry" rule protects, so it
is history and correctly untouched - but nothing in the checkpoint showed it had been
looked at. ⛔ **The README's correction carried no date** where the other four carry
`read on 2026-09-15`, which is a claim quoted without its conditions; it now names the
date and says `herdr-build.yml` publishes nothing by design. ⛔ **And four of the five
corrections are false by the end of this session**, because it publishes the first
nightly: they are committed as the previous session's record, dated, and rewritten in
the nightly's own commit rather than left to rot.

⭐ **2026-10-10, `TOOL-27`'s three reviews**, run as three agents over the script and
its suite before the close, each with its own lens and each against throwaway
configurations only.

**The door sweep** walked every way into each guard and found 9 gaps. `remove
-PurgeData` checked no protected folder, and moved the tool's own data folder, backups
and all, into `.cc-trash`. `Remove-Contained` accepted its own root, because
`root\...` normalises to the root. A console that could not be read counted as fine.
Two of the three doors that write a shortcut skipped the temporary-folder check. ⛔
**One `-Force` gave two permissions**: the advice printed for an attached instance said
`-Restart -Force`, and that `-Force` also lifted the refusal to launch elevated. A
configuration could empty the environment scrub, positional alias lists were not split,
`-Verbose` corrupted `-Json`, and the lock was keyed on the path as typed.

**The guard-strength review** found 14 problems in the suite: 9 cases that stayed
green with their guard planted, or claimed more than they checked, and 5 guards no case
reached. ⛔ **One mutation row wrote into the real `%LOCALAPPDATA%`**, and two folders it
had left there on 2026-10-08 were removed.

**The correctness review** found 16 defects and reproduced 15. ⛔ **`install
-AddToProfile` wrote a block that does not parse**, which stops the whole PowerShell
profile loading. `restore` failed with one backup. A write merged two keys that
differed only in case. Shortcuts were keyed by profile name alone, so `remove` deleted
another configuration's. A trailing dot got `.credentials.json` past the seed refusal
list, a UTF-16 file was refused, and `$` let a trailing line feed into a name. Seven
smaller ones and two suspected ones complete it.

⭐ **All 39 are fixed in the same change**, 37 of them with a case, and the suite's 53
mutation rows prove the guards among them, each naming the failure it must cause.
The two without a case are the lock, now keyed on the file a write lands on, which
only a symlinked configuration reaches, and `#Requires -Version 7.5`. ⚠ **The suite's first full run
then found one more**: under `-WhatIf`, the Appx module's first import printed 45
"What if" lines. Turning the preference off in reach did not stop them, and
`Set-Variable` honours `-WhatIf` itself. The package query now runs in a runspace of its
own.

### Open questions for the operator

⭐ The operator asked on 2026-09-15 to be asked only for what actually needs them: a
ruling this repository's own rules require, a download, a credential, or Windows
software.

1. ⭐ **ANSWERED on 2026-09-17.** `muse login` was done in the operator's own base,
   Muse drove a real turn through herdr, and findings 47 to 51 and 64 to 66 are what
   that sign-in made measurable. ⛔ **Do not ask for it again.**
2. **The six `--remote` signals in a real Windows Terminal window.** A pseudo console
   measured every input signal; only a real window carries a real focus event, so the
   probe reports signal 7 as `operator` rather than pretending. ⚠ **The client to pass
   is the one `base attach` prints**, which changes with each nightly; asked again with
   exact commands on 2026-09-17T10:05Z. It is `WSL-76`'s only remaining item and
   `WSL-90`'s second.

3. ⭐ **New on 2026-09-17, and it is a ruling rather than work.** `WSL-68`'s amendment
   of that date measured that a base cannot both put the account's processes in their
   own network namespace and run containers as that account: `pasta --config-net` puts
   them in a user namespace where podman takes itself for rootful and cannot write the
   paths it then chooses, measured three ways. The 2026-09-14 ruling made the private
   network a property of a sealed base. What is delivered is
   `base exec --private-net`, a flag, which leaves the engine working everywhere else.
   **Whether a base should instead be able to declare the namespace for ALL of the
   account's processes, and give up running containers as that account, is the
   operator's to decide.** Nothing waits on the answer; the flag is shipped either way.

4. ⭐ **New on 2026-09-17T10:05Z: a from-nothing transcript of the muse-code guide, in
   its own order.** `WSL-78`'s prove asks for one and every command in the guide has
   been run, ⛔ **but never as one ordered pass from an empty host**, because step 5 is
   three sign-ins and each is the operator's credential. ⚠ **The alternative was offered
   in the same message**: say so and the entry closes with the condition recorded as
   met-except-for-the-ordered-pass, naming which commands were run separately and when.
   Either answer closes it; silence is what leaves it open.
5. ⭐ **New on 2026-09-17T10:05Z, and it is a ruling: does `muse serve`'s stdio protocol
   get a route through this tool?** `WSL-78` item 3, open and undecided since
   2026-09-15. ⚠ **The recommendation sent was no** - herdr already reaches every agent,
   and a stdio bridge is a second protocol surface with one caller and no consumer in
   the register. A yes means an entry, authored before anything is built.

6. ⭐ **NOTHING NEW FROM THE 14:42Z SESSION, and that is the answer rather than
   an omission.** It was told to finish every open task and defer nothing, and it
   needed no ruling, no download, no credential and no Windows software to do it.
   ⚠ **One thing is worth knowing rather than deciding**: a `podman pull` on the
   host engine stalled dead for 28 minutes and the same pull then took 221
   seconds, with no cause found. Finding 84. If it happens again with a session
   watching, the readings to take are in that finding.

7. ⭐ **New on 2026-10-21: the package's copy of the state directory**, `WSL-118`. Keep
   it, remove it, or set `WSL_TOOLKIT_HOME` outside `%LOCALAPPDATA%` for every caller.
   The tool names the copy and does not move its state on its own. Nothing waits on
   the answer.
8. ⭐ **New on 2026-10-21: two binfmt watchers in `wsl-toolkit-base`.** The operator's
   own `qemu-binfmt-restore.service` and the tool's `wsl-toolkit-binfmt.service` both
   check every 30 seconds. Retiring the first is the operator's.
9. ⭐ **New on 2026-10-21: neither base's disk is sparse.** `base reclaim` names `wsl
   --shutdown` as the operator's step, because it stops every distribution on the
   machine. Run it when nothing else is running, then `base reclaim` on each base.

Answered on 2026-09-15 and recorded as rulings 13 to 15: whether herdr builds are
published here, the targets, how the adapter takes a nightly, and where the
development server ran for `--machine`.

### Host state

⭐ **WHAT THE SESSION OF 2026-10-21 CHANGED ON THIS MACHINE, and how to undo each.**

- ⭐ **`%USERPROFILE%\bin\wsl-toolkit.exe` is 7.0.0**, put there by `selfupdate` from
  the published release. `.wsl-toolkit-previous-6.0.0.exe` beside it is the build it
  replaced; the next `selfupdate` removes it.
- ⭐ **`wsl-toolkit-base` runs `wsl-toolkit-binfmt.service`** and records its 8 QEMU
  handlers at `/var/lib/wsl-toolkit/binfmt-handlers`. The undo is `systemctl disable
  --now wsl-toolkit-binfmt.service` as root in the base. The jobs base records its 8
  handlers too, and runs no watcher.
- ⚠ **The Podman machine was started and stopped** to drive `WSL-105`. It is stopped.
- ⭐ **Two scratch instances were built and removed**: `wsl-toolkit-s110`, built with
  `wslc` for `WSL-110`, and `wsl-toolkit-accp7`, the acceptance suite's. Their state
  under `.tmp` is removed.
- ⭐ **This session's 20 job directories were removed by id**, 12 from the state
  directory and 8 from the package's copy. Earlier sessions' directories are kept.
- ⛔ **`%LOCALAPPDATA%\Packages\Claude_pzs8sxrjxfjjc\LocalCache\Local\wsl-toolkit` is
  a second state directory**, `WSL-118`. The desktop app's Bash tool writes there. It
  holds 503 job directories from earlier sessions, a `config.json`, a `base.json` and
  a ledger. Open question 7 asks what to do with it.
- ⚠ **`wslc` holds the Arch preset and `alpine:latest`**, which `WSL-110`'s drive
  pulled. `wslc image prune` removes what no container uses.

⭐ **WHAT THE SESSION OF 2026-10-08 TO 2026-10-10 CHANGED ON THIS MACHINE, and how to
undo each.**

- ⭐ **`%USERPROFILE%\bin\cc_profile.ps1` and `cc_profile.cmd`**, written by the tool's
  own `install`, with `cc_profile.ps1.previous` beside them, the build it replaced.
  `%USERPROFILE%\bin` is on the user `PATH`. The undo is to delete the three files.
- ⭐ **`~/.cc_profiles.json` and `~/.cc_profiles.d`** hold the operator's one profile,
  `example-profile`, whose folders are under `~/claude-profiles/example-profile`. ⚠ **Its email is a
  placeholder**, set before the operator named one; `cc_profile set example-profile -Email
  ADDRESS` corrects it. The undo is `cc_profile remove example-profile`, which keeps the data.
- ⚠ **That profile's running instance was started from a Windows Terminal tab** on
  2026-10-10, and not by `cc_profile`: the tool's launch log has no entry for it. So it
  is attached to that tab and ends with it. `cc_profile av -Restart -Force` replaces
  it with a detached one.
- ⚠ **Two folders `%LOCALAPPDATA%\cc-profile-test-*`**, left by the 2026-10-08 mutation
  runs of the AppData case, were removed on 2026-10-10. The case now points
  `LOCALAPPDATA` at a folder of its own, so no run writes there again.
- ⭐ **Every throwaway profile the suite started has ended**: the suite stops each one
  and fails when one is left. The scratch directories under `.tmp` are removed.

⭐ **WHAT THE 14:42Z SESSION CHANGED ON THIS MACHINE, and how to undo each.**

- ⛔ **A FILE NAMED `NUL` IN THE REPOSITORY ROOT WAS REMOVED.** 198 bytes, dated
  2026-09-17T12:32Z, so it predates this session. It held two SSH host-key lines
  for two ephemeral localhost ports and is a `known_hosts` fragment written to a
  path expecting the null device. ⚠ **It blocked `run --workspace .`**, which is
  this repository's own pre-push container check, and git cannot see a Windows
  reserved name so nothing here could report it. Finding 86. ⭐ **The undo is
  that there is nothing to undo**: the two ports are long gone. A copy is under
  this session's scratch directory.
- ⚠ **`gc --apply` removed about 250 host job directories** under
  `%LOCALAPPDATA%\wsl-toolkit\jobs`, left by earlier sessions, plus seven
  containers and seven guest directories this session made. Finding 87. ⛔ **No
  undo, and none is wanted**: it is job state this tool owns and `gc` is the
  command for it.
- ⚠ **`ghcr.io/pkgforge-dev/archlinux:latest` was pulled into the HOST engine**,
  by hand, after the stalled pull of finding 84. It is a cache entry. Remove it
  with `podman rmi ghcr.io/pkgforge-dev/archlinux:latest` if the space is wanted.
- ⭐ **Two throwaway distributions were created and PURGED**,
  `eph-alpine-latest-ypaz` and `eph-alpine-latest-a4wm`, for `WSL-59`'s
  acceptance. `distro purge --apply` removed both. Five registered distributions
  at the start and five at the end.
- ⭐ **`wsl-toolkit-consumer` was built and REMOVED** by `consumer.ps1`'s own
  teardown, twice attempted and once completed. No consumer state directory is
  left under the temp folder.
- ⚠ **The `wsl-toolkit` base gained four packages on 2026-09-17**, `dash`, `zsh`,
  `ksh` and `busybox`, in an earlier session. Additive, and untouched by this one.

⚠ **What the 10:01Z session changed, and what still stands:**

- ⛔ **THE 10:01Z SESSION CHANGED THE OPERATOR'S PODMAN DEFAULT CONNECTION, and it has to
  be changed back the day the rootless socket works again.** It is
  `podman-machine-default-root` now, not `podman-machine-default`, because the
  rootless one is dead: `user@1000.service` fails to spawn its executor on systemd
  259 under WSL2, so `/run/user/1000/podman/podman.sock` is never created. Finding
  76 has the whole chain.
  - ⚠ **What it costs**: containers on the HOST engine now run as root inside the
    machine rather than rootless. ⭐ Jobs are unaffected - they run in a rootless
    podman INSIDE the owned distribution, which is a different engine entirely.
  - ⭐ **The undo, whenever the upstream fault is fixed**:
    `podman system connection default podman-machine-default`
- ⭐ **`%USERPROFILE%\bin` carries `wsl-toolkit.exe` 3.1.0 and `text-tool.exe`** as
  of 2026-09-17, both installed from the published release and both verified: the
  first by `selfupdate`'s own digest check, the second by `SHA256SUMS` and its
  cosign bundle.

- Registered distributions: `podman-machine-default`, `eph-pgb`, `wsl-toolkit`,
  `wsl-toolkit-podbox`, and ⭐ **`wsl-toolkit-base`, the operator's one base for every
  agent**, built on 2026-09-15 and kept. `eph-pgb` keeps its disk under
  `%LOCALAPPDATA%\wsl-ephemeral` and is not this tool's. ⚠ **Read at
  2026-09-17T10:02Z: `podman-machine-default` is RUNNING** and the other four Stopped;
  the entry for 2026-09-17 above says it was started to export a rootfs and stopped
  again, and it is running now.
- ⛔ **The `wsl-toolkit` base needed `base ensure --repair` on 2026-09-17**, because
  `wsl --shutdown` had invalidated its podman boot id and nothing had repaired it. It
  is the base every `run` and `matrix` uses, and the first container check of that
  session exited 2 on it. Finding 67.
- ⭐ **A second herdr nightly is published**, `herdr-nightly-20260917-e7e3dfa60e35`,
  at 2026-09-17T10:12:44Z, 6 of 6 jobs green. ⚠ **The base still runs the 0916 one**,
  `herdr-nightly-20260916-18061191fdc0`; the next `base ensure` moves it, and the
  client under the instance's state directory moves with it.
- ⚠ **herdr's newest STABLE release is `v0.9.1`**, published 2026-09-16T18:40:01Z. The
  `herdr` on the operator's Windows `PATH` is still 0.9.0 through scoop.
- ⚠ **`.tmp\f3\nested` is a throwaway git repository** created on 2026-09-17 to drive
  findings 3 and 34 from outside this tree. It holds one file and is safe to remove by
  literal path.
- ⭐ **`instances\base\config.json`** is `examples/muse-code/wsl-toolkit-base.json` plus
  one test grant, `.tmp\wsl78\proj` read-write at `/workspaces/proj`, a throwaway git
  project of three files.
- ⭐ **This machine's half of the herdr adapter is written**, as ruling 5 allows: the
  marked `Host wsl-toolkit-base` block at the top of `%USERPROFILE%\.ssh\config`, which
  now reads SHA-256 `72693CCF…E626AF`, one line in the dedicated `known_hosts`, and
  `%USERPROFILE%\bin\muse.exe`.
- ⚠ **`herdr machine add` saved a profile** `base`, id `e70f5d617fc95616…`,
  in `%LOCALAPPDATA%\herdr\client\endpoints.json`, a directory it created, and created
  the workspace `w2` in the base's herdr server.
- ⚠ **Rust 1.96.1 is installed through rustup for herdr's build, and rustup updated
  itself from 1.29.0 to 1.29.1** while doing it, which is its default and was not asked
  for. `.tmp\herdr` holds herdr's source at `052779c4159ed851` and its Windows build
  tree; `.tmp\herdr-master-052779c4` and `.tmp\herdr-linux-052779c4` hold the two built
  binaries.
- ⭐ **`wsl-toolkit-base` runs the published nightly's server**, since 2026-09-16.
  `instances\base\config.json` now carries `{"name": "herdr", "channel": "nightly"}`, and
  `base ensure` installed `herdr-nightly-20260916-18061191fdc0`, SHA-256
  `213580fc…f92f14a1`, which is that release's own `SHA256SUMS` line for
  `herdr-linux-x86_64`. It replaced the development server ruling 15 swapped in by hand,
  `978fde51…9827d75`. The configuration as it was before is kept at
  `.tmp\base-config-before-nightly.json`. ⚠ The base's own `--version` still answers
  `herdr 0.9.0`, finding 28, so the digest above is its only identity.
- ⭐ **The nightly's Windows client is under the instance's state directory**,
  `instances\base\herdr\herdr-nightly-20260916-18061191fdc0\herdr.exe`, written by
  `base ensure` and printed by `base attach`. ⚠ **It, not `.tmp\herdr-master-052779c4`,
  is the client that matches the server the base now runs**, and it is what the
  operator's `--remote` test should use.
- ⚠ **A verified copy of the nightly is under `.tmp\nightly-verify`**, 12 files and about
  68 MiB, kept as the evidence behind this session's verification and safe to remove by
  literal path.
- ⚠ **Running herdr's Windows clients in a pseudo console created
  `%APPDATA%\herdr`**, which did not exist: a 19-byte `config.toml` reading
  `onboarding = false`, written by the development client, and `herdr-client.log`. Kept
  so the operator's own `--remote` test is not met by the onboarding overlay that
  swallowed the probe's keys.
- ⚠ **`%LOCALAPPDATA%\herdr\remote` holds three `ssh-PID-0` directories and three
  `.sock` files**, left by the three pseudo-console runs that were killed, at 11:19,
  11:20 and 11:21Z; the two runs that detached with exit 0 left none.
- ⚠ **The shared `/mnt/wsl` was written to and cleaned up**, once per `base doors` run:
  each run writes `/mnt/wsl/.doors-<12 hex>` and removes it, and the row reports whether
  its own file went away. Every run this session reported `own file removed`, and the
  directory holds `resolv.conf` alone.
- ⚠ **`wsl --shutdown` was run twice on 2026-09-17** and the base was repaired with
  `base ensure --repair` afterwards. `eph-pgb` was Stopped throughout and was not
  touched; no distribution was added or removed.
- ⚠ **A scratch serial-console driver for the NetBSD and OpenBSD guests is at
  `.tmp\bsd67-driver`**, untracked: it boots through an overlay, answers the boot loader and
  the OpenBSD installer over SeaBIOS's serial console, and runs commands from a spool with
  files served over QEMU's own TFTP. It has never booted a guest; read it before using it.
- `instances` under `%LOCALAPPDATA%\wsl-toolkit` holds `acc`, `muse`, `nobase`,
  `podbox` and `podbox-migrate`, as at the start. `instances\muse` holds nothing.
- No BSD image is downloaded. The shared FreeBSD image is the published one,
  6,476,638,208 bytes, SHA-256 `12807CE7…921663BF`, not booted this session.
- herdr 0.9.0 is installed on Windows by the operator, through scoop, and is the `herdr`
  on `PATH`; the `wsl-toolkit` on `PATH` is `%USERPROFILE%\bin\wsl-toolkit.exe`.
- The dedicated SSH key the ruling allows is at
  `%USERPROFILE%\.ssh\wsl-toolkit\id_ed25519`, with the one-line `known_hosts` above
  beside it, and stays for `wsl-toolkit-base`.

---

# The index's ordering argument, as it stood

### ⭐ The argument behind the order these were worked in

Written down so a later session can re-derive it rather than re-argue it.
⚠ **This is a record of an ordering, not a live work order.** Every entry is
closed, and [`PROGRESS.md`](../../TODO/PROGRESS.md) is where the next one will be.

#### The 2026-08-29 batch, ordered by what unlocked what

⭐ **`TOOL-04` first, and it is not the most important entry.** It arms the two
checks that MEASURE the defects `DOC-02` and `DOC-03` are about. Working those
two first would have meant fixing what could be seen by reading, declaring it
done, and leaving whatever a reading missed. The instrument comes before the
count.

**`TOOL-05` next because it is small and it was making a whole workflow lie.**
An unread issue was reported as a failed check, so the weekly pass had been red
since the first issue was filed. It is unrelated to everything else in the
batch, which is exactly why it goes early rather than being carried.

**Then `DOC-02`, `DOC-04`, `DOC-03`, in that order.** `DOC-02` is mechanical and
touches every file, so it goes before anything that would have to be written
twice. `DOC-04` removes nine files, and seven of `DOC-03`'s seventeen findings
were in them, so removing first makes the remaining ten the real list rather
than a list of things about to be deleted.

**`TOOL-06`, `TOOL-07` and `TOOL-08` are where they are because each was found
by doing the one before it.** `TOOL-06` came out of wiring `TOOL-04`'s checks
into both halves of the gate; `TOOL-07` restored a twin comparison that had been
removed with the files it compared; `TOOL-08` came out of validating a change to
the workflow `TOOL-04` had just edited. ⚠ None of the three was in the plan, and
each is a P1 or a P2 the plan would not have found.

**`WSL-13`, `WSL-14` and `WSL-15` last**, because they change a file other
repositories fetch. Everything before them is internal, so a mistake there
costs this tree a commit; a mistake here costs a caller nobody can reach.
⭐ `WSL-15` is last of the three: it wraps the script the other two change, and
wrapping a moving target is how a wrapper drifts.

#### The 2026-08-27 batch, kept because the reasoning still holds

**`WSL-01` outranked everything regardless of size.** It was the only entry
where the software reported success over a failure. Every other entry costs
someone time; that one cost them a wrong belief, and the documented CI example
was the affected path.

**`TOOL-01` came next despite being infrastructure**, because it protects the
record every other entry is tracked in, and the failure it prevents is the one
`work-todo.md` says was actually paid for.

**`BSD-01` was P1 and sat behind the `WSL-*` work**, not because it was blocked
but because the half of it that was going to be built here belonged elsewhere.
⚠ **`BSD-02` was P3 and small**, written so nobody re-derives the same negative
answer in six months.

---

# The session tables, as they stood

## SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](../../TODO/PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

### 2026-10-21T02:36:37Z to 2026-10-21T08:15:05Z, issues 35 and 37 and pull request 36, and it ends on `wsl-toolkit-v7.0.0`

| row | measured |
| --- | --- |
| Elapsed | **338 minutes** of wall clock, the session's start to the clock |
| Commits | 6 on `main`, this one included, all pushed. `d81910f` is pull request 36, squashed |
| Released | ⭐ **`wsl-toolkit-v7.0.0`**, 22 assets, 8 of 8 release jobs green. Its digest and cosign bundle verified here, and `selfupdate` put it on this host |
| Work | ⭐ **16 entries filed and closed**: `WSL-105` to `WSL-119` and `TOOL-28`. Issues 35 and 37 closed with their comments, pull request 36 merged. 0 deferred, 0 failed |
| Changes | 123 files changed, 8846 insertions(+), 472 deletions(-), `d52040b` to this commit |
| Size | 131,500 tracked lines to 139,874, **+8,374** |
| Checks | gate **24 of 24** at the start and at the end; `check-go` and CI's Linux jobs in containers before every push; the acceptance suite **102 of 102** with a build of `4361680` and **102 of 102** with the installed 7.0.0 |
| Guards | **512 mutation rows to 600**. Each row added went red here, and this session's 89 rows ran in `golang:1.25` with none THEATRE. CI ran the whole table green on `4361680` and `d81910f` |
| Reviews | **3 passes**, run as agents over the whole change set: correctness found 7, safety 4, and the contract review 6 claims of the manual, a `ready` defect and the breaks table. All fixed, each with a case where a case could hold it |
| Health | 158 of 158 entries done. Tree clean, nothing unpushed |

⛔ **What the session got wrong.** Its rows were proved on Windows alone, and CI's
Linux run of `54547dd` found two that stayed green there, because their cases asserted
on Windows only. The reviews then found 11 defects in entries already closed, so their
closings carry dated amendments. The acceptance suite first ran on `s110`, whose own
configuration outranks the files three cases write. A later run failed its last guard
because `s110` was removed while it ran.

⚠ **What is not measured.** A `stop` sent to a job waiting for its `--exclusive`
name is proved by the wait loop's case, not by a real waiting job. A helper upload that
carries executable bits is proved by cases, not by a running helper. The verifier's
allowance for a gone grant's stale mount ran as its extracted block, not on a base
whose directory was deleted. `base reclaim` making a disk sparse needs `wsl --shutdown`,
the operator's step, so only its refusal was driven.

---

### 2026-10-08T13:15:39Z to 2026-10-10T08:31:56Z, `cc_profile`, and it ends on `TOOL-27`

| row | measured |
| --- | --- |
| Elapsed | **2,596 minutes** of wall clock, the doctor's stamp to the clock, across two days. The operator used the tool between them |
| Commits | 1 on `main`, this one, pushed |
| Released | nothing published. ⭐ `cc_profile` is in `~/bin` and resolves by name in PowerShell and in `cmd.exe` |
| Work | ⭐ **1 entry filed and closed**, `TOOL-27`, on the operator's instruction, ruling 29. 0 deferred, 0 failed |
| Changes | 10 files changed, 5471 insertions(+), 31 deletions(-), `8a7e03e` to this commit |
| Size | 126,060 tracked lines to 131,500, **+5,440** |
| Checks | gate **24 of 24** at the start and at the end; PSScriptAnalyzer 0 findings on both new scripts; the suite **67 of 67 cases with `-Live`** on this host |
| Guards | the suite's own table: **53 mutation rows, 53 proved**, 0 THEATRE, 0 misfired. ⚠ They are this tool's rows, run by its suite; `repo mutate` and its table are untouched |
| Cost | the full suite with `-Live -Mutate` in **12 minutes 41 seconds**, with Claude windows opening on the operator's desktop for that time |
| Reviews | **3 passes**, run as agents: the door sweep found 9 gaps, the guard-strength review 14 problems in the suite, the correctness review 16 defects. All 39 fixed, 37 with a case. The suite's first runs then found 5 more, 1 in the script and 4 in the suite |
| Health | 142 of 142 entries done. Tree clean, nothing unpushed |

⛔ **What the session got wrong.** Its first answer, on 2026-10-08, gave the operator a
bare command that starts the app from a terminal, and an app started that way
attaches to it. On 2026-10-10, `cc_profile av` found that instance running, brought
it to the front and reported ok without reading its console; its log streamed into
the operator's tab, and closing the tab ended it. The session's claim that a launch
survives the terminal had covered a tree kill and a job, never a closed tab. The
tool's first build also fell back to `Process.Start` when it could not detach. And
the live cases first opened windows on the operator's desktop without a warning;
they were stopped, and run again once the operator accepted them.

⚠ **What is not measured** is listed in `TOOL-27`'s closing: a job that refuses
breakaway, a real Windows Terminal window, and an elevated instance.

---

### 2026-09-27T04:41:27Z to 2026-09-27T16:41:19Z, issue 34, and it ends on `wsl-toolkit-v6.0.0`

| row | measured |
| --- | --- |
| Elapsed | **719 minutes**, the doctor's own stamp to the clock |
| Commits | 7 on `main`, `d8b47d7` to this one, all pushed, plus two tags |
| Released | ⭐ **`wsl-toolkit-v5.0.0` and `wsl-toolkit-v6.0.0`**, 22 assets each, 7 of 7 release jobs green each, the consumer smoke included. This host runs 6.0.0 through `selfupdate` |
| Work | ⭐ **13 entries closed**: `WSL-94` to `WSL-101` from issue 34, `WSL-102` to `WSL-104` found on the way, `DOC-08` and `TOOL-26`. 0 deferred, 0 failed. Issue 34 closed; 0 issues and 0 pull requests open |
| Changes | 105 files changed, 11091 insertions(+), 1676 deletions(-), `6ec3fbc` to this commit |
| Size | 116,645 tracked lines to 126,060, **+9,415** |
| Checks | gate **24 of 24** at the start and at the end; Go on Windows and in `golang:1.25`; ShellCheck 0.9.0 over 51 scripts; acceptance **102 of 102** with the installed 6.0.0. CI green on both tagged commits. ⚠ CI was cancelled on `a20b4d2` and `c96873b` at the guard job's limit, which is `TOOL-26`, and red on `5a667cc` on one THEATRE row |
| Guards | **419 mutation rows to 512.** CI on `f9560bb`: 509 proved, 0 THEATRE, 0 BROKEN, 3 that skip on Linux |
| Cost | the guard job: one runner cancelled at 30 minutes, then three runners of 10 to 12 minutes each. ⚠ Runner minutes and bandwidth were not measured. 260.3 MiB of scratch removed |
| Reviews | **6 passes.** Before 5.0.0: the door sweep found 5 gaps, the guard mutation 6 weak rows, the claim audit 2 claims that no drive backed. In the close-out: the door sweep found `WSL-104`; the guard mutation found a TERM that the KILL hid, and a row that `go vet` refused; the claim audit found a commit message's cause false, a page's claim about `base revoke` false, a false CI claim in the draft comment for issue 34, 7 doubled rules and a ruling number used twice |
| Health | 141 of 141 entries done. Tree clean, nothing unpushed. This host runs 6.0.0 |

⛔ **Two things the session got wrong and then caught.** `3290937`'s message
says that the dash on Ubuntu reads `kill -TERM --`, and a measurement in three
images says that no dash does: the KILL after the grace hid the TERM that
failed. And the close-out found a defect in the release it had just published,
so 6.0.0 followed 5.0.0 on the same day.

⚠ **Decided without the operator.** `WSL-104` refuses flags that parsed, so it
is a break and needs a major version. The session made that decision
unattended, under `WSL-100`'s ruling for the same class, and the entry says so.

⚠ **What is not measured.** A Windows job object that refuses the detached
owner's breakaway: the answer warns, and no harness here builds one.

---

### 2026-09-17T14:42:39Z to 2026-09-18, and it ends on a published release

| row | measured |
| --- | --- |
| Elapsed | **234 minutes**, the doctor own stamp to the clock |
| Commits | 5 on `main`, all pushed, plus the tag |
| Released | ⭐ **`wsl-toolkit-v4.0.0`, 22 assets**, all three release jobs green including the consumer smoke |
| Work | **3 entries closed**, **13 findings FIXED** that had a named fix and no entry, and finding 14 closed as a check that cannot exist with the measurement |
| Changes |  58 files changed, 5155 insertions(+), 1179 deletions(-) |
| Checks | gate **24 of 24**; Windows Go over 4 modules; `check-go.sh` in `golang:1.25`; ShellCheck over 51 scripts. CI green on every pushed commit |
| Guards | **419 mutation rows.** Full table: **390 ok, 0 THEATRE, 0 BROKEN**, 29 platform skips |
| Cost | ⭐ **the guard job in CI: 26.4, 26.6, 27.2 min before; 19.7, 24.0, 24.4 after.** ⚠ Three runs each way, so roughly **26.7 to 22.7 on the mean**, and two of the three after sit close to the old range. The firm claim is the per-row one, **6.40 to 2.01 s**, measured on the same 20 rows. 122 MiB reclaimed by a sweep that did not exist |
| Reviews | **17 passes**: 4 on the first half, 4 on the second, 3 more lenses, and 3 each over the documents, the record and the skills |
| Health | 128 of 128 entries done. Tree clean, nothing unpushed |

⛔ **Two things the session got wrong and then caught.** It ended the first half
by handing over a list of findings instead of fixing them, and the operator
refused it. And it wrote five timestamps it had not read, two of them in the
future, which its own claim audit found before printing.

⭐ **The timeout that was asked for.** Every host-engine call goes through one
door with a total ceiling and a STALL deadline beside it, because a ceiling set
for the worst legitimate transfer cannot catch a hang. Driven against a real
child: a stall fires in **3.2 s** against a 2 s limit, and a process that keeps
talking through three stall windows is never touched.

⛔ **The release took two attempts and the first destroyed itself.**
`gh release create` uploads inside the call that creates, and a retried upload
collided with itself and deleted the release. The publish is idempotent and
resumable now and reads back what is actually there.

⛔ **What is still not measured.** The sibling-repair note is proved by its
cases and was never driven against a real stale boot id: podman keeps that state
in its own database and forcing it was not worth corrupting it.
