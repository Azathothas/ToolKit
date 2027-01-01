# Relay protocol for dot_bridge 0.2.4

Paths start at `scripts/dot_bridge/`. Bare Python filenames refer to `src/dot_bridge/`.
`Worker` citations refer to `rendezvous/worker/src/index.js`. `Frozen` means its sibling `index-0.10.0.js`.
Angle brackets in examples stand for values supplied privately at runtime.

## Protocol 3 in ten lines

1. The container and PC open separate WebSockets with their role tokens and `X-DBR-Proto: 3`.
2. An unmatched fresh container waits for `go`. An unmatched fresh PC waits for `paired` and receives close 1013 after the pairing deadline.
3. Both get the session ID, window and park duration before pairing. When the readiness check is enabled, a capable container also gets a pairing generation before `go`.
4. The container dials its target after `go`. A ready-capable container sends `ready` after connecting.
5. Each endpoint acknowledges delivered bytes. After an established leg breaks, the relay parks the session and tells its survivor to `hold`.
6. On `hold`, the survivor pauses its sender. The disconnected endpoint resumes with its session ID and delivered offset. A container also echoes its pairing generation when supplied.
7. If both disconnect, the first returning endpoint receives `hold` on its open socket. Either role can arrive first.
8. The second arrival triggers `resume:<peer offset>` on both sockets. Each sends `x.rx:<offset>` before replay.
9. With one survivor, the returning leg gets `resumed` and waits for the survivor's `x.rx`. Park expiry closes an attached leg with 4002.
10. During active silence, both clients ping after four seconds and cut after six without progress. A clean close follows the stream completion rules.

See `Worker:730`, `Worker:1333`, `Worker:1522`, `rendezvous/rdvlib.py:894`, `rendezvous/rdvlib.py:1205` and `cloud_worker/relay/session.go:891`.

## Routes

| To carry | Who opens the connections | What the relay carries |
| --- | --- | --- |
| Remote-to-remote copy, `--via relay` | The PC logs into both machines. The source starts nodes. The target connects to their pairs. | One TLS byte stream per connection. See `compute_copy.py:359`, `copy_peer.py:251` and `copy_peer.py:296`. |
| Group SSH | The destination keeps a node running. The originating member starts a connector as its SSH ProxyCommand. | SSH bytes between the member and a dedicated sshd. See `compute_group.py:162` and `group_door.py:191`. |
| SSH, `--route rendezvous` | The leased machine opens idle container legs. A PC leg takes one. Only then does the container connect to its SSH server. | Binary WebSocket messages containing SSH bytes, alongside text controls. See `compute_rendezvous.py:157`, `Worker:757` and `cloud_worker/relay/ws_dial.go:522`. |
| Copy, `--via rendezvous` | Both copy helpers dial the Worker. A lease takes the container role preferentially, otherwise the first remote endpoint does. | Binary WebSocket messages carrying inner TLS. The PC exchanges metadata through SSH. See `compute_copy.py:359` and `copy_peer.py:86`. |

## Implement the podnet command interface

The bridge checks the installed podnet binary against its pinned SHA-256 digest and calls its executable. This checkout supplies the commands below and one HTTP status request.
The bridge invokes the executable for pairing and resumption. Its interface exposes commands, streams, exit statuses and relay status.

This checkout pins podnet v0.4.0-beta.34. See `guest_kit/vm/kit.pin`.
See `compute_group.py:146`, `relay_copy.py:70`, `relay_copy.py:270` and `relay_copy.py:335`.

| Caller to callee | Request | Result and ordering |
| --- | --- | --- |
| Source to podnet | `podnet relay pair --json -q` | Read one JSON object on successful exit. Example below. Copy waits 40 s. Group omits `-q` and allows 60 s. For a two-way pair, group also requests a relay-only pair with `--no-derp`. `relay_copy.py:270`, `group_door.py:73`, `group_door.py:140` |
| Source to podnet | `podnet relay node <name> --to unix:<socket> --resume --json -q` | For each incoming stream, connect to the existing Unix listener. Signal readiness on stdout. Copy accepts any nonempty readline result within one shared 20 s deadline. Group checks stripped text. `relay_copy.py:289`, `group_door.py:95`, `group_door.py:420` |
| Target to podnet | `podnet relay connect <name> --token-file <file> --resume -q` | Read the connect token from the file. Carry stdin toward the node and return its bytes on stdout. Keep diagnostics on stderr. Group adds `--wait <seconds>` when the installed parser supports it. `relay_copy.py:335`, `group_door.py:104`, `group_door.py:116` |
| Target to relay | `GET /v1/status/<name>` with `X-Relay-Token: <relay token>` and `User-Agent: podnet` | Example reply `{"online":true,"sessions":3,"expires":1800000000000}`. The bridge reads only `sessions`. After a silent exit 0, copy can read up to 4096 bytes with a five-second timeout. This diagnostic does not authorize replay. `relay_copy.py:413` |
| Owner to podnet | `podnet relay stop <name> -q` | Copy waits up to 15 s. Group leave omits `-q`. Both try cleanup even when stopping fails. `relay_copy.py:208`, `group_door.py:439` |

```json
{"name":"example-pair","connect_token":"<connect token>","relay":"<relay origin>","expires":1800000000000}
```

From v0.4.0-beta.32, `pair` gives two ways by default: the relay and DERP.
`connect_token` is then two lines, and the first is `layer-ways1+`. Pass both lines unchanged in a `--token-file`.

