// PC Remote: signed requests without HTTPS.
//
// The link secret travels from the PC screen to the phone only inside the QR code, after "#",
// and browsers never send that part over the network. The phone then makes its own device key
// and gives it to the PC once, encrypted with the link secret ("pairing"). From then on every
// request carries an HMAC-SHA256 signature made with the device key, plus a counter that the
// PC accepts only once, so someone listening on the Wi-Fi can neither reuse nor forge requests.
//
// Safari has no crypto.subtle on plain-http pages, so SHA-256 and HMAC are written out here.
"use strict";
const PCR = (() => {
  // ------------------------------------------------------------------ SHA-256 (FIPS 180-4)
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);

  function sha256(msg) {
    const len = msg.length, bitLen = len * 8;
    const padded = new Uint8Array(((len + 9 + 63) >> 6) << 6);
    padded.set(msg);
    padded[len] = 0x80;
    const dv = new DataView(padded.buffer);
    dv.setUint32(padded.length - 8, Math.floor(bitLen / 0x100000000));
    dv.setUint32(padded.length - 4, bitLen >>> 0);
    const H = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                               0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    const W = new Uint32Array(64);
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let off = 0; off < padded.length; off += 64) {
      for (let i = 0; i < 16; i++) W[i] = dv.getUint32(off + i * 4);
      for (let i = 16; i < 64; i++) {
        const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
        const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
        W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
      }
      let [a, b, c, d, e, f, g, h] = H;
      for (let i = 0; i < 64; i++) {
        const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
        const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      H[0] += a; H[1] += b; H[2] += c; H[3] += d; H[4] += e; H[5] += f; H[6] += g; H[7] += h;
    }
    const out = new Uint8Array(32), odv = new DataView(out.buffer);
    for (let i = 0; i < 8; i++) odv.setUint32(i * 4, H[i]);
    return out;
  }

  const utf8 = new TextEncoder();
  const bytes = (x) => (typeof x === "string" ? utf8.encode(x) : x);
  function concat(...parts) {
    parts = parts.map(bytes);
    const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let o = 0;
    for (const p of parts) { out.set(p, o); o += p.length; }
    return out;
  }
  function hmac(key, ...msg) {                       // RFC 2104
    key = bytes(key);
    if (key.length > 64) key = sha256(key);
    const k = new Uint8Array(64); k.set(key);
    const ipad = k.map((x) => x ^ 0x36), opad = k.map((x) => x ^ 0x5c);
    return sha256(concat(opad, sha256(concat(ipad, ...msg))));
  }
  const hex = (b) => Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  const b64u = (b) => btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const random = (n) => crypto.getRandomValues(new Uint8Array(n));

  // ------------------------------------------------------------------ secrets
  // The link secret: from "#k=..." (new links), or "?t=..." (links made before signing).
  const hashK = new URLSearchParams(location.hash.slice(1)).get("k");
  const queryT = new URLSearchParams(location.search).get("t");
  let link = hashK || queryT || localStorage.getItem("pcremote_link") || "";
  if (hashK || queryT) localStorage.setItem("pcremote_link", link);
  if (queryT && !hashK) history.replaceState(null, "", location.pathname + "#k=" + encodeURIComponent(link));

  // This browser's own key. Only its id (derived from it) is ever sent in the clear.
  let keyB64 = localStorage.getItem("pcremote_dkey");
  if (!keyB64) { keyB64 = b64u(random(32)); localStorage.setItem("pcremote_dkey", keyB64); }
  const key = Uint8Array.from(atob(keyB64.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
  const id = hex(hmac(key, "id")).slice(0, 16);

  // ------------------------------------------------------------------ counter
  // Milliseconds on the PC's clock (×1000, plus a little randomness so two pages never collide).
  // The PC refuses a counter it has seen, or one more than a minute away from its own clock.
  let offset = 0, lastCtr = 0;
  const ready = fetch("/api/time").then((r) => r.json()).then((j) => {
    offset = j.now - Date.now();
  }).catch(() => {});
  function nextCtr() {
    const c = Math.max(lastCtr + 1, Math.floor(Date.now() + offset) * 1000 + Math.floor(Math.random() * 1000));
    lastCtr = c;
    return c;
  }
  function sign(method, path, body) {
    const ctr = nextCtr();
    return { "X-Device-Id": id, "X-Ctr": String(ctr),
             "X-Sig": hex(hmac(key, `${method}\n${path}\n${ctr}\n`, body || "")) };
  }

  // ------------------------------------------------------------------ pairing
  // Give the PC this device's key, encrypted with the link secret (and authenticated with it).
  async function pair() {
    if (!link) return { status: 401, ok: false, json: { state: "nolink",
      error: "Open the phone link from the QR code on the PC first.",
      msg: "Open the phone link from the QR code on the PC first." } };
    const nonce = b64u(random(16));
    const pad = hmac(link, `pair-key\n${nonce}\n${id}`);
    const enc = b64u(key.map((x, i) => x ^ pad[i]));
    const mac = hex(hmac(link, `pair-mac\n${id}\n${nonce}\n${enc}`));
    const r = await fetch("/api/pair", { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify({ id, nonce, enc, mac }) });
    return { status: r.status, ok: r.ok, json: await r.json().catch(() => ({})) };
  }

  // ------------------------------------------------------------------ requests
  // -> {status, ok, json}. Pairs automatically when the PC doesn't know this device yet.
  async function request(method, path, body = "", retried = false) {
    await ready;
    const r = await fetch(path, { method, body: method === "POST" ? body : undefined,
                                  headers: { ...sign(method, path, body), "Content-Type": "application/json" } });
    const json = await r.json().catch(() => ({}));
    if (!retried && json.state === "stale" && json.now) {      // clocks drifted apart: resync once
      offset = json.now - Date.now();
      return request(method, path, body, true);
    }
    if (json.state === "unpaired") {
      const p = await pair();
      return p.ok ? { status: 403, ok: false, json: { state: "pending" } } : p;
    }
    return { status: r.status, ok: r.ok, json };
  }

  function wsUrl() {
    const s = sign("WS", "/ws", "");
    return `ws://${location.host}/ws?id=${s["X-Device-Id"]}&ctr=${s["X-Ctr"]}&sig=${s["X-Sig"]}`;
  }

  const linkHash = () => (link ? "#k=" + encodeURIComponent(link) : "");

  return { id, sign, request, wsUrl, ready, linkHash, hasLink: () => !!link, _sha256: sha256, _hmac: hmac, _hex: hex };
})();
