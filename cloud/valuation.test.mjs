import {test} from "node:test";
import assert from "node:assert/strict";
import {checkCacheRace} from "./tests/cache-race.mjs";
import {validValuationQuery,valuations} from "./valuation.mjs";

const id={id:"s:AAPL",securityId:"issuer-AAPL",version:1,revision:"initial"};
const raw={ORG_CODE:"10130187",SECUCODE:"AAPL.O",SECURITY_CODE:"AAPL",
  CURRENCY_ABBR:"USD",REPORT_TYPE:"2026/Q4",DATE_TYPE_CODE:"007",
  START_DATE:"2026-06-28",REPORT_DATE:"2026-09-26",NOTICE_DATE:"2026-11-02",
  DILUTED_EPS:2.10,PARENT_HOLDER_NETPROFIT:42};
const financials=(...data)=>Response.json({success:true,result:{data}});
const forecast=(symbol,rows)=>Response.json({data:{symbol,quarterlyForecast:{rows},
  yearlyForecast:{rows:[{fiscalEnd:"Sep 2027",consensusEPSForecast:100}]}}});

test("known symbols, independent feeds, current identity and no annual substitution",async t=>{
  const calls=[];
  t.mock.method(globalThis,"fetch",async(url,options)=>{
    calls.push([url,options]);
    return url.startsWith("https://api.nasdaq.com/")
      ?forecast("aapl",[{fiscalEnd:"Dec 2026",consensusEPSForecast:2.94,noOfEstimates:10}])
      :financials(raw);
  });
  for(const key of ["s:BAD/USD","i:SPX","",null]) assert.equal(validValuationQuery(key,"reported"),false);
  for(const f of ["unknown","yearly","nasdaq"])assert.equal((await valuations(id,f)).code,404);
  assert.equal((await valuations({...id,securityId:""},"forecast")).code,404);
  assert.equal(calls.length,0);
  const first=await valuations(id,"reported");
  assert.equal(first.revision,"initial");
  assert.deepEqual(first.value.series.rows,[["10130187","AAPL.O","USD","2026/Q4","007",
    "2026-06-28","2026-09-26",2.10,42,"2026-11-02"]]);
  assert.deepEqual((await valuations(id,"forecast")).value.series.rows,[["Dec 2026",2.94,10]]);
  assert.deepEqual(await valuations(id,"reported"),first);
  assert.equal(calls.length,2);
  const url=new URL(calls[0][0]);
  assert.equal(url.origin,"https://datacenter.eastmoney.com");
  assert.equal(url.searchParams.get("filter"),'(SECURITY_CODE="AAPL")');
  assert.equal(calls[1][0],"https://api.nasdaq.com/api/analyst/AAPL/earnings-forecast");
  for(const [,options] of calls){
    assert.equal(options.redirect,"error");
    assert.deepEqual(Object.keys(options.headers).sort(),["Accept","User-Agent"]);
  }
  await valuations({...id,version:2},"reported");
  await valuations({...id,revision:"next"},"reported");
  await valuations({...id,securityId:"other"},"reported");
  assert.equal(calls.length,5);
});

test("financial issuer fallback pairs EPS with income and keeps missing distinct from zero",async t=>{
  const eps={...raw,REPORT:raw.REPORT_TYPE,ITEM_NAME:"摊薄每股收益-普通股",AMOUNT:0};
  const profit={...eps,ITEM_NAME:"归属于普通股股东净利润",AMOUNT:-54};
  const urls=[];
  t.mock.method(globalThis,"fetch",async url=>{
    urls.push(url);
    if(url.includes("GMAININDICATOR")) return Response.json({result:null,code:9201});
    return urls.length===2?financials(profit,eps):financials(eps,eps);
  });
  const response=await valuations({...id,revision:"bank"},"reported");
  assert.deepEqual(response.value.series.rows[0].slice(-3),[0,-54,null]);
  assert.ok(urls[1].includes("RPT_USF10_FN_INCOME"));
  assert.equal((await valuations({...id,revision:"duplicate"},"reported")).code,502);
});

test("equivalent Class A earnings are passed to the common browser calculation exactly once",async t=>{
  t.mock.method(globalThis,"fetch",async url=>{
    assert.ok(url.includes("IMAININDICATOR")&&url.includes("BRK_B"));
    return financials({...raw,SECUCODE:"BRK_B.N",SECURITY_CODE:"BRK_B",CURRENCY:"USD",
      BASIC_EPS_CS:15502,ORG_CODE:"10088434"});
  });
  const data=await valuations({...id,id:"s:BRK.B",revision:"equivalent"},"reported");
  assert.equal(data.value.series.rows[0][7],15502);
});

test("unusable responses are isolated from other feeds and never reused after a revision",async t=>{
  const replies=[()=>financials({...raw,SECURITY_CODE:"OTHER"}),()=>financials({...raw,SECUCODE:"OTHER.O"}),
    ()=>financials(...Array(13).fill(raw)),()=>new Response(" ".repeat(65537)),()=>new Response("{"),
    ()=>new Response(new Uint8Array([0xff])),()=>forecast("OTHER",[{}]),()=>forecast("AAPL",[])];
  let index=0;
  t.mock.method(globalThis,"fetch",async()=>replies[index++]());
  for(let i=0;i<replies.length;i++){
    const current={...id,revision:"bad-"+i},feed=i>=replies.length-2?"forecast":"reported";
    assert.deepEqual(await valuations(current,feed),{code:502});
    assert.deepEqual(await valuations(current,feed),{code:502});
  }
  assert.equal(index,replies.length);
});

test("late valuations cannot overwrite a fresh consensus or revive an expired one",t=>
  checkCacheRace(t,{
    read:revision=>valuations({...id,revision:"consensus-race-"+revision},"forecast"),
    success:()=>forecast("AAPL",[{fiscalEnd:"Dec 2026",consensusEPSForecast:2.94,noOfEstimates:10}]),
    failure:()=>forecast("OTHER",[{}]),empty:{code:502},ttlMs:3600000,errorMs:90000
  }));
