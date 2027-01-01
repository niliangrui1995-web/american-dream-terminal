// Run with Node.js. The tests use the same script that is loaded by the browser.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const code = ['chart','quotes'].map(name=>readFileSync(join(__dirname,'web',name+'.js'),'utf8')).join('\n');
const parts = new Map();
const windowListeners={};
const getElementById = (id) => {
  if (!parts.has(id)) parts.set(id, { style:{}, hidden:false, classList:{ toggle(){},add(){},remove(){} },
    setPointerCapture(){},setAttribute(k,v){this[k]=String(v)} });
  return parts.get(id);
};
const {Chart,groupSessions,periodKey,adjustedDaily,series,onlyClose,average,volume,volumeInWan} = vm.runInNewContext(
  code + '\n({Chart:DailyChart,groupSessions,periodKey,adjustedDaily,series:window.quoteView.series,onlyClose,average,volume,volumeInWan});', {
  document: { getElementById, querySelectorAll: () => [], createElement:getElementById },
  window: { asof:'2026-02-01', devicePixelRatio:1.25, addEventListener:(k,fn)=>windowListeners[k]=fn }, icon: ()=>'',
  getComputedStyle: element => element.style,
});
function sample(count, isIndex = false) {
  const series = Array.from({length:count}, (_, i) => [
    new Date(Date.UTC(2026,0,1+i)).toISOString().slice(0,10), 10, 13, 9, 12,
    isIndex ? null : (i+1)*100, 'test', false
  ]);
  const chart = Object.create(Chart.prototype);
  chart.ranges={day:1,week:36,month:60,quarter:60,year:60};
  chart.prefs = { tooltip:true };
  chart.months=1;
  chart.paintSoon = () => {};
  chart.install({ id:'demo', category:isIndex?'index':'stock', count, last:series.at(-1)[0] }, series);
  return chart;
}

test('display percentage rounds the exact decimal ratio without moving either side of a tie',()=>{
  const {change,percent,priceDelta}=vm.runInNewContext(code+'\n({change,percent,priceDelta})',{window:{}});
  for(const [before,after,pct,text]of [
    [.8,.827,3.375,'+3.38%'],[.48,.453,-5.625,'-5.63%'],[1.6,1.77,10.625,'+10.63%'],
    [2.56,2.8,9.375,'+9.38%'],[.672,.693,3.125,'+3.13%'],[8,7.89,-1.375,'-1.38%'],
    [1.6,1.61,.625,'+0.63%'],[4.8,4.77,-.625,'-0.63%'],[1.6,1.57,-1.875,'-1.88%'],
    [20,20.001,.005,'+0.01%'],[20,19.999,-.005,'-0.01%'],
    [2,2.000001,.00005,'+0.0001%'],[-2,-1.999999,.00005,'+0.0001%']
  ]){
    assert.equal(change(after,before),pct);
    assert.equal(percent(pct),text);
  }
  for(const [after,text] of [[.826999,'+3.37%'],[.827001,'+3.38%'],[.82699999,'+3.37%']])
    assert.equal(percent(change(after,.8)),text);
  assert.equal(priceDelta(2.8,2.56),.24);
  assert.equal(priceDelta(1.6,1.605),-.005);
  assert.equal(priceDelta(.00000011,.00000012),.00000011-.00000012);
  assert.equal(change(0,0),null);
  assert.equal(change(Math.fround(10.06),10.06),0);
  assert.equal(priceDelta(1e16,1e16-2),2);
});

