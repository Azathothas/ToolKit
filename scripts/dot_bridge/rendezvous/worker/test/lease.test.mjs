// Worker unit tests (SPEC-0.10.1 §2-§4, build 2): the real Lease class with fake sockets. See harness.mjs.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import {
  Lease, worker, makeCtx, newLease, wake, dial, resume, pair, cut, closeFrom, bin, sleep, shutdown, env, MINT_KEY, TOK,
} from "./harness.mjs";

after(shutdown);

const texts = (ws) => ws.texts();
const MiB = 1 << 20;

test("healthz shows the build marker", async () => {
  const r = await worker.fetch({ url: "https://h/healthz", headers: { get: () => null } }, env());
  assert.equal(r.body, "dbr-rendezvous 0.10.1 build 4\n");
});

test("fresh pairing: signed 48-hex sid, the lease window, the park deadline", async () => {
  const { L, ctx } = await newLease({ maxClients: 16 });
  const { C, P, sid } = await pair(L, ctx);
  assert.match(sid, /^[0-9a-f]{48}$/);
  assert.equal(await L.sidValid(sid), true);
  assert.deepEqual(texts(C), [`sid:${sid}`, "win:3145728", "park:45000", "go"]);
  assert.deepEqual(texts(P), [`sid:${sid}`, "win:3145728", "park:45000", "paired"]);
  // a sid is bound to its object (lease): the same random part with another object's tag is refused
  const other = await newLease({ id: "f".repeat(64) });
  assert.equal(await other.L.sidValid(sid), false);
  assert.equal(await L.sidValid(sid.slice(0, 47) + (sid[47] === "0" ? "1" : "0")), false);
});

test("fixed window per lease: every session gets the same W and the sum stays within the budget", async () => {
  const { L, ctx } = await newLease({ maxClients: 16, maxLegs: 32 });
  for (let i = 0; i < 16; i++) await pair(L, ctx);
  const st = await L.status({ admin: true });
  assert.equal(st.window_bytes, 3 * MiB);
  assert.equal(st.active_sessions, 16);
  assert.equal(st.window_committed, 48 * MiB);
  assert.ok(st.window_committed <= st.buffer_budget);
  const old = await newLease({ maxClients: 4, noWin: true }); // a record minted before build 2
  assert.equal(old.L.leaseWin(), 8 * MiB);
});

// C1: the survivor's x.rx for resume #1 arrives while the session is parked again.
test("gate: a cut during the resume handshake (x.rx arrives while parked) does not stick", async () => {
  for (const order of ["late", "early"]) {
    const { L, ctx } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    cut(L, P);
    assert.equal(C.last(), "hold");
    const P1 = (await resume(L, ctx, "p", sid, 0)).ws;
    assert.equal(C.last(), "resume:0");
    cut(L, P1); // P1 dies before C's answer to resume #1 reaches the object
    let P2;
    if (order === "late") {
      L.webSocketMessage(C, "x.rx:0"); // answer #1 arrives while parked
      P2 = (await resume(L, ctx, "p", sid, 0)).ws;
    } else {
      P2 = (await resume(L, ctx, "p", sid, 0)).ws;
      L.webSocketMessage(C, "x.rx:0"); // answer #1 arrives after the second reattach: dropped, still gated
    }
    L.webSocketMessage(C, bin(7)); // stale: before answer #2
    L.webSocketMessage(C, "x.rx:0"); // answer #2 opens the gate
    L.webSocketMessage(C, bin(100));
    L.webSocketMessage(C, "x.ack:0");
    assert.deepEqual(texts(P2).slice(3), ["resumed", "x.rx:0", "<bin 100>", "x.ack:0"], order);
    assert.equal(L.gate.get(C) || 0, 0);
  }
});

test("gate: repeated quick cuts of the resumed leg, then data flows", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, P);
  let answers = 0;
  for (let i = 0; i < 5; i++) {
    const Pi = (await resume(L, ctx, "p", sid, 0)).ws;
    if (i % 2) {
      L.webSocketMessage(C, "x.rx:0"); // some answers arrive before the next cut, some after
      answers++;
    }
    cut(L, Pi);
  }
  while (answers < 5) {
    L.webSocketMessage(C, "x.rx:0");
    answers++;
  }
  const P6 = (await resume(L, ctx, "p", sid, 0)).ws;
  L.webSocketMessage(C, "x.rx:0");
  L.webSocketMessage(C, bin(10));
  assert.deepEqual(texts(P6).slice(3), ["resumed", "x.rx:0", "<bin 10>"]);
});