A two-way token is not a value for `X-Relay-Token`. Use `relay_token` for the status request.
`pair --no-derp` gives a bare token. Beta.31 does not know `--no-derp`, and an operator of beta.31 or older cannot read a two-way token.

Copy leaves the name syntax to podnet. Group validates it before distributing a roster.
Copy consumes `name`, `connect_token`, `relay` and optional `relay_token`. The status request uses `relay_token`, defaulting to `connect_token` when absent. Group consumes `name`, `connect_token` and `expires`.

`expires` from podnet is in epoch milliseconds. The group door converts it to seconds, and the roster carries seconds. `group_door.py:73`
The node credential stays in podnet's state directory. Copy forwards the connection credential under the field `token`.
See `relay_copy.py:144`, `relay_copy.py:270` and `group_door.py:73`.

For a CLI stand-in, `pair` also leaves `state/relay/pair-<name>.json` under the temporary copy folder.
Cleanup discovers owned node names from these filenames.

The readiness line of `relay node --json` is one JSON object. It appears when the node is connected to the relay.
Its fields are `event` (`"ready"`), `pair`, `relay`, `target`, `expires` and `expires_in`. The test fixture emits only `pair`.
The fixture's private loopback transport is only a test implementation. See `relay_copy.py:208` and `tests/fixtures/relay_podnet.py:21`, `tests/fixtures/relay_podnet.py:86`.

**Copy lifetime.** The source requests one pair per four streams, rounded up. Partial pair creation and partial connection success are allowed.
The target chooses usable pairs round-robin for its requested streams. Each stream may retry a silent connector exit. Four determines how many pairs to request.

A relay node has 64 places in podnet v0.4.0-beta.31. `relay node --sessions COUNT` sets 1 to 1024, and the bridge does not pass it.
A DERP node has 16 places. The copy diagnostic uses the capacity reported by the relay and defaults to 64 places when the response omits a valid limit. See `relay_copy.py:418`.

The end of stdin, a closed stdout, SIGHUP, SIGINT and SIGTERM free a place at once.
An end without a word keeps it: SIGKILL, a lost host, or a signal while no relay is reachable.
The place then stays for the `--keep` time, 600 s by default, plus at most 10 s.
A shell between SSH and podnet must run podnet with `exec`.

Default streams use the larger of total bytes per 4 MiB and manifest entries per 64, both rounded up.
The minimum is one. The cap is 16, or twice the available CPU count on machines with at most two CPUs.
See `relay_copy.py:27`, `relay_copy.py:47`, `relay_copy.py:289` and `copy_peer.py:251`, `copy_peer.py:304`.

Copy requests podnet resume for the node and connector. Copy closes connector stdin, allows three seconds before it stops them, then another three before killing.
A keeper removes its own nodes and stops its pairs. If both processes die, the next copy sweeps abandoned folders.

Stopping the remote pair is best effort. A new copy can create fresh pairs.
See `relay_copy.py:164`, `relay_copy.py:208`, `relay_copy.py:227`, `relay_copy.py:372` and `compute_copy.py:733`.

**Group lifetime.** Group names contain 1 to 40 lowercase letters, digits or hyphens, with alphanumeric ends. `none` opts out.
The member label is its alias or handle, subject to replacement handling. The PC distributes a private roster keyed by member label.

Group pair names match `[A-Za-z0-9][A-Za-z0-9-]{7,79}`. A simple token matches `[A-Za-z0-9_.~+/=-]{16,512}`.
A two-way token, from podnet v0.4.0-beta.32, starts with literal `layer-ways1+`, then LF and 16 to 64000 base64url characters.
Its optional relay-only login pair has a distinct name and a simple token.
See `compute_group.py:31`, `compute_group.py:62`, `compute_group.py:79`, `compute_group.py:162` and `compute_group.py:236`.

The roster contains `revision,name,authorized_keys,known_hosts,ssh_config,pairs,podnet,programs`.
An example pair entry is `{"example":{"name":"example-pair","token":"<connect token>","expires":1800000000}}`.
On apply, save the token separately. Return `{"older":42}` for a revision behind by 1 through 1,000,000.

Otherwise state returns `client,host,pair,up,why`. The two keys are public. The PC keeps pair credentials outside its ordinary records.
See `compute_group.py:186`, `compute_group.py:219`, `compute_group.py:268`, `group_door.py:389`, `group_door.py:420` and `share_door.py:38`.

On a look with under one hour left, the member mints a replacement. A changed pair restarts its door.
The PC distributes the new name and credential on the next synchronization. Leave withdraws keys, tries to stop both pairs, ends dials and returns `{"left":true}`.
See `group_door.py:44`, `group_door.py:73`, `group_door.py:420`, `group_door.py:439` and `compute_group.py:329`.

The group client key authenticates a member. The separate host key authenticates its door. Both are Ed25519. See `group_door.py:297` and `share_folder.py:182`.

A group door serves up to 64 sshd processes. It closes excess sockets and ends sessions whose accepted public key leaves the roster.
SSH checks the destination's pinned host key and the originating member's client key. The group disables TCP and stream-local forwarding.

The relay can observe connections, timing and lengths. On an unsealed path it can also read the SSH identification. It can interrupt sessions. Host verification and SSH encryption protect commands and files.
See `group_door.py:46`, `group_door.py:178`, `group_door.py:247`, `group_door.py:398`, `compute_group.py:172` and `share_folder.py:175`.

## Copy control on the two SSH sessions

1. Start both logins. Send each remote helper the decimal ZIP byte length and LF. Send exactly that many ZIP bytes, then one UTF-8 JSON configuration and LF.
   The ZIP carries the copy implementation to each remote end. See `compute_copy.py:32`, `compute_copy.py:138`, `compute_copy.py:220` and `compute_copy.py:359`.
