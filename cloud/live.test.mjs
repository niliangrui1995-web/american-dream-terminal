import {test} from "node:test";
import assert from "node:assert/strict";
import {checkCacheRace} from "./tests/cache-race.mjs";
import {decodeTrade,chartTrade,validHours,liveDirectory,relay,liveRequest} from "./live.mjs";

const day="2026-11-27",open=Date.parse(day+"T14:30:00Z")/1000,close=open+12600;
const hours=[day,open,close],at=open+1900;
const snapshot={revision:"rev",info:{version:20,liveHours:[hours],update:{deadlines:[[day,close+1800]]}}};
const ticker=id=>({id,intraday:true,securityId:id.startsWith("s:")?"current":null});
const symbols=new Map([["ABC","s:ABC"],["^VIX","i:VIX"],["BRK-B","s:BRK.B"]]);

function variable(value) {
  const bytes=[];
  while(value>=128){bytes.push(value%128+128);value=Math.floor(value/128)}
  return [...bytes,value];
}
function record({symbol="ABC",price=12.5,stamp=at-2,currency="USD",venue="NMS",type=8,phase=1,more=[]}={}){
  const bytes=[];
  const text=(key,value)=>bytes.push(...variable(key*8+2),value.length,...Buffer.from(value));
  const num=(key,value)=>bytes.push(...variable(key*8),...variable(value));
  const float=(key,value)=>{
    const f=Buffer.alloc(4);f.writeFloatLE(value);bytes.push(...variable(key*8+5),...f);
  };
  text(1,symbol);float(2,price);num(3,stamp*2000);text(4,currency);text(5,venue);
  num(6,type);num(7,phase);float(8,10);num(9,2*8300000123);float(12,0.5);
  num(22,100);num(27,2);float(47,1);bytes.push(...more);
  return JSON.stringify({type:"pricing",message:Buffer.from(bytes).toString("base64")});
}
function chart(){
  return {chart:{result:[{timestamp:[at],meta:{symbol:"ABC",exchangeName:"NMS",currency:"USD",dataGranularity:"1d",
    exchangeTimezoneName:"America/New_York",instrumentType:"EQUITY",regularMarketPrice:12.5,
    chartPreviousClose:12,regularMarketTime:at},indicators:{quote:[{open:[12.2],low:[11],high:[13],close:[12.5],volume:[300]}]}}]}};
}

test("exchange day gates subscriptions and every heartbeat, including a holiday early close",()=>{
  assert.equal(validHours({}),true);
  assert.equal(validHours(snapshot.info),true);
  for(const row of [[day,open-3600,close],[day,open,close+10800],["2026-11-28",open,close],[day,String(open),close]])
    assert.equal(validHours({...snapshot.info,liveHours:[row]}),false);
  const ids=["s:ABC","i:VIX","s:OLD","s:WRONG"];
  const lookup=id=>id==="s:OLD"?{...ticker(id),intraday:false}:id==="s:WRONG"?ticker("s:ABC"):ticker(id);
  assert.deepEqual(liveDirectory(snapshot,ids,lookup,open).items,[["s:ABC","current"],["i:VIX",null]]);
  for(const time of [open-1,close,close+1])assert.equal(liveDirectory(snapshot,ids,lookup,time).code,409);
  assert.equal(liveDirectory(snapshot,["s:OLD"],lookup,at).code,404);
  for(const input of [null,["s:ABC","s:ABC"],["i:FAKE"],["s:a.b"],["s:ABC?injected"],Array.from({length:33},(_,i)=>"s:S"+i)])
    assert.equal(liveDirectory(snapshot,input,lookup,at).code,400);
  assert.deepEqual(liveDirectory(snapshot,[],()=>assert.fail(),at).items,[]);
});
test("decode the provider envelope, 64-bit volume, class shares and delayed indices",()=>{
  const read=options=>decodeTrade(record(options),symbols,hours,at);
  assert.deepEqual(read(),{id:"s:ABC",ts:at-2,price:12.5,volume:8300000123,prev:12,delayed:false});
  assert.equal(read({symbol:"BRK-B",venue:"NYQ"}).id,"s:BRK.B");
  const delayed=read({symbol:"^VIX",type:9,venue:"CXI",stamp:at-900});
  assert.equal(delayed.delayed,true);
  assert.equal(delayed.ts,at-900);
  assert.equal(delayed.volume,null);
  for(const options of [{symbol:"WRONG"},{type:9},{phase:0},{phase:2},{price:NaN},{price:0},{price:-2},
    {venue:"LSE"},{currency:"GBP"},{stamp:open-1},{stamp:at+12},{stamp:close},{more:[0x0a,0x01,0x43]},
    {more:[0xa0,0x80]},{more:[0x93,0x02]},{more:[0x82,0x02,0x78]}])assert.equal(read(options),null);
  for(const raw of [null,"","{","x".repeat(4097),JSON.stringify({type:"pricing",message:"!"}),new ArrayBuffer(5)])
    assert.equal(decodeTrade(raw,symbols,hours,at),null);
  assert.equal(decodeTrade(record(),symbols,hours,close),null);
});
test("HTTP fallback rejects old dates and incorrect identities, never borrows a prior range",()=>{
  const parse=doc=>chartTrade("s:ABC",doc,hours,at);
  const q=parse(chart());
  assert.deepEqual(q.range,[12.2,13,11]);assert.equal(q.volume,300);
  for(const fields of [{symbol:"ABD"},{regularMarketTime:open-1},{exchangeName:"LSE"},{regularMarketTime:at+3},
    {instrumentType:"INDEX"},{currency:"CNY"},{exchangeTimezoneName:"UTC"},{dataGranularity:"1m"}]){
    const doc=chart();Object.assign(doc.chart.result[0].meta,fields);
    assert.equal(parse(doc),null);
  }
  const old=chart();old.chart.result[0].timestamp=[open-86400];
  assert.equal(parse(old).range,undefined);
  assert.equal(parse(old).volume,null);
  const sp=chart();
  Object.assign(sp.chart.result[0].meta,{symbol:"^GSPC",instrumentType:"INDEX",exchangeName:"SNP"});
  assert.equal(chartTrade("i:SPX",sp,hours,at).id,"i:SPX");
  assert.equal(chartTrade("i:DJI",sp,hours,at),null);
});
function liveBatch(store) {
  const body='["s:ABC"]',origin="https://example.invalid";
  const req=new Request(origin+"/api/live",{method:"POST",body,headers:{
    Origin:origin,Cookie:"private=1","X-Atlas-Request":"live","Content-Type":"application/json","Content-Length":String(body.length)}});
  return liveRequest(req,"session",store,{"Cache-Control":"no-store"});
}
test("a validated HTTP batch strips credentials, respects the cache and conceals the session lease",async t=>{
  t.mock.method(Date,"now",()=>at*1000);
  let calls=0;
  t.mock.method(globalThis,"fetch",async(url,options)=>{
    calls++;
    assert.equal(url,"https://query1.finance.yahoo.com/v8/finance/chart/ABC?interval=1d&range=1d&includePrePost=false");
    assert.equal(options.redirect,"error");
    assert.deepEqual(Object.keys(options.headers),["Accept","User-Agent"]);
    return Response.json(chart());
  });
  const store={read:(sid,path,ids)=>({...liveDirectory(snapshot,ids,ticker),expires:close})};
  for(let i=0;i<2;i++){
    const res=await liveBatch(store);
    const value=await res.json();
    assert.equal(res.headers.get("X-Dream-Revision"),snapshot.revision);
    assert.equal(value.expires,undefined);
    assert.deepEqual(value.items,[["s:ABC","current"]]);
    assert.equal(value.ticks[0].price,12.5);
  }
  assert.equal(calls,1);
});

