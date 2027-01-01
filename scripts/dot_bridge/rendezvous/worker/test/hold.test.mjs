import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { afterEach, test } from "node:test";
import { bin, cut, dial, newLease, pair, resume, shutdown, wake } from "./harness.mjs";

afterEach(shutdown);

for (const first of ["c", "p"]) {
  const other = first === "c" ? "p" : "c";
  test(`a relay wake between resumes preserves the offset offered by ${first}`, async () => {
    const { L, ctx, env } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    cut(L, C);
    cut(L, P);
    const a = (await resume(L, ctx, first, sid, 12)).ws;
    assert.equal(a.last(), "hold");
    shutdown(); // discard instance timers, retain the runtime's sockets and their attachments
    const next = wake(ctx, env);
    const b = (await resume(next, ctx, other, sid, 31)).ws;
    assert.equal(a.last(), "resume:31");
    assert.equal(b.last(), "resume:12");
    next.webSocketMessage(a, "x.rx:12");
    next.webSocketMessage(b, "x.rx:31");
    const byte = bin(1);
    next.webSocketMessage(a, byte);
    assert.equal(b.out.at(-1), byte);
  });
}

test("a wake cannot renew a held leg's original park deadline", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  const { L, ctx, env } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, C);
  cut(L, P);
  t.mock.timers.tick(44000);
  const a = (await resume(L, ctx, "p", sid, 0)).ws;
  assert.equal(a.last(), "hold");
  shutdown();
  t.mock.timers.tick(1001);
  const next = wake(ctx, env);
  assert.equal((await resume(next, ctx, "c", sid, 0)).status, 404);
  assert.deepEqual(a.closed, [4002, "session lost"]);
});

for (const first of ["c", "p"]) {
  const other = first === "c" ? "p" : "c";
  test(`fresh ${first} can pair across a relay wake without redialing`, async () => {
    const { L, ctx, env } = await newLease();
    const a = (await dial(L, ctx, first)).ws;
    shutdown();
    const next = wake(ctx, env);
    const b = (await dial(next, ctx, other)).ws;
    assert.equal(a.last(), first === "c" ? "go" : "paired");
    assert.equal(b.last(), other === "c" ? "go" : "paired");
    const byte = bin(1);
    next.webSocketMessage(a, byte);
    assert.equal(b.out.at(-1), byte);
  });

  test(`a missing ${other} expires the waiting resume for ${first}`, async (t) => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: Date.now() });
    const { L, ctx } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    cut(L, C);
    cut(L, P);
    const a = (await resume(L, ctx, first, sid, 0)).ws;
    assert.equal(a.last(), "hold");
    t.mock.timers.tick(44999);
    assert.equal(a.closed, null);
    t.mock.timers.tick(1);
    assert.deepEqual(a.closed, [4002, "session lost"]);
    assert.equal((await resume(L, ctx, other, sid, 0)).status, 404);
  });

  test(`a held ${first} disconnects before ${other} returns`, async () => {
    const { L, ctx } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    cut(L, C);
    cut(L, P);
    const a = (await resume(L, ctx, first, sid, 12)).ws;
    assert.equal(a.last(), "hold");
    cut(L, a);
    const b = (await resume(L, ctx, other, sid, 31)).ws;
    assert.equal(b.last(), "hold");
    const back = (await resume(L, ctx, first, sid, 13)).ws;
    assert.equal(b.last(), "resume:13");
    assert.equal(back.last(), "resume:31");
    L.webSocketMessage(b, "x.rx:31");
    L.webSocketMessage(back, "x.rx:13");
    const byte = bin(1);
    L.webSocketMessage(b, byte);
    assert.equal(back.out.at(-1), byte);
  });
}

test("simultaneous resumes link once and open both offset gates", async () => {
  const { L, ctx } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, C);
  cut(L, P);
  const replies = await Promise.all([resume(L, ctx, "c", sid, 1), resume(L, ctx, "p", sid, 2)]);
  assert.deepEqual(replies.map((r) => r.status), [101, 101]);
  const [c] = ctx.getWebSockets("c");
  const [p] = ctx.getWebSockets("p");
  assert.equal(c.last(), "resume:2");
  assert.equal(p.last(), "resume:1");
  assert.equal([c, p].filter((ws) => ws.out.includes("hold")).length, 1);
  L.webSocketMessage(c, "x.rx:1");
  L.webSocketMessage(p, "x.rx:2");
  const byte = bin(1);
  for (const [from, to] of [[c, p], [p, c]]) {
    L.webSocketMessage(from, byte);
    assert.equal(to.out.at(-1), byte);
  }
});

