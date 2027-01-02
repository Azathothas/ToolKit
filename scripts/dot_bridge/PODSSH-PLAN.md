# Move the logins of leased machines to podssh

State of 1 January 2027. The bridge pins podssh `v1.1.0-beta.5` and checks its digest before use. `ssh_backend = "podssh"` under `[dot_bridge.compute]` switches it on for single commands. The default is `openssh`, and it stays the way back.

MEASURED means a run that somebody made, READ means looked up in the code, OPEN means not tried.

## What works today

| Use | State | Since |
|---|---|---|
| `compute ssh LEASE -- COMMAND` | MEASURED on Windows: 1.10 s for a further command, 4.30 s with OpenSSH. 0.79 s of it is the start of Python. | 0.2.2, opt-in |
| Many machines in one process | MEASURED: 33 machines, one process of 36 MB. Their dial programs need far more. | the scripts of the build work |
| Standing tunnels | MEASURED: back 1.3 to 1.6 s after a killed way, eight times. | the scripts of the build work |
| Hours without a byte | MEASURED: the first command after 1, 3 and 6 hours took 385, 346 and 325 ms. | one night |

## What goes from the bridge, step by step

Each step is useful alone, has its own release and keeps the way back. "Needs" names what podssh has to publish first.

| Step | Needs | What goes | What stays |
|---|---|---|---|
| 1. The supervisor of machines holds all tunnels in one podssh home | nothing, beta.5 has it | one `ssh -R` and one dial process for each machine, the reading of stderr texts in `machine_link.py` | the records, `machine list`, the choice of the way |
| 2. The wrapper around podssh gets thin | `remove --drain`, `start --lock-file`, `exec --no-start`, the promise of `sent: false`, pid and start of the guard, a hash of the settings | most of `podssh_pool.py` with its watcher, the reading of `registry.json` and `guard.json` | the pinned download, one home for each profile |
| 3. Terminals and saved SSH configurations | `exec -t` in a home on Windows, `KnownHostsCommand`, `mux connect` that starts the mux, a proxy that delivers its last bytes | about 750 lines of `compute_session.py`, `ssh_keeper.py`, `ssh_guard.py`, `ssh_family.py`, `msys_paths.py` | the proof that a lease is ours before each login |
| 4. The platform's way without stock ssh | a jump after an `exec:` way, login `none` for the carrier, variables for the dial program, two targets over one carrier | the OpenSSH below `compute_platform.py`, `cmd.exe` and its console for each machine | the order of the ways and their pauses |
| 5. The portal's way without Python | `pod-dial`: a WebSocket with headers from a command, a proxy with its own CA, no redirect | `compute_socket.py`, `compute_transport.py`, `compute_dial.py`, `compute_portal.py` | the token of the lease, given for each connection |
| 6. Jobs | `podssh job` with separate streams, offsets, an end of all children | `compute_job.py` and `job_remote.py` for the greater part | the names of jobs, the guard at `compute down` |
| 7. Copies between two machines | `podssh cp` over several relay pairs with resume and a digest for each piece | `copy_files.py`, `copy_peer.py`, `relay_copy.py` | the list of files that are never copied |
| 8. Groups and shares | `podssh serve` from a roster with an end and a revoke for each key | the door of `group_door.py` and `share_door.py` | members, folders for receivers |

Step 1 is in work. Steps 2 to 4 wait for beta.6.

## Before podssh becomes the default

1. Nothing is slower: first login, further command, 40 at once, 64 MB both ways. 15 alternating pairs on Windows and Linux.
2. **A reboot of the PC.** MEASURED on 1 January: after a reboot none of 32 machines connected in 11 minutes. Four dials waited 235 s each for a banner, and all others waited behind them. The likely cause is a silent key agent in `SSH_AUTH_SOCK` (MEASURED by podssh: with such an agent a stock ssh waits for ever). The bridge sets `IdentityAgent none` in its own logins (READ). A dial without an answer has to give its place back after some seconds.
3. **A line that stands still.** MEASURED: a way frozen for 30 s costs a pause only. From 60 s on the running command ends with 255. It is told truthfully and never sent twice. A PC that sleeps is OPEN.
4. Two long commands ended at short stalls of the PC's line, after 74 and 137 minutes. So long work belongs into `compute job`, and the guide says so.
5. No console window on Windows, in any state.
6. `compute down` leaves no login behind: zero processes and listeners of the lease, also after a crash of the PC program.

## Rules at each login

The bridge decides, podssh carries. Before each command, forward or new connection the bridge proves that the lease is ours and that its host key is the pinned one. A retry needs a typed code from before the command was sent. After that the answer is: the command may have run, check its result. No token, key or address stands in an argument or a log.
