// Read-only regular-hours stream. The browser never gets a provider connection,
// a publishing capability, or access to arbitrary symbols or upstream URLs.
import { listed, loadBytes } from "./quote-feed.mjs";
import { readAuthJson } from "./google.mjs";

const streamURL="https://streamer.finance.yahoo.com/?version=2";
const agent="AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)";
const utf8=new TextDecoder("utf-8",{fatal:true});
const now=()=>Math.floor(Date.now()/1000);
const price=n=>Number.isFinite(n)&&n>0&&n<1e10;
const indices=new Map("DJI IXIC NBI NDX SOX RUA RUI RUT MID SP600 VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXIBM VXGS VXGOG VXAZN VXSMH XSP SPOTVOL COR1M COR3M COR6M COR1Y COR10D COR30D COR70D COR90D".split(" ").map(k=>["i:"+k,"^"+k]));
indices.set("i:SPX","^GSPC");
indices.set("i:DJTA","^DJT");
indices.set("i:DJUA","^DJU");
const alias=id=>indices.get(id) || (listed(id) ? id.slice(2).replace(".","-") : null);
const stockVenues=new Set(["NMS","NGM","NCM","NYQ","ASE","PCX","BTS"]);
const indexVenues=new Set(["NIM","SNP","DJI","WCB","CXI","NYS"]);
const delayed=new Set(["WCB","CXI","NYS"]);
const accepts=(id,venue)=>(indices.has(id)?indexVenues:stockVenues).has(venue);
const validIds=(ids,max)=>Array.isArray(ids)&&ids.length<=max&&new Set(ids).size===ids.length&&
  ids.every(id=>typeof id==="string"&&!!alias(id));

export function validHours({liveHours,update}) {
  if (liveHours===undefined) return true; // already-published snapshots
  return Array.isArray(liveHours)&&liveHours.length>0&&liveHours.length<=100&&
    liveHours.length===update?.deadlines?.length&&liveHours.every((row,i)=>{
      if (!Array.isArray(row)||row.length!==3) return false;
      const [day,open,close]=row,[stamp,due]=update.deadlines[i];
      if (!Number.isSafeInteger(open)||!Number.isSafeInteger(close)) return false;
      const start=Date.parse(day+"T09:30:00Z")/1000;
      return day===stamp && [14400,18000].includes(open-start) &&
        [12600,23400].includes(close-open) && close+1800===due;
    });
}

// The directory lookup and the revision are captured in the same authenticated
// RPC. A heartbeat passes [] so no per-symbol SQL runs during lease renewal.
export function liveDirectory(snapshot,ids,lookup,at=now()) {
  if (!validIds(ids,32)) return {code:400};
  const {info,revision}=snapshot;
  const hours=info.liveHours?.find(([,open,close])=>at>=open&&at<close);
  if (!hours) return {code:409};
  const items=[];
  for (const id of ids) {
    const meta=lookup(id);
    if (meta?.id!==id || (listed(id)&&(!meta.securityId||meta.intraday!==true))) continue;
    items.push([id,meta.securityId??null]);
  }
  if (ids.length&&!items.length) return {code:404};
  return {revision,version:info.version,hours,items};
}

// Only the small PricingData subset used here is decoded. Prices are fixed32,
// time and cumulative volume are signed (zigzag) 64-bit varints, NOT int32.
function pricing(data) {
  if (typeof data!=="string"||data.length>4096) return null;
  const msg=JSON.parse(data);
  if (msg?.type!=="pricing"||typeof msg.message!=="string"||msg.message.length>2048) return null;
  const bytes=Uint8Array.from(atob(msg.message),ch=>ch.charCodeAt(0));
  const view=new DataView(bytes.buffer), fields=Object.create(null);
  let pos=0;
  function variable() {
    let value=0;
    for (let shift=0;shift<=49;shift+=7) {
      if (pos>=bytes.length) break;
      const n=bytes[pos++];
      value+=(n&127)*2**shift;
      if (n<128&&Number.isSafeInteger(value)) return value;
    }
    throw Error("varint");
  }
  while (pos<bytes.length) {
    const tag=variable(),k=Math.floor(tag/8),wire=tag%8;
    if (!k||k>536870911||Object.hasOwn(fields,k)) return null;
    const expected=({1:2,2:5,3:0,4:2,5:2,6:0,7:0,9:0,12:5})[k];
    if (expected!==undefined&&wire!==expected) return null;
    let value;
    if (wire===0) value=variable();
    else if (wire===1) pos+=8;
    else if (wire===2) {
      const len=variable();
      if (len>bytes.length-pos) return null;
      if (expected===2) value=utf8.decode(bytes.subarray(pos,pos+len));
      pos+=len;
    } else if (wire===5) {
      value=view.getFloat32(pos,true);pos+=4;
    } else return null;
    if (pos>bytes.length) return null;
    fields[k]=value;
  }
  return fields;
}