2. For podnet, send the source a configuration shaped like the example below. Set `source` and `server` false at the target.
   `streams` may be null for automatic selection. The copy identifier has 32 hex characters. Each try gets a fresh 64-character hex secret.
   `relay:true` selects rendezvous framing and requires `url` and `token` instead of `podnet`. See `compute_copy.py:363`, `compute_copy.py:381` and `compute_copy.py:731`.
3. Read one readiness object per end. Ignore non-JSON login lines and `{"busy":"downloading podnet"}` while waiting, and send each end the other end's object.
   The podnet target sends `{}`. The source supplies the manifest, PEM certificate, usable pairs and stream count.
   With rendezvous, the source gives the manifest and the TLS server the PEM certificate. See `copy_peer.py:327`, `compute_copy.py:311`, `compute_copy.py:407` and `copy_peer.py:227`, `copy_peer.py:251`.
4. Keep both control pipes open. After opening its usable streams the target reports, for example, `{"open":2,"pairs":1}`.
   It can send `{"notice":"<message>"}` and progress records. An error object contains up to 1024 diagnostic characters and an exit code. Setup refusal uses 69, interruption 75, and other errors 1.
   See `copy_peer.py:166`, `copy_peer.py:317`, `copy_peer.py:436` and `copy_files.py:853`, `copy_files.py:879`.
5. Require a final receiver receipt with `published:true` and `bytes==total`. Check both endpoints for an explicit failure.
   `bytes` counts verified logical bytes. `sent` counts payload bytes. `rate` uses sent bytes per elapsed second.
   Optional fields report `extra_files` or `extra_files_error`. After confirmation, a signal or exit 75 or 255 can produce an endpoint warning. Other positive failure codes still fail the copy.
   See `copy_files.py:853`, `copy_files.py:1068`, `copy_files.py:1245` and `compute_copy.py:466`.

```json
{"path":"tree","home":true,"source":true,"server":true,"streams":2,"secret":"<64 hex characters>","relay":false,"copy":"<32 hex characters>","podnet":{"sha256":"<binary digest>","sources":["<download URL>"]}}
```

```json
{"manifest":{"name":"tree","entries":[[[],null],[["sample"],3]]},"cert":"<PEM certificate>","pairs":[{"name":"example-pair","token":"<connect token>","relay_token":"<relay token>","relay":"<relay origin>"}],"streams":2}
```

```json
{"bytes":3,"total":3,"sent":3,"rate":12.5,"published":true}
```

Manifest order is root first, then recursively sorted children. Each entry contains path components and a byte size, or null for a directory.

The examples show selected readiness and receipt fields. The receiver indexes rows from zero. The source keeps filesystem stamps locally. Metadata records permissions, timestamps, links and sparse files where available.
The manifest also reports omitted links and machine state. See `copy_files.py:138`, `copy_peer.py:200` and `copy_files.py:748`.

Remote-to-remote copy tries podnet first, then rendezvous on a pre-transfer route refusal. Explicit `--via` selects a single route.
`--via pc` carries file data through the PC with at most two streams. A local operand uses the SSH copy path.

The Linux helper receives the ZIP on remote stdin. The Windows PC launches its local endpoint with its own Python.
See `compute_copy.py:32`, `compute_copy.py:567`, `compute_copy.py:694` and `compute_copy.py:723`.

## Copy stream inside TLS

For podnet, the source serves TLS. For rendezvous copy, the container-role helper serves TLS even when receiving the file.
The client role sends the shared secret. File requests still travel from the file receiver to the file source.
See `compute_copy.py:359`, `copy_peer.py:327` and `copy_peer.py:372`.

The podnet source generates a one-day self-signed P-256 certificate for `copy`. The target trusts the PEM delivered through SSH and verifies that hostname.
The target sends the secret of this try only after TLS establishment. The server compares it using a constant-time comparison.

Podnet's connect token authorizes a route. The separate TLS certificate and copy secret authenticate the endpoints.
The relay can observe ciphertext sizes and timing, delay delivery or disconnect. File contents and copy requests travel inside TLS.
Anyone controlling the trusted setup channel can substitute credentials. See `copy_peer.py:53`, `copy_peer.py:134`, `copy_peer.py:181` and `copy_peer.py:296`.

Every frame starts with a four-byte unsigned big-endian payload length. Read exactly that many bytes across partial reads.
The receiver rejects lengths above 1 MiB + 32. TCP segments, TLS records and WebSocket messages do not delimit copy frames.
See `copy_peer.py:29`, `copy_peer.py:110` and `copy_peer.py:134`.

