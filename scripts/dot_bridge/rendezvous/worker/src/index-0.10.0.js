// SPDX-License-Identifier: MIT
// dbr-rendezvous: a per-lease WebSocket rendezvous for dot_bridge compute (prototype, 2026-12-18).
//
// A container cannot accept inbound connections, but it can dial out through its proxy. `dbrelay ws-dial`
// in the container keeps a pool of idle WebSocket legs open to /v1/c/<lease>. Each PC connection to
// /v1/p/<lease> takes one idle container leg; the Durable Object sends the text frame "go" to it (ws-dial then
// dials its local target, for example 127.0.0.1:22) and pipes binary frames both ways.
//
//   POST   /v1/lease          Authorization: Bearer <MINT_KEY>   mint a lease (JSON body, all optional)
//   GET    /v1/c/<lease>      X-DBR-Token: dbr1c.<...>           container leg (WebSocket)
//   GET    /v1/p/<lease>      X-DBR-Token: dbr1p.<...>           PC leg (WebSocket)
//   GET    /v1/lease/<lease>  X-DBR-Token: dbr1p.<...> | Bearer  status (counts only)
//   DELETE /v1/lease/<lease>  X-DBR-Token: dbr1p.<...> | Bearer  revoke: close every leg, erase the lease
//   GET    /healthz
//
// Security: one Durable Object per lease; two random 256-bit tokens per lease, one per role, stored only as
// SHA-256 hashes; every token dies with the lease (TTL capped by MAX_TTL_S, an alarm erases the record);
// tokens travel in headers only and query strings are refused; nothing is logged (observability is off and
// this file never calls console.*). Rotating MINT_KEY revokes every lease at once (the handles stop verifying).
//
// Cost (Cloudflare bills requests and Durable Object duration, not bandwidth):
// - <lease> is a signed handle "<id>.<exp>.<sig>". The Worker checks expiry and signature itself, so a stale
//   or forged dialer is refused without waking (or billing) a Durable Object.
// - Every leg uses the WebSocket Hibernation API and the object keeps no timer while idle: open idle legs (a
//   container's pool, an idle SSH session) bill no duration. The object is awake (billed) only while it
//   relays bytes or handles a request.
// - Keepalives cost nothing: ws-dial's protocol pings are answered by the runtime, and the PC's text "ping"
//   is answered "pong" by an auto-response that does not wake the object. Outgoing frames are free; incoming
//   frames bill 20:1. (Standard PC legs were tried in 0.9.0: they cost duration while connected and dropped
//   long transfers at the same rate as hibernatable ones, so they bought nothing.)
// - Reaping (idle pairs, silent PCs) runs from one alarm every CHECK_MS, only while pairs exist.
//
// Flow control: accepted sockets offer no inbound backpressure, and socket buffers on the way in hold many MB,
// so a pause signal overshoots (measured: pairs cut at the hard cap). Both directions therefore run on a
// credit window: the object sends each sender "credit:+N" (N more bytes may be sent), CREDIT_WINDOW_BYTES
// before the stream starts and more as the receiver drains, so at most about one window per direction is
// queued here. dbrelay ws-dial 0.0.2-rdv and the PC clients speak credits; a sender that ignores them (the
// original ws-dial) is cut at MAX_LEG_BUFFERED_BYTES, which keeps the object (128 MB) alive for every other
// pair.
//
// End of stream: when one leg ends, the object sends "eof" to the other (ordered after every data frame, where
// a close frame could race queued frames) and that side closes itself: the PC clients close the leg, dbrelay
// ws-dial 0.0.2-rdv half-closes its target. A peer that ignores "eof" is closed after its queue drains plus
// EOF_GRACE_MS. (Measured 2026-12-18: lost stream tails were caused by a sender closing its socket with unread
// frames, a TCP reset; ws-dial 0.0.2-rdv now waits for the relay's close frame before closing.)
//
// Protocol versions: a leg that sends "X-DBR-Proto: 2" (dbrelay ws-dial 0.0.2-rdv, the PC clients here) gets
// credits and "eof"; any other leg gets the original plain stream, protected only by the hard cap. (Sending
// credits to the original ws-dial truncates its downloads: it never reads them, so its close becomes a reset.)
//
// Text frames are the control channel ("credit:+N", "go", "paired", "ping"/"pong", "eof");
// binary frames are the byte stream.
import { DurableObject } from "cloudflare:workers";

