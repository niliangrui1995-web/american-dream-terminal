'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const scope={window:{}};
vm.runInNewContext(fs.readFileSync(__dirname+'/web/quotes.js','utf8'),scope);
vm.runInNewContext(fs.readFileSync(__dirname+'/web/chart.js','utf8'),scope);
const view=scope.window.quoteView;
const item=()=>({id:'s:X',securityId:'issue-A',first:'2025-04-01',last:'2025-04-03',count:3});
const rows=[['2025-04-01',6.28,6.28,6.28,6.28,80],['2025-04-02',6.25,6.25,6.25,6.25,40],
            ['2025-04-03',6.25,6.25,6.25,6.25,0]];
const ledger={id:'s:X',securityId:'issue-A',events:[[1,1-.125/6.28,1,'cash','2025-04-02',.125]],revision:'b'};
const pair=['2025-04-02',6.25,6.28,6.155,''];

function closePreview({id='s:X',prior=25.1,close=24.85,baseDay='2026-12-29',day='2026-12-30'}={}){
  const stock={...item(),id,last:baseDay,quoteDay:baseDay,close:prior,pair:[baseDay,prior,22,22,'']};
  const packet={day,baseDay,rows:{[id]:[stock.securityId,stock.first,stock.count,prior,
    close,close,close,close,25,'tencent_close']}};
  const read=move=>view.closingItem(stock,{...packet,moves:{[id]:move}});
  return {stock,packet,read};
}

test('逐股预览校验净额、原列百分点与同一证券，单只错误只隐藏涨跌',()=>{
  const {stock,packet,read}=closePreview();
  const move=['issue-A',25.1,25.1,24.85,-.25,-.996,1];
  const t=read(move);
  assert.equal(t.pct,-.996);
  assert.equal(t.previewMove.reference,25.1);
  assert.match(view.title(t,'forward'),/Nasdaq 涨跌.*待复权.*25\.10.*-0\.996%/);
  assert.equal(t.pair[2],null);assert.equal(t.pair[3],null);
  assert.equal(t.confirmed,stock);
  assert.equal(stock.pct,undefined);
  assert.equal(view.closingItem(stock,packet).pct,null);
  assert.equal(read(null).pct,null);assert.equal(read(move.slice(1)).pct,null);
  assert.equal(read([...move,1]).pct,null);
  for(const [i,value] of [[0,'wrong'],[1,25],[2,25.10001],[3,24.86],[4,-.24999],
    [5,-.995],[5,-.00996],[5,.996],[6,20],[6,1.00001],...[1,2,3,4,5,6].flatMap(j=>
      [String(move[j]),NaN,Infinity,null,false,{}].map(v=>[j,v]))]){
    const bad=move.slice();bad[i]=value;
    const pending=read(bad);
    assert.equal(pending.close,24.85);
    assert.equal(pending.pct,null,i+' '+String(value));
    assert.doesNotMatch(view.title(pending,'forward'),/Nasdaq/);
  }
  const flat=closePreview({prior:10,close:10});
  assert.equal(flat.read(['issue-A',10,10,10,0,0,1]).pct,0);
  assert.equal(flat.read(['issue-A',10,10,10,0,.0001,1]).pct,null);
  const rounded=closePreview({prior:2000,close:2000.01});
  assert.equal(rounded.read(['issue-A',2000,2000,2000.01,.01,.001,1]).pct,.001);
  assert.equal(rounded.read(['issue-A',2000,2000,2000.01,.01,.00101,1]).pct,null);
});

