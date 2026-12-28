// Signed-in route coverage lives in worker.test.mjs. No test contacts a remote host.
import {test} from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {companyLogo} from "./logos.mjs";

const tag=b=>createHash("sha256").update(b).digest("base64url");
const url="https://logoapi.sh/icon/example.com.png?size=128";

test("all approved issuer origins are recognized, and no credential fields are forwarded",async t=>{
  const manifest=JSON.parse(readFileSync(new URL("../company_logos.json",import.meta.url),"utf8"));
  const list=Object.values(manifest).filter(([,style])=>style!=="inline");
  const origins=new Set(list.map(([,s,src])=>src.startsWith("https://")?new URL(src).host:
    src.startsWith("!")?"icon.horse":"logoapi.sh"));
  const calls=[];
  t.mock.method(globalThis,"fetch",async (endpoint,init)=>{
    calls.push([endpoint,init]);
    return new Response(endpoint);
  });
  for(const host of origins){
    const asset="https://"+host+"/favicon.png";
    const record=[asset,tag(asset),"image/png"];
    const image=await companyLogo(record);
    assert.equal(image,"data:image/png;base64,"+Buffer.from(asset).toString("base64"),host);
    assert.equal(await companyLogo(record),image);
  }
  assert.equal(calls.length,origins.size);
  for(const [,init] of calls){
    assert.equal(init.redirect,"error");
    assert.deepEqual(Object.keys(init.headers).sort(),["Accept","User-Agent"]);
  }
});

test("a missing reference, changed bitmap, download error or oversized response leaves a letter",async t=>{
  const responses=[
    ()=>new Response("not the reviewed image"),
    ()=>Response.redirect("https://example.com/"),
    ()=>new Response(null,{status:404}),
    ()=>{throw new Error("unavailable")},
    ()=>new Response("image",{headers:{"Content-Length":"196609"}}),
    ()=>new Response(new Uint8Array(196609))
  ];
  let n=0;
  t.mock.method(globalThis,"fetch",async ()=>responses[n++]());
  for(const input of [null,[],[url,tag("a"),"image/svg+xml"],["https://example.com/",tag("a"),"image/png"],
      ["http://logoapi.sh/icon/example.com",tag("a"),"image/png"],[url,"old","image/png"]]){
    assert.equal(await companyLogo(input),null);
  }
  assert.equal(n,0);
  for(let i=0;i<responses.length;i++){
    const record=[url,tag("reviewed "+i),"image/png"];
    assert.equal(await companyLogo(record),null);
    assert.equal(await companyLogo(record),null);
  }
  assert.equal(n,responses.length);
});