| Direction | Payload, in order | Source |
| --- | --- | --- |
| TLS client to server, then server to client | 64 ASCII hex bytes, then the five ASCII bytes `ready`. Both carry length prefixes. | `compute_copy.py:363`, `copy_peer.py:181` |
| Target to source | A batch of 1 to 512 concatenated 44-byte records. Each contains unsigned big-endian index (4), offset (8), and raw prior SHA-256 digest (32). | `copy_files.py:29`, `copy_files.py:352` |
| Source to target, ordinary offset | One frame per record, in order. Payload is SHA-256 of the uncompressed piece followed by its data. Offset must be 1 MiB aligned and below file size. | `copy_files.py:361`, `copy_files.py:386` |
| Source to target, omitted or compressed data | Digest alone means matching prior content or an all-zero piece. Otherwise shorter data is zlib-compressed. Expected length is the lesser of 1 MiB and remaining bytes. | `copy_files.py:274`, `copy_files.py:319`, `copy_files.py:391`, `copy_files.py:406` |
| Target to source, whole small file | Offset `0xfffffffffffffffe` requests a nonempty file up to 64 KiB. Send homogeneous batches. The source packs all small replies into one frame at batch end. Each reply starts with its own big-endian four-byte length, including digest and data. The packed payload must fit 1 MiB. | `copy_files.py:375`, `copy_files.py:395`, `copy_files.py:975`, `copy_files.py:1114` |
| Target to source, verification | Offset `0xffffffffffffffff` checks the source stamp. Use 32 zero bytes for a non-root file. For index zero, supply SHA-256 over concatenated raw piece digests in manifest and offset order. Skip directories and empty files. Index zero also checks the whole tree's stamps. | `copy_files.py:328`, `copy_files.py:366`, `copy_files.py:1081` |
| Source to target | `verified` in one frame after successful verification. For a tree, request final verification on the first stream after all lanes finish. | `copy_files.py:373`, `copy_files.py:1191` |
| Target to each source stream | Zero-length frame ends requests. Four zero bytes differ from transport EOF, which during a frame means interruption. | `copy_files.py:357`, `copy_files.py:1287`, `copy_peer.py:34` |

The receiver budgets 32 pieces across streams and pipelines up to two work items per lane with multiple streams.
On reconnect, hash staged pieces or same-size destination files and send those digests as priors.
Verify each received piece and read back written content. A tree can contain published files before its final receipt.
See `copy_files.py:292`, `copy_files.py:923`, `copy_files.py:1054`, `copy_files.py:1129` and `copy_files.py:1254`.

### Executable receiver transcript

The test uses a directory containing one file, `sample`, with bytes `61 62 63`.
`>` sends and `<` receives complete plaintext copy frames. The authentication field contains synthetic ASCII zeros.
The receiver requests one piece, then requests it again as a whole file with matching prior bytes.
It verifies the tree and ends the stream. See `copy_peer.py:187`, `copy_files.py:352` and `copy_files.py:391`.

```relay-hex
> 00000040 3030303030303030 3030303030303030 3030303030303030 3030303030303030 3030303030303030 3030303030303030 3030303030303030 3030303030303030
< 00000005 7265616479
> 0000002c 00000001 0000000000000000 709e80c88487a241 1e1ee4dfb9f22a86 1492d20c4765150c 0c794abd70f8147c
< 00000023 ba7816bf8f01cfea 414140de5dae2223 b00361a396177a9c b410ff61f20015ad 616263
> 0000002c 00000001 fffffffffffffffe ba7816bf8f01cfea 414140de5dae2223 b00361a396177a9c b410ff61f20015ad
< 00000024 00000020 ba7816bf8f01cfea 414140de5dae2223 b00361a396177a9c b410ff61f20015ad
> 0000002c 00000000 ffffffffffffffff 4f8b42c22dd3729b 519ba6f68d2da7cc 5b2d606d05daed5a d5128cc03e6c6358
< 00000008 7665726966696564
> 00000000
```

## Rendezvous lease API

The PC requests a rendezvous lease, independently of the machine's compute lease. All HTTP examples below use the configured HTTPS origin.
The PC supplies credentials in headers and rejects HTTP redirects for management calls. See `rendezvous/rdvlib.py:197` and `compute_rendezvous.py:247`.

| Operation | Request | Reply |
| --- | --- | --- |
| Identify build | `GET /healthz` | Plain text `dbr-rendezvous 0.10.1 build 5\n`. `Worker:75`, `Worker:334` |
| Mint | `POST /v1/lease`, `Authorization: Bearer <mint key>`, JSON body, for example `{"ttl_s":3600,"max_legs":2,"max_clients":2}` | HTTP 200 and the object below. Empty body takes defaults. Invalid JSON or hint returns 400, excessive length 413, collision 409, temporary service failure 503. `Worker:245`, `Worker:251`, `Worker:297` |
| Inspect | `GET /v1/lease/<lease>`, client token or mint authorization | HTTP 200 JSON includes `expires_at,container_legs,idle_legs,pairs,waiting`, version, build, limits and counters. Example fields `{"pairs":1,"waiting":0}`. See `Worker:563` for the full field list. |
| Revoke | `DELETE /v1/lease/<lease>`, same authorization | HTTP 200 `{"revoked":true}`. With a valid handle, admin can see a missing record as 404. Client authorization can instead receive 403. Expired or unauthentic handles get 403. An unmatched path gets 404. `Worker:343`, `Worker:352`, `Worker:671` |
| Attach a leg | HTTP GET WebSocket upgrade on `/v1/c/<lease>` or `/v1/p/<lease>`, header `X-DBR-Token: <role token>` | HTTP 101 opens one duplex leg. Wrong role or token gets 403. Missing upgrade gets 426. Excess fresh legs get 429 with `Retry-After: 3`. `Worker:343`, `Worker:370`, `Worker:679` |

```json
{"lease":"<handle>","container_token":"<container token>","client_token":"<client token>","expires_at":1800000000000,"ttl_s":3600,"max_legs":2,"max_clients":2,"pair_idle_s":900,"lease_idle_s":3600,"window_bytes":8388608,"hint":null,"heartbeat":{"send":"ping","every_s":20,"dead_after_s":90},"urls":{"container":"wss://<origin>/v1/c/<handle>","client":"wss://<origin>/v1/p/<handle>","container_fallback":"ws://<origin>/v1/c/<handle>"}}
```