test('仅 SLBT 指定的连续交易日可用合股后比较价，原始 K 线和正式基准不变',()=>{
  const id='s:SLBT';
  for(const prior of [.16,.1599]){
    const {read,stock}=closePreview({id,prior,close:3.36});
    const move=['issue-A',prior,3.198,3.36,.162,5.066,20];
    const t=read(move),raw=[stock.last,prior,prior,prior,prior,50];
    view.compare(t,[raw,t.previewRow],'source');
    assert.equal(t.pct,5.066);
    assert.equal(t.previewMove.reference,3.198);
    assert.equal(t.confirmed.close,prior);
    assert.equal(raw[4],prior);
    assert.equal(t.pair[2],null);assert.equal(t.pair[3],null);
    assert.match(view.title(t,'source'),/20 股合 1 股.*3\.198/);
    for(const patch of [{id:'s:OTHER'},{day:'2026-12-31'},{baseDay:'2026-12-28'}]){
      assert.equal(closePreview({id,prior,close:3.36,...patch}).read(move).pct,null);
    }
    assert.equal(read(['issue-A',prior,3.2,3.36,.16,5,20]).pct,null);
    assert.equal(read(['issue-A',prior,prior,3.36,3.36-prior,(3.36-prior)/prior*100,1]).pct,null);
  }
  assert.equal(closePreview({id,prior:.1598,close:3.36}).read(['issue-A',.1598,3.198,3.36,.162,5.066,20]).pct,null);
  assert.equal(closePreview({id,prior:.16,close:3.198}).read(['issue-A',.16,3.198,3.198,0,0,20]).pct,null);
});

test('额外涨跌不能绕过缺价、身份和原行校验，指数仍沿用原收盘比较',()=>{
  const {stock,packet}=closePreview({prior:10,close:11});
  packet.moves={[stock.id]:['issue-A',10,10,11,1,10,1]};
  for(const field of ['priorCloseDays','missingTradeDays']){
    for(const day of [stock.last,packet.day]){
      const t={...stock,[field]:[day]};
      assert.equal(view.closingItem(t,packet),t);
    }
  }
  for(const patch of [{identityIssue:'待核'},{securityId:'other'},{quoteDay:'2026-12-28'}]){
    const t={...stock,...patch};
    assert.equal(view.closingItem(t,packet),t);
  }
  packet.rows[stock.id][8]=0;
  assert.equal(view.closingItem(stock,packet),stock);
  const t={...stock,id:'i:QA',category:'index',securityId:null,pair:null};
  packet.rows[t.id]=[null,t.first,t.count,10,10,12,10,11,null,'mock'];
  packet.moves[t.id]=[null,10,10,11,1,10.0001,1];
  const index=view.closingItem(t,packet);
  assert.equal(index.pct,10);
  assert.equal(index.pair,null);
  assert.doesNotMatch(view.title(index,'source'),/Nasdaq|待复权/);
});

test('市值仅匹配同日、同证券和同版行情，独立于价格复权',()=>{
  const t={...item(),last:'2025-04-02'};
  const batch={day:t.last,version:1,identityRevision:'id',source:'Nasdaq',caps:{'s:X':123456789}};
  const cap=(record=t,data=batch,day=t.last,sid=t.securityId)=>view.marketCap(record,data,1,'id',day,sid);
  for(const mode of ['source','forward','backward']){
    view.apply(t,pair,mode);
    assert.equal(cap(),123456789);
  }
  for(const patch of [{day:'2025-04-01'},{version:2},{identityRevision:'other'},{source:'bad'},
    {caps:{}},{caps:{'s:X':-1}},{caps:{'s:X':Number.MAX_SAFE_INTEGER+1}},{caps:{'s:X':Infinity}}]){
    assert.equal(cap(t,{...batch,...patch}),null);
  }
  for(const patch of [{id:'i:X'},{identityIssue:'证券待核'},{last:'2025-04-03'},{quoteDay:null}]){
    assert.equal(cap({...t,...patch}),null);
  }
  assert.equal(cap(t,batch,t.last,'former'),null);
  assert.equal(cap(t,null),null);
  assert.equal(cap(t,batch,'2025-04-03'),null);
  assert.equal(cap(t,{...batch,asOf:'2025-04-01'}),null);
  assert.match(view.capTitle(123,t.last,null),/未标日期/);
});

