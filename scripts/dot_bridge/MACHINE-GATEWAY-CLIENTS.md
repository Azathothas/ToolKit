# Selecting a gateway client for a machine

**Proposed interface.** Register a machine with `dot_bridge machine add NAME --gateway-client CLIENT`. CLIENT is the stem of a token file supplied to the running gateway. The existing `--client PROGRAM` selects the remote executable. Show the selected gateway client in machine status, JSON and registration diagnostics. Local profile operators administer registrations.

**Selection on the PC.** For a loopback worker gateway, publish a private map of client names to raw-token file paths and expected digests. Reuse the single-file record for a single principal. Keep multi-client records out of the single-token discovery path used by older releases. Require exactly one unbound principal per file, unique names and distinct digests. Reject missing, ambiguous, unreadable, hashed-only or stale selections before contacting the machine. Name the selected client and direct the operator to check the registration.

**Relay.** Bind the registration to the client when the operator adds it. Resolve that binding after authenticating the machine on each connection. Use the same selection for gateway health, catalog, worker startup and relay traffic.

Verify the current file against the serving digest and the listener challenge. Recheck the generation before sending the request. A missing gateway or changed binding must never route a request through a managed gateway or another client. The machine receives only its existing machine credential. Forward the selected bearer on the verified local socket. The normal gateway admission path then charges the correct client share.

**Worker ownership.** Keep the existing HTTP principal custody check for reads, waits, sends and stops. Authorize the selected registration at spawn and discovery as well. Derive ownership from the authenticated principal and machine registration, including for jobs learned from a lead. Isolate SSH groups by client before enabling leads.

Workers run with the rights of the remote OS user. Directory names and filtered listings cannot isolate clients that share this user or an existing SSH grant between clients. Reject a registration change while workers, readers or old tunnels remain. Give replacement registrations fresh machine credentials. Keep scoped records outside legacy supervisors' discovery paths so older clients can continue using their own registrations.

**Acceptance.** Register two clients with different shares on one listener. Start work through both relays. Confirm each worker consumes its own share, and a client cannot list, adopt, read, send to or stop the other client's workers.

Rotate one token, restart under load, and reconnect both machines. Test unknown names, duplicate stems, removal during a connection, old supervisors and copied profiles. Inspect remote files, arguments and responses for disclosure of either gateway bearer. Repeat the tunnel and ownership tests with a Windows operator PC.

## Token custody

- Keep the gateway bearer on the operator PC. The machine gets only the credential of its own registration.
- Bind every connection, worker and lead to that registration.
- Send a gateway bearer only on the local connection whose listener and generation were verified. Refuse a missing or changed binding in health checks, catalog, spawn and relay.
- Check owner and access rights of the binding map and of the token file. Verify the digest of the exact bytes that are forwarded, and do not open the file again after that.
- Rotation, a replaced registration and a copied profile must end old connections at every supervisor before a new binding serves.
- Clients whose workers run code need separate users on the machine and separate SSH grants. Test worker ownership in both directions, and the rotation, before the command is enabled.

Open: the exact steps of a revocation, and what happens to connections that run at that moment.