test("gate: both legs dead, the second reattacher dies before the first one's x.rx", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, C);
  cut(L, P);
  const C1 = (await resume(L, ctx, "c", sid, 5)).ws;
  assert.deepEqual(texts(C1).slice(3), ["hold"]);
  const P1 = (await resume(L, ctx, "p", sid, 9)).ws;
  assert.equal(P1.last(), "resume:5");
  assert.equal(C1.last(), "resume:9");
  cut(L, P1); // before C1's x.rx
  L.webSocketMessage(C1, "x.rx:9"); // arrives while parked: counted, dropped
  const P2 = (await resume(L, ctx, "p", sid, 9)).ws;
  assert.equal(P2.last(), "resumed");
  assert.equal(C1.last(), "resume:9");
  L.webSocketMessage(C1, "x.rx:9");
  L.webSocketMessage(C1, bin(3));
  assert.deepEqual(texts(P2).slice(3), ["resumed", "x.rx:9", "<bin 3>"]);
});

test("gate count survives hibernation (it rides in the attachment)", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, P);
  const P1 = (await resume(L, ctx, "p", sid, 0)).ws;
  const L2 = wake(ctx); // the object slept before C's answer arrived
  L2.webSocketMessage(C, bin(9)); // stale: must still be dropped
  L2.webSocketMessage(C, "x.rx:0");
  L2.webSocketMessage(C, bin(4));
  assert.deepEqual(texts(P1).slice(3), ["resumed", "x.rx:0", "<bin 4>"]);
});

// C2 / security C1: the lease-idle alarm while the only session is parked, ttl_s > lease_idle_s.
test("alarm during a park on a lease older than lease_idle_s keeps the lease", async () => {
  const { L, ctx } = await newLease({ ttlMs: 3 * 3600e3, leaseIdleMs: 60000 });
  L.rec.lastUse = L.rec.created = Date.now() - 2 * 3600e3; // no pair ended for two hours
  const { C, P, sid } = await pair(L, ctx);
  L.rec.lastUse = Date.now() - 2 * 3600e3; // pairing touched it; pretend the session is old
  cut(L, P);
  assert.ok(Date.now() - L.rec.lastUse < 5000, "park() touched the lease");
  L.rec.lastUse = Date.now() - 2 * 3600e3; // even with a stale stamp the parked session counts as activity
  await L.alarm();
  assert.ok(L.rec, "lease kept");
  assert.equal(C.closed, null);
  assert.ok(ctx.alarm && ctx.alarm - Date.now() <= 120000 + 1000, "next check scheduled while parked");
  const r = await resume(L, ctx, "p", sid, 0);
  assert.equal(r.status, 101);
  // with no session at all the idle lease is wiped as before
  const idle = await newLease({ ttlMs: 3 * 3600e3, leaseIdleMs: 60000 });
  idle.L.rec.lastUse = Date.now() - 2 * 3600e3;
  await idle.L.alarm();
  assert.equal(idle.L.rec, null);
});

// Security M2: reaping after a hibernation wake.
test("idle reap after a hibernation wake closes a protocol-3 pair with 4005", async () => {
  const { L, ctx } = await newLease({ pairIdleMs: 10000 });
  const { C, P } = await pair(L, ctx);
  const old = Date.now() - 60000;
  for (const ws of [C, P]) ws.serializeAttachment({ ...ws.deserializeAttachment(), t0: old, last: old, lu: old });
  const L2 = wake(ctx); // the reaping alarm wakes the object
  await L2.alarm();
  assert.deepEqual(C.closed, [4005, "idle"]);
  assert.deepEqual(P.closed, [4005, "idle"]);
  assert.equal(L2.sess.size, 0);
  const st = await L2.status({ admin: true });
  assert.equal(st.idle_pair_closes, 1);
});

test("silent-PC reap after a hibernation wake parks the session (4001)", async () => {
  const { L, ctx } = await newLease({ pairIdleMs: 600000 });
  const { C, P } = await pair(L, ctx);
  const old = Date.now() - 200000;
  P.serializeAttachment({ ...P.deserializeAttachment(), t0: old, lu: old });
  P.autoTs = old; // heartbeats stopped 200 s ago
  const L2 = wake(ctx);
  await L2.alarm();
  assert.deepEqual(P.closed, [4001, "pc leg silent"]);
  assert.equal(C.last(), "hold");
  // a heartbeating PC is kept
  const k = await newLease();
  const k2 = await pair(k.L, k.ctx);
  k2.P.autoTs = Date.now() - 5000;
  await wake(k.ctx).alarm();
  assert.equal(k2.P.closed, null);
});