test('腾讯备用市值限当日收盘、同版行情和同一证券，提示与导出保留实际来源',()=>{
  const t={...item(),quoteDay:'2025-04-03'};
  const batch={day:t.last,asOf:t.last,source:'Tencent',version:2,identityRevision:'id',caps:{'s:X':123456789}};
  const cap=(patch={},sid=t.securityId)=>view.marketCap(t,{...batch,...patch},2,'id',t.last,sid);
  assert.equal(cap(),123456789);
  for(const patch of [{source:undefined},{source:'tencent'},{source:'Tencent '},{asOf:undefined},
    {asOf:null},{asOf:'2025-04-02'},{day:'2025-04-02'},{version:1},{identityRevision:'old'}]){
    assert.equal(cap(patch),null);
  }
  assert.equal(cap({},'issue-B'),null);
  const title=view.capTitle(cap(),t.last,batch.asOf,batch.source);
  assert.match(title,/2025-04-03.*美东.*腾讯.*备用.*123,456,789 美元.*证券口径.*请勿跨代码相加/);
  assert.doesNotMatch(title,/Nasdaq|未标日期/);
  assert.match(view.capTitle(123,t.last,null,'Tencent'),/暂无/);
  // Older app and screen scripts did not pass the source. A dated batch
  // could now be either provider, so a three-argument call must stay neutral.
  const legacy=view.capTitle(cap(),t.last,batch.asOf);
  assert.doesNotMatch(legacy,/Nasdaq|腾讯/);
  assert.match(legacy,/来源.*刷新/);
  assert.match(view.capTitle(cap(),t.last,batch.asOf,'Nasdaq'),/Nasdaq 标注日期/);
  assert.equal(view.capBasis(t.last,t.last,'Tencent'),'腾讯美股收盘');
  assert.equal(view.capBasis(t.last,null,'Tencent'),'');
  assert.equal(view.capBasis(t.last,t.last,'Nasdaq'),'Nasdaq 标注');
  assert.equal(view.capBasis(t.last,null,'Nasdaq'),'收盘价量匹配');
});

test('上一交易日的公司图标只随同版、同一证券、整批暂缺的市值响应显示',()=>{
  const t={...item(),quoteDay:'2025-04-03'};
  const batch={day:t.last,version:1,identityRevision:'id',source:'Nasdaq',caps:{},
    logoDay:'2025-04-02',logos:{'s:X':['issue-A','inline','']}};
  const logoDay=(data=batch,record=t)=>view.priorLogoDay(record,data,1,'id');
  assert.equal(logoDay(),batch.logoDay);
  assert.equal(view.marketCap(t,batch,1,'id',t.last,t.securityId),null);
  for(const patch of [{day:'2025-04-02'},{version:2},{identityRevision:'old'},{source:'bad'},
    {logoDay:'2025-04-03'},{logoDay:'2025-03-31'},{asOf:t.last},{caps:{'s:Y':10**10}},
    {logos:{'s:X':['issue-B','inline','']}},{caps:null},{logos:null}]){
    assert.equal(logoDay({...batch,...patch}),null);
  }
  for(const patch of [{identityIssue:'待核'},{securityId:'former'},{id:'i:X'},{quoteDay:'2025-04-02'}]){
    assert.equal(logoDay(batch,{...t,...patch}),null);
  }
  const today={...batch,caps:{'s:X':12345}};
  assert.equal(logoDay(today),null);
  assert.equal(view.marketCap(t,today,1,'id',t.last,t.securityId),12345);
});

test('仅在对应的历史日线恢复逐股成交量，保留原始记录和后续日线',()=>{
  const t=item(),bars=[['2025-04-01',6,6,6,6,2500,'ayush'],...rows.slice(1)];
  const batch={version:4,identityRevision:'v',source:'Nasdaq',volumeDay:t.first,
    volumes:{'s:X':['issue-A',6,2500,2535]}};
  const fix=(data=batch)=>view.verifiedVolume(t,bars,data,4,'v');
  const next=fix();
  assert.equal(next[0][5],2535);
  assert.equal(bars[0][5],2500);
  assert.equal(next[1],bars[1]);
  const fallback={...batch,day:t.last,asOf:t.last,source:'Tencent'};
  assert.equal(fix({...fallback,volumeSource:'Nasdaq'})[0][5],2535);
  assert.equal(fix(fallback),bars);
  assert.equal(fix({...fallback,volumeSource:'Tencent'}),bars);
  assert.equal(fix({...batch,volumeSource:'Tencent'}),bars);
  assert.equal(fix({...fallback,source:'unknown',volumeSource:'Nasdaq'}),bars);
  for(const patch of [{version:3},{identityRevision:'old'},{volumeDay:t.last},
    {volumes:{'s:X':['other',6,2500,2535]}},{volumes:{'s:X':['issue-A',6,2500,2551]}}]){
    assert.equal(fix({...batch,...patch}),bars);
  }
});

