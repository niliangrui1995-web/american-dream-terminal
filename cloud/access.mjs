import { readAuthJson, verifyGoogleIdToken } from "./google.mjs";
import template from "./login.html";
// Deploy both as text from web/. Keep the protected asset routes private.
import clocks from "./clocks.txt";
import mark from "./dream.svg";

const login = template.replaceAll("../web/dream.svg", "data:image/svg+xml," + encodeURIComponent(mark));

const CHALLENGE = "__Host-dream-challenge";
const AUTH = "__Host-dream-google";
const LOGIN_SECONDS = 15 * 60;
export const SESSION_SECONDS = 7 * 24 * 60 * 60;
export const ENTRY_SECONDS = 30;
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
  return name + "=" + value + "; Path=/; Secure; HttpOnly; SameSite=Lax" +
    (seconds === undefined ? "" : "; Max-Age=" + seconds);
}
function token(req, name) {
  const prefix = name + "=";
  const entries = (req.headers.get("Cookie") || "").split(";").map(s => s.trim())
    .filter(s => s.startsWith(prefix));
  if (entries.length !== 1) return "";
  const t = entries[0].slice(prefix.length);
  return /^[A-Za-z0-9_-]{43}$/.test(t) ? t : "";
}
// Every login page gets its own challenge, including pages opened in parallel.
// Bound the number of unfinished sign-ins without touching active sessions.
function clearChallenges(req, headers, keep = 0) {
  const names = (req.headers.get("Cookie") || "").split(";")
    .map(item => item.trim().split("=")[0])
    .filter(name => /^__Host-dream-challenge(?:-[a-f0-9]{16})?$/.test(name));
  for (const name of names.slice(0, Math.max(0, names.length - keep)))
    headers.append("Set-Cookie", cookie(name, "", 0));
}
function sessionDigest(value, env) {
  // A change of client or allowed account invalidates all previously issued sessions.
  const scope = [env.GOOGLE_CLIENT_ID, env.GOOGLE_SUB_HASH, env.GOOGLE_EMAIL_HASH];
  if (env.GOOGLE_EXTRA_ACCOUNTS) scope.push(env.GOOGLE_EXTRA_ACCOUNTS);
  return digest(enc.encode(JSON.stringify(["session", ...scope, value])));
}
export async function sessionId(req, env) {
  const value = token(req, AUTH);
  return value ? sessionDigest(value, env) : "";
}

export function sameSite(req, action) {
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
  let body;
  try { body = await readAuthJson(req, n); } catch { return failure(400); }
  if (typeof body?.slot !== "string" || !/^[a-f0-9]{16}$/.test(body.slot)) return failure(409);
  const name = CHALLENGE + "-" + body.slot;
  const value = token(req, name);
  if (!value) return failure(409);
  const nonce = await digest(enc.encode("login:" + value));
  if (!nonce.startsWith(body.slot)) return failure(409);
  let unavailable = false;
  const subject = await verifyGoogleIdToken(body?.credential, {
    onKeyUnavailable: () => { unavailable = true; },
    clientId: env.GOOGLE_CLIENT_ID, subjectHash: env.GOOGLE_SUB_HASH,
    emailHash: env.GOOGLE_EMAIL_HASH, nonce,
    additional: JSON.parse(env.GOOGLE_EXTRA_ACCOUNTS || "[]"),
  });
  if (!subject) return failure(unavailable ? 503 : 403);
  const account = await digest(enc.encode("profile:google:" + subject));
  const original = subject === env.GOOGLE_SUB_HASH.toLowerCase();
  const key = randomToken();
  const session = await sessionDigest(key, env);
  const previous = await sessionId(req, env);
  if (!await store.openSession(nonce, session, body.transition === true, account, original, previous)) return failure(409);
  headers.append("Set-Cookie", cookie(name, "", 0));
  // The browser session keeps a running tab working. Only a fresh Google
  // exchange grants one navigation to the terminal, enforced by the store.
  headers.append("Set-Cookie", cookie(AUTH, key));
  return new Response(null, {status:204, headers});
}

export async function signOut(req, env, store, defaults) {
  if (!sameSite(req, "update")) return new Response(null, {status:403, headers:defaults});
  const session = await sessionId(req, env);
  if (session && !await store.closeSession(session,req.headers.get("X-Dream-Profile")))
    return new Response(null,{status:412,headers:defaults});
  return signedOut(req, defaults);
}

export function signedOut(req, defaults) {
  const headers = new Headers(defaults);
  headers.append("Set-Cookie", cookie(AUTH, "", 0));
  clearChallenges(req, headers);
  return new Response(null, {status:204, headers});
}

const client = String.raw`
(() => {
  const node = document.currentScript;
  const stage = document.getElementById("google-login");
  const status = document.getElementById("login-status");
  const show = message => { status.textContent = message; };
  let waiting = false;
  function symbolHash() {
    try {
      const id = decodeURIComponent(location.hash.slice(1));
      if (/^[si]:[A-Z0-9.$_^-]{1,25}$/.test(id)) return "#" + encodeURIComponent(id);
    } catch {}
    return "";
  }
  function retry(message) {
    show(message + " ");
    const link = document.createElement("a");
    link.href = "/login" + symbolHash();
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
        body:JSON.stringify({credential,transition,slot:node.dataset.challenge.slice(0,16)})
      });
      if (res.status === 204) {
        show(transition ? "" : "正在打开终端…");
        if (transition) {
          // Never hold an authenticated user on a failed or throttled animation.
          try {
            await Promise.race([window.dreamDeparture(), new Promise(done => setTimeout(done, 1100))]);
          } catch {}
        }
        location.replace("/market" + symbolHash());
        return;
      }
      if (res.status === 409) retry("登录已超时。");
      else if (res.status === 429) retry("登录次数较多，请稍等一分钟再试。");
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
        type:"standard", theme:"outline", size:"medium", text:"continue_with",
        shape:"pill", width:224, logo_alignment:"left", locale:"zh_CN"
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

export async function loginPage(req, env, defaults, timeZone) {
  if (!/^[\w.-]+\.apps\.googleusercontent\.com$/.test(env.GOOGLE_CLIENT_ID) ||
      !login.includes("</body>")) return new Response(null, {status:503, headers:defaults});
  const value = randomToken();
  const challenge = await digest(enc.encode("login:" + value));
  const nonce = randomToken();
  const tag = '<script nonce="' + nonce + '"';
  const boot = tag + ' data-client="' + env.GOOGLE_CLIENT_ID + '" data-challenge="' +
    challenge + '">' + client + '</script>';
  const clock = tag + ' data-login data-zone="' + (timeZone || "") + '">' + clocks + '</script>';
  const html = login.replaceAll("<script>", tag + ">")
    .replace("<!-- world-clocks -->", () => clock).replace("</body>", () => boot + "</body>");
  const headers = new Headers(defaults);
  clearChallenges(req, headers, 7);
  headers.append("Set-Cookie", cookie(CHALLENGE + "-" + challenge.slice(0,16), value, LOGIN_SECONDS));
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
