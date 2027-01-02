'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const vm=require('node:vm');
const source=['chart','sessions'].map(name=>readFileSync(join(__dirname,'web',name+'.js'),'utf8')).join('\n');
const requests=readFileSync(join(__dirname,'web','market-sync.js'),'utf8');
const model=vm.runInNewContext(source+'\nwindow.marketSessions',{window:{}});
const seconds=s=>Date.parse(s+'Z')/1000;
const hours=(day,open='14:30',close='21:00')=>[day,seconds(day+'T'+open),seconds(day+'T'+close)];
const dates=model.calendar([hours('2026-12-23'),hours('2026-12-24','14:30','18:00'),hours('2026-12-28')]);
const [,s,next]=dates;
const t={id:'s:QA',symbol:'QA',securityId:'issue2',first:'2026-06-01',last:s.day,close:15,
         pair:[s.day,15,12,11.8,''],quoteDay:s.day,category:'equity_candidate'};
function reply(rows,extra={},feed='yahoo',received=s.end+1800){
  return {id:t.id,securityId:t.securityId,version:7,received,feed,series:{symbol:'QA',rows,...extra}};
}
const decode=(r,stock=t,day=s,daily,ledger)=>model.decode(r,stock,day,7,daily,ledger);
const ndx={id:'i:NDX',symbol:'NDX',category:'index',first:'2016-12-27',last:s.day,close:15000};
const indexReply=(rows,received=next.close+60,feed='recent',extra={},index=ndx)=>({
  id:index.id,securityId:null,version:7,feed,received,series:{symbol:model.indexSymbol(index.id),rows,...extra}
});

test('every catalog index has a matching minute alias without enabling stock-only data',async()=>{
  const {validMinuteQuery}=await import('./cloud/intraday.mjs');
  const {indexSymbol}=await import('./cloud/quote-feed.mjs');
  const names=vm.runInNewContext(readFileSync('web/names.js','utf8')+'\nwindow.securityNames',{window:{}});
  const ids=Object.keys(names).filter(id=>id.startsWith('i:'));
  assert.equal(ids.length,39);
  for(const id of ids){
    const item={...ndx,id,symbol:id.slice(2)};
    assert.equal(model.usable(item),false);
    assert.equal(model.minuteIndex(item),true);
    assert.equal(model.indexSymbol(id),indexSymbol(id));
    assert.ok(validMinuteQuery(id,'recent')&&validMinuteQuery(id,'yahoo')&&!validMinuteQuery(id,'nasdaq'));
  }
  for(const bad of [{id:'i:BAD',symbol:'BAD'},{symbol:'SPX'},{category:'other'},{identityIssue:'other'},{securityId:'stock'}])
    assert.equal(model.minuteIndex({...ndx,...bad}),false);
});

test('index minutes respect the half-day bell and two dated closes without volume or share actions',()=>{
  const [,early,full]=model.indexCalendar(dates,ndx);
  const rows=[[early.open-1,100],[early.open,12500],[early.close-60,14900],[early.close,15000],
    [early.close+60,17000],[full.open,15500]];
  const quotes=indexReply(rows,full.open+1,'recent',{previous:9,regular:99999,regularTime:full.open});
  const bars=[[s.previous,0,0,0,12000,null],[s.day,0,0,0,15000,null]];
  const out=decode(quotes,ndx,early,bars,{blocked:[[s.day]],events:[]});
  assert.equal(out.points.pre.length+out.points.post.length,0);
  assert.deepEqual(Array.from(out.points.regular,p=>p.m),[570,779,780]);
  assert.equal(out.count,3);
  assert.equal(out.base.previous,12000);
  assert.equal(out.summaries.regular.pct,25);
  assert.equal(out.points.regular.at(-1).official,true);
  assert.equal(model.regularPrice(ndx,early,out),null);
  const newer=decode(quotes,ndx,full,bars);
  assert.equal(newer.base.previous,15000);
  assert.equal(newer.base.close,null);
  assert.equal(newer.points.regular.length,1);
  assert.equal(decode(quotes,ndx,early,[]).base.previous,null);
  assert.equal(decode(indexReply([]),ndx,early,bars).points.regular.length,0);
  const held=decode(indexReply([[early.open,12345]]),ndx,early,bars);
  assert.equal(held.points.regular.at(-1).value,15000);
  const fixing=decode(indexReply([[early.close,14999.82]]),ndx,early,bars);
  assert.equal(fixing.points.regular.length,1);
  assert.equal(fixing.points.regular[0].value,15000);
  assert.equal(fixing.points.regular[0].bellPrint,14999.82);
  assert.ok(fixing.points.regular[0].official);
  for(const bad of [{id:'i:SPX'},{version:6},{securityId:'stock'},{feed:'nasdaq'},{series:{symbol:'QQQ',rows}}])
    assert.throws(()=>decode({...quotes,...bad},ndx,early,bars));
});

test('VIX uses Eastern timestamps through its last quarter-hour and correlation levels may cross zero',()=>{
  const vix={...ndx,id:'i:VIX',symbol:'VIX',last:s.day,close:16};
  const [,early,full]=model.indexCalendar(dates,vix);
  assert.equal(early.close,s.close+900);
  assert.equal(full.open,next.midnight+195*60);
  assert.equal(full.close,next.close+900);
  const rows=[[full.open-60,12],[full.open,15],[next.close,17],[full.close-60,18],[full.close+1,19]];
  const out=decode(indexReply(rows,full.close+1,'recent',{},vix),vix,full);
  assert.deepEqual(Array.from(out.points.regular,p=>p.m),[195,960,974]);
  assert.equal(out.summaries.regular.pct,12.5);
  const cor={...ndx,id:'i:COR9M',symbol:'COR9M',close:-10};
  const r=decode(indexReply([[next.open,-8],[next.open+60,0]],next.open+80,'yahoo',{},cor),cor,next);
  assert.equal(r.summaries.regular.pct,100);
  assert.equal(r.points.regular.length,2);
  const [summer]=model.indexCalendar(model.calendar([hours('2027-03-15','13:30','20:00')]),vix);
  assert.equal(summer.open,seconds('2027-03-15T07:15'));
  assert.equal(summer.close,seconds('2027-03-15T20:15'));
});

test('an isolated close only corroborates a dated next-session quote and never supplies archived minutes',()=>{
  const last='2026-12-16',isolatedClose={day:s.day,close:5.04,source:'tencent_close',securityId:t.securityId};
  const stock={...t,last,quoteDay:last,close:5.13,pair:[last,5.13,null,null,''],isolatedClose};
  const pre=n=>decode(reply([[next.start+30,5.1]],{regularTime:s.close,regular:n},'yahoo',next.open-200),stock,next);
  assert.equal(pre(5.14).base.conflict,true);
  assert.equal(pre(5.041).summaries.pre.ref,null);
  assert.equal(pre(5.04).summaries.pre.ref,5.04);
  const regular=(n,issue=stock)=>decode(reply([[next.open+5,5.11]],
    {regularTime:next.open+5,previous:n},'yahoo',next.open+6),issue,next);
  const ok=regular(Math.fround(5.04));
  assert.equal(ok.summaries.regular.ref,5.04);
  assert.equal(model.regularPrice(stock,next,ok),null);
  assert.equal(model.regularPrice({...stock,quoteDay:s.day,close:5.04},next,ok),null);
  assert.equal(regular(5.13).base.previous,null);
  assert.equal(regular(undefined).base.previous,null);
  assert.equal(regular(5.04,{...stock,pendingAdjustments:[[next.day,'split']]}).base.previous,null);
  assert.equal(regular(5.04,{...stock,isolatedClose:{...isolatedClose,securityId:'prior'}}).base.previous,null);
  const same=decode(reply([[s.open+2,5.05]],{regularTime:s.open+2,previous:5.13}),stock);
  assert.equal(same.base.previous,null);
  assert.equal(same.base.close,null);
  assert.equal(same.points.regular.length,1);
  assert.equal(decode(reply([[next.open+5,5.11]],{},'recent',next.close+60),stock,next).base.previous,null);
});

function minuteCache(provider,active=s,now=active.end+1900,ledgerFor){
  const context={window:{marketSessions:model,addEventListener(){}},Date:{now:()=>now*1000},
    document:{hidden:false,addEventListener(){}},$:()=>({addEventListener(){}}),
    AbortController,setTimeout,clearTimeout,ResizeObserver:class{observe(){}}};
  const src=requests+'\n'+readFileSync(join(__dirname,'web','intraday.js'),'utf8');
  const api=vm.runInNewContext(src.replace('return {reset,loading,install,',
    'return {ensure,entry,setup:d=>{latest=d;version=7},reset,loading,install,')+
    '\nwindow.createMinuteView',context);
  const calls=[];
  const view=api({ledgerFor,load:async url=>{
    const feed=url.split('&feed=')[1];
    calls.push(feed);
    const value=provider(feed,now);
    return Array.isArray(value)?reply(value,{},feed,now):value;
  }});
  view.setup(active);
  return {calls,advance:seconds=>{now+=seconds},async read(mode,d=active,force=false){
    await view.ensure(t,d,force,mode);return view.entry(t,d,mode);
  }};
}

// Monday after a Thursday early close. On Monday morning both chart feeds
// can still report Wednesday's price in their undated previousClose field.
function stalePre(now){
  return reply([[next.wall*1000+14400000,'4:00 AM ET',10],
    [(next.wall+14700)*1000,'4:05 AM ET',14]],{previous:'$12.00'},'nasdaq',now);
}
function datedPre(now,extra={},rows=[[next.start+60,14.9],[next.start+310,15.3]]){
  return reply(rows,{previous:12,regularTime:s.close+1,regular:15,...extra},'yahoo',now);
}

test('a verified early close selects one complete pre-market feed and reuses both responses',async()=>{
  const {calls,read}=minuteCache((feed,now)=>feed==='nasdaq'?stalePre(now):datedPre(now),next,next.start+320);
  for(const mode of ['all','pre']){
    const {data}=await read(mode);
    assert.equal(data.feed,'yahoo');
    assert.equal(data.verifiedAlternate,true);
    assert.equal(data.base.previous,15);
    assert.equal(data.base.conflict,false);
    assert.deepEqual(Array.from(data.points.pre,p=>p.value),[14.9,15.3]);
    assert.ok(Math.abs(data.summaries.pre.pct-2)<1e-9);
    assert.equal(data.summaries.post.pct,null);
    assert.equal(model.regularPrice(t,next,data),null);
  }
  assert.deepEqual(calls,['nasdaq','yahoo']);
});

test('a slower quote can confirm both prior closes while retaining every newer Nasdaq point',async()=>{
  const slow=now=>datedPre(now,{},[[next.start+240,11]]);
  const {read}=minuteCache((feed,now)=>feed==='nasdaq'?stalePre(now):slow(now),next,next.start+320);
  const {data}=await read('all');
  assert.equal(data.feed,'nasdaq');
  assert.equal(data.verifiedAlternate,true);
  assert.equal(data.base.previous,15);
  assert.equal(data.base.conflict,false);
  assert.deepEqual(Array.from(data.points.pre,p=>p.value),[10,14]);
  assert.equal(data.summaries.pre.last.ts,next.start+300);
  assert.ok(Math.abs(data.summaries.pre.pct+100/15)<1e-9);
  assert.equal(model.regularPrice(t,next,data),null);
});

