'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
global.window={};
require('./web/valuation.js');
const {history,estimate,text,validate,create}=window.valuationView;
const day='2026-12-24';
const stock={id:'s:AAPL',symbol:'AAPL',securityId:'current',category:'equity_candidate',
  issuerCik:320193,exchange:'Nasdaq',quoteDay:day,last:day,close:345.67};
const ledger={id:stock.id,securityId:stock.securityId,through:day,events:[]};
const kinds={Q1:'003',Q2:'008',Q3:'006',Q4:'007',Q6:'002',Q9:'004',FY:'001'};
function row(period,start,end,eps,published=null,income=null,code='AAPL.O',org='10130187'){
  return [org,code,'USD',period,kinds[period.split('/')[1]],start,end,eps,income,published];
}
const apple=[
  row('2026/Q1','2025-09-28','2025-12-27',2.84,'2026-01-30'),
  row('2026/Q2','2025-12-28','2026-03-28',2.01,'2026-05-01'),
  row('2026/Q3','2026-03-29','2026-06-27',2.02,'2026-07-31'),
  row('2026/Q4','2026-06-28','2026-09-26',2.10,'2026-11-02'),
  row('2026/FY','2025-09-28','2026-09-26',8.98,'2026-11-03'),
  row('2026/Q9','2025-09-28','2026-06-27',6.88,'2026-07-31')
];
const projection=[['Dec 2026',2.94,10],['Mar 2027',2.14,8],['Jun 2027',2.10,8],
  ['Sep 2027',2.2,8],['Dec 2027',3.15,5]];
const reply=(item,feed,rows)=>({id:item.id,securityId:item.securityId,version:11,
  cloudRevision:'a',feed,series:{symbol:item.symbol,rows}});
const report=(rows,t=stock,d=day,book=ledger)=>history(rows,t,d,book);

