import { readAuthJson, verifyGoogleIdToken } from "./google.mjs";
import login from "./login.html";

const CHALLENGE = "__Host-dream-challenge";
const AUTH = "__Host-dream-google";
const ENTRY = "__Host-dream-entry";
const LOGIN_SECONDS = 15 * 60;
export const SESSION_SECONDS = 7 * 24 * 60 * 60;
const MAX_CREDENTIAL_BODY = 18 * 1024;
const enc = new TextEncoder();

function randomToken() {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").slice(0, 43);
}
export async function digest(bytes) {
  const value = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(value)].map(n => n.toString(16).padStart(2, "0")).join("");
}
export function matchesHash(value, expected) {
  return typeof expected === "string" && /^[a-f0-9]{64}$/.test(expected) &&
    crypto.subtle.timingSafeEqual(enc.encode(value), enc.encode(expected));
}

function cookie(name, value, seconds) {
  return name + "=" + value + "; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=" + seconds;
}
function token(req, name) {
  const prefix = name + "=";
  const entries = (req.headers.get("Cookie") || "").split(";").map(s => s.trim())
    .filter(s => s.startsWith(prefix));
  if (entries.length !== 1) return "";
  const t = entries[0].slice(prefix.length);
  return /^[A-Za-z0-9_-]{43}$/.test(t) ? t : "";
}
function sessionDigest(value, env) {
  // A change of client or allowed account invalidates all previously issued sessions.
  const scope = [env.GOOGLE_CLIENT_ID, env.GOOGLE_SUB_HASH, env.GOOGLE_EMAIL_HASH];
  return digest(enc.encode(JSON.stringify(["session", ...scope, value])));
}
export async function sessionId(req, env) {
  const value = token(req, AUTH);
  return value ? sessionDigest(value, env) : "";
}

function sameSite(req, action) {
  return req.headers.get("Origin") === new URL(req.url).origin &&
    req.headers.get("X-Atlas-Request") === action &&
    (!req.headers.has("Sec-Fetch-Site") || req.headers.get("Sec-Fetch-Site") === "same-origin");
}

export async function signIn(req, env, store, defaults) {
  const headers = new Headers(defaults);
  const failure = status => new Response(null, {status, headers});
  if (!sameSite(req, "google") || req.headers.has("Content-Encoding")) return failure(403);
  if (req.headers.get("Content-Type")?.split(";")[0].trim() !== "application/json") return failure(415);
  const n = Number(req.headers.get("Content-Length"));
  if (!Number.isSafeInteger(n) || n < 1 || n > MAX_CREDENTIAL_BODY) return failure(413);
  const value = token(req, CHALLENGE);
  if (!value) return failure(409);
  let body;
  try { body = await readAuthJson(req, n); } catch { return failure(400); }
  const nonce = await digest(enc.encode("login:" + value));
  const ok = await verifyGoogleIdToken(body?.credential, {
    clientId: env.GOOGLE_CLIENT_ID, subjectHash: env.GOOGLE_SUB_HASH,
    emailHash: env.GOOGLE_EMAIL_HASH, nonce,
  });
  if (!ok) return failure(403);
  const key = randomToken();
  const session = await sessionDigest(key, env);
  if (!await store.openSession(nonce, session)) return failure(409);
  headers.append("Set-Cookie", cookie(CHALLENGE, "", 0));
  headers.append("Set-Cookie", cookie(AUTH, key, SESSION_SECONDS));
  if (body.transition === true) headers.append("Set-Cookie", cookie(ENTRY, "1", 15));
  return new Response(null, {status:204, headers});
}

// A one-navigation visual hint, independent of the authenticated session.
export function arriving(req) {
  return (req.headers.get("Cookie") || "").split(";").some(c => c.trim() === ENTRY + "=1");
}
export function consumeEntry(headers) {
  headers.append("Set-Cookie", cookie(ENTRY, "", 0));
}