test('a missing pre-market base after a holiday needs the dated prior bell and a complete alternative',async()=>{
  for(const [stamp,trade,ok] of [[s.close,310,true],[s.close-1,310,false],[s.close,240,false]]){
    const c=minuteCache((feed,now)=>{
      if(feed==='yahoo')return datedPre(now,{regularTime:stamp},[[next.start+trade,15.3]]);
      const chart=stalePre(now);delete chart.series.previous;
      return chart;
    },next,next.start+320);
    const {data}=await c.read('pre');
    assert.deepEqual(c.calls,['nasdaq','yahoo']);
    assert.equal(data.feed,ok?'yahoo':'nasdaq');
    assert.equal(data.summaries.pre.ref,ok?15:null);
    assert.equal(data.summaries.pre.last.value,ok?15.3:14);
    assert.equal(model.regularPrice(t,next,data),null);
  }
});

test('the pre-market cross-check rejects older prices from another issue, day, batch or adjusted pair',()=>{
  const now=next.start+320;
  const nas=stalePre(now),ya=datedPre(now),primary=decode(nas,t,next),other=decode(ya,t,next);
  const verify=(p,q)=>model.confirmPreMarket(p,q);
  for(const patch of [{s},{id:'s:OTHER'},{securityId:'issue3'},{version:8},{feed:'recent'}]){
    assert.equal(verify(primary,{...other,...patch}),null);
  }
  for(const stock of [{...t,pair:[s.day,15,11.8,12,'']},{...t,pair:[s.day,15,12,12,'有分歧']},
    {...t,pair:undefined},{...t,quoteNote:'待核'},{...t,pair:[s.day,16,12,12,'']}]){
    assert.equal(verify(decode(nas,stock,next),decode(ya,stock,next)),null);
  }
  assert.equal(verify(decode({...nas,received:next.open},t,next),other),null);
  assert.equal(verify(primary,decode({...ya,received:next.open},t,next)),null);
  assert.equal(verify(primary,decode(datedPre(now,{previous:13}),t,next)),null);
  assert.equal(verify(primary,decode(datedPre(now,{regularTime:s.close-1}),t,next)),null);
  assert.equal(verify(primary,decode(datedPre(now,{},[]),t,next)),null);
  assert.equal(primary.base.previous,null);
});

test('an undated, mismatched or failed alternative never clears a disputed pre-market base',async()=>{
  for(const fallback of [
    now=>datedPre(now,{regularTime:s.close-1}),now=>datedPre(now,{regularTime:s.close+1801}),
    now=>datedPre(now,{regularTime:undefined}),now=>datedPre(now,{regularTime:now+1}),
    now=>datedPre(now,{regular:12}),now=>datedPre(now,{regular:null}),
    now=>datedPre(now,{previous:11},[[next.start+240,11]]),now=>datedPre(now,{},[[now+5,12]]),
    now=>({...datedPre(now),securityId:'other'}),now=>({...datedPre(now),version:8}),
    ()=>{throw Error('unavailable')}
  ]){
    const {read,calls}=minuteCache((feed,now)=>feed==='nasdaq'?stalePre(now):fallback(now),next,next.start+320);
    const {data}=await read('all');
    assert.deepEqual(calls,['nasdaq','yahoo']);
    assert.equal(data.feed,'nasdaq');
    assert.equal(data.base.conflict,true);
    assert.equal(data.summaries.pre.last.value,14);
    assert.equal(data.summaries.pre.pct,null);
    assert.equal(data.base.previous,null);
  }
});

test('renewed disagreement withdraws the percentage without losing the latest price',async()=>{
  let prior=15;
  const {read,advance}=minuteCache((feed,now)=>feed==='nasdaq'?stalePre(now):
    datedPre(now,{regular:prior},[[next.start+240,11]]),next,next.start+320);
  assert.equal((await read('pre')).data.summaries.pre.ref,15);
  prior=20;advance(61);
  const nextCheck=await read('pre');
  assert.equal(nextCheck.failed,false);
  assert.equal(nextCheck.data.summaries.pre.pct,null);
  assert.equal(nextCheck.data.summaries.pre.last.value,14);
  prior=15;advance(61);
  assert.equal((await read('pre')).data.summaries.pre.ref,15);
});

test('a more recent dispute in one view withdraws the cached percentage in the other view',async()=>{
  let prior=15;
  const c=minuteCache((feed,now)=>feed==='nasdaq'?stalePre(now):
    datedPre(now,{regular:prior},[[next.start+240,11]]),next,next.start+320);
  assert.equal((await c.read('all')).data.summaries.pre.ref,15);
  c.advance(48);prior=18;
  assert.equal((await c.read('pre')).data.base.conflict,true);
  assert.equal((await c.read('all')).data.summaries.pre.pct,null);
  c.advance(48);prior=15;
  assert.equal((await c.read('all')).data.summaries.pre.ref,15);
  assert.equal((await c.read('pre')).data.base.conflict,false);
  assert.equal(c.calls.length,6);
});

test('a failed first refresh in another tab keeps the last visible quote with a warning',async()=>{
  let offline=false;
  const c=minuteCache((_feed,now)=>{
    if(offline)throw Error('offline');
    return morning(now,1);
  },next,next.open+65);
  const initial=await c.read('all');
  offline=true;c.advance(50);
  const held=await c.read('regular');
  assert.equal(held.data.summaries.regular.last.ts,initial.data.summaries.regular.last.ts);
  assert.equal(held.failed,true);
  assert.equal(held.retained,false);
  offline=false;c.advance(5);
  const updated=await c.read('regular',next,true);
  assert.equal(updated.failed,false);
  assert.equal(updated.retained,false);
});

test('a clear reference or a post-only view does not issue an unnecessary second request',async()=>{
  const ok=minuteCache((feed,now)=>{
    const chart=stalePre(now);chart.series.previous=15;return chart;
  },next,next.start+320);
  assert.equal((await ok.read('pre')).data.base.previous,15);
  assert.deepEqual(ok.calls,['nasdaq']);
  for(const previous of [11,null]){
    const post=minuteCache((feed,now)=>reply([[(s.wall+14*3600)*1000,'2:00 PM ET',16]],
      {previous},feed,now));
    assert.equal((await post.read('post')).data.summaries.post.ref,t.close);
    assert.deepEqual(post.calls,['nasdaq']);
  }
});

test('the fallback must cover each requested session and have a checked regular reference',async()=>{
  const select=async keepPre=>{
    const {read}=minuteCache((feed,now)=>{
      if(feed==='nasdaq'){
        const chart=stalePre(now);
        chart.series.rows.push([(next.wall+34200)*1000,'9:30 AM ET',15.5]);
        return chart;
      }
      const rows=[[next.open+35,16]];
      if(keepPre)rows.unshift([next.open-60,15.2]);
      return datedPre(now,{regularTime:next.open+35,previous:15,regular:16},rows);
    },next,next.open+60);
    return (await read('all')).data;
  };
  const incomplete=await select(false),checked=await select(true);
  assert.equal(incomplete.feed,'nasdaq');
  assert.equal(model.regularPrice(t,next,incomplete),null);
  assert.equal(checked.feed,'yahoo');
  assert.equal(model.regularPrice(t,next,checked).price,16);
  assert.equal(checked.summaries.regular.ref,15);
});

function morning(now,offset=0){
  const minute=570+offset;
  return reply([[(next.wall+569*60)*1000,'9:29 AM ET',14],
    [(next.wall+minute*60)*1000,'9:'+String(minute-540)+' AM ET',16+offset]],
    {previous:15},'nasdaq',now);
}
const morningAlt=(now,stamp,extra={},rows=[[next.open-60,14.1],[stamp,17.2]])=>
  datedPre(now,{regularTime:stamp,previous:15,regular:17.2,...extra},rows);

function splitMorning(now,previous){
  const chart=morning(now,1);
  chart.series.previous=previous;
  chart.series.rows[1][2]=1.5;
  return chart;
}
test('a published close cannot verify itself or establish the units of a new trade',()=>{
  const now=next.open+65;
  for(const chart of [splitMorning(now,null),splitMorning(now,'N/A'),splitMorning(now,1.5),
    morningAlt(now,now-1,{previous:undefined}),morningAlt(now,now-1,{previous:1.5,regularTime:undefined}),
    morningAlt(now,now-1,{previous:1.5,regularTime:s.close,regular:15}),
    reply([[now-1,1.5]],{},'recent',now)]){
    const data=decode(chart,t,next,[[s.day,15,15,15,15,100]]);
    assert.equal(data.base.confirmedPrevious,false);
    assert.equal(data.base.previous,null);
    assert.ok(data.summaries.regular.last);
    assert.equal(data.summaries.regular.pct,null);
    assert.equal(data.summaries.pre.pct,null);
    assert.equal(model.regularPrice(t,next,data),null);
  }
  const checked=decode(morning(now,1),t,next);
  assert.equal(model.regularPrice(t,next,checked).price,17);
  assert.equal(model.regularPrice(t,next,{...checked,base:{...checked.base,confirmedPrevious:false}}),null);
});

test('a missing chart reference invokes one independent check and never splices a slower series',async()=>{
  const start=next.open+65;
  for(const alternate of [now=>morningAlt(now,now-10),now=>morningAlt(now,now-1,{previous:null}),
    now=>morningAlt(now,now-1,{previous:1.5}),()=>{throw Error('unavailable')}]){
    const c=minuteCache((feed,now)=>feed==='nasdaq'?splitMorning(now,null):alternate(now),next,start);
    for(let i=0;i<45;i++){
      const {data}=await c.read('all');
      assert.equal(data.summaries.regular.last.value,1.5);
      assert.equal(data.summaries.regular.pct,null);
      assert.equal(model.regularPrice(t,next,data),null);
      c.advance(1);
    }
    assert.deepEqual(c.calls,['nasdaq','yahoo']);
  }
  const ok=minuteCache((feed,now)=>feed==='nasdaq'?splitMorning(now,null):morningAlt(now,now-1),next,start);
  for(const mode of ['all','regular']){
    const {data}=await ok.read(mode);
    assert.equal(data.feed,'yahoo');
    assert.equal(data.verifiedAlternate,true);
    assert.equal(data.summaries.regular.ref,15);
    assert.equal(model.regularPrice(t,next,data).price,17.2);
  }
  assert.deepEqual(ok.calls,['nasdaq','yahoo']);
});

test('new missing evidence withdraws cached comparisons until a verified reference returns',async()=>{
  let previous=15;
  const c=minuteCache((feed,now)=>{
    if(feed==='yahoo')throw Error('no backup');
    const chart=morning(now,1);chart.series.previous=previous;
    return chart;
  },next,next.open+65);
  assert.equal((await c.read('all')).data.summaries.regular.ref,15);
  previous=null;c.advance(48);
  assert.equal((await c.read('regular')).data.summaries.regular.ref,null);
  assert.equal((await c.read('all')).data.summaries.regular.ref,null);
  previous=15;c.advance(48);
  assert.equal((await c.read('all')).data.summaries.regular.ref,15);
  assert.equal((await c.read('regular')).data.summaries.regular.ref,15);
});

test('disputed or missing evidence for the same timestamp is not rescued by a cached tab',async()=>{
  for(const unverified of [null,1.5]){
    let previous=15;
    const c=minuteCache((feed,now)=>{
      if(feed==='yahoo')throw Error('no backup');
      return splitMorning(now,previous);
    },next,next.open+65);
    assert.equal((await c.read('all')).data.summaries.regular.ref,15);
    previous=unverified;
    assert.equal((await c.read('regular',next,true)).data.summaries.regular.ref,null);
    assert.equal((await c.read('all')).data.summaries.regular.ref,null);
    previous=15;c.advance(1);
    assert.equal((await c.read('regular',next,true)).data.summaries.regular.ref,15);
  }
});

