// Unit-test harness for the real worker/src/index.js (dbr-rendezvous 0.10.1): Node's own test runner, no network,
// no Cloudflare. Only the `cloudflare:workers` import is stubbed (stub-cloudflare.mjs); the Lease Durable Object
// is driven with fake hibernatable WebSockets, a fake storage with an alarm slot, and real (short) timers.
//
//   cd worker; node --test --test-force-exit test/
//
// Based on the correctness reviewer's throwaway harness (research/review-correctness.md, "How the evidence was
// gathered").
import { registerHooks } from "node:module";
import { createHash, webcrypto } from "node:crypto";

const STUB = new URL("./stub-cloudflare.mjs", import.meta.url).href;
const MAIN = new URL("../src/index.js", import.meta.url).href;
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") return { url: STUB, shortCircuit: true };
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === MAIN) return { ...nextLoad(url, context), format: "module" };
    return nextLoad(url, context);
  },
});

if (!globalThis.crypto) globalThis.crypto = webcrypto;
if (!crypto.subtle.timingSafeEqual) {
  crypto.subtle.timingSafeEqual = (a, b) => a.byteLength === b.byteLength && Buffer.compare(Buffer.from(a), Buffer.from(b)) === 0;
}

export class FakeWS {
  constructor(name) {
    this.name = name;
    this.out = [];
    this.readyState = 1;
    this.bufferedAmount = 0;
    this._att = null;
    this.closed = null;
    this.autoTs = null;
  }
  send(m) {
    if (this.readyState !== 1) throw new Error("closed");
    this.out.push(m);
  }
  close(code, reason) {
    if (this.readyState === 1) {
      this.readyState = 2;
      this.closed = [code, reason];
    }
  }
  serializeAttachment(a) {
    this._att = JSON.stringify(a);
  }
  deserializeAttachment() {
    return this._att ? JSON.parse(this._att) : null;
  }
  texts() {
    return this.out.map((m) => (typeof m === "string" ? m : `<bin ${m.byteLength}>`));
  }
  last() {
    const t = this.texts();
    return t[t.length - 1];
  }
}

let seq = 0;
globalThis.WebSocketPair = class {
  constructor() {
    const s = new FakeWS("srv" + ++seq);
    this[0] = { client: true, server: s };
    this[1] = s;
  }
};
globalThis.WebSocketRequestResponsePair = class {
  constructor(a, b) {
    this.a = a;
    this.b = b;
  }
};
// The runtime's Response accepts status 101 with a webSocket; Node's does not.
globalThis.Response = class {
  constructor(body, init = {}) {
    this.body = body;
    this.status = init.status || 200;
    this.webSocket = init.webSocket;
    this.headers = init.headers || {};
  }
};

const mod = await import(MAIN);
export const { Lease } = mod;
export const worker = mod.default;

export const MINT_KEY = "k".repeat(64);
export const TOK = { c: "dbr1c." + "A".repeat(43), p: "dbr1p." + "B".repeat(43) };
const hash = (s) => createHash("sha256").update(s).digest("hex");

export function makeCtx(id = "0".repeat(63) + "1") {
  const socks = [];
  const store = new Map();
  const ctx = {
    id: { toString: () => id },
    socks,
    alarm: null,
    acceptWebSocket(ws, tags) {
      ws.tags = tags;
      socks.push(ws);
    },
    getWebSockets(tag) {
      return socks.filter((w) => w.readyState !== 3 && (!tag || w.tags.includes(tag)));
    },
    setWebSocketAutoResponse() {},
    getWebSocketAutoResponseTimestamp(ws) {
      return ws.autoTs ? new Date(ws.autoTs) : null;
    },
    storage: {
      async get(k) {
        return store.get(k);
      },
      async put(k, v) {
        store.set(k, structuredClone(v));
      },
      async deleteAll() {
        store.clear();
      },
      async getAlarm() {
        return ctx.alarm;
      },
      async setAlarm(t) {
        ctx.alarm = t;
      },
      async deleteAlarm() {
        ctx.alarm = null;
      },
    },
    store,
  };
  return ctx;
}

const instances = new Set();

export function env(extra = {}) {
  return { MINT_KEY, PARK_MS: "45000", ...extra };
}

// A lease record as mint() writes it (window from the same formula).
export async function newLease(opts = {}) {
  const ctx = opts.ctx || makeCtx(opts.id);
  const e = env(opts.env);
  const L = new Lease(ctx, e);
  instances.add(L);
  const now = Date.now();
  const maxClients = opts.maxClients || 8;
  const rec = {
    c: hash(TOK.c),
    p: hash(TOK.p),
    created: now,
    expires: now + (opts.ttlMs || 600000),
    lastUse: now,
    maxLegs: opts.maxLegs || 16,
    maxClients,
    pairIdleMs: opts.pairIdleMs || 600000,
    leaseIdleMs: opts.leaseIdleMs || 600000,
  };
  if (!opts.noWin) rec.win = Math.max(1 << 20, Math.min(8 << 20, Math.floor((48 << 20) / maxClients)));
  await L.init(rec);
  return { L, ctx, env: e };
}

// A new instance on the same storage and sockets: what a hibernation wake looks like to the object.
export function wake(ctx, e = env()) {
  const L = new Lease(ctx, e);
  instances.add(L);
  return L;
}

export async function dial(L, ctx, kind, extra = {}) {
  const before = ctx.socks.length;
  const h = new Map(Object.entries({ "x-dbr-token": TOK[kind], "x-dbr-proto": "3", ...extra }));
  const r = await L.fetch({ url: `https://h/v1/${kind}/x`, headers: { get: (k) => (h.has(k) ? h.get(k) : null) } });
  return { status: r.status, ws: ctx.socks.length > before ? ctx.socks[ctx.socks.length - 1] : null };
}

export async function resume(L, ctx, kind, sid, rx = 0) {
  return dial(L, ctx, kind, { "x-dbr-resume": sid, "x-dbr-rx": String(rx) });
}

export async function pair(L, ctx) {
  const C = (await dial(L, ctx, "c")).ws;
  const P = (await dial(L, ctx, "p")).ws;
  const sid = P.out.find((m) => typeof m === "string" && m.startsWith("sid:")).slice(4);
  return { C, P, sid };
}

// The edge drops a leg without a close frame.
export function cut(L, ws) {
  ws.readyState = 3;
  L.webSocketClose(ws, 1006, "", false);
}

// An endpoint closes its leg with a code (the close handshake completes).
export function closeFrom(L, ws, code, reason = "") {
  ws.readyState = 3;
  L.webSocketClose(ws, code, reason, true);
}

export const bin = (n) => new Uint8Array(n).buffer;
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Stop every timer a test's instances still hold (park deadlines, the stall watchdog, wait timers).
export function shutdown() {
  for (const L of instances) {
    for (const S of L.sess.values()) if (S.timer) clearTimeout(S.timer);
    if (L.wdTimer) clearTimeout(L.wdTimer);
    for (const e of L.early.values()) if (e.timer) clearTimeout(e.timer);
  }
  instances.clear();
}