function trade(id,ts,value,prev,volume,venue,hours,at) {
  if (!accepts(id,venue)||!price(value)||!Number.isSafeInteger(ts)||
      ts<hours[1]||ts>=hours[2]||ts>at+2||at>=hours[2]||at<hours[1]) return null;
  return {id,ts,price:value,prev:price(prev)?prev:null,
    volume:listed(id)&&Number.isSafeInteger(volume)&&volume>0?volume:null,
    delayed:indices.has(id)&&delayed.has(venue)};
}

export function decodeTrade(data,subscriptions,hours,at=now()) {
  try {
    const f=pricing(data),id=f&&subscriptions.get(f[1]);
    if (!id||alias(id)!==f[1]||f[3]%2!==0||f[7]!==1||f[6]!== (listed(id)?8:9)||
        (f[4]!==undefined&&f[4]!=="USD")) return null;
    return trade(id,Math.floor(f[3]/2000),f[2],f[2]-f[12],f[9]/2,f[5],hours,at);
  } catch { return null; }
}

export function chartTrade(id,doc,hours,at=now()) {
  const result=doc?.chart?.result,raw=result?.[0],m=raw?.meta;
  if (!alias(id)||doc?.chart?.error||!Array.isArray(result)||result.length!==1||!m||
      m.symbol!==alias(id)||m.currency!=="USD"||m.dataGranularity!=="1d"||
      m.instrumentType!==(listed(id)?"EQUITY":"INDEX")||
      !(m.exchangeTimezoneName==="America/New_York"||
        (indices.has(id)&&m.exchangeTimezoneName==="America/Chicago"))) return null;
  const q=raw.indicators?.quote?.[0],ts=m.regularMarketTime;
  const t=trade(id,ts,m.regularMarketPrice,m.chartPreviousClose,m.regularMarketVolume,m.exchangeName,hours,at);
  if (!t) return null;
  if (raw.timestamp?.length===1&&Number.isInteger(raw.timestamp[0])&&raw.timestamp[0]>=hours[1]&&
      raw.timestamp[0]<=ts&&q) {
    const [open,high,low,close]=["open","high","low","close"].map(key=>q[key]?.[0]);
    if ([open,high,low,close].every(price)&&low<=Math.min(open,close)&&Math.max(open,close)<=high&&
        Math.abs(close-t.price)<=Math.max(0.0051,t.price*2e-7)) {
      t.range=[open,high,low];
      if (listed(id)&&!t.volume&&Number.isSafeInteger(q.volume?.[0])&&q.volume[0]>0) t.volume=q.volume[0];
    }
  }
  return t;
}

// Public market fields only. Bound the cache and scope it to a publication and
// instrument identity. An illiquid ticker must retain the original trade time.
const snapshots=new Map();
async function snapshot([id,sid],catalog) {
  const key=JSON.stringify([catalog.revision,catalog.hours[0],id,sid]);
  const last=snapshots.get(key);
  if (last?.expires>Date.now()) return last.value;
  const url="https://query1.finance.yahoo.com/v8/finance/chart/"+encodeURIComponent(alias(id))+
    "?interval=1d&range=1d&includePrePost=false";
  let value=null;
  try {
    const data=await loadBytes(url,agent,65536,4100);
    value=chartTrade(id,JSON.parse(utf8.decode(data)),catalog.hours);
  } catch { /* A missing vendor quote cannot substitute another security. */ }
  snapshots.delete(key);
  if (snapshots.size>=128) snapshots.delete(snapshots.keys().next().value);
  snapshots.set(key,{value,expires:Date.now()+(value?5000:18000)});
  return value;
}

function packet({hours,items,revision,version}) {
  return {hours,items,revision,version,now:now()};
}
function disconnect(socket,code=1000) {
  try { socket?.close(code); } catch { /* already closed */ }
}