// m1: wake rebuild with retired or closing sockets.
test("wake rebuild: a finished session is not re-parked, a displaced leg is never re-linked", async () => {
  {
    const { L, ctx } = await newLease();
    const { C, P } = await pair(L, ctx);
    closeFrom(L, C, 1000, "done"); // C finished: P is drained and closed 1000 (echo pending)
    await sleep(5);
    assert.deepEqual(P.closed, [1000, "peer done"]);
    P.readyState = 1; // still listed by a fresh instance before the close completes
    const L2 = wake(ctx);
    L2.webSocketMessage(P, "x.ack:5");
    assert.equal(L2.sess.size, 0);
    assert.notEqual(P.last(), "hold");
  }
  {
    const { L, ctx } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    const P1 = (await resume(L, ctx, "p", sid, 0)).ws; // old P silent: displaced (4006)
    assert.deepEqual(P.closed, [4006, "displaced"]);
    L.webSocketMessage(C, "x.rx:0");
    ctx.socks.splice(ctx.socks.indexOf(P), 1);
    ctx.socks.push(P); // listing order: old after new
    P.readyState = 1;
    const L2 = wake(ctx);
    L2.webSocketMessage(C, bin(10));
    assert.ok(!texts(P).includes("<bin 10>"));
    assert.equal(P1.last(), "<bin 10>");
  }
});

test("a clean 1000 seen only after a wake rebuild still ends the session cleanly", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  C.readyState = 2; // closing: a fresh instance does not list it as open
  const L2 = wake(ctx);
  L2.map();
  assert.equal(P.last(), "hold");
  closeFrom(L2, C, 1000, "done");
  await sleep(5);
  assert.deepEqual(P.closed, [1000, "peer done"]);
  const r = await resume(L2, ctx, "c", sid, 0);
  assert.equal(r.status, 410);
});

// Security M3: a fresh object (deploy or reset) accepts an authentic unknown sid as a both-legs-dead park.
test("signed sid: sessions resume through an object reset", async () => {
  const { L, ctx, env: e } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  // reset: every socket is gone, the instance is new; storage (the lease record) remains
  for (const ws of [C, P]) ws.readyState = 3;
  ctx.socks.length = 0;
  const L2 = new Lease(ctx, e);
  const c1 = await resume(L2, ctx, "c", sid, 100);
  assert.equal(c1.status, 101);
  assert.deepEqual(texts(c1.ws), [`sid:${sid}`, "win:6291456", "park:45000", "hold"]);
  const p1 = await resume(L2, ctx, "p", sid, 200);
  assert.deepEqual(texts(p1.ws), [`sid:${sid}`, "win:6291456", "park:45000", "resume:100"]);
  assert.equal(c1.ws.last(), "resume:200");
  L2.webSocketMessage(c1.ws, bin(5)); // stale until its x.rx
  L2.webSocketMessage(c1.ws, "x.rx:200");
  L2.webSocketMessage(p1.ws, "x.rx:100");
  L2.webSocketMessage(c1.ws, bin(6));
  assert.deepEqual(texts(p1.ws).slice(4), ["x.rx:200", "<bin 6>"]);
  assert.equal(c1.ws.last(), "x.rx:100");
  const st = await L2.status({ admin: true });
  assert.equal(st.resurrected_sessions, 1);
  // forged and foreign sids are refused
  assert.equal((await resume(L2, ctx, "p", "ab".repeat(24), 0)).status, 404);
  const B = await newLease({ id: "e".repeat(64) });
  const pb = await pair(B.L, B.ctx);
  assert.equal((await resume(L2, ctx, "p", pb.sid, 0)).status, 404);
  assert.equal((await resume(L2, ctx, "p", sid.slice(0, 32), 0)).status, 404); // a build-1 style 32-hex sid
});

test("ended sessions are remembered: 404 after expiry, 410 after a clean end, no resurrection", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "60" } });
  const a = await pair(L, ctx);
  cut(L, a.P);
  await sleep(120);
  assert.deepEqual(a.C.closed, [4002, "session lost"]);
  assert.equal((await resume(L, ctx, "p", a.sid, 0)).status, 404);
  const b = await pair(L, ctx);
  closeFrom(L, b.C, 1000, "done");
  await sleep(5);
  assert.equal((await resume(L, ctx, "p", b.sid, 0)).status, 410);
  assert.equal((await resume(L, ctx, "c", b.sid, 0)).status, 410);
  assert.equal(L.t3.resurrected, 0);
});