test('美元市值按万、亿与万亿显示，精确金额和日期可核对',()=>{
  for(const [dollars,expected] of [[null,'—'],[0,'—'],[1e4,'1.00万'],[1e8,'1.00亿'],
    [123456789,'1.23亿'],[1e11,'1000亿'],[2.59e12,'2.59万亿']]){
    assert.equal(view.capText(dollars),expected);
  }
  assert.match(view.capTitle(123456789,'2025-04-02'),/2025-04-02.*Nasdaq.*123,456,789 美元/);
  assert.match(view.capTitle(null,'2025-04-02'),/暂无/);
});
function adjust(bars,book,mode) {
  if(scope.adjustedDaily)return scope.adjustedDaily(bars,book,mode);
  return bars.map((r,i)=>r.map((v,j)=>i===0&&j>0&&j<5&&mode!=='source'?v*book.events[0][1]:v));
}

test('市值上下限单位为亿美元，空白不限，单边和双边均含边界',()=>{
  const all=view.capRange('', '  ');
  assert.equal(all.active,false);
  assert.equal(view.inCapRange(null,all),true);
  const range=view.capRange('50','200');
  assert.equal(range.min,5000000000);
  assert.equal(range.max,20000000000);
  assert.equal(range.error,'');
  for(const value of [null,undefined,0,-1,4999999999,20000000001,NaN]){
    assert.equal(view.inCapRange(value,range),false);
  }
  for(const value of [5000000000,10000000000,20000000000]){
    assert.equal(view.inCapRange(value,range),true);
  }
  assert.equal(view.inCapRange(1,view.capRange('','50')),true);
  assert.equal(view.inCapRange(5000000000,view.capRange('50','')),true);
  assert.equal(view.inCapRange(5000000001,view.capRange('50','')),true);
  assert.equal(view.inCapRange(null,view.capRange('0','')),false);
  assert.equal(view.inCapRange(1,view.capRange('','0')),false);
});

test('亿美元小数和精确美元双向换算，不用列表的显示精度筛选',()=>{
  const narrow=view.capRange('0.29','0.29000001');
  assert.equal(narrow.min,29000000);
  assert.equal(narrow.max,29000001);
  assert.equal(view.capRange(' .5 ','１，０００．５').max,100050000000);
  assert.equal(view.capRange(' .5 ','１，０００．５').min,50000000);
  assert.equal(view.capInYi(null),'');
  assert.equal(view.capInYi(0),'0');
  assert.equal(view.capInYi(123456789),'1.23456789');
  for(const n of [1,10,1000,10000000,99999999,1e8,1e12,4135791187051,Number.MAX_SAFE_INTEGER]){
    const units=view.capInYi(n);
    const range=view.capRange(units,units);
    assert.equal(range.min,n);
    assert.equal(range.max,n);
    assert.equal(view.inCapRange(n,range),true);
    assert.equal(view.inCapRange(n+1,range),false);
    assert.equal(view.inCapRange(n-1,range),false);
  }
});

test('市值倒置、负数或错误输入均不返回误选结果',()=>{
  const reversed=view.capRange('10','2');
  assert.ok(reversed.error&&reversed.invalidMin&&reversed.invalidMax);
  assert.equal(view.inCapRange(5e8,reversed),false);
  for(const s of ['-1','1e2','3..1','1,2','100亿','Infinity','2.345678901','90071993','.','0x10']){
    const range=view.capRange('',s);
    assert.ok(range.error);
    assert.equal(range.invalidMax,true);
    assert.equal(range.invalidMin,false);
    assert.equal(view.inCapRange(1e8,range),false);
  }
});

test('旧报价列出末次实际成交日，未成交和身份冲突分别显示',()=>{
  const t={...item(),short:'示例'};
  view.apply(t,pair,'forward');
  assert.equal(view.subtitle(t,'2025-04-02'),'示例');
  assert.match(view.subtitle(t,'2025-04-03'),/^2025-04-02 末次成交/);
  view.apply(t,[null,null,null,null,'无成交'],'forward');
  assert.match(view.subtitle(t,'2025-04-03'),/^无成交/);
  assert.match(view.subtitle({...t,identityIssue:'变更'},'2025-04-03'),/^身份待核/);
});