export async function signOut(req, env, store, defaults) {
  if (!sameSite(req, "update")) return new Response(null, {status:403, headers:defaults});
  const session = await sessionId(req, env);
  if (session) await store.closeSession(session);
  const headers = new Headers(defaults);
  headers.append("Set-Cookie", cookie(AUTH, "", 0));
  headers.append("Set-Cookie", cookie(CHALLENGE, "", 0));
  consumeEntry(headers);
  return new Response(null, {status:204, headers});
}

const client = String.raw`
(() => {
  const node = document.currentScript;
  const stage = document.getElementById("google-login");
  const status = document.getElementById("login-status");
  const show = message => { status.textContent = message; };
  let waiting = false;
  function retry(message) {
    show(message + " ");
    const link = document.createElement("a");
    link.href = "/login";
    link.textContent = "刷新重试";
    status.append(link);
  }
  async function complete({credential}) {
    if (waiting) return;
    waiting = true;
    const transition = typeof window.dreamDeparture === "function" &&
      !matchMedia("(prefers-reduced-motion: reduce)").matches;
    show("正在核验账号…");
    try {
      const res = await fetch("/auth/google", {
        method:"POST", credentials:"same-origin", redirect:"error", cache:"no-store",
        headers:{"Content-Type":"application/json","X-Atlas-Request":"google"},
        body:JSON.stringify({credential,transition})
      });
      if (res.status === 204) {
        show(transition ? "" : "正在打开终端…");
        if (transition) {
          // Never hold an authenticated user on a failed or throttled animation.
          try {
            await Promise.race([window.dreamDeparture(), new Promise(done => setTimeout(done, 1100))]);
          } catch {}
        }
        location.replace("/");
        return;
      }
      if (res.status === 409) retry("登录已超时。");
      else if (res.status === 403) show("无法验证此账号，请使用已授权的 Google 账号。");
      else retry("暂时无法验证。");
    } catch {
      retry("网络连接中断。");
    }
    waiting = false;
  }
  const js = document.createElement("script");
  const failed = () => retry("Google 登录暂时不可用。");
  const timer = setTimeout(failed, 12000);
  show("正在连接 Google…");
  js.onload = () => {
    clearTimeout(timer);
    show("");
    try {
      google.accounts.id.initialize({
        client_id:node.dataset.client, nonce:node.dataset.challenge, callback:complete,
        auto_select:false, use_fedcm_for_button:false
      });
      google.accounts.id.renderButton(stage, {
        type:"standard", theme:"filled_black", size:"large", text:"continue_with",
        shape:"pill", width:336, locale:"zh_CN"
      });
    } catch { failed(); }
  };
  js.onerror = () => { clearTimeout(timer); failed(); };
  js.src = "https://accounts.google.com/gsi/client?hl=zh_CN";
  js.async = true;
  document.head.append(js);
  window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
})();
`;

export async function loginPage(env, defaults) {
  if (!/^[\w.-]+\.apps\.googleusercontent\.com$/.test(env.GOOGLE_CLIENT_ID) ||
      !login.includes("</body>")) return new Response(null, {status:503, headers:defaults});
  const value = randomToken();
  const challenge = await digest(enc.encode("login:" + value));
  const nonce = randomToken();
  const tag = '<script nonce="' + nonce + '"';
  const boot = tag + ' data-client="' + env.GOOGLE_CLIENT_ID + '" data-challenge="' +
    challenge + '">' + client + '</script>';
  const html = login.replaceAll("<script>", tag + ">").replace("</body>", () => boot + "</body>");
  const headers = new Headers(defaults);
  headers.set("Set-Cookie", cookie(CHALLENGE, value, LOGIN_SECONDS));
  headers.set("Content-Type", "text/html; charset=utf-8");
  headers.set("Cross-Origin-Opener-Policy", "same-origin-allow-popups");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  headers.set("Content-Security-Policy", [
    "default-src 'none'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'self'",
    "script-src 'nonce-" + nonce + "' https://accounts.google.com/gsi/client",
    "frame-src https://accounts.google.com/gsi/",
    "connect-src 'self' https://accounts.google.com/gsi/",
    "style-src 'unsafe-inline' https://accounts.google.com/gsi/style",
    "img-src 'self' data: blob:", "font-src 'self' data:"
  ].join("; "));
  return new Response(html, {headers});
}