test("parked sessions are capped at max_clients per lease (the oldest expires)", async () => {
  const { L, ctx } = await newLease({ maxClients: 2, maxLegs: 8 });
  const s = [];
  for (let i = 0; i < 3; i++) {
    const x = await pair(L, ctx); // a parked session frees its PC slot, so a new pair can form
    s.push(x);
    cut(L, x.P);
    await sleep(2);
  }
  assert.deepEqual(s[0].C.closed, [4002, "session lost"]);
  assert.equal(s[1].C.closed, null);
  assert.equal(s[2].C.closed, null);
  const st = await L.status({ admin: true });
  assert.equal(st.parked_sessions, 2);
  assert.equal(st.park_cap_expiries, 1);
});

test("an endpoint that gives up (4004): the peer is closed 4004 at once, a resume gets 404", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  closeFrom(L, C, 4004, "endpoint gave up");
  assert.deepEqual(P.closed, [4004, "peer gave up"]);
  assert.equal(L.sess.size, 0);
  assert.equal((await resume(L, ctx, "p", sid, 0)).status, 404);
  // also while parked: the holder is told at once
  const b = await pair(L, ctx);
  cut(L, b.P);
  closeFrom(L, b.C, 4004, "endpoint gave up");
  assert.equal(L.sess.size, 0);
});

test("x.abort ends the session at once, also from a gated or holding leg", async () => {
  const { L, ctx } = await newLease();
  const a = await pair(L, ctx);
  L.webSocketMessage(a.C, "x.abort");
  assert.deepEqual(a.P.closed, [4004, "peer gave up"]);
  assert.deepEqual(a.C.closed, [4004, "gave up"]);
  assert.equal((await resume(L, ctx, "c", a.sid, 0)).status, 404);
  const b = await pair(L, ctx);
  cut(L, b.P);
  const P1 = (await resume(L, ctx, "p", b.sid, 0)).ws; // C is gated until its x.rx
  L.webSocketMessage(b.C, "x.abort");
  assert.deepEqual(P1.closed, [4004, "peer gave up"]);
  const c = await pair(L, ctx);
  cut(L, c.P);
  L.webSocketMessage(c.C, "x.abort"); // holding: no peer to tell, the session is gone
  assert.equal(L.sess.has(c.sid), false);
  assert.equal(L.t3.abandons, 3);
});

test("resume refusals: 409 healthy, 400 bad rx, displaced 4006 when silent", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  L.webSocketMessage(P, "x.ack:1"); // heard just now
  assert.equal((await resume(L, ctx, "p", sid, 0)).status, 409);
  assert.equal((await resume(L, ctx, "p", sid, "x")).status, 400);
  L.lastIn.set(P, Date.now() - 5000);
  const r = await resume(L, ctx, "p", sid, 0);
  assert.equal(r.status, 101);
  assert.deepEqual(P.closed, [4006, "displaced"]);
  assert.equal(C.last(), "resume:0");
  // a leg whose queue is draining right now is healthy even if it has not sent anything
  const b = await pair(L, ctx);
  L.lastIn.set(b.P, Date.now() - 5000);
  L.wdSt.set(b.P, { drained: 10, at: Date.now() });
  assert.equal((await resume(L, ctx, "p", b.sid, 0)).status, 409);
});

test("protocol-3 backstop: above the budget the largest queue is dropped; protocol 2 is not affected", async () => {
  const { L, ctx } = await newLease({ maxClients: 8, maxLegs: 16 });
  const a = await pair(L, ctx);
  const b = await pair(L, ctx);
  a.P.bufferedAmount = 5 * MiB; // within W (6 MiB)
  b.P.bufferedAmount = 6 * MiB;
  L.webSocketMessage(a.C, bin(10));
  assert.equal(a.P.closed, null);
  L.cfg.maxBuffered = 10 * MiB; // a smaller budget so the two queues exceed it
  L.webSocketMessage(a.C, bin(10));
  assert.deepEqual(b.P.closed, [1013, "relay memory"]);
  assert.equal(a.P.closed, null);
  assert.equal(b.C.last(), "hold");
  // protocol 2: a pair with 5 MiB queued is not cut by protocol-3 queues (m5)
  L.cfg.maxBuffered = 48 * MiB;
  a.P.bufferedAmount = 30 * MiB;
  const c2 = (await dial(L, ctx, "c", { "x-dbr-proto": "2" })).ws;
  const p2 = (await dial(L, ctx, "p", { "x-dbr-proto": "2" })).ws;
  c2.bufferedAmount = 0;
  p2.bufferedAmount = 5 * MiB;
  L.webSocketMessage(c2, bin(10));
  assert.equal(p2.closed, null);
  assert.ok(texts(c2).includes("go"));
});

