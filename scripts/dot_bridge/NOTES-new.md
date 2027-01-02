# dot-bridge 0.2.7

`dot_bridge` lets programs on your computer use a Dot, a personal assistant in ChatGPT. You need a ChatGPT account that has a Dot.

- Before you switch your PC off, one command renews your machines and names the work that exists only there.
- A machine file sets up a leased machine the same way each time.
- A gateway can go on with Codex credits when Dot credits end. You have to allow it.

## New

### Leased machines

- `dot_bridge compute away` renews your machines and checks their work before you switch the PC off. `dot_bridge compute back` tells what happened meanwhile.
- `dot_bridge compute health` lists faults with the command that helps. A program of yours can be called when a fault changes, with `on_fault` in `config.toml`.
- `dot_bridge compute history`, `dot_bridge compute find WORD` and `dot_bridge compute note NAME TEXT` keep what a machine was for, also after its end.
- A machine file describes size, files, packages and setup. Use `dot_bridge compute up --spec FILE`, `dot_bridge compute apply NAME --spec FILE` and `dot_bridge compute spec check FILE`.
- `dot_bridge compute up --usable` returns as soon as a login works. The remaining checks go on.
- After `dot_bridge compute guest restart LEASE` a login works as soon as the same guest and one login are proven. The timer makes the other checks behind it, and one that fails closes the lease again.
- `compute guest restart`, `stop`, `kill` and `up` and `compute down` go before the timer's own check, and say what they wait for.
- `dot_bridge compute replace NAME --setup FILE` runs a script on the new machine before it takes the name.
- `dot_bridge compute reservations` shows configurations that are held, and can release one whose owner is gone.

### Who pays

- A gateway can try two kinds of credits in an order that you name, with `--credits` and `--credits-for`. Codex credits need `--allow-codex-credits`.
- A pool can go on with Codex credits when its Dot credits end, with `--codex-fallback-model`. `--codex-daily-limit` sets a number of messages.
- One gateway takes one of the two ways. A start with both is refused and says what to leave out.
- A message whose answer was lost stays with the credits that took it, so the other credits do not pay it as well. Send the same request again for the original answer.
- This holds for seven days if the message has a conversation ID. Else it holds for an hour and the time that a turn may take.

### For scripts and agents

- With `--json`, each refused command line is one JSON object on standard output, with its `code` and the next command.
- Refused and partial answers of the `compute` commands have a stable `code`, also for each machine of a list.
- `dot_bridge serve --json` prints one line with `url` and `port` when it listens.
- The MCP server marks tools that do not work on it, and shows the folder for uploads.

## Repaired

### Leased machines

- A setup script that arrives late no longer runs after a newer one. It is refused with `setup_superseded`, which names the script in force.
- A setup script that already ran on a machine says so, with its exit code. Before, it looked like a new run.
- `compute list` shows all machines although one record is damaged.
- A worker in a folder where others work is still warned when its start was sent twice.
- A copy over the relay keeps within the buffer of the relay. A pairing that gets no answer is asked for again.
- Measured below the command, the relay cut 2 of 40 copies with 0.2.5 and none of 40 with this version. 30 copies with the command of 0.2.5 itself came through, so we have not seen a cut with the command.
- On Windows, a program without a console that uses `--route rendezvous` gets its answer also when the way changes.
- A save looks at more Git settings before it copies them, and counts the values that it leaves out.

### Gateway and pools

- With more than eight places at an account, that many messages run at once. Before, eight was the end.
- A message that waits for the other credits asks again at least every five minutes.
- An idle place goes at once to the message that needs it. Before, it stayed taken for up to three minutes.
- After a crash nobody pays with credits that nobody chose.

## What changes on update