All mint input fields are optional. Times use seconds except `expires_at`, which uses Unix milliseconds.
Defaults are TTL 1800, 16 legs, 16 clients, pair idle 900 and lease idle 3600. Clamp TTL to 60 to 43200 and role limits to 1 to 32.

Clamp pair idle to 10 to TTL and lease idle to 60 to TTL. Allowed hints are `wnam,enam,sam,weur,eeur,apac,oc,afr,me`.
The Worker rejects declared content lengths above 4096 and decoded request text longer than 4096 code units.
See `Worker:90`, `Worker:113`, `Worker:251` and `Worker:308`.

A handle has 32 lowercase hex digits, a dot, base-36 Unix expiry seconds, a dot and 32 lowercase hex signature digits.
The Worker checks expiry and a truncated HMAC-SHA-256 over the first two components with a domain-separated mint-derived key.
Each role token has prefix `dbr1c.` or `dbr1p.` followed by 43 unpadded base64url characters from 32 random bytes.
The Worker compares the token's SHA-256 digest with the stored role digest. Rotating the mint key invalidates earlier handles.

Use separate fields for the role tokens and the lease handle. SSH stores its client token in a protected receipt. Diagnostic records and URLs omit role credentials.
See `Worker:16`, `Worker:90`, `Worker:175`, `Worker:189`, `Worker:233`, `Worker:277` and `Worker:441`.

The PC derives both secure WebSocket URLs from the configured origin and handle. Ignore the advertised plaintext fallback.
For copy, `max_legs=max_clients=streams`, TTL is 3600 s, and the PC revokes on exit. A failed revocation after publication is reported.
For SSH, the PC requests 12 container legs and 16 clients and starts a pool of eight. TTL ends at least five seconds before the compute grant.

Reuse a valid active receipt on status 200. For an otherwise reusable receipt, 403, 404 or 410 allows replacement. A transient status failure stops provisioning.
Receipts are protected and keyed by deployment and protocol. See `compute_copy.py:168`, `compute_rendezvous.py:92`, `compute_rendezvous.py:157` and `compute_rendezvous.py:189`.

An unpaired machine cannot keep the lease alive indefinitely. The Worker schedules expiry and idle alarms.
While pairs exist, default reaping checks run every 120 s. A previously heartbeating PC can be declared silent after 90 s.

A legacy pair closes on idle. A v3 idle pair closes 4005. Silent v3 PC legs can park.
See `Worker:113`, `Worker:435`, `Worker:1037` and `Worker:1789`.

## WebSocket versions and pairing

Use a standard WebSocket upgrade over TLS. The Go leg sends version 13, a fresh WebSocket key and the role headers.

Client frames are masked. Relay frames are unmasked. The Go reader caps payloads at 4 MiB.
For example, the complete unmasked binary frame `82 03 61 62 63` carries three stream bytes.
See `cloud_worker/relay/ws_dial.go:77`, `cloud_worker/relay/ws_dial.go:217` and `cloud_worker/relay/main.go:385`.

Each control below is **one WebSocket text message**, without LF. Binary messages carry bytes in order, without an offset header.
The container opens `c`. The PC opens `p`. The Worker selects the newest compatible idle container leg or waits for one.

An unmatched fresh PC gets 1013 after 30 seconds by default. Fresh containers can stay idle until chosen or the lease ends. The legacy PC queue accepts up to 256 KiB before pairing. Send payload after pairing for reliable forwarding. Send v3 data only after pairing.
See `Worker:94`, `Worker:730`, `Worker:757`, `Worker:884`, `Worker:1616` and `rendezvous/rdvlib.py:455`.

| `X-DBR-Proto` | First controls in each direction | Subsequent behaviour |
| --- | --- | --- |
| Missing or unrecognised | Worker to container `go`, Worker to PC `paired` | Plain binary stream. Text `ping` receives `pong`. Remote copy uses this class and sends TLS records after pairing. Copy allows 30 s for upgrade and 120 s for each receive. `Worker:420`, `Worker:683`, `Worker:810`, `copy_peer.py:86` |
| `2` | Each v2 leg gets `credit:+4194304` before its own `go` or `paired` under default settings. | Spend credit per byte. Additional `credit:+N` grants are incremental. Finish data, then accept `eof` and close or half-close the target. Version 1 and 2 legs can pair together. `Worker:810`, `Worker:842`, `Worker:970`, `rendezvous/rdvlib.py:330`, `cloud_worker/relay/ws_dial.go:719` |
| `3` | Each leg gets `sid:<48 hex>`, `win:<bytes>`, `park:<ms>`, then `go` or `paired`. A ready-capable container can also receive `pg:<8 hex>` immediately before `go`. | Pair only with v3. Use end-to-end acknowledgements and the resume exchange below. `Worker:683`, `Worker:1192`, `Worker:1238` |

For rendezvous copy, the receiver initially requests four batches of up to five 1 MiB pieces on a single
stream. Each further request acknowledges completion of an earlier batch. This keeps up to 20 MiB of file
data in flight while leaving room for headers, digests and TLS records. With 2 to 16 streams each requests
two batches of up to `floor(22 / streams)` pieces, at most 44 MiB in aggregate. See `copy_peer.py:132` and
`copy_files.py:1626`.

V1/v2 default limits are 24 MiB queued per leg and 48 MiB overall. The aggregate guard also requires over 4 MiB toward the affected peer.
Exceeding either guard closes the pair with 1013. V2 sends `eof` after queued data. The fallback close allows three seconds after draining, or 60 seconds overall.
See `Worker:113`, `Worker:930` and `Worker:970`.