test("a sender overrunning its window is cut (1013) and parked", async () => {
  const { L, ctx } = await newLease({ maxClients: 8 });
  const a = await pair(L, ctx);
  a.P.bufferedAmount = 6 * MiB + MiB + 1;
  L.webSocketMessage(a.C, bin(10));
  assert.deepEqual(a.C.closed, [1013, "relay backpressure"]);
  assert.equal(a.P.last(), "hold");
});

test("protocol mismatch fails fast (412); data before pairing is refused (1008)", async () => {
  const { L, ctx } = await newLease();
  await dial(L, ctx, "c", { "x-dbr-proto": "2" });
  const r = await dial(L, ctx, "p");
  assert.equal(r.status, 412);
  const v2 = await dial(L, ctx, "p", { "x-dbr-proto": "2" });
  assert.equal(v2.status, 101);
  const L3 = await newLease();
  const w = await dial(L3.L, L3.ctx, "p"); // waits for a container leg
  L3.L.webSocketMessage(w.ws, bin(4));
  assert.deepEqual(w.ws.closed, [1008, "data before pairing"]);
});

test("stall watchdog parks a leg whose queue does not drain", async () => {
  const { L, ctx } = await newLease({ env: { STALL_MS: "50" } });
  const a = await pair(L, ctx);
  a.P.bufferedAmount = 1000;
  L.webSocketMessage(a.C, bin(1000));
  await sleep(2300);
  assert.deepEqual(a.P.closed, [4001, "stalled"]);
  assert.equal(a.C.last(), "hold");
  assert.equal(L.t3.stalls, 1);
});

test("park deadline: 4002 to the survivor; status counters", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "50" } });
  const a = await pair(L, ctx);
  cut(L, a.P);
  await sleep(100);
  assert.deepEqual(a.C.closed, [4002, "session lost"]);
  const st = await L.status({ admin: true });
  assert.equal(st.park_expiries, 1);
  assert.equal(st.parks, 1);
  assert.equal(st.build, "0.10.1 build 4");
});

test("revoke closes protocol-3 legs with 1001 and a 'lease' reason (final for endpoints)", async () => {
  const { L, ctx } = await newLease();
  const a = await pair(L, ctx);
  await L.revoke({ admin: true });
  assert.deepEqual(a.C.closed, [1001, "lease revoked"]);
  assert.deepEqual(a.P.closed, [1001, "lease revoked"]);
});

test("protocol 2 pairing is unchanged (credits, go, paired)", async () => {
  const { L, ctx } = await newLease();
  const c = (await dial(L, ctx, "c", { "x-dbr-proto": "2" })).ws;
  const p = (await dial(L, ctx, "p", { "x-dbr-proto": "2" })).ws;
  assert.deepEqual(texts(c), ["credit:+4194304", "go"]);
  assert.deepEqual(texts(p), ["credit:+4194304", "paired"]);
});

test("a stub failure on an upgrade is a 503 (retried once when retryable), never an uncaught 500", async () => {
  const MINT = "k".repeat(64);
  const { createHmac } = await import("node:crypto");
  // a valid signed handle: the Worker checks it before it touches the object
  const id = "a".repeat(32);
  const exp36 = (Math.floor(Date.now() / 1000) + 600).toString(36);
  const derived = createHmac("sha256", MINT).update("dbr-rendezvous lease handle v1").digest();
  const sig = createHmac("sha256", derived).update(`${id}.${exp36}`).digest("hex").slice(0, 32);
  let calls = 0;
  const stub = { fetch: async () => { calls++; const e = new Error("overloaded"); e.retryable = calls === 1; throw e; } };
  const env2 = { MINT_KEY: MINT, LEASE: { idFromName: () => "x", get: () => stub } };
  const h = new Map(Object.entries({ "x-dbr-token": TOK.p, upgrade: "websocket" }));
  const r = await worker.fetch({ url: `https://h/v1/p/${id}.${exp36}.${sig}`, method: "GET", headers: { get: (k) => h.get(k) ?? null } }, env2);
  assert.equal(r.status, 503);
  assert.equal(calls, 2);
});