test('成交量和导出数值统一用万股，低量保持精度，缺数不当成零', () => {
  for(const [shares,display] of [[null,'—'],[NaN,'—'],[0,'0万'],[1,'0.0001万'],[.1,'0.00001万'],
      [9999,'0.9999万'],[10000,'1.00万'],[100000000,'10,000.00万'],[14500000000,'1,450,000.00万']])
    assert.equal(volume(shares),display);
  assert.equal(volumeInWan(123456789),12345.6789);
  assert.equal(volumeInWan(null),null);
});
test('volume uses the current bar and 19 prior bars even when zoomed', () => {
  const chart = sample(40);
  assert.equal(chart.volMA.length,40);
  assert.ok(chart.volMA.slice(0,19).every(v=>v===null));
  assert.equal(chart.volMA[19],1050);
  assert.equal(chart.volMA[20],1150);
  chart.setWindow(30,10);
  assert.equal(chart.volMA[39],3050);
  assert.equal(chart.ma[5][4],12);
  assert.equal(chart.ma[10][9],12);
  assert.equal(chart.ma[20][19],12);
});
test('long moving averages use whole windows, including after very large old prices', () => {
  const chart=sample(280);
  assert.equal(chart.ma[200][198],null);
  assert.equal(chart.ma[200][199],12);
  assert.equal(chart.ma[250][248],null);
  assert.equal(chart.ma[250][249],12);
  assert.deepEqual([...average([[1e19],[1],[2],[3]],0,2)].slice(2),[1.5,2.5]);
  chart.range(120);
  assert.equal(chart.n,280);
});
test('one volume legend, a matching hover value and no fabricated short average', () => {
  const chart = sample(40);
  const describe = active => chart.describe({active,enabled:[5,10],hasVol:true,
    split:300, x:140, H:450, W:360, cursor:true, fmt:String});
  describe(19);
  assert.match(getElementById('volLegend').innerHTML,/MA20.*0\.105万/);
  assert.doesNotMatch(getElementById('volLegend').innerHTML,/MA5|MA10/);
  assert.match(getElementById('hover').innerHTML,/20日均量.*0\.105万/);
  assert.match(getElementById('hover').innerHTML,/成交量.*0\.2万/);
  describe(18);
  assert.match(getElementById('volLegend').innerHTML,/MA20.*—/);
  assert.equal(sample(40, true).volMA.length,0);
});

test('日线同前收提示只跟随当前原始连续正量记录，切周期、换证券不串用', () => {
  const chart=sample(3), note='源日线四价同前收，逐笔成交价可能不同';
  const rows=[['2026-01-28',9,11,9,10,211,'a',false],
    ['2026-01-29',10,10,10,10,1,'tencent',false],
    ['2026-01-30',10,11,10,10,100,'tencent',false]];
  const item={id:'s:AAA',securityId:'one',count:3,last:rows.at(-1)[0]};
  const source={id:item.id,securityId:item.securityId,rows};
  const hover=(i,cursor=true)=>{
    chart.describe({active:i,enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor,fmt:String});
    return getElementById('hover').innerHTML;
  };
  chart.install(item,rows,source);
  chart.conflictWarning='日线价量冲突 · 待核查';
  chart.actionWarning='含待核记录';
  assert.ok(hover(1).includes(note));
  assert.match(getElementById('flags').textContent,/日线价量冲突.*含待核记录/);
  assert.ok(!getElementById('flags').textContent.includes(note));
  chart.prefs.tooltip=false;
  hover(1);
  assert.ok(getElementById('flags').textContent.includes(note));
  chart.prefs.tooltip=true;
  assert.ok(!hover(2).includes(note));
  hover(2,false);
  assert.ok(!getElementById('flags').textContent.includes(note));
  chart.changeCycle('week');
  assert.ok(!hover(0).includes(note));
  chart.changeCycle('day');
  assert.ok(hover(1).includes(note));
  for(const changed of [{securityId:'two'},{identityIssue:'待核'},{category:'index'},
      {id:'s:BBB'},{issueStart:rows[1][0]}]){
    chart.install({...item,...changed},rows,source);
    assert.ok(!hover(1).includes(note));
  }
  chart.install(item,rows);
  assert.ok(!hover(1).includes(note));
});

test('CTA 与纽交所日线区分开盘、高低收及全天量，不把来源带到其他日期或周期',()=>{
  const chart=sample(2),source='纽交所行情开盘价，CTA 综合高低收，全天成交量按整股显示';
  const bars=[chart.dailyRows[0],['2026-01-02',20,23,20,23,2008,'cta_nyse',false]];
  const describe=(active,cursor)=>{
    chart.describe({active,enabled:[],hasVol:true,split:300,x:140,H:450,W:320,cursor,fmt:String});
    return cursor?getElementById('hover').innerHTML:getElementById('flags').textContent;
  };
  chart.install(chart.item,bars);
  assert.ok(describe(1,false).includes(source));
  assert.ok(describe(1,true).includes(source));
  assert.ok(!describe(0,true).includes(source));
  chart.changeCycle('week');
  assert.ok(!describe(0,true).includes(source));
  assert.ok(!describe(0,false).includes(source));
});