test("a fresh PC's 1013 deadline survives a wake", async (t) => {
  t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: Date.now() });
  const { L, ctx, env } = await newLease();
  const a = (await dial(L, ctx, "p")).ws;
  t.mock.timers.tick(29000);
  shutdown();
  const next = wake(ctx, env);
  await next.status({ admin: true });
  t.mock.timers.tick(999);
  assert.equal(a.closed, null);
  t.mock.timers.tick(1);
  assert.deepEqual(a.closed, [1013, "no container leg"]);
});

test("older protocols receive their original fresh controls in either arrival order", async () => {
  for (const version of ["1", "2"]) {
    for (const first of ["p", "c"]) {
      const { L, ctx } = await newLease();
      const hdr = { "x-dbr-proto": version };
      const other = first === "p" ? "c" : "p";
      const a = (await dial(L, ctx, first, hdr)).ws;
      assert.deepEqual(a.out, []);
      const b = (await dial(L, ctx, other, hdr)).ws;
      const credits = version === "2" ? ["credit:+4194304"] : [];
      assert.deepEqual(a.out, [...credits, first === "c" ? "go" : "paired"]);
      assert.deepEqual(b.out, [...credits, other === "c" ? "go" : "paired"]);
      const byte = bin(1);
      L.webSocketMessage(a, byte);
      assert.equal(b.out.at(-1), byte);
    }
  }
});

for (const first of ["p", "c"]) {
  test(`a reset drops the held ${first} socket and the opposite role can wait first`, async () => {
    const { L, ctx, env } = await newLease();
    const { C, P, sid } = await pair(L, ctx);
    const other = first === "c" ? "p" : "c";
    cut(L, C);
    cut(L, P);
    const a = (await resume(L, ctx, first, sid, 4)).ws;
    assert.equal(a.last(), "hold");

    shutdown();
    for (const ws of ctx.socks) ws.readyState = 3;
    ctx.socks.length = 0;
    const next = wake(ctx, env);
    const b = (await resume(next, ctx, other, sid, 7)).ws;
    assert.equal(b.last(), "hold");
    const back = (await resume(next, ctx, first, sid, 4)).ws;
    assert.equal(back.last(), "resume:7");
    assert.equal(b.last(), "resume:4");
    next.webSocketMessage(b, "x.rx:7");
    next.webSocketMessage(back, "x.rx:4");
    const byte = bin(1);
    next.webSocketMessage(back, byte);
    assert.equal(b.out.at(-1), byte);
  });
}

test("a wake preserves the original deadline of a survivor that received hold", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  const { L, ctx, env } = await newLease();
  const { C, P, sid } = await pair(L, ctx);
  cut(L, C);
  assert.equal(P.last(), "hold");
  shutdown();
  t.mock.timers.tick(45001);
  const next = wake(ctx, env);
  assert.equal((await resume(next, ctx, "c", sid)).status, 404);
  assert.deepEqual(P.closed, [4002, "session lost"]);
});

test("a peer lost during its resume notification leaves one hold on the returning socket", async () => {
  const { L, ctx } = await newLease();
  const { C, sid } = await pair(L, ctx);
  // Displacing the old PC leg finds the container still attached. Its resume delivery fails.
  const send = C.send.bind(C);
  C.send = (frame) => {
    if (frame.startsWith("resume:")) {
      C.readyState = 3;
      throw new Error("closed");
    }
    send(frame);
  };
  const back = (await resume(L, ctx, "p", sid, 3)).ws;
  assert.deepEqual(back.out.slice(3), ["hold"]);
  const replacement = (await resume(L, ctx, "c", sid, 5)).ws;
  assert.equal(replacement.last(), "resume:3");
  assert.equal(back.last(), "resume:5");
});

test("the relay emits the guide's fresh and held PC transcripts", async () => {
  const guide = await readFile(new URL("../../../design/RELAY-PROTOCOL.md", import.meta.url), "utf8");
  const fresh = /^```pc-pair\n([\s\S]*?)\n```$/m.exec(guide)[1].split("\n");
  const held = /^```resume-wait\n([\s\S]*?)\n```$/m.exec(guide)[1].split("\n");
  assert.equal(fresh[0], "sid:<48 hex characters>");
  const { L, ctx } = await newLease({ maxClients: 16 });
  const { C, P, sid } = await pair(L, ctx);
  assert.deepEqual(P.out, [`sid:${sid}`, ...fresh.slice(1)]);
  cut(L, C);
  cut(L, P);
  const pc = (await resume(L, ctx, "p", sid, 0)).ws;
  await resume(L, ctx, "c", sid, 1);
  assert.deepEqual(pc.out, [...P.out.slice(0, 3), ...held]);
});
