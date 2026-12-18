# Compute rendezvous Worker

One Durable Object per lease pairs the guest's outbound WebSocket with an authenticated client. The default build supports resumable streams. The frozen 0.10.0 source and Wrangler configuration support protocol 2.

Run the local unit suite from this directory with Node.js. It stubs the Workers runtime and exercises the Worker source.

```sh
node --test --test-force-exit "test/*.test.mjs"
```

Use the Wrangler template for operator-specific settings. Keep account IDs, routes, hostnames and the mint secret outside the repository. Supply the secret via Wrangler's secret input. The template disables observability and sets `READY_MS` to 3000. Set it to 0 to disable the ready check.
