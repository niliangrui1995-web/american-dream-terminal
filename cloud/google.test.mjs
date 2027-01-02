import test from "node:test";
import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, sign } from "node:crypto";
import { readAuthJson } from "./google.mjs";

const epoch = 1800000000;
const sha = value => createHash("sha256").update(value).digest("hex");
const b64 = object => Buffer.from(JSON.stringify(object)).toString("base64url");
const options = {
  clientId: "test.apps.googleusercontent.com",
  subjectHash: sha("user-A"),
  emailHash: sha("trader@example.invalid"),
  nonce: "one-use-test-challenge"
};
const claims = {
  iss:"https://accounts.google.com", aud:options.clientId, azp:options.clientId,
  sub:"user-A", email:"  Trader@Example.invalid  ", email_verified:true,
  nonce:options.nonce, iat:epoch, exp:epoch+3600
};

function testKey(kid) {
  const { publicKey, privateKey } = generateKeyPairSync("rsa", { modulusLength:2048 });
  return { privateKey, jwk: { ...publicKey.export({format:"jwk"}), alg:"RS256", use:"sig", kid } };
}

const a = testKey("first");
const b = testKey("next");

function issue(fields={}, header={}, signer=a) {
  const head = b64({ alg:"RS256", typ:"JWT", kid:signer.jwk.kid, ...header });
  const body = b64({ ...claims, ...fields });
  const unsigned = head + "." + body;
  return unsigned + "." + sign("RSA-SHA256", Buffer.from(unsigned), signer.privateKey).toString("base64url");
}

function answer(keys=[a.jwk], headers={}) {
  return new Response(JSON.stringify({ keys }), {
    headers: { "Content-Type":"application/json", "Cache-Control":"public, max-age=600", ...headers }
  });
}

let sequence = 0;
async function harness(t, serve=() => answer()) {
  const calls = [];
  const time = { now:epoch*1000 };
  t.mock.method(Date, "now", () => time.now);
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url, init });
    return serve(calls.length);
  });
  const { verifyGoogleIdToken: verify } = await import("./google.mjs?test=" + ++sequence);
  return { verify, calls, time };
}

test("one account, both issuer forms, optional azp, normalized email and fixed JWKS URL", async t => {
  const { verify, calls } = await harness(t);
  assert.equal(await verify(issue(), options), options.subjectHash);
  assert.equal(await verify(issue({iss:"accounts.google.com",azp:undefined}), options), options.subjectHash);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "https://www.googleapis.com/oauth2/v3/certs");
  assert.equal(calls[0].init.redirect, "error");
  assert.deepEqual(calls[0].init.headers, { Accept:"application/json" });
  assert.equal(calls[0].init.body, undefined);
});

test("a different subject or a different email is denied even with a valid signature", async t => {
  const { verify } = await harness(t);
  assert.equal(await verify(issue({sub:"user-a"}), options), false);
  assert.equal(await verify(issue({email:"other@example.invalid"}), options), false);
  assert.equal(await verify(issue(), {...options,subjectHash:sha("someone")}), false);
  assert.equal(await verify(issue(), {...options,emailHash:sha("someone")}), false);
});

test("claims and server enrollment are required, strictly typed, and time bounded", async t => {
  const { verify, calls } = await harness(t);
  for (const field of [
    { iss:"https://accounts.google.com.invalid" }, { aud:"other" }, { aud:[options.clientId] },
    { azp:"other" }, { azp:null }, { nonce:undefined }, { nonce:"different" },
    { email_verified:false }, { email_verified:"true" }, { email:undefined }, { sub:1 },
    { iat:epoch+1 }, { iat:epoch-1 }, { iat:undefined }, { iat:String(epoch) },
    { exp:epoch }, { exp:epoch-1 }, { exp:undefined }, { exp:String(epoch+10) },
    { nbf:epoch+3 }, { nbf:"0" }, { sub:" ".repeat(256) }
  ]) assert.equal(await verify(issue(field), options), false, Object.keys(field)[0]);
  const token = issue();
  for (const field of Object.keys(options)) {
    assert.equal(await verify(token, {...options,[field]:undefined}), false);
    assert.equal(await verify(token, {...options,[field]:""}), false);
  }
  assert.equal(await verify(token), false);
  assert.equal(calls.length, 0);
});

test("reject malformed JWTs, key-source overrides and unsupported algorithms before fetching", async t => {
  const { verify, calls } = await harness(t);
  for (const token of [undefined, null, [], "", "x".repeat(16385), "aaa", ".b.c", issue()+"=", issue()+".x"]) {
    assert.equal(await verify(token, options), false);
  }
  for (const header of [
    {alg:"none"}, {alg:"HS256"}, {alg:"RS512"}, {kid:undefined}, {kid:""},
    {kid:{}}, {crit:["unknown"]}, {jku:"https://example.invalid"}, {jwk:b.jwk}, {x5u:"https://example.invalid"}
  ]) assert.equal(await verify(issue({},header), options), false);
  assert.equal(calls.length, 0);
});

test("incorrect signature, changed signed bytes and unrecognized key fail", async t => {
  const { verify } = await harness(t);
  assert.equal(await verify(issue({}, {kid:"first"}, b), options), false);
  const [head, , sig] = issue().split(".");
  const changed = head+"."+b64({...claims,exp:epoch+120})+"."+sig;
  assert.equal(await verify(changed, options), false);
  assert.equal(await verify(issue({}, {kid:"unrecognized"}), options), false);
});

