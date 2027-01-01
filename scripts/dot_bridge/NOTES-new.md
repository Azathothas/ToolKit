# dot-bridge 0.2.5

`dot_bridge` lets programs on your computer use a Dot, a personal assistant in ChatGPT. You need a ChatGPT account that has a Dot.

**Update this if you use leased machines.** Guests get a new kernel and a newer network program. The old kernel could return old memory in place of a mapped file. After the update, restart each running guest when its work allows it: `dot_bridge compute guest restart NAME`. This ends the guest's programs. A login works again after about four minutes.

- Updates finish while your apps are open, or say what still holds them.
- Kept machines are renewed more reliably. A machine that a late renewal starts again within about a minute after its end is ended again.
- You can end a replaced machine after you have already worked on the new one.
- A new guest can take a route where the platform's proxy cannot read its TLS traffic.

## Faster

- Opening a shell in a guest's outer container (`compute ssh --ssh-target container`) took 5 to 13 seconds in a live test, not 21 to 26.

## New

### TLS and routes

- On a guest's default route the platform's proxy can read TLS traffic, including access tokens. Now the bridge shows it.
- `compute top` has a TLS column, `compute status --json` shows the issuer, and `doctor` counts such machines of this profile.
- `compute up NAME --via warp` sends a new guest through WARP. While the guest stays on WARP, TLS stays whole. One large download on 31 December ran at 7 to 11 MB/s over it, and at 35 to 63 MB/s without it.
- If WARP fails, it falls back to the readable route unless you add `--no-fallback`.
- The settings `guest_via` and `guest_fallback` in `config.toml` do the same for new guests.

### Before you switch your PC off

- `compute extend --all --to-most` renews the running kept machines of the profiles it finds. Check each returned end.
- `compute keep`, `status`, `top` and `doctor` say when kept machines end if the PC goes off now.
- `compute keep NAME --renew-below 5h` and the setting `keep_lead` choose how early a machine is renewed. The default is 3 hours.

### Seeing what is wrong

- `doctor` names programs that hold an update, older gateways with their restart command, and folders under a profile's `.dot_bridge` that others can read. While the profile is signed out, add `--json` to see the last two.
- `compute ssh-config --json` describes the file it wrote.

## Repaired

### Installing and updating

- An update, its preview and a rollback work while an app holds a launcher.
- With a release tag, the installers and `dot_bridge update --to TAG` go on through Git when GitHub's API cannot be reached or limits requests.
- A download must match the requested commit, and redirects elsewhere are refused.
- A first installation of 0.2.2 or 0.2.3 is replaced, so its console window does not come back.

### Renewal and ending of leased machines

- On Windows, the lease timer no longer restarts without end while an app holds a launcher, so new machines are renewed.
- A lease timer that stopped looking at a machine is replaced at a later command or scheduled check. One hung machine no longer stops the others.
- A wrong clock or a full disk of your PC no longer keeps a renewal from being sent.
- If a late renewal starts a machine again within about a minute after its end, the bridge ends it. It does not see a later restart.
- The container login stays open while its guest is down.

### Replacing and copying

- `compute replace NAME --end-old` compares the old machine with the handover, not your new work.
- A directory copy updates matching files in place and checks free space first.

### Gateway, workers and profiles

- After a limit or a restart, a pooled conversation goes on when the service can show how its last turn ended.
- A worker without a container is refused at once at a known account limit.
- The end of a share, job or worker checks each process before it ends it.
- Setup uses its own copy of the Codex CLI when the one on your PATH reports no version.

Smaller faults of the command line, profiles, Windows and the relay are repaired too. The issues are #199 to #201, #203 to #208, #210, and parts of #202 and #209.

## What changes on update