test('仅当前同证券 CTA 前收的聚合末根提示价格待核，不改动价量',()=>{
  const chart=sample(3),day='2026-02-01';
  const bars=['2025-11-20','2026-01-31',day].map(d=>[d,12,12,12,12,194,'tencent',false]);
  const item={id:'s:TEST',securityId:'one',count:3,last:day};
  const source={...item,version:7,rows:bars};
  chart.install(item,bars,source);
  const review={day,version:7,ids:new Set([item.id])};
  const hover=()=>{
    chart.legendKey='';
    chart.describe({active:chart.rows.length-1,enabled:[],hasVol:true,split:300,x:140,H:450,W:320,cursor:true,fmt:String});
    return getElementById('hover').innerHTML;
  };
  chart.priorCloseOnly=review;
  for(const cycle of ['week','month','quarter','year']){
    chart.changeCycle(cycle);
    assert.match(chart.dailyNote(chart.rows.length-1),/本期含 CTA 仅前收的源日线，价格待核/);
    assert.match(hover(),/收盘.*>12<.*涨跌幅.*>—<.*本期含 CTA 仅前收/);
    assert.doesNotMatch(hover(),/0\.00%/);
    assert.equal(chart.dailyNote(0),'');
    assert.deepEqual(chart.rows,groupSessions(bars,cycle));
    chart.priorCloseOnly=null;
    assert.equal(chart.dailyNote(chart.rows.length-1),'');
    assert.match(hover(),/0\.00%/);
    chart.priorCloseOnly=review;
  }
  chart.changeCycle('day');
  assert.match(chart.dailyNote(1),/源日线四价同前收/);
  assert.match(chart.dailyNote(2),/CTA 仅有前收/);
  assert.doesNotMatch(hover(),/0\.00%/);
  chart.install({...item,securityId:'other'},bars,source);
  assert.equal(chart.dailyNote(2),'');
});

test('同前收须使用未复权相邻日线，不跨零量、隔离区间或预览，保留原提示', () => {
  const chart=sample(3), note=/源日线四价同前收/;
  const prev=['2026-01-30',10,11,9,10,42,'a',false];
  const flat=['2026-02-01',10,10,10,10,1,'tencent',false];
  const item={id:'s:AAA',securityId:'one',count:2,last:flat[0],repairedZeroDay:flat[0]};
  const display=(rows,shown=rows,cursor=true)=>{
    chart.install(item,shown,{...item,rows});
    chart.describe({active:chart.rows.length-1,enabled:[],hasVol:true,split:300,
      x:140,H:450,W:360,cursor,fmt:String});
    return cursor?getElementById('hover').innerHTML:getElementById('flags').textContent;
  };
  const pair=[prev,flat];
  assert.match(display(pair),/零成交记录已订正.*源日线四价同前收/);
  assert.match(display(pair,pair,false),note);
  const adjust=rows=>adjustedDaily(rows,{events:[[1,.5,2]]},'forward');
  assert.match(display(pair,adjust(pair)),note);
  const split=[['2026-01-30',19,21,19,20,42,'a',false],flat];
  assert.doesNotMatch(display(split,adjust(split)),note);
  assert.doesNotMatch(display(pair,[flat]),note);
  assert.doesNotMatch(display([prev],pair),note);
  const earlier=['2026-01-29',...prev.slice(1)];
  assert.doesNotMatch(display([earlier,prev.with(5,0),flat]),note);
  assert.doesNotMatch(display([prev,flat.with(5,0)],pair),note);
  for(const invalid of [prev.with(4,10.00000001),prev.with(7,true),prev.with(1,NaN),prev.with(6,'a_eod')])
    assert.doesNotMatch(display([invalid,flat]),note);
});

const stock = Object.freeze([
  ['2025-12-29',10,13,9,12,100,'a',false],
  ['2025-12-31',12,16,8,13,200,'a',false],
  ['2026-01-02',11,14,9,10,300,'b',false],
  ['2026-01-05',10,12,8,9,100,'b',false],
  ['2026-03-31',9,11,7,8,50,'b',false],
  ['2026-04-01',8,10,6,9,10,'b',false],
].map(Object.freeze));