test('live lag is measured at receipt, with an exact two-minute boundary and a single intact fallback',async()=>{
  for(const age of [119,120,121]){
    const c=minuteCache((feed,now)=>feed==='nasdaq'?morning(now):morningAlt(now,now-3),next,next.open+age);
    const {data}=await c.read('all');
    assert.deepEqual(c.calls,age<120?['nasdaq']:['nasdaq','yahoo']);
    assert.equal(data.feed,age<120?'nasdaq':'yahoo');
    assert.equal(!!data.fresherAlternate,age>=120);
    assert.equal(data.summaries.pre.last.value,age<120?14:14.1);
    assert.equal(data.summaries.regular.ref,15);
    assert.equal(model.regularPrice(t,next,data).price,age<120?16:17.2);
  }
  const paused=minuteCache((feed,now)=>morning(now),next,next.open+301);
  await paused.read('pre');
  assert.deepEqual(paused.calls,['nasdaq']);
  const skew=minuteCache(()=>morning(next.open+30),next,next.open+180);
  await skew.read('all');
  assert.deepEqual(skew.calls,['nasdaq']);
});

test('a later print without a comparable reference or all requested phases cannot displace a full chart',async()=>{
  for(const candidate of [
    now=>morningAlt(now,now-1,{previous:12}),now=>morningAlt(now,now-1,{regularTime:undefined}),
    now=>morningAlt(now,now-1,{},[[now-1,17]]),
    now=>morningAlt(now,now-1,{},[[next.open-120,13],[now-1,17]]),
    now=>morningAlt(now,next.open),now=>morningAlt(now,now+1),
    now=>({...morningAlt(now,now-1),securityId:'former'}),()=>{throw Error('not available')}
  ]){
    const c=minuteCache((feed,now)=>feed==='nasdaq'?morning(now):candidate(now),next,next.open+180);
    const {data,failed}=await c.read('all');
    assert.deepEqual(c.calls,['nasdaq','yahoo']);
    assert.equal(data.feed,'nasdaq');
    assert.equal(data.summaries.regular.last.value,16);
    assert.equal(failed,false);
  }
});

test('an alternative selected for one quote cannot shorten an existing full-day chart',async()=>{
  const c=minuteCache((feed,now)=>feed==='nasdaq'?morning(now):
    morningAlt(now,now-1,{},[[next.open-120,13],[now-1,17]]),next,next.open+180);
  const main=await c.read('all');
  assert.equal(main.data.feed,'nasdaq');
  const live=await c.read('regular');
  assert.equal(live.data.feed,'yahoo');
  assert.equal(live.data.summaries.regular.last.value,17);
  assert.equal((await c.read('pre')).data.summaries.pre.last.ts,next.open-60);
  assert.equal((await c.read('all')).data,main.data);
  assert.deepEqual(c.calls,['nasdaq','yahoo']);
});

test('a timestamp regression checks the alternative before two minutes and preserves the fresher trade',async()=>{
  let round=0;
  const c=minuteCache((feed,now)=>{
    if(!round)return morning(now,1);
    if(round===3)throw Error('offline');
    return feed==='nasdaq'?morning(now):morningAlt(now,next.open+(round===1?72:42));
  },next,next.open+70);
  assert.equal((await c.read('regular')).data.feed,'nasdaq');
  round++;c.advance(5);
  const newer=await c.read('regular',next,true);
  assert.equal(newer.data.feed,'yahoo');
  assert.equal(newer.data.summaries.regular.last.ts,next.open+72);
  round++;c.advance(5);
  const late=await c.read('regular',next,true);
  assert.equal(late.failed,false);
  assert.equal(late.retained,true);
  assert.equal(late.data.summaries.regular.last.ts,next.open+72);
  assert.equal(late.until,next.open+140);
  round++;c.advance(5);
  const unavailable=await c.read('regular',next,true);
  assert.equal(unavailable.failed,true);
  assert.equal(unavailable.retained,false);
  assert.equal(unavailable.data.summaries.regular.last.ts,next.open+72);
});

test('filling a missing pre-market phase cannot rewind the latest regular trade in a full-day refresh',async()=>{
  for(const alternate of [true,false]){
    let round=0;
    const c=minuteCache((feed,now)=>{
      if(feed==='yahoo'){
        if(!alternate)throw Error('no fallback');
        return morningAlt(now,next.open+180);
      }
      const chart=morning(now,[10,2,12][round]);
      if(!round)chart.series.rows.shift();
      return chart;
    },next,next.open+602);
    const first=await c.read('all');
    assert.equal(first.data.summaries.regular.last.value,26);
    assert.equal(first.data.points.pre.length,0);
    c.advance(61);round++;
    const nextCheck=await c.read('all');
    assert.equal(nextCheck.data,first.data);
    assert.equal(nextCheck.retained,true);
    assert.equal((await c.read('regular')).data.summaries.regular.last.ts,next.open+600);
    c.advance(61);round++;
    const current=await c.read('all');
    assert.equal(current.retained,false);
    assert.equal(current.data.summaries.regular.last.value,28);
    assert.equal(current.data.points.pre.length,1);
  }
});

test('a newer point in one phase cannot mask an older point in another installed phase',async()=>{
  let initial=true;
  const c=minuteCache((_feed,now)=>{
    const chart=morning(now,initial?1:2);
    if(!initial)chart.series.rows[0]=[(next.wall+568*60)*1000,'9:28 AM ET',11];
    return chart;
  },next,next.open+65);
  const prior=await c.read('all');
  initial=false;c.advance(61);
  const result=await c.read('all');
  assert.equal(result.data,prior.data);
  assert.equal(result.retained,true);
});

test('only an active period can request a newer quote, including pre-market and early-close post-market',async()=>{
  const pre=minuteCache((feed,now)=>{
    if(feed==='yahoo')return datedPre(now,{},[[now-2,15.7]]);
    const nas=stalePre(now);nas.series.previous=15;return nas;
  },next,next.start+425);
  const first=(await pre.read('pre')).data;
  assert.equal(first.fresherAlternate,true);
  assert.equal(first.summaries.pre.last.value,15.7);
  assert.equal(first.summaries.pre.ref,15);
  for(const difference of [0,2]){
    const post=minuteCache((feed,now)=>feed==='nasdaq'?
      reply([[(s.wall+781*60)*1000,'1:01 PM ET',18]],{previous:12},feed,now):
      reply([[s.close+175,16]],{regularTime:s.close,regular:15+difference,previous:12},feed,now),s,s.close+181);
    const quote=(await post.read('post')).data;
    assert.deepEqual(post.calls,['nasdaq','yahoo']);
    assert.equal(quote.feed,difference?'nasdaq':'yahoo');
    assert.equal(quote.summaries.post.ref,15);
    assert.equal(quote.summaries.post.last.value,difference?18:16);
  }
});

test('after hours the selected pre-market phase gets its own complete source without stitching',async()=>{
  const post=[[(s.wall+14*3600)*1000,'2:00 PM ET',16]];
  const {read,calls}=minuteCache(feed=>feed==='nasdaq'?post:[[s.start+60,12]]);
  assert.equal((await read('post')).data.feed,'nasdaq');
  const pre=await read('pre');
  assert.equal(pre.data.feed,'yahoo');
  assert.equal(pre.data.points.post.length,0);
  assert.equal(pre.data.points.pre[0].value,12);
  assert.equal((await read('post')).data.feed,'nasdaq');
  assert.deepEqual(calls,['nasdaq','yahoo']);
});

test('a late or missing segment expires, recent is retried and late replies cannot regress it',async()=>{
  let available=false;
  const {read,calls,advance}=minuteCache(feed=>{
    if(feed==='nasdaq')return [];
    if(feed==='recent'&&available)return [[s.start,12],[s.open,13],[s.close+60,14]];
    return [[s.close+120,15]];
  });
  const first=await read('pre');
  assert.equal(first.data.points.pre.length,0);
  assert.ok(Number.isFinite(first.until));
  assert.deepEqual(calls,['nasdaq','yahoo','recent']);
  available=true;
  advance(301);
  const next=await read('pre');
  assert.equal(next.data.feed,'recent');
  assert.equal(next.data.points.pre.length,1);
  available=false;
  assert.equal((await read('pre',s,true)).data.points.pre.length,1);
  assert.equal((await read('pre',dates[0])).data.count,0);
});