test("key rotation is supported and repeated arbitrary misses are bounded", async t => {
  const { verify, calls, time } = await harness(t, n => answer(n===1 ? [a.jwk] : [b.jwk]));
  assert.equal(await verify(issue(), options), options.subjectHash);
  assert.equal(await verify(issue({}, {}, b), options), options.subjectHash);
  assert.equal(await verify(issue(), options), false);
  assert.equal(await verify(issue({}, {kid:"another"}), options), false);
  assert.equal(calls.length, 2);
  time.now += 61000;
  assert.equal(await verify(issue({}, {kid:"unknown"}), options), false);
  assert.equal(calls.length, 3);
});

test("a failed key rollover remains a service error throughout the refresh cooldown",async t=>{
  const {verify,calls,time}=await harness(t,n=>n===2?new Response(null,{status:503}):
    answer([n===1?a.jwk:b.jwk],{"Cache-Control":"public, max-age=300"}));
  let unavailable=0;
  const opts={...options,onKeyUnavailable:()=>unavailable++};
  assert.equal(await verify(issue(),opts),options.subjectHash);
  const next=issue({}, {}, b);
  assert.equal(await verify(next,opts),false);
  assert.equal(await verify(next,opts),false);
  assert.equal(await verify(issue(),opts),options.subjectHash);
  assert.equal(calls.length,2);
  assert.equal(unavailable,2);
  time.now+=61000;
  assert.equal(await verify(next,opts),options.subjectHash);
  assert.equal(calls.length,3);
});

test("respect max-age and Age, never fall back to an expired key after HTTP failure", async t => {
  const { verify, calls, time } = await harness(t, n => n===1 ?
    answer([a.jwk], {"Cache-Control":"public, max-age=65, must-revalidate",Age:"60"}) :
    new Response(null,{status:503}));
  const token = issue();
  assert.equal(await verify(token, options), options.subjectHash);
  time.now += 4999;
  assert.equal(await verify(token, options), options.subjectHash);
  time.now += 1;
  let unavailable=0;
  const checked={...options,onKeyUnavailable:()=>unavailable++};
  assert.equal(await verify(token, checked), false);
  assert.equal(await verify("malformed", checked), false);
  assert.equal(unavailable,1);
  assert.equal(calls.length, 2);
});

test("a key set marked no-store is usable only for the current check", async t => {
  const { verify, calls } = await harness(t, () => answer([a.jwk], {"Cache-Control":"no-store, max-age=86400"}));
  assert.equal(await verify(issue(), options), options.subjectHash);
  assert.equal(await verify(issue(), options), options.subjectHash);
  assert.equal(calls.length, 2);
});

test("login JSON is decoded as strict UTF-8 within the supplied byte budget", async () => {
  const data = {credential:"fixture", label:"测试"};
  const bytes = Buffer.from(JSON.stringify(data));
  const request = () => new Request("https://example.invalid/", {method:"POST", body:bytes});
  assert.deepEqual(await readAuthJson(request(), bytes.length), data);
  await assert.rejects(readAuthJson(request(), bytes.length - 1), RangeError);
  await assert.rejects(readAuthJson(new Response(Uint8Array.of(34, 255, 34)), 3), TypeError);
});

test("public keys must have a JSON media type and respect the declared and streamed limits", async t => {
  const limit = 128 * 1024;
  const keys = Buffer.from(JSON.stringify({keys:[a.jwk]}));
  let cancelled = false;
  const cases = [
    () => answer([a.jwk], {"Content-Type":"text/plain"}),
    () => answer([a.jwk], {"Content-Length":String(limit + 1)}),
    () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(keys);
        controller.enqueue(Buffer.alloc(limit - keys.length + 1, 32));
      },
      cancel() { cancelled = true; }
    }), {headers:{"Content-Type":"application/json"}}),
    () => new Response(Buffer.concat([keys, Buffer.alloc(limit - keys.length, 32)]),
      {headers:{"Content-Type":"application/jwk-set+json; charset=utf-8"}})
  ];
  const { verify, calls } = await harness(t, n => cases[n-1]());
  const token = issue();
  for (let i=0; i<3; i++) assert.equal(await verify(token, options), false);
  assert.equal(cancelled, true);
  assert.equal(await verify(token, options), options.subjectHash);
  assert.equal(calls.length, cases.length);
});

test("HTTP errors, certificate failures, duplicate key IDs and malformed JWKS deny access", async t => {
  const responses = [
    () => { throw new TypeError("test certificate error"); },
    () => new Response(null,{status:302,headers:{Location:"https://example.invalid"}}),
    () => new Response(null,{status:429}), () => new Response("invalid"),
    () => answer([]), () => answer([a.jwk, a.jwk]),
    () => answer([{...a.jwk,alg:"RS512"}]), () => answer([{...a.jwk,use:"enc"}]),
    () => answer([{...a.jwk,n:"invalid"}])
  ];
  const { verify } = await harness(t, n => responses[n-1]());
  const token = issue();
  for (let i=0;i<responses.length;i++) assert.equal(await verify(token, options), false);
});

test("expiry is rechecked after waiting for the public keys", async t => {
  const { verify, time } = await harness(t, () => {
    time.now += 2000;
    return answer();
  });
  assert.equal(await verify(issue({exp:epoch+1}), options), false);
});
