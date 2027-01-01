# dot-bridge 0.2.5

`dot_bridge` lets programs on your computer use a Dot, a personal assistant in ChatGPT. You need a ChatGPT account that has a Dot.

Apps connect faster, especially when they reconnect.
You can pause new gateway conversations on one account while its running answers finish.
Before a lease ends, you can see how much unsaved work the last scan found.

## Faster

These are the middle values from nine alternating pairs of Linux runs.

| Operation | 0.2.2 | 0.2.4 |
| --- | ---: | ---: |
| First app connection | 258 ms | 172 ms |
| Repeat app connection | 251 ms | 48 ms |
| Memory while a repeat connection waits | 49.8 MiB | 19.3 MiB |
| Gateway answers per second with eight requests at once | 43 | 244 |
| Save work | 161 ms | 89 ms |
| Copy 10,000 files | 12.7 s | 6.1 s |
| List 20 machines | 11.6 ms | 8.5 ms |

## New

- Replace a slow or unreliable machine. First preview the move and its cost with `dot_bridge compute replace NAME --dry-run`. With `--yes` it buys four machines. Five machines then run side by side for about half an hour, and you pay for them. It keeps the best one, copies `/workspace`, compares every file and moves the name.
- After `compute replace`, the previous machine stays as `NAME-old` until you end it. If that name is taken, it gets a number. The same command goes on after an interruption.
- A fleet checks hosts before starting guests and running setup on the selected machines.
- Run `dot_bridge compute up NAME --setup FILE --setup-timeout 10m` to limit setup to ten minutes. Without a timeout, setup has no deadline.
- In MCP, `compute_up` accepts `setup` and `setup_timeout` for a script under the server's file root.
- Lease expiry warnings show unsaved bytes and files, when they were counted and whether the scan finished. Later writes can be missing. Save with `dot_bridge compute save NAME`.
- Write SSH entries for running leases with `dot_bridge compute ssh-config --all-profiles --output FILE`. Run it again after leases change.
- Directory copies keep internal links, empty directories and sparse files where supported. A copy tells you how many entries it skipped and names up to three. Use `--json` for the full lists, including symbolic links Windows lacked permission to create.
- Preview a pause with `dot_bridge gateway share pause --account PROFILE --dry-run`. Run `dot_bridge gateway share pause --account PROFILE` to pause both credit types.
- Choose one with `--credits dot` or `--credits codex`. Pausing the last available account in a saved pool requires `--allow-last`.
- Reopen both credit types with `dot_bridge gateway share resume --account PROFILE`. Direct MCP connections and separately signed-in apps use their own settings.
- For a named Codex model in a pool, repeat `--dot-model-member MODEL=PROFILE` for each member that should use Dot credits.
- While requests wait, `dot_bridge status --json` shows their count and the earliest known retry time.
- Find a recorded refusal with `dot_bridge recovery status --json`. Preview removal with `dot_bridge recovery clear REF` and clear it with `dot_bridge recovery clear REF --apply`.
- The gateway remembers earlier work it can confirm is running. To interrupt it, use the stop preview in the warning and check the profile before adding `--yes`.

## Repaired

- The download check samples a pinned Python package, even when a saved lease or `--download-url` names the former default.
- With podnet v0.4.0-beta.32, a new group login can try a second route if the relay gives no answer. Group transfers can switch routes while copying.
- The bridge now uses podssh v1.1.0-beta.5. A failed SSH connection leaves no SSH process behind.
- When a group drops a member, its sessions close once peers receive the change. Detached jobs keep running.
- The bridge skips the unsaved-work scan when the service confirms a machine is gone.
- The bridge backs off after repeated failures to reach a registered machine. If several leases lose contact, their reports can give the same retry time. Run `dot_bridge machine check HOST` to retry a registered machine's connection now.
- In MCP, `compute_down` refuses `skip_copy` when work is unsaved or unknown, even with `yes`.
- After interrupted setup, the retry command keeps your selected profile. When scp uses the bridge's SSH proxy, it points you to `dot_bridge compute copy --help`.
- With `quota --all-profiles`, a profile that cannot be read can show local figures and a `codex_error` field. For one profile, `quota --json` fails with a `code`, such as `auth_error`.
- An MCP server using standard input and output reports why it closed on standard error. On Windows, the update changes the scheduled gateway check from 0.2.2 to run without a console window. Disabled or edited tasks stay as configured.

## What changes on update

- Preview with `dot_bridge update --dry-run`, then run `dot_bridge update`.
- On Windows, the 0.2.2 updater needs Git. To upgrade without Git, download `install.ps1` from the link on this page and check its SHA-256. Then run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.5 -Yes`. The copy inside a ZIP has CRLF line ends, so its hash differs.
- The 0.2.4 Windows installer and updater use a verified release ZIP without Git. The installer adds the command directory to your user PATH. Open a new terminal to use it. Uninstall removes the PATH entry it added.
- New Windows installations use a shorter path. The installer can reuse a verified wheel when it already has one.
- Windows can update while Claude or Codex is open. Restart clients to load the new version. If a launcher is still in use, close the listed programs and rerun the update.
- The guest router grew from 57 MB to 64 MB. Check your guest configuration with `dot_bridge configuration verify --compute-configuration "dot-bridge compute" --json` and follow its update instructions.
- An interrupted optional Codex download exits with code 15 and sets the JSON `status` to `codex_download_failed`. When the connection returns, run `dot_bridge post-install`.
- Before rolling back, run `dot_bridge update --to dot-bridge-v0.2.2 --dry-run --json` and inspect `guest_kits`. Scripts need `--yes` to accept a guest downgrade warning.
- Verify the installer's SHA-256 against an independently trusted copy before running it.
<!-- Release editor: insert the installer checksums and installation links here. -->

## Known limits

- This version has no `compute clone` command. To get a second machine with the same work, start one and copy the files by hand.
- `compute replace` takes no running programs, no memory and no open sessions along. Containers, installed packages and the home folder stay on the previous machine, which goes on until you end it.
