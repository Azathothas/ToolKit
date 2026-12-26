# A copy between two endpoints

| Ends | What ships today | What copy adds |
| --- | --- | --- |
| PC and lease | Stock scp with the pinned config from `compute ssh-config`. The portal and rendezvous routes both carry SSH. | Independent SSH forwards to one short-lived lease helper, with verified restart. |
| Two leases | Members of a compute group use SSH over podnet relay. Stock scp with `-3` goes through the PC. | A copy without enrolling the leases in a group. |
| Lease and outside Linux | The PC can start a command at each end over SSH. The existing rendezvous Worker pairs outward WebSockets. | A copy-scoped Worker pair, with one connection per stripe. File bytes travel directly between the endpoints through the Worker. |

`compute copy SRC DST` accepts a local path, `LEASE:path` or `ssh://host/path`. SSH starts the helpers and carries setup, progress and the final commit decision. Remote pairs use the configured rendezvous mint and revoke API. A TLS certificate pinned through the control connection and a one-copy secret authenticate the data streams. The outside process receives its program over stdin. It installs nothing.

The receiver pulls pieces by offset, checks SHA-256 and stages them beside the destination. A repeated command compares staged ranges with the current source. A source identity check brackets the reads and precedes publication. Rename publishes a whole verified file. An interrupted copy retains its partial data. Progress reports verified bytes and rate on stderr. Only a confirmed publication succeeds. The fleet's 252 Mbit/s was a single eight-stream run of its own relay. Product throughput needs a separate measurement.