For v3, fix the window at mint to `max(1 MiB,min(8 MiB,floor(48 MiB/max_clients)))` under default settings.
The SID contains 16 random bytes and an eight-byte tag encoded together in hex.
A second domain-separated key authenticates the random portion and object identity. Each resumed leg still needs its role token.

The Worker derives a window for older lease records missing that field. See `Worker:1066`.
See `Worker:208`, `Worker:228`, `Worker:679`, `Worker:1074` and `Worker:1474`.

### A fresh PC leg with 16 clients

Read these four text messages in order. Each line represents one message. The synthetic SID illustrates field width.
See `Worker:1201`, `rendezvous/rdvlib.py:907` and `rendezvous/worker/test/lease.test.mjs:18`.

```pc-pair
sid:<48 hex characters>
win:3145728
park:45000
paired
```

For the container, substitute `go` for `paired`. Dial the SSH target after `go`.
A build-4 container advertises `X-DBR-Caps: ready`. If enabled, it receives a generation and replies `ready` once the target opens.

The Worker holds PC bytes until a container message reaches its session handler. Automatic heartbeat replies do not release queued bytes. `ready` is consumed there.

After three seconds without proof, close that leg with 4007 and try another under the same SID.
By default, try three container legs before waiting for a fresh one. Older peers omit the capability and skip this exchange.
See `Worker:77`, `Worker:113`, `Worker:1192`, `Worker:1266`, `Worker:1579` and `cloud_worker/relay/ws_dial.go:577`.

### Deliver, interrupt, resume and finish

| Event | Exchange | Endpoint rule |
| --- | --- | --- |
| Bytes received | For example, binary `61 62 63` and reverse-direction text `x.ack:3` | Count offsets from zero separately in each direction. Acknowledge the cumulative bytes delivered to the target. Keep unacknowledged bytes in a window-sized replay ring. `rendezvous/rdvlib.py:455`, `rendezvous/rdvlib.py:603`, `rendezvous/rdvlib.py:1086` |
| End of input | Send `x.fin:3` after the third byte. Reverse traffic may continue. | A first fin must match accepted bytes. Once each side's fin is delivered and its outgoing total acknowledged, close 1000. Target-gone handling can also end a session cleanly. `rendezvous/rdvlib.py:780`, `rendezvous/rdvlib.py:1110`, `rendezvous/rdvlib.py:1190` |
| Abnormal loss | Worker to survivor `hold`. Cut leg repeats its upgrade with token, `X-DBR-Proto: 3`, `X-DBR-Resume: <sid>` and `X-DBR-Rx: 1`. | Stop sending while held. Report cumulative delivered bytes in 1 to 16 decimal digits. A container echoes its generation in `X-DBR-Pg` when supplied. `Worker:97`, `Worker:1381`, `Worker:1474`, `rendezvous/rdvlib.py:741` |
| One survivor | New leg gets SID, window, park duration and `resumed`. Survivor gets `resume:1` and returns its own delivered offset, for example `x.rx:0`. | After `resume:1` rewind to byte 1. Reply with `x.rx` before replay. After `resumed` wait for `x.rx` before transmitting. `Worker:1533`, `Worker:1610`, `rendezvous/rdvlib.py:1200` |
| Both legs lost | First reattachment gets the three metadata messages and `hold`. Second gets metadata and `resume:<first rx>`. First gets `resume:<second rx>`. | Both answer `x.rx`. Each `resume:` requires an answer, including repeated cuts. Discard stale frames until the required responses arrive. `Worker:1533`, `Worker:1610`, `rendezvous/worker/test/lease.test.mjs:93` |
| Replay | With original bytes `61 62 63`, peer reports `x.rx:1`, sender replays `62 63`. | Skip already accepted duplicate bytes. Reject gaps, out-of-ring offsets and data before the required offset exchange. `rendezvous/rdvlib.py:1139`, `rendezvous/rdvlib.py:1154` |
| Give up | Send `x.abort` then close 4004. | Worker ends the other leg. A clean close by a lone survivor ends the park. A cleanly ended session can answer a later resume with HTTP 410. `Worker:1424`, `Worker:1485`, `Worker:1724` |

Across a wake, a waiting v3 PC retains its fresh pairing deadline. An attached survivor retains its park deadline across a wake. A returning socket also retains the offset it offered while waiting.
If all established sockets disappear, both roles redial with the signed session ID. The first gets a new park on a fresh relay instance.

Suppose the PC has sent `abc`, delivered zero peer bytes, and lost its socket. Both roles disconnected.
The PC resumes first with `X-DBR-Rx: 0`. After the three metadata messages, it receives the first line below.
The second line arrives when the container resumes with one byte delivered.

```resume-wait
hold
resume:1
```

The PC sends `x.rx:0` before replaying `bc`. The container receives `resume:0` and replies `x.rx:1`.

The PC allows 20 s for a v3 upgrade and 35 s for fresh pairing. See `rendezvous/rdvlib.py:747` and `rendezvous/rdvlib.py:894`.

The PC caps binary sends at 1 MiB and adapts down to 16 KiB. Acknowledgements use a 200 ms timer, a delivery threshold, a fin or an eligible outgoing data frame.
The delivery threshold is one eighth of the window, clamped to 256 KiB to 1 MiB and capped at one quarter of the window.

Idle heartbeat is 20 s. Active silence prompts a ping at four seconds and a cut at six.
The Worker watches stalled queues for four seconds. Its default park is 45 s, with at most `max_clients` parked sessions.
See `rendezvous/rdvlib.py:466`, `rendezvous/rdvlib.py:561`, `rendezvous/rdvlib.py:1094`, `Worker:113`, `Worker:613` and `Worker:1752`.

