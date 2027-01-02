// Node 22.15+ runs real SQLite and Web Crypto, with a tiny adapter for Workers RPC.
import { test } from "node:test";
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { createHash, generateKeyPairSync, randomBytes, sign, timingSafeEqual } from "node:crypto";
import { gzipSync, gunzipSync } from "node:zlib";
import { Script } from "node:vm";

const hooks = registerHooks({
  resolve(name, ctx, next) {
    if (name === "cloudflare:workers") return {url:name, shortCircuit:true};
    if (name === "./clocks.txt" || name === "./dream.svg") {
      const file=name === "./clocks.txt" ? "clocks.js" : "dream.svg";
      return {url:new URL("../web/"+file,import.meta.url).href,shortCircuit:true};
    }
    return next(name, ctx);
  },
  load(url, ctx, next) {
    if (url === "cloudflare:workers") return {
      format:"module", shortCircuit:true,
      source:"export class DurableObject { constructor(ctx, env) {this.ctx=ctx; this.env=env;} }"
    };
    if (url.endsWith("/login.html") || url.endsWith("/web/clocks.js") || url.endsWith("/web/dream.svg")) return {
      format:"module", shortCircuit:true,
      source:"export default " + JSON.stringify(readFileSync(new URL(url), "utf8"))
    };
    return next(url,ctx);
  }
});
const { default: worker, TerminalStore } = await import("./worker.mjs");
hooks.deregister();
const sha = data => createHash("sha256").update(data).digest("hex");
const encode = data => Buffer.from(JSON.stringify(data)).toString("base64url");
const origin = "https://private.example";
const publisher = randomBytes(32).toString("base64url");
const logoData = Buffer.from("offline issuer artwork");
const logoTag = createHash("sha256").update(logoData).digest("base64url");
const logoSource = "https://logoapi.sh/icon/example.com.png?size=128";
const forecastPath = "/api/valuation?id=s:SPCX&feed=forecast";
const {privateKey, publicKey} = generateKeyPairSync("rsa", {modulusLength:2048});
const jwk = {...publicKey.export({format:"jwk"}), kid:"test", use:"sig", alg:"RS256"};

function setup(t) {
  const db = new DatabaseSync(":memory:");
  t.after(() => db.close());
  const charts=[],logos=[],forecasts=[];
  t.mock.method(globalThis, "fetch", async (url,options) => {
    if(url===logoSource){
      logos.push({url,options});
      return new Response(logoData, {headers:{"Content-Type":"image/png"}});
    }
    if (url==="https://api.nasdaq.com/api/quote/SPCX/chart?assetclass=stocks") {
      charts.push({url,options});
      return Response.json({data:{symbol:"SPCX",previousClose:"$81.00",
        chart:[{x:1782882000000,z:{dateTime:"5:00 AM ET"},y:82}]}});
    }
    if (url==="https://query1.finance.yahoo.com/v8/finance/chart/%5ENDX?interval=1m&range=1d&includePrePost=false") {
      charts.push({url,options});
      return Response.json({chart:{result:[{meta:{symbol:"^NDX",currency:"USD",instrumentType:"INDEX",
        exchangeTimezoneName:"America/New_York",dataGranularity:"1m"},timestamp:[1782912600],
        indicators:{quote:[{close:[25410.2]}]}}]}});
    }
    if (url==="https://api.nasdaq.com/api/analyst/SPCX/earnings-forecast") {
      forecasts.push({url,options});
      return Response.json({data:{symbol:"SPCX",quarterlyForecast:{rows:[
        {fiscalEnd:"Dec 2026",consensusEPSForecast:2.94,noOfEstimates:10}
      ]}}});
    }
    assert.equal(url, "https://www.googleapis.com/oauth2/v3/certs");
    return Response.json({keys:[jwk]}, {headers:{"Cache-Control":"public, max-age=30"}});
  });
  if (!crypto.subtle.timingSafeEqual) {
    crypto.subtle.timingSafeEqual = timingSafeEqual;
    t.after(() => {delete crypto.subtle.timingSafeEqual;});
  }
  const storage = {
    sql:{exec(stmt,...args) {
      const rows = db.prepare(stmt).all(...args.map(a => a instanceof ArrayBuffer ? new Uint8Array(a) : a));
      return {toArray:()=>rows, one(){ assert.equal(rows.length,1);return rows[0]; }};
    }},
    transactionSync(fn) {
      db.exec("BEGIN");
      try { const r=fn();db.exec("COMMIT");return r; }
      catch (error) {db.exec("ROLLBACK");throw error;}
    }
  };
  const ctx={storage, blockConcurrencyWhile:fn=>fn()};
  let store = new TerminalStore(ctx,{});
  const env = {
    STATE:{getByName:()=>store}, HOST:"private.example", WORKSPACE:"demo",
    PUBLISH_HASH:sha(publisher), GOOGLE_CLIENT_ID:"test.apps.googleusercontent.com",
    GOOGLE_SUB_HASH:sha("owner"), GOOGLE_EMAIL_HASH:sha("test@example.invalid")
  };
  const get = (p,headers={})=>worker.fetch(new Request(origin+p, {headers}),env);
  const post = (p,body,headers={})=>worker.fetch(new Request(origin+p,{
    method:"POST", body, headers:{"Content-Length":String(Buffer.byteLength(body)),...headers}
  }),env);
  const auth = (cookie,credential,fields={},transition=false,slot=cookie.match(/dream-challenge-([a-f0-9]+)/)?.[1]) =>
    post("/auth/google",JSON.stringify({credential,transition,slot}),{
    origin,cookie,"Content-Type":"application/json","X-Atlas-Request":"google",...fields
  });
  const bridge = (path,body,fields={})=>post("/bridge/"+path,body,{Authorization:"Bearer "+publisher,...fields});
  return {get,post,auth,bridge,db,env,charts,logos,forecasts,
    get store(){return store},restart(){store=new TerminalStore(ctx,{})}};
}

// Use the real snapshot reader for navigation tests without building a market.
function seedPage(app,body) {
  const script=gzipSync("const loaded=true;");
  const site=frame({"index.html":body,"app.js":script}), sum=sha(site);
  const end=4+site.readUInt32BE(0);
  app.db.prepare("INSERT INTO blocks VALUES(?,?,?,?,?,?)").run("site",sum,"",2,
    site.toString("utf8",4,end),site.subarray(end));
  app.db.prepare("INSERT INTO control VALUES(?,?)").run("snapshot",
    JSON.stringify({revision:"test",info:{},active:{site:sum}}));
}

test("one RPC per private read, with fresh authentication even on a warm or restarted store",async t=>{
  const app=setup(t), cookie=await signIn(app);
  const body=gzipSync("<html data-published>session</html>");
  seedPage(app,body);
  const rpc=[];
  app.env.STATE.getByName=()=>new Proxy(app.store,{
    get(target,key) {
      return (...args)=>{rpc.push(key);return target[key](...args)};
    }
  });
  const sql=t.mock.method(app.store.db,"exec");
  const read=async (path,status)=>{
    rpc.length=0;
    sql.mock.resetCalls();
    const response=await app.get(path,{cookie});
    assert.equal(response.status,status,path);
    assert.equal(rpc.length,1,path);
    return response;
  };
  const count=part=>sql.mock.calls.filter(c=>c.arguments[0].includes(part)).length;
  assert.equal(await (await read("/market",200)).text(),gunzipSync(body).toString());
  assert.equal(count("SELECT idx"),1);
  assert.equal(count("FROM control"),2); // profile and active publication
  await read("/market",303);
  const script=async()=>gunzipSync(await (await read("/app.js",200)).arrayBuffer()).toString();
  assert.equal(await script(),"const loaded=true;");
  assert.equal(count("FROM google_sessions"),1);
  assert.equal(count("FROM control"),0);
  assert.equal(count("SELECT idx"),0);
  await read("/api/bars",400);
  await read("/unknown",404);
  app.restart();
  assert.equal(await script(),"const loaded=true;");
  assert.equal(count("FROM control"),1);
  assert.equal(count("SELECT idx"),1);
  app.db.exec("UPDATE google_sessions SET expires=0");
  for (const path of ["/app.js","/api/bars","/unknown","/api/timezone","/api/quotes",
    "/api/intraday?id=s:SPCX&feed=nasdaq",forecastPath,"/api/logo?id=s:SPCX&v="+logoTag]) {
    await read(path,401);
    assert.equal(count("FROM google_sessions"),1);
    assert.equal(sql.mock.callCount(),1);
  }
  assert.equal(app.charts.length+app.forecasts.length+app.logos.length,0);
});

test("regular quotes and socket upgrades stay behind the original account and site boundary",async t=>{
  const app=setup(t),cookie=await signIn(app),route="/api/live";
  const html='<html data-published><meta name="dream-profile" content=""><meta content="connect-src \'self\'">'+
    '<script src="live.js"></script></html>';
  seedPage(app,gzipSync(html));
  const page=await app.get("/market",{cookie});
  assert.ok(page.headers.get("content-security-policy").includes("connect-src 'self' wss://private.example/api/live;"));
  assert.ok((await page.text()).includes("connect-src 'self' wss://private.example/api/live"));
  const socket={cookie,origin,Upgrade:"websocket"};
  assert.equal((await app.get(route,{origin,Upgrade:"websocket"})).status,401);
  assert.equal((await app.get(route,{...socket,origin:"https://other.invalid"})).status,403);
  assert.equal((await app.get(route,{...socket,"Sec-Fetch-Site":"cross-site"})).status,403);
  assert.equal((await app.get(route+"?ids=a",socket)).status,403);
  assert.equal((await app.get(route,{cookie,origin})).status,426);
  assert.equal((await app.get(route,socket)).status,409); // old snapshot lacks hours
  const h={cookie,origin,"Content-Type":"application/json","X-Atlas-Request":"live"};
  for(const [body,extra,code] of [['["s:ABC"]',{},409],['["s:ABC"]',{cookie:""},401],
    ['["s:ABC"]',{origin:"null"},403],['["s:ABC"]',{"X-Atlas-Request":"profile"},403],
    ['["s:ABC"]',{"Content-Length":"2"},400],['["s:ABC"]',{"Content-Type":"text/plain"},415],
    [" ".repeat(257),{},413],['["s:ABC","s:ABC"]',{},400],['["s:A","s:B","s:C","s:D","s:E","s:F","s:G"]',{},400]])
    assert.equal((await app.post(route,body,{...h,...extra})).status,code);
  app.db.exec("DELETE FROM google_sessions");
  assert.equal((await app.get(route,socket)).status,401);
  assert.equal((await app.post(route,'["s:ABC"]',h)).status,401);
});

test("large block indexes evict the least recently used entry without changing its data",t=>{
  const {db,store}=setup(t), session=sha("reader"), active={};
  db.prepare("INSERT INTO google_sessions VALUES(?,?)").run(session,Number.MAX_SAFE_INTEGER);
  const ids=["s:A","s:B","s:C","s:D","s:E"];
  for (const id of ids) {
    const slot="d"+[...id].reduce((b,c)=>(b*31+c.charCodeAt(0))%16,0);
    const body=Buffer.from(JSON.stringify({id,version:1,base:0,rows:[]}));
    const idx=JSON.stringify({["r:"+id]:[0,body.length]}).padEnd(120*1024);
    active[slot]=sha(body);
    db.prepare("INSERT INTO blocks VALUES(?,?,?,?,?,?)").run(slot,sha(body),"v1:1",1,idx,body);
  }
  db.prepare("INSERT INTO control VALUES(?,?)").run("snapshot",
    JSON.stringify({revision:"test",info:{version:1},active}));
  const sql=t.mock.method(store.db,"exec");
  const indexReads=()=>sql.mock.calls.filter(c=>c.arguments[0].includes("SELECT idx")).length;
  function read(id) {
    assert.equal(store.read(session,"/api/bars",id).meta.id,id);
  }
  ids.slice(0,4).forEach(read);
  read(ids[0]);
  read(ids[4]);
  read(ids[0]);
  assert.equal(indexReads(),5);
  read(ids[1]);
  assert.equal(indexReads(),6);
});

test("a staging batch shares the active pointer, while bridge readback always queries SQLite",async t=>{
  const app=setup(t), blob=frame({}), sum=sha(blob);
  const sql=t.mock.method(app.store.db,"exec");
  const reads=()=>sql.mock.calls.filter(c=>c.arguments[0].includes("FROM control")).length;
  for (const slot of ["h0","h1","h2"]) {
    const result=await app.bridge("block",blob,{"X-Block":slot,"X-Digest":sum,"X-History":sum});
    assert.equal(result.status,200);
  }
  assert.equal(reads(),1);
  for (const n of [2,3]) {
    const state=await (await app.bridge("state","{}")).json();
    assert.equal(state.inventory.length,3);
    assert.deepEqual(state.active,{});
    assert.equal(reads(),n);
  }
});

test("live deadline invalidates missed closing jobs without changing the published snapshot",t=>{
  const app=setup(t), {db}=app, session=sha("deadline-reader");
  db.prepare("INSERT INTO google_sessions VALUES(?,?)").run(session,Number.MAX_SAFE_INTEGER);
  const at=s=>Date.parse(s)/1000;
  const day="2026-12-24", next=at("2026-12-28T21:30:00Z"), later=at("2026-12-29T21:30:00Z");
  const final=at("2026-12-28T13:30:00Z");
  let clock=final;
  t.mock.method(Date,"now",()=>clock*1000);
  const info={asof:day,screen:{day,ready:true,stale:false,preliminary:true,step:3},
    update:{day,next,stages:[{},{},{},{at:final,name:"开盘前终核"}],
      deadlines:[["2026-12-28",next],["2026-12-29",later]]}};
  function save(){
    db.prepare("INSERT OR REPLACE INTO control VALUES(?,?)").run("snapshot",
      JSON.stringify({revision:"active",saved:100,info,active:{}}));
    app.restart(); // Direct fixture replacement bypasses publish().
  }
  save();
  const screen=()=>app.store.read(session,"/api/screen/status").value;
  const update=()=>app.store.read(session,"/api/update/status").value;
  assert.equal(screen().ready,true);
  clock+=899;
  assert.equal(screen().stale,false);
  clock++;
  assert.equal(update().overdue,"final");
  assert.equal(screen().ready,false);
  assert.equal(screen().waiting,false);
  assert.equal(app.store.read(session,"/api/screen").code,409);
  Object.assign(info.screen,{step:4,preliminary:false});
  save();
  clock=next-1;
  assert.equal(screen().stale,false);
  clock++;
  assert.equal(screen().expectedDay,"2026-12-28");
  assert.equal(screen().waiting,true);
  assert.equal(update().screening.ready,false);
  assert.equal(update().next,later);
  assert.equal(update().overdue,"market");
  assert.equal(update().cloud.saved,100);
  assert.equal(app.store.state().info.screen.ready,true);
  clock=later;
  assert.equal(screen().expectedDay,"2026-12-29");
  delete info.update.deadlines;
  save();
  assert.equal(screen().expectedDay,"2026-12-28");
  assert.equal(screen().stale,true);
});

