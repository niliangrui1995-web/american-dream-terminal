// Run with Node.js. The tests use the same script that is loaded by the browser.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const code = readFileSync(join(__dirname, 'web', 'chart.js'), 'utf8');
const parts = new Map();
const getElementById = (id) => {
  if (!parts.has(id)) parts.set(id, { style:{}, classList:{ toggle() {} } });
  return parts.get(id);
};
const {Chart,groupSessions,periodKey,adjustedDaily,onlyClose,average} = vm.runInNewContext(
  code + '\n({Chart:DailyChart,groupSessions,periodKey,adjustedDaily,onlyClose,average});', {
  document: { getElementById, querySelectorAll: () => [] },
  window: { asof: '2026-02-01' }, icon: ()=>'',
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
  assert.match(getElementById('volLegend').innerHTML,/MA20.*1,050/);
  assert.doesNotMatch(getElementById('volLegend').innerHTML,/MA5|MA10/);
  assert.match(getElementById('hover').innerHTML,/20日均量.*1,050/);
  describe(18);
  assert.match(getElementById('volLegend').innerHTML,/MA20.*—/);
  assert.equal(sample(40, true).volMA.length,0);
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
  const back=adjustedDaily(stock,ledger,'backward');
  assert.equal(back[0][1],stock[0][1]);
  assert.equal(back[2][4],25);
  assert.equal(back[1][5],rows[1][5]);
  assert.equal(stock[1][5],200);
  assert.equal(adjustedDaily(stock,ledger,'source'),stock);
  assert.equal(adjustedDaily(stock,{events:[]},'forward'),stock);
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
