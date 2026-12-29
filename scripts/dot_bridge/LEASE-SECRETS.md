# Private credentials for lease jobs (proposed)

A human operator needs to deliver a credential from a local file to a job on a verified lease. Its bytes must not pass through a model turn. Today `env write --from` accepts bytes but gives the operator no private destination or cleanup guarantee. This proposal adds the following CLI commands.

```sh
dot_bridge env secret write --lease LEASE NAME --from FILE
dot_bridge env secret list --lease LEASE --json
dot_bridge env secret remove --lease LEASE NAME
```

**Access.** Resolve the lease in its owning profile and require a running, privately owned guest with verified identity and write access. Use the existing lease operation lock for writes, removal and shutdown. The CLI opens FILE in binary mode on Windows and Linux. Accept one bounded regular file and a single ASCII name matching `[A-Za-z_][A-Za-z0-9_]{0,63}`. Supply neither an inline-value option nor an MCP tool. A path-taking MCP tool would allow a model to select a local credential.

**Transfer and storage.** Choose a verified guest tmpfs outside shared workspaces and snapshots. If unavailable, refuse the write and explain that the lease needs a private memory-backed directory. Create a fresh per-lease directory with mode 0700.

Follow the private-directory transfer used for the guest join credential in `src/dot_bridge/tailnet_worker.py`. Send bytes only in the file RPC body. Use an exclusive temporary file, verify type and ownership, set mode 0600 and atomically replace the name within the same directory.

Reject symlinks and use directory-relative operations. Keep the previous value until replacement succeeds. List names only. Remove by name idempotently.

**Disclosure.** The guest job opens the file directly. Processes running under the same guest user, including a model agent with shell access, can read it. The guest administrator and the service carrying the file RPC remain trusted. A job can disclose a value through its own output.

Keep values, encodings, local source paths and RPC bodies out of command arguments, traces, exception text, receipts, audit records and lease records. Record operation, name and outcome only. Verify transfer integrity in memory and discard the digest.

**Cleanup.** Persist a cleanup intent before sending any bytes. Stop, release, expiry reconciliation and garbage collection must inspect this intent and exclude concurrent writers. They remove the entire private directory, including interrupted uploads, before they release a reachable guest. Overwrite regular files opened without following links, then unlink them.

Report confirmed removal, confirmed guest destruction or unverified cleanup separately. If unreachable, continue normal lease teardown, retain the cleanup intent and reconcile on the next status or GC. Secure erasure after a service-side expiry cannot be verified from the client.

**Decisions and acceptance.** Ship file delivery first. Defer process-environment injection until the job transport can pass a secret reference without recording its expanded value. Before enabling the commands, test with a harmless binary marker across CLI and transport failures, and in audit and diagnostic logs. Test tries after an interruption, races with stop, and release through both lease implementations. Verify tmpfs availability, permissions and expiry on a disposable live lease. On Windows, repeat with a spaced source path and arbitrary bytes.