function issue(nonce,fields={}) {
  const now=Math.floor(Date.now()/1000);
  const body = encode({
    iss:"https://accounts.google.com", aud:"test.apps.googleusercontent.com", nonce,
    sub:"owner", email:"test@example.invalid", email_verified:true, iat:now, exp:now+3600,...fields
  });
  const data = encode({typ:"JWT",alg:"RS256",kid:"test"})+"."+body;
  return data+"."+sign("RSA-SHA256", Buffer.from(data), privateKey).toString("base64url");
}
async function challenge(get) {
  const page=await get("/login");
  checkAccessHeaders(page,true);
  assert.equal(page.status,200);
  const raw = page.headers.get("Set-Cookie");
  assert.match(raw,/^__Host-dream-challenge-[a-f0-9]{16}=.{43}; Path=\/; Secure; HttpOnly; SameSite=Lax; Max-Age=900$/);
  const html = await page.text();
  assert.equal((html.match(/id="google-login"/g)||[]).length,1);
  assert.equal((html.match(/id="login-status"/g)||[]).length,1);
  const nonce = html.match(/data-challenge="([a-f0-9]{64})"/)[1];
  const csp = page.headers.get("Content-Security-Policy");
  for (const script of html.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)) {
    const id=script[1].match(/nonce="([\w-]+)"/)[1];
    assert.ok(csp.includes("'nonce-"+id+"'"));
    new Script(script[2]);
  }
  assert.ok(!html.includes(raw.split(";")[0].split("=")[1]));
  const slot=nonce.slice(0,16);
  assert.ok(raw.startsWith("__Host-dream-challenge-"+slot+"="));
  return {nonce,slot,cookie:raw.split(";")[0],token:issue(nonce)};
}
async function signIn(app,transition=false) {
  const {cookie, token} = await challenge(app.get);
  const res = await app.auth(cookie,token,{},transition);
  checkAccessHeaders(res);
  assert.ok(res.headers.getSetCookie().includes(cookie.split("=")[0]+"=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0"));
  assert.equal(res.status,204);
  const auth = res.headers.getSetCookie().find(v=>v.startsWith("__Host-dream-google="));
  assert.match(auth,/; Path=\/; Secure; HttpOnly; SameSite=Lax$/);
  return auth.split(";")[0];
}

// Exercise the actual login scripts with a controllable frame clock. Canvas
// appearance is checked in a browser. This fixture checks access and timing.
function opening({reduced=false,noCanvas=false,theme="light",width=1280,height=720,storage,day}={}) {
  const html=readFileSync(new URL("./login.html",import.meta.url),"utf8");
  let now=0,serial=0,draws=0;
  const frames=new Map(),timers=new Map(),nodes=new Map();
  const noop=()=>{},gradient=()=>({addColorStop:noop});
  const point=(...args)=>{
    if(!args.every(Number.isFinite))throw Error("non-finite canvas geometry");
  };
  const ctx=new Proxy({createLinearGradient:gradient,createRadialGradient:gradient,
    setTransform:point,translate:point,rotate:point,scale:point,moveTo:point,lineTo:point,fillRect:point,
    createImageData:(w,h)=>({data:new Uint8ClampedArray(w*h*4)}),
    clearRect:()=>draws++},{get:(obj,key)=>obj[key]??noop});
  const size={width,height,left:0,top:0,right:width,bottom:height};
  function node(id){
    if(!nodes.has(id)){
      const listeners=new Map(),attributes=new Map();
      nodes.set(id,{dataset:{},classList:{toggle:noop},style:{setProperty:noop},
        offsetTop:Math.round(.51*height),offsetWidth:Math.min(335,height*.36),
        hidden:false,inert:false,getContext:()=>noCanvas?null:ctx,
        getBoundingClientRect:()=>id===".masthead"?{bottom:height*.05+29}:node(id).hidden?{width:0,height:0}:size,
        setAttribute:(k,v)=>attributes.set(k,v),
        getAttribute:k=>attributes.get(k),removeAttribute:k=>attributes.delete(k),
        addEventListener:(k,fn)=>listeners.set(k,fn),removeEventListener:k=>listeners.delete(k),
        fire:(k,event={})=>listeners.get(k)?.(event),focus:()=>{document.activeElement=node(id)}});
    }
    return nodes.get(id);
  }
  const root=node("html"),access=node(".access"),window=node("window");
  if(day)root.dataset.localDay=day;
  root.dataset.theme=theme;
  const document=Object.assign(node("document"),{documentElement:root,body:node("body"),
    querySelector:node,getElementById:key=>node("#"+key),createElement:node});
  const scope={document,window,localStorage:storage,innerWidth:width,innerHeight:height,devicePixelRatio:1,
    matchMedia:()=>Object.assign(node("media"),{matches:reduced}),performance:{now:()=>now},
    Path2D:class{},requestAnimationFrame:fn=>{frames.set(++serial,fn);return serial;},
    cancelAnimationFrame:id=>frames.delete(id),clearTimeout:id=>timers.delete(id),
    setTimeout:(fn,delay)=>{timers.set(++serial,{fn,until:now+delay});return serial;}};
  const scripts=Array.from(html.matchAll(/<script>([\s\S]*?)<\/script>/g),m=>new Script(m[1]));
  assert.ok(scripts.length);
  for(const script of scripts) script.runInNewContext(scope);
  function advance(ms){
    const end=now+ms;
    while(now<end){
      now=Math.min(end,now+40);
      for(const [id,t] of [...timers])if(t.until<=now){timers.delete(id);t.fn();}
      for(const [id,fn] of [...frames]){frames.delete(id);fn(now);}
    }
  }
  return {root,document,window,access,node,advance,ctx,draws:()=>draws};
}

test("the full-width opening precedes the wordmark and Google button in both palettes",()=>{
  for(const config of [{theme:"light"},{theme:"dark",width:1920,height:1080}]){
    const f=opening(config);
    assert.equal(f.root.dataset.scene,"film");
    assert.equal(f.access.inert,true);
    f.advance(4000);
    assert.equal(f.root.dataset.scene,"film");
    assert.ok(f.draws()>1);
    f.root.dataset.theme=config.theme==="dark"?"light":"dark";
    f.window.fire("dreamthemechange");
    assert.equal(f.root.dataset.scene,"film");
    f.advance(1000);
    assert.equal(f.root.dataset.scene,"reveal");
    assert.equal(f.access.inert,true);
    f.advance(1300);
    assert.equal(f.root.dataset.scene,"ready");
    assert.equal(f.access.inert,false);
    f.node(".replay").fire("click");
    assert.equal(f.access.inert,true);
    f.node(".skip").fire("click");
    assert.equal(f.root.dataset.scene,"ready");
    assert.equal(f.access.inert,false);
    assert.equal(f.document.activeElement,f.node("#brand"));
  }
});

test("only a completed local-day opening shortens the next visit, with full replay and no login state",()=>{
  const data=new Map(),storage={getItem:k=>data.get(k),setItem:(k,v)=>data.set(k,v)};
  const args={storage,day:"2026-12-27"};
  const first=opening(args);
  first.advance(1500);
  assert.equal(data.size,0);
  first.advance(4800);
  assert.deepEqual([...data],[["dream.openingDay",args.day]]);
  const repeat=opening(args);
  repeat.advance(450);
  assert.equal(repeat.root.dataset.scene,"reveal");
  assert.equal(repeat.access.inert,true);
  repeat.advance(750);
  assert.equal(repeat.root.dataset.scene,"ready");
  assert.equal(repeat.access.inert,false);
  repeat.node(".replay").fire("click");
  repeat.advance(1600);
  assert.equal(repeat.root.dataset.scene,"film");
  const tomorrow=opening({...args,day:"2026-12-28"});
  tomorrow.advance(1500);
  assert.equal(tomorrow.root.dataset.scene,"film");
  const blocked=opening({storage:{getItem(){throw Error()},setItem(){throw Error()}}});
  blocked.node(".skip").fire("click");
  assert.equal(blocked.access.inert,false);
});

test("reduced motion, unavailable canvas and skipping never strand a user outside sign-in",()=>{
  for(const opt of [{noCanvas:true},{reduced:true}]){
    const f=opening(opt);
    assert.notEqual(f.root.dataset.scene,"film");
    assert.equal(f.access.inert,false);
  }
  const f=opening();
  f.node(".motion").fire("click");
  f.advance(6500);
  assert.equal(f.root.dataset.scene,"film");
  f.document.fire("keydown",{key:"Escape",preventDefault(){}});
  assert.equal(f.root.dataset.scene,"ready");
  assert.equal(f.access.inert,false);
  const broken=opening();
  broken.ctx.clearRect=()=>{throw Error("graphics context lost")};
  broken.advance(50);
  assert.equal(broken.root.dataset.scene,"ready");
  assert.equal(broken.access.inert,false);
});

test("leaving the full-screen title restores the original trace for the market handoff",async()=>{
  const f=opening({width:2560,height:960});
  const curve=f.node(".seal path");
  curve.setAttribute("d","entry-curve");
  f.node(".skip").fire("click");
  const departure=f.window.dreamDeparture();
  assert.equal(f.window.dreamDeparture(),departure);
  assert.equal(f.document.body.inert,true);
  f.advance(260);
  assert.match(curve.getAttribute("d"),/^M[-.0-9]+ [-.0-9]+(?:L[-.0-9]+ [-.0-9]+){6}$/);
  f.advance(500);
  await departure;
  assert.equal(curve.getAttribute("d"),"entry-curve");
  assert.equal(f.root.dataset.departing,"settled");
});

test("login and terminal share the exit curve and honor reduced motion",()=>{
  const login=readFileSync(new URL("./login.html",import.meta.url),"utf8");
  const terminal=readFileSync(new URL("../web/index.html",import.meta.url),"utf8");
  const curve=login.match(/<svg class="seal"[^>]+>[\s\S]*?<path[^>]* d="([^"]+)"/)?.[1];
  assert.ok(curve&&terminal.includes('d="'+curve+'"'));
  assert.match(terminal,/prefers-reduced-motion: no-preference/);
  assert.match(login,/prefers-reduced-motion: reduce/);
  assert.match(login,/window\.dreamDeparture\s*=/);
  assert.match(login,/aria-label="重播动画"/);
  assert.match(login,/aria-label="暂停动画"/);
});