test('split and cash events apply to earlier daily prices before weekly aggregation', () => {
  const ledger={events:[[2,.5,2,'split'],[2,.8,1,'cash']]};
  const rows=adjustedDaily(stock,ledger,'forward');
  assert.equal(rows[0][1],4);
  assert.equal(rows[0][5],200);
  assert.equal(rows[1][5],400);
  assert.equal(rows[2][4],10);
  assert.equal(rows[2][5],300);
  const week=groupSessions(rows,'week')[0];
  assert.equal(week[1],4);
  assert.equal(week[2],14);
  assert.equal(week[3],3.2);
  assert.equal(week[4],10);
  assert.equal(week[5],900);
  const back=series(stock,ledger,'backward');
  assert.ok(Math.abs(back[0][1]-stock[0][1])<1e-12);
  assert.ok(Math.abs(back[2][4]-25)<1e-12);
  assert.equal(back[1][5],rows[1][5]);
  assert.equal(stock[1][5],200);
  assert.equal(adjustedDaily(stock,ledger,'source'),stock);
  assert.equal(adjustedDaily(stock,{events:[]},'forward'),stock);
});
test('后复权以第一根可用成交为基准，连续拆合股和分红仍按原序列定位',()=>{
  const ledger={events:[[1,.5,2,'split'],[2,2,.5,'split'],[3,.8,1,'cash']]};
  const zero=stock.map((bar,i)=>i?bar:[...bar.slice(0,5),0,...bar.slice(6)]);
  const full=series(stock,ledger,'backward');
  const trimmed=series(stock,{...ledger,usableFrom:stock[1][0]},'backward');
  const held=series(stock,{...ledger,blocked:[[stock[1][0],'核实中']]},'backward');
  assert.equal(full[0][4],stock[0][4]);
  assert.equal(trimmed[0][4],stock[1][4]);
  assert.equal(trimmed[1][4],5);
  assert.equal(trimmed[2][4],5.625);
  assert.deepEqual(held,trimmed);
  assert.deepEqual(series(zero,ledger,'backward').slice(1),trimmed);
  assert.deepEqual(series(stock,ledger,'source'),stock);
  assert.throws(()=>adjustedDaily(stock,ledger,'backward'),/前复权/);
});
test('invalid adjustment offsets and nonfinite factors cannot produce candles', () => {
  for(const args of [[0,1,1],[6,1,1],[1,Infinity,1],[2,-1,1],[1,1,0],[1.2,1,1]]){
    assert.throws(()=>adjustedDaily(stock,{events:[args]},'forward'));
  }
});
test('a close-only index observation stays marked in aggregated periods', () => {
  const mixed=stock.slice(0,3).map(r=>[...r.slice(0,5),null,'feed',false]);
  mixed[1][6]='official_eod';
  assert.ok(onlyClose(mixed[1]));
  const week=groupSessions(mixed,'week')[0];
  assert.ok(onlyClose(week));
  assert.equal(week[4],10);
  assert.equal(week[5],null);
});

test('weekly bars use US trading dates, including the holiday week across New Year', () => {
  assert.equal(periodKey('2026-01-02','week'),'2025-12-29');
  const weeks=groupSessions(stock,'week');
  assert.equal(weeks.length,3);
  assert.deepEqual([...weeks[0]],['2026-01-02',10,16,8,10,600,'mixed',false,'2025-12-29',3]);
  assert.deepEqual([...weeks[2]],['2026-04-01',9,11,6,9,60,'b',false,'2026-03-31',2]);
  assert.equal(groupSessions(stock,'day'),stock);
});
test('calendar months, quarters and years keep partial periods and skip empty periods', () => {
  const months=groupSessions(stock,'month');
  assert.equal(months.length,4);
  assert.equal(months[2][8],'2026-03-31');
  const quarters=groupSessions(stock,'quarter');
  assert.equal(quarters.length,3);
  assert.deepEqual([...quarters[1]],['2026-03-31',11,14,7,8,450,'b',false,'2026-01-02',3]);
  assert.equal(quarters[2][9],1);
  const years=groupSessions(stock,'year');
  assert.equal(years.length,2);
  assert.deepEqual([...years[1]],['2026-04-01',11,14,6,9,460,'b',false,'2026-01-02',4]);
  assert.equal(groupSessions(stock.slice(2),'year')[0][8],'2026-01-02');
});
test('index review flags survive aggregation and stock zero-volume flags describe the whole period', () => {
  const idx=stock.slice(0,2).map((r,i)=>[...r.slice(0,5),null,'index',i===0]);
  const bar=groupSessions(idx,'month')[0];
  assert.equal(bar[5],null);
  assert.equal(bar[7],true);
  const zero=[...stock[0].slice(0,5),0,'a',true];
  assert.equal(groupSessions([zero],'month')[0][7],true);
  assert.equal(groupSessions([zero,stock[1]],'month')[0][7],false);
});
test('zero volume placeholders are not rendered as trades or counted in price averages', () => {
  const chart=sample(7);
  const blank=['2025-12-30',500,500,500,500,0,'feed',true];
  chart.install(chart.item,[stock[0],blank,...stock.slice(1)]);
  assert.equal(chart.omitted,1);
  assert.equal(chart.rows.length,6);
  assert.equal(chart.ma[5][4],(12+13+10+9+8)/5);
  chart.changeCycle('month');
  assert.equal(chart.rows[0][2],16);
  chart.install(chart.item,[blank]);
  assert.equal(chart.rows.length,0);
  assert.equal(chart.n,0);
});
test('changing scale recomputes MAs from full bars and restores the unmodified daily history', () => {
  const chart=sample(730),daily=chart.rows;
  assert.equal(chart.changeCycle('week'),true);
  const twenty=chart.rows.slice(0,20).reduce((sum,r)=>sum+r[5],0)/20;
  assert.equal(chart.volMA[18],null);
  assert.equal(chart.volMA[19],twenty);
  chart.range(3);
  assert.equal(chart.volMA[19],twenty);
  chart.describe({active:19,enabled:[5,10],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String});
  assert.match(getElementById('hover').innerHTML,/20周均量/);
  chart.changeCycle('month');
  assert.equal(chart.rows.length,24);
  chart.changeCycle('quarter');
  assert.equal(chart.rows.length,8);
  assert.ok(chart.volMA.every(v=>v===null));
  chart.changeCycle('year');
  assert.equal(chart.rows.length,2);
  assert.equal(chart.n,2);
  assert.equal(chart.changeCycle('invalid'),false);
  chart.changeCycle('week');
  assert.equal(chart.months,3);
  chart.changeCycle('day');
  assert.equal(chart.rows,daily);
  assert.equal(chart.volMA[19],1050);
});
test('a new trading day updates an open period exactly once, then starts a new period', () => {
  const chart=sample(1);
  chart.changeCycle('quarter');
  for(const n of [4,5,5,6]){
    chart.install({...chart.item,count:n,last:stock[n-1][0]},stock.slice(0,n));
    assert.equal(chart.rows.length,n===6?3:2);
    assert.equal(chart.rows[1][5],n===4?400:450);
    assert.equal(chart.rows.at(-1)[0],stock[n-1][0]);
  }
});