test('half days, closed holidays, clock rollover and stale calendars',()=>{
  assert.equal(model.latest(dates,next.start-1),s);
  assert.equal(model.latest(dates,next.start),next);
  assert.equal(model.latest(dates,next.end+8*86400),null);
  assert.equal(s.start,seconds('2026-12-24T09:00'));
  assert.equal(s.end,seconds('2026-12-24T22:00'));
  assert.equal(next.end,seconds('2026-12-29T01:00'));
  for(const [stamp,name] of [[s.start-1,null],[s.start,'pre'],[s.open-1,'pre'],[s.open,'regular'],
    [s.close-1,'regular'],[s.close,'post'],[s.end-1,'post'],[s.end,null]])assert.equal(model.activity(s,stamp),name);
  assert.throws(()=>model.calendar([hours(s.day),hours(s.day)]));
  assert.throws(()=>model.calendar([hours(s.day,'09:30','16:00')]));
});
test('valuation uses verified regular points, never pre/post, historical or conflicted prices',()=>{
  const rows=[[next.start,5],[next.open+30,17],[next.close+60,28]];
  const price=(points,extra={},item=t)=>model.regularPrice(item,next,decode(
    reply(points,{regularTime:next.open+30,previous:15,...extra},'yahoo',next.end+1800),item,next));
  assert.equal(price([rows[0]]),null);
  assert.equal(price([rows[2]]),null);
  assert.equal(price(rows,{previous:90}),null);
  assert.equal(price(rows,{}, {...t,quoteDay:next.day}),null);
  assert.equal(price(rows,{}, {...t,quoteDay:'2026-12-23'}),null);
  const regular=price(rows);
  assert.equal(regular.price,17);
  assert.equal(regular.day,next.day);
  assert.match(regular.stamp,/09:30/);
  assert.equal(price(rows,{regularTime:next.close,regular:20}).price,20);
});
test('US spring and fall clock changes use exchange hours, independent of browser timezone',()=>{
  const days=model.calendar([hours('2026-03-06'),hours('2026-03-09','13:30','20:00'),
    hours('2026-10-30','13:30','20:00'),hours('2026-11-02')]);
  assert.equal(days[1].start-days[0].start,71*3600);
  assert.equal(days[3].start-days[2].start,73*3600);
  for(const d of days){
    assert.equal(d.open-d.start,330*60);
    assert.equal(d.end-d.close,240*60);
  }
});
test('Nasdaq ET wall stamps must agree with their label and exclude overnight and auction records',()=>{
  const wall=clock=>Date.parse(s.day+'T'+clock+'Z');
  const r=reply([[wall('03:59'),'3:59 AM ET',8],[wall('04:00'),'4:00 AM ET',10],
    [wall('09:29'),'9:29 AM ET',12.6],[wall('09:30'),'9:30 AM ET',13],
    [wall('09:31'),'9:31:99 AM ET',600],[wall('09:32'),'2:32 PM ET',500],
    [wall('12:30'),'12:30 PM ET',14],[wall('13:00'),'1:00 PM ET',999],
    [wall('13:01'),'1:01 PM ET',15.3],[wall('16:59'),'4:59 PM ET',15.75],
    [wall('17:00'),'5:00 PM ET',17],[wall('20:30'),'8:30 PM ET',30],
    [wall('04:00')-86400000,'4:00 AM ET',52]],{previous:'$12.00'},'nasdaq');
  const out=decode(r);
  assert.equal(out.count,6);
  assert.equal(out.points.pre[0].ts,s.start);
  assert.equal(out.summaries.regular.last.official,true);
  assert.equal(out.summaries.regular.last.value,15);
  assert.equal(out.points.post[0].m,781);
  assert.equal(model.clock(out.summaries.post.last.m),'16:59');
  assert.ok(Math.abs(out.summaries.pre.pct-5)<1e-7);
  assert.equal(out.summaries.post.pct,5);
  assert.equal(out.summaries.regular.pct,25);
});
test('a transient Nasdaq print at the exact prior close stays available without joining it to the line',()=>{
  const rows=[13,12,12,13,12.01,13,12].map((v,i)=>[(s.wall+5*3600+60*i)*1000,'5:0'+i+' AM ET',v]);
  const data=decode(reply(rows,{previous:'12.00'},'nasdaq'));
  assert.equal(data.count,7);
  assert.deepEqual(Array.from(data.points.pre,p=>!!p.isolated),[false,true,true,false,false,false,false]);
  assert.equal(data.summaries.pre.last.value,12);
});
test('a late action removes prior-close annotations as well as the return, without deleting prints',()=>{
  const times=[5,14],rows=times.flatMap(h=>[13,12,12,13].map((v,i)=>
    [(s.wall+h*3600+60*i)*1000,(h===5?'5:0'+i+' AM':'2:0'+i+' PM')+' ET',v]));
  const message=reply(rows,{previous:'12.00'},'nasdaq');
  const book={id:t.id,securityId:t.securityId,version:7,through:s.day,events:[],blocked:[[s.day,'拆股比例无效']]};
  const prior=decode(message),current=model.checkCached(prior,book),known=decode(message,t,s,null,book);
  for(const name of ['pre','post']){
    assert.equal(prior.points[name].filter(p=>p.isolated).length,2);
    assert.deepEqual(current.points[name],known.points[name]);
    assert.deepEqual(current.summaries[name],known.summaries[name]);
    assert.equal(current.points[name].length,4);
  }
  assert.deepEqual(current.base,known.base);
  assert.equal(model.checkCached(current,book),current);
  assert.equal(model.checkCached(prior,{...book,version:6}),prior);
});
test('newly listed or reused ticker has no pre-listing comparator, even when supplied by the provider',()=>{
  const data=reply([[s.open-60,9],[s.open,10],[s.close+60,16]],{regularTime:s.close,regular:15,previous:100});
  for(const date of ['issueStart','first']){
    const out=decode(data,{...t,[date]:s.day},s,[[s.previous,100,100,100,100,5]]);
    assert.equal(out.summaries.pre.pct,null);
    assert.equal(out.summaries.regular.pct,null);
    assert.equal(out.summaries.post.ref,15);
    assert.throws(()=>decode(data,{...t,[date]:next.day}));
  }
  for(const key of ['id','version','securityId','feed'])assert.throws(()=>decode({...data,[key]:'wrong'}));
  assert.throws(()=>decode(data,{...t,identityIssue:'conflict'}));
  assert.throws(()=>decode(reply([],{symbol:'OTHER'})));
  assert.equal(model.usable({...t,id:'i:QA'}),false);
});
test('only the previous exchange close can be used in pre-market and future points cannot leak',()=>{
  const pre=stamp=>reply([[s.start,14],[s.open,22]],{regularTime:stamp,regular:12,previous:8},'yahoo',s.start+60);
  const stock={...t,quoteDay:'',pair:null,last:'2026-12-21',close:4};
  const out=decode(pre(s.priorBell),stock);
  assert.equal(out.count,1);assert.equal(out.base.previous,12);assert.equal(out.base.close,null);
  for(const ts of [s.priorBell-86400,s.start,s.open,undefined])assert.equal(decode(pre(ts),stock).base.previous,null);
  assert.throws(()=>decode({...pre(s.priorBell),received:s.start-1},stock));
});
test('archive uses raw prices of requested day only, ignores newer regularMarketPrice',()=>{
  const history=reply([[s.open-60,11],[s.open,13],[s.close+60,13]],{previous:123,regular:122,regularTime:next.close},'recent',next.end);
  const current={...t,quoteDay:next.day,close:122};
  const rows=[[s.previous,10,10,10,10,1],[s.day,12,12,12,12,2]];
  const ledger={through:next.day,events:[],blocked:[]};
  const out=decode(history,current,s,rows,ledger);
  assert.equal(out.base.previous,10);assert.equal(out.base.close,12);
  assert.equal(out.base.confirmedPrevious,false);
  for(const unsafe of [undefined,null,{...ledger,through:s.previous},{...ledger,usableFrom:s.day},
    {...ledger,blocked:[[s.day,'review']]},{...ledger,blocked:[[s.previous,'review']]},
    {...ledger,events:[[1,.1,10,'split',s.day,.1]]},{...ledger,events:[[1,1,1,'split',s.day,.1]]},
    {...ledger,events:[[1,.1,10,'segment',s.day,.1]]},{...ledger,earningsSplits:[[s.day,.1]]}]){
    const uncertain=decode(history,current,s,rows,unsafe);
    assert.equal(uncertain.base.previous,null);
    assert.equal(uncertain.summaries.regular.pct,null);
    assert.equal(uncertain.summaries.post.ref,12);
  }
  const earlier={...ledger,events:[[1,.1,10,'split',s.previous,.1],[2,.99,1,'cash',s.day,.1]]};
  assert.equal(decode(history,current,s,rows,earlier).base.previous,10);
  assert.equal(decode(history,current).base.previous,null);
  assert.equal(decode(history,current).base.close,null);
  assert.equal(decode(history,current,s,[[s.day,12,12,12,12,0]]).base.close,null);
  // A five-day chart is also used for a late refresh of the latest day.
  // It cannot verify that the published preceding bar uses today's units.
  const late=reply([[s.open,1.5]],{},'recent',s.end+1900);
  const split=decode(late,{...t,close:1.5,pair:[s.day,1.5,15,1.5,'']},s,
    [[s.previous,15,15,15,15,1],[s.day,1.5,1.5,1.5,1.5,2]]);
  assert.equal(split.summaries.regular.last.value,1.5);
  assert.equal(split.summaries.regular.pct,null);
});
test('a matching action vetoes an unchanged feed reference on the ex-date only',()=>{
  const rows=[[s.previous,.16,.16,.16,.16,10],[s.day,3.36,3.36,3.36,3.36,20]];
  const issue={...t,close:3.36,pair:[s.day,3.36,.16,null,'跨期比较待核实'],quoteNote:'跨期比较待核实'};
  const ledger={id:t.id,securityId:t.securityId,version:7,through:s.day,events:[],blocked:[]};
  const event={...ledger,events:[[1,20,.05,'split',s.day,20]]};
  const blocked={...ledger,blocked:[[s.day,'拆股比例无效']]};
  const current=reply([[s.open-60,3.2],[s.open,3.29],[s.close+60,3.38]],
    {regularTime:s.close,regular:3.36,previous:.16});
  const tomorrow=reply([[next.open,3.4]],{regularTime:next.open,previous:3.36},'yahoo',next.open+1);
  for(const book of [event,blocked,{...ledger,earningsSplits:[[s.day,20]]},
    {...ledger,events:[[1,20,.05,'segment',s.day,20]]},{...ledger,blocked:undefined,issues:blocked.blocked}]){
    const out=decode(current,issue,s,rows,book);
    assert.equal(out.base.previous,null);
    assert.equal(out.base.confirmedPrevious,false);
    assert.equal(out.summaries.pre.pct,null);
    assert.equal(out.summaries.regular.pct,null);
    assert.equal(out.summaries.regular.last.value,3.36);
    assert.equal(out.summaries.post.ref,3.36);
    assert.ok(out.summaries.post.pct>0);
    assert.equal(decode(tomorrow,issue,next,rows,book).base.previous,3.36);
  }
  const normal=reply([[s.open,15]],{regularTime:s.open,previous:12},'yahoo',s.open+1);
  const daily=[[s.previous,12,12,12,12,20],[s.day,15,15,15,15,20]];
  for(const book of [ledger,{...ledger,through:s.previous},{...ledger,issues:blocked.blocked},
    {...blocked,securityId:'old'},{...blocked,id:'s:OTHER'},{...blocked,version:6},
    {...ledger,blocked:[[next.day,'仅次日待核']]},{...ledger,events:[[1,.99,1,'cash',s.day,.12]]}])
    assert.equal(decode(normal,t,s,daily,book).base.previous,12);
  const prior=reply([[s.open,15]],{},'recent',next.end);
  assert.equal(decode(prior,t,s,daily,{...ledger,securityId:'old'}).base.previous,null);
});
test('the watchlist checks a loaded ledger even when another symbol is selected',async()=>{
  const event={id:t.id,securityId:t.securityId,version:7,through:s.day,events:[[1,2,.5,'split',s.day,2]],blocked:[]};
  for(const ledger of [event,{...event,securityId:'other'}]){
    const c=minuteCache((feed,now)=>{
      if(feed!=='yahoo')throw Error('offline');
      return reply([[s.open-60,14],[s.open,15],[s.close+60,16]],{regularTime:s.close,regular:15,previous:12},feed,now);
    },s,s.close+120,()=>ledger);
    const {data}=await c.read('pre');
    assert.equal(data.summaries.pre.ref,ledger===event?null:12);
    assert.equal(data.summaries.post.ref,15);
  }
});
test('a legacy action cutoff cannot turn a raw closing preview into a historical comparison',()=>{
  const [,base,day,later]=model.calendar([28,29,30,31].map(n=>hours('2026-12-'+n)));
  const previewRow=[day.day,3.29,3.29,3.17,3.17,1000,'tencent',false];
  const stock={...t,previewRow,last:day.day,quoteDay:day.day,close:3.17,pair:[day.day,3.17,null,null,'pending']};
  const rows=[[base.previous,.15,.15,.15,.15,20],[base.day,.16,.16,.16,.16,30],previewRow];
  const history=reply([[base.open,.16],[day.open-60,3.2],[day.open,3.29],[day.close+60,3.18]],
    {regularTime:later.close,previous:3.17},'recent',later.end);
  for(const through of [base.day,day.day]){
    const ledger={through,events:[],blocked:[]};
    const out=decode(history,stock,day,rows,ledger);
    assert.equal(out.base.previous,null);
    assert.equal(out.summaries.pre.pct,null);
    assert.equal(out.summaries.regular.pct,null);
    assert.equal(out.summaries.regular.last.value,3.17);
    assert.equal(out.summaries.post.ref,3.17);
    assert.equal(decode(history,stock,base,rows,ledger).base.previous,.15);
  }
});
test('every day of a preview chain blocks prior-close inference, not post-market or confirmed history',()=>{
  const [,base,middle,last,future]=model.calendar(
    ['2026-12-28','2026-12-29','2026-12-30','2026-12-31','2027-01-04'].map(d=>hours(d)));
  const previewRows=[[middle.day,3.4,3.5,3.3,3.36,99,'tencent_close',false],
    [last.day,3.3,3.7,3.2,3.696,132,'tencent_close',false]];
  const stock={...t,previewRow:previewRows[1],previewRows,last:last.day,quoteDay:last.day,close:3.696,
    pair:[last.day,3.696,null,null,'pending']};
  const bars=[[base.previous,.15,.15,.15,.15,20],[base.day,.16,.16,.16,.16,30],...previewRows];
  const ledger={through:last.day,events:[],blocked:[]};
  const recent=reply([[base.open,.16],[middle.open-60,3.2],[middle.open,3.4],[middle.close+60,3.52],
    [last.open,3.3],[last.close+60,3.72]],{regularTime:last.close,previous:3.36},'recent',last.end);
  assert.equal(decode(recent,stock,base,bars,ledger).base.previous,.15);
  for(const [day,prior,c] of [[middle,.16,3.36],[last,3.36,3.696]]){
    const direct=reply([[day.open,3.4],[day.close+60,c+.01]],{regularTime:day.close,previous:prior},'yahoo',day.end);
    for(const feed of [recent,direct]){
      const result=decode(feed,stock,day,bars,ledger);
      assert.equal(result.base.previous,null);
      assert.equal(result.summaries.regular.pct,null);
      assert.equal(result.summaries.pre.pct,null);
      assert.equal(result.summaries.post.ref,c);
    }
  }
  const next=reply([[future.open,3.75]],{regularTime:future.open,previous:3.696},'yahoo',future.open+1);
  assert.equal(decode(next,stock,future,bars,ledger).base.previous,3.696);
});