- Preview with `dot_bridge update --dry-run`, then run `dot_bridge update`.
- After the update, reconnect dot_bridge in clients that stayed open. Their servers run the old version until then.
- A guest of 0.2.5 or 0.2.6 goes on. It takes the files of this version at its next start.
- While a lease timer of 0.2.6 or older runs, `compute up --resume` can name it and the command that stops it.
- On Windows, the update changes the scheduled gateway check from 0.2.2 so that it opens no window.
- On Windows, the 0.2.2 updater needs Git. Without Git, download `install.ps1` from this page and check its SHA-256.
- Then run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.7 -Yes`.
- To go back, run `dot_bridge update --to dot-bridge-v0.2.6`. Add `--dry-run --json` first and read `guest_kits`.
- Verify the installer's SHA-256 against a trusted copy before you run it.
- The installer inside a ZIP has other line ends, so its SHA-256 differs.

### What behaves differently

- Who was refused with `setup_superseded` and gives the same command again makes that script the newest, and it runs.
- A script that already ran to its end on this machine is not run again, as before.
- `compute guest restart` and `kill` end a copy of the outputs that has begun, and say so. The last verified copy stays, and the timer copies again after the restart. The other commands wait for the copy.
- `compute ssh-config --json` without `--output` prints an object with the settings in `config`. To write a settings file, use `--output FILE`.
- A missing argument of an MCP tool is a tool result with `isError` and the code `validation_error`. It was the protocol error `-32602`.
- An MCP message whose `id` is no string or integer is refused with `-32600`.
- A call of a file tool that is switched off has the code `file_tools_disabled`. It was `validation_error`.
- `--json` behind `--` belongs to your own command and no longer turns a refusal into JSON.
- Less than 5 million tokens before a refusal no longer count as a full Dot window in the estimates.

## Known limits

- `compute up --no-autostart` turns the restart of the lease timer off for the whole profile. `compute autostart enable` turns it on again.
- If the PC is silent for about a minute, a login to a leased machine ends with exit code 255. A notebook that sleeps is silent too.
- A program that prints to such a login ends then. One that prints nothing runs on, and nobody watches it. Look on the machine before you start it again, and use tmux or `compute job` for long work.
- If another program holds a file of one profile, `dot_bridge update` stops with "Documentation update failed". Nothing has changed then. Run the command that it names again.
- The automatic copy of outputs is slow, about 40 KB a second. `compute copy` is not.
- A login during the first seconds of `compute guest restart` can say that a command stopped the guest. Wait for the restart to end and try again.
- `compute status` and `compute keep` refuse machines that version 0.1 made. `dot_bridge env status --worker ID` works on them.
- An order of credits with `--credits`, and a second message in a conversation that went on with Codex credits, had no trial with real credits.
- With `--credits`, a message that failed just before it was sent can stay with the first credits. Its repeat is refused although the others are free, for up to seven days in a conversation. Send it as a new message.
- The gateway knows a repeat by its `Idempotency-Key`, its turn ID or a request ID of its own. Codex sends a turn ID.
- Without one of them, two programs that send the same message at the same moment can start two turns, and both are paid. So can a client that breaks off an answer and sends it again.
- The service can take a message, lose its reply and not list its turn. After about 20 seconds the gateway sends the message again. It can then run twice, and both turns are paid.
- With `--credits`, the same words sent again directly after an answer can be refused once. The next try works.
- Without a setting, an account serves eight messages at once on Dot credits. The next one is refused with HTTP 503 after about two seconds.
- `dot_bridge gateway share set --account NAME --max 12` raises that number. A message beyond it then waits for a place.
- Beyond about 40 messages at once, a gateway refuses with 503 `Server busy`. This room grows with the places that you open.
- When a gateway is stopped, or its time to drain is over, an open answer can break off without a closing event. This needs a very busy computer.
- An answer from a room ends at a stop without that event. So do a running stream of an MCP tool and a Codex answer that is only passed through.
- Codex sends the same request again by itself. Another client has to send it again, with the `Idempotency-Key` of the first try.
- Without that key, or a turn ID as Codex sends it, a room can do the same work a second time.
- On Windows, `compute ssh` with an open input that stays silent can wait for ever. Give it an empty input.
- This version has no `compute clone` command. Copy files to a second machine yourself.
- `compute replace` moves no programs, memory, sessions, containers, packages or home folder.
- This version renews nothing while the computer that runs it is off. Each grant so far lasted 6 hours.
- A `sudo` process of a share whose keeper was killed is not ended. The share says `ownership unverified`.
- With `--scope local`, run `dot_bridge install-mcp` and the uninstall from the root folder of the Git repository.
- On a guest's default route the platform's proxy can read TLS traffic. With `--via warp` it cannot, and large downloads were three to four times slower.