// Record real draw calls without a browser or a native graphics dependency.
function plot(width=1000,height=410,isIndex=false){
  parts.clear();
  const chart=sample(90,isIndex);
  Object.assign(chart.prefs,{ma:[5,10,20],volume:true,grid:true,extremes:true});
  const box={width,height,left:0,top:0};
  const palette={'--up':'#ff625f','--down':'#2bc39d'};
  const events={},text=[],rects=[],chips=[],strokes=[];
  chart.canvas={
    getBoundingClientRect:()=>box,style:{getPropertyValue:key=>palette[key]},
    addEventListener:(name,fn)=>events[name]=fn,setPointerCapture(){}
  };
  chart.ctx={
    setTransform(){},setLineDash(){},beginPath(){},moveTo(){},lineTo(){},stroke(){strokes.push(this.strokeStyle)},
    fill(){},arc(){},rect(){},clip(){},save(){},restore(){},clearRect(){},
    measureText:s=>({width:s.length*7}),
    fillText(s,x,y){text.push({s,x,y})},
    fillRect(x,y,w,h){rects.push({x,y,w,h,color:this.fillStyle})},
    roundRect(x,y,w,h){chips.push({x,y,w,h,color:this.fillStyle})}
  };
  chart.contacts=new Map();
  chart.bind();
  function paint(){
    text.length=rects.length=chips.length=strokes.length=0;
    chart.draw();
    return chart.lastLayout;
  }
  return {chart,box,palette,events,text,rects,chips,strokes,paint};
}

test('only a dated missing trade breaks the price and volume lines without changing the averages',()=>{
  const {chart,paint}=plot();
  const rows=chart.rows.slice(),gap=rows.splice(70,1)[0][0];
  const item={...chart.item,id:'s:QA',securityId:'new',count:rows.length};
  const starts=[];
  chart.ctx.moveTo=function(){if([1.45,1.8].includes(this.lineWidth))starts.push(this.lineWidth)};
  function draw(extra={},source=item){
    chart.install({...item,...extra},rows,{...source,rows});
    starts.length=0;paint();
    return [starts.filter(w=>w===1.45).length,starts.filter(w=>w===1.8).length];
  }
  assert.deepEqual(draw(),[3,1]);
  const samples=JSON.stringify([chart.ma[5],chart.volMA]);
  assert.deepEqual(draw({missingTradeDays:[gap]}),[6,2]);
  assert.equal(JSON.stringify([chart.ma[5],chart.volMA]),samples);
  assert.deepEqual(draw({missingTradeDays:[gap]},{...item,securityId:'old'}),[3,1]);
  assert.deepEqual(draw({priorCloseDays:[gap]}),[3,1]);
  assert.deepEqual(draw(),[3,1]);
});