| Result | Meaning and next action |
| --- | --- |
| Fresh upgrade 412 | PC requested an incompatible class. This response requires an idle leg of the other class and no container of the requested class. Select compatible endpoints. `Worker:692`, `Worker:719` |
| Lost waiting PC | Abort before redialing the same lease. Both protocols share the original pairing deadline across jitter, address selection and replacement upgrades. Direct retries prefer another DNS address while retaining the original TLS name. |
| Fresh 5xx | The PC makes at most four fresh dials with 0.5, 1 and 1.5 s delays. Fresh 403, 404, 412 and 429 end that try. `rendezvous/rdvlib.py:894` |
| Resume 400, 403, 404 | Invalid offset, failed authorization, or unknown/ended/superseded session. Stop resuming. An authentic SID can reconstruct a park after a Worker reset. `Worker:347`, `Worker:1474`, `rendezvous/rdvlib.py:1332` |
| Resume 409 | Role is still attached and healthy. Retry with delays of 0.25, 0.5, 1, 2, then 4 s through the park deadline plus five seconds. `Worker:134`, `Worker:1505`, `rendezvous/rdvlib.py:474`, `rendezvous/rdvlib.py:1354` |
| Resume 410 | Peer ended cleanly. Apply the clean-end checks before reporting completion. `rendezvous/rdvlib.py:1310`, `rendezvous/rdvlib.py:1343` |
| WebSocket 4001 or abnormal transport cut | Resume the existing SID. A displaced leg gets 4006. Park expiry gets 4002. `Worker:1406`, `Worker:1517`, `Worker:1778` |
| WebSocket 1000, 1001, 4004, 4005 | Respect clean end, lease expiry/revocation with a lease reason, abandonment, and normal idle reap respectively. Check the remote outcome before repeating a command. `rendezvous/rdvlib.py:566`, `rendezvous/rdvlib.py:1258` |

**Older implementations.** The frozen 0.10.0 Worker recognizes only `2`. A newer v3 leg gets legacy `go` or `paired` without SID or window when paired.
Here is the complete frozen Worker's pairing message to that PC. See `Frozen:484` and `Frozen:550`.

```legacy-pc
paired
```

The v3 PC closes 4004. The container also rejects pairing without SID/window. Neither synthesizes replay state.

With the current Worker, an unrecognized version also enters the legacy class. `RDV_PROTO=2` selects v2 for the bundled SSH clients.
A proxy pairing failure before consuming SSH input can open the owner portal. The proxy returns failure after a later session error.
See `Frozen:484`, `Frozen:550`, `Worker:683`, `rendezvous/rdvlib.py:54`, `rendezvous/rdvlib.py:925`, `cloud_worker/relay/ws_dial.go:563` and `rendezvous/rdv_proxy.py:368`.

Copy helpers do not exchange a bridge release number. The PC supplies the bundle to remote helpers and launches its installed module for a local endpoint.
Group and share `revision` fields order roster updates. They do not negotiate framing.

For the external podnet binary, the digest is the compatibility pin. No bridge command specifies an older-server upgrade response.
See `compute_copy.py:138`, `compute_copy.py:403`, `compute_group.py:146`, `group_door.py:389` and `share_door.py:449`.

**Trust at the Worker.** WSS protects the role header and messages in transit to the configured service.
The Worker sees the handle, presented tokens, sizes, timing, routing metadata and control frames. It can drop, delay or stop a leg.

SSH verifies the lease host key and authenticates the client. Remote copy verifies its inner TLS peer using the SSH-delivered certificate and secret.
Neither role token substitutes for endpoint authentication. The client-role token also permits status and revocation.
See `Worker:343`, `Worker:441`, `Worker:873`, `compute_session.py:1474`, `copy_peer.py:86` and `copy_peer.py:343`.

The raw throughput probe is an application carried inside the stream. Its request is ASCII `DOWN 1048576\n` or `UP 1048576\n`.
On download, read the requested bytes followed by their lowercase SHA-256 hex digest and LF.
On upload, send the declared bytes and read the digest line. V3 half-closes after the last request byte.
See `rendezvous/rdv_raw.py:98`, `rendezvous/rdv_raw.py:128`, `rendezvous/rdv_raw.py:170` and `rendezvous/rdv_raw.py:229`.

## Share door and direct tailnet

A receiver uses SSH over the owner's share proxy or the share's tailnet port. The owner installs a dedicated Ed25519 host key per share.
The receiver pins that public key. The door accepts the receiver's public key and runs `sshd -i` per connection.

The receiver and owner share an OS identity there. Group membership therefore excludes shared machines.
See `compute_share.py:259`, `share_door.py:41`, `share_door.py:275`, `share_door.py:382`, `share_folder.py:175` and `compute_group.py:454`.

The owner's JSON list has the form `{"revision":42,"shares":{"<16 hex>":{"key":"<public key>","until":1800000000,"port":null}}}`.
`until` is an epoch in seconds. A port requests a tailnet forward to a loopback listener. It starts a share helper for each admitted socket, up to 32 concurrent children.

Apply returns `{"ended":0,"shares":{},"failed":{}}` with per-share state or error. State fields are `host_key,sessions,logins,last_login`.
A stale list can receive `{"older":42}`. Omitting a share closes its door. Keepers recheck expiry at least every 30 s and end descendants.
See `compute_share.py:173`, `compute_share.py:289`, `share_door.py:35`, `share_door.py:244`, `share_door.py:295`, `share_door.py:323` and `share_door.py:398`, `share_door.py:440`.