const VERSION = "dbr-rendezvous 0.10.0";
const HANDLE_RE = /^([0-9a-f]{32})\.([0-9a-z]{1,9})\.([0-9a-f]{32})$/;
const LEASE_PATH = /^\/v1\/(c|p|lease)\/([0-9a-z.]{36,76})$/;
const TOKEN_RE = /^dbr1[cp]\.[A-Za-z0-9_-]{43}$/;
const HINTS = new Set(["wnam", "enam", "sam", "weur", "eeur", "apac", "oc", "afr", "me"]);
const MAX_BODY = 4096;
const EARLY_BUFFER = 256 * 1024; // PC bytes held while the PC leg waits for a container leg
const enc = new TextEncoder();

function num(v, d) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : d;
}

function config(env) {
  return {
    maxTtlS: num(env.MAX_TTL_S, 43200),
    defTtlS: num(env.DEFAULT_TTL_S, 1800),
    maxLegs: num(env.MAX_LEGS, 32),
    defLegs: num(env.DEFAULT_LEGS, 16),
    defPairIdleS: num(env.DEFAULT_PAIR_IDLE_S, 900),
    defLeaseIdleS: num(env.DEFAULT_LEASE_IDLE_S, 3600),
    waitMs: num(env.CLIENT_WAIT_MS, 30000),
    checkMs: num(env.CHECK_MS, 120000),
    pcDeadMs: num(env.PC_DEAD_MS, 90000),
    maxLegBuffered: num(env.MAX_LEG_BUFFERED_BYTES, 24 << 20),
    creditWindow: num(env.CREDIT_WINDOW_BYTES, 4 << 20),
    eofGraceMs: num(env.EOF_GRACE_MS, 3000),
    resumeAt: num(env.RESUME_AT_BYTES, 2 << 20),
    maxBuffered: num(env.MAX_BUFFERED_BYTES, 48 << 20),
    paused: env.PAUSE === "1",
  };
}

const NO_STORE = { "cache-control": "no-store" };

function text(body, status = 200, extra = {}) {
  return new Response(body, { status, headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8", ...extra } });
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: { ...NO_STORE, "content-type": "application/json" } });
}

const forbidden = () => text("forbidden\n", 403);

async function sha256(s) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(s)));
}

function hex(bytes) {
  let s = "";
  for (const b of bytes) s += b.toString(16).padStart(2, "0");
  return s;
}

function unhex(h) {
  const out = new Uint8Array(h.length >> 1);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(h.substr(i * 2, 2), 16);
  return out;
}

function b64url(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

const randHex = (n) => hex(crypto.getRandomValues(new Uint8Array(n)));

// Constant time over fixed-length digests, so neither length nor content leaks through timing.
async function matchesHash(given, wantHex) {
  if (typeof given !== "string" || typeof wantHex !== "string" || wantHex.length !== 64) return false;
  return crypto.subtle.timingSafeEqual(await sha256(given), unhex(wantHex));
}

async function mintAuthorized(request, env) {
  const key = env.MINT_KEY || "";
  if (key.length < 32) return false; // no secret deployed: minting fails closed
  const m = /^Bearer (\S{32,512})$/.exec(request.headers.get("authorization") || "");
  if (!m) return false;
  return crypto.subtle.timingSafeEqual(await sha256(m[1]), await sha256(key));
}

// Lease handles are signed with a key derived from MINT_KEY (domain-separated), cached per isolate.
let sigCache = { from: null, key: null };
async function signingKey(env) {
  const secret = env.MINT_KEY || "";
  if (secret.length < 32) return null;
  if (sigCache.from !== secret) {
    const base = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const derived = await crypto.subtle.sign("HMAC", base, enc.encode("dbr-rendezvous lease handle v1"));
    sigCache = { from: secret, key: await crypto.subtle.importKey("raw", derived, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]) };
  }
  return sigCache.key;
}