test('a trading price guide never changes archived candles, moving averages, volume or older windows',()=>{
  const {chart,paint,text}=plot();
  const q={id:chart.item.id,day:'2026-04-01',price:16.75,ref:12,live:true};
  const before=JSON.stringify([chart.rows,chart.ma[20],chart.volMA]);
  chart.markMarket(q,'forward');
  assert.equal(paint().close,'12.00');
  assert.ok(text.some(p=>p.s==='盘中 16.75'));
  assert.match(getElementById('volLegend').innerHTML,/03\/31成交量|03\/31 成交量/);
  chart.setWindow(0,20);paint();
  assert.ok(!text.some(p=>p.s.startsWith('盘中')));
  assert.equal(JSON.stringify([chart.rows,chart.ma[20],chart.volMA]),before);
  chart.setWindow(70,20);
  chart.markMarket({...q,live:false,label:'快照'},'source');paint();
  assert.ok(text.some(p=>p.s==='快照 16.75'));
  chart.markMarket({...q,live:false,delayed:true},'forward');paint();
  assert.ok(text.some(p=>p.s==='延迟 16.75'));
  for(const [tick,mode] of [[q,'backward'],[{...q,ref:11},'forward'],[{...q,id:'other'},'source'],
    [{...q,day:chart.item.last},'source'],[{...q,refDay:'2026-03-30'},'source'],
    [{...q,live:false,label:'末次'},'source'],[null,'source']]){
    chart.markMarket(q,'source');chart.markMarket(tick,mode);paint();
    assert.equal(chart.marketMarker,null);
    assert.ok(!text.some(p=>p.s.includes('16.75')));
  }
  chart.markMarket(q,'source');
  chart.changeCycle('week');paint();
  assert.equal(chart.marketMarker,null);
  assert.ok(!text.some(p=>p.s.startsWith('盘中')));
});

test('the price guide above a preview requires a matching live reference day, close and listing',()=>{
  const {chart}=plot();
  const last=chart.rows.at(-1);
  Object.assign(chart.item,{securityId:'same',previewRow:last,quoteDay:last[0]});
  const q={id:chart.item.id,securityId:'same',day:'2026-04-01',price:16.75,ref:last[4],refDay:last[0],live:true};
  for(const wrong of [{refDay:undefined},{refDay:'2026-03-30'},{securityId:'old'},{ref:10}]){
    chart.markMarket(q,'forward');
    assert.equal(chart.marketMarker?.price,q.price);
    chart.markMarket({...q,...wrong},'forward');
    assert.equal(chart.marketMarker,null);
  }
});

test('only an exact daily session shows the verified path, scores and verification time',()=>{
  const {chart,paint,palette,rects}=plot();
  const hover=getElementById('hover'),day=chart.rows[83][0];
  chart.signals=new Map([[day,[2,999,null,967,1798460000,'verified']]]);
  palette['--signal2']='#987abc';
  chart.pointer={index:83,y:null};paint();
  assert.match(hover.innerHTML,/趋势股 · 终核.*RPS 50.*99.9.*RPS 120.*—.*RPS 250.*96.7.*核验于/);
  const dot=rects.find(r=>r.color==='#987abc');
  assert.ok(dot&&Math.abs(dot.x+dot.w/2-(chart.geom.left+(83-chart.start+.5)*chart.geom.step))<.001);
  chart.pointer={index:82,y:null};paint();assert.doesNotMatch(hover.innerHTML,/终核/);
  chart.changeCycle('week');chart.pointer={index:chart.rows.length-1,y:null};paint();
  assert.doesNotMatch(hover.innerHTML,/终核/);
  assert.equal(rects.some(r=>r.color==='#987abc'),false);
  chart.install({id:'s:OTHER',securityId:'other'},chart.dailyRows);
  assert.equal(chart.signals,null);
});

test('old untyped signals and invalid timestamps keep their path and scores without inventing a time',()=>{
  const chart=sample(40),hover=getElementById('hover'),day=chart.rows[19][0];
  for(const tail of [[1798460000],[1798460000,'<img>'],[Number.MAX_SAFE_INTEGER,'archive'],
      [8640000000001,'generated'],['1798460000','verified'],[0,'verified'],[-5,'archive'],[3.5,'generated']]){
    chart.signals=new Map([[day,[3,999,null,967,...tail]]]);
    chart.legendKey='';
    chart.describe({active:19,enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String});
    assert.match(hover.innerHTML,/双强股 · 终核.*RPS 50.*99\.9.*RPS 250.*96\.7/);
    assert.doesNotMatch(hover.innerHTML,/核验于|档案时间|生成于|<img>|Invalid Date/);
  }
});