test("the public masthead and tab share the terminal's mark without opening an asset route", async t=>{
  const {get}=setup(t);
  const page=await (await get("/login")).text();
  const mark=readFileSync(new URL("../web/dream.svg",import.meta.url),"utf8");
  const terminal=readFileSync(new URL("../web/index.html",import.meta.url),"utf8");
  const inline="data:image/svg+xml,"+encodeURIComponent(mark);
  assert.ok(page.includes('<img class="signature" src="'+inline+'"'));
  assert.ok(page.includes('<link rel="icon" type="image/svg+xml" href="'+inline+'"'));
  assert.doesNotMatch(page,/\.\.\/web\/dream\.svg/);
  assert.match(terminal,/<img [^>]*src="dream\.svg"/);
  assert.match(terminal,/<link rel="icon" [^>]*href="dream\.svg"/);
  assert.match(mark,/prefers-color-scheme:\s*dark/);
  assert.doesNotMatch(mark,/<(?:script|foreignObject|image|use)\b|\bhref\s*=|url\(/i);
  for (const file of ["/dream.svg","/dream.ico"]) assert.equal((await get(file)).status,401);
});

test("Google sign-in stays on one line without a personal profile or iframe margin",async t=>{
  const {get}=setup(t);
  const html=await (await get("/")).text();
  const js=html.match(/<script [^>]*data-challenge="[^"]+">([\s\S]*?)<\/script>/)[1];
  const mount={},notice={};
  let button;
  new Script(js).runInNewContext({
    document:{
      currentScript:{dataset:{}},getElementById:id=>id==="google-login"?mount:notice,
      createElement:()=>({}),head:{append:node=>node.onload()}
    },
    google:{accounts:{id:{initialize(){},renderButton:(target,options)=>{
      assert.equal(target,mount);
      button={...options};
    }}}},
    window:{addEventListener(){}},setTimeout(){},clearTimeout(){}
  });
  assert.deepEqual(button,{type:"standard",theme:"outline",size:"medium",text:"continue_with",
    shape:"pill",width:224,logo_alignment:"left",locale:"zh_CN"});
  const rule=html.match(/#google-login\s*\{([^}]+)\}/)[1];
  assert.match(rule,/overflow:hidden/);
  assert.match(rule,/color-scheme:only light/);
  assert.match(rule,/width:224px;height:32px/);
  assert.match(rule,/border-radius:999px/);
  assert.ok(html.indexOf('id="google-login"')<html.indexOf('class="instruction"'));
  assert.match(html,/仅限已授权账号/);
});

test("only a successful Google exchange animates, a failed animation never blocks navigation",async t=>{
  const {get}=setup(t);
  const html=await (await get("/login")).text();
  const script=html.match(/<script [^>]*data-challenge="[^"]+">([\s\S]*?)<\/script>/)[1];
  async function run({status=204,reduce=false,broken=false,stalled=false,hash=""}={}) {
    const calls=[], notice={}, timers=new Map();
    let callback,body;
    const page={
      google:{accounts:{id:{
        initialize:opts=>{assert.equal(opts.auto_select,false);callback=opts.callback;},renderButton:()=>{}
      }}},
      document:{
        currentScript:{dataset:{challenge:"abcd".repeat(16)}}, getElementById:()=>notice, createElement:()=>({}),
        head:{append:js=>js.onload()}
      },
      window:{
        addEventListener:()=>{},
        dreamDeparture:async()=>{
          calls.push("out");
          if (broken) throw Error("No graphics context");
          if (stalled) return new Promise(()=>{});
          await Promise.resolve();
          calls.push("finished");
        }
      },
      matchMedia:()=>({matches:reduce}), location:{hash,replace:url=>calls.push(url)},
      fetch:async(path,opts)=>{
        assert.equal(path,"/auth/google");
        body=JSON.parse(opts.body);
        return {status};
      },
      setTimeout(fn,delay){timers.set(delay,fn);return delay;},
      clearTimeout(delay){timers.delete(delay);}
    };
    new Script(script).runInNewContext(page);
    assert.equal(body,undefined);
    assert.deepEqual(calls,[]);
    const work=callback({credential:"test-only"});
    if (stalled) {
      await new Promise(done=>setImmediate(done));
      assert.deepEqual(calls,["out"]);
      timers.get(1100)();
    }
    await work;
    assert.equal(body.transition,!reduce);
    assert.equal(body.slot,"abcd".repeat(4));
    return calls;
  }
  assert.deepEqual(await run(),["out","finished","/market"]);
  assert.deepEqual(await run({reduce:true}),["/market"]);
  assert.deepEqual(await run({reduce:true,hash:"#s%3ABRK.B"}),["/market#s%3ABRK.B"]);
  assert.deepEqual(await run({reduce:true,hash:"#i:SPX"}),["/market#i%3ASPX"]);
  for(const hash of ["#%","https://other.example","#//other.example","#s%3AAAPL%26next=elsewhere"])
    assert.deepEqual(await run({reduce:true,hash}),["/market"]);
  assert.deepEqual(await run({status:403}),[]);
  assert.deepEqual(await run({broken:true}),["out","/market"]);
  assert.deepEqual(await run({stalled:true}),["out","/market"]);
});

test("only the login page is public and publishing is independently authenticated", async t => {
  const {get,post,bridge}=setup(t);
  const landing=await get("/");
  assert.equal(landing.status,200);
  assert.equal(landing.headers.get("Cache-Control"), "no-store");
  assert.match(await landing.text(), /accounts\.google\.com\/gsi\/client/);
  for (const path of ["/api/security","/api/screen", "/api/instruments", "/api/quotes","/api/bars?id=s:SPCX",
    "/api/timezone","/clocks.js","/zone-map.js","/timezones.json","/market-sync.js","/updates.js","/review.js","/review.css",
    forecastPath,"/api/valuation?id=s:SPCX&feed=reported","/valuation.js",
    "/api/actions?id=s:SPCX","/api/market-caps","/api/logo?id=s:SPCX&v="+logoTag,"/api/update/status","/api/screen/status",
    "/api/health","/api/sparks","/app.js","/company-names.local.json"]) {
    assert.equal((await get(path)).status,401,path);
  }
  assert.equal((await post("/login","")).status,405);
  assert.equal((await post("/bridge/state","{}")).status,401);
  assert.equal((await bridge("state","{}",{origin})).status,403);
  assert.equal((await bridge("state","{}")).status,200);
  assert.equal((await bridge("install","{}")).status,404);
  assert.equal((await bridge("block","bad",{"X-Block":"site","X-Digest":sha("bad")})).status,422);
  assert.equal((await get("/api/screen",{Authorization:"Bearer "+publisher})).status,401);
  assert.equal((await get("/api/screen",{cookie:"__Host-dream-entry=1"})).status,401);
});

test("only the request's validated clock zone can seed the initial theme, with no challenge on refresh",async t=>{
  const app=setup(t),{env,store}=app,before=store.state();
  const send=async(method,timezone,path="/login",headers={})=>{
    const request=new Request(origin+path,{method,headers:{"CF-Timezone":"Pacific/Honolulu",...headers}});
    Object.defineProperty(request,"cf",{value:{timezone,city:"test-city-private",latitude:"1",longitude:"2"}});
    return worker.fetch(request,env);
  };
  for(const [input,expected] of [["Asia/Makassar","Asia/Makassar"],["Etc/GMT+5","Etc/GMT+5"],
    ['Asia/Tokyo" data-bad="x',null],["Unknown/Place",null],[undefined,null]]){
    const page=await send("GET",input);
    checkAccessHeaders(page,true);
    const body=await page.text();
    assert.ok(body.includes(' data-login data-zone="'+(expected||"")+'">'));
    assert.ok(body.includes(readFileSync(new URL("../web/clocks.js",import.meta.url),"utf8")));
    assert.ok(body.indexOf(" data-login data-zone=")<body.indexOf("<style>"));
    assert.match(body,/id="localClock" hidden/);
    assert.doesNotMatch(body,/test-city-private|data-bad=|<!-- world-clocks -->/);
    const reply=await send("HEAD",input);
    checkAccessHeaders(reply);
    assert.equal(reply.status,204);
    assert.equal(reply.headers.get("X-Dream-Time-Zone"),expected);
    assert.equal(reply.headers.has("Set-Cookie"),false);
    assert.equal(await reply.text(),"");
  }
  assert.equal((await send("HEAD","Asia/Tokyo","/login?extra=1")).status,405);
  assert.deepEqual(store.state(),before);
  const terminal=readFileSync(new URL("../web/index.html",import.meta.url),"utf8");
  assert.ok(terminal.indexOf('src="clocks.js"')<terminal.indexOf("<style>"));
  assert.equal(terminal.match(/src="clocks\.js"/g).length,1);
  const cookie=await signIn(app);
  seedPage(app,gzipSync(terminal));
  const market=await send("GET","Asia/Makassar","/market",{cookie});
  assert.equal(market.status,200);
  assert.match(await market.text(),/src="clocks.js" data-zone="Asia\/Makassar"/);
});

test("only the publisher can fetch the fixed public Nasdaq close without passing credentials upstream",async t=>{
  const {get,post,bridge,store}=setup(t), path="/bridge/nasdaq-close";
  const before=store.state(), raw=Buffer.from('{"status":{"rCode":200},"data":{"rows":[]}}');
  const url="https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&offset=0&download=true";
  const wire=globalThis.fetch.mock;
  wire.mockImplementation(async (address,options)=>{
    assert.equal(address,url);
    assert.equal(options.redirect,"error");
    assert.deepEqual(options.headers,{"Accept":"application/json","User-Agent":"Mozilla/5.0"});
    return new Response(raw);
  });
  assert.equal((await get(path)).status,403);
  assert.equal((await post(path,"{}")).status,401);
  assert.equal((await bridge("nasdaq-close","{}",{origin})).status,403);
  assert.equal((await bridge("nasdaq-close?symbol=X","{}")).status,400);
  assert.equal((await bridge("nasdaq-close",'{"source":"X"}')).status,400);
  assert.equal((await bridge("nasdaq-close","[]")).status,400);
  assert.equal(wire.callCount(),0);
  const response=await bridge("nasdaq-close","{}",{Cookie:"test=private"});
  assert.equal(response.status,200);
  assert.equal(response.headers.get("Cache-Control"),"no-store");
  assert.deepEqual(Buffer.from(await response.arrayBuffer()),raw);
  assert.equal(wire.callCount(),1);
  for(const factory of [()=>new Response("private provider error",{status:503}),
    ()=>new Response("x",{headers:{"Content-Length":String(9*1024*1024)}}),
    ()=>new Response(new Uint8Array(8*1024*1024+1))]){
    wire.mockImplementation(async()=>factory());
    const rejected=await bridge("nasdaq-close","{}");
    assert.equal(rejected.status,502);
    assert.equal(await rejected.text(),"");
  }
  assert.deepEqual(store.state(),before);
});

test("the network time zone is per authenticated request, uncached and independent of the quote store", async t=>{
  const app=setup(t);
  const cookie=await signIn(app);
  const before=app.store.state();
  const zone=async cf=>{
    const request=new Request(origin+"/api/timezone",{headers:{cookie,
      "CF-Timezone":"Pacific/Honolulu","X-Forwarded-For":"192.0.2.1"}});
    Object.defineProperty(request,"cf",{value:cf});
    const result=await worker.fetch(request,app.env);
    assert.equal(result.status,200);
    checkAccessHeaders(result);
    return result.json();
  };
  for(const timeZone of ["America/New_York","Asia/Jakarta","Asia/Makassar","Asia/Jayapura",
    "America/Argentina/Buenos_Aires","Asia/Kathmandu","Etc/GMT+5","UTC"]) {
    assert.deepEqual(await zone({timezone:timeZone,city:"unused",latitude:"1",longitude:"2"}),{timeZone});
  }
  for(const timezone of [null,undefined,false,7,{},[],["Asia/Tokyo"],"","US/foo","-07:00","Bad/Zone"," / "])
    assert.deepEqual(await zone({timezone}),{timeZone:null});
  assert.deepEqual(await zone(undefined),{timeZone:null});
  assert.equal((await app.get("/api/timezone?region=unused",{cookie})).status,400);
  assert.equal((await app.post("/api/timezone","",{cookie})).status,405);
  assert.deepEqual(app.store.state(),before);
});

test("origin, physical browser challenge, verified Google account and one-time exchange are mandatory", async t=>{
  const {get,auth,db}=setup(t);
  const {cookie,token,nonce}=await challenge(get);
  assert.equal((await auth("",token)).status,409);
  assert.equal((await auth(cookie,token,{origin:"https://unrelated.example"})).status,403);
  assert.equal((await auth(cookie,token,{"Sec-Fetch-Site":"cross-site"})).status,403);
  assert.equal((await auth(cookie,token,{"X-Atlas-Request":""})).status,403);
  assert.equal((await auth(cookie,token,{"Content-Type":"text/plain"})).status,415);
  assert.equal((await auth(cookie,"x".repeat(20000))).status,413);
  for (const bad of ["",issue(nonce,{sub:"other"}),issue(nonce,{email:"other@example.invalid"}),
    issue(nonce,{email_verified:false}),issue("wrong")]) assert.equal((await auth(cookie,bad)).status,403);
  const results=await Promise.all([auth(cookie,token),auth(cookie,token)]);
  assert.deepEqual(results.map(r=>r.status).sort(),[204,409]);
  const rows=db.prepare("SELECT digest FROM google_sessions").all();
  assert.equal(rows.length,1);
  assert.match(rows[0].digest,/^[0-9a-f]{64}$/);
});

test("login tabs use independent challenges and keep only a bounded set of pending cookies",async t=>{
  const {get,auth}=setup(t);
  const a=await challenge(get), b=await challenge(get);
  const cookie=a.cookie+"; "+b.cookie;
  assert.notEqual(a.slot,b.slot);
  assert.equal((await auth(cookie,a.token,{},false,b.slot)).status,403);
  assert.equal((await auth(b.cookie,a.token,{},false,a.slot)).status,409);
  assert.equal((await auth(cookie,a.token,{},false,a.slot)).status,204);
  assert.equal((await auth(b.cookie,b.token,{},false,b.slot)).status,204);
  const many=Array.from({length:9},(_,n)=>"__Host-dream-challenge-"+n.toString().padStart(16,"0")+"=c");
  const next=await get("/",{cookie:[...many,"other=value"].join("; ")});
  const expired=next.headers.getSetCookie().filter(c=>c.endsWith("Max-Age=0"));
  assert.equal(expired.length,2);
  for (const c of expired) assert.match(c,/^__Host-dream-challenge-[a-f0-9]{16}=/);
});

test("one document per login, even for rapid reopens, with no automatic return to the market",async t=>{
  const app=setup(t);
  const body=gzipSync('<html data-published lang="zh-CN">quotes</html>');
  seedPage(app,body);
  const sql=t.mock.method(app.store.db,"exec");
  const reads=()=>sql.mock.calls.filter(c=>c.arguments[0].includes("substr(body")).length;
  const login=async path=>{
    const result=await app.get(path,{cookie});
    checkAccessHeaders(result,true);
    assert.match(await result.text(),/id="google-login"/);
  };
  const cookie=await signIn(app,true);
  const navigation={cookie,"Sec-Fetch-Site":"same-origin","Sec-Fetch-Mode":"navigate"};
  await login("/");
  await login("/index.html");
  for (const headers of [{},{...navigation,"Sec-Fetch-Site":"none"},
    {...navigation,"Sec-Fetch-Site":"cross-site"},{...navigation,"Sec-Fetch-Mode":"cors"}]) {
    const response=await app.get("/market",headers);
    assert.equal(response.status,303);
    assert.equal(response.headers.get("Location"),"/");
    assert.equal(await response.text(),"");
  }
  assert.equal((await app.get("/market?x",navigation)).status,303);
  assert.equal(reads(),0);
  const results=await Promise.all([app.get("/market",navigation),app.get("/market",navigation)]);
  assert.deepEqual(results.map(r=>r.status).sort(),[200,303]);
  assert.equal(reads(),1);
  assert.equal(await results.find(r=>r.status===200).text(),
    '<html data-published data-arriving="true" lang="zh-CN">quotes</html>');
  for(const path of ["/","/login","/index.html"]) await login(path);
  assert.equal((await app.get("/market",{cookie:cookie+"; __Host-dream-entry=1"})).status,303);
  for(const path of ["/api/instruments","/api/bars?id=s:SPCX","/api/screen","/api/timezone"])
    assert.equal((await app.get(path,navigation)).status,401);
  assert.equal(reads(),1);
  assert.equal((await app.get("/api/timezone",{cookie})).status,200);
});

test("the navigation window closes at thirty seconds and expires independently of market access",async t=>{
  const app=setup(t);
  let now=Date.now();
  t.mock.method(Date,"now",()=>now);
  const cookie=await signIn(app);
  now+=30000;
  assert.equal((await app.get("/market",{cookie})).status,303);
  const fresh=await signIn(app);
  assert.equal(app.db.prepare("SELECT COUNT(*) AS n FROM terminal_entries").get().n,1);
  assert.notEqual(fresh,cookie);
  app.db.exec("UPDATE google_sessions SET expires=0");
  assert.equal((await app.get("/market",{cookie:fresh})).status,303);
});

test("sessions are bound to the approved account and client", async t => {
  const app=setup(t);
  const cookie=await signIn(app);
  for (const name of ["GOOGLE_CLIENT_ID", "GOOGLE_SUB_HASH", "GOOGLE_EMAIL_HASH"]) {
    const expected=app.env[name];
    app.env[name]=sha("changed");
    assert.equal((await app.get("/api/health",{cookie})).status,401);
    assert.equal((await app.get("/market",{cookie})).status,303);
    app.env[name]=expected;
  }
});

test("logout revokes on the server and expired sessions cannot be reused", async t=>{
  const app=setup(t), {get,post,db}=app;
  const cookie=await signIn(app);
  // A verified owner with no uploaded snapshot sees a temporary outage.
  assert.equal((await get("/api/health",{cookie})).status,503);
  assert.equal((await post("/logout","",{cookie})).status,403);
  assert.equal((await post("/logout","",{cookie,origin,"X-Atlas-Request":"update"})).status,204);
  assert.equal((await get("/api/health",{cookie})).status,401);
  const next=await signIn(app);
  assert.notEqual(next,cookie);
  db.exec("UPDATE google_sessions SET expires=0");
  assert.equal((await get("/api/health",{cookie:next})).status,401);
});

const prefs={grid:true,tooltip:true,extremes:true,volume:true,upColor:"red",ma:[5,20],priceShare:82};
const scales={cycle:"week",ranges:{day:6,week:36,month:60,quarter:60,year:120}};
const secondary={sub:"other-321",email:"secondary@example.invalid"};
const guestEntry={subjectHash:sha(secondary.sub),emailHash:sha(secondary.email)};
const securities=new Map(["s:AAPL","s:NVDA","s:SPCX","s:BRK.B","i:SPX","s:XYZ"].map(id=>
  [id,id[0]==="i"?{}:{securityId:"US-"+sha(id).slice(0,24)}]));
const row=id=>[id,securities.get(id).securityId||""];
const sortedDefaults=["s:AAPL","s:NVDA"];
function setupProfiles(t){
  const app=setup(t);
  app.env.GOOGLE_EXTRA_ACCOUNTS=JSON.stringify([guestEntry]);
  const web=readFileSync(new URL("../web/index.html",import.meta.url),"utf8");
  const body=gzipSync(web.replace("<html ","<html data-published "));
  seedPage(app,body);
  const code=readFileSync(new URL("../web/profile.js",import.meta.url),"utf8");
  const cycles=Object.fromEntries(["day","week","month","quarter","year"].map(
    (k,i)=>[k,{min:[1,3,6,12,36][i],span:[6,36,60,60,60][i]}]));
  const build=new Script(code+"\ncreateAccountProfile").runInNewContext({CYCLES:cycles,TextEncoder});
  async function login(claims={}){
    const challengeInfo=await challenge(app.get);
    const r=await app.auth(challengeInfo.cookie,issue(challengeInfo.nonce,claims));
    assert.equal(r.status,204);
    const cookie=r.headers.getSetCookie().find(x=>x.startsWith("__Host-dream-google=")).split(";")[0];
    const market=await app.get("/market",{cookie});
    assert.equal(market.status,200);
    const html=await market.text();
    const seed=JSON.parse(decodeURIComponent(html.match(/<meta name="dream-profile" content="([^"]+)">/)[1]));
    const headers={cookie,"X-Atlas-Request":"profile","X-Dream-Profile":seed.tag};
    const get=(extra={})=>app.get("/api/profile",{...headers,...extra});
    const post=(payload,extra={})=>app.post("/api/profile",JSON.stringify(payload),
      {origin,"Content-Type":"application/json",...headers,...extra});
    return {cookie,seed,headers,get,post,html};
  }
  async function client(claims={},storage={},touchOnly=false,adoptLegacy=true){
    const user=await login(claims);
    const state={events:[],calls:[],changes:[],status:[],left:false,reads:[],timers:new Map(),source:user,
      notices:[],requests:[]};
    let n=0;
    const account=build(user.seed,{
      touchOnly,visible:()=>!state.hidden,later(fn,ms){state.timers.set(++n,{fn,ms});return n},cancel:id=>state.timers.delete(id),
      status:s=>state.status.push(s),leave:()=>state.left=true,id:()=>crypto.randomUUID(),
      decide:()=>state.choice,notice:message=>state.notices.push(message),
      replaceIssue:id=>state.replaceIssue===id,
      adoptLegacy:ids=>{state.unbound=[...ids];return adoptLegacy},
      signal:(tag,version)=>state.events.push({tag,version}),
      legacy:key=>{state.reads.push(key);return storage[key]},
      async request(tag,revision,body){
        if(body)state.requests.push(JSON.parse(body).request);
        if(state.offline)throw Error("offline");
        const result=body?await state.source.post(JSON.parse(body),{"X-Dream-Profile":tag}):
          await state.source.get({"X-Dream-Profile":tag,"X-Dream-Version":String(revision)});
        state.calls.push(result.status);
        if(body && state.loseReply){state.loseReply=false;throw Error("lost reply")}
        return result;
      }
    });
    const attach=map=>account.attach(map,sortedDefaults,prefs,v=>v,keys=>state.changes.push(...keys));
    attach(securities);
    return {...user,state,account,attach,watch:()=>Array.from(account.list("watch")),
      recent:()=>Array.from(account.list("recent")),save:async()=>assert.equal(await account.sync(),true)};
  }
  return {app,login,client};
}

const securityPath="/api/security";
function securityHeaders(user,revoke) {
  const headers={cookie:user.cookie,"X-Dream-Profile":user.seed.tag};
  return revoke ? {...headers,origin,"X-Atlas-Request":"update","X-Dream-Revoke":revoke} : headers;
}

test("edge limits separate polling, login and API traffic without touching publisher or logout",async t=>{
  const {app,login}=setupProfiles(t), user=await login(), calls=[];
  const blocked=async ({key})=>{calls.push(key);return {success:false}};
  app.env.API_RATE={limit:blocked};
  app.env.AUTH_RATE={limit:blocked};
  const client={"CF-Connecting-IP":"192.0.2.25",cookie:user.cookie};
  const read=path=>app.get(path,client);
  const response=await read("/api/bars?id=s:XYZ");
  assert.equal(response.status,429);
  assert.equal(response.headers.get("Retry-After"),"60");
  checkAccessHeaders(response);
  await app.get("/api/health",{...client,"X-Forwarded-For":"192.0.2.20",cookie:""});
  assert.equal(calls[0],calls[1]);
  for (const path of ["/api/profile","/api/logo",securityPath,"/api/update/status","/login"])
    assert.equal((await read(path)).status,429);
  assert.equal((await app.post("/auth/google","{}",client)).status,429);
  assert.equal(calls.length,8);
  assert.equal(new Set(calls).size,7);
  for (const key of calls) assert.match(key,/^[0-9a-f]{64}$/);
  const replies=await Promise.all(Array.from({length:3},()=>app.bridge("state","{}",client)));
  assert.ok(replies.every(r=>r.status===200));
  const state=await replies[0].json();
  assert.ok(!("audit" in state));
  assert.equal((await app.post("/logout","",{...client,origin,"X-Atlas-Request":"update"})).status,204);
  assert.equal(calls.length,8);
  const alerts=app.db.prepare("SELECT kind FROM security_events WHERE alert=1 ORDER BY kind").all();
  assert.deepEqual(alerts.map(r=>r.kind),["api_limited","login_limited"]);
});

test("a missing or unhealthy limiter has a finite, expiring fallback per client",async t=>{
  const app=setup(t), c={"CF-Connecting-IP":"192.0.2.4"};
  let now=Date.now();
  t.mock.method(Date,"now",()=>now);
  const attempt=headers=>app.post("/auth/google","{}",headers);
  for(let i=0;i<20;i++)assert.equal((await attempt(c)).status,403);
  app.env.AUTH_RATE={limit(){throw Error("offline")}};
  assert.equal((await attempt(c)).status,429);
  assert.equal((await attempt({"CF-Connecting-IP":"192.0.2.5"})).status,403);
  assert.equal((await app.get("/api/health",c)).status,401);
  now+=60000;
  assert.equal((await attempt(c)).status,403);
  app.env.API_RATE={limit:()=>({})};
  for(let i=0;i<600;i++)assert.equal((await app.get("/api/health",c)).status,401);
  assert.equal((await app.get("/api/health",c)).status,429);
  assert.equal((await app.get("/api/update/status",c)).status,401);
});

test("reject legacy transport before session or publication access, using only edge metadata",async t=>{
  const app=setup(t);
  for(const tlsVersion of ["SSLv3","TLSv1","TLSv1.0","TLSv1.1","TLSv1.2","TLSv1.3",undefined]){
    const req=new Request(origin+"/login",{method:"HEAD",headers:{"X-Forwarded-Proto":"http"}});
    Object.defineProperty(req,"cf",{value:{tlsVersion}});
    const accepted=!tlsVersion || ["TLSv1.2","TLSv1.3"].includes(tlsVersion);
    assert.equal((await worker.fetch(req,app.env)).status,accepted?204:403);
  }
});

test("only the original account sees aggregate alerts, without mixing them into publisher receipts",async t=>{
  const {app,login}=setupProfiles(t),user=await login(),guest=await login(secondary);
  const c=await challenge(app.get);
  for(let i=0;i<5;i++)assert.equal((await app.auth(c.cookie,"invalid")).status,403);
  assert.equal((await app.auth("",c.token)).status,409);
  assert.equal((await app.post("/bridge/state","{}")).status,401);
  assert.equal((await app.bridge("publish","{}")).status,422);
  assert.equal((await app.post(securityPath,"",securityHeaders(guest,"others"))).status,204);
  const report=async who=>(await (await app.get(securityPath,securityHeaders(who))).json()).audit;
  assert.equal(await report(guest),null);
  const audit=await report(user);
  assert.ok(audit.reviewedAt>0);
  assert.deepEqual(audit.events.filter(e=>e.alert).map(e=>e.kind).sort(),
    ["login_failed","publish_denied","publish_failed"]);
  assert.equal(audit.events.find(e=>e.kind==="login_failed").count,5);
  assert.equal(audit.events.find(e=>e.kind==="login_ok").count,2);
  assert.ok(audit.events.some(e=>e.kind==="revoke_others"));
  assert.ok(audit.events.every(e=>Object.keys(e).sort().join()==="alert,at,count,kind"));
  const state=await (await app.bridge("state","{}")).json();
  assert.equal(JSON.stringify(state).includes("login_failed"),false);
  app.restart();
  assert.deepEqual(await report(user),audit);
});

test("security logging failures leave login, inventory, publication and revocation available",async t=>{
  const app=setup(t);
  app.db.exec("CREATE TABLE security_events (broken INTEGER)");
  const cookie=await signIn(app);
  const {account}=app.db.prepare("SELECT account FROM profile_sessions").get();
  const {tag}=JSON.parse(app.db.prepare("SELECT v FROM control WHERE k=?").get("profile:"+account).v);
  const seed=seedPreview(app,"2026-12-24",2,{});
  assert.equal((await app.bridge("state","{}")).status,200);
  assert.equal(app.store.state().revision,seed.revision);
  const r=await app.get(securityPath,{cookie,"X-Dream-Profile":tag});
  assert.equal(r.status,200);
  assert.equal((await r.json()).audit,null);
  assert.equal((await app.post(securityPath,"",securityHeaders({cookie,seed:{tag}},"all"))).status,204);
  assert.equal((await app.get("/api/health",{cookie})).status,401);
});

test("failed publication RPCs preserve the previous revision and send one sampled alert",async t=>{
  const app=setup(t);
  const {revision}=seedPreview(app,"2026-12-24",2,{});
  t.mock.method(app.store,"publish",()=>{throw Error("temporary storage error")});
  for(let i=0;i<3;i++) assert.equal((await app.bridge("publish","{}")).status,503);
  assert.equal((await (await app.bridge("state","{}")).json()).revision,revision);
  const rows=app.db.prepare("SELECT kind,count FROM security_events WHERE alert=1").all();
  assert.deepEqual(rows.map(r=>[r.kind,r.count]),[["publish_failed",1]]);
});

test("edge notifications are independent of an unavailable logging RPC",async t=>{
  const app=setup(t), pending=[];
  app.env.API_RATE={limit:async()=>({success:false})};
  t.mock.method(app.store,"recordDenial",()=>{throw Error("storage unavailable")});
  const req=new Request(origin+"/api/update/status");
  const reply=await worker.fetch(req,app.env,{waitUntil:p=>pending.push(p)});
  assert.equal(reply.status,429);
  assert.equal(pending.length,1);
  await Promise.all(pending);
  assert.equal((await app.bridge("state","{}")).status,200);
});

test("a release notice follows a committed change, never a market refresh, replay or rejected promotion",t=>{
  const app=setup(t),{active,info,publish}=seedPreview(app,"2026-12-24",2,{});
  const records=()=>app.db.prepare("SELECT source,count FROM security_events WHERE kind='publish_changed' ORDER BY id").all()
    .map(r=>[r.source,r.count]);
  assert.equal(publish({...info,screen:{...info.screen,generated:2}},active),200);
  assert.equal(publish({...info,source:"b".repeat(40)},active),409);
  assert.deepEqual(records(),[["a".repeat(12),1]]);
  const update={...info,source:"c".repeat(40),screen:{...info.screen,generated:3}};
  assert.equal(publish(update,active),200);
  assert.equal(app.store.publish({...app.store.state(),previous:""}),200);
  assert.deepEqual(records(),[["a".repeat(12),1],["c".repeat(12),1]]);
});

test("security lists only active sessions of the current account, current first, without identifiers",async t=>{
  const {app,login}=setupProfiles(t);
  let now=Math.floor(Date.now()/1000);
  t.mock.method(Date,"now",()=>now*1000);
  const guest=await login(secondary),created=now,ttl=7*86400;
  const {account}=app.db.prepare("SELECT account FROM profile_sessions").get();
  await login();
  for(let i=1;i<=22;i++){
    now++;
    assert.equal(app.store.openSession(sha("nonce"+i),sha("guest"+i),false,account,false),true);
  }
  app.db.prepare("UPDATE google_sessions SET expires=? WHERE digest=?").run(now,sha("guest22"));
  app.restart();
  const result=await app.get(securityPath,securityHeaders(guest));
  assert.equal(result.status,200);
  checkAccessHeaders(result);
  assert.equal(result.headers.get("Set-Cookie"),null);
  const sessions=[{current:true,created,expires:created+ttl}];
  for(let i=21;i>=3;i--) sessions.push({current:false,created:created+i,expires:created+i+ttl});
  assert.deepEqual(await result.json(),{count:22,sessions,audit:null});
  assert.equal((await app.post(securityPath,"",securityHeaders(guest,"others"))).status,204);
  assert.equal((await (await app.get(securityPath,securityHeaders(guest))).json()).count,1);
  now=created+ttl;
  assert.equal((await app.get(securityPath,securityHeaders(guest))).status,401);
  assert.equal((await app.post(securityPath,"",securityHeaders(guest,"all"))).status,401);
});

test("security requires the current profile and a same-origin, empty, explicit revocation",async t=>{
  const {app,login}=setupProfiles(t),user=await login(),guest=await login(secondary);
  const read=securityHeaders(user),write=securityHeaders(user,"all");
  for (const [extra,status] of [[{cookie:""},401],[{"Sec-Fetch-Mode":"navigate"},401],
    [{"X-Dream-Profile":""},403],[{"X-Dream-Profile":"unknown"},403],[{cookie:guest.cookie},412],
    [{"Sec-Fetch-Site":"same-site"},403],[{origin:"https://other.invalid"},403],[{origin:"null"},403],
    [{"Content-Encoding":"gzip"},403]]) {
    for(const reply of [await app.get(securityPath,{...read,...extra}),
      await app.post(securityPath,"",{...write,...extra})]){
      assert.equal(reply.status,status);
      assert.equal(reply.headers.get("Set-Cookie"),null);
      assert.equal(await reply.text(),"");
    }
  }
  assert.equal((await app.get(securityPath,{cookie:user.cookie})).status,403);
  assert.equal((await app.get(securityPath,write)).status,400);
  assert.equal((await app.post(securityPath,"",read)).status,403);
  for(const [name,status] of [["origin",403],["X-Atlas-Request",403],["X-Dream-Revoke",400]]) {
    const headers={...write};
    delete headers[name];
    assert.equal((await app.post(securityPath,"",headers)).status,status);
  }
  for(const path of [securityPath+"?",securityPath+"?account=other"]){
    assert.equal((await app.get(path,read)).status,400);
    assert.equal((await app.post(path,"",write)).status,400);
  }
  for(const extra of [{"X-Dream-Revoke":"current"},{"Transfer-Encoding":"chunked"}])
    assert.equal((await app.post(securityPath,"",{...write,...extra})).status,400);
  for(const extra of [{},{"Content-Length":"0"}])
    assert.equal((await app.post(securityPath,"{}",{...write,...extra})).status,400);
  const put=new Request(origin+securityPath,{method:"PUT",headers:write});
  assert.equal((await worker.fetch(put,app.env)).status,405);
  assert.equal((await user.get()).status,200);
  assert.equal((await guest.get()).status,200);
});

test("revocation is atomic across entry, session, stream renewal and profile mapping, preserving other accounts",async t=>{
  const {app,login}=setupProfiles(t),user=await login(),other=await login(),guest=await login(secondary);
  const pending=await signIn(app),db=app.db;
  const count=table=>db.prepare("SELECT COUNT(*) AS n FROM "+table).get().n;
  const counts=()=>["google_sessions","profile_sessions","terminal_entries"].map(count);
  const revoke=()=>app.post(securityPath,"",securityHeaders(user,"others"));
  assert.deepEqual(counts(),[4,4,1]);
  db.exec("CREATE TEMP TRIGGER fail_revoke BEFORE DELETE ON profile_sessions BEGIN SELECT RAISE(ABORT,'test'); END");
  const failed=await revoke();
  assert.equal(failed.status,503);
  assert.equal(failed.headers.get("Set-Cookie"),null);
  assert.deepEqual(counts(),[4,4,1]);
  db.exec("DROP TRIGGER fail_revoke");
  const old=db.prepare("SELECT digest FROM google_sessions").all().map(x=>x.digest);
  const done=await revoke();
  assert.equal(done.status,204);
  assert.equal(done.headers.get("Set-Cookie"),null);
  assert.deepEqual(counts(),[2,2,0]);
  assert.equal((await revoke()).status,204);
  // This is the same session read used on each live socket renewal.
  assert.equal(old.filter(id=>app.store.read(id,"/api/live",[]).code===401).length,2);
  assert.equal((await app.get("/market",{cookie:pending})).status,303);
  assert.equal((await other.get()).status,401);
  assert.equal((await user.get()).status,200);
  assert.equal((await guest.get()).status,200);
  const {cookie,slot}=await challenge(app.get);
  const headers={...securityHeaders(user,"all"),cookie:user.cookie+"; "+cookie};
  const results=await Promise.all([app.post(securityPath,"",headers),app.post(securityPath,"",headers)]);
  assert.deepEqual(results.map(r=>r.status).sort(),[204,401]);
  const removed=results.find(r=>r.status===204).headers.getSetCookie().sort();
  assert.deepEqual(removed,["challenge-"+slot,"google"].map(name=>
    "__Host-dream-"+name+"=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0"));
  app.restart();
  assert.deepEqual(counts(),[1,1,0]);
  assert.equal((await user.get()).status,401);
  assert.equal((await guest.get()).status,200);
  assert.equal((await login()).seed.tag,user.seed.tag);
});

test("only a successful browser account switch retires its previous cookie and protects older tabs",async t=>{
  const {app,login}=setupProfiles(t),old=await login(),another=await login();
  const c=await challenge(app.get),cookies=c.cookie+"; "+old.cookie;
  assert.equal((await app.auth(cookies,issue(c.nonce,{sub:"unknown"}))).status,403);
  assert.equal((await old.get()).status,200);
  const token=issue(c.nonce,secondary),switched=await app.auth(cookies,token);
  assert.equal(switched.status,204);
  const cookie=switched.headers.getSetCookie().find(x=>x.startsWith("__Host-dream-google=")).split(";")[0];
  assert.equal((await app.auth(c.cookie+"; "+cookie,token)).status,409);
  assert.equal((await old.get()).status,401);
  assert.equal((await old.get({cookie})).status,412);
  assert.equal((await app.get(securityPath,{...securityHeaders(old),cookie})).status,412);
  assert.equal((await app.post(securityPath,"",{...securityHeaders(old,"all"),cookie})).status,412);
  assert.equal((await app.get("/market",{cookie})).status,200);
  assert.equal((await another.get()).status,200);
});

test("only an authenticated market document and its status share the active site digest",async t=>{
  const {app,login}=setupProfiles(t);
  const snapshot=JSON.parse(app.db.prepare("SELECT v FROM control WHERE k='snapshot'").get().v);
  snapshot.info={asof:"2026-12-24",update:{},screen:{ready:true}};
  const save=()=>{
    app.db.prepare("UPDATE control SET v=? WHERE k='snapshot'").run(JSON.stringify(snapshot));
    app.restart();
  };
  save();
  const {cookie,html}=await login();
  const site=html.match(/<meta name="dream-site" content="([a-f0-9]{64})">/)?.[1];
  assert.equal(site,snapshot.active.site);
  const status=async()=>await (await app.get("/api/update/status",{cookie})).json();
  assert.equal((await status()).cloud.site,site);
  assert.equal((await app.get("/api/update/status")).status,401);
  assert.ok(!(await (await app.get("/")).text()).includes(site));
  snapshot.revision="a-different-market";
  snapshot.info.source="a".repeat(40);
  save();
  const market=await status();
  assert.equal(market.cloud.revision,snapshot.revision);
  assert.equal(market.cloud.site,site);
  snapshot.active.site=sha("replacement of the site block");
  save();
  assert.equal((await status()).cloud.site,snapshot.active.site);
  assert.notEqual(snapshot.active.site,site);
});

test("an unchanged profile takes one statement and never returns the stored document",async t=>{
  const {app,login}=setupProfiles(t);
  const owner=await login(), guest=await login(secondary);
  const sql=t.mock.method(app.store.db,"exec");
  for(const [user,tag,expected] of [[owner,owner.seed.tag,204],[guest,owner.seed.tag,412],
    [guest,guest.seed.tag,204],[owner,guest.seed.tag,412]]){
    sql.mock.resetCalls();
    const result=await user.get({"X-Dream-Profile":tag,"X-Dream-Version":"0"});
    assert.equal(result.status,expected);
    assert.equal(await result.text(),"");
    assert.equal(sql.mock.callCount(),1);
    assert.deepEqual(sql.mock.calls[0].result.toArray().map(r=>r.result),[expected]);
  }
  const write=await owner.post({revision:0,request:crypto.randomUUID(),fields:{watch:[row("s:SPCX")]}});
  assert.equal(write.status,200);
  const changed=await owner.get({"X-Dream-Version":"0"});
  assert.equal(changed.status,200);
  assert.deepEqual(await changed.json(),await write.json());
  app.db.exec("UPDATE google_sessions SET expires=0");
  assert.equal((await owner.get({"X-Dream-Version":"1"})).status,401);
});

test("focus and reconnect bursts share one account check, hidden pages still flush edits",async t=>{
  const user=await setupProfiles(t).client();
  const {state,account}=user;
  const next=()=>[...state.timers.values()][0];
  await account.check();
  assert.equal(next().ms,10000);
  assert.deepEqual(state.status,[]);
  state.hidden=true;
  account.wake();
  assert.equal(state.timers.size,0);
  state.hidden=false;
  account.wake();account.wake();account.wake();
  assert.equal(state.timers.size,1);
  assert.equal(next().ms,75);
  await next().fn();
  assert.deepEqual(state.calls,[204,204]);
  assert.deepEqual(state.status,[]);
  account.visit("s:SPCX");
  state.hidden=true;
  await account.wake();
  assert.equal(account.dirty(),false);
  assert.equal(state.timers.size,0);
  assert.equal(state.calls.at(-1),200);
  assert.deepEqual((await (await user.get()).json()).fields.recent,[row("s:SPCX")]);
});

test("only enrolled pairs receive a profile, never a mixed or unverified identity",async t=>{
  const {app,login}=setupProfiles(t);
  for (const claims of [{email:secondary.email},{sub:secondary.sub},{...secondary,email_verified:false},
                          {email:"unknown@example.invalid",sub:"unlisted"}]) {
    const c=await challenge(app.get);
    assert.equal((await app.auth(c.cookie,issue(c.nonce,claims))).status,403);
  }
  const other=await login(secondary), owner=await login();
  assert.equal(other.seed.legacy,false);
  assert.equal(owner.seed.legacy,true);
  assert.notEqual(other.seed.tag,owner.seed.tag);
  for(const x of [other,owner]){
    assert.deepEqual(x.seed.fields,{});
    for(const personal of [app.env.GOOGLE_EMAIL_HASH,app.env.GOOGLE_SUB_HASH,
        secondary.email,guestEntry.subjectHash,guestEntry.emailHash])assert.ok(!x.html.includes(personal));
  }
  delete app.env.GOOGLE_EXTRA_ACCOUNTS;
  assert.equal((await other.get()).status,401);
  const c=await challenge(app.get);
  assert.equal((await app.auth(c.cookie,issue(c.nonce,secondary))).status,403);
  assert.equal((await login()).seed.tag,owner.seed.tag);
});

test("only the original owner can navigate an old snapshot with unscoped settings",async t=>{
  const app=setup(t);
  app.env.GOOGLE_EXTRA_ACCOUNTS=JSON.stringify([guestEntry]);
  const page='<html data-published lang="zh-CN">Legacy terminal</html>';
  seedPage(app,gzipSync(page));
  const c=await challenge(app.get);
  const result=await app.auth(c.cookie,issue(c.nonce,secondary));
  assert.equal(result.status,204);
  const cookie=result.headers.getSetCookie().find(x=>x.startsWith("__Host-dream-google=")).split(";")[0];
  assert.equal((await app.get("/market",{cookie})).status,503);
  const owner=await signIn(app);
  assert.equal(await (await app.get("/market",{cookie:owner})).text(),page);
});

test("profile records outlive sessions, stay per subject and never enter the market publication",async t=>{
  const {app,login}=setupProfiles(t);
  const a=await login(),b=await login(secondary),payload={
    revision:0,request:crypto.randomUUID(),fields:{watch:[row("s:SPCX"),row("i:SPX")],
      recent:[row("s:XYZ")],prefs,chartScale:scales,screenCapRange:["0","2.00000001"],priceMode:"forward"}
  };
  const res=await a.post(payload);
  assert.equal(res.status,200);assert.equal(res.headers.get("Cache-Control"),"no-store");
  assert.deepEqual((await res.json()).fields,payload.fields);
  assert.deepEqual((await b.get()).status,200);
  assert.deepEqual((await (await b.get()).json()).fields,{});
  assert.equal((await b.post({...payload,fields:{watch:[],recent:[row("s:NVDA")]}})).status,200);
  assert.equal((await b.get({"X-Dream-Profile":a.seed.tag})).status,412);
  assert.equal((await b.post(payload,{"X-Dream-Profile":a.seed.tag})).status,412);
  const out=await app.post("/logout","",{origin,cookie:b.cookie,"X-Atlas-Request":"update","X-Dream-Profile":a.seed.tag});
  assert.equal(out.status,412);
  assert.equal((await b.get()).status,200);
  assert.equal((await app.post("/logout","",{origin,cookie:a.cookie,"X-Atlas-Request":"update"})).status,204);
  assert.equal((await a.get()).status,401);
  assert.equal((await a.post(payload)).status,401);
  const back=await login();
  assert.deepEqual(back.seed.fields,payload.fields);
  assert.equal(back.seed.tag,a.seed.tag);
  assert.equal((await back.get({"X-Dream-Version":"1"})).status,204);
  assert.deepEqual((await login(secondary)).seed.fields,{watch:[],recent:[row("s:NVDA")]});
  const snapshot=await (await app.bridge("state","{}")).text();
  for(const token of [a.seed.tag,b.seed.tag,"SPCX","recent","profile","watch"])assert.ok(!snapshot.includes(token));
  app.db.exec("UPDATE google_sessions SET expires=0");
  assert.equal((await b.get()).status,401);
  assert.equal((await back.post(payload)).status,401);
  assert.deepEqual((await login()).seed.fields,payload.fields);
  assert.equal(app.db.prepare("SELECT COUNT(*) AS n FROM profile_sessions").get().n,1);
});

test("profile updates accept only typed preferences, bounded batches and same-origin requests",async t=>{
  const {app,login}=setupProfiles(t),user=await login();
  const valid={request:crypto.randomUUID(),revision:0,fields:{watch:[row("s:BRK.B")]}};
  for(const [h,code] of [[{cookie:""},401],[{origin:"https://other.example"},403],[{origin:""},403],
      [{"X-Atlas-Request":"wrong"},403],[{"Sec-Fetch-Site":"cross-site"},403],[{"Content-Type":"text/plain"},415],
      [{"Content-Encoding":"gzip"},403],[{"Content-Length":"10000000"},413],[{"Content-Length":"1"},400]]){
    assert.equal((await user.post(valid,h)).status,code);
  }
  for(const fields of [{},{user:"not a field"},{watch:[row("s:SPCX"),row("s:SPCX")]},{watch:[["s:XYZ",""]]},
      {watch:[["i:SPX","wrong"]]},{watch:[["unknown",""]]},{watch:"s:XYZ"},{recent:Array(31).fill(row("i:SPX"))},
      {priceMode:"invalid"},{chartScale:{...scales,cycle:"other"}},{prefs:{...prefs,ma:[1]}},
      {prefs:{...prefs,priceShare:94}},{screenCapRange:["200","10"]},{screenCapRange:[".",""]}]){
    assert.equal((await user.post({...valid,fields})).status,422);
  }
  assert.equal((await user.post({...valid,account:"other"})).status,422);
  assert.equal((await app.get("/api/profile")).status,401);
  assert.equal((await app.get("/api/profile?t=1",user.headers)).status,400);
  assert.equal((await user.get({"Sec-Fetch-Mode":"navigate"})).status,401);
  assert.equal((await user.get({origin:"https://other.example"})).status,403);
  assert.equal((await user.get({"X-Dream-Profile":""})).status,403);
  assert.equal((await user.post(valid)).status,200);
});

test("cross-device reviews merge issue IDs per edition and do not alter watchlists or other accounts",async t=>{
  const {client,login}=setupProfiles(t);
  const a=await client(),b=await client();
  const batch={day:"2026-12-24",signature:"d".repeat(64),generated:1798460000};
  a.account.review(batch,"s:NVDA",true);
  a.account.put("showSignals",false);
  b.account.review(batch,"s:AAPL",true);
  await a.save();await b.save();
  const sid=id=>securities.get("s:"+id).securityId;
  const result=async()=> (await login()).seed.fields;
  const shared=await result();
  assert.deepEqual(shared,{reviewProgress:{...batch,current:sid("AAPL"),seen:[sid("NVDA"),sid("AAPL")]},showSignals:false});
  assert.deepEqual((await login(secondary)).seed.fields,{});
  a.account.review(batch,"s:NVDA",false);await a.save();
  assert.deepEqual((await result()).reviewProgress.seen,[sid("AAPL")]);
  const next={...batch,generated:batch.generated+30,signature:"a".repeat(64)};
  b.account.review(next,"s:SPCX",true);await b.save();
  a.account.review(batch,"s:NVDA",true);await a.save();
  assert.deepEqual((await result()).reviewProgress,{...next,current:sid("SPCX"),seen:[sid("SPCX")]});
});

test("review progress requires unique issue IDs and a typed, dated edition",async t=>{
  const {login}=setupProfiles(t),a=await login(),id=securities.get("s:NVDA").securityId;
  const valid={day:"2026-12-24",signature:"f".repeat(64),generated:1798460000,seen:[id],current:id};
  const post=fields=>a.post({revision:0,request:crypto.randomUUID(),fields});
  for(const bad of [{day:"2026-02-30"},{generated:0},{signature:"incorrect"},{seen:[id,id]},
      {seen:["NVDA"]},{current:"i:SPX"},{account:"other"}]){
    assert.equal((await post({reviewProgress:{...valid,...bad}})).status,422);
  }
  assert.equal((await post({showSignals:1})).status,422);
  assert.equal((await post({reviewProgress:valid,showSignals:true})).status,200);
});

test("only the original owner imports legacy data once, and a cleared watchlist remains empty",async t=>{
  const {client,login}=setupProfiles(t);
  const old={watch:["i:SPX","s:SPCX","i:SPX","gone"],recent:["s:NVDA","s:XYZ"],prefs:{...prefs,grid:false},
    chartScale:scales,priceMode:"backward",screenCapRange:["200","500"]};
  const a=await client({},old);
  assert.deepEqual(a.state.unbound,["s:SPCX","s:NVDA","s:XYZ"]);
  assert.deepEqual(a.watch(),["i:SPX","s:SPCX"]);
  await a.save();
  const b=await client(secondary,old);
  assert.deepEqual(b.state.reads,[]);
  assert.deepEqual(b.watch(),sortedDefaults);
  assert.deepEqual(b.recent(),[]);
  assert.equal(b.account.get("priceMode","forward"),"forward");
  b.account.pin("s:XYZ",false);
  b.account.put("priceMode","source");
  b.account.put("screenCapRange",["","30"]);
  b.account.visit("i:SPX");
  await b.save();
  const other=await login(secondary);
  assert.deepEqual(other.seed.fields,{watch:["s:XYZ",...sortedDefaults].map(row),priceMode:"source",
    screenCapRange:["","30"],recent:[row("i:SPX")]});
  const cloud=await login();
  assert.deepEqual(cloud.seed.fields,{...old,watch:["i:SPX","s:SPCX"].map(row),recent:old.recent.map(row)});
  const laptop=await client({},{...old,watch:["s:AAPL"],priceMode:"source"});
  assert.deepEqual(laptop.watch(),a.watch());
  for(const id of laptop.watch())laptop.account.pin(id,true);
  laptop.account.visit(null);
  await laptop.save();
  await a.save();
  assert.deepEqual(a.watch(),[]);
  assert.deepEqual(a.recent(),[]);
  const again=await client({},old);
  assert.deepEqual(again.watch(),[]);
  assert.deepEqual(again.recent(),[]);
  assert.equal(again.account.dirty(),false);
  assert.deepEqual((await login(secondary)).seed.fields,other.seed.fields);
});

test("declining unbound legacy codes preserves known identities even when absent from the directory",async t=>{
  const {client,login}=setupProfiles(t);
  const sid="US-"+"2".repeat(24),old={watch:["s:MISSING","i:SPX","s:XYZ"],recent:["s:XYZ"],
    savedIssues:{"s:MISSING":sid}};
  const a=await client({},old,false,false);
  assert.deepEqual(a.state.unbound,["s:XYZ"]);
  assert.deepEqual(a.watch(),["i:SPX"]);
  await a.save();
  const fields=(await login()).seed.fields;
  assert.deepEqual(fields.watch,[["s:MISSING",sid],["i:SPX",""]]);
  assert.deepEqual(fields.recent,[]);
  a.attach(new Map(securities).set("s:MISSING",{securityId:sid}));
  assert.deepEqual(a.watch(),["s:MISSING","i:SPX"]);
  assert.equal((await client({},old)).state.unbound,undefined);
});

test("two devices retain concurrent pins, reordering, preferences and independent recent visits",async t=>{
  const {client}=setupProfiles(t);
  const a=await client(),b=await client();
  a.account.pin("s:SPCX",false);
  await a.save();
  b.account.pin("i:SPX",false);
  await b.save();
  assert.ok(b.state.calls.includes(409));
  await a.save();
  assert.deepEqual(a.watch(),["i:SPX","s:SPCX",...sortedDefaults]);
  a.account.pin("s:XYZ",false);
  await a.save();
  b.account.order(["s:NVDA","i:SPX","s:SPCX","s:AAPL"],"s:NVDA",true);
  await b.save();
  assert.deepEqual(b.watch(),["s:XYZ","s:NVDA","i:SPX","s:SPCX","s:AAPL"]);
  await a.save();
  a.account.pin("s:NVDA",true);
  await a.save();
  b.account.order(["s:NVDA","s:XYZ","i:SPX","s:SPCX","s:AAPL"],"s:NVDA",false);
  await b.save();
  assert.deepEqual(b.watch(),["s:XYZ","i:SPX","s:SPCX","s:AAPL"]);
  a.account.put("prefs",{...prefs,upColor:"green"});
  a.account.visit("s:XYZ");
  await a.save();
  b.account.put("prefs",{...prefs,volume:false});
  b.account.visit("s:SPCX");
  await b.save();
  await a.save();
  assert.equal(a.account.get("prefs").volume,false);
  assert.equal(a.account.get("prefs").upColor,"green");
  assert.deepEqual(a.recent(),["s:SPCX","s:XYZ"]);
  assert.deepEqual(b.watch(),a.watch());
  assert.ok(a.state.changes.includes("watch"));
  assert.equal(b.state.events.at(-1).tag,b.seed.tag);
  assert.deepEqual([...b.state.timers.values()].map(v=>v.ms),[10000]);
});

test("a phone opened before desktop import picks up its exact list without publishing old phone data",async t=>{
  const {client,login}=setupProfiles(t);
  const phone=await client({},{watch:["s:XYZ"]},true);
  assert.deepEqual(phone.watch(),sortedDefaults);
  assert.equal(phone.account.status(),"defaults");
  assert.ok(!phone.state.reads.includes("watch"));
  assert.equal(phone.account.dirty(),false);
  const first=[...phone.state.timers.values()][0];
  assert.equal(first.ms,0);
  await first.fn();
  assert.equal(phone.account.status(),"defaults");
  assert.deepEqual((await login()).seed.fields,{});
  const saved=["i:SPX","s:BRK.B","s:SPCX","s:AAPL","s:NVDA"];
  const desk=await client({},{watch:saved});
  await desk.save();
  const before=phone.state.calls.length;
  await Promise.all([phone.account.check(),phone.account.check(),phone.account.check()]);
  assert.equal(phone.state.calls.length,before+1);
  assert.deepEqual(phone.watch(),saved);
  assert.equal(phone.account.status(),"saved");
  assert.deepEqual(phone.state.changes,["watch"]);
  const reopened=await client({},{watch:["s:XYZ"]},true);
  assert.deepEqual(reopened.watch(),saved);
  assert.equal(reopened.account.dirty(),false);
  desk.account.pin("s:BRK.B",true);
  await desk.save();
  const poll=[...phone.state.timers.values()][0];
  assert.equal(poll.ms,10000);
  phone.state.hidden=true;
  await poll.fn();
  assert.deepEqual(phone.watch(),saved);
  phone.state.hidden=false;
  await phone.account.check();
  assert.deepEqual(phone.watch(),desk.watch());
  phone.account.pin("s:XYZ",false);
  await phone.save();
  await desk.save();
  assert.deepEqual(phone.watch(),desk.watch());
  assert.equal(desk.watch()[0],"s:XYZ");
});

test("independent chart ranges and recent records converge across concurrent sessions",async t=>{
  const {client,login}=setupProfiles(t);
  const a=await client(),b=await client();
  a.account.put("chartScale",{cycle:"day",ranges:{...scales.ranges,day:3}});
  b.account.put("chartScale",{cycle:"week",ranges:{...scales.ranges,week:60}});
  a.account.visit("s:AAPL");
  b.account.visit("s:NVDA");
  await Promise.all([a.save(),b.save()]);
  await Promise.all([a.save(),b.save()]);
  const final=(await login()).seed.fields;
  assert.deepEqual(final.chartScale,{cycle:"week",ranges:{...scales.ranges,day:3,week:60}});
  assert.deepEqual(a.recent(),b.recent());
  assert.deepEqual(a.recent().sort(),sortedDefaults);
  assert.equal(a.state.calls.includes(409)||b.state.calls.includes(409),true);
  assert.equal(a.state.timers.size,1);
  assert.equal(b.state.timers.size,1);
});

test("offline retry and a lost acknowledgement do not resurrect a later deletion",async t=>{
  const {client}=setupProfiles(t);
  const a=await client(),b=await client();
  a.state.offline=true;
  a.account.pin("s:XYZ",false);
  assert.equal(await a.account.sync(),false);
  assert.equal(a.account.status(),"pending");
  assert.equal(a.account.dirty(),true);
  b.account.pin("i:SPX",false);
  await b.save();
  a.state.offline=false;
  await a.save();
  assert.equal(a.account.status(),"saved");
  assert.deepEqual(a.watch(),["s:XYZ","i:SPX",...sortedDefaults]);
  a.state.loseReply=true;
  a.account.pin("s:BRK.B",false);
  assert.equal(await a.account.sync(),false);
  await b.save();
  assert.equal(b.watch()[0],"s:BRK.B");
  b.account.pin("s:BRK.B",true);
  await b.save();
  await a.save();
  assert.deepEqual(a.watch(),b.watch());
  assert.ok(!a.watch().includes("s:BRK.B"));
  assert.equal(a.account.dirty(),false);
  assert.deepEqual((await client()).watch(),b.watch());
});

for(const later of [63,64,65]){
  test("lost save receipt followed by "+later+" newer writes never restores a deletion automatically",async t=>{
    const {client,login}=setupProfiles(t),a=await client(),b=await client();
    a.state.loseReply=true;
    a.account.pin("s:BRK.B",false);
    assert.equal(await a.account.sync(),false);
    await b.save();
    assert.equal(b.watch()[0],"s:BRK.B");
    b.account.pin("s:BRK.B",true);
    await b.save();
    for(let i=1;i<later;i++){
      b.account.put("showSignals",i%2===0);
      await b.save();
    }
    a.account.put("priceMode","source");
    assert.equal(await a.account.sync(),later===63);
    assert.equal(a.state.requests[0],a.state.requests[1]);
    if(later>=64){
      assert.match(a.account.problem(),/无法确认/);
      assert.equal(a.account.status(),"pending");
      assert.equal(a.state.timers.size,0);
      assert.equal(await a.account.check(),false);
      assert.equal(await a.account.resolve(),false);
      assert.equal(a.account.dirty(),true);
      assert.equal(a.state.requests.length,2);
      const cloud=(await login()).seed.fields;
      assert.ok(!cloud.watch.some(r=>r[0]==="s:BRK.B"));
      a.state.choice="cloud";
      assert.equal(await a.account.resolve(),true);
    }
    const final=(await login()).seed.fields;
    assert.equal(final.priceMode,"source");
    assert.ok(!final.watch.some(r=>r[0]==="s:BRK.B"));
    assert.deepEqual(a.watch(),b.watch());
    assert.equal(a.account.dirty(),false);
  });
}

test("a long offline edit can be explicitly reapplied after checking the receipt conflict",async t=>{
  const {client,login}=setupProfiles(t),a=await client(),b=await client();
  a.state.offline=true;
  a.account.pin("s:SPCX",false);
  assert.equal(await a.account.sync(),false);
  for(let i=0;i<65;i++){
    b.account.put("showSignals",i%2===0);
    await b.save();
  }
  a.state.offline=false;
  assert.equal(await a.account.sync(),false);
  assert.equal(a.account.dirty(),true);
  assert.equal((await login()).seed.fields.watch,undefined);
  a.state.choice="retry";
  assert.equal(await a.account.resolve(),true);
  assert.notEqual(a.state.requests[1],a.state.requests[2]);
  assert.deepEqual((await login()).seed.fields.watch[0],row("s:SPCX"));
  assert.equal(a.account.get("showSignals"),true);
});

test("an offline device cannot displace a later issuer's watch or recent record",async t=>{
  const {client,login}=setupProfiles(t),a=await client(),b=await client();
  a.state.offline=true;
  a.account.pin("s:XYZ",false);
  a.account.visit("s:XYZ");
  a.account.put("showSignals",true);
  assert.equal(await a.account.sync(),false);
  const sid="US-"+"7".repeat(24),next=new Map(securities).set("s:XYZ",{securityId:sid});
  b.attach(next);
  b.account.pin("s:XYZ",false);
  b.account.visit("s:XYZ");
  await b.save();
  a.state.offline=false;
  await a.save();
  assert.ok(a.state.calls.includes(409));
  assert.ok(a.state.notices.some(s=>s.includes("身份")));
  assert.ok(!a.watch().includes("s:XYZ"));
  assert.ok(!a.recent().includes("s:XYZ"));
  a.account.visit("s:XYZ"); // an automatic visit from the stale tab must not override the new record
  a.account.pin("s:XYZ",false); // a hidden row needs an explicit identity decision
  assert.equal(a.account.dirty(),false);
  a.account.order(["s:AAPL","s:NVDA","s:XYZ"],"s:XYZ",true);
  a.account.pin("s:XYZ",true);
  await a.save();
  const fields=(await login()).seed.fields;
  assert.deepEqual(fields.watch[0],["s:XYZ",sid]);
  assert.deepEqual(fields.recent,[["s:XYZ",sid]]);
  assert.equal(fields.showSignals,true);
  a.attach(next);
  assert.deepEqual(a.watch(),b.watch());
  assert.deepEqual(a.recent(),b.recent());
});

test("rejecting oversized watchlists locally does not freeze the next valid save",async t=>{
  const {client,login}=setupProfiles(t),user=await login();
  const rows=Array.from({length:8191},(_,i)=>["s:Q"+i,"US-"+i.toString(16).padStart(24,"0")]);
  const result=await user.post({revision:0,request:crypto.randomUUID(),fields:{watch:rows}});
  assert.equal(result.status,200);
  const a=await client();
  a.attach(new Map([...securities,...rows.map(([id,securityId])=>[id,{securityId}])]));
  assert.equal(a.watch().length,8191);
  a.account.pin("s:SPCX",false);
  await a.save();
  assert.equal(a.watch().length,8192);
  a.account.pin("s:XYZ",false);
  assert.equal(await a.account.sync(),false);
  assert.match(a.account.problem(),/8192/);
  assert.equal(a.state.requests.length,1);
  a.account.pin("s:XYZ",true);
  a.account.put("priceMode","source");
  await a.save();
  assert.equal(a.account.dirty(),false);
  assert.equal(a.account.problem(),"");
  assert.equal(a.watch().length,8192);
  assert.equal((await login()).seed.fields.priceMode,"source");
});

test("a definite rejection abandons its body and an interrupted write keeps its request ID",async t=>{
  const {client,login}=setupProfiles(t),a=await client();
  a.account.put("priceMode","invalid");
  assert.equal(await a.account.sync(),false);
  assert.deepEqual(a.state.calls,[422]);
  assert.equal(a.account.dirty(),true);
  assert.equal(await a.account.sync(),false);
  assert.equal(a.state.requests.length,1);
  assert.equal(a.state.timers.size,0);
  a.account.put("priceMode","量".repeat(220000));
  assert.equal(await a.account.sync(),false);
  assert.match(a.account.problem(),/640/);
  assert.equal(a.state.requests.length,1);
  a.account.put("priceMode","backward");
  a.state.loseReply=true;
  assert.equal(await a.account.sync(),false);
  await a.save();
  assert.notEqual(a.state.requests[0],a.state.requests[1]);
  assert.equal(a.state.requests[1],a.state.requests[2]);
  assert.equal((await login()).seed.fields.priceMode,"backward");
  assert.equal(a.account.dirty(),false);
});

test("watching an old issuer cannot authorize a silent replacement in recent visits",async t=>{
  const {client,login}=setupProfiles(t),a=await client(),b=await client();
  const key="s:XYZ",sid="US-"+"7".repeat(24);
  a.account.pin(key,false);
  await a.save();
  b.attach(new Map(securities).set(key,{securityId:sid}));
  await b.save();
  b.account.visit(key);
  await b.save();
  await a.save();
  a.account.visit(key);
  await a.save();
  await b.save();
  const fields=(await login()).seed.fields;
  assert.deepEqual(fields.watch[0],[key,securities.get(key).securityId]);
  assert.deepEqual(fields.recent,[[key,sid]]);
  assert.ok(a.state.notices.some(s=>s.includes("身份")));
  assert.ok(!a.recent().includes(key));
  assert.ok(b.recent().includes(key));
});

test("a different cookie or account notification retires the old page without leaking data",async t=>{
  const {client,login}=setupProfiles(t);
  const a=await client(),b=await client(secondary);
  b.account.pin("s:BRK.B",false);
  await b.save();
  a.state.source=b;
  a.account.pin("s:SPCX",false);
  assert.equal(await a.account.sync(),false);
  assert.ok(a.state.left);
  assert.deepEqual(a.state.calls,[412]);
  assert.equal(a.account.dirty(),false);
  assert.ok(!a.watch().includes("s:BRK.B"));
  const otherTab=await client();
  otherTab.account.event(b.seed.tag,1);
  assert.ok(otherTab.state.left);
  assert.equal(otherTab.state.timers.size,0);
  assert.deepEqual((await login(secondary)).seed.fields.watch,b.watch().map(row));
  assert.deepEqual((await login()).seed.fields,{});
});

test("watchlists preserve issuer identity through ticker reuse or temporary symbol gaps",async t=>{
  const {client,login}=setupProfiles(t);
  const a=await client({},{watch:["s:SPCX","i:SPX","s:XYZ"],recent:["s:SPCX"],
    savedIssues:{"s:SPCX":"US-"+"0".repeat(24)}});
  assert.deepEqual(a.watch(),["i:SPX","s:XYZ"]);
  assert.deepEqual(a.recent(),[]);
  assert.deepEqual(Array.from(a.account.replaced()),["s:SPCX"]);
  await a.save();
  const reduced=new Map(securities);
  reduced.delete("s:XYZ");
  a.attach(reduced);
  a.account.pin("s:AAPL",false);
  await a.save();
  assert.deepEqual(a.watch(),["s:AAPL","i:SPX"]);
  a.attach(securities);
  assert.deepEqual(a.watch(),["s:AAPL","i:SPX","s:XYZ"]);
  const snapshot=(await login()).seed.fields;
  assert.deepEqual(snapshot.watch[1],["s:SPCX","US-"+"0".repeat(24)]);
  a.state.replaceIssue="s:SPCX";
  a.account.pin("s:SPCX",false);
  await a.save();
  assert.deepEqual((await login()).seed.fields.watch,a.watch().map(row));
});

function frame(fields) {
  const index={}, data=[];
  let pos=0;
  for (const [k,buf] of Object.entries(fields)) {
    index[k]=[pos,buf.length];
    pos+=buf.length;
    data.push(buf);
  }
  const header=Buffer.from(JSON.stringify(index)), count=Buffer.alloc(4);
  count.writeUInt32BE(header.length);
  return Buffer.concat([count,header,...data]);
}

function seedPreview(app,base,count,schedule) {
  const active={}, quote=gzipSync('{"version":1}');
  const seed=(slot,keys,n=0)=>{
    const bytes=frame(keys), off=4+bytes.readUInt32BE(0);
    active[slot]=sha(bytes);
    app.db.prepare("INSERT INTO blocks VALUES(?,?,?,?,?,?)").run(slot,active[slot],
      slot.startsWith("d")?"{}":"",n,bytes.toString("utf8",4,off),bytes.subarray(off));
  };
  seed("site",{"index.html":quote});
  seed("api",{instruments:quote,screen:quote});
  for(let i=0;i<256;i++)seed("h"+i,{});
  for(let i=0;i<16;i++)seed("d"+i,{},i===0?count:0);
  const info={asof:base,count,version:1,source:"a".repeat(40),layout:2,hasCaps:true,
    basis:"b",identity:"i",ledgerThrough:base,
    update:{day:base,version:1,basisRevision:"b",identityRevision:"i",...schedule},
    screen:{day:base,version:1,reportVersion:1,generated:1,ready:true,preliminary:false,step:4}};
  let revision="";
  function publish(data,slots){
    const next=crypto.randomUUID(), code=app.store.publish({revision:next,previous:revision,info:data,active:slots});
    if(code===200)revision=next;
    return code;
  }
  assert.equal(publish(info,active),200);
  return {active,quote,info,publish,get revision(){return revision}};
}

test("a one-day close preview is private, immutable against the base, expires and retires atomically",async t=>{
  const app=setup(t), day="2026-12-28", base="2026-12-24";
  const due=Date.parse(day+"T21:30:00Z")/1000, tomorrow=due+86400;
  let clock=due+7200;
  t.mock.method(Date,"now",()=>clock*1000);
  const cookie=await signIn(app), read=path=>app.get(path,{cookie});
  const seed=seedPreview(app,base,2,{deadlines:[[day,due],["2026-12-29",tomorrow]]});
  const {active,quote,info,publish}=seed;
  const path="/api/close-preview";
  assert.equal((await read(path)).status,404);
  const post=async (fields)=>{
    const blob=frame(fields), digest=sha(blob);
    const response=await app.bridge("block",blob,{"X-Block":"closing","X-Digest":digest});
    return [response.status,digest];
  };
  assert.equal((await post({screen:quote}))[0],422);
  assert.equal((await post({bars:Buffer.from("invalid")}))[0],422);
  const payload=gzipSync(JSON.stringify({day,rows:{}}));
  const [status,digest]=await post({bars:payload});
  assert.equal(status,200);
  const closing={day,baseDay:base,baseSource:info.source,ledgerThrough:base,step:2,
    stages:[0,5400,30600,57600].map(d=>({name:"test",at:due+d})),checked:clock,
    version:3,stocks:1,indices:1,digest};
  const preview={...info,source:"b".repeat(40),closing}, blocks={...active,closing:digest};
  assert.equal(publish(preview,active),409);
  assert.equal(publish(info,blocks),409);
  assert.equal(publish(preview,{...blocks,api:sha("wrong")}),409);
  assert.equal(publish({...preview,screen:{...info.screen,generated:2}},blocks),409);
  for(const bad of [{day:"2026-12-29"},{ledgerThrough:day},{baseSource:"c".repeat(40)},
                     {step:0},{step:4},{digest:sha("wrong")},{stocks:0},{indices:8},{version:1}]){
    assert.equal(publish({...preview,closing:{...closing,...bad}},blocks),409);
  }
  clock=due-1;
  assert.equal(publish(preview,blocks),409);
  clock=due+7200;
  assert.equal(publish(preview,blocks),200);
  assert.equal((await app.get(path)).status,401);
  assert.equal((await read(path+"?id=X")).status,400);
  assert.equal((await read("/api/screen")).status,409);
  const catalog=await read("/api/instruments");
  assert.equal(catalog.headers.get("X-Dream-Preview"),day);
  assert.deepEqual(Buffer.from(await catalog.arrayBuffer()),quote);
  const bars=await read(path);
  assert.equal(bars.headers.get("X-Dream-Revision"),seed.revision);
  assert.deepEqual(Buffer.from(await bars.arrayBuffer()),payload);
  const update=await (await read("/api/update/status")).json();
  assert.equal(update.preview.day,day);
  assert.equal(update.day,base);
  assert.equal(update.screening.stale,true);
  assert.equal(publish(info,active),409);
  assert.equal(publish({...preview,closing:{...closing,step:1}},blocks),409);
  clock=tomorrow;
  assert.equal((await read(path)).status,404);
  assert.equal((await read("/api/instruments")).headers.has("X-Dream-Preview"),false);
  assert.equal((await (await read("/api/update/status")).json()).preview,undefined);
  const full={...info,asof:day,version:3,ledgerThrough:day,update:{...info.update,
    day,version:3,deadlines:[["2026-12-29",tomorrow]]},
    screen:{...info.screen,day,version:3,reportVersion:3,generated:2}};
  assert.equal(publish(full,active),200);
  assert.equal(app.store.state().inventory.some(x=>x.slot==="closing"),false);
});

test("successive unadjusted closes require the full published calendar and never reopen a stale screen",async t=>{
  const app=setup(t), base="2026-12-24", days=["2026-12-28","2026-12-29","2026-12-30"];
  const deadlines=days.map(day=>[day,Date.parse(day+"T21:30:00Z")/1000]);
  let now=deadlines[0][1]+57600;
  t.mock.method(Date,"now",()=>now*1000);
  const cookie=await signIn(app), read=path=>app.get(path,{cookie});
  const {active,info,publish}=seedPreview(app,base,1,{deadlines,next:deadlines[0][1]});
  const close=async (i,step)=>{
    const [day,due]=deadlines[i],trail=days.slice(0,i);
    const packet={day,baseDay:base,rows:{"s:ABC":["id",base,i+1,10+i,11+i,11+i,11+i,11+i,9,"tencent"]}};
    if(i)packet.trail=trail.map((day,j)=>({day,rows:{"s:ABC":["id",base,j+1,10+j,11+j,11+j,11+j,11+j,9,"tencent"]}}));
    const raw=gzipSync(JSON.stringify(packet)),blob=frame({bars:raw}),digest=sha(blob);
    assert.equal((await app.bridge("block",blob,{"X-Block":"closing","X-Digest":digest})).status,200);
    const closing={day,baseDay:base,baseSource:info.source,ledgerThrough:i?days[i-1]:base,step,
      stages:[0,5400,30600,57600].map(d=>({name:"test",at:due+d})),checked:now,
      version:i+2,stocks:1,indices:0,digest};
    if(i)closing.trail=trail;
    const next=(fields={},change={},blocks={})=>publish({...info,source:"b".repeat(40),
      closing:{...closing,...fields},...change},{...active,closing:digest,...blocks});
    return {next,raw,closing};
  };
  const first=await close(0,4);
  assert.equal(first.next({trail:[base]}),409);
  assert.equal(first.next(),200);
  now=deadlines[1][1];
  const second=await close(1,1);
  for(const trail of [undefined,null,[],[base],[days[1]],[days[0],days[0]]])
    assert.equal(second.next({trail}),409);
  assert.equal(second.next({version:2}),409);
  assert.equal(second.next({checked:now-1}),409);
  assert.equal(second.next({},{basis:"different"}),422);
  assert.equal(second.next({},{},{h0:sha("changed")}),409);
  assert.equal(second.next(),200);
  assert.equal((await read("/api/instruments")).headers.get("X-Dream-Preview"),days[1]);
  assert.deepEqual(Buffer.from(await (await read("/api/close-preview")).arrayBuffer()),second.raw);
  assert.equal((await read("/api/screen")).status,409);
  assert.equal((await app.get("/api/close-preview")).status,401);
  assert.equal(second.next({ledgerThrough:base}),409);
  now+=5400;
  assert.equal(second.next({checked:now,step:2}),200);
  assert.equal(second.next({checked:now,step:1}),409);
  assert.equal(second.next({checked:now-1,step:2}),409);
  now=deadlines[2][1];
  assert.equal((await read("/api/close-preview")).status,404);
  const third=await close(2,1);
  assert.equal(third.next({trail:[days[1],days[0]]}),409);
  assert.equal(third.next({trail:[days[0],days[2]]}),409);
  assert.equal(third.next(),200);
  assert.equal((await (await read("/api/update/status")).json()).preview.day,days[2]);
  assert.equal(publish(info,active),409);
  const tomorrow=now+86400;
  const full={...info,asof:days[2],version:4,ledgerThrough:days[2],update:{...info.update,
    day:days[2],version:4,next:tomorrow,deadlines:[["2026-12-31",tomorrow]]},
    screen:{...info.screen,day:days[2],version:4,reportVersion:4,generated:2}};
  assert.equal(publish(full,active),200);
  assert.equal(app.store.state().inventory.some(x=>x.slot==="closing"),false);
});

async function repairActive(app,slot,alternate,retry) {
  const {active,revision}=app.store.state(), sum=active[slot];
  const {idx,body}=app.db.prepare("SELECT idx,body FROM blocks WHERE slot=? AND digest=?").get(slot,sum);
  const original=frame(Object.fromEntries(Object.entries(JSON.parse(idx))
    .map(([key,[pos,n]])=>[key,body.subarray(pos,pos+n)])));
  assert.equal(sha(original),sum);
  const put=async bytes=>assert.equal((await app.bridge("block",bytes,{"X-Block":slot,"X-Digest":sha(bytes)})).status,200);
  await put(alternate);
  app.db.prepare("DELETE FROM blocks WHERE slot=? AND digest=?").run(slot,sum);
  assert.equal((await retry()).status,422);
  await put(original);
  await put(original);
  const state=app.store.state();
  assert.equal(state.revision,revision);
  assert.deepEqual(state.active,active);
  assert.deepEqual(state.inventory.filter(r=>r.slot===slot).map(r=>r.digest).sort(),[sha(alternate),sum].sort());
  assert.equal((await retry()).status,200);
}

test("publication verifies complete slots and version, allows only signed-in reads and keeps history before new rows",async t=>{
  const app=setup(t), {get,bridge}=app;
  const active={};
  const site="app.css app.js chart.js company-names.local.json dream.ico dream.svg icons.js index.html names.js quotes.js screen.css screen.js watchlist.js sessions.js intraday.js intraday.css";
  const api="health instruments quotes market-caps screen sparks";
  const fixture=names=>Object.fromEntries(names.split(" ").map(n=>[n,gzipSync(JSON.stringify({file:n}))]));
  async function upload(slot,fields) {
    const blob=frame(fields), sum=sha(blob);
    const r=await bridge("block",blob,{"X-Block":slot,"X-Digest":sum,"X-History":slot[0]==="h"?sum:""});
    assert.equal(r.status,200,slot);
    active[slot]=sum;
  }
  const homepage = '<html data-published lang="zh-CN"><body>Terminal</body></html>';
  await upload("site",{...fixture(site),"index.html":gzipSync(homepage)});
  await upload("api",{...fixture(api),"l:s:SPCX":Buffer.from(JSON.stringify([logoSource,logoTag,"image/png"]))});
  const history=Array.from({length:256},()=>({})), recent=Array.from({length:16},()=>({}));
  const bucket=(s,n)=>[...s].reduce((b,c)=>(b*31+c.charCodeAt(0))%n,0);
  const row=["2026-06-12",80,90,78,85,99], last=["2026-06-15",85,86,77,81,98];
  const tickers=["s:SPCX"];
  for(let i=0;i<256;i++) {
    let k=0;
    while(k<100000 && bucket("s:T"+k,256)!==i) k++;
    assert.ok(k<100000);
    tickers.push("s:T"+k);
  }
  tickers.push("i:NDX");
  for(const id of tickers) {
    history[bucket(id,256)][id]=gzipSync(JSON.stringify(row));
    recent[bucket(id,16)]["r:"+id]=Buffer.from(JSON.stringify({
      id,securityId:id==="i:NDX"?null:"current-"+id,version:7,base:1,rows:[last]
    }));
  }
  for(const [i,group] of history.entries()) await upload("h"+i,group);
  for(const [i,group] of recent.entries()) await upload("d"+i,group);
  const info={count:tickers.length,version:7,asof:"2026-06-15",basis:"b",identity:"i",hasCaps:true,
    update:{version:7,identityRevision:"i",basisRevision:"b"},screen:{version:7,ready:true,generated:1}};
  const change={revision:crypto.randomUUID(),previous:"",info,active};
  const publish=opts=>bridge("publish",JSON.stringify({...change,...opts}));
  assert.equal((await publish({active:{...active,h0:sha("missing")}})).status,422);
  assert.equal((await publish()).status,200);
  assert.equal((await publish()).status,200);
  const reversed=obj=>Object.fromEntries(Object.entries(obj).reverse());
  assert.equal((await publish({active:reversed(active),info:reversed(info)})).status,200);
  assert.equal((await publish({active:{...active,h0:sha("different")}})).status,409);
  assert.equal((await publish({info:{...info,source:"a".repeat(40)}})).status,409);
  assert.equal((await publish({info:{...info,screen:{...info.screen,generated:2}}})).status,409);
  assert.deepEqual(app.store.state().info,info);
  assert.deepEqual(app.store.state().active,active);
  await repairActive(app,"d"+bucket("s:SPCX",16),frame({"@parts":Buffer.from("{}")}),publish);
  assert.equal((await publish({revision:crypto.randomUUID()})).status,409);
  assert.equal((await publish({previous:change.revision,revision:crypto.randomUUID(),
    info:{...info,hasCaps:false}})).status,409);
  const cookie=await signIn(app,true);
  const read=async path=>{
    const response=await get(path,{cookie});
    checkAccessHeaders(response,false,path==="/"||path==="/index.html");
    return response;
  };
  for (const path of ["/app.js","/api/instruments","/api/market-caps","/api/screen","/api/screen/status"]) {
    assert.equal((await read(path)).status,200,path);
  }
  const first=await get("/market",{cookie,"Sec-Fetch-Site":"same-origin","Sec-Fetch-Mode":"navigate"});
  checkAccessHeaders(first,false,true);
  assert.equal(first.status,200);
  assert.equal(first.headers.get("X-Dream-Revision"),change.revision);
  assert.match(await first.text(),/<html data-published data-arriving="true" lang="zh-CN">/);
  for(const path of ["/","/login","/index.html","/?from=bookmark","/index.html?x"]){
    const revisit=await get(path,{cookie});
    checkAccessHeaders(revisit,true);
    const content=await revisit.text();
    assert.equal(content.match(/<title>([^<]*)<\/title>/)?.[1],"美国梦");
    assert.match(content,/id="google-login"/);
    assert.doesNotMatch(content,/data-published|src="app\.js"/);
  }
  const refresh=await get("/market",{cookie});
  assert.equal(refresh.status,303);
  assert.equal(refresh.headers.get("Location"),"/");
  const quiet=await signIn(app,false);
  assert.equal(await (await get("/market",{cookie:quiet})).text(),homepage);
  assert.equal((await read("/clocks.js")).status,404);
  assert.equal((await read("/profile.js")).status,404);
  assert.equal((await read("/market-sync.js")).status,404);
  const data=await (await read("/api/bars?id=s%3ASPCX")).json();
  assert.deepEqual(data.rows,[row,last]);
  assert.equal(data.securityId,"current-s:SPCX");
  const status=await (await read("/api/update/status")).json();
  assert.equal(status.cloud.signedIn,true);
  assert.equal(status.cloud.site,active.site);
  assert.equal(status.cloud.revision,change.revision);
  const quote=await read("/api/quotes");
  assert.equal(quote.headers.get("X-Dream-Revision"),change.revision);
  assert.deepEqual(JSON.parse(gunzipSync(await quote.arrayBuffer())),{file:"quotes"});
  assert.equal((await read("/api/bars?id=s:SPCX&id=s:FOO")).status,400);
  assert.equal((await read("/api/actions?id=i:SPX")).status,400);
  assert.equal((await read("/api/bars?id=s:MISSING")).status,404);
  assert.equal((await get("/api/quotes")).status,401);
  const logoPath="/api/logo?id=s%3ASPCX&v="+logoTag;
  assert.equal((await get(logoPath)).status,401);
  assert.equal((await read(logoPath+"&extra=y")).status,400);
  assert.equal((await read("/api/logo?id=s:SPCX&v="+"0".repeat(43))).status,404);
  assert.equal((await read("/api/logo?id=s:UNKNOWN&v="+logoTag)).status,404);
  assert.equal(app.logos.length,0);
  const mark=await read(logoPath);
  assert.equal(mark.status,200);
  assert.equal(mark.headers.get("X-Dream-Revision"),change.revision);
  assert.deepEqual(await mark.json(),{image:"data:image/png;base64,"+logoData.toString("base64")});
  assert.equal((await read(logoPath)).status,200);
  assert.equal((await get(logoPath)).status,401);
  assert.equal(app.logos.length,1);
  assert.equal(app.logos[0].options.redirect,"error");
  assert.deepEqual(Object.keys(app.logos[0].options.headers).sort(),["Accept","User-Agent"]);
  const quotePath="/api/intraday?id=s:SPCX&feed=nasdaq";
  assert.equal((await get(quotePath)).status,401);
  assert.equal((await read(quotePath)).status,404); // older directory has no intraday flag
  for(const query of ["id=i:NDX&feed=nasdaq","id=i:UNKNOWN&feed=yahoo","id=s:SPCX&feed=any","id=s:SPCX&id=s:AAPL&feed=recent",
                      "id=s:AAPL%2fMSFT&feed=nasdaq","id=s:AAPL&feed=nasdaq&days=7"]){
    assert.equal((await read("/api/intraday?"+query)).status,400);
  }
  assert.equal((await read("/api/intraday?id=s:NONEXIST&feed=yahoo")).status,404);
  assert.equal((await read("/api/intraday?id=i:SPX&feed=yahoo")).status,404);
  assert.equal(app.charts.length,0);
  const indexPath="/api/intraday?id=i%3ANDX&feed=yahoo";
  assert.equal((await get(indexPath)).status,401);
  const beforeIndex=await read(indexPath);
  assert.equal(beforeIndex.headers.get("X-Dream-Revision"),change.revision);
  const firstIndex=await beforeIndex.json();
  assert.equal(firstIndex.securityId,null);
  assert.equal(firstIndex.version,7);
  assert.deepEqual(firstIndex.series.rows,[[1782912600,25410.2]]);
  assert.equal(app.charts.length,1);
  app.charts.length=0;
  // The previous site and listing directory predate valuations.
  assert.equal((await read("/valuation.js")).status,404);
  assert.equal((await read(forecastPath)).status,404);
  for (const query of ["id=i:SPX&feed=forecast","id=s:SPCX&feed=nasdaq","id=s:SPCX","feed=forecast",
                       "id=s:SPCX&id=s:AAPL&feed=forecast","id=s:SPCX&feed=reported&feed=forecast",
                       "id=s:SPCX&feed=forecast&days=7"]) {
    assert.equal((await read("/api/valuation?"+query)).status,400,query);
  }
  assert.equal((await read("/api/valuation?id=s:NONEXIST&feed=reported")).status,404);
  assert.equal(app.forecasts.length,0);

  const previous=change.revision, revision=crypto.randomUUID(), asof="2026-07-01";
  const updated={...info,version:8,asof,layout:2,ledgerThrough:asof,
    update:{...info.update,day:asof,version:8},
    screen:{...info.screen,day:asof,version:8,generated:2,reportVersion:8,preliminary:false,step:4}};
  const migration={previous,revision,info:updated};
  // Merely changing a manifest must not relabel old data as a new issue or session.
  assert.equal((await publish({...migration,info:{...updated,layout:undefined}})).status,422);
  assert.equal((await publish(migration)).status,422);
  const today=[asof,82,87,75,87,115], target="s:SPCX", part=bucket(target,16);
  for (let i=0;i<16;i++) {
    const group={}, links={};
    for (const id of tickers.filter(k=>bucket(k,16)===i)) {
      const securityId=id==="i:NDX"?null:"current-"+id;
      group["r:"+id]=Buffer.from(JSON.stringify({id,securityId,base:1,intraday:id===target,
        segments:id===target?["20262","20263"]:[]}));
      if (securityId) group["a:"+id]=gzipSync(JSON.stringify({id,securityId,events:[],issues:[]}));
    }
    if (i===part) {
      for (const [q,price] of [["20262",last],["20263",today]]) {
        const slot="q"+q+"-"+part;
        await upload(slot,{[target]:gzipSync(JSON.stringify(price))});
        links[q]=active[slot];
      }
    }
    group["@parts"]=Buffer.from(JSON.stringify(links));
    await upload("d"+i,group);
  }
  const missing={...active};
  delete missing["q20262-"+part];
  assert.equal((await publish({...migration,active:missing})).status,422);
  assert.equal((await publish({...migration,info:{...updated,screen:{...updated.screen,step:3}}})).status,422);
  assert.equal((await publish({...migration,info:{...updated,screen:{...updated.screen,reportVersion:7}}})).status,422);
  assert.deepEqual((await (await read("/api/bars?id=s:SPCX")).json()).rows,[row,last]);
  const valuationScript=readFileSync(new URL("../web/valuation.js",import.meta.url));
  const updatedSite={...fixture(site),"index.html":gzipSync(homepage),"valuation.js":gzipSync(valuationScript)};
  const partial=frame({...updatedSite,"clocks.js":gzipSync("incomplete")});
  assert.equal((await bridge("block",partial,{"X-Block":"site","X-Digest":sha(partial)})).status,422);
  const incomplete=frame({...updatedSite,"updates.js":gzipSync("incomplete")});
  assert.equal((await bridge("block",incomplete,{"X-Block":"site","X-Digest":sha(incomplete)})).status,422);
  for(const only of ["review.js","review.css"]){
    const half=frame({...updatedSite,[only]:gzipSync("incomplete")});
    assert.equal((await bridge("block",half,{"X-Block":"site","X-Digest":sha(half)})).status,422);
  }
  const additions=["clocks.js","zone-map.js","timezones.json","profile.js","market-sync.js","updates.js","review.js","review.css"];
  for(const name of additions)
    updatedSite[name]=gzipSync(readFileSync(new URL("../web/"+name,import.meta.url)));
  await upload("site",updatedSite);
  assert.equal((await publish(migration)).status,200);
  for(const name of additions){
    const result=await read("/"+name);
    assert.equal(result.status,200);
    const type=name.endsWith(".js")?"text/javascript":name.endsWith(".css")?"text/css":"application/json";
    assert.ok(result.headers.get("Content-Type").startsWith(type));
    assert.deepEqual(Buffer.from(await result.arrayBuffer()),updatedSite[name]);
  }
  const script=await read("/valuation.js");
  assert.equal(script.status,200);
  assert.match(script.headers.get("Content-Type"),/^text\/javascript/);
  assert.equal(script.headers.get("X-Dream-Revision"),revision);
  assert.deepEqual(gunzipSync(await script.arrayBuffer()),valuationScript);
  assert.equal((await get("/valuation.js")).status,401);
  const minute=await read(quotePath);
  assert.equal(minute.headers.get("X-Dream-Revision"),revision);
  const answer=await minute.json();
  assert.equal(answer.id,target);
  assert.equal(answer.securityId,"current-"+target);
  assert.equal(answer.version,8);
  assert.equal(answer.series.rows[0][2],82);
  assert.equal((await read(quotePath)).status,200);
  assert.equal(app.charts.length,1);
  assert.deepEqual(Object.keys(app.charts[0].options.headers).sort(),["Accept","User-Agent"]);
  assert.equal(app.charts[0].options.redirect,"error");
  assert.equal((await get(quotePath)).status,401);
  assert.equal((await read("/api/intraday?id="+tickers[1]+"&feed=nasdaq")).status,404);
  assert.equal((await read("/api/valuation?id="+tickers[1]+"&feed=forecast")).status,404);
  const estimate=await read(forecastPath);
  assert.equal(estimate.status,200);
  assert.equal(estimate.headers.get("X-Dream-Revision"),revision);
  const forecast=await estimate.json();
  assert.equal(forecast.id,target);
  assert.equal(forecast.securityId,answer.securityId);
  assert.equal(forecast.version,8);
  assert.equal(forecast.feed,"forecast");
  assert.deepEqual(forecast.series,{symbol:"SPCX",rows:[["Dec 2026",2.94,10]]});
  assert.deepEqual(await (await read(quotePath)).json(),answer);
  assert.deepEqual(await (await read(forecastPath)).json(),forecast);
  assert.equal((await get(forecastPath)).status,401);
  assert.equal(app.forecasts.length,1);
  assert.equal(app.charts.length,1);
  assert.equal(app.forecasts[0].options.redirect,"error");
  const afterIndex=await read(indexPath);
  assert.equal(afterIndex.headers.get("X-Dream-Revision"),revision);
  assert.equal((await afterIndex.json()).version,8);
  assert.equal(app.charts.length,2);
  assert.deepEqual(Object.keys(app.forecasts[0].options.headers).sort(),["Accept","User-Agent"]);
  const bars=await read("/api/bars?id=s:SPCX");
  assert.equal(bars.headers.get("X-Dream-Revision"),revision);
  assert.deepEqual(await bars.json(),{id:target,securityId:"current-"+target,version:8,rows:[row,last,today]});
  const ledger=await read("/api/actions?id=s:SPCX");
  assert.equal(ledger.headers.get("X-Dream-Revision"),revision);
  assert.deepEqual(await ledger.json(),{id:target,securityId:"current-"+target,version:8,through:asof,
    revision:info.basis,identityRevision:info.identity,events:[],issues:[]});
  await repairActive(app,"q20262-"+part,frame({[target]:gzipSync(JSON.stringify(today))}),()=>publish(migration));
  assert.deepEqual((await (await read("/api/bars?id=s:SPCX")).json()).rows,[row,last,today]);
  assert.equal((await publish({previous:revision,revision:crypto.randomUUID(),info:{
    ...updated,screen:{...updated.screen,preliminary:true,step:3}}})).status,409);
  // Even a valid staged blob cannot replace the one pinned by this directory.
  const pinned=active["q20262-"+part];
  await upload("q20262-"+part,{[target]:gzipSync(JSON.stringify(today))});
  assert.equal((await publish({previous:revision,revision:crypto.randomUUID(),info:updated})).status,422);
  assert.deepEqual((await (await read("/api/bars?id=s:SPCX")).json()).rows,[row,last,today]);
  // Publish a site with different offsets. A warmed reader must switch only at commit.
  active["q20262-"+part]=pinned;
  const next=crypto.randomUUID(), replacement=gzipSync("replacement");
  await upload("site",{...updatedSite,"app.css":gzipSync("changed offsets"),"valuation.js":replacement});
  assert.deepEqual(gunzipSync(await (await read("/valuation.js")).arrayBuffer()),valuationScript);
  // Interrupt the write after switching the SQL pointer, before deleting old blocks.
  const execute=app.store.db.exec;
  const fault=t.mock.method(app.store.db,"exec",(sql,...args)=>{
    if (sql.startsWith("DELETE FROM blocks")) throw Error("simulated rollback");
    return execute(sql,...args);
  });
  assert.equal((await publish({previous:revision,revision:next,info:updated})).status,503);
  fault.mock.restore();
  assert.equal(app.store.state().revision,revision);
  assert.deepEqual(gunzipSync(await (await read("/valuation.js")).arrayBuffer()),valuationScript);
  assert.equal((await publish({previous:revision,revision:next,info:updated})).status,200);
  const changed=await read("/valuation.js");
  assert.equal(changed.headers.get("X-Dream-Revision"),next);
  assert.deepEqual(Buffer.from(await changed.arrayBuffer()),replacement);
  app.restart();
  assert.deepEqual((await (await read("/api/bars?id=s:SPCX")).json()).rows,[row,last,today]);
});

function checkAccessHeaders(res, login = false, terminal = false) {
  const h = res.headers;
  assert.equal(h.get("Cache-Control"), "no-store");
  assert.equal(h.get("X-Content-Type-Options"), "nosniff");
  assert.equal(h.get("X-Frame-Options"), "DENY");
  assert.equal(h.get("Cross-Origin-Resource-Policy"), "same-origin");
  assert.equal(h.get("Cross-Origin-Opener-Policy"), login?"same-origin-allow-popups":"same-origin");
  assert.equal(h.get("Referrer-Policy"), login ? "strict-origin-when-cross-origin" : "no-referrer");
  assert.match(h.get("Strict-Transport-Security"), /(?:^|;\s*)max-age=31536000(?:;|$)/);
  for (const feature of ["camera", "microphone", "geolocation"]) {
    const policy=terminal&&feature==="geolocation"?"(self)":"()";
    assert.ok(h.get("Permissions-Policy").split(",").map(s=>s.trim()).includes(feature+"="+policy));
  }
  const directives = new Map(h.get("Content-Security-Policy").split(";").map(s=>{
    const [name,...values]=s.trim().split(/\s+/);
    return [name,values];
  }));
  for (const key of ["default-src", "frame-ancestors", "base-uri"]) {
    assert.deepEqual(directives.get(key), ["'none'"], key);
  }
  assert.deepEqual(directives.get("form-action"), ["'self'"]);
  if (login) {
    assert.deepEqual(directives.get("frame-src"), ["https://accounts.google.com/gsi/"]);
    assert.deepEqual(directives.get("connect-src"), ["'self'", "https://accounts.google.com/gsi/"]);
    const scripts=directives.get("script-src");
    assert.equal(scripts.length, 2);
    assert.match(scripts[0], /^'nonce-[A-Za-z0-9_-]+'$/);
    assert.equal(scripts[1], "https://accounts.google.com/gsi/client");
  } else {
    assert.deepEqual(directives.get("script-src"), ["'self'"]);
    assert.deepEqual(directives.get("connect-src"), ["'self'"]);
  }
}

test("owner sign-out clears browser cookies and revokes only this browser session and its pending entry", async t=>{
  const app=setup(t);
  const cookie=await signIn(app,true);
  const other=await signIn(app);
  const pending=await challenge(app.get);
  const out=await app.post("/logout","",{cookie:cookie+"; "+pending.cookie,origin,"X-Atlas-Request":"update"});
  assert.equal(out.status,204);
  checkAccessHeaders(out);
  const removed=out.headers.getSetCookie().sort();
  assert.deepEqual(removed,["challenge-"+pending.slot,"google"].map(name=>
    "__Host-dream-"+name+"=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0"));
  assert.equal((await app.get("/market",{cookie})).status,303);
  assert.equal(app.db.prepare("SELECT COUNT(*) AS n FROM terminal_entries").get().n,1);
  for (const path of ["/app.js","/api/quotes","/api/screen","/api/intraday?id=s:SPCX&feed=nasdaq",
                     "/valuation.js",forecastPath]) {
    const denied=await app.get(path,{cookie});
    assert.equal(denied.status,401);
    checkAccessHeaders(denied);
  }
  const landing=await app.get("/",{cookie});
  assert.equal(landing.status,200);
  checkAccessHeaders(landing,true);
  // Without a published snapshot an owner sees the normal temporary-unavailable response.
  const remaining=await app.get("/api/health",{cookie:other});
  assert.equal(remaining.status,503);
  checkAccessHeaders(remaining);
  assert.equal(app.db.prepare("SELECT COUNT(*) AS n FROM google_sessions").get().n,1);
});

test("seven-day session deadline is fixed and expires on the exact second",async t=>{
  const app=setup(t);
  const issued=Math.floor(Date.now()/1000);
  let second=issued;
  t.mock.method(Date,"now",()=>second*1000);
  const cookie=await signIn(app);
  const end=issued+7*86400;
  const expires=()=>app.db.prepare("SELECT expires FROM google_sessions").get().expires;
  assert.equal(expires(),end);
  second=end-1;
  assert.equal((await app.get("/api/health",{cookie})).status,503);
  assert.equal(expires(),end);
  second=end;
  assert.equal((await app.get("/api/health",{cookie})).status,401);
});

test("published tabs recheck restored pages and sync logout only after confirmation",async ()=>{
  const source=readFileSync(new URL("../web/app.js",import.meta.url),"utf8");
  const sync=readFileSync(new URL("../web/market-sync.js",import.meta.url),"utf8");
  const code=new Script(sync+"\n"+source.slice(source.indexOf("const publishedTerminal="),source.indexOf("const updatePanel=")));
  const sent=[],navigation=[],notice=[],suspended=[];
  let bus,status=204;
  class Channel {
    constructor(name){assert.equal(name,"dream-session");bus=this;}
    postMessage(x){sent.push(x);}
  }
  function mount(withProfile){
    const root={hasAttribute:key=>key==="data-published"},body={inert:false},logout={},events={};
    const location={hash:"#s%3AAAPL",reload:()=>navigation.push("reload"),replace:x=>navigation.push(x)};
    const dreamProfile=withProfile?{
      tag:"test",dirty:()=>false,suspendLogout:on=>suspended.push(on),
      close(){root.hidden=true;body.inert=true;location.replace("/")}
    }:undefined;
    code.runInNewContext({
      document:{documentElement:root,body},location,AbortController,setTimeout,clearTimeout,
      window:{BroadcastChannel:Channel,dreamProfile},BroadcastChannel:Channel,
      addEventListener:(key,cb)=>{events[key]=cb;},
      $:id=>{assert.equal(id,"cloudLogout");return logout;},
      notify:x=>notice.push(x),
      fetch:async(path,opts)=>{
        assert.equal(path,"/logout");
        assert.equal(opts.method,"POST");
        assert.equal(opts.signal.aborted,false);
        assert.equal(opts.headers["X-Atlas-Request"],"update");
        assert.equal(opts.headers["X-Dream-Profile"],dreamProfile?.tag);
        assert.equal(body.inert,true);
        if(withProfile)assert.equal(suspended.at(-1),true);
        return new Response(null,{status});
      }
    });
    return {root,body,logout,events};
  }
  const cached=mount(true);
  cached.events.pageshow({persisted:false});
  assert.deepEqual(navigation,[]);
  cached.events.pagehide({persisted:true});
  assert.equal(cached.root.hidden,true);
  cached.events.pageshow({persisted:true});
  assert.deepEqual(navigation,["reload"]);
  const {body,logout}=mount(true);
  status=503;
  await logout.onclick();
  assert.deepEqual(suspended,[true,false]);
  assert.equal(body.inert,false);
  assert.equal(logout.disabled,false);
  assert.equal(notice.length,1);
  assert.deepEqual(sent,[]);
  assert.deepEqual(navigation,["reload"]);
  status=204;
  await logout.onclick();
  assert.deepEqual(suspended,[true,false,true]);
  assert.equal(body.inert,true);
  assert.equal(sent.length,1);
  assert.equal(sent[0].type,"signed-out");
  assert.equal(sent[0].tag,"test");
  assert.deepEqual(navigation,["reload","/"]);
  const {events}=mount(false); // previously opened tab without an account profile
  bus.onmessage({data:"signed-out"});
  assert.deepEqual(navigation,["reload","/","/"]);
  events.hashchange();
  assert.equal(navigation.at(-1),"/#s%3AAAPL");
});
