// Worker unit tests for build 4 (SPEC-0.10.1-b4 pairing liveness; research/review-b3.md m3, n1). See harness.mjs.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { newLease, dial, resume, pair, cut, closeFrom, bin, sleep, shutdown } from "./harness.mjs";

after(shutdown);

const CAP = { "x-dbr-caps": "ready" };
const sizes = (ws, from = 0) => ws.out.slice(from).map((m) => (typeof m === "string" ? m : m.byteLength));

async function capLeg(L, ctx) {
  return (await dial(L, ctx, "c", CAP)).ws;
}

async function pcLeg(L, ctx) {
  const P = (await dial(L, ctx, "p")).ws;
  const sid = P.out.find((m) => typeof m === "string" && m.startsWith("sid:")).slice(4);
  return { P, sid };
}

test("build 4: ready on time: the PC's held bytes are flushed in order, then frames flow as usual", async () => {
  const { L, ctx } = await newLease({ env: { READY_MS: "2000" } });
  const C = await capLeg(L, ctx);
  const { P, sid } = await pcLeg(L, ctx);
  assert.equal(L.att(C).rc, 1);
  assert.deepEqual(P.texts().slice(1), ["win:6291456", "park:45000", "paired"], "the PC is told at once: no round trip added");
  assert.deepEqual(C.texts().filter((m) => !m.startsWith("pg:")), [`sid:${sid}`, "win:6291456", "park:45000", "go"]);
  assert.match(C.texts()[3], /^pg:[0-9a-f]{8}$/, "a pairing generation before go (cap legs only)");
  L.webSocketMessage(P, bin(100));
  L.webSocketMessage(P, bin(200));
  L.webSocketMessage(P, "x.fin:300");
  assert.equal(C.out.length, 5, "held until the container leg proves alive");
  assert.equal((await L.status({ admin: true })).ready_pending, 1);
  L.webSocketMessage(C, "ready");
  assert.deepEqual(sizes(C, 5), [100, 200, "x.fin:300"]);
  assert.equal(P.out.length, 4, "\"ready\" is not forwarded to the PC");
  L.webSocketMessage(P, bin(50));
  L.webSocketMessage(C, bin(70));
  assert.deepEqual(sizes(C, 8), [50]);
  assert.deepEqual(sizes(P, 4), [70]);
  const st = await L.status({ admin: true });
  assert.equal(st.ready_ok, 1);
  assert.equal(st.ready_timeouts, 0);
  assert.equal(st.repairs, 0);
  assert.equal(st.ready_pending, 0);
});

test("build 4: any first frame from the container leg proves it alive (a refused target's x.fin:0)", async () => {
  const { L, ctx } = await newLease({ env: { READY_MS: "2000" } });
  const C = await capLeg(L, ctx);
  const { P } = await pcLeg(L, ctx);
  L.webSocketMessage(P, bin(10));
  L.webSocketMessage(C, "x.fin:0");
  assert.deepEqual(sizes(C, 5), [10]);
  assert.equal(P.last(), "x.fin:0");
});

test("build 4: ready timeout: 4007 for the dead leg, re-pair to the next idle leg, held bytes replayed exactly", async () => {
  const { L, ctx } = await newLease({ env: { READY_MS: "60" } });
  const C1 = await capLeg(L, ctx);
  const C2 = await capLeg(L, ctx); // the newest: the PC is offered this one, which is dead at the edge
  const { P, sid } = await pcLeg(L, ctx);
  assert.equal(C2.last(), "go");
  assert.equal(C1.out.length, 0);
  L.webSocketMessage(P, bin(5));
  L.webSocketMessage(P, bin(7));
  await sleep(100);
  assert.deepEqual(C2.closed, [4007, "no ready"]);
  assert.deepEqual(C1.texts().filter((m) => !m.startsWith("pg:")), [`sid:${sid}`, "win:6291456", "park:45000", "go"], "the same sid on the next leg");
  const pg1 = C1.texts()[3].slice(3);
  const pg2 = C2.texts()[3].slice(3);
  assert.notEqual(pg1, pg2, "a new pairing generation");
  L.webSocketMessage(P, bin(9)); // still held while the new leg proves itself
  L.webSocketMessage(C1, "ready");
  assert.deepEqual(sizes(C1, 5), [5, 7, 9], "replayed from offset 0, in order, once");
  L.webSocketMessage(C1, bin(3));
  assert.deepEqual(sizes(P, 4), [3], "the PC saw nothing of the re-pair");
  const st = await L.status({ admin: true });
  assert.equal(st.ready_timeouts, 1);
  assert.equal(st.repairs, 1);
  assert.equal(st.active_sessions, 1);
  assert.equal(st.parks, 0);
  // the dead leg's late close changes nothing
  closeFrom(L, C2, 1006);
  assert.equal(L.sess.get(sid).c, C1);
  // the leg the session moved away from can never resume into it (it would displace C1): 404, final for ws-dial
  assert.equal((await resume(L, ctx, "c", sid, 0)).status, 404, "no pairing generation");
  const stale = await dial(L, ctx, "c", { "x-dbr-resume": sid, "x-dbr-rx": "0", "x-dbr-pg": pg2 });
  assert.equal(stale.status, 404, "the old generation");
  assert.equal((await L.status({ admin: true })).superseded_resumes, 2);
  // C1 itself, cut later, resumes with its generation, which the resumed leg carries on
  cut(L, C1);
  const back = await dial(L, ctx, "c", { "x-dbr-resume": sid, "x-dbr-rx": "3", "x-dbr-pg": pg1 });
  assert.equal(back.status, 101);
  assert.equal(L.att(back.ws).pg, pg1);
});