test('the four quarterly and fiscal year EPS differ, regardless of row order',()=>{
  const [ttm,fiscal]=report(apple.toReversed());
  assert.equal(ttm.eps,8.97);
  assert.equal(fiscal.eps,8.98);
  assert.deepEqual(ttm.series,[2.84,2.01,2.02,2.10]);
  assert.equal(fiscal.fiscal,2026);
  assert.equal(ttm.period,'2025-09-28 至 2026-09-26');
  assert.equal(text(ttm,345.67),'38.54');
  assert.equal(text(fiscal,345.67),'38.49');
  assert.equal(report(apple.slice(0,4))[0].eps,8.97);
  assert.equal(report(apple.slice(0,4))[1].eps,undefined);
  assert.equal(report(apple.slice(1))[0].eps,undefined);
  assert.equal(report(apple.slice(1))[1].eps,8.98);
});
test('suspect Q4 denominators never enter TTM or a displayed quarter series',()=>{
  const rows=[
    row('2027/Q2','2026-08-02','2026-10-31',.25,'2026-12-09',12827),
    row('2027/Q1','2026-05-01','2026-08-01',-.10,'2026-09-09',-5066),
    row('2026/Q4','2026-02-01','2026-04-30',-.4909,'2026-06-29',-24098),
    row('2026/Q3','2025-11-02','2026-01-31',-3.15,'2026-03-10',-156551),
    row('2026/FY','2025-05-01','2026-04-30',-5.4,'2026-06-29',-265122),
    row('2027/Q6','2026-05-01','2026-10-31',.15,'2026-12-09',7761),
    row('2026/Q6','2025-05-01','2025-11-01',-1.75,'2025-12-09',-84473)
  ];
  const [ttm,fy]=report(rows);
  assert.equal(ttm.eps,undefined);
  assert.equal(ttm.series,undefined);
  assert.equal(text(ttm,100),'亏损');
  assert.match(ttm.reason,/全年股数/);
  assert.equal(ttm.period,'2025-11-02 至 2026-10-31');
  assert.equal(fy.eps,-5.4);
  for(const [i,k,v] of [[4,8,null],[6,8,null],[5,2,'EUR'],[5,8,400000],[6,6,'2025-10-31']]){
    const invalid=structuredClone(rows); invalid[i][k]=v;
    assert.equal(text(report(invalid)[0],100),'—');
  }
  for(const i of [4,5,6])assert.equal(text(report(rows.toSpliced(i,1))[0],100),'—');
  rows[2][7]=1.25;
  assert.equal(report(rows)[0].eps,-1.75);
});
test('Q4 with matching denominator and announcement is held independently of FY earnings',()=>{
  const rows=structuredClone(apple);
  rows[3][8]=210; rows[4][8]=898;
  assert.equal(report(rows)[0].eps,8.97); // distinct announcement dates
  rows[3][9]=rows[4][9];
  assert.equal(text(report(rows)[0],100),'—');
  assert.equal(report(rows)[1].eps,8.98);
  rows[4][7]=-8.98; rows[4][8]=-898;
  assert.equal(text(report(rows)[0],100),'亏损');
  rows[4][8]=898;
  rows[3][7]=2.1088;
  assert.equal(text(report(rows)[0],100),'—');
});
test('broken quarters, wrong share class, reused symbol, stale and future reports remain unavailable',()=>{
  for(const [index,val] of [[0,'9'],[1,'MSFT.O'],[1,'AAPL.N'],[2,'EUR'],[3,'2024/Q1'],
    [4,'001'],[5,'2025-11-31'],[6,'2025-12-26'],[7,NaN],[7,null],[7,'1.6'],[9,'2027-02-14']]){
    const rows=structuredClone(apple);
    rows[0][index]=val;
    assert.equal(text(report(rows)[0],stock.close),'—',String(val));
  }
  for(const rows of [[],null,[...apple,apple[1]],Array(25).fill(apple[0]),[{}]])
    assert.ok(report(rows).every(r=>r.reason));
  assert.ok(report(apple,{...stock,issueStart:'2026-12-01'}).every(r=>r.reason));
  assert.ok(report(apple,stock,'2028-04-01').every(r=>r.reason));
  assert.ok(report(apple,stock,'2026-09-26').every(r=>r.reason));
  for(const changes of [{blocked:[['2026-12-01','unverified']]},{through:'2026-12-23'}])
    assert.ok(report(apple,stock,day,{...ledger,...changes}).every(r=>r.reason));
});
test('successive fiscal years and restatements use the actual split factor, never dividends',()=>{
  const rows=[
    row('2027/Q1','2026-07-01','2026-09-30',1.18,'2026-10-29',1548588000),
    row('2026/Q4','2026-04-01','2026-06-30',1.04,'2026-10-28',1352000000),
    row('2026/Q3','2026-01-01','2026-03-31',9.12,'2026-04-30',1185600000),
    row('2026/Q2','2025-10-01','2025-12-31',8.68,'2026-01-30',1128400000),
    row('2026/FY','2025-07-01','2026-06-30',3.66,'2026-08-06',4758000000)
  ].map(r=>{r[1]='KLAC.O';return r});
  const t={...stock,symbol:'KLAC',issuerCik:319201};
  const book={...ledger,events:[[123,1,1,'split','2026-06-12',.1],[456,.97,1,'cash','2026-10-01',3]]};
  const [ttm,fy]=report(rows,t,day,book);
  assert.equal(ttm.eps,4);
  assert.equal(ttm.split,true);
  assert.equal(fy.eps,3.66);
  assert.equal(text(ttm,138.60),'34.65');
  rows[2][9]='2026-10-29';
  assert.equal(report(rows,t,day,book)[0].eps,undefined); // post-split date but old share unit
  rows[2][7]=.91;
  assert.ok(Math.abs(report(rows,t,day,book)[0].eps-3.998)<1e-9);
  for(const notice of [null,'2026-06-12']){
    rows[2][9]=notice;
    assert.equal(report(rows,t,day,book)[0].eps,undefined);
  }
});
test('earnings use a complete split history even on a three-bar chart',()=>{
  const rows=[row('2026/FY','2025-07-01','2026-06-30',10,'2026-08-01',1000)];
  const short={...ledger,first:'2026-12-22',earningsFrom:'2020-01-01',earningsSplits:[['2026-10-01',.5]]};
  const long={...short,first:'2026-01-02',
    events:[[5,.5,2,'split','2026-10-01',.5]]};
  for(const book of [short,long]){
    const fy=report(rows,stock,day,book)[1];
    assert.equal(fy.eps,5);
    assert.equal(text(fy,100),'20.00');
  }
  for(const changes of [{earningsSplits:undefined},{earningsSplits:[['2026-10-01',-1]]},
    {earningsFrom:undefined},{earningsFrom:'2026-12-22'},{securityId:'other'},
    {usableFrom:'9999-12-31'},{earningsFrom:'9999-12-31'},
    {earningsSplits:[['2026-10-01',.5],['2026-10-01',.5]]},{earningsSplits:null}]){
    assert.equal(report(rows,stock,day,{...short,...changes})[1].eps,undefined);
  }
  assert.equal(report(rows,stock,day,{...long,earningsSplits:[]})[1].eps,undefined);
  assert.equal(report(rows,stock,day,{...short,earningsSplits:[]})[1].eps,10);
  assert.equal(report(rows,{...stock,issueStart:'2026-07-05'},day,short)[1].eps,undefined);
});
test('limited earnings coverage alone does not imply a split',()=>{
  const book={...ledger,earningsFrom:'2026-01-01',earningsSplits:[]};
  for(const source of [book,{...ledger,first:book.earningsFrom},{...book,earningsSplits:[['2026-01-30',.5]]}]){
    const [ttm,fy]=report(apple,stock,day,source);
    assert.match(ttm.reason,/未覆盖/);
    assert.doesNotMatch(ttm.reason,/拆股/);
    assert.equal(text(ttm,stock.close),'—');
    assert.equal(fy.eps,8.98);
  }
  for(const value of report(apple,stock,day,{...book,earningsFrom:'2026-10-01'})){
    assert.match(value.reason,/未覆盖/);
    assert.doesNotMatch(value.reason,/拆股/);
    assert.equal(value.eps,undefined);
  }
  assert.deepEqual(report(apple,stock,day,{...book,earningsFrom:'2025-12-27'}),report(apple));
});
test('only covered periods with a real split can report unresolved split units',()=>{
  const book={...ledger,earningsFrom:'2025-01-01',earningsSplits:[['2026-11-03',.5]]};
  const [ttm,fy]=report(apple,stock,day,book);
  assert.equal(ttm.eps,8.97/2);
  assert.match(fy.reason,/拆股/);
  assert.doesNotMatch(fy.reason,/未覆盖/);
  assert.equal(fy.eps,undefined);
  const mixed={...book,earningsFrom:'2026-01-01',earningsSplits:[['2026-05-01',.5]]};
  const [quarters,annual]=report(apple,stock,day,mixed);
  assert.match(quarters.reason,/未覆盖/);
  assert.match(quarters.reason,/拆股/);
  assert.equal(quarters.eps,undefined);
  assert.equal(annual.eps,8.98);
  const large=report([row('2026/FY','2025-09-28','2026-09-26',1e7)])[1];
  assert.equal(large.eps,undefined);
  assert.doesNotMatch(large.reason,/拆股/);
});
test('ambiguous or silently restated EPS cannot have a second split applied',()=>{
  const book={...ledger,first:'2026-12-22',earningsFrom:'2020-01-01',earningsSplits:[['2026-08-15',.5]]};
  const fy=(eps,income,actions=book.earningsSplits)=>report([
    row('2026/FY','2025-07-01','2026-06-30',eps,'2026-08-01',1000),
    row('2027/Q1','2026-07-01','2026-09-30',2,'2026-11-01',income)
  ],stock,day,{...book,earningsSplits:actions})[1];
  assert.match(fy(5,400).reason,/口径/);
  assert.equal(fy(10,400).eps,5);
  assert.match(fy(10,240,[['2026-07-15',1/1.2]]).reason,/口径/);
  const two=[['2026-09-15',.5],['2026-07-15',.5]];
  assert.equal(fy(5,800,two).eps,2.5);
  assert.match(fy(10,800,two).reason,/口径/);
  const rows=[row('2026/FY','2025-04-01','2026-03-31',5,'2026-08-01',1000),
    row('2027/Q2','2026-07-01','2026-09-30',2,'2026-11-01',400),
    row('2027/Q6','2026-04-01','2026-09-30',4,'2026-11-01',600)];
  for(const batch of [rows,rows.toReversed()]){
    const fixed=report(batch,stock,day,{...book,earningsSplits:[['2026-07-15',.5]]})[1];
    assert.match(fixed.reason,/口径/);
  }
});
test('equivalent earnings are expressed in the correct Berkshire class for every quarter',()=>{
  for(const symbol of ['BRK.A','BRK.B']){
    const item={...stock,symbol,exchange:'NYSE',issuerCik:1067983};
    const rows=[
      row('2026/Q3','2026-07-01','2026-09-30',15502),
      row('2026/Q2','2026-04-01','2026-06-30',17868),
      row('2026/Q1','2026-01-01','2026-03-31',7027),
      row('2025/Q4','2025-10-01','2025-12-31',13349.1121),
      row('2025/FY','2025-01-01','2025-12-31',46563)
    ].map(r=>{r[0]='10088434';r[1]=symbol.replace('.','_')+'.N';return r});
    const result=report(rows,item);
    assert.deepEqual(result.map(x=>x.eps),symbol==='BRK.A'?[53746,46563]:[35.82,31.04]);
    assert.equal(text(result[0],symbol==='BRK.A'?882000:587.84),'16.41');
    assert.ok(result.every(x=>x.equivalent));
    assert.ok(report(rows,{...item,issuerCik:99}).every(x=>x.reason));
  }
});
test('loss signs, zero denominators, unsupported depositary and non-dollar reports are distinct',()=>{
  const rows=[
    row('2026/Q3','2026-07-01','2026-09-30',-11),
    row('2026/Q9','2026-01-01','2026-09-30',-50,null,-104039),
    row('2025/Q4','2025-10-01','2025-12-31',-9,null,-16858),
    row('2025/FY','2025-01-01','2025-12-31',-23.04)
  ];
  assert.deepEqual(report(rows).map(v=>text(v,157)),['亏损','亏损']);
  assert.equal(report(rows)[0].eps,undefined);
  rows[2][8]=null;
  assert.equal(text(report(rows)[0],157),'—');
  rows[3][7]=0;
  assert.equal(text(report(rows)[1],157),'—');
  for(const name of ['Company Limited ADR','Issuer American Depositary Shares'])
    assert.ok(report(apple,{...stock,name}).every(r=>r.reason));
  const foreign=apple.map(r=>{const x=r.slice(); x[2]='CNY';return x});
  assert.ok(report(foreign).every(r=>r.reason));
  foreign[4][7]=-1;
  assert.equal(report(foreign)[1].loss,true);
  assert.equal(report(foreign)[1].eps,undefined);
});
test('catalogue depositary classification and the legacy issue-name fallback agree',()=>{
  for(const name of ['Bank A.D.R.s','Bank A.D.S.','Company ADS','Company ADR','Company ADSs',
                     'Issuer American Depository Receipts','Issuer American Depositary Shares']){
    for(const fields of [{name},{name,depositary:true}]){
      const values=report(apple,{...stock,...fields});
      assert.ok(values.every(r=>!r.eps&&/存托/.test(r.reason)),name);
    }
  }
  for(const name of ['ADS-TEC ENERGY PLC - Ordinary Shares','Ordinary Shares','ADS-TECH Class A'])
    assert.equal(report(apple,{...stock,name})[1].eps,8.98,name);
  assert.equal(report(apple,{...stock,name:'Bank A',depositary:true})[1].eps,undefined);
  assert.equal(report(apple,{...stock,name:'Legacy ADR',depositary:false})[1].eps,8.98);
});
test('fiscal forecasts cover exactly twelve months, counting boundary days and leap years',()=>{
  const value=estimate(projection.toReversed(),day);
  assert.equal(value.complete,true);
  assert.equal(value.period,'2026-12-25 至 2027-12-24');
  assert.ok(Math.abs(value.eps-(2.94*7/92+2.14+2.1+2.2+3.15*85/92))<1e-8);
  assert.equal(text(value,345.67),'≈36.10');
  const leap=[['Mar 2028',.91,2],['Jun 2028',1,2],['Sep 2028',1,2],['Dec 2028',1,2],['Mar 2029',.90,2]];
  assert.equal(estimate(leap,'2028-02-28').eps,3.91);
  const aligned=estimate(leap.slice(0,4),'2027-12-31');
  assert.equal(aligned.complete,true);
  assert.equal(aligned.period,'2028-01-01 至 2028-12-31');
});
test('four-quarter fallback is marked and gaps or malformed consensus are not extrapolated',()=>{
  const partial=estimate(projection.slice(0,4),day);
  assert.equal(partial.complete,false);
  assert.equal(partial.eps,9.38);
  assert.match(text(partial,345.67),/^≈.*\*$/);
  const loss=projection.map(([m,eps,n])=>[m,-eps,n]);
  assert.equal(text(estimate(loss,day),5),'预亏');
  assert.equal(text(estimate(loss.slice(0,4),day),5),'预亏*');
  for(const rows of [projection.slice(0,3),projection.slice(1),projection.toSpliced(2,1),
    [...projection,projection[3]],null,[],[['Dec 2026',1,4]],...[['Nov 2027',2,4],['Sep 2027',null,1],
      ['Sep 2027',2,0],['Sep 2027','-0.10',3],['Foo 2027',2,4]].map(q=>projection.with(3,q))])
    assert.equal(text(estimate(rows,day),345.67),'—');
});
test('stale quote or a previously listed issuer cannot be paired with an earnings feed',()=>{
  const base=reply(stock,'reported',apple);
  assert.equal(validate(base,stock,'reported',11,'a'),apple);
  for(const override of [{feed:'forecast'},{id:'s:MSFT'},{securityId:'old'},{version:10},
    {cloudRevision:'b'},{series:{symbol:'OTHER',rows:apple}}])
    assert.throws(()=>validate({...base,...override},stock,'reported',11,'a'));
  assert.throws(()=>validate(base,{...stock,identityIssue:'hold'},'reported',11,'a'));
});