// ---- build 3 (SPEC-0.10.1-b3 §2): a parked session whose survivor ends it cleanly ends at once

test("build 3: parked, then the survivor closes 1000 (target gone): ended at once, timer cleared, counted, no 4002", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "80" } });
  const a = await pair(L, ctx);
  cut(L, a.P); // ssh killed the PC client: its leg dropped without a close frame
  assert.equal(a.C.last(), "hold");
  const S = L.sess.get(a.sid);
  assert.ok(S.parked && S.timer, "parked with a deadline timer");
  closeFrom(L, a.C, 1000, "done"); // ws-dial build 3: its target is gone, it closes 1000
  assert.equal(L.sess.has(a.sid), false, "session ended at once");
  assert.equal(S.timer, null, "park timer cleared");
  await sleep(150); // past the park deadline: nothing expires
  const st = await L.status({ admin: true });
  assert.equal(st.clean_end_while_parked, 1);
  assert.equal(st.park_expiries, 0);
  assert.equal(st.parked_sessions, 0);
  assert.equal(st.active_sessions, 0);
  assert.equal(L.wdTimer, null);
  // a late resume of the PC (if it was only cut, not killed) learns the session ended cleanly
  assert.equal((await resume(L, ctx, "p", a.sid, 0)).status, 410);
});

test("build 3: parked, then the survivor gives up (x.abort): ended at once, timer cleared, counted, resume 404", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "80" } });
  const a = await pair(L, ctx);
  cut(L, a.P);
  const S = L.sess.get(a.sid);
  L.webSocketMessage(a.C, "x.abort");
  assert.equal(L.sess.has(a.sid), false);
  assert.equal(S.timer, null);
  assert.deepEqual(a.C.closed, [4004, "gave up"]);
  await sleep(150);
  const st = await L.status({ admin: true });
  assert.equal(st.clean_end_while_parked, 1);
  assert.equal(st.park_expiries, 0);
  assert.equal((await resume(L, ctx, "p", a.sid, 0)).status, 404);
  // a 4004 close (the give-up close without "x.abort") while parked is the same
  const b = await pair(L, ctx);
  cut(L, b.P);
  closeFrom(L, b.C, 4004, "endpoint gave up");
  assert.equal(L.sess.has(b.sid), false);
  assert.equal((await L.status({ admin: true })).clean_end_while_parked, 2);
});

test("build 3: a linked clean end and an abandon while linked are not counted; other parks still expire 4002", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "60" } });
  const a = await pair(L, ctx);
  closeFrom(L, a.C, 1000, "done"); // linked: the PC gets 1000 once drained, as in build 2
  assert.deepEqual(a.P.closed, [1000, "peer done"]);
  const b = await pair(L, ctx);
  L.webSocketMessage(b.C, "x.abort");
  assert.deepEqual(b.P.closed, [4004, "peer gave up"]);
  const c = await pair(L, ctx);
  cut(L, c.P); // the survivor stays silent: the park expires exactly as before
  await sleep(120);
  assert.deepEqual(c.C.closed, [4002, "session lost"]);
  const st = await L.status({ admin: true });
  assert.equal(st.clean_end_while_parked, 0);
  assert.equal(st.park_expiries, 1);
});

test("build 3: after a wake, a late clean close of the leg left out of the rebuild ends a park with no legs at once", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "45000" } });
  const a = await pair(L, ctx);
  a.P.readyState = 2; // the PC leg is closing while the object sleeps: the rebuild leaves it out
  const L2 = wake(ctx);
  L2.map();
  const S = L2.sess.get(a.sid);
  assert.ok(S && S.parked && S.c === a.C && !S.p);
  cut(L2, a.C); // the survivor is cut too: a park with no legs
  assert.ok(L2.sess.has(a.sid) && S.timer);
  closeFrom(L2, a.P, 1000, "done"); // the PC's clean close is seen only now
  assert.equal(L2.sess.has(a.sid), false, "ended at once");
  assert.equal(S.timer, null);
  assert.equal(L2.t3.cleanParked, 1);
  assert.equal((await resume(L2, ctx, "c", a.sid, 0)).status, 410);
});
