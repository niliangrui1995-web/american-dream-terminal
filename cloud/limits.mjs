import {digest} from "./access.mjs";

// Workers Rate Limiting is per Cloudflare location. Keep the fallback small
// and local to one isolate if a binding is temporarily unavailable.
const state = new WeakMap(), encoder = new TextEncoder();
const minute = 60_000, capacity = 4096;

function cache(env) {
  if (!state.has(env)) state.set(env, {buckets:new Map(), reported:new Map()});
  return state.get(env);
}

function fallback(env,key,max) {
  const {buckets}=cache(env), now=Date.now();
  let row=buckets.get(key);
  if (!row || now>=row.until) {
    buckets.delete(key);
    if (buckets.size>=capacity) buckets.delete(buckets.keys().next().value);
    row={count:0,until:now+minute};
    buckets.set(key,row);
  }
  return ++row.count<=max;
}

// Only the platform's client address participates, never an arbitrary
// forwarded chain, cookie, account, user-supplied path or query parameter.
export async function withinLimit(req,env,path) {
  const login=path==="/auth/google";
  const bucket=login ? "login" : path==="/api/security" ? "security" :
    path==="/api/profile" ? "profile" : path==="/api/logo" ? "logo" :
    path==="/api/update/status" ? "updates" : path.startsWith("/api/") ? "api" :
    path==="/" || path==="/login" || path==="/index.html" ? "page" : "";
  if (!bucket) return true;
  const ip=req.headers.get("CF-Connecting-IP") || "unknown";
  const key=await digest(encoder.encode([env.HOST,bucket,ip].join("|")));
  const binding=login ? env.AUTH_RATE : env.API_RATE;
  if (binding) {
    try {
      const result=await binding.limit({key});
      if (typeof result?.success==="boolean") return result.success;
    } catch { /* retain a local limit during a provider outage */ }
  }
  return fallback(env,key,login ? 20 : 600);
}

// A burst of denied traffic must not cause a write or RPC per request.
// Keep the first five login failures to detect a burst, then sample.
export async function reportDenial(env,store,kind,ctx) {
  const {reported}=cache(env), now=Date.now();
  const row=reported.get(kind);
  if (row && now<row.until) {
    if (kind!=="login_failed" || row.count>=5) return;
    row.count++;
  } else reported.set(kind,{count:1,until:now+30_000});
  const send=async()=>{ try { await store.recordDenial(kind); } catch {} };
  if (ctx?.waitUntil) ctx.waitUntil(send());
  else await send();
}