async function handleSig(env, id, exp36) {
  const key = await signingKey(env);
  if (!key) return null;
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`${id}.${exp36}`))).slice(0, 16);
}

// Returns the object id for a live, authentic handle, or null. No Durable Object is touched.
async function verifyHandle(env, handle) {
  const m = HANDLE_RE.exec(handle);
  if (!m) return null;
  const [, id, exp36, sig] = m;
  const exp = parseInt(exp36, 36) * 1000;
  if (!Number.isSafeInteger(exp) || exp <= Date.now()) return null;
  const want = await handleSig(env, id, exp36);
  if (!want || !crypto.subtle.timingSafeEqual(want, unhex(sig))) return null;
  return id;
}

function clampInt(v, dflt, lo, hi) {
  const n = v === undefined || v === null ? dflt : Math.floor(Number(v));
  if (!Number.isFinite(n)) return null;
  return Math.min(Math.max(n, lo), hi);
}

async function mint(request, env, cfg, url) {
  const declared = Number(request.headers.get("content-length") || 0);
  if (declared > MAX_BODY) return text("body too large\n", 413);
  const raw = await request.text();
  if (raw.length > MAX_BODY) return text("body too large\n", 413);
  let body = {};
  if (raw.trim()) {
    try {
      body = JSON.parse(raw);
    } catch {
      return text("bad json\n", 400);
    }
  }
  if (!body || typeof body !== "object" || Array.isArray(body)) return text("bad json\n", 400);
  const ttlS = clampInt(body.ttl_s, cfg.defTtlS, 60, cfg.maxTtlS);
  const maxLegs = clampInt(body.max_legs, cfg.defLegs, 1, cfg.maxLegs);
  const maxClients = clampInt(body.max_clients, cfg.defLegs, 1, cfg.maxLegs);
  if (ttlS === null || maxLegs === null || maxClients === null) return text("bad request\n", 400);
  const pairIdleS = clampInt(body.pair_idle_s, Math.min(cfg.defPairIdleS, ttlS), 10, ttlS);
  const leaseIdleS = clampInt(body.lease_idle_s, Math.min(cfg.defLeaseIdleS, ttlS), 60, ttlS);
  if (pairIdleS === null || leaseIdleS === null) return text("bad request\n", 400);
  let hint;
  if (body.hint !== undefined && body.hint !== null && body.hint !== "") {
    if (!HINTS.has(body.hint)) return text("bad hint\n", 400);
    hint = body.hint;
  }
  const id = randHex(16);
  const containerToken = "dbr1c." + b64url(crypto.getRandomValues(new Uint8Array(32)));
  const clientToken = "dbr1p." + b64url(crypto.getRandomValues(new Uint8Array(32)));
  const now = Date.now();
  const expS = Math.floor(now / 1000) + ttlS;
  const exp36 = expS.toString(36);
  const sig = await handleSig(env, id, exp36);
  const lease = `${id}.${exp36}.${hex(sig)}`;
  const rec = {
    c: hex(await sha256(containerToken)),
    p: hex(await sha256(clientToken)),
    created: now,
    expires: expS * 1000,
    lastUse: now,
    maxLegs,
    maxClients,
    pairIdleMs: pairIdleS * 1000,
    leaseIdleMs: leaseIdleS * 1000,
  };
  const oid = env.LEASE.idFromName(id);
  // A location hint is honoured only on the first get() of a new object; the lease is created here.
  const stub = hint ? env.LEASE.get(oid, { locationHint: hint }) : env.LEASE.get(oid);
  let ok = false;
  try {
    ok = await stub.init(rec);
  } catch {
    return text("unavailable\n", 503);
  }
  if (!ok) return text("collision, retry\n", 409);
  const host = url.host;
  return json({
    lease,
    container_token: containerToken,
    client_token: clientToken,
    expires_at: rec.expires,
    ttl_s: ttlS,
    max_legs: maxLegs,
    max_clients: maxClients,
    pair_idle_s: pairIdleS,
    lease_idle_s: leaseIdleS,
    hint: hint || null,
    heartbeat: { send: "ping", every_s: 20, dead_after_s: cfg.pcDeadMs / 1000 },
    urls: {
      container: `wss://${host}/v1/c/${lease}`,
      client: `wss://${host}/v1/p/${lease}`,
      container_fallback: `ws://${host}/v1/c/${lease}`,
    },
  });
}