test('the headline ignores stale promises, caches by ID and reprices only with newer regular data',async t=>{
  const cells=Array.from({length:3},()=>({parentElement:{},dataset:{}}));
  const elem=()=>({children:[],style:{},append(n){this.children.push(n)},replaceChildren(){this.children=[]},
    setAttribute(k,v){this[k]=v},addEventListener(k,h){this[k]=h},getBoundingClientRect(){return {bottom:120}}});
  const trigger={...elem(),querySelectorAll:()=>cells};
  const nodes={peSummary:trigger,peDetails:elem(),peTitle:elem(),peBody:elem()};
  global.document={getElementById:key=>nodes[key],createElement:elem};
  t.after(()=>{delete global.document});
  t.mock.timers.enable({apis:['setTimeout','Date'],now:Date.UTC(2026,11,24)});
  const calls=[];
  const view=create(url=>new Promise((resolve,reject)=>calls.push({url,resolve,reject})));
  const install=(item,hold=false)=>view.install(item,11,'a',day,hold,ledger);
  const tick=()=>t.mock.timers.tick(150);
  const show=()=>cells.map(n=>n.textContent);
  const drain=()=>new Promise(resolve=>setImmediate(resolve));
  for(const item of [{...stock,identityIssue:'pending'},{...stock,quoteDay:'2026-12-23'},
    {...stock,id:'i:SPX',category:'index'},{...stock,close:null}]){
    install(item); tick(); assert.ok(trigger.hidden);
  }
  install(stock,true);tick();assert.ok(trigger.hidden);
  install(stock);view.reset();tick();
  assert.equal(calls.length,0);
  // A prior snapshot can overstate the action cutoff across a reverse split.
  const preview={...stock,quoteDay:'2026-12-30',last:'2026-12-30',close:3.17,
    previewRow:['2026-12-30',3.29,3.29,3.17,3.17,1000,'tencent',false],
    confirmed:{...stock,last:'2026-12-29',quoteDay:'2026-12-29',close:.16}};
  const showPreview=()=>view.install(preview,11,'a',preview.last,false,{...ledger,through:preview.last});
  install(stock);showPreview();tick();
  assert.ok(trigger.hidden);
  assert.equal(calls.length,0);
  const old={...stock,securityId:'old'};
  install(old);tick();view.reset();
  install(stock);tick();
  assert.equal(calls.length,4);
  assert.equal(calls[2].url,'/api/valuation?id=s%3AAAPL&feed=reported');
  const received=Math.floor(Date.now()/1000)-21600+3;
  calls[2].resolve({...reply(stock,'reported',apple),received});
  calls[3].reject(new Error('temporary'));
  await drain();
  assert.deepEqual(show(),['38.54','38.49','—']);
  calls[0].reject(new Error('late'));
  calls[1].resolve(reply(old,'forecast',projection));
  await drain();
  assert.deepEqual(show(),['38.54','38.49','—']);
  view.current(stock,{day,price:50,stamp:'historical',ts:1});
  view.current(old,{day:'2026-12-28',price:50,stamp:'other',ts:5});
  assert.equal(show()[0],'38.54');
  view.current(stock,{day:'2026-12-28',price:358.80,stamp:'late morning',ts:5});
  view.current(stock,{day:'2026-12-28',price:50,stamp:'early morning',ts:2});
  await drain();
  assert.equal(show()[0],'40.00');
  assert.equal(calls.length,4);
  view.reset();install(stock);tick();await drain();
  assert.equal(show()[0],'38.54');
  assert.equal(calls.length,4);
  assert.equal(trigger['aria-busy'],'false');
  // Refresh from the original server receipt, not six hours after this page opened.
  t.mock.timers.tick(3000);
  trigger.click();
  assert.equal(calls.length,5);
  assert.match(calls[4].url,/reported$/);
  calls[4].resolve(reply(stock,'reported',apple));
  await drain();
  showPreview();tick();await drain();
  assert.ok(trigger.hidden);
  assert.equal(calls.length,5);
  install(stock);tick();await drain();
  assert.equal(trigger.hidden,false);
  assert.equal(show()[0],'38.54');
  view.reset();
  assert.ok(trigger.hidden);
});