function verifiedPreview(close,exact,priceOnly=true,chain=false){
  const scope={window:{}};
  vm.runInNewContext(source+'\n'+readFileSync(join(__dirname,'web','quotes.js'),'utf8'),scope);
  const {quoteView:view,marketSessions:api}=scope.window;
  const stock={...t,last:s.previous,quoteDay:s.previous,count:3,close:.4,pair:[s.previous,.4,.39,.39,'']};
  const raw=[s.previous,.4,.4,.4,.4,100,'tencent'];
  const diff=exact-.4,move=[t.securityId,.4,.4,exact,diff,Number((diff/.4*100).toFixed(3)),1];
  if(priceOnly)move.push(s.previous,'tencent');
  const row=[t.securityId,t.first,3,.4,close,close,close,close,25,'tencent_close'];
  const packet={baseDay:s.previous,day:s.day,rows:{[t.id]:row},
    [priceOnly?'priceMoves':'preciseMoves']:{[t.id]:move}};
  if(chain){
    stock.last=stock.quoteDay=stock.pair[0]=packet.baseDay='2026-12-22';
    stock.count--;
    packet.trail=[{day:s.previous,rows:{[t.id]:[t.securityId,t.first,stock.count,.4,...raw.slice(1)]}}];
  }
  const shown=chain?view.closingSeries(packet,[hours(stock.last),hours(s.previous),[s.day,s.open,s.close]])(stock):
    view.closingItem(stock,packet);
  const bars=[raw,shown.previewRow];
  view.compare(shown,bars,'source');
  assert.equal(shown.previewMove.exactClose,exact);
  return {shown,bars,read:(r,d,issue=shown,rows=bars,ledger)=>api.decode(r,issue,d,7,rows,ledger)};
}
test('a dated matching minute feed can corroborate the precise preview close without changing the bar',()=>{
  for(const [sourceClose,exact,only,chain] of [[.397,.3965,true],[.396,.3959,true,true],[.4,.3999,false]]){
    const {shown,bars,read}=verifiedPreview(sourceClose,exact,only,chain);
    for(const value of [exact,Math.fround(exact)]){
      const post=read(reply([[s.open,sourceClose],[s.close+60,exact]],{regular:value,regularTime:s.close}),s);
      assert.equal(post.summaries.post.ref,exact);
      assert.equal(post.summaries.post.pct,0);
      assert.equal(post.summaries.regular.pct,null);
      const pre=reply([[next.open-60,exact]],{regular:value,regularTime:s.close},'yahoo',next.open-59);
      const regular=reply([[next.open,value]],{previous:value,regularTime:next.open},'yahoo',next.open+1);
      assert.equal(read(pre,next).summaries.pre.pct,0);
      assert.equal(read(regular,next).summaries.regular.pct,0);
      const nasdaq=reply([[(next.wall+34200)*1000,'9:30 AM ET',exact]],{previous:'$'+value},'nasdaq',next.open+1);
      assert.equal(read(nasdaq,next,shown,null).base.previous,exact);
    }
    if(chain){
      const day=dates[0];
      const history=reply([[day.close+60,exact]],{regularTime:s.close,regular:exact},'recent',s.end);
      assert.equal(read(history,day).summaries.post.ref,.4);
    }
    assert.equal(shown.close,sourceClose);
    assert.equal(bars[1][4],sourceClose);
    assert.equal(bars[1][5],25);
  }
});
test('precision does not excuse a conflicting close, another identity, a missing bar or a split',()=>{
  const {shown,bars,read}=verifiedPreview(.397,.3965);
  const post=value=>reply([[s.close+60,.4]],{regular:value,regularTime:s.close});
  const nextPrint=value=>reply([[next.open,.4]],{previous:value,regularTime:next.open},'yahoo',next.open+1);
  assert.throws(()=>read(post(.3964),s),/收盘价/);
  assert.equal(read(nextPrint(.3964),next).base.conflict,true);
  assert.equal(read(post(.397),s).base.close,.397);
  assert.equal(read(reply([[s.close+60,.4]]),s).base.close,.397);
  assert.equal(read(reply([[next.open,.4]],{previous:.3965},'recent',next.end),next).base.previous,null);
  assert.equal(read(nextPrint(.3965),next,shown,bars,{blocked:[[next.day,'review']]}).base.previous,null);
  assert.equal(read(nextPrint(.3965),next,shown,[bars[0],[s.day,1,1,1,1,25]]).base.conflict,true);
  for(const change of [
    {confirmed:{...shown.confirmed,securityId:'former'}},{confirmed:{...shown.confirmed,id:'s:OLD'}},
    {previewRow:[s.previous,.397,.397,.397,.397,25,'tencent_close']},
    {previewRow:[s.day,.398,.398,.398,.398,25,'tencent_close']},
    {previewRow:[s.day,.397,.397,.397,.397,0,'tencent_close']},
    {quoteDay:s.previous},{previewMove:null},{previewMove:{...shown.previewMove,feed:'other'}}
  ])assert.equal(read(nextPrint(.3965),next,{...shown,...change}).base.conflict,true);
  for(const change of [{pendingAdjustments:[[next.day,'split']]},{priorCloseDays:[s.day]},{missingTradeDays:[s.day]}])
    assert.equal(read(nextPrint(.3965),next,{...shown,...change}).base.previous,null);
});

test('a preview cannot compare across a split even when the live feed repeats the old close',()=>{
  const [base,day]=model.calendar([hours('2026-12-29'),hours('2026-12-30')]);
  const previewRow=[day.day,3.29,3.29,3.17,3.17,1000,'tencent',false];
  const stock={...t,previewRow,last:day.day,quoteDay:day.day,close:3.17,pair:[day.day,3.17,null,null,'pending']};
  const rows=[[base.day,.16,.16,.16,.16,30],previewRow];
  for(const feed of ['yahoo','nasdaq']){
    const points=feed==='yahoo'?[[day.open-60,3.20],[day.open,3.29],[day.close+60,3.18]]:
      [[(day.wall+34140)*1000,'9:29 AM ET',3.20],[(day.wall+34200)*1000,'9:30 AM ET',3.29],
       [(day.wall+57660)*1000,'4:01 PM ET',3.18]];
    const current=reply(points,{regularTime:day.close,regular:3.17,previous:.16},feed,day.close+120);
    const out=decode(current,stock,day,rows);
    assert.equal(out.base.confirmedPrevious,false);
    assert.equal(out.summaries.pre.pct,null);
    assert.equal(out.summaries.regular.pct,null);
    assert.equal(out.points.regular[0].value,3.29);
    assert.equal(out.summaries.regular.last.value,3.17);
    assert.equal(out.summaries.post.ref,3.17);
    assert.ok(out.summaries.post.pct>0);
  }
});
test('an identified split without a daily bar blocks only that issue and ex-date, including pre-market',()=>{
  const view=vm.runInNewContext(readFileSync(join(__dirname,'web','quotes.js'),'utf8')+
    '\nwindow.quoteView',{window:{}});
  const [base,day,later]=model.calendar([29,30,31].map(d=>hours('2026-12-'+d)));
  const old={...t,last:base.day,quoteDay:base.day,close:.16,pair:[base.day,.16,.15,.15,'']};
  const rows=[[base.day,.16,.16,.16,.16,30]];
  const missing=(id=t.id,sid=t.securityId,kind='split',coverage)=>view.closingItem(old,{
    baseDay:base.day,day:day.day,rows:{},coverage,pendingAdjustments:{[id]:[sid,[[day.day,kind]]]}
  });
  const stock=missing();
  assert.equal(stock.previewRow,undefined);
  assert.match(view.adjustmentNote(stock),/拆合股/);
  for(const feed of ['yahoo','nasdaq']){
    const points=feed==='yahoo'?[[day.open-60,3.2],[day.open,3.29],[day.close+60,3.18]]:
      [[(day.wall+34140)*1000,'9:29 AM ET',3.2],[(day.wall+34200)*1000,'9:30 AM ET',3.29],
       [(day.wall+57660)*1000,'4:01 PM ET',3.18]];
    const packet=reply(points,{regularTime:day.close,regular:3.17,previous:.16},feed,day.close+120);
    const out=decode(packet,stock,day,rows,{through:base.day,events:[],blocked:[]});
    assert.equal(out.base.previous,null);
    assert.equal(out.base.confirmedPrevious,false);
    assert.equal(out.summaries.pre.pct,null);
    assert.equal(out.summaries.regular.pct,null);
    assert.equal(out.points.regular[0].value,3.29);
    assert.equal(out.summaries.post.ref,3.17);
    assert.ok(out.summaries.post.pct>0);
    assert.equal(model.regularPrice(stock,day,out),null);
  }
  const normal=reply([[day.open,.17]],{regularTime:day.open,previous:.16},'yahoo',day.open+1);
  const held=missing(t.id,t.securityId,'split',{identityHolds:[t.id]});
  assert.equal(view.adjustmentNote(held),'');
  assert.equal(decode(normal,held,day,rows).base.previous,null);
  for(const plain of [old,missing('s:OTHER'),missing(t.id,'prior-issue'),missing(t.id,t.securityId,'cash')])
    assert.equal(decode(normal,plain,day,rows).base.previous,.16);
  const settled={...stock,last:day.day,quoteDay:day.day,close:3.17,pair:[day.day,3.17,3.16,3.16,'']};
  const daily=[[base.day,3.16,3.16,3.16,3.16,30],[day.day,3.17,3.17,3.17,3.17,99]];
  const current=reply([[day.open,3.17]],{regularTime:day.open,previous:3.16},'yahoo',day.open+1);
  const next=reply([[later.open,3.18]],{regularTime:later.open,previous:3.17},'yahoo',later.open+1);
  assert.equal(decode(current,settled,day,daily).base.previous,3.16);
  assert.equal(decode(next,settled,later,daily).base.previous,3.17);
});
test('minute summaries and chart comparisons agree on exact decimal changes',()=>{
  for(const [ref,value,expected] of [[.8,.827,3.375],[.48,.453,-5.625],[1.6,1.77,10.625],[2.56,2.80,9.375]]){
    const stock={...t,close:ref,pair:[s.day,ref,ref,ref,'']};
    const row=reply([[s.open+1,value],[s.close+60,value]],{regular:ref,regularTime:s.close,previous:ref});
    const out=decode(row,stock);
    assert.equal(out.summaries.post.pct,expected);
  }
});