Direct tailnet uses a tagged, single-start enrollment key. Its SSH dialer opens a direct road to the requested tailnet host and port.
For a container proxy it writes `CONNECT <host>:<port> HTTP/1.1\r\nHost: <host>:<port>\r\n\r\n`.
Consume the HTTP headers through the blank line and accept HTTP/1.0 or HTTP/1.1 status 200. The next bytes belong to SSH.

A guest uses a socket through its router. On opening failure the dialer can invoke its own node's `nc`.
The opening budget is three seconds with that alternative or ten seconds otherwise.
See `direct_tailnet.py:70`, `direct_tailnet.py:159`, `direct_tailnet.py:312`, `direct_tailnet.py:361` and `tailnet_dial.py:25`, `tailnet_dial.py:100`.

## Process exit codes and retry decisions

| Who returned it | What the caller knows | Next step |
| --- | --- | --- |
| Group connector 69 | A missing group member returns 69 before launch. Podnet also returns 69 when the relay is away, the target failed or a live SSH stream was cut. | Exit 69 does not prove that nothing was sent. Check the remote outcome before repeating a command. For a login greeting, the bridge may switch pairs before receiving any server byte. `group_door.py:531` |
| Connector 74, from v0.4.0-beta.34 | A byte of the session moved before the failure. Earlier builds gave 69 here. | The bridge reads it as 69. A login greeting may still move to the other pair, and a live stream is not repeated. |
| Connector 75 | The node is offline or full, or the relay limits requests (429). | Try again soon. A group login with a relay-only pair moves to its other pair. Other group connections and the copy connector wait one second before retrying within the original deadline if the server has sent no bytes. `group_door.py:604`, `relay_copy.py:391` |
| Connector 77 | The key is one that `--seal` does not allow. | Correct the key before connecting again. |
| Connector 78 | The token is refused, or the two ends disagree on the resume layer. | Do not repeat with the same pair and options. |
| Connector 66, from v0.4.0-beta.32 | An operator file, such as the token file, is missing. No connection opened. | Repeat the copy. For a group, join the lease again. `group_door.py:531`, `relay_copy.py:413` |
| Copy helper 69 | An explicit setup refusal before any payload permits a route change. A bare process exit cannot establish that. During greeting, any received byte disqualifies silent-close retries. | Before a byte arrives, connector exits 0, 69 and 75 can retry within six seconds. A 25 s answer timeout ends the route. Automatic route selection can then try rendezvous. `relay_copy.py:391`, `compute_copy.py:241`, `compute_copy.py:694` |
| Share helper 69 | Expired before opening, **or** the keeper ended without writing its success byte. A session could have run and expired. | Check share state before repeating a command. `share_door.py:255`, `share_door.py:295` |
| Copy helper or command 75 | Interrupted control or data stream. Some files may already be published. | Repeat the verified copy. The receiver checks saved data. Never infer that an arbitrary remote command did nothing. `copy_peer.py:166`, `copy_peer.py:436`, `copy_files.py:923` |
| SSH 255 | Connection or authentication can fail before execution. A disconnect can also hide completion, and a remote command can itself return 255. | Check the target before repeating. A confirmed remote exit preserves the command status. Otherwise the structured result marks 255 as a transport failure. `compute_calls.py:411`, `compute_each.py:43` |
| Target receipt and exit 0 | The destination confirmed verified publication. Bare connector exit 0 conveys no such assurance. | Use the receipt. Failure to revoke a rendezvous lease after publication requires checking the pairing. `compute_copy.py:209`, `compute_copy.py:466`, `relay_copy.py:413` |

The connector statuses 75, 77 and 78 and the two causes of 69 are those of podnet v0.4.0-beta.31.
Without `--wait`, the connector waits 5 s for an offline node. With `--wait 0` it answers within 2 s.

A 180-second progress deadline covers setup and transfer. After both helpers answer, a timeout can count as a break.
The PC retries verified copies using a stable copy identifier and fresh setup credentials.
A replacement helper allows up to 30 seconds for the previous helper to release its place. Destination locking protects concurrent writers.

The break counter resets to one on progress and stops at three. A previously working copy tolerates SSH-only 255 failures for 120 s, polling every five seconds.
These retries apply to copy. An arbitrary SSH command lacks the receiver's verification and publication evidence.
See `compute_copy.py:236`, `compute_copy.py:254`, `compute_copy.py:343`, `compute_copy.py:561`, `compute_copy.py:723`, `copy_peer.py:394` and `copy_files.py:425`.

For a copy receipt, use `dot_bridge compute copy --via relay --json SOURCE TARGET` with two remote operands.
The PC reports the route and a completion summary on stderr. Success returns JSON with verified byte counts and the selected route.
For SSH, CLI and MCP callers can select `rendezvous`. MCP `compute_exec` reports the command outcome through its existing result fields.
See `compute_copy.py:47`, `compute_copy.py:718`, `compute_copy.py:799`, `compute_copy.py:1027`, `compute_rendezvous.py:80`, `mcp_compute.py:841` and `README.md:5014`.

## Run the examples locally

From `scripts/dot_bridge` with the project installed, run `python tests/test_relay_protocol.py`.
The copy receiver sends the printed hex frames over a socket pair. The source uses the production authentication and file handlers.

The simulated Worker feeds pairing messages to the production PC endpoint, cuts a leg, and checks replay and close.
The legacy pairing example checks refusal before stream transfer. For relay restart and arrival cases, run the local Node tests in `rendezvous/worker/test/`. See the companion `tests/test_relay_protocol.py`.