test('theme change repaints candles, both MA20 lines and cursor without losing the active bar',()=>{
  const {chart,palette,rects,strokes,chips,paint}=plot();
  const pointer=chart.pointer={index:83,y:null},start=chart.start;
  chart.paintSoon=paint;
  for(const [paper,red,ma20,chip] of [['#fffefa','#c93432','#7542ab','#344557'],['#101318','#ff625f','#c5a0fa','#394553']]){
    Object.assign(palette,{'--plot':paper,'--up':red,'--ma20':ma20,'--cursor-bg':chip});
    windowListeners.dreamthemechange();
    assert.equal(rects[0].color,paper);
    assert.equal(rects[1].color,red);
    assert.equal(strokes.filter(c=>c===ma20).length,2);
    assert.ok(chips.some(c=>c.color===chip));
    for(const id of ['maLegend','volLegend'])assert.match(getElementById(id).innerHTML,/var\(--ma20\)/);
    assert.equal(chart.pointer,pointer);assert.equal(chart.start,start);
  }
});

test('desktop price panel grows for every cycle, preserving volume, labels and date axis',()=>{
  const {chart,box,paint}=plot(1100,485);
  const handle=getElementById('chartDivider');
  for(const cycle of ['day','week','month','quarter','year']){
    chart.changeCycle(cycle);
    for(const h of [485,535,655,803]){
      box.height=h;
      const {split,vTop}=paint();
      assert.equal(split,Math.round(.82*(h-28)));
      assert.ok(split>Math.round(.735*(h-28)));
      assert.ok(vTop>=split+20&&h-28-vTop>=54);
      assert.equal(handle.hidden,false);
      assert.equal(handle['aria-valuenow'],'82');
    }
  }
  chart.prefs.volume=false;
  assert.equal(paint().split,box.height-28);
  assert.equal(handle.hidden,true);
  chart.prefs.volume=true;box.height=200;
  assert.ok(paint().vTop<=box.height-40);
  box.height=199;paint();assert.equal(handle.hidden,true);
  box.height=485;assert.equal(paint().split,375);
  chart.install(chart.item,[]);assert.equal(handle.hidden,true);
});

test('divider drag, keyboard and reset change only the height, with sensible limits on resize',()=>{
  const {chart,box,paint}=plot(900,528);
  const divider=getElementById('chartDivider');
  const {split}=paint(),rows=chart.rows,n=chart.n,start=chart.start;
  const e={pointerId:2,button:0,clientY:split+100};
  const saved=[];chart.saveLayout=()=>saved.push(chart.prefs.priceShare);
  divider.onpointerdown(e);
  divider.onpointermove({...e,clientY:e.clientY-40});
  assert.equal(paint().split,split-40);
  divider.onpointerup({...e,type:'pointerup'});
  assert.deepEqual(saved,[74]);
  divider.onpointerdown(e);
  divider.onpointermove({...e,clientY:e.clientY+500});
  assert.ok(paint().split<=500-64);
  divider.onpointercancel({...e,type:'pointercancel'});
  assert.equal(paint().split,370);
  assert.deepEqual(saved,[74]);
  const change=key=>{
    let stopped=false;
    divider.onkeydown({key,preventDefault(){},stopPropagation(){stopped=true}});
    assert.ok(stopped);return paint().split;
  };
  assert.equal(change('ArrowDown'),375);
  assert.equal(change('ArrowUp'),370);
  assert.equal(change('Home'),300);
  assert.equal(change('End'),435);
  box.height=300;assert.ok(paint().split<=272-64);
  box.height=528;assert.equal(paint().split,435);
  divider.ondblclick();assert.equal(paint().split,410);
  assert.equal(saved.at(-1),82);
  assert.equal(chart.rows,rows);assert.equal(chart.start,start);assert.equal(chart.n,n);
});

test('fractional display scaling keeps candles and volume pixel-aligned in either palette',()=>{
  const {chart,palette,rects,chips,paint}=plot();
  getElementById('maLegend').offsetHeight=42;
  const {top,split,d}=paint();
  assert.ok(top>=48);
  const [v,wick,body]=rects.slice(1,4);
  assert.ok(v.y>split&&wick.y>=top&&body.y>=top);
  assert.equal(v.x,body.x);
  assert.equal(v.w,body.w);
  for(const bar of [v,wick,body]){
    assert.equal(bar.color,palette['--up']);
    for(const px of [bar.x,bar.y,bar.w,bar.h])assert.ok(Math.abs(px*d-Math.round(px*d))<1e-8);
  }
  [palette['--up'],palette['--down']]=[palette['--down'],palette['--up']];
  paint();
  assert.equal(rects[1].color,palette['--up']);
  assert.equal(chips[0].color,palette['--up']);
  // A flat candle below the preceding close must not get a rising price tag.
  chart.rows.at(-1)[4]=10;
  paint();
  assert.equal(rects.at(-1).color,palette['--down']);
  assert.equal(chips[0].color,palette['--down']);
});