export default {
  async fetch(request, env) {
    const cfg = config(env);
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/healthz") return text(VERSION + "\n");
    if (cfg.paused) return text("paused\n", 503);
    // Nothing secret may ride in a URL: query strings are refused outright.
    if (url.search) return text("bad request\n", 400);
    if (path === "/v1/lease") {
      if (request.method !== "POST") return text("POST required\n", 405, { allow: "POST" });
      if (!(await mintAuthorized(request, env))) return forbidden();
      return mint(request, env, cfg, url);
    }
    const m = LEASE_PATH.exec(path);
    if (!m) return text("not found\n", 404);
    const [, kind, handle] = m;
    const token = request.headers.get("x-dbr-token") || "";
    if (kind !== "lease" && (!TOKEN_RE.test(token) || token[4] !== kind)) return forbidden();
    // Expired, forged or pre-rotation handles stop here: no Durable Object request, no duration.
    const id = await verifyHandle(env, handle);
    if (!id) return forbidden();
    const stub = env.LEASE.get(env.LEASE.idFromName(id));
    if (kind === "lease") {
      const admin = await mintAuthorized(request, env);
      if (!admin && !(TOKEN_RE.test(token) && token[4] === "p")) return forbidden();
      const auth = admin ? { admin: true } : { token };
      try {
        if (request.method === "GET") {
          const s = await stub.status(auth);
          return s ? json(s) : admin ? json({ lease: "gone" }, 404) : forbidden();
        }
        if (request.method === "DELETE") {
          const r = await stub.revoke(auth);
          return r === "revoked" ? json({ revoked: true }) : r === "gone" ? json({ revoked: false, lease: "gone" }, 404) : forbidden();
        }
      } catch {
        return text("unavailable\n", 503);
      }
      return text("GET or DELETE\n", 405, { allow: "GET, DELETE" });
    }
    if (request.method !== "GET" || (request.headers.get("upgrade") || "").toLowerCase() !== "websocket") {
      return text("websocket upgrade required\n", 426);
    }
    // The object's 101 response goes back as is: it must not be rewrapped.
    return stub.fetch(request);
  },
};

