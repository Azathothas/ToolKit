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
//
// Protocol 3 (0.10.1, "X-DBR-Proto: 3"; SPEC-0.10.1 section 2): resumable sessions. Legs pair only within their class
// (3 with 3; 1 and 2 with each other, exactly as 0.10.0). At pairing both legs get "sid:<48 hex>", "win:<W>",
// "park:<PARK_MS>", then "go" (container) or "paired" (PC). Each direction is a byte stream with implicit offsets;
// the endpoints ack end to end ("x.ack:<n>") and keep a replay ring of W bytes, so this object computes no credits
// for them and forwards "x."-prefixed text verbatim. W is fixed per lease (clamp(MAX_BUFFERED_BYTES / max_clients,
// 1 MiB, WINDOW_BYTES), decided at mint). A leg that ends abnormally (not a clean 1000; a stall close) parks the
// session for PARK_MS: the survivor gets "hold", and the cut role redials with "X-DBR-Resume: <sid>" and
// "X-DBR-Rx: <n>". On reattach the survivor gets "resume:<n>" and the new leg "resumed"; the survivor answers
// "x.rx:<m>", which is forwarded. Until that answer the survivor's frames are stale and dropped (one "x.rx" per
// "resume:", counted on every path, also while parked again; the count rides in the leg's attachment). With both
// legs dead the first reattacher gets "hold"; once both attach, each gets "resume:<other's rx>". A missed deadline closes the survivor with
// 4002. A clean 1000 from one leg closes the other with 1000 once its queue is empty; a resume into a cleanly ended
// session is answered 410 ("peer done"). An endpoint that gives up closes 4004; the peer is closed 4004 at once.
// A stall watchdog (STALL_MS, a 1 s timer that runs only while some protocol-3 queue is non-empty) closes a leg
// whose queue stops draining with 4001 and parks the session.
// The sid is self-authenticating: 16 random bytes plus a 64-bit HMAC over (object id, random) with a key derived
// from MINT_KEY. An object that lost its sessions (a deploy, a reset) accepts a resume for an unknown but authentic
// sid as a both-legs-dead park (at most max_clients parked sessions per lease), so the exact resume exchange
// re-flows both streams.
import { DurableObject } from "cloudflare:workers";

const VERSION = "dbr-rendezvous 0.10.1";
const BUILD = "0.10.1 build 4"; // shown by /healthz and status, so a deploy can be confirmed
// Build 4 (SPEC-0.10.1-b4): pairing liveness. A container leg that sends "X-DBR-Caps: ready" (ws-dial build 4) must
// prove it is alive after "go": its "ready" (sent once its target is dialed), or any other frame. Until then the PC's
// bytes are held here (at most W: the PC never has more unacked); then they are flushed in order. Without proof
// within READY_MS the leg is closed 4007 ("no ready") and the session re-pairs to the next idle container leg under
// the same sid, replaying the held bytes exactly (the dead leg never acked anything, so both streams start at 0),
// at most READY_TRIES times; then it waits CLIENT_WAIT_MS for a new leg (then 1013), as a fresh PC does. Legs
// without the cap (ws-dial 0.0.2, builds 2-3) and READY_MS=0 keep build 3's pairing exactly. Counters:
// ready_timeouts, repairs. Also (review-b3): m3 a finished session whose last leg dies while draining ends at once
// instead of parking; n1 abandon_while_parked counts the give-ups inside clean_end_while_parked.
// Build 3 (SPEC-0.10.1-b3 section 2): a parked session whose surviving leg closes cleanly (1000) or gives up ("x.abort",
// 4004) ends at once: its park timer is cleared (the object can hibernate), no 4002 follows, and it is counted as
// clean_end_while_parked. ws-dial build 3 closes 1000 this way when its target (sshd) has gone. Every other park path
// is unchanged.
const HANDLE_RE = /^([0-9a-f]{32})\.([0-9a-z]{1,9})\.([0-9a-f]{32})$/;
const LEASE_PATH = /^\/v1\/(c|p|lease)\/([0-9a-z.]{36,76})$/;
const TOKEN_RE = /^dbr1[cp]\.[A-Za-z0-9_-]{43}$/;
const HINTS = new Set(["wnam", "enam", "sam", "weur", "eeur", "apac", "oc", "afr", "me"]);
const MAX_BODY = 4096;
const EARLY_BUFFER = 256 * 1024; // PC bytes held while the PC leg waits for a container leg
const enc = new TextEncoder();
const SID_RE = /^[0-9a-f]{48}$/; // 32 hex random + 16 hex tag
const RX_RE = /^[0-9]{1,16}$/;
const MIB = 1 << 20;

function num(v, d) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : d;
}

// Like num(), but an explicit "0" means 0 (off).
function nonneg(v, d) {
  if (v === undefined || v === null || v === "") return d;
  const n = Number(v);
  return Number.isFinite(n) && n >= 0 ? n : d;
}

function config(env) {
  return {
    readyMs: nonneg(env.READY_MS, 3000), // build 4: pairing liveness check (0: off, build 3's pairing)
    readyTries: num(env.READY_TRIES, 3), // build 4: container legs tried per fresh pairing before the 30 s wait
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
    window: num(env.WINDOW_BYTES, 8 << 20), // protocol 3: end-to-end window W, clamped per pairing
    parkMs: num(env.PARK_MS, 45000),
    stallMs: num(env.STALL_MS, 4000),
    healthyMs: num(env.HEALTHY_MS, 2000), // a leg heard from this recently is "attached and healthy" (409)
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

// Session ids are signed with a second key derived from MINT_KEY (another domain), cached per isolate.
let sidCache = { from: null, key: null };
async function sidKey(env) {
  const secret = env.MINT_KEY || "";
  if (secret.length < 32) return null;
  if (sidCache.from !== secret) {
    const base = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const derived = await crypto.subtle.sign("HMAC", base, enc.encode("dbr-rendezvous session id v1"));
    sidCache = { from: secret, key: await crypto.subtle.importKey("raw", derived, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]) };
  }
  return sidCache.key;
}

// The 64-bit tag of a session id: HMAC(sid key, "<object id>.<32 hex random>"), so a sid is valid for one lease only.
async function sidTag(env, scope, rand) {
  const key = await sidKey(env);
  if (!key) return null;
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`${scope}.${rand}`))).slice(0, 8);
}