test('crosshair labels clear overlapping ticks, the last close and the edge of the time axis',()=>{
  const {chart,box,chips,text,paint}=plot(850,410);
  chart.conflictWarning='日线价量冲突 · 待核查';
  chart.actionWarning='复权数据未就绪';
  chart.pointer={index:89,y:null};
  const {right,vTop}=paint();
  const [date,price]=chips;
  assert.equal(chips.length,2);
  assert.ok(date.x+date.w<=right&&price.x>=right);
  const overlapping=text.filter(t=>t.x>=right&&Math.abs(t.y-price.y-10.5)<18);
  assert.deepEqual(overlapping.map(t=>t.s),['12.00']);
  assert.deepEqual(text.filter(t=>t.y>box.height-24&&t.x>=date.x-10).map(t=>t.s),[chart.rows.at(-1)[0]]);
  assert.match(getElementById('flags').title,/价量冲突.*复权数据未就绪/);
  chart.pointer={x:chart.geom.left,y:vTop};
  paint();
  assert.equal(text.at(-1).s,'0.9万');
  assert.match(getElementById('hover').innerHTML,/20日均量/);
  chart.install(chart.item,[]);
  assert.equal(getElementById('hover').hidden,true);
  assert.equal(getElementById('flags').title,'');
});

test('drag, zoom and keyboard navigation stay on the selected session across resizes',()=>{
  const {chart,box,events,paint,text}=plot();
  paint();
  const {step,left}=chart.geom,origin=chart.start;
  const p={pointerId:1,button:0,clientX:left+step*5.5,clientY:140};
  events.pointerdown(p);
  events.pointermove({...p,clientX:p.clientX+step*3});
  events.pointerup(p);
  assert.equal(chart.start,origin-3);
  assert.equal(chart.pointer,null);
  const n=chart.n;
  events.wheel({...p,deltaX:0,deltaY:-25,preventDefault(){}});
  paint();
  assert.ok(chart.n<n);
  const active=chart.hit(p.clientX);
  events.keydown({key:'ArrowRight',preventDefault(){}});
  box.width=1360;
  paint();
  assert.equal(text.at(-2).s,chart.rows[active+1][0]);
  events.keydown({key:'ArrowLeft',preventDefault(){}});
  paint();
  assert.equal(text.at(-2).s,chart.rows[active][0]);
  events.keydown({key:'ArrowDown',preventDefault(){assert.fail('reserved for the watchlist')}});
  events.dblclick();
  assert.equal(chart.start,origin);
  assert.equal(chart.n,n);
});

test('index chart keeps the close-only warning and omits every volume overlay',()=>{
  const {chart,rects,paint}=plot(840,392,true);
  chart.rows.at(-1)[6]='official_eod';
  chart.pointer={index:89,y:null};
  const {split,H}=paint();
  assert.match(getElementById('flags').title,/仅收盘/);
  assert.match(getElementById('hover').innerHTML,/仅收盘点位/);
  assert.doesNotMatch(getElementById('hover').innerHTML,/成交量|均量/);
  assert.equal(split,H-28);
  assert.equal(rects.length,1+2*(chart.n-1));
});

test('PNG keeps the selected adjustment, conflict warning and the native chart pixels',()=>{
  const {chart,palette}=plot();
  Object.assign(palette,{'--plot':'#fffefa','--main':'#192632'});
  chart.item.symbol='TEST';
  chart.pointer={index:89,y:null};
  chart.conflictWarning='日线价量冲突 · 待核查';
  getElementById('basis').selectedOptions=[{textContent:'前复权'}];
  for(const id of ['maLegend','volLegend'])getElementById(id).children=[];
  const labels=[],images=[];
  const ctx={
    fillRect(){assert.equal(this.fillStyle,palette['--plot'])},scale(){},
    fillText(s){if(!labels.length)assert.equal(this.fillStyle,palette['--main']);labels.push(s)},
    drawImage(...args){images.push(args)}
  };
  const copy=getElementById('canvas');
  copy.getContext=()=>ctx;
  copy.toBlob=fn=>fn(null);
  chart.save();
  assert.equal(getElementById('hover').hidden,true);
  assert.match(labels.join(' '),/TEST.*12\.00 USD.*前复权.*价量冲突/);
  assert.deepEqual(images,[[chart.canvas,0,copy.height-chart.canvas.height]]);
  assert.equal(copy.width,chart.canvas.width);
});