test('penny price discrepancies and binary rounding are not reported as real price moves',()=>{
  const row=reply([[s.close+60,.02]],{regular:.02,regularTime:s.close,previous:.02});
  assert.throws(()=>decode(row,{...t,close:.01}),/收盘价/);
  const out=decode(row,{...t,close:.02,pair:[s.day,.02,.01]});
  assert.equal(out.base.conflict,true);
  assert.equal(out.summaries.post.pct,0);
  const rounded=decode(reply([[s.close+60,345.67]]),{...t,close:Math.fround(345.67)});
  assert.equal(rounded.summaries.post.pct,0);
  assert.notEqual(decode(reply([[s.close+60,15.0001]])).summaries.post.pct,0);
});
test('reject contradictory exact timestamps regardless of order, keep latest per minute, never fabricate gaps',()=>{
  const a=[s.open,10],b=[s.open+30,11],c=[s.open,12];
  for(const order of [[a,b,c],[a,c,b],[b,c,a]])assert.throws(()=>decode(reply(order)),/同一时刻/);
  const out=decode(reply([b,a,a,[s.open+60,null],[s.open+120,0],[s.open+600,14]]));
  assert.equal(out.count,2);
  assert.equal(out.points.regular[0].value,11);
  assert.equal(model.nearest(out.points.regular,578),1);
  assert.equal(model.nearest([],570),-1);
  assert.equal(decode(reply([[s.open-1,1]])).points.regular.length,0);
});

// Exercise the same visibility and date-change events as a long-running tab.
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function minuteView(load,start,live,legacyLoader=false){
  const nodes=new Map(),events={},frames=[],regular=[],timers=new Map();
  const el=id=>{
    if(!nodes.has(id))nodes.set(id,{id,children:[],dataset:{},classList:{toggle(){},contains(){return false}},
      querySelector:q=>el(id+q),querySelectorAll:()=>[],addEventListener(name,fn){this['on'+name]=fn},setAttribute(){},
      replaceChildren(){this.innerHTML=''},append(){},getContext:()=>null,getBoundingClientRect:()=>({width:0,height:0})});
    return nodes.get(id);
  };
  el('sessionStrip').querySelectorAll=q=>q==='.sessionQuote'?['pre','regular','post'].map(phase=>{
    const button=el(phase);button.dataset.phase=phase;return button;
  }):[];
  el('sessionStrip').querySelector=()=>el('regular');
  let time=start;
  const document={getElementById:el,createElement:el,querySelector:el,querySelectorAll:()=>[],hidden:false,
    addEventListener:(key,fn)=>events[key]=fn};
  const ctx=vm.createContext({document,window:{addEventListener:document.addEventListener},
    requestAnimationFrame:fn=>frames.push(fn),getComputedStyle:el=>el.style,
    Option:class{},ResizeObserver:class{observe(){}},
    Date:class extends Date{static now(){return time*1000}},AbortController,
    setTimeout(fn,ms){timers.set(fn,ms);return fn},clearTimeout(fn){timers.delete(fn)}});
  for(const f of ['chart','sessions','market-sync','intraday'])vm.runInContext(readFileSync(join(__dirname,'web',f+'.js'),'utf8'),ctx);
  if(legacyLoader)vm.runInContext('marketRead=undefined',ctx);
  const view=ctx.window.createMinuteView({live,load:(url,options)=>load(new URL(url,'https://example.invalid').searchParams,time,options),
    regularQuote(_t,p){if(p)regular.push(p)},
    changeSort(){},redrawList(){},redrawQuote(){},closeMenus(){},chart:{paintSoon(){}}});
  view.reset(dates.map(d=>[d.day,d.open,d.close]),7,'');
  return {el,view,regular,open(stock,rows=[],ledger){view.loading(stock);view.install(stock,rows,ledger);el('minuteTab').onclick()},
    timeout(ms){for(const [fn,delay] of [...timers])if(delay===ms){timers.delete(fn);fn()}},
    range(phase){el('minuteRanges').onclick({target:{closest:()=>({dataset:{phase}})}})},
    key(key){el('minutePlot').onkeydown({key,preventDefault(){}});for(const draw of frames.splice(0))draw()},
    theme(){events.dreamthemechange();for(const draw of frames.splice(0))draw()},
    date(d){el('minuteDate').value=d.day;el('minuteDate').onchange()},
    tick(stamp,hidden=false){time=stamp;document.hidden=hidden;events.visibilitychange()}};
}
test('the index tab follows its own day, reuses five-day data and restores stock ranges',async()=>{
  const calls=[];
  const ui=minuteView((params,now)=>{
    const id=params.get('id'),feed=params.get('feed');
    calls.push([id,feed]);
    if(id===ndx.id)return indexReply([[s.open,14000],[s.close,15000],[next.open,15750]],now,feed);
    return feed==='nasdaq'?morning(now,1):morningAlt(now,now-5);
  },next.close+1900);
  const rows=[[s.previous,0,0,0,12500,null],[s.day,0,0,0,15000,null]];
  ui.open(ndx,rows);await settle();
  assert.equal(ui.el('minuteTab').hidden,false);
  assert.equal(ui.el('minutePanel').hidden,false);
  assert.equal(ui.el('minuteRanges').hidden,true);
  assert.equal(ui.el('pre').hidden,true);
  assert.equal(ui.el('post').hidden,true);
  assert.equal(ui.el('regular').hidden,false);
  assert.match(ui.el('regular').title,/15,750.00 点/);
  assert.match(ui.el('minuteSession').textContent,/09:30–16:00/);
  assert.equal(ui.el('regularem').textContent,'+5.00%');
  assert.match(ui.el('minuteFoot').textContent,/指数点位/);
  assert.doesNotMatch(ui.el('minuteFoot').title,/复权|盘前|盘后|待核/);
  ui.date(s);await settle();
  assert.match(ui.el('minuteSession').textContent,/09:30–13:00/);
  assert.match(ui.view.header(ndx),/收盘 13:00/);
  assert.equal(ui.el('regularem').textContent,'+20.00%');
  ui.range('post');await settle();
  assert.equal(ui.el('regularem').textContent,'+20.00%');
  assert.deepEqual(calls,[[ndx.id,'recent']]);
  assert.equal(ui.regular.length,0);
  ui.view.leave();assert.equal(ui.el('minutePanel').hidden,true);
  ui.open(t);await settle();
  for(const id of ['pre','post','minuteRanges'])assert.equal(ui.el(id).hidden,false);
  assert.equal(ui.el('minuteSession').hidden,true);
  assert.ok(calls.some(([id,f])=>id===t.id&&f==='nasdaq'));
});

test('before the opening bell the index retains the previous session while watchlist stocks use today',async()=>{
  const calls=[];
  const ui=minuteView((params,now)=>{
    const feed=params.get('feed');calls.push(feed);
    return indexReply([[s.open,12500],[s.close,15000],[next.open,15500]],now,feed);
  },next.start+60);
  ui.open(ndx);await settle();
  assert.equal(ui.el('minuteDate').value,s.day);
  assert.equal(ui.el('regularb').textContent,'15,000.00');
  assert.doesNotMatch(ui.el('minuteFoot').textContent,/待核/);
  assert.equal(ui.el('regularem').textContent,'—');
  ui.view.list(true);
  ui.el('watchHours').onclick({target:{closest:()=>({dataset:{watch:'pre'}})}});
  assert.match(ui.view.watch(ndx).title,/2026-12-28.*不适用/);
  ui.tick(next.open+15);await settle();
  assert.equal(ui.el('minuteDate').value,next.day);
  assert.equal(ui.el('regularb').textContent,'15,500.00');
  assert.deepEqual(calls,['recent','yahoo']);
});

test('an empty index day tries the other range, missing and failed feeds stay distinct, refresh keeps good points',async()=>{
  let state='empty';
  const ui=minuteView((params,now)=>{
    const feed=params.get('feed');
    if(state==='fail')throw Error('unavailable');
    return indexReply(state==='ok'&&feed==='recent'?[[next.open,16000]]:[],now,feed);
  },next.open+100);
  ui.open(ndx);await settle();
  assert.match(ui.el('minuteHint').textContent,/数据源暂未提供/);
  state='fail';ui.el('minuteRefresh').onclick();await settle();
  assert.match(ui.el('minuteHint').textContent,/来源暂不可用/);
  state='ok';ui.el('minuteRefresh').onclick();await settle();
  assert.equal(ui.el('minuteHint').hidden,true);
  assert.equal(ui.el('regularb').textContent,'16,000.00');
  state='fail';ui.el('minuteRefresh').onclick();await settle();
  assert.equal(ui.el('regularb').textContent,'16,000.00');
  assert.match(ui.el('minuteFoot').textContent,/保留上次/);
});

test('rapid index switches cannot lose a dated comparison or leave the returning chart loading',async()=>{
  const spx={...ndx,id:'i:SPX',symbol:'SPX'};
  const closes=[[s.previous,0,0,0,12000,null],[s.day,0,0,0,15000,null]];
  for(const returnFirst of [false,true]){
    const pending=Promise.withResolvers();
    const ui=minuteView((params,now)=>params.get('id')===ndx.id?pending.promise:
      indexReply([[s.open,7200]],now,params.get('feed'),{},spx),s.close+1900);
    ui.open(ndx,closes);
    ui.open(spx,[[s.day,0,0,0,7300,null]]);await settle();
    assert.equal(ui.el('regularb').textContent,'7,300.00');
    if(returnFirst)ui.open(ndx,closes);
    pending.resolve(indexReply([[s.open,13000],[s.close,15000]],s.close+1900));
    await settle();
    if(!returnFirst){
      assert.equal(ui.el('regularb').textContent,'7,300.00');
      ui.open(ndx,closes);await settle();
    }
    assert.equal(ui.el('regularem').textContent,'+25.00%');
    assert.equal(ui.el('minuteHint').hidden,true);
  }
});

test('a missing RVX chart exposes only a manual Cboe link and never borrows another level',async()=>{
  const rvx={...ndx,id:'i:RVX',symbol:'RVX',close:19.57};
  const calls=[];
  const ui=minuteView((params,now)=>{
    calls.push(params.get('id'));
    return indexReply([],now,params.get('feed'),{},rvx);
  },s.close+1900);
  ui.open(rvx,[[s.day,0,0,0,19.57,null]]);await settle();
  assert.deepEqual(calls,['i:RVX','i:RVX']);
  assert.equal(ui.el('a').href,'https://www.cboe.com/us/indices/dashboard/RVX/');
  assert.equal(ui.el('a').rel,'noopener noreferrer');
  assert.match(ui.el('minuteHint').textContent,/暂未提供/);
  assert.equal(ui.el('regularb').textContent,'—');
  assert.doesNotMatch(ui.view.header(rvx),/19\.57/);
});

test('the latest index quote updates the strip only on the matching day and never reaches stock valuation',async()=>{
  const live={quote:()=>({day:next.day,ts:next.open+80,m:571+20/60,price:15150,ref:15000,pct:1,
    source:'stream',label:'实时',title:'推送',stamp:'09:31:20'})};
  const ui=minuteView((params,now)=>indexReply([[s.open,14500],[next.open,15050]],now,params.get('feed')),
    next.open+90,live);
  ui.open(ndx,[[s.day,0,0,0,15000,null]]);await settle();
  assert.equal(ui.el('regularb').textContent,'15,150.00');
  assert.equal(ui.el('regular').dataset.feed,'实时');
  assert.equal(ui.regular.length,0);
  ui.date(s);await settle();
  assert.equal(ui.el('regularb').textContent,'15,000.00');
  assert.equal(ui.el('regular').dataset.feed,undefined);
  assert.equal(ui.regular.length,0);
});