// One immutable, allowlisted subscription per authenticated page. It is
// renewed against the live session + publication, never stored in the DO.
export function relay(server,read) {
  let done=false,requested=false,upstream,catalog,lease=0,heartbeat;
  const control=new AbortController();
  const timer=setTimeout(()=>stop(4008),12500);
  function stop(code=4010) {
    if (done) return;
    done=true;
    clearTimeout(timer);clearTimeout(heartbeat);
    if (!upstream) control.abort();
    disconnect(upstream);
    disconnect(server,code);
  }
  function send(value) {
    if (done) return;
    if (now()>=lease) return stop(4008);
    if (now()>=catalog.expires) return stop(4001);
    if (now()>=catalog.hours[2]) return stop(4009);
    try { server.send(JSON.stringify(value)); } catch { stop(); }
  }
  function renew() {
    heartbeat=setTimeout(async()=>{
      if (done) return;
      const watchdog=setTimeout(()=>stop(4008),6000);
      try {
        const check=await read([]);
        if (done) return;
        if (check.code===401) return stop(4001);
        if (check.code||check.revision!==catalog.revision||check.hours[0]!==catalog.hours[0])
          return stop(4009);
        lease=now()+26;
        send({type:"clock",now:now()});
        if (!done) renew();
      } catch { stop(); }
      finally { clearTimeout(watchdog); }
    },18000);
  }
  async function subscribe(event) {
    if (requested||typeof event.data!=="string"||event.data.length>1024) return stop(4000);
    requested=true;
    let ids;
    try { ids=JSON.parse(event.data); } catch { return stop(4000); }
    if (!validIds(ids,32)||!ids.length) return stop(4000);
    catalog=await read(ids);
    if (done) return;
    if (catalog.code) return stop(catalog.code===401?4001:4009);
    const symbols=new Map(catalog.items.map(([id])=>[alias(id),id]));
    const res=await fetch(streamURL,{redirect:"error",signal:control.signal,headers:{Upgrade:"websocket"}});
    upstream=res.webSocket;
    if (done||res.status!==101||!upstream) {
      disconnect(upstream);
      await res.body?.cancel();
      return stop();
    }
    clearTimeout(timer);
    lease=now()+26;
    upstream.addEventListener("close",()=>stop());
    upstream.addEventListener("error",()=>stop());
    upstream.addEventListener("message",event=>{
      if (done) return;
      const tick=decodeTrade(event.data,symbols,catalog.hours);
      if (tick) send({type:"trade",now:now(),tick});
    });
    upstream.accept();
    upstream.send(JSON.stringify({subscribe:[...symbols.keys()]}));
    send({type:"ready",...packet(catalog)});
    if (!done) renew();
  }
  server.addEventListener("message",event=>subscribe(event).catch(()=>stop()));
  server.addEventListener("error",()=>stop());
  server.addEventListener("close",()=>stop(1000));
  server.accept();
}

export async function liveRequest(req,session,store,headers) {
  const fail=status=>new Response(null,{status,headers});
  const url=new URL(req.url),h=req.headers;
  if (!session||h.get("Sec-Fetch-Mode")==="navigate") return fail(401);
  if (url.search||h.get("Origin")!==url.origin||
      (h.has("Sec-Fetch-Site")&&h.get("Sec-Fetch-Site")!=="same-origin")) return fail(403);
  const read=ids=>store.read(session,"/api/live",ids);
  if (req.method==="POST") {
    if (h.get("X-Atlas-Request")!=="live"||h.has("Content-Encoding")) return fail(403);
    if (h.get("Content-Type")?.split(";")[0].trim()!=="application/json") return fail(415);
    const n=Number(h.get("Content-Length"));
    if (!Number.isSafeInteger(n)||n<1||n>256) return fail(413);
    let ids;
    try { ids=await readAuthJson(req,n); } catch { return fail(400); }
    if (!validIds(ids,6)||!ids.length) return fail(400);
    const catalog=await read(ids);
    if (catalog.code) return fail(catalog.code);
    const ticks=(await Promise.all(catalog.items.map(item=>snapshot(item,catalog)))).filter(Boolean);
    if (now()>=catalog.expires) return fail(401);
    if (now()>=catalog.hours[2]) return fail(409);
    return Response.json({...packet(catalog),ticks},{headers:{...headers,"X-Dream-Revision":catalog.revision}});
  }
  if (req.method!=="GET") return fail(405);
  if (h.get("Upgrade")?.toLowerCase()!=="websocket") return fail(426);
  const check=await read([]);
  if (check.code) return fail(check.code);
  const [client,server]=Object.values(new WebSocketPair());
  relay(server,read);
  return new Response(null,{status:101,webSocket:client});
}