- Preview with `dot_bridge update --dry-run`, then run `dot_bridge update`.
- On Windows, the 0.2.2 updater needs Git. Without Git, download `install.ps1` from this page and check its SHA-256.
- Then run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.5 -Yes`.
- Before rolling back, run `dot_bridge update --to dot-bridge-v0.2.4 --dry-run --json` and read `guest_kits`. 0.2.4 cannot check, repair or restart a guest that 0.2.5 started. `update --to` names them and asks.
- Verify the installer's SHA-256 against a trusted copy before you run it.
- On Windows, the update changes the scheduled gateway check from 0.2.2 so that it opens no window.
- The installer inside a ZIP has other line ends, so its SHA-256 differs.

### If you have a running guest

The old guest kernel could return old memory in place of a mapped file without an error. Large builds could be wrong.

- After the update, run `dot_bridge compute guest restart NAME`. It ends the guest's programs and starts the new kernel and network program.
- A reboot from inside the guest keeps the old kernel and network program. `compute top`, `doctor` and the end of `update` name such guests.
- If you doubt a large build from such a guest, build it again.
- A program with more than about 61,500 private memory areas now gets the error `ENOMEM`, as on any Linux.
- A start on an older compute configuration image fetches about 113 MB more, once. `configuration verify` names the command that updates the image.

### What behaves differently

- A start or restart by command starts nothing when it cannot fetch the guest's current kernel or network program. It says so, and a running guest keeps running.
- `compute down` and `compute unsaved` count your files in `~/.config` and `~/.local`. You may be asked for `--yes`.
- `compute ssh-config --route tailnet` is refused and leaves your file alone. Before, it wrote a file without the route.
- Without a Tailscale key, `compute up` starts without a tailnet. Options that need a tailnet refuse before anything is bought.
- `compute check` ends with 1 for a guest that asked for WARP and is not on it.
- If `config.toml` cannot be read, `compute up` refuses a new guest whose route would come from it. Before, it took the default route.
- A job without its keeper that redirected both outputs and cleared its environment is refused.
- `compute replace` refuses files whose encryption or attribute flags a copy cannot keep.
- `serve --port` takes 0 to 65535. Other values are refused.
- When GitHub's API cannot be asked, a short commit number, or a name both branch and tag, is refused.
- An update that still waits for a launcher ends with exit code 13. JSON says `finished: true` only when the new version answers and no launcher replacement waits. A script that runs `update` should treat 13 as not finished.
- While a launcher waits to be replaced, running gateways keep their versions.
- `profiles`, `machine list` and `fleet list` print a table in a terminal. In a pipe they print JSON as before.
- `status --json` writes its refusal to standard output, like other JSON reports.
- Gateway and relay error pages are JSON now.
- `compute list` warns about an ended machine that runs again, and `compute down` ends it.
- `configuration list` says `publishing` while an image is being made, and `compute up` says to wait.
- `gateway share resume` succeeds and says `"changed": false` when nothing was paused.
- A download of the SSH client that stalls stops after ten minutes.
- New folders and files under a profile's `.dot_bridge` are readable by your account only; on Windows SYSTEM and administrators too. The profile folder itself follows your umask on Linux and macOS. With umask 022, other accounts that can reach it see its file names. They can also read databases that Codex keeps there, until you run `chmod 700` on it. Existing folders keep their permissions.
- A kept lease is renewed with 3 hours left. The 0.2.4 timer did so too, but other renewals waited until 1.5 hours were left.
- After a failed `compute guest restart`, the lease timer starts the guest again.
- A directory copy keeps a matching file and changes only owner, time and mode. After an interruption, run it again.
- A manual installation needs Python 3.12 or newer. The installers use 3.13.
- Removed: a connection helper that every release had switched off (`compute_spare`). The setting `open_ahead` still does nothing.

## Known limits

- On Windows, `compute ssh` with an open input that stays silent can wait for ever. Give it an empty input.
- This version has no `compute clone` command. Copy files to a second machine yourself.
- `compute replace` moves no programs, memory, sessions, containers, packages or home folder.
- This version renews nothing while the computer that runs it is off. Each grant so far lasted 6 hours.
- A `sudo` process of a share whose keeper was killed is not ended. The share says `ownership unverified`.
- `dot_bridge update` without `--to` still stops at GitHub's hourly request limit. It names the time of the reset and the command that goes on. This is a gap of this version, not of GitHub.
