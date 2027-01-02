// Google Identity Services, one web client and explicitly authorized accounts.
// https://developers.google.com/identity/gsi/web/guides/verify-google-id-token
// https://developers.google.com/identity/openid-connect/openid-connect
const JWKS = "https://www.googleapis.com/oauth2/v3/certs";
const MAX_KEY_SET_BYTES = 128 * 1024;
const RSA = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
const enc = new TextEncoder();
const dec = new TextDecoder("utf-8", { fatal: true });
const validHash = value => typeof value === "string" && /^[0-9a-f]{64}$/i.test(value);
const validKid = value => typeof value === "string" && /^[A-Za-z0-9_.-]{1,128}$/.test(value);
const seconds = () => Math.floor(Date.now() / 1000);

// Only public verification keys are cached. Never keep a token, user or Response.
let ring;
let nextMissCheck = 0;
let refreshUnavailable = false;

function decode(value) {
  if (!/^[A-Za-z0-9_-]+$/.test(value)) throw Error();
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/");
  const binary = atob(base64);
  if (btoa(binary).replace(/=+$/, "") !== base64) throw Error();
  return Uint8Array.from(binary, ch => ch.charCodeAt(0));
}

function expiresAt(headers, now) {
  const control = headers.get("Cache-Control") || "";
  const match = /(?:^|,)\s*max-age\s*=\s*"?(\d+)"?\s*(?:,|$)/i.exec(control);
  if (!match || /\b(?:no-cache|no-store)\b/i.test(control)) return now;
  const age = Number(headers.get("Age") || 0);
  if (!Number.isSafeInteger(age) || age < 0) return now;
  const date = Date.parse(headers.get("Date") || "");
  const elapsed = Math.max(age * 1000, Number.isFinite(date) ? now - date : 0);
  return now + Math.max(0, Math.min(3600000, Number(match[1]) * 1000 - elapsed));
}

// Count actual bytes before decoding. A public key response may be compressed
// or streamed without a Content-Length, unlike the same-origin login POST.
export async function readAuthJson(message, limit) {
  const reader = message.body.getReader();
  try {
    const bytes = new Uint8Array(limit);
    let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value.byteLength > limit - size) {
        await reader.cancel();
        throw new RangeError("Authentication message too large");
      }
      bytes.set(value, size);
      size += value.byteLength;
    }
    return JSON.parse(dec.decode(bytes.subarray(0, size)));
  } finally {
    reader.releaseLock();
  }
}

async function loadKeys() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 6000);
  try {
    const response = await fetch(JWKS, {
      redirect: "error", signal: controller.signal, headers: { Accept: "application/json" }
    });
    const type = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
    if (response.status !== 200 || response.redirected ||
        (type !== "application/json" && type !== "application/jwk-set+json") ||
        Number(response.headers.get("Content-Length")) > MAX_KEY_SET_BYTES) {
      await response.body?.cancel();
      throw Error();
    }
    const { keys } = await readAuthJson(response, MAX_KEY_SET_BYTES);
    if (!Array.isArray(keys) || !keys.length || keys.length > 32) throw Error();
    const byId = new Map();
    for (const jwk of keys) {
      if (jwk.kty !== "RSA" || jwk.alg !== "RS256" || jwk.use !== "sig") continue;
      if (!validKid(jwk.kid) || byId.has(jwk.kid)) throw Error();
      if (typeof jwk.n !== "string" || typeof jwk.e !== "string" || "d" in jwk) throw Error();
      const key = await crypto.subtle.importKey("jwk", jwk, RSA, false, ["verify"]);
      if (key.algorithm.modulusLength < 2048) throw Error();
      byId.set(jwk.kid, key);
    }
    if (!byId.size) throw Error();
    return { byId, until: expiresAt(response.headers, Date.now()) };
  } finally {
    clearTimeout(timeout);
  }
}