// One object per lease. Legs are hibernatable WebSockets; per-socket state lives in attachments
// ({r: "c"|"p", id: pairId|null, t0, v, last}), so the object can sleep between transfers and rebuild its
// pairing map on wake. Storage holds the lease record alone.
export class Lease extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.cfg = config(env);
    this.rec = undefined; // undefined: not loaded yet; null: no live lease
    this.peers = null; // Map<WebSocket, {peer, id, role}>, rebuilt lazily from attachments after a wake
    this.stats = new Map(); // pairId -> {up, down, last, lastUp, saved} (in memory: since this wake)
    this.waiting = []; // PC legs waiting for a container leg (each holds a timer, so the object stays awake)
    this.early = new Map(); // waiting PC leg -> {chunks, bytes}
    this.born = Date.now();
    this.totals = { pairs: 0, refusedBusy: 0, backpressure: 0, silent: 0, idle: 0, bufPeak: 0 };
    // Answered by the runtime without waking the object; getWebSocketAutoResponseTimestamp() then tells
    // whether a PC is still there.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  async load() {
    if (this.rec === undefined) this.rec = (await this.ctx.storage.get("lease")) || null;
    if (this.rec && this.rec.expires <= Date.now()) await this.wipe(1001, "lease expired");
    return this.rec;
  }

  // Worker -> object RPC. The record carries token hashes only.
  async init(rec) {
    if (await this.ctx.storage.get("lease")) return false;
    const now = Date.now();
    if (!(rec && rec.expires > now) || rec.expires - now > this.cfg.maxTtlS * 1000 + 5000) return false;
    if (typeof rec.c !== "string" || typeof rec.p !== "string" || rec.c === rec.p) return false;
    await this.ctx.storage.put("lease", rec);
    await this.ctx.storage.setAlarm(Math.min(rec.expires, now + rec.leaseIdleMs));
    this.rec = rec;
    return true;
  }

  async allowed(role, token) {
    const rec = await this.load();
    if (!rec) return false;
    return matchesHash(token, role === "c" ? rec.c : rec.p);
  }

  att(ws) {
    try {
      return ws.deserializeAttachment() || {};
    } catch {
      return {};
    }
  }

  setAtt(ws, a) {
    try {
      ws.serializeAttachment(a);
    } catch {}
  }

  heardAt(P) {
    try {
      const d = this.ctx.getWebSocketAutoResponseTimestamp(P);
      return d ? d.getTime() : null;
    } catch {
      return null;
    }
  }

  map() {
    if (this.peers) return this.peers;
    const byId = new Map();
    this.peers = new Map();
    for (const ws of this.ctx.getWebSockets()) {
      const a = this.att(ws);
      if (!a.id) continue;
      const e = byId.get(a.id) || {};
      e[a.r] = ws;
      byId.set(a.id, e);
    }
    for (const [id, e] of byId) {
      if (e.c && e.p) {
        this.peers.set(e.c, { peer: e.p, id, role: "c" });
        this.peers.set(e.p, { peer: e.c, id, role: "p" });
      } else {
        for (const ws of [e.c, e.p]) if (ws) this.close(ws, 1011, "pair lost");
      }
    }
    return this.peers;
  }

  pairsList() {
    const out = [];
    for (const [ws, e] of this.map()) if (e.role === "p") out.push({ p: ws, c: e.peer, id: e.id });
    return out;
  }

  idleContainerLegs() {
    const m = this.map();
    return this.ctx.getWebSockets("c").filter((ws) => !m.has(ws) && ws.readyState === 1 && !this.att(ws).id);
  }

  async status(auth) {
    if (!(auth && (auth.admin === true || (await this.allowed("p", auth.token))))) return null;
    const rec = await this.load();
    if (!rec) return null;
    const now = Date.now();
    const pairs = this.pairsList();
    let up = 0;
    let down = 0;
    for (const s of this.stats.values()) {
      up += s.up;
      down += s.down;
    }
    return {
      version: VERSION,
      instance_age_s: Math.round((now - this.born) / 1000), // small after idle time = the object slept
      expires_at: rec.expires,
      idle_legs: this.idleContainerLegs().length,
      container_legs: this.ctx.getWebSockets("c").length,
      pairs: pairs.length,
      waiting: this.waiting.length,
      max_legs: rec.maxLegs,
      max_clients: rec.maxClients,
      pair_idle_s: rec.pairIdleMs / 1000,
      lease_idle_s: rec.leaseIdleMs / 1000,
      pairs_total: this.totals.pairs,
      bytes_up: up,
      bytes_down: down,
      refused_busy: this.totals.refusedBusy,
      backpressure_closes: this.totals.backpressure,
      credit_window: this.cfg.creditWindow,
      silent_pc_closes: this.totals.silent,
      idle_pair_closes: this.totals.idle,
      buffered_peak: this.totals.bufPeak,
      open_pairs: pairs.map(({ p, id }) => {
        const s = this.stats.get(id);
        const hb = this.heardAt(p);
        return {
          age_s: Math.round((now - (this.att(p).t0 || now)) / 1000),
          idle_s: Math.round((now - this.lastActive(p, id)) / 1000),
          heartbeat_age_s: hb ? Math.round((now - hb) / 1000) : null,
          up: s ? s.up : null,
          down: s ? s.down : null,
        };
      }),
    };
  }

  async revoke(auth) {
    if (!auth) return "forbidden";
    if (auth.admin === true) {
      const rec = await this.load();
      if (!rec) return "gone";
    } else if (!(await this.allowed("p", auth.token))) {
      return "forbidden";
    }
    await this.wipe(1000, "lease revoked");
    return "revoked";
  }

  async wipe(code, reason) {
    this.rec = null;
    for (const P of this.waiting) this.unwait(P);
    this.waiting = [];
    for (const ws of this.ctx.getWebSockets()) this.close(ws, code, reason);
    this.peers = new Map();
    this.stats.clear();
    await this.ctx.storage.deleteAlarm();
    await this.ctx.storage.deleteAll();
  }

  async fetch(request) {
    const kind = new URL(request.url).pathname.split("/")[2];
    const token = request.headers.get("x-dbr-token") || "";
    if ((kind !== "c" && kind !== "p") || !(await this.allowed(kind, token))) return forbidden();
    const rec = this.rec;
    const count = this.ctx.getWebSockets(kind).length;
    if (count >= (kind === "c" ? rec.maxLegs : rec.maxClients)) {
      this.totals.refusedBusy++;
      return text("too many legs\n", 429, { "retry-after": "3" });
    }
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    const now = Date.now();
    const v = request.headers.get("x-dbr-proto") === "2" ? 2 : 1;
    this.ctx.acceptWebSocket(server, [kind]);
    server.serializeAttachment({ r: kind, id: null, t0: now, v });
    if (kind === "c") {
      this.offerContainer(server);
    } else {
      await this.offerClient(server);
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  offerContainer(C) {
    while (this.waiting.length) {
      const P = this.waiting.shift();
      this.unwait(P);
      if (P.readyState === 1) {
        this.pair(C, P);
        return;
      }
    }
  }

  async offerClient(P) {
    let idle = this.idleContainerLegs();
    if (!idle.length) {
      this.reap(Date.now()); // a stuck pair may be holding the leg this PC needs
      idle = this.idleContainerLegs();
    }
    if (idle.length) {
      this.pair(idle[idle.length - 1], P); // the newest leg: the least likely to have gone stale
      return;
    }
    this.waiting.push(P);
    this.early.set(P, { chunks: [], bytes: 0, timer: setTimeout(() => this.waitExpired(P), this.cfg.waitMs) });
  }

  waitExpired(P) {
    if (!this.waiting.includes(P)) return;
    this.waiting = this.waiting.filter((x) => x !== P);
    this.unwait(P);
    this.close(P, 1013, "no container leg");
  }

  unwait(P) {
    const e = this.early.get(P);
    if (e && e.timer) clearTimeout(e.timer);
    this.early.delete(P);
  }

  pair(C, P) {
    const id = randHex(8);
    const now = Date.now();
    const m = this.map();
    const hadPairs = m.size > 0;
    this.setAtt(C, { ...this.att(C), id });
    this.setAtt(P, { ...this.att(P), id, last: now });
    m.set(C, { peer: P, id, role: "c" });
    m.set(P, { peer: C, id, role: "p" });
    const st = this.newStats(now);
    st.legacy.c = this.att(C).v !== 2;
    st.legacy.p = this.att(P).v !== 2;
    this.stats.set(id, st);
    this.totals.pairs++;
    const e = this.early.get(P);
    this.unwait(P);
    try {
      if (!st.legacy.c) C.send("credit:+" + this.cfg.creditWindow); // before "go": ws-dial starts windowed
      C.send("go");
      if (!st.legacy.p) P.send("credit:+" + this.cfg.creditWindow);
      P.send("paired");
      if (e) {
        for (const chunk of e.chunks) C.send(chunk);
        this.stats.get(id).fwd.p += e.bytes;
      }
    } catch {
      this.endPair(C, 1011, "pairing failed");
      return;
    }
    if (!hadPairs) this.armCheck(now).catch(() => {});
  }

  // After a wake the counters restart; assuming a full window is outstanding keeps the bound at one window.
  newStats(now, C, P) {
    const W = this.cfg.creditWindow;
    return {
      up: 0,
      down: 0,
      last: now,
      lastUp: now,
      saved: now,
      fwd: { c: 0, p: 0 },
      credited: { c: W, p: W },
      legacy: { c: !!C && this.att(C).v !== 2, p: !!P && this.att(P).v !== 2 },
      timer: { c: null, p: null },
    };
  }

  // Top up a sender's credit (r: "c" or "p") as its receiver drains: keep (credited - delivered) at one window.
  // The poll runs only while bytes are queued, that is while the object is awake relaying anyway.
  grant(id, sender, receiver, s, r) {
    const W = this.cfg.creditWindow;
    let q = 0;
    try {
      q = receiver.bufferedAmount || 0;
    } catch {}
    const inc = s.fwd[r] - q + W - s.credited[r];
    if (inc >= W / 4) {
      s.credited[r] += inc;
      try {
        sender.send("credit:+" + inc);
      } catch {}
    }
    if (!s.timer[r] && q > 0 && s.credited[r] - s.fwd[r] < W / 2) {
      s.timer[r] = setTimeout(() => {
        s.timer[r] = null;
        if (this.stats.get(id) === s) this.grant(id, sender, receiver, s, r);
      }, 10);
    }
  }

  // One alarm slot: the next reaping check while pairs exist, otherwise the lease idle or expiry deadline.
  async armCheck(now) {
    const rec = this.rec;
    if (!rec) return;
    const want = Math.min(rec.expires, now + this.cfg.checkMs);
    const cur = await this.ctx.storage.getAlarm();
    if (cur === null || cur > want) await this.ctx.storage.setAlarm(want);
  }

  webSocketMessage(ws, msg) {
    if (typeof msg === "string") return; // "ping" is auto-answered without waking; other text is ignored
    const e = this.map().get(ws);
    if (!e) {
      const w = this.early.get(ws);
      if (w && w.bytes + msg.byteLength <= EARLY_BUFFER) {
        w.chunks.push(msg);
        w.bytes += msg.byteLength;
        return;
      }
      this.close(ws, 1008, "data before pairing");
      return;
    }
    const peer = e.peer;
    try {
      peer.send(msg);
    } catch {
      this.endPair(ws, 1011, "send failed");
      return;
    }
    const now = Date.now();
    let s = this.stats.get(e.id);
    if (!s) {
      s = e.role === "c" ? this.newStats(now, ws, peer) : this.newStats(now, peer, ws);
      this.stats.set(e.id, s);
    }
    const r = e.role;
    if (r === "c") s.down += msg.byteLength;
    else {
      s.up += msg.byteLength;
      s.lastUp = now;
    }
    s.fwd[r] += msg.byteLength;
    if (!s.legacy[r] && s.fwd[r] > s.credited[r] + (1 << 20)) s.legacy[r] = true; // overran its credit: hard cap only
    if (!s.legacy[r]) this.grant(e.id, ws, peer, s, r);
    s.last = now;
    if (now - s.saved > 30000) {
      // Persist activity coarsely so an idle-pair check after a wake still knows when bytes last moved.
      s.saved = now;
      const P = e.role === "p" ? ws : peer;
      try {
        this.setAtt(P, { ...this.att(P), last: now });
      } catch {}
    }
    // No inbound flow control exists for accepted sockets, so the queue toward a slow receiver is capped
    // to keep the object (128 MB) alive for every other pair.
    const queued = peer.bufferedAmount || 0;
    if (queued > this.totals.bufPeak) this.totals.bufPeak = queued;
    if (queued > this.cfg.maxLegBuffered || (queued > 4 << 20 && this.bufferedTotal() > this.cfg.maxBuffered)) {
      this.totals.backpressure++;
      this.endPair(ws, 1013, "relay backpressure");
    }
  }

  bufferedTotal() {
    let t = 0;
    for (const ws of this.map().keys()) t += ws.bufferedAmount || 0;
    return t;
  }

  webSocketClose(ws) {
    this.gone(ws);
  }

  webSocketError(ws) {
    this.gone(ws);
  }

  gone(ws) {
    try {
      ws.close(1000, "closed"); // answer the close handshake
    } catch {}
    if (this.waiting.includes(ws)) {
      this.waiting = this.waiting.filter((x) => x !== ws);
      this.unwait(ws);
    }
    this.endPair(ws, 1000, "peer closed", true);
  }

  // Ordered end of stream for the far leg, then a fallback close for a peer that does not act on "eof".
  finish(ws, code, reason) {
    try {
      if (this.att(ws).v === 2) ws.send("eof");
    } catch {
      this.close(ws, code, reason);
      return;
    }
    const until = Date.now() + 60000;
    let drainedAt = 0;
    const poll = () => {
      if (ws.readyState !== 1) return; // it closed itself, as asked
      let q = 0;
      try {
        q = ws.bufferedAmount || 0;
      } catch {}
      const now = Date.now();
      if (q > 0) drainedAt = 0;
      else if (!drainedAt) drainedAt = now;
      if ((drainedAt && now - drainedAt >= this.cfg.eofGraceMs) || now > until) {
        this.close(ws, code, reason);
        return;
      }
      setTimeout(poll, 100);
    };
    setTimeout(poll, 100);
  }

  endPair(ws, code, reason, drain = false) {
    const m = this.map();
    const e = m.get(ws);
    if (!e) return;
    m.delete(ws);
    m.delete(e.peer);
    const s = this.stats.get(e.id);
    if (s) for (const t of Object.values(s.timer)) if (t) clearTimeout(t);
    this.stats.delete(e.id);
    this.close(ws, code, reason);
    // A normal end tells the far leg in band, so a finished stream arrives whole.
    if (drain) this.finish(e.peer, code, reason);
    else this.close(e.peer, code, reason);
    this.touch().catch(() => {});
  }


  // Lease-idle bookkeeping: the record's lastUse moves at most once a minute (one small storage write).
  async touch() {
    const rec = this.rec;
    const now = Date.now();
    if (!rec || now - (rec.lastUse || 0) < 60000) return;
    rec.lastUse = now;
    await this.ctx.storage.put("lease", rec);
  }

  close(ws, code, reason) {
    try {
      ws.close(code, reason);
    } catch {}
  }

  lastActive(P, id) {
    const s = this.stats.get(id);
    const a = this.att(P);
    return Math.max(s ? s.last : 0, a.last || 0, a.t0 || 0);
  }

  reap(now) {
    const rec = this.rec;
    if (!rec) return;
    for (const { p, id } of this.pairsList()) {
      if (now - this.lastActive(p, id) > rec.pairIdleMs) {
        this.totals.idle++;
        this.endPair(p, 1000, "idle");
        continue;
      }
      // A PC that heartbeats ("ping" every 20 s) and has gone quiet is gone: Cloudflare does not always tell
      // the object. A client that never heartbeats is left to the idle cap.
      const hb = this.heardAt(p);
      if (hb) {
        const s = this.stats.get(id);
        const heard = Math.max(hb, s ? s.lastUp : 0);
        if (now - heard > this.cfg.pcDeadMs) {
          this.totals.silent++;
          this.endPair(p, 1001, "pc leg silent");
        }
      }
    }
  }

  async alarm() {
    const rec = await this.load(); // wipes an expired lease
    if (!rec) return;
    const now = Date.now();
    this.reap(now);
    const pairs = this.pairsList().length;
    if (!pairs && !this.waiting.length && now - (rec.lastUse || rec.created) > rec.leaseIdleMs) {
      await this.wipe(1000, "lease idle");
      return;
    }
    const next = pairs ? now + this.cfg.checkMs : (rec.lastUse || rec.created) + rec.leaseIdleMs;
    await this.ctx.storage.setAlarm(Math.min(rec.expires, Math.max(next, now + 1000)));
  }
}
