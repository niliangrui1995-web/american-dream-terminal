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

function minuteCache(provider){
  let now=s.end+1900;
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
    return reply(provider(feed),{},feed,now);
  }});
  view.setup(s);
  return {calls,advance:seconds=>{now+=seconds},async read(mode,d=s,force=false){
    await view.ensure(t,d,force,mode);return view.entry(t,d,mode);
  }};
}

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
  const nodes=new Map(),events={},frames=[];
  const el=id=>{
    if(!nodes.has(id))nodes.set(id,{id,children:[],dataset:{},classList:{toggle(){},contains(){return false}},
      querySelector:q=>el(id+q),querySelectorAll:()=>[],addEventListener(){},setAttribute(){},
      replaceChildren(){},getContext:()=>null,getBoundingClientRect:()=>({width:0,height:0})});
    return nodes.get(id);
  };
  let time=start;
  const document={getElementById:el,querySelector:el,querySelectorAll:()=>[],hidden:false,
    addEventListener:(key,fn)=>events[key]=fn};
  const ctx=vm.createContext({document,window:{addEventListener:document.addEventListener},
    requestAnimationFrame:fn=>frames.push(fn),getComputedStyle:el=>el.style,
    Option:class{},ResizeObserver:class{observe(){}},
    Date:class extends Date{static now(){return time*1000}},setTimeout(){},clearTimeout(){}});
  for(const f of ['chart','sessions','intraday'])vm.runInContext(readFileSync(join(__dirname,'web',f+'.js'),'utf8'),ctx);
  const view=ctx.window.createMinuteView({load:url=>load(new URL(url,'https://example.invalid').searchParams,time),
    redrawList(){},redrawQuote(){},closeMenus(){},chart:{paintSoon(){}}});
  view.reset(dates.map(d=>[d.day,d.open,d.close]),7,'');
  return {el,view,open(stock){view.loading(stock);view.install(stock,[]);el('minuteTab').onclick()},
    theme(){events.dreamthemechange();for(const draw of frames.splice(0))draw()},
    date(d){el('minuteDate').value=d.day;el('minuteDate').onchange()},
    tick(stamp,hidden=false){time=stamp;document.hidden=hidden;events.visibilitychange()}};
}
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
  const ui=minuteView(query=>new Promise(done=>resolves.set(query.get('id'),done)),s.open+600);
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
