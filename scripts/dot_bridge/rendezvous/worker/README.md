# Compute rendezvous Worker

One Durable Object per lease pairs the guest's outbound WebSocket with an authenticated client. The default build supports resumable streams. The frozen 0.10.0 source and Wrangler configuration support protocol 2.

Run the local unit suite from this directory with Node.js. It stubs the Workers runtime and exercises the Worker source.

```sh
node --test --test-force-exit "test/*.test.mjs"
```

Use the Wrangler template for operator-specific settings. Keep account IDs, routes, hostnames and the mint secret outside the repository. Supply the secret via Wrangler's secret input. The template disables observability and sets `READY_MS` to 3000. Set it to 0 to disable the ready check.

From the repository root with the bridge environment active, run the client suites offline in PowerShell.

~~~powershell
Get-ChildItem Env:CLAUDE* | Remove-Item
$env:RDV_STATE_DIR = (New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid()))).FullName
Push-Location scripts/dot_bridge/rendezvous/tests
python -B -m unittest test_rdvlib test_rdvlib_b4
Pop-Location
Push-Location scripts/dot_bridge/cloud_worker/relay
go test -race ./...
Pop-Location
~~~

Run the operator client as `python -m dot_bridge.rendezvous.rdv`. RDV_STATE_DIR selects its DPAPI store and lease ledger.