// The fixed protocol-3 window of a lease: its share of the object's buffer budget, 1 MiB to WINDOW_BYTES.
function leaseWindow(cfg, maxClients) {
  return Math.max(MIB, Math.min(cfg.window, Math.floor(cfg.maxBuffered / Math.max(1, maxClients || 1))));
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
    win: leaseWindow(cfg, maxClients), // protocol 3: the same W for every session of this lease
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
    window_bytes: rec.win,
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
    if (path === "/healthz") return text(`dbr-rendezvous ${BUILD}\n`);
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
    // The object's 101 response goes back as is: it must not be rewrapped. A transient stub failure (the object
    // overloaded, reset or moving: e.retryable) is retried once; anything else becomes a 503 the endpoints retry,
    // not an uncaught 500 (seen once on staging during build 2's gates).
    try {
      return await stub.fetch(request);
    } catch (e) {
      if (e && e.retryable) {
        try {
          return await env.LEASE.get(env.LEASE.idFromName(id)).fetch(request);
        } catch {}
      }
      return text("unavailable\n", 503, { "retry-after": "1" });
    }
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
    // Protocol 3 (in memory; rebuilt from attachments after a wake).
    this.sess = new Map(); // sid -> {sid, W, c, p, parked, until, timer, rx: {role: n}, done: role|null}
    this.gate = new Map(); // leg -> "resume:" frames sent whose "x.rx" answer has not arrived (also in its attachment)
    this.outB = new Map(); // protocol-3 leg -> bytes sent to it (with bufferedAmount: bytes drained)
    this.wdSt = new Map(); // protocol-3 leg -> {drained, at}: last drain progress while its queue is non-empty
    this.wdTimer = null;
    this.lastIn = new Map(); // leg -> time of its last inbound message
    this.tomb = new Map(); // sid -> {kind: "done"|"gone", until}: ended sessions this instance still remembers
    this.pendN = 0; // build 4: sessions whose container leg has not proved alive yet (S.pend)
    this.t3 = {
      framesC: 0, framesP: 0, abnormal: 0, parks: 0, resumes: 0, resumeFail: 0, expiries: 0, stalls: 0,
      rebuilt: 0, resurrected: 0, abandons: 0, backstop: 0, capExpiries: 0, mismatch: 0, bufTotalPeak: 0,
      wokeWithLegs: null, cleanParked: 0,
      abandonParked: 0, readyTimeouts: 0, repairs: 0, readyOk: 0, doneDrainLost: 0, pgRefused: 0, // build 4
    };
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
    const v3ById = new Map();
    const waiting = [];
    this.peers = new Map();
    const all = this.ctx.getWebSockets();
    if (this.t3.wokeWithLegs === null) this.t3.wokeWithLegs = all.length > 0;
    for (const ws of all) {
      const a = this.att(ws);
      if (!a.id) {
        // Fresh protocol-3 PCs have no window yet and cannot send early data. Retired legs keep their window.
        if (a.v === 3 && a.r === "p" && a.w === undefined && ws.readyState === 1) waiting.push([ws, a.t0]);
        continue;
      }
      if (a.v === 3) {
        // Only open legs count, and the newest per role: a retired leg whose close is still pending must never be
        // re-linked (its attachment no longer carries the sid, but an older build's might).
        if (ws.readyState !== 1) continue;
        const e = v3ById.get(a.id) || {};
        const cur = e[a.r];
        if (cur && (this.att(cur).t0 || 0) > (a.t0 || 0)) {
          this.retire(ws);
          this.close(ws, 4006, "displaced");
          continue;
        }
        if (cur) {
          this.retire(cur);
          this.close(cur, 4006, "displaced");
        }
        e[a.r] = ws;
        v3ById.set(a.id, e);
        continue;
      }
      const e = byId.get(a.id) || {};
      e[a.r] = ws;
      byId.set(a.id, e);
    }
    for (const [ws, opened] of waiting.sort((a, b) => a[1] - b[1])) {
      const remaining = opened + this.cfg.waitMs - Date.now();
      if (remaining > 0) this.waitForContainer(ws, remaining);
      else this.close(ws, 1013, "no container leg");
    }
    for (const [id, e] of v3ById) {
      // A protocol-3 session survives a wake: re-pair it, or park a lone leg (its peer may still resume).
      const a = this.att(e.c || e.p);
      const S = this.newSession(id, a.w);
      S.c = e.c || null;
      S.p = e.p || null;
      S.rebuilt = true;
      if (S.c && typeof this.att(S.c).pg === "string") {
        S.pg = this.att(S.c).pg; // build 4: the pairing generation survives hibernation
        S.pgOn = true;
      }
      for (const r of ["c", "p"]) {
        const g = S[r] ? this.att(S[r]).g : 0;
        if (g > 0) this.gate.set(S[r], g);
      }
      this.sess.set(id, S);
      this.t3.rebuilt++;
      if (S.c && S.p) this.link(S);
      else {
        this.t3.parks++; // a lone leg after a wake: its peer closed while the object slept, or is closing now
        if (a.rx !== undefined) S.rx[a.r] = a.rx;
        this.startPark(S, a.until);
      }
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

  idleContainerLegs(v3) {
    const m = this.map();
    return this.ctx.getWebSockets("c").filter((ws) => {
      if (m.has(ws) || ws.readyState !== 1) return false;
      const a = this.att(ws);
      return !a.id && (v3 === undefined || (a.v === 3) === v3);
    });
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
    const sessions = [...this.sess.values()];
    return {
      version: VERSION,
      build: BUILD,
      instance_age_s: Math.round((now - this.born) / 1000), // small after idle time = the object slept
      // In memory, per instance: legs found open at the first event (a hibernation wake), sessions rebuilt from
      // attachments (a wake with sessions), sessions recreated from a signed sid (this instance lost them: a reset).
      woke_with_legs: !!this.t3.wokeWithLegs,
      rebuilt_sessions: this.t3.rebuilt,
      resurrected_sessions: this.t3.resurrected,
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
      frames_in_c: this.t3.framesC,
      frames_in_p: this.t3.framesP,
      abnormal_closes: this.t3.abnormal,
      parks: this.t3.parks,
      resumes: this.t3.resumes,
      resume_failures: this.t3.resumeFail,
      park_expiries: this.t3.expiries,
      stall_closes: this.t3.stalls,
      active_sessions: sessions.filter((S) => !S.parked).length,
      parked_sessions: sessions.filter((S) => S.parked).length,
      parked_cap: rec.maxClients,
      abandons: this.t3.abandons,
      backstop_closes: this.t3.backstop,
      park_cap_expiries: this.t3.capExpiries,
      clean_end_while_parked: this.t3.cleanParked, // build 3: a parked session's survivor ended it (1000 or x.abort)
      abandon_while_parked: this.t3.abandonParked, // build 4 (n1): the give-ups among clean_end_while_parked
      ready_timeouts: this.t3.readyTimeouts, // build 4: container legs that sent nothing within READY_MS of "go" (4007)
      repairs: this.t3.repairs, // build 4: sessions moved to another container leg before any byte reached the first
      ready_ok: this.t3.readyOk, // build 4: pairings whose container leg proved alive (ready cap only)
      ready_pending: sessions.filter((S) => S.pend).length,
      done_drain_lost: this.t3.doneDrainLost, // build 4 (m3): a finished session's last leg died while draining
      superseded_resumes: this.t3.pgRefused, // build 4: container resumes refused because the session moved (404)
      protocol_mismatch: this.t3.mismatch,
      window_bytes: this.leaseWin(), // the lease's effective protocol-3 window
      window_max: this.cfg.window,
      window_committed: sessions.reduce((t, S) => t + S.W, 0),
      buffered_now: this.buffered3() + this.bufferedTotal2(),
      buffered_total_peak: this.t3.bufTotalPeak,
      buffer_budget: this.cfg.maxBuffered,
      park_ms: this.cfg.parkMs,
      stall_ms: this.cfg.stallMs,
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
    for (const S of this.sess.values()) {
      if (S.timer) clearTimeout(S.timer);
      this.dropPend(S);
    }
    this.sess.clear();
    this.gate.clear();
    this.tomb.clear();
    for (const ws of this.ctx.getWebSockets()) this.close(ws, this.att(ws).v === 3 ? 1001 : code, reason);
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
    const proto = request.headers.get("x-dbr-proto");
    const v = proto === "3" ? 3 : proto === "2" ? 2 : 1;
    const resume = v === 3 ? request.headers.get("x-dbr-resume") : null;
    if (resume !== null) return this.resumeLeg(kind, resume, request.headers.get("x-dbr-rx") || "", request.headers.get("x-dbr-pg") || "");
    const count = this.ctx.getWebSockets(kind).length;
    if (count >= (kind === "c" ? rec.maxLegs : rec.maxClients)) {
      this.totals.refusedBusy++;
      return text("too many legs\n", 429, { "retry-after": "3" });
    }
    if (kind === "p" && this.mismatch(v === 3)) {
      // Fail fast instead of a 30 s wait: only the other protocol class has container legs here.
      this.t3.mismatch++;
      return text("protocol mismatch\n", 412);
    }
    // A protocol-3 leg brings its own signed session id (the HMAC is async; pairing below stays synchronous).
    const sid = v === 3 ? await this.newSid() : null;
    if (v === 3 && !sid) return text("unavailable\n", 503);
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    const now = Date.now();
    this.map(); // restore waiters before accepting a new socket into the runtime listing
    this.ctx.acceptWebSocket(server, [kind]);
    const att = { r: kind, id: null, t0: now, v };
    // build 4: a protocol-3 container leg that will send "ready" once its target is dialed (SPEC-0.10.1-b4)
    if (v === 3 && kind === "c" && /(^|[\s,])ready([\s,]|$)/.test(request.headers.get("x-dbr-caps") || "")) att.rc = 1;
    server.serializeAttachment(att);
    if (kind === "c") {
      this.offerContainer(server, sid);
    } else {
      await this.offerClient(server, sid);
    }
    return new Response(null, { status: 101, webSocket: client });
  }

  // True when no container leg of this PC's class exists but idle legs of the other class do.
  mismatch(v3) {
    let mine = false;
    let other = false;
    for (const ws of this.ctx.getWebSockets("c")) {
      const a = this.att(ws);
      if ((a.v === 3) === v3) mine = true;
      else if (ws.readyState === 1 && !a.id) other = true;
    }
    return !mine && other;
  }

  offerContainer(C, sid) {
    const v3 = this.att(C).v === 3; // legs pair only within their class: 3 with 3, 1 and 2 with each other
    if (v3) {
      // build 4: a session whose container leg never proved alive, and that ran out of idle legs to try, takes the
      // first new leg (it waited longest).
      for (const S of this.sess.values()) {
        if (S.pend && S.pend.needLeg && S.p) {
          this.pendAttach(S, C);
          return;
        }
      }
    }
    for (let i = 0; i < this.waiting.length; ) {
      const P = this.waiting[i];
      if ((this.att(P).v === 3) !== v3) {
        i++;
        continue;
      }
      this.waiting.splice(i, 1);
      this.unwait(P);
      if (P.readyState === 1) {
        this.pair(C, P, sid);
        return;
      }
    }
  }

  async offerClient(P, sid) {
    const v3 = this.att(P).v === 3;
    let idle = this.idleContainerLegs(v3);
    if (!idle.length) {
      this.reap(Date.now()); // a stuck pair may be holding the leg this PC needs
      idle = this.idleContainerLegs(v3);
    }
    if (idle.length) {
      this.pair(idle[idle.length - 1], P, sid); // the newest leg: the least likely to have gone stale
      return;
    }
    this.waitForContainer(P, this.cfg.waitMs);
  }

  waitForContainer(P, remaining) {
    this.waiting.push(P);
    this.early.set(P, { chunks: [], bytes: 0, timer: setTimeout(() => this.waitExpired(P), remaining) });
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

  pair(C, P, sid) {
    if (this.att(C).v === 3) {
      this.pair3(C, P, sid);
      return;
    }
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
    const e = this.map().get(ws);
    const now0 = Date.now();
    this.lastIn.set(ws, now0);
    const role = e ? e.role : this.att(ws).r;
    if (role === "c") this.t3.framesC++;
    else this.t3.framesP++;
    if ((e && e.v3) || (!e && this.att(ws).v === 3)) {
      this.message3(ws, e, msg, now0);
      return;
    }
    if (typeof msg === "string") return; // "ping" is auto-answered without waking; other text is ignored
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
    if (queued > this.cfg.maxLegBuffered || (queued > 4 << 20 && this.bufferedTotal2() > this.cfg.maxBuffered)) {
      this.totals.backpressure++;
      this.endPair(ws, 1013, "relay backpressure");
    }
  }

  // Queued bytes toward protocol-1/2 legs only: protocol 3 has its own budget (fixed W per lease plus a backstop),
  // so a protocol-2 pair is never cut because of protocol-3 load.
  bufferedTotal2() {
    let t = 0;
    for (const [ws, e] of this.map()) if (!e.v3) t += ws.bufferedAmount || 0;
    return t;
  }

  webSocketClose(ws, code, reason, wasClean) {
    this.gone(ws, code === 1000 && wasClean !== false, code);
  }

  webSocketError(ws) {
    this.gone(ws, false, 1006);
  }

  gone(ws, clean, code) {
    const a = this.att(ws);
    try {
      ws.close(1000, "closed"); // answer the close handshake
    } catch {}
    if (!clean && a.id) this.t3.abnormal++; // retired legs (closed here) and unpaired legs do not count
    this.lastIn.delete(ws);
    if (this.waiting.includes(ws)) {
      this.waiting = this.waiting.filter((x) => x !== ws);
      this.unwait(ws);
    }
    if (a.v === 3 && a.id) {
      this.gone3(ws, a, clean, code);
      return;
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
    if (e.v3) this.forget(e.id);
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
        const S = this.sess.get(id);
        if (S) this.idleEnd(S); // protocol 3: 4005, final but normal
        else this.endPair(p, 1000, "idle");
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
          const S = this.sess.get(id);
          if (S) this.park(S, "p", p, 4001, "pc leg silent");
          else this.endPair(p, 1001, "pc leg silent");
        }
      }
    }
  }

  // ---------------------------------------------------------------- protocol 3 (resumable sessions)

  // The lease's fixed window (minted leases carry it; older records derive it the same way).
  leaseWin() {
    const rec = this.rec;
    if (rec && rec.win) return rec.win;
    return leaseWindow(this.cfg, rec ? rec.maxClients : 1);
  }

  scope() {
    return this.ctx.id ? this.ctx.id.toString() : "";
  }

  async newSid() {
    const rand = randHex(16);
    const tag = await sidTag(this.env, this.scope(), rand);
    return tag ? rand + hex(tag) : null;
  }

  async sidValid(sid) {
    if (typeof sid !== "string" || !SID_RE.test(sid)) return false;
    const tag = await sidTag(this.env, this.scope(), sid.slice(0, 32));
    return !!tag && crypto.subtle.timingSafeEqual(tag, unhex(sid.slice(32)));
  }

  newSession(sid, W) {
    return { sid, W: W || this.leaseWin(), c: null, p: null, parked: false, until: 0, timer: null, rx: {}, done: null };
  }

  // Ended sessions are remembered for a while (in memory) so a late resume gets 404 or 410, not a resurrection.
  bury(sid, kind) {
    const now = Date.now();
    for (const [k, t] of this.tomb) if (t.until <= now) this.tomb.delete(k);
    this.tomb.set(sid, { kind, until: now + 2 * this.cfg.parkMs + 60000 });
  }

  // Every frame to a protocol-3 leg is counted, so (sent - bufferedAmount) tells whether its queue drains.
  send3(ws, m) {
    ws.send(m);
    this.outB.set(ws, (this.outB.get(ws) || 0) + (typeof m === "string" ? m.length : m.byteLength));
  }

  // The x.rx gate count lives in memory and in the leg's attachment, so it survives hibernation.
  setGate(ws, n) {
    if (n > 0) this.gate.set(ws, n);
    else this.gate.delete(ws);
    const a = this.att(ws);
    const previous = a.g || 0;
    if (previous === n) return;
    // A new resume request consumes the offset this leg offered while waiting.
    if (a.until !== undefined && n > previous) {
      delete a.rx;
      delete a.until;
    }
    a.g = n;
    this.setAtt(ws, a);
  }

  // Activity stamps come from the attachments, not from now: after a wake the idle and silent-PC reaping must
  // still see when bytes last moved and when the PC was last heard.
  link(S) {
    this.peers.set(S.c, { peer: S.p, id: S.sid, role: "c", v3: true });
    this.peers.set(S.p, { peer: S.c, id: S.sid, role: "p", v3: true });
    const aC = this.att(S.c);
    const aP = this.att(S.p);
    const st = this.newStats(Date.now());
    st.legacy = { c: true, p: true }; // the endpoints ack end to end: no credits from here
    st.last = Math.max(aP.last || 0, aP.t0 || 0, aC.t0 || 0);
    st.lastUp = Math.max(aP.lu || 0, aP.t0 || 0);
    st.saved = st.last;
    this.stats.set(S.sid, st);
  }

  unlink(S) {
    const m = this.map();
    for (const ws of [S.c, S.p]) if (ws && m.get(ws)) m.delete(ws);
    const s = this.stats.get(S.sid);
    if (s) for (const t of Object.values(s.timer)) if (t) clearTimeout(t);
    this.stats.delete(S.sid);
  }

  drop3(ws) {
    this.gate.delete(ws);
    this.outB.delete(ws);
    this.wdSt.delete(ws);
    this.lastIn.delete(ws);
  }

  // A leg this object is done with: forget its state and clear the sid from its attachment, so a wake rebuild never
  // re-links it while its close is pending.
  retire(ws) {
    this.drop3(ws);
    const a = this.att(ws);
    if (a.id) this.setAtt(ws, { ...a, id: null, g: 0 });
  }

  buffered3() {
    let t = 0;
    for (const S of this.sess.values()) {
      for (const ws of [S.c, S.p]) {
        if (!ws) continue;
        try {
          t += ws.bufferedAmount || 0;
        } catch {}
      }
    }
    return t;
  }

  pair3(C, P, sid) {
    const W = this.leaseWin();
    const now = Date.now();
    const hadPairs = this.map().size > 0;
    if (!sid) {
      this.close(C, 1011, "no session id");
      this.close(P, 1011, "no session id");
      return;
    }
    this.setAtt(C, { ...this.att(C), id: sid, w: W });
    this.setAtt(P, { ...this.att(P), id: sid, w: W, last: now, lu: now });
    const S = this.newSession(sid, W);
    S.c = C;
    S.p = P;
    this.sess.set(sid, S);
    this.link(S);
    this.totals.pairs++;
    const e = this.early.get(P);
    this.unwait(P);
    const check = this.att(C).rc === 1 && this.cfg.readyMs > 0; // build 4: hold the PC's bytes until C proves alive
    if (check) {
      S.pend = { tries: 1, q: [], bytes: 0, timer: null, needLeg: false, waitUntil: 0 };
      this.pendN++;
      this.newPg(S, C);
      if (e) for (const chunk of e.chunks) this.pendHold(S, chunk);
    }
    try {
      for (const m of [`sid:${sid}`, `win:${W}`, `park:${this.cfg.parkMs}`, ...(check ? [`pg:${S.pg}`] : []), "go"]) this.send3(C, m);
      for (const m of [`sid:${sid}`, `win:${W}`, `park:${this.cfg.parkMs}`, "paired"]) this.send3(P, m);
      if (e && !check) for (const chunk of e.chunks) this.send3(C, chunk);
    } catch {
      this.dropPend(S);
      this.endPair(C, 1011, "pairing failed");
      return;
    }
    if (check) S.pend.timer = setTimeout(() => this.readyTimeout(S, C), this.cfg.readyMs);
    this.touch().catch(() => {});
    if (!hadPairs) this.armCheck(now).catch(() => {});
  }

  // ---- build 4: pairing liveness ("ready"; SPEC-0.10.1-b4)

  // Hold one PC message (binary or "x." text) for a pending session, in order. The PC never has more than W unacked,
  // and nothing is acked before the container leg proves alive, so the queue stays within W (+ small text).
  pendHold(S, m) {
    const n = typeof m === "string" ? m.length : m.byteLength;
    S.pend.q.push(m);
    S.pend.bytes += n;
    if (S.pend.bytes > S.W + MIB) {
      // a PC that overran its window: the same rule as the forwarding path (close, the endpoint resumes and replays)
      this.totals.backpressure++;
      const P = S.p;
      this.dropPend(S);
      if (P) this.park(S, "p", P, 1013, "relay backpressure");
    }
  }

  dropPend(S) {
    if (S && S.pend) {
      if (S.pend.timer) clearTimeout(S.pend.timer);
      S.pend = null;
      this.pendN = Math.max(0, this.pendN - 1);
    }
  }

  // A new pairing generation for the session's container leg (sent as "pg:<g>" before "go", kept in the leg's
  // attachment). A container resume must echo the current one (X-DBR-Pg), so a leg the session was moved away from
  // (slow, or cut after "go") can never resume into it and displace its replacement: it gets 404 (final). A leg
  // without the cap gets none (""): then only legs that echo nothing may resume.
  newPg(S, C) {
    S.pg = this.att(C).rc === 1 ? randHex(4) : "";
    S.pgOn = true;
    this.setAtt(C, { ...this.att(C), pg: S.pg });
    return S.pg;
  }

  // The container leg proved alive: flush the held PC messages to it, in order, then forward as usual. False when
  // the flush failed (the leg is parked).
  pendReady(S) {
    const q = S.pend.q;
    this.dropPend(S);
    this.t3.readyOk++;
    const C = S.c;
    try {
      for (const m of q) this.send3(C, m);
    } catch {
      this.park(S, "c", C);
      return false;
    }
    if (q.length) this.armWatch();
    return true;
  }

  // Put a (new) container leg under a pending session: the same sid, both streams from offset 0, the held PC bytes
  // replayed exactly once it proves alive.
  pendAttach(S, C) {
    S.pend.needLeg = false;
    S.pend.tries++;
    this.t3.repairs++;
    this.setAtt(C, { ...this.att(C), id: S.sid, w: S.W });
    S.c = C;
    this.link(S);
    const pg = this.newPg(S, C);
    try {
      for (const m of [`sid:${S.sid}`, `win:${S.W}`, `park:${this.cfg.parkMs}`, ...(pg ? [`pg:${pg}`] : []), "go"]) this.send3(C, m);
    } catch {
      this.repair(S, C, false);
      return;
    }
    if (this.att(C).rc !== 1) {
      this.pendReady(S); // a leg without the cap cannot prove itself: pair as build 3 does
      return;
    }
    S.pend.timer = setTimeout(() => this.readyTimeout(S, C), this.cfg.readyMs);
  }

  readyTimeout(S, C) {
    if (!S.pend || S.c !== C || this.sess.get(S.sid) !== S) return;
    this.t3.readyTimeouts++;
    this.repair(S, C, true);
  }

  // The pending container leg is dead (no proof within READY_MS, or it closed): drop it, then the next idle leg,
  // or wait for a new one until CLIENT_WAIT_MS has passed (then 1013, as for a fresh PC with no leg).
  repair(S, C, close) {
    if (S.pend.timer) clearTimeout(S.pend.timer);
    S.pend.timer = null;
    this.unlink(S);
    S.c = null;
    this.retire(C);
    if (close) this.close(C, 4007, "no ready");
    const P = S.p;
    if (!P || P.readyState !== 1) {
      this.dropPend(S);
      this.forget(S.sid, "gone");
      return;
    }
    const now = Date.now();
    const idle = this.idleContainerLegs(true).filter((ws) => ws !== C);
    if (idle.length && S.pend.tries < this.cfg.readyTries) {
      this.pendAttach(S, idle[idle.length - 1]); // the newest leg: the least likely to have gone stale
      return;
    }
    if (!S.pend.waitUntil) S.pend.waitUntil = now + this.cfg.waitMs;
    if (now >= S.pend.waitUntil) {
      this.dropPend(S);
      this.forget(S.sid, "gone");
      this.close(P, 1013, "no container leg");
      return;
    }
    S.pend.needLeg = true;
    S.pend.timer = setTimeout(() => {
      if (!S.pend || !S.pend.needLeg || this.sess.get(S.sid) !== S) return;
      this.dropPend(S);
      this.forget(S.sid, "gone");
      if (S.p) this.close(S.p, 1013, "no container leg");
    }, S.pend.waitUntil - now);
  }

  // Start the park deadline (once per outage) and tell every attached, non-holding leg to stop sending.
  startPark(S, until) {
    if (S.parked) return;
    S.parked = true;
    const now = Date.now();
    S.until = until ?? now + this.cfg.parkMs;
    const remaining = S.until - now;
    if (remaining <= 0) {
      this.expire(S);
      return;
    }
    S.timer = setTimeout(() => this.expire(S), remaining);
    for (const r of ["c", "p"]) {
      if (S[r] && S.rx[r] === undefined) {
        try {
          const a = this.att(S[r]);
          if (a.until !== S.until) {
            this.send3(S[r], "hold");
            this.setAtt(S[r], { ...a, until: S.until });
          }
        } catch {}
      }
    }
    this.capParked();
    this.armCheck(Date.now()).catch(() => {}); // the reaping alarm keeps running while anything is parked
  }

  // At most max_clients parked sessions per lease: past it the oldest parked session expires early.
  capParked() {
    if (!this.rec) return; // not loaded yet (an event after a wake): the next park applies the cap
    const cap = this.rec.maxClients;
    for (;;) {
      const parked = [...this.sess.values()].filter((S) => S.parked);
      if (parked.length <= cap) return;
      parked.sort((a, b) => a.until - b.until);
      this.t3.capExpiries++;
      this.expire(parked[0]);
    }
  }

  // A leg of a session ended abnormally (or was closed here: stall, displaced, backpressure, silent): keep the
  // survivor, park the session.
  park(S, role, ws, code, reason) {
    if (!S || S[role] !== ws) return; // an old or already parked leg
    this.unlink(S);
    S[role] = null;
    delete S.rx[role];
    this.retire(ws);
    if (code) this.close(ws, code, reason);
    // build 4: held PC bytes never reached a container leg; the PC replays them from offsets after its resume
    this.dropPend(S);
    if (S.done && !S.c && !S.p) {
      // build 4 (review-b3 m3): a finished session whose last leg died while its final frames drained: it is over,
      // so end it now instead of parking a session nobody can resume (a late resume still gets 410).
      this.t3.doneDrainLost++;
      this.forget(S.sid, "done");
      this.touch().catch(() => {});
      return;
    }
    this.t3.parks++;
    this.startPark(S);
    this.touch().catch(() => {}); // a parked session is activity: the lease-idle alarm must not wipe it
  }

  expire(S) {
    if (this.sess.get(S.sid) !== S || !S.parked) return;
    if (S.timer) clearTimeout(S.timer);
    S.timer = null;
    if (!S.done) this.t3.expiries++;
    for (const r of ["c", "p"]) {
      if (S[r]) {
        const ws = S[r];
        S[r] = null;
        this.retire(ws);
        this.close(ws, 4002, "session lost");
      }
    }
    this.sess.delete(S.sid);
    this.bury(S.sid, S.done ? "done" : "gone");
  }

  forget(sid, kind = "gone") {
    const S = this.sess.get(sid);
    if (!S) return;
    this.dropPend(S);
    if (S.timer) clearTimeout(S.timer);
    S.timer = null;
    for (const r of ["c", "p"]) if (S[r]) this.retire(S[r]);
    this.sess.delete(sid);
    this.bury(sid, kind);
  }

  // An endpoint gave up ("x.abort", then 4004): the session is over; the other leg learns at once (4004) instead of
  // after PARK_MS.
  abandon(S, role, ws) {
    this.t3.abandons++;
    if (S.parked) {
      this.t3.cleanParked++; // build 3: the survivor of a parked session gave up: ended at once (forget)
      this.t3.abandonParked++; // build 4 (n1): the same give-ups, counted apart from clean 1000 ends
    }
    this.unlink(S);
    S[role] = null;
    this.retire(ws);
    this.close(ws, 4004, "gave up");
    const other = role === "c" ? "p" : "c";
    const O = S[other];
    S[other] = null;
    if (O) {
      this.retire(O);
      this.close(O, 4004, "peer gave up");
    }
    this.forget(S.sid, "gone");
  }

  // Idle reaping of a linked protocol-3 pair: 4005 tells both endpoints this is a final, normal end.
  idleEnd(S) {
    this.unlink(S);
    for (const r of ["c", "p"]) {
      const ws = S[r];
      S[r] = null;
      if (ws) {
        this.retire(ws);
        this.close(ws, 4005, "idle");
      }
    }
    this.forget(S.sid, "gone");
    this.touch().catch(() => {});
  }

  // "Attached and healthy": open, and either its queue is draining right now or it was heard within HEALTHY_MS.
  healthy(ws) {
    if (ws.readyState !== 1) return false;
    const now = Date.now();
    const st = this.wdSt.get(ws);
    if (st) return now - st.at < this.cfg.healthyMs; // receiving: healthy while its queue drains
    return now - Math.max(this.lastIn.get(ws) || 0, this.heardAt(ws) || 0) < this.cfg.healthyMs;
  }

  // A resume dial (X-DBR-Resume / X-DBR-Rx, role token already checked). 404 for a sid that is not authentic for
  // this lease or that ended here, 400 bad rx, 409 role attached and healthy, 410 the peer ended the session
  // cleanly. An attached but silent or stalled leg of that role is displaced (4006: the dial proves it gone). An
  // authentic sid this object does not know (it lost its sessions: a deploy or reset) is parked with no legs.
  async resumeLeg(kind, sid, rxHdr, pgHdr = "") {
    const valid = await this.sidValid(sid);
    this.map();
    if (!valid) {
      this.t3.resumeFail++;
      return text("unknown session\n", 404);
    }
    if (!RX_RE.test(rxHdr)) {
      this.t3.resumeFail++;
      return text("bad request\n", 400);
    }
    let S = this.sess.get(sid);
    if (!S) {
      const t = this.tomb.get(sid);
      if (t && t.until > Date.now()) {
        if (t.kind === "done") return text("session ended\n", 410);
        this.t3.resumeFail++;
        return text("unknown session\n", 404);
      }
      S = this.newSession(sid);
      S.resurrected = true;
      this.sess.set(sid, S);
      this.t3.resurrected++;
    }
    if (S.done) return text("session ended\n", 410); // the peer ended cleanly: both streams were complete
    if (kind === "c" && S.pgOn && pgHdr !== (S.pg || "")) {
      // build 4: this container leg's pairing was moved to another leg (4007): it may never resume into the session
      this.t3.resumeFail++;
      this.t3.pgRefused++;
      return text("superseded\n", 404);
    }
    const old = S[kind];
    if (old && this.healthy(old)) {
      this.t3.resumeFail++;
      return text("attached\n", 409);
    }
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    this.ctx.acceptWebSocket(server, [kind]);
    // link() and lastActive() already use t0 until a later activity checkpoint.
    const ra = { r: kind, id: S.sid, t0: Date.now(), v: 3, w: S.W };
    if (kind === "c" && S.pgOn) ra.pg = S.pg || ""; // build 4: the resumed leg carries the pairing generation on
    if (old) this.park(S, kind, old, 4006, "displaced");
    this.attach3(S, kind, server, Number(rxHdr), ra);
    return new Response(null, { status: 101, webSocket: client });
  }

  attach3(S, role, ws, rx, attachment) {
    const other = role === "c" ? "p" : "c";
    let O = S[other];
    if (O && O.readyState !== 1) {
      this.park(S, other, O);
      O = null;
    }
    S[role] = ws;
    this.t3.resumes++;
    this.touch().catch(() => {});
    try {
      for (const m of [`sid:${S.sid}`, `win:${S.W}`, `park:${this.cfg.parkMs}`]) this.send3(ws, m);
    } catch {
      this.park(S, role, ws, 1011, "attach failed");
      return;
    }
    if (O) {
      try {
        this.send3(O, `resume:${rx}`);
        this.setGate(O, (this.gate.get(O) || 0) + 1);
      } catch {
        this.park(S, other, O);
        O = null;
      }
    }
    try {
      if (O && S.rx[other] !== undefined) {
        // Both legs had died: each reattacher resumes from the other's offset, and each is gated until its x.rx.
        this.send3(ws, `resume:${S.rx[other]}`);
        this.gate.set(ws, 1);
        attachment.g = 1;
      } else if (O) {
        this.send3(ws, "resumed");
      } else {
        S.rx[role] = rx;
        attachment.rx = rx;
        attachment.until = S.parked ? S.until : Date.now() + this.cfg.parkMs;
        ws.serializeAttachment(attachment);
        this.send3(ws, "hold");
        if (!S.parked) this.startPark(S, attachment.until);
        return; // parked until the other role reattaches
      }
      ws.serializeAttachment(attachment);
    } catch {
      this.park(S, role, ws, 1011, "attach failed");
      return;
    }
    S.rx = {};
    S.parked = false;
    if (S.timer) clearTimeout(S.timer);
    S.timer = null;
    const hadPairs = this.map().size > 0;
    this.link(S);
    this.armWatch(); // a survivor stalled on its resume: frame is stall-closed too
    if (!hadPairs) this.armCheck(Date.now()).catch(() => {});
  }

  message3(ws, e, msg, now) {
    const isText = typeof msg === "string";
    if (this.pendN > 0) {
      // build 4: a fresh pairing whose container leg has not proved alive yet
      const a0 = this.att(ws);
      const S0 = a0.id ? this.sess.get(a0.id) : undefined;
      if (S0 && S0.pend) {
        if (S0.c === ws) {
          if (!this.pendReady(S0)) return; // "ready", or any other frame, proves the leg alive
          if (msg === "ready") return;
          // any other frame is then handled below as usual
        } else if (S0.p === ws && msg !== "x.abort") {
          if (isText && !msg.startsWith("x.")) return;
          this.pendHold(S0, msg); // held until the container leg proves alive (or another one does)
          const s0 = this.stats.get(S0.sid);
          if (s0) s0.lastUp = now;
          return;
        }
      }
    }
    if (isText && !msg.startsWith("x.")) return; // no endpoint control text is defined ("ping" is auto-answered)
    if (msg === "x.abort") {
      // The endpoint gives up (it closes 4004 next, but a client's close reaches this object only ~10 s later):
      // end the session now, so the peer is told at once. Honoured on every path, gated or parked.
      const a = this.att(ws);
      const S = a.id ? this.sess.get(a.id) : undefined;
      if (S && S[a.r] === ws) this.abandon(S, a.r, ws);
      return;
    }
    const g = this.gate.get(ws);
    if (g) {
      // A survivor's frames sent before it saw its latest resume:<n> are stale; one x.rx answers each resume:,
      // counted on every path (also while the session is parked again), so the gate can never stick.
      if (!isText || !msg.startsWith("x.rx:")) return;
      this.setGate(ws, g - 1);
      if (g > 1 || !e) return;
    }
    if (!e) {
      // Parked or holding: nothing to forward to (frames in flight across a cut are dropped). Data from a leg
      // that was never paired is a protocol error, as for protocol 2.
      if (!isText && !this.att(ws).id) this.close(ws, 1008, "data before pairing");
      return;
    }
    const peer = e.peer;
    try {
      this.send3(peer, msg);
    } catch {
      this.park(this.sess.get(e.id), e.role === "c" ? "p" : "c", peer);
      return;
    }
    this.armWatch();
    let s = this.stats.get(e.id);
    if (!s) {
      s = this.newStats(now);
      s.legacy = { c: true, p: true };
      this.stats.set(e.id, s);
    }
    if (e.role === "p") s.lastUp = now; // the PC was heard (acks count too)
    if (!isText) {
      const n = msg.byteLength;
      if (e.role === "c") s.down += n;
      else s.up += n;
      s.last = now;
    }
    if (now - s.saved > 30000) {
      // Persist activity coarsely so the idle and silent-PC checks after a wake still know the real times.
      s.saved = now;
      const P = e.role === "p" ? ws : peer;
      this.setAtt(P, { ...this.att(P), last: s.last, lu: s.lastUp });
    }
    if (isText) return;
    const queued = peer.bufferedAmount || 0;
    if (queued > this.totals.bufPeak) this.totals.bufPeak = queued;
    const S = this.sess.get(e.id);
    // The endpoints keep at most W in flight, so a queue above W + 1 MiB means a sender overran its window.
    if (queued > this.cfg.maxLegBuffered || (S && queued > S.W + MIB)) {
      this.totals.backpressure++;
      this.park(S, e.role, ws, 1013, "relay backpressure");
      return;
    }
    // Global backstop for protocol 3: above the object's budget the largest queue is dropped (its leg is closed
    // and resumes; the endpoint replays from its offset), so the isolate's memory stays bounded.
    const total = this.buffered3();
    if (total > this.t3.bufTotalPeak) this.t3.bufTotalPeak = total;
    if (total > this.cfg.maxBuffered) this.backstop();
  }

  backstop() {
    let worst = null;
    let wq = 0;
    for (const S of this.sess.values()) {
      for (const r of ["c", "p"]) {
        const ws = S[r];
        if (!ws) continue;
        let q = 0;
        try {
          q = ws.bufferedAmount || 0;
        } catch {}
        if (q > wq) {
          wq = q;
          worst = { S, r, ws };
        }
      }
    }
    if (!worst) return;
    this.t3.backstop++;
    this.park(worst.S, worst.r, worst.ws, 1013, "relay memory");
  }

  gone3(ws, a, clean, code) {
    this.map();
    const S = this.sess.get(a.id);
    if (!S) return;
    if (S[a.r] !== ws) {
      // After a wake the closing leg may have been left out of the rebuild, which then parked its session: a clean
      // 1000 still means "done", as if it had been seen.
      if (clean && S.rebuilt && S.parked && !S[a.r] && !S.done) {
        S.done = a.r;
        const other = a.r === "c" ? "p" : "c";
        if (S[other]) this.drainClose(S, other, S[other]);
        else this.endParkedClean(S); // build 3: nobody is left to tell; end the park now
      }
      return;
    }
    if (code === 4004) this.abandon(S, a.r, ws);
    else if (S.pend && a.r === "c") this.repair(S, ws, false); // build 4: it closed before proving alive
    else if (clean) this.cleanEnd(S, a.r, ws);
    else this.park(S, a.r, ws);
  }

  // A clean 1000 from one leg: that endpoint finished (its fin acked, the peer's fin delivered). The other leg,
  // if attached, gets every queued frame and then 1000; a later resume into the session is told the same.
  cleanEnd(S, role, ws) {
    this.unlink(S);
    S[role] = null;
    this.retire(ws);
    S.done = S.done || role;
    const other = role === "c" ? "p" : "c";
    const O = S[other];
    if (O) this.drainClose(S, other, O);
    else if (!S.parked) this.forget(S.sid, "done");
    else this.endParkedClean(S); // build 3 (build 2 kept the park running until its deadline)
    this.touch().catch(() => {});
  }

  // Build 3 (SPEC-0.10.1-b3 section 2): the surviving leg of a parked session closed cleanly. The session is done: forget it
  // now (the park timer is cleared, so the object can hibernate; no 4002 later), and a late resume of the other role
  // is answered 410 ("peer done") from the tombstone, as before.
  endParkedClean(S) {
    this.t3.cleanParked++;
    this.forget(S.sid, "done");
  }

  drainClose(S, role, O) {
    const until = Date.now() + 60000;
    const poll = () => {
      if (S[role] !== O) return; // it closed, died or was replaced meanwhile
      let q = 0;
      try {
        q = O.bufferedAmount || 0;
      } catch {}
      if (q > 0 && Date.now() < until) {
        setTimeout(poll, 100);
        return;
      }
      S[role] = null;
      this.retire(O);
      this.close(O, 1000, "peer done");
      if (!S.c && !S.p && !S.parked) this.forget(S.sid, "done");
    };
    poll();
  }

  // DO stall watchdog: a 1 s timer, armed by forwarding and kept only while some protocol-3 queue is non-empty.
  armWatch() {
    if (!this.wdTimer) this.wdTimer = setTimeout(() => this.watch(), 1000);
  }

  watch() {
    this.wdTimer = null;
    const now = Date.now();
    let busy = false;
    for (const [ws, e] of this.map()) {
      if (!e.v3) continue;
      let q = 0;
      try {
        q = ws.bufferedAmount || 0;
      } catch {}
      if (q <= 0) {
        this.wdSt.delete(ws);
        continue;
      }
      busy = true;
      const drained = (this.outB.get(ws) || 0) - q;
      const st = this.wdSt.get(ws);
      if (!st || drained > st.drained) {
        this.wdSt.set(ws, { drained, at: now });
      } else if (now - st.at >= this.cfg.stallMs) {
        this.t3.stalls++;
        this.park(this.sess.get(e.id), e.role, ws, 4001, "stalled");
      }
    }
    if (busy) this.armWatch();
  }

  async alarm() {
    const rec = await this.load(); // wipes an expired lease
    if (!rec) return;
    const now = Date.now();
    this.reap(now);
    // A lease with any protocol-3 session (linked, holding or parked with no legs) is in use, however old its
    // lastUse: a park inside the alarm window must never wipe the lease its resume needs.
    const live = this.pairsList().length > 0 || this.sess.size > 0;
    if (!live && !this.waiting.length && now - (rec.lastUse || rec.created) > rec.leaseIdleMs) {
      await this.wipe(1000, "lease idle");
      return;
    }
    const next = live ? now + this.cfg.checkMs : (rec.lastUse || rec.created) + rec.leaseIdleMs;
    await this.ctx.storage.setAlarm(Math.min(rec.expires, Math.max(next, now + 1000)));
  }
}
