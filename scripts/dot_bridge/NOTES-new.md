# dot-bridge 0.2.6

`dot_bridge` lets programs on your computer use a Dot, a personal assistant in ChatGPT. You need a ChatGPT account that has a Dot.

This is a small release of repairs for 0.2.5. Coming from 0.2.4 or earlier? Read the notes of [0.2.5](https://github.com/Azathothas/ToolKit/releases/tag/dot-bridge-v0.2.5) too, above all if you have a running guest.

- A first `compute up` finishes while a client still has the server of 0.2.4 open.
- `install-mcp` works again with Claude Code 2.1.352 on a computer where it never ran.
- `dot_bridge update` no longer stops at GitHub's hourly request limit.

## Repaired

### Leased machines

- After an update from 0.2.4, clients that stay open keep the old server. It could break a first `compute up` with "Compute admission changed." Now the start goes on.
- A start whose checks passed is finished by the lease timer if its command ended too early.
- `compute up --resume` could end with "Compute lease changed" although the machine was ready: the lease timer had stored a network measurement meanwhile.
- The message of a start that no longer stands names `dot_bridge compute up --resume NAME`.
- If a lease timer of 0.2.4 still holds the profile, `compute up --resume` names its process and the two commands that help.
- After a later update, an open app of this version leaves the guests of the newer one alone. `compute status` then says who looks after the machine.
- An ended machine of a newer version no longer keeps its name and configuration.

### Connecting clients

- `install-mcp` said "Claude entry verification failed" although the entry was right. Claude Code had only written settings of its own beside it.
- The check now compares our entry only, and that no other server was lost. A wrong or switched-off entry is still refused.
- On Windows, a linked settings file is accepted with the built-in Administrator account too. Before, it said the file was not yours.

### Installing and updating

- Without a tag, `dot_bridge update` reads the public release page when GitHub's API refuses. A short commit number works then too.
- The command that an update suggests for a retry keeps every option that you gave. A message names an option that it leaves out.
- After a tag in a wrong form, the suggestion names the full tag. Before, it could lead to the newest release instead.
- `install.sh` checks that it can write its folders before it removes or downloads anything.
- An interrupted update no longer leaves a build folder of about 60 MiB for good. The next update or preview removes it. Folders from earlier versions stay.

### Profiles

- A new profile home on Linux and macOS is readable by your account only, not just its `.dot_bridge` folder.
- While a profile is signed out, plain `doctor` also names open folders and older gateways. Before, only `--json` did.

## What changes on update

- Preview with `dot_bridge update --dry-run`, then run `dot_bridge update`.
- After the update, reconnect dot_bridge in clients that stayed open (`/mcp` in Claude Code). Their servers run the old version until then. They can make a command for a leased machine wait for some seconds.
- A running guest of 0.2.5 needs no restart for this version.
- On Windows, the 0.2.2 updater needs Git. Without Git, download `install.ps1` from this page and check its SHA-256.
- Then run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.6 -Yes`.
- On Windows, the update changes the scheduled gateway check from 0.2.2 so that it opens no window.
- To go back, run `dot_bridge update --to dot-bridge-v0.2.5`. Before going back to 0.2.4, add `--dry-run --json` and read `guest_kits`.
- Verify the installer's SHA-256 against a trusted copy before you run it.
- The installer inside a ZIP has other line ends, so its SHA-256 differs.

### What behaves differently

- Existing profile homes keep their permissions. `doctor` prints the `chmod` command for one that others can read.
- `install.sh` ends at once if it cannot write its folders, also in a preview. Before, it could download everything or remove the old version first.
- If the release page no longer marks a withdrawn version, a plain `dot_bridge update` stops at the limit as before.

## Known limits

- On Windows, `compute ssh` with an open input that stays silent can wait for ever. Give it an empty input.
- This version has no `compute clone` command. Copy files to a second machine yourself.
- `compute replace` moves no programs, memory, sessions, containers, packages or home folder.
- This version renews nothing while the computer that runs it is off. Each grant so far lasted 6 hours.
- A `sudo` process of a share whose keeper was killed is not ended. The share says `ownership unverified`.
- On a guest's default route the platform's proxy looks up public names. A name that points to a private address is not blocked there by the bridge. `--via warp --no-fallback` does not use that proxy.
- With `--scope local`, run `dot_bridge install-mcp` and the uninstall from the root folder of the Git repository. From a subfolder or a worktree the install reports a failure although the entry is there, and the uninstall leaves it.