test("slow snapshots cannot displace a newer tick or borrow another listing's tick",t=>
  checkCacheRace(t,{
    async read(sid) {
      const store={read:()=>({hours,expires:close,version:1,revision:"race",items:[["s:ABC",sid]]})};
      return (await (await liveBatch(store)).json()).ticks;
    },
    success:()=>Response.json(chart()),failure:()=>Response.json({}),
    older:()=>{
      const doc=chart();
      Object.assign(doc.chart.result[0].meta,{regularMarketTime:at-10,regularMarketPrice:12});
      return Response.json(doc);
    },
    empty:[],ttlMs:5000,errorMs:18000,at:at*1000
  }));

class Socket extends EventTarget {
  sent=[];
  accept(){this.accepted=true}
  send(data){this.sent.push(JSON.parse(data))}
  message(data){this.dispatchEvent(new MessageEvent("message",{data}))}
  close(code){this.closed=code}
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
test("locked stream forwards only requested prices, revalidates logout and closes both halves",async t=>{
  t.mock.timers.enable({apis:["setTimeout","Date"],now:at*1000});
  let valid=true;
  const read=async ids=>valid?{...liveDirectory(snapshot,ids,ticker),expires:close}:{code:401};
  const server=new Socket(),provider=new Socket();
  t.mock.method(globalThis,"fetch",async(url,init)=>{
    assert.equal(url,"https://streamer.finance.yahoo.com/?version=2");
    assert.deepEqual(init.headers,{Upgrade:"websocket"});
    return {status:101,webSocket:provider};
  });
  relay(server,read);server.message('["s:ABC"]');await settle();
  assert.deepEqual(provider.sent,[{subscribe:["ABC"]}]);
  assert.equal(server.sent[0].type,"ready");
  assert.equal(server.sent[0].expires,undefined);
  provider.message(record({symbol:"BRK-B"}));provider.message(record());
  assert.equal(server.sent.length,2);assert.equal(server.sent[1].tick.id,"s:ABC");
  t.mock.timers.tick(18000);await settle();
  assert.equal(server.sent[2].type,"clock");
  valid=false;t.mock.timers.tick(18000);await settle();
  assert.equal(server.closed,4001);assert.equal(provider.closed,1000);
  provider.message(record());assert.equal(server.sent.length,3);
});
test("a second subscription, empty input and expired leases are rejected",async t=>{
  t.mock.timers.enable({apis:["setTimeout","Date"],now:at*1000});
  const read=async ids=>({...liveDirectory(snapshot,ids,ticker),expires:at+5});
  const sockets=[];
  t.mock.method(globalThis,"fetch",async()=>{
    const provider=new Socket();sockets.push(provider);return {status:101,webSocket:provider};
  });
  const invalid=new Socket();relay(invalid,read);invalid.message("[]");assert.equal(invalid.closed,4000);
  const duplicate=new Socket();relay(duplicate,read);duplicate.message('["s:ABC"]');await settle();
  duplicate.message('["s:ABC"]');assert.equal(duplicate.closed,4000);
  const server=new Socket();relay(server,read);server.message('["s:ABC"]');await settle();
  t.mock.timers.tick(5000);sockets.at(-1).message(record());assert.equal(server.closed,4001);
  const waiting=new Socket();relay(waiting,read);t.mock.timers.tick(12500);assert.equal(waiting.closed,4008);
});