test('十进制订正价与相同的单精度前收平盘，复权校验仍用原始比值',()=>{
  const {Chart,change,percent,trend}=vm.runInNewContext('({Chart:DailyChart,change,percent,trend})',scope);
  for(const price of [10.06,2.69,9.99,1.2,.01911]){
    const reference=Math.fround(price);
    const q=['2025-04-03',price,reference,reference,''];
    const source=[['2025-04-01',20,20,20,20,120],
      ['2025-04-02',reference,reference,reference,reference,90],
      ['2025-04-03',price,price,price,price,80]];
    const before=structuredClone(source);
    for(const mode of ['source','forward','backward']){
      const t=item();
      view.apply(t,q,mode);
      assert.equal(t.pct,0);
      const bars=view.series(source,ledger,mode,adjust);
      view.compare(t,bars,mode);
      const chart=Object.assign(Object.create(Chart.prototype),{item:t,rows:bars,cycle:'day'});
      const pct=change(bars[2][4],chart.previousClose(2));
      assert.equal(percent(pct),'0.00%');
      assert.equal(trend(pct),'flat');
      assert.equal(chart.barDirection(2),0);
      chart.cycle='week';
      assert.equal(chart.previousClose(2),bars[1][4]);
      chart.cycle='day';t.quoteDay='2025-04-01';
      assert.equal(chart.previousClose(2),bars[1][4]);
      t.quoteDay=bars[2][0];
      const wrong=structuredClone(bars);
      wrong[2][4]*=1.000001;
      assert.throws(()=>view.compare(t,wrong,mode),/复权基准/);
    }
    assert.deepEqual(source,before);
  }
});

test('除息日的源行情与复权允许异号，每种口径的列表和图表分别一致',()=>{
  for(const mode of ['source','forward','backward']) {
    const t=item();
    view.apply(t,pair,mode);
    assert.equal(t.quoteDay,'2025-04-02');
    assert.match(view.title(t,mode),/跳过零成交/);
    assert.equal(t.pct.toFixed(2),mode==='source'?'-0.48':'1.54');
    const bars=view.series(rows,ledger,mode,adjust);
    view.compare(t,bars,mode);
    assert.equal(rows[0][4],6.28);
    assert.equal(bars[0][5],80);
    assert.equal(bars[0][4].toFixed(3),mode==='forward'?'6.155':'6.280');
  }
});

test('禁止将旧证券、过期复权数据或不同交易区间的响应混用',()=>{
  const t=item(),payload={id:'s:X',securityId:'issue-A',rows};
  assert.ok(view.verify(t,payload,ledger,'b'));
  assert.equal(view.verify(t,payload,{...ledger,securityId:'issue-B'},'b'),false);
  assert.equal(view.verify(t,{...payload,securityId:'issue-B'},ledger,'b'),false);
  assert.equal(view.verify(t,payload,ledger,'v2'),false);
  assert.equal(view.verify(t,payload,{...ledger,securityId:null},'b'),false);
  assert.equal(view.verify(t,payload,{...ledger,identityRevision:'previous'},'b','now'),false);
  assert.equal(view.verify(t,payload,{...ledger,identityRevision:'now'},'b','now'),true);
  assert.equal(view.verify({...t,first:'2025-03-31'},payload,ledger,'b'),false);
  assert.deepEqual(view.sameIssue(['s:X'],{'s:X':'old'},new Map([['s:X',t]])),[]);
  assert.deepEqual(view.sameIssue(['s:X'],{'s:X':'issue-A'},new Map([['s:X',t]])),['s:X']);
});

test('不对存疑期间显示日涨跌或以占位记录为后复权基准',()=>{
  const t=item();
  view.apply(t,[...pair.slice(0,3),null,'跨期比较待核实'],'forward');
  assert.equal(t.pct,null);
  const zero=[[...rows[0]],rows[1],rows[2]];
  zero[0][5]=0;
  assert.equal(view.series(zero,ledger,'backward',adjust)[1][4],6.25);
  const cut=view.series(rows,{...ledger,blocked:[['2025-04-02','核实中']]},'forward',adjust);
  assert.equal(cut[0][0],'2025-04-02');
  assert.equal(view.series(rows,{...ledger,usableFrom:'9999-12-31'},'forward',adjust).length,0);
  assert.throws(()=>view.apply(t,['2025-04-04',6,5,5,''],'source'));
  view.apply(t,pair,'forward');
  assert.throws(()=>view.compare(t,rows,'forward'),/复权基准/);
});
