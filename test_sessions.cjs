'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const vm=require('node:vm');
const source=readFileSync(join(__dirname,'web','sessions.js'),'utf8');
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
const decode=(r,stock=t,day=s,daily)=>model.decode(r,stock,day,7,daily);

function minuteCache(provider,active=s,now=active.end+1900){
  const context={window:{marketSessions:model,addEventListener(){}},Date:{now:()=>now*1000},
    document:{hidden:false,addEventListener(){}},$:()=>({addEventListener(){}}),
    ResizeObserver:class{observe(){}}};
  const src=readFileSync(join(__dirname,'web','intraday.js'),'utf8');
  const api=vm.runInNewContext(src.replace('return {reset,loading,install,',
    'return {ensure,entry,setup:d=>{latest=d;version=7},reset,loading,install,')+
    '\nwindow.createMinuteView',context);
  const calls=[];
  const view=api({load:async url=>{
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
  const post=minuteCache((feed,now)=>reply([[(s.wall+14*3600)*1000,'2:00 PM ET',16]],
    {previous:11},feed,now));
  assert.equal((await post.read('post')).data.summaries.post.ref,t.close);
  assert.deepEqual(post.calls,['nasdaq']);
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
  const out=decode(history,current,s,[[s.previous,10,10,10,10,1],[s.day,12,12,12,12,2]]);
  assert.equal(out.base.previous,10);assert.equal(out.base.close,12);
  assert.equal(decode(history,current).base.previous,null);
  assert.equal(decode(history,current).base.close,null);
  assert.equal(decode(history,current,s,[[s.day,12,12,12,12,0]]).base.close,null);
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
function minuteView(load,start){
  const nodes=new Map(),events={},frames=[],regular=[];
  const el=id=>{
    if(!nodes.has(id))nodes.set(id,{id,children:[],dataset:{},classList:{toggle(){},contains(){return false}},
      querySelector:q=>el(id+q),querySelectorAll:()=>[],addEventListener(name,fn){this['on'+name]=fn},setAttribute(){},
      replaceChildren(){},getContext:()=>null,getBoundingClientRect:()=>({width:0,height:0})});
    return nodes.get(id);
  };
  el('sessionStrip').querySelectorAll=q=>q==='.sessionQuote'?['pre','regular','post'].map(phase=>{
    const button=el(phase);button.dataset.phase=phase;return button;
  }):[];
  let time=start;
  const document={getElementById:el,querySelector:el,querySelectorAll:()=>[],hidden:false,
    addEventListener:(key,fn)=>events[key]=fn};
  const ctx=vm.createContext({document,window:{addEventListener:document.addEventListener},
    requestAnimationFrame:fn=>frames.push(fn),getComputedStyle:el=>el.style,
    Option:class{},ResizeObserver:class{observe(){}},
    Date:class extends Date{static now(){return time*1000}},setTimeout(){},clearTimeout(){}});
  for(const f of ['chart','sessions','intraday'])vm.runInContext(readFileSync(join(__dirname,'web',f+'.js'),'utf8'),ctx);
  const view=ctx.window.createMinuteView({load:url=>load(new URL(url,'https://example.invalid').searchParams,time),
    regularQuote(_t,p){if(p)regular.push(p)},
    redrawList(){},redrawQuote(){},closeMenus(){},chart:{paintSoon(){}}});
  view.reset(dates.map(d=>[d.day,d.open,d.close]),7,'');
  return {el,view,regular,open(stock){view.loading(stock);view.install(stock,[]);el('minuteTab').onclick()},
    range(phase){el('minuteRanges').onclick({target:{closest:()=>({dataset:{phase}})}})},
    theme(){events.dreamthemechange();for(const draw of frames.splice(0))draw()},
    date(d){el('minuteDate').value=d.day;el('minuteDate').onchange()},
    tick(stamp,hidden=false){time=stamp;document.hidden=hidden;events.visibilitychange()}};
}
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
test('theme changes recolor all three intraday traces without requesting new data',async()=>{
  let requests=0;
  const ui=minuteView((query,now)=>{
    requests++;
    if(query.get('feed')==='nasdaq')throw Error('offline');
    return reply([[s.start,10],[s.open,13],[s.end-60,16]],{},'yahoo',now);
  },s.end+60);
  const plot=ui.el('minutePlot'),filled=[],palette={};
  const g={setTransform(){},clearRect(){filled.length=0},beginPath(){},setLineDash(){},moveTo(){},lineTo(){},
    stroke(){},arc(){},roundRect(){},fill(){filled.push(this.fillStyle)},fillRect(){},fillText(){},
    measureText:()=>({width:34}),createLinearGradient:()=>({addColorStop(){}})};
  plot.getContext=()=>g;plot.getBoundingClientRect=()=>({width:900,height:390});
  plot.style={getPropertyValue:k=>palette[k]||'#455667'};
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
