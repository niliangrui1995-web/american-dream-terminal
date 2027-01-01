import {test} from 'node:test';
import assert from 'node:assert/strict';
import {checkCacheRace} from './tests/cache-race.mjs';
import {minutes,validMinuteQuery} from './intraday.mjs';
import {valueCache} from './quote-feed.mjs';

const identity={id:'s:BRK.B',securityId:'current',version:13,revision:'batch-A'};
function raw(){
  const meta={symbol:'BRK-B',currency:'USD',exchangeTimezoneName:'America/New_York',instrumentType:'EQUITY',
    dataGranularity:'1m',previousClose:509,regularMarketPrice:510,regularMarketTime:1798135200};
  return {meta,timestamp:[1798135260,1798135320],indicators:{quote:[{close:[510.02,null],volume:[0,0]}]}};
}
const respond=v=>Response.json({chart:{result:[v]}});
test('fixed destinations, share class, private headers and cache identity boundaries',async t=>{
  const calls=[];
  t.mock.method(globalThis,'fetch',async(url,options)=>{
    calls.push({url,options});
    return respond(raw());
  });
  for(const key of ['s:A&B','s:../','i:SPX','s:BRK-B','s:A\n','s:AB/CD','S:QA'])assert.equal(validMinuteQuery(key,'yahoo'),false);
  for(const f of [null,'','6d','yahoo&foo=0'])assert.equal((await minutes(identity,f)).code,404);
  assert.equal((await minutes({...identity,securityId:''},'yahoo')).code,404);
  const one=await minutes(identity,'recent');
  assert.equal(one.revision,'batch-A');
  assert.equal(one.value.series.symbol,'BRK-B');
  assert.deepEqual(one.value.series.rows,[[1798135260,510.02],[1798135320,null]]);
  assert.equal(one.value.series.regular,510);
  assert.equal(one.value.series.volume,undefined);
  assert.deepEqual(await minutes(identity,'recent'),one);
  assert.equal(calls.length,1);
  const {url,options}=calls[0];
  assert.equal(url,'https://query1.finance.yahoo.com/v8/finance/chart/BRK-B?interval=1m&range=5d&includePrePost=true');
  assert.equal(options.redirect,'error');
  assert.deepEqual(Object.keys(options.headers).sort(),['Accept','User-Agent']);
  await minutes(identity,'yahoo');
  await minutes({...identity,revision:'batch-B'},'recent');
  await minutes({...identity,securityId:'another'},'recent');
  assert.equal(calls.length,4);
});
test('a malformed, misidentified or oversized feed fails closed without forwarding its body',async t=>{
  const bad=[];
  for(const [key,val] of Object.entries({symbol:'WRONG',currency:'USD2',exchangeTimezoneName:'UTC',instrumentType:'ETF',dataGranularity:'1d'})){
    const v=raw();v.meta[key]=val;bad.push(()=>respond(v));
  }
  const v=raw();v.timestamp.pop();bad.push(()=>respond(v));
  bad.push(()=>new Response('x'.repeat(600001)),()=>new Response('{}',{headers:{'content-length':600001}}),
    ()=>new Response('upstream body',{status:429}),()=>new Response('{'),()=>{throw Error('transient')});
  let i=0;
  t.mock.method(globalThis,'fetch',async()=>bad[i++]());
  for(let j=0;j<bad.length;j++){
    const id={...identity,revision:'negative-'+j};
    assert.deepEqual(await minutes(id,'yahoo'),{code:502});
    assert.deepEqual(await minutes(id,'yahoo'),{code:502});
  }
  assert.equal(i,bad.length);
});

test('late responses keep the newer minute quote for its original lifetime and issuer only',t=>
  checkCacheRace(t,{
    read:securityId=>minutes({...identity,revision:'minute-race',securityId},'yahoo'),
    success:()=>respond(raw()),failure:()=>{throw Error('timeout')},
    older:()=>{
      const sample=raw();
      Object.assign(sample.meta,{regularMarketTime:1798135140,regularMarketPrice:502});
      return respond(sample);
    },
    empty:{code:502},ttlMs:45000,errorMs:15000
  }));

test('a late success can replace a newer failure without displacing unrelated entries',async()=>{
  const cached=valueCache(2),first=Promise.withResolvers();
  const read=(key,value)=>cached(key,45000,15000,()=>value);
  const pending=read('A',first.promise);
  assert.equal(await read('B',1),1);
  assert.equal(await read('A',null),null);
  first.resolve(2);
  assert.equal(await pending,2);
  assert.equal(await read('B',0),1);
  assert.equal(await read('A',0),2);
  assert.equal(await read('C',3),3);
  assert.equal(await read('B',4),4);
});
