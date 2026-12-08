# `gc_profile`

Windows-first CLI for CPU development on consumer Google Colab. The current source build is offline. It can publish a pinned release into a private state root, list and select local profiles, record and report the CCU balance you observed in Colab, and print measurement cutoffs and sanitized summaries. It does not authenticate to Google or allocate a runtime.

## Run the offline source build

Use PowerShell 7 and an explicit, trusted local CPython executable. The developer launcher takes its source relative to the script and runs from the checkout directory. Use an absolute path for a projection stored elsewhere. It is not a pinned installer or a sandbox for untrusted code.

```powershell
$python = 'C:\path\to\your\python.exe'
pwsh -NoProfile -NonInteractive -File .\gc_profile.ps1 -PythonExe $python doctor --format json
pwsh -NoProfile -NonInteractive -File .\gc_profile.ps1 -PythonExe $python setup --bundle C:\path\to\bundle.zip --archive-sha256 <digest> --state-root C:\path\to\private-root
pwsh -NoProfile -NonInteractive -File .\gc_profile.ps1 -PythonExe $python profile list --state-root C:\path\to\private-root --format json
pwsh -NoProfile -NonInteractive -File .\gc_profile.ps1 -PythonExe $python measure plan --format json
```

`auth status` reports the local binding state (never a live provider check) and `auth logout --approve-logout` forgets the local reference. Every command that needs Google exists and exits `4` with its reason rather than failing to parse.

`setup` is idempotent: repeating it with the same verified archive re-verifies the published release and profile tree and reports `changed: false`. `profile add ALIAS` and `profile use ALIAS` change one local alias and the default; a repeat is a no-op, and an unknown or conflicting alias exits `5`. Without `--state-root`, every state command uses the current user's Local AppData `gc_profile` folder.

Use `profile import-ag acct1-pro --source <absolute-local-projection>` with a projection you prepared, not the output of `ag_profile show -Json` itself. Choose a regular local file and trust both its path and resolved target. `--dry-run` reports the matched alias and field names only and writes nothing; the real import stores only the approved fields. A minimal example is `{"schema_version":1,"name":"acct1-pro","aliases":[]}`. Nothing here reads your existing profiles automatically or establishes account identity.

To summarize a sanitized [trial batch](research/measurement-protocol.md#summarize-sanitized-trials-offline), redirect the UTF-8 JSON through the explicit interpreter. This does not read profile state or contact Google.

```powershell
Get-Content -LiteralPath .\trial-batch.json -Raw -Encoding utf8 |
    & $python -I -B -X utf8 .\gc_profile.py --no-input measure summarize --stdin --format json
```

To convert one raw fixed-workload guest report into summary records without touching state or the network, redirect it through `measure project-workload --stdin`. It re-derives every timing value, drops PIDs, clocks and environment strings, and reports `provenance_verified: false`; it is a format conversion, not evidence.

Use `usage record --remaining-ccu 123.45 --observed-at 2026-12-08T00:00:00Z` to keep a local, append-only CCU ledger for the selected profile, and `usage show` to report the latest observation with its source, timestamp, display precision and staleness. The ledger stores only the number and time you typed: it is not a provider reading, it attributes no consumption, and `show` says `identity_unverified` rather than inventing a delta. An identical repeat is a no-op; an observation older than the last one is refused.

The source build emits one UTF-8 JSON object for unambiguously selected `--format json`. `doctor --online` and runtime mutations exit `4`; an approval flag does not change that. `setup` publishes or re-verifies a private state root and exits `5` on a refused archive or tree; `profile list`, `profile add`, `profile use`, `profile import-ag`, `usage record` and `usage show` read and write that root and exit `5` when it does not exist or the change conflicts. `measure plan` is informational, not a guarantee of runtime lifetime or cost.

For `| ConvertFrom-Json`, use `pwsh -File` as shown above or call the Python entry point directly with the explicit interpreter (`& $python -I -B -X utf8 .\gc_profile.py doctor --format json`). Calling the `.ps1` directly with `&` writes to native stdout, not the PowerShell object pipeline. In direct calls, quote the literal separator as `'--'`; PowerShell strips a bare `--` before the script receives its arguments.

```powershell
py -B -X utf8 -m unittest discover -s tests -v
```

The PowerShell integration tests require native Windows and `pwsh`. REST projection tests use synthetic responses, and the TLS transport tests use a loopback fixture with a disposable certificate. The CLI does not dispatch these reads to Google. There is no verified OAuth binding or live entitlement test. The [measurement core](docs/superpowers/plans/2026-12-07-measurement-core.md) tests fixed work and cleanup cutoffs, displayed-balance arithmetic, and a cumulative CCU stop. It does not read or record your balance.

## Build a local release fixture

The [Windows release bundle proof](research/offline-bundle.md) gives the pinned CPython AMD64 artifact, offline build command, and native PowerShell smoke command. This verifies the embeddable runtime and packaged source. The same packaged launcher publishes and re-verifies a fixture state root; the archive digest remains a source-snapshot observation, not an approved install pin.

## Research and next gates

1. Read [SPEC.md](SPEC.md) for the implementation contract, backend decision, and acceptance gates.
2. Read [RESEARCH.md](RESEARCH.md) for the upstream/local source ledger and positions on the reference projects.
3. Read [research/evidence.md](research/evidence.md), [research/provider-wiring.md](research/provider-wiring.md) and [research/measurement-protocol.md](research/measurement-protocol.md) for observed Windows results, exact request and pin details, and the gated live measurement recipe.
4. Read [research/review.md](research/review.md) for the critic decisions and outstanding live gates.

From this directory in PowerShell, reproduce the local probes with Python already installed:

```powershell
py -I -B -X utf8 research/probes/test_offline.py
py -I -B -X utf8 research/probes/guest_workload.py --scratch research/probes --workers 1 --repeats 3
```

These tests do not require account access. To repeat the separate network probe against Google's **public** discovery document:

```powershell
py -I -B -X utf8 research/probes/discovery.py
```

The test scripts use only Python's standard library and do not read live account config. The pinned upstream CLI passed native Windows help/version, not authenticated usage or SSH. See [the exact reproduction](research/provider-wiring.md#1-reproduce-the-two-no-auth-probes) for its workspace-local installation. The next implementation gate is persistent Windows state: Known Folder resolution, ACL and filesystem checks at use, and SQLite sidecar safety. Authenticated consumer reads follow. Automatic allocation, stop and live comparison remain gated on safe cleanup. Operator-managed smoke is a separately authorized option, not equivalent verification. Do not pass credentials to these probes.