test("build 4: a pending container leg that closes is replaced at once; a no-cap leg pairs as build 3", async () => {
  const { L, ctx } = await newLease({ env: { READY_MS: "5000" } });
  const C0 = (await dial(L, ctx, "c")).ws; // no cap (ws-dial build 3 or 0.0.2-rdv)
  const C1 = await capLeg(L, ctx);
  const { P } = await pcLeg(L, ctx);
  L.webSocketMessage(P, bin(11));
  cut(L, C1); // the edge reports the pending leg gone
  assert.deepEqual(C0.texts().slice(0, 4).map((m) => m.split(":")[0]), ["sid", "win", "park", "go"], "no pg for a no-cap leg");
  assert.deepEqual(sizes(C0, 4), [11], "a leg without the cap cannot prove itself: flushed at once");
  const st = await L.status({ admin: true });
  assert.equal(st.repairs, 1);
  assert.equal(st.ready_timeouts, 0);
  assert.equal(st.ready_pending, 0);
});

test("build 4: legs without the cap keep build 3's pairing exactly; READY_MS=0 turns the check off", async () => {
  for (const [envx, caps] of [[{}, {}], [{ READY_MS: "0" }, CAP]]) {
    const { L, ctx } = await newLease({ env: envx });
    const C = (await dial(L, ctx, "c", caps)).ws;
    const { P } = await pcLeg(L, ctx);
    L.webSocketMessage(P, bin(42));
    assert.deepEqual(sizes(C, 4), [42], JSON.stringify(envx));
    assert.equal((await L.status({ admin: true })).ready_pending, 0);
    assert.equal(L.cfg.readyMs, envx.READY_MS === "0" ? 0 : 3000);
  }
});

test("build 4: tries exhausted: wait for a new leg (then ready); no new leg within CLIENT_WAIT_MS: 1013", async () => {
  {
    const { L, ctx } = await newLease({ env: { READY_MS: "40", READY_TRIES: "2", CLIENT_WAIT_MS: "400" } });
    const C1 = await capLeg(L, ctx);
    const C2 = await capLeg(L, ctx);
    const C3 = await capLeg(L, ctx); // three idle legs, but only two tries
    const { P } = await pcLeg(L, ctx);
    L.webSocketMessage(P, bin(8));
    await sleep(140);
    assert.deepEqual(C3.closed, [4007, "no ready"]);
    assert.deepEqual(C2.closed, [4007, "no ready"]);
    assert.equal(C1.out.length, 0, "the try limit is respected");
    const C4 = await capLeg(L, ctx); // a freshly dialed leg (ws-dial refilled its pool)
    assert.equal(C4.last(), "go");
    L.webSocketMessage(C4, "ready");
    assert.deepEqual(sizes(C4, 5), [8]);
    const st = await L.status({ admin: true });
    assert.equal(st.ready_timeouts, 2);
    assert.equal(st.repairs, 2);
  }
  {
    const { L, ctx } = await newLease({ env: { READY_MS: "30", READY_TRIES: "1", CLIENT_WAIT_MS: "120" } });
    await capLeg(L, ctx);
    const { P, sid } = await pcLeg(L, ctx);
    await sleep(250);
    assert.deepEqual(P.closed, [1013, "no container leg"]);
    assert.equal(L.sess.has(sid), false);
    assert.equal((await L.status({ admin: true })).ready_pending, 0);
  }
});

test("build 4: the PC leg dies while pending: held bytes are dropped (the PC replays), the session parks", async () => {
  const { L, ctx } = await newLease({ env: { READY_MS: "2000" } });
  const C = await capLeg(L, ctx);
  const { P, sid } = await pcLeg(L, ctx);
  L.webSocketMessage(P, bin(100));
  cut(L, P);
  const S = L.sess.get(sid);
  assert.equal(S.pend, null);
  assert.ok(S.parked);
  assert.equal(C.last(), "hold");
  const P2 = (await resume(L, ctx, "p", sid, 0)).ws;
  assert.equal(C.last(), "resume:0");
  L.webSocketMessage(C, "x.rx:0");
  assert.equal(P2.last(), "x.rx:0");
});

test("build 4 (review-b3 m3): a finished session whose last leg dies while draining ends at once, not parked", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "45000" } });
  const a = await pair(L, ctx);
  a.P.bufferedAmount = 1000; // the PC's last frames are still queued
  closeFrom(L, a.C, 1000, "done"); // ws-dial ended (target gone): drain, then 1000 to the PC
  assert.equal(a.P.closed, null);
  cut(L, a.P); // the PC was killed meanwhile
  const st = await L.status({ admin: true });
  assert.equal(L.sess.has(a.sid), false);
  assert.equal(st.parked_sessions, 0);
  assert.equal(st.parks, 0);
  assert.equal(st.done_drain_lost, 1);
  assert.equal((await resume(L, ctx, "p", a.sid, 0)).status, 410);
});

test("build 4 (review-b3 n1): give-ups while parked are counted apart (abandon_while_parked)", async () => {
  const { L, ctx } = await newLease({ env: { PARK_MS: "45000" } });
  const a = await pair(L, ctx);
  cut(L, a.P);
  closeFrom(L, a.C, 1000, "done");
  const b = await pair(L, ctx);
  cut(L, b.P);
  L.webSocketMessage(b.C, "x.abort");
  const st = await L.status({ admin: true });
  assert.equal(st.clean_end_while_parked, 2);
  assert.equal(st.abandon_while_parked, 1);
});