test('a page still running the previous loader can use the new minute view',async()=>{
  const ui=minuteView((params,now)=>morning(now,1),next.open+65,null,true);
  ui.open(t);await settle();
  assert.equal(ui.el('regularb').textContent,'17.00');
  assert.equal(ui.el('regularem').textContent,'+13.33%');
});
test('only rows intersecting the viewport are read, even near the end of a long watchlist',()=>{
  const ui=minuteView(()=>{},next.open+65),list=ui.el('instruments');
  let reads=0,offset=2985*50;
  const rows=Array.from({length:3000},(_,i)=>({i,getBoundingClientRect(){
    reads++;
    return {top:i*50-offset,bottom:(i+1)*50-offset};
  }}));
  list.getBoundingClientRect=()=>({width:300,height:500,top:0,bottom:500,right:300});
  list.querySelectorAll=()=>rows;
  const ids=()=>Array.from(ui.view.visibleRows(),r=>r.i);
  assert.deepEqual(ids(),rows.slice(2985,2995).map(r=>r.i));
  assert.ok(reads<30);
  offset+=5;
  assert.deepEqual(ids(),rows.slice(2985,2996).map(r=>r.i));
  reads=0;
  list.getBoundingClientRect=()=>({width:300,height:500,right:0});
  assert.deepEqual(ids(),[]);
  assert.equal(reads,0);
});
test('a hung minute read releases the shared request and a retry supersedes any late reply',async()=>{
  let calls=0,signal,finish;
  const ui=minuteView((params,now,options)=>{
    calls++;
    if(params.get('feed')==='yahoo')throw Error('unavailable');
    if(calls>1)return morning(now,1);
    signal=options?.signal;
    return new Promise(resolve=>{finish=()=>resolve(morning(now))});
  },next.open+65);
  ui.open(t);await settle();
  assert.equal(calls,1);
  ui.timeout(12000);await settle();
  assert.equal(signal?.aborted,true);
  assert.equal(calls,2);
  ui.el('minuteRefresh').onclick();await settle();
  assert.equal(calls,3);
  assert.equal(ui.el('regularb').textContent,'17.00');
  finish();await settle();
  assert.equal(ui.el('regularb').textContent,'17.00');
});
test('historical returns require action history for the selected issue even when both bars are present',async()=>{
  for(const split of [true,false]){
    const close=split?1.5:15.5;
    const ui=minuteView((params,now)=>reply([[s.open,close]],{},params.get('feed'),now),next.open+65);
    const rows=[[s.previous,15,15,15,15,100],[s.day,close,close,close,close,100]];
    const ledger={through:s.day,events:split?[[1,.1,10,'split',s.day,.1]]:[],blocked:[]};
    ui.open({...t,close,pair:[s.day,close,15,split?1.5:15,'']},rows,ledger);await settle();
    ui.date(s);await settle();
    assert.equal(ui.el('regularb').textContent,close.toFixed(2));
    assert.equal(ui.el('regularem').textContent,split?'—':'+3.33%');
    assert.deepEqual(ui.regular,[]);
  }
});
test('the latest minute tab checks its selected action ledger and preserves the same-day close',async()=>{
  for(const blocked of [true,false]){
    const close=blocked?3.36:.17;
    const ui=minuteView((params,now)=>{
      if(params.get('feed')!=='yahoo')throw Error('unavailable');
      return reply([[s.open,close],[s.close+60,close+.01]],{regularTime:s.close,regular:close,previous:.16},'yahoo',now);
    },s.close+120);
    const rows=[[s.previous,.16,.16,.16,.16,10],[s.day,close,close,close,close,20]];
    ui.open({...t,close,pair:[s.day,close,.16,blocked?null:.16,'']},rows,
      {through:s.day,events:[],blocked:blocked?[[s.day,'拆合股口径矛盾']]:[]});
    await settle();
    assert.equal(ui.el('regularb').textContent,blocked?'3.36':'0.1700');
    assert.equal(ui.el('regularem').textContent,blocked?'—':'+6.25%');
    assert.equal(ui.el('postem').textContent,blocked?'+0.30%':'+5.88%');
  }
});
test('selecting a stock withdraws a cached comparison without discarding prices or retrying',async()=>{
  let calls=0;
  const ui=minuteView((params,now)=>{
    calls++;
    if(params.get('feed')!=='yahoo')throw Error('unavailable');
    return reply([[s.open,3.36],[s.close+60,3.37]],{regularTime:s.close,regular:3.36,previous:.16},'yahoo',now);
  },s.close+120);
  const issue={...t,close:3.36,pair:[s.day,3.36,.16,3.2,'']};
  ui.open(issue);await settle();
  const before=calls;
  const rows=[[s.previous,.16,.16,.16,.16,10],[s.day,3.36,3.36,3.36,3.36,20]];
  ui.open(issue,rows,{id:issue.id,securityId:issue.securityId,version:7,through:s.day,
    events:[[1,20,.05,'split',s.day,20]],blocked:[]});
  await settle();
  assert.equal(calls,before);
  assert.equal(ui.el('regularb').textContent,'3.36');
  assert.equal(ui.el('regularem').textContent,'—');
  assert.equal(ui.el('postem').textContent,'+0.30%');
});
test('unverified minute prices stay visible without a return or valuation update, including a split day',async()=>{
  for(const previous of [null,1.5]){
    const calls=[];
    const ui=minuteView((params,now)=>{
      const feed=params.get('feed');calls.push(feed);
      if(feed==='yahoo')throw Error('offline');
      return splitMorning(now,previous);
    },next.open+65);
    ui.open(t);await settle();
    assert.deepEqual(calls,['nasdaq','yahoo']);
    assert.match(ui.view.header(t),/1\.50/);
    assert.doesNotMatch(ui.view.header(t),/%/);
    assert.equal(ui.el('regularem').textContent,'—');
    assert.match(ui.el('minuteFoot').textContent,/前收待核/);
    assert.deepEqual(ui.regular,[]);
  }
});
function quoteBook(stock){
  const window={marketSessions:model};
  const ctx=vm.createContext({window});
  for(const f of ['chart','live'])vm.runInContext(readFileSync(join(__dirname,'web',f+'.js'),'utf8'),ctx);
  const book=window.liveQuotes.book(next,7,'same',()=>stock,()=>false);
  const allowed=book.identity({revision:'same',version:7,hours:[next.day,next.open,next.close],
    items:[[stock.id,stock.securityId??null]]},[stock.id]);
  return {book,allowed};
}
test('a newer live trade requires its own verified previous close when the minute reference is missing',async()=>{
  const now=next.open+65,{book,allowed}=quoteBook(t);
  const ui=minuteView((params,time)=>{
    if(params.get('feed')==='yahoo')throw Error('no alternate');
    return splitMorning(time,null);
  },now,{quote:item=>book.read(item,now,true)});
  ui.open(t);await settle();
  for(const prev of [null,1.5,15]){
    book.add({id:t.id,ts:now,prev,price:16,delayed:false},allowed,'stream',now);
    ui.view.pulse();
    assert.equal(ui.el('regularb').textContent,'16.00');
    if(prev!==15)assert.deepEqual(ui.regular,[]);
    else assert.equal(ui.regular.at(-1).price,16);
  }
});
test('switching back to a cached pre-market chart never rolls a newer regular quote or valuation back',async()=>{
  const calls=[];
  const ui=minuteView((params,now)=>{
    const feed=params.get('feed');calls.push(feed);
    return feed==='nasdaq'?morning(now,14):morningAlt(now,next.open+16*60);
  },next.open+14*60+20);
  ui.open(t);await settle();ui.range('pre');await settle();ui.view.leave();
  assert.match(ui.el('regular').title,/09:44/);
  ui.tick(next.open+16*60+10);await settle();
  assert.match(ui.el('regular').title,/09:46/);
  const priorCalls=calls.length;
  for(const phase of ['pre','regular','all','pre']){
    ui.range(phase);await settle();
    assert.match(ui.el('regular').title,/09:46.*17\.20.*Yahoo Finance/);
    assert.match(ui.el('pre').title,/09:29/);
    assert.equal(ui.regular.at(-1).price,17.2);
    assert.equal(ui.el('regularb').textContent,'17.20');
    assert.match(ui.el('minuteFoot').title,phase==='pre'?/末点 09:29/:/末点 09:46/);
  }
  assert.equal(calls.length,priorCalls);
});

test('a completed pre-market chart keeps the current session live without refetching historical days',async()=>{
  const calls=[];
  const start=next.open+22*60;
  const ui=minuteView((params,now)=>{
    calls.push(params.get('feed'));
    if(params.get('feed')==='recent')return reply([[s.start,13]],{},'recent',now);
    return morning(now,Math.floor((now-next.open)/60));
  },start);
  ui.open(t);await settle();ui.range('pre');await settle();
  ui.tick(start+62,true);await settle();
  assert.deepEqual(calls,['nasdaq']);
  ui.tick(start+62);await settle();
  assert.deepEqual(calls,['nasdaq','nasdaq']);
  assert.match(ui.el('regular').title,/09:53/);
  assert.match(ui.view.header(t),/盘前 09:29/);
  assert.equal(ui.regular.at(-1).ts,start+60);
  ui.date(s);await settle();
  assert.equal(calls.at(-1),'recent');
  assert.doesNotMatch(ui.el('regular').title,/09:53/);
  ui.tick(start+170);await settle();
  assert.deepEqual(calls,['nasdaq','nasdaq','recent']);
});

test('separate quotes can have different sources without ever joining them into one chart',async()=>{
  const ui=minuteView((params,now)=>{
    if(params.get('feed')==='yahoo')return morningAlt(now,now-10,{},[[now-10,17.2]]);
    const n=morning(now);n.series.rows.pop();return n;
  },next.open+75);
  ui.open(t);await settle();ui.range('pre');await settle();
  assert.match(ui.el('pre').title,/09:29.*Nasdaq/);
  assert.match(ui.el('regular').title,/09:31.*Yahoo Finance/);
  assert.match(ui.view.header(t),/盘前 09:29/);
  assert.equal(ui.regular.at(-1).price,17.2);
  ui.range('all');await settle();
  assert.match(ui.view.header(t),/盘中 09:31/);
  assert.doesNotMatch(ui.view.header(t),/14\.00/);
  assert.match(ui.el('minuteFoot').title,/Yahoo Finance/);
});