async function verificationKey(kid) {
  const now = Date.now();
  if (ring && ring.until > now) {
    if (ring.byId.has(kid)) return ring.byId.get(kid);
    // Allow a genuine rollover, but don't refetch for every invented key ID.
    if (now < nextMissCheck) {
      if (refreshUnavailable) throw Error("key set unavailable");
      return undefined;
    }
    nextMissCheck = now + 60000;
    // Until the refresh succeeds, unknown IDs cannot be classified reliably.
    refreshUnavailable = true;
  }
  const fresh = await loadKeys();
  refreshUnavailable = false;
  ring = fresh.until > Date.now() ? fresh : undefined;
  if (!fresh.byId.has(kid)) nextMissCheck = Date.now() + 60000;
  return fresh.byId.get(kid);
}

function timesValid({ iat, exp, nbf }) {
  const now = seconds();
  return Number.isSafeInteger(iat) && iat > 0 && iat <= now &&
    Number.isSafeInteger(exp) && now < exp && exp - iat <= 3600 &&
    (nbf === undefined || (Number.isSafeInteger(nbf) && nbf <= now));
}

function matches(actual, expected) {
  const target = Uint8Array.from(expected.match(/../g), part => parseInt(part, 16));
  if (crypto.subtle.timingSafeEqual) return crypto.subtle.timingSafeEqual(actual, target);
  // Node's Web Crypto implementation does not expose the Workers extension.
  let diff = 0;
  for (let i = 0; i < actual.length; i++) diff |= actual[i] ^ target[i];
  return diff === 0;
}

// Return only the enrolled subject digest, never the email or raw claims.
// Every subject and verified email must match the SAME server-side entry.
export async function verifyGoogleIdToken(token, options) {
  try {
    const { clientId, subjectHash, emailHash, nonce, additional=[] } = options;
    if (!Array.isArray(additional) || additional.length>31) return false;
    const accounts=[{subjectHash,emailHash}, ...additional];
    if (typeof token !== "string" || token.length > 16384 ||
        typeof clientId !== "string" || !clientId.trim() ||
        typeof nonce !== "string" || !nonce.trim() ||
        accounts.some(entry=>!validHash(entry?.subjectHash)||!validHash(entry.emailHash))) return false;
    const parts = token.split(".");
    if (parts.length !== 3) return false;
    const [head, body, sig] = parts;
    const header = JSON.parse(dec.decode(decode(head)));
    if (header.alg !== "RS256" || !validKid(header.kid) ||
        (header.typ !== undefined && header.typ !== "JWT") ||
        ["crit", "b64", "jwk", "jku", "x5u", "x5c"].some(name => name in header)) return false;

    const claims = JSON.parse(dec.decode(decode(body)));
    // Google's OIDC specification makes azp optional for the same presenter.
    if ((claims.iss !== "https://accounts.google.com" && claims.iss !== "accounts.google.com") ||
        claims.aud !== clientId || (claims.azp !== undefined && claims.azp !== clientId) ||
        !timesValid(claims) || claims.nonce !== nonce || claims.email_verified !== true ||
        typeof claims.sub !== "string" || !/^[\x21-\x7e]{1,255}$/.test(claims.sub) ||
        typeof claims.email !== "string" || !/^[^\s@]+@[^\s@]+$/.test(claims.email.trim())) return false;

    const signature = decode(sig);
    let key;
    try { key = await verificationKey(header.kid); }
    catch {
      // Deny access, but keep a provider outage out of failed-login alerts.
      options.onKeyUnavailable?.();
      return false;
    }
    if (!key || !await crypto.subtle.verify(RSA.name, key, signature, enc.encode(head + "." + body))) {
      return false;
    }
    const hash=async value=>new Uint8Array(await crypto.subtle.digest("SHA-256",enc.encode(value)));
    const [sub, email]=await Promise.all([hash(claims.sub),hash(claims.email.trim().toLowerCase())]);
    let found=false;
    for (const account of accounts) {
      const sameSubject=matches(sub,account.subjectHash), sameEmail=matches(email,account.emailHash);
      if (sameSubject && sameEmail) found=account.subjectHash.toLowerCase();
    }
    return timesValid(claims) && found;
  } catch {
    return false;
  }
}