test('the minute header and source explanation follow the verified pre-market series',async()=>{
  for(const [stamp,source,price] of [[310,'Yahoo Finance','15.30'],[240,'Nasdaq','14.00']]){
    const ui=minuteView((params,time)=>params.get('feed')==='nasdaq'?stalePre(time):
      datedPre(time,{},[[next.start+stamp,15.3]]),next.start+320);
    ui.open(t);await settle();
    assert.ok(ui.el('minuteFoot').textContent.includes(source));
    assert.match(ui.el('minuteRefresh').title,/已用日线与 Yahoo Finance 核对前收/);
    assert.doesNotMatch(ui.el('minuteFoot').textContent,/前收待核/);
    assert.ok(ui.view.header(t).includes(price));
    assert.match(ui.view.header(t),/前收.*15\.00/);
  }
});
test('a lagging response, a failed request and a successful recovery show distinct states',async()=>{
  let round=0;
  const ui=minuteView((params,now)=>{
    if(round===2)throw Error('offline');
    if(params.get('feed')==='nasdaq')return morning(now,round===3?3:0);
    return morningAlt(now,next.open+(round===1?10:132));
  },next.open+180);
  const refresh=ui.el('minuteRefresh'),foot=ui.el('minuteFoot');
  ui.open(t);await settle();
  assert.match(foot.title,/Yahoo Finance 报价较新/);
  assert.match(foot.title,/末点 09:32/);
  round++;refresh.onclick();await settle();
  assert.match(foot.textContent,/暂无新报价 · 保留上次/);
  assert.match(foot.title,/本次报价较早或不完整/);
  assert.equal(refresh.dataset.error,'false');
  assert.match(foot.title,/末点 09:32/);
  round++;refresh.onclick();await settle();
  assert.match(foot.textContent,/更新失败 · 保留上次/);
  assert.equal(refresh.dataset.error,'true');
  assert.match(foot.title,/末点 09:32/);
  round++;refresh.onclick();await settle();
  assert.doesNotMatch(foot.title,/保留上次|更新失败|Yahoo Finance/);
  assert.equal(refresh.dataset.error,'false');
  assert.match(foot.title,/末点 09:33/);
});
function minuteCanvas(ui){
  const plot=ui.el('minutePlot'),filled=[],palette={'--noon':'#155e98'},lines=[];
  let path,marker;
  const g={setTransform(){},clearRect(){filled.length=lines.length=0;marker=null},
    beginPath(){path=[]},setLineDash(){},moveTo(x,y){path.push([x,y])},lineTo(x,y){path.push([x,y])},
    stroke(){if(this.strokeStyle===palette['--noon']&&path.length>1)lines.push(path.slice())},
    arc(x,y){marker=[x,y]},roundRect(){},closePath(){},fill(){filled.push(this.fillStyle)},fillRect(){},fillText(){},
    measureText:()=>({width:34}),createLinearGradient:()=>({addColorStop(){}})};
  plot.getContext=()=>g;plot.getBoundingClientRect=()=>({left:0,width:900,height:390});
  plot.style={getPropertyValue:k=>palette[k]||'#455667'};
  return {filled,palette,lines,get marker(){return marker},get readout(){return ui.el('minuteReadout').innerHTML}};
}
function streamingChart(stock,load){
  let now=next.open+65,connected=true;
  const {book,allowed}=quoteBook(stock);
  const ui=minuteView(load,now,{quote:item=>book.read(item,now,connected)});
  const canvas=minuteCanvas(ui);
  function send(second,price,source='stream',delayed=false){
    const ts=next.open+second;
    now=Math.max(now,ts);
    assert.ok(book.add({id:stock.id,ts,price,prev:stock.close,delayed},allowed,source,now));
    ui.view.pulse();
  }
  return {ui,canvas,send,connect(on){connected=on;ui.view.pulse()},close(){now=next.close;ui.view.regular(false);ui.view.pulse()}};
}
test('stock and index paths follow the current quote within the same minute without another fetch',async()=>{
  for(const stock of [t,ndx]){
    let requests=0;
    const {ui,canvas,send,connect,close}=streamingChart(stock,(params,now)=>{
      requests++;
      return stock===ndx?indexReply([[next.open,15000],[next.open+60,15001]],now,params.get('feed')):morning(now,1);
    });
    ui.open(stock);await settle();
    const count=requests,original=ui.view.header(stock),base=stock.close;
    const endpoint=()=>canvas.lines.at(-1).at(-1);
    send(65,base+3);
    assert.deepEqual(endpoint(),canvas.marker);
    assert.match(canvas.readout,/实时.*09:31:05/);
    const start=endpoint()[0];
    send(78,base+4);
    assert.ok(endpoint()[0]>start);
    assert.deepEqual(endpoint(),canvas.marker);
    assert.match(canvas.readout,/09:31:18/);
    const middle=endpoint()[0],length=canvas.lines.at(-1).length;
    assert.equal(length,2);
    send(78,base+5);
    assert.equal(endpoint()[0],middle);
    assert.equal(canvas.lines.at(-1).length,length);
    assert.ok(canvas.readout.includes(ui.el('regularb').textContent));
    const before=endpoint();
    send(66,base+9,'snapshot');
    assert.deepEqual(endpoint(),before);
    connect(false);assert.match(canvas.readout,/末次/);
    send(88,base+6,'snapshot');
    assert.match(canvas.readout,/快照.*09:31:28/);
    assert.deepEqual(endpoint(),canvas.marker);
    connect(true);
    ui.key('Home');send(123,base+7);
    assert.ok(endpoint()[0]>middle);
    assert.doesNotMatch(canvas.readout,/09:32:03/);
    ui.key('End');
    assert.match(canvas.readout,/实时.*09:32:03/);
    assert.deepEqual(endpoint(),canvas.marker);
    assert.equal(requests,count);
    assert.equal(ui.view.header(stock),original);
    close();
    assert.doesNotMatch(canvas.readout,/实时|快照|末次/);
    assert.equal(ui.view.header(stock),original);
  }
});
test('a live-only index draws before minute data arrives, leaves gaps and yields to newer bars',async()=>{
  const pending=Promise.withResolvers();
  let first=true;
  const {ui,canvas,send}=streamingChart(ndx,params=>first?pending.promise:
    indexReply([[next.open,15000],[next.open+60,15001],[next.open+185,15020]],next.open+190,params.get('feed')));
  ui.open(ndx);await settle();
  send(65,15002);send(68,15004);
  assert.equal(ui.el('minuteHint').hidden,true);
  assert.equal(canvas.lines.length,1);
  assert.deepEqual(canvas.lines[0].at(-1),canvas.marker);
  send(180,15008);send(181,15009);
  assert.equal(canvas.lines.length,2);
  assert.deepEqual(canvas.lines[1].at(-1),canvas.marker);
  first=false;
  pending.resolve(indexReply([[next.open,15000],[next.open+60,15001],[next.open+120,15020]],next.open+175,'yahoo'));
  await settle();
  assert.equal(canvas.lines.length,1);
  assert.deepEqual(canvas.lines[0].at(-1),canvas.marker);
  assert.match(canvas.readout,/09:33:01.*15,009/);
  ui.date(s);await settle();
  assert.equal(canvas.readout,'');
  assert.equal(canvas.marker,null);
  assert.equal(ui.el('minuteHint').hidden,false);
  ui.date(next);await settle();
  assert.match(canvas.readout,/09:33:01/);
  ui.el('minuteRefresh').onclick();await settle();
  assert.match(canvas.readout,/09:33 ET.*15,020/);
  assert.doesNotMatch(canvas.readout,/实时/);
  assert.equal(ui.el('regularb').textContent,'15,020.00');
  assert.equal(ui.regular.length,0);
});
test('temporary samples stay with their symbol, date and session and do not accumulate per tick',async()=>{
  const {ui,canvas,send}=streamingChart(t,(params,now)=>{
    if(params.get('id')===ndx.id)return indexReply([[next.open,15000]],now,params.get('feed'));
    return morning(now,0);
  });
  ui.open(t);await settle();
  for(let second=65;second<180;second++)send(second,16+second/100);
  assert.match(canvas.readout,/09:32:59.*17.79/);
  assert.equal(canvas.lines.at(-1).length,3);
  ui.range('pre');await settle();
  send(180,18);
  assert.equal(canvas.lines.length,0);
  assert.match(canvas.readout,/盘前.*09:29/);
  ui.range('regular');await settle();
  assert.match(canvas.readout,/09:33:00.*18.00/);
  ui.open(ndx);await settle();
  assert.match(canvas.readout,/15,000/);
  assert.equal(canvas.lines.length,0);
  ui.open(t);await settle();
  assert.equal(canvas.lines.length,0);
  assert.match(canvas.readout,/09:33:00.*18.00/);
});
test('a delayed index updates the curve at its source time and keeps its delay label',async()=>{
  const {ui,canvas,send}=streamingChart(ndx,(params,now)=>indexReply([[next.open,15000]],now,params.get('feed')));
  ui.open(ndx);await settle();
  send(70,15002,'stream',true);
  assert.match(canvas.readout,/延迟1分.*09:31:10.*15,002/);
  assert.deepEqual(canvas.lines.at(-1).at(-1),canvas.marker);
  assert.ok(Math.abs(canvas.marker[0]-(22+804*(70/60)/390))<1e-7);
});
test('theme changes recolor all three intraday traces without requesting new data',async()=>{
  let requests=0;
  const ui=minuteView((query,now)=>{
    requests++;
    if(query.get('feed')==='nasdaq')throw Error('offline');
    return reply([[s.start,10],[s.open,13],[s.end-60,16]],{},'yahoo',now);
  },s.end+60);
  const {filled,palette}=minuteCanvas(ui);
  ui.open(t);await settle();
  const count=requests;
  for(const [pre,regular,post] of [['#93500b','#155e98','#6545a0'],['#f2bf7d','#85c9f6','#a8abff']]){
    Object.assign(palette,{'--dawn':pre,'--noon':regular,'--dusk':post});
    ui.theme();
    for(const tone of [pre,regular,post])assert.ok(filled.includes(tone));
    assert.match(ui.el('minuteReadout').innerHTML,/var\(--dusk\).*16:59/);
    assert.equal(requests,count);
  }
});
test('historical cache cannot freeze a later trading day halfway through its session',async()=>{
  let requests=0;
  const app=minuteView((params,time)=>{
    const feed=params.get('feed');
    if(feed==='nasdaq')throw Error('offline');
    if(feed==='recent')requests++;
    const rows=[[dates[0].open,10],[s.open+60,12],[s.end-60,15.5],[next.open+60,16]].filter(r=>r[0]<=time);
    return reply(rows,{},feed,time);
  },s.open+120);
  app.open(t);await settle();app.date(dates[0]);await settle();
  assert.equal(requests,1);
  app.tick(next.open+120);await settle();app.date(s);await settle();
  assert.equal(requests,2);
  assert.match(app.el('minuteFoot').title,/末点 16:59/);
  app.tick(next.open+700);await settle();assert.equal(requests,2);
  app.view.leave();assert.equal(app.el('minutePanel').hidden,true);
});
test('delayed responses for a former symbol cannot overwrite the current stock',async()=>{
  const resolves=new Map();
  const ui=minuteView(query=>{
    if(query.get('feed')!=='nasdaq')throw Error('no alternate');
    return new Promise(done=>resolves.set(query.get('id'),done));
  },s.open+600);
  const b={...t,id:'s:QB',symbol:'QB',securityId:'other'};
  ui.open(t);ui.open(b);
  const done=(stock,price)=>{
    const value=reply([[(s.wall+570*60)*1000,'9:30 AM ET',price]],{symbol:stock.symbol},'nasdaq',s.open+600);
    resolves.get(stock.id)({...value,id:stock.id,securityId:stock.securityId});
  };
  done(b,123);await settle();
  const after=ui.view.header(b);
  assert.match(after,/123\.00/);
  done(t,678);await settle();assert.equal(ui.view.header(b),after);assert.equal(ui.view.header(t),null);
});
test('overnight rollover takes only the requested date, suspends network calls in a hidden tab',async()=>{
  const calls=[];
  const ui=minuteView((query,time)=>{
    const feed=query.get('feed');
    calls.push(feed);
    const rows=feed==='recent'?[[s.end-60,14],[s.end+600,99]]:[];
    return reply(rows,{},feed,time);
  },next.start-100);
  ui.open(t);await settle();
  assert.deepEqual(calls,['nasdaq','yahoo','recent']);
  assert.match(ui.view.header(t),/14\.00/);
  ui.tick(next.start+600,true);await settle();assert.equal(calls.length,3);
  ui.tick(next.start+700);await settle();assert.equal(calls.length,5);
  assert.doesNotMatch(ui.view.header(t),/14\.00/);
});
