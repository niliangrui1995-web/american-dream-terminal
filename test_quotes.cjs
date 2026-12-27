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
function adjust(bars,book,mode) {
  if(scope.adjustedDaily)return scope.adjustedDaily(bars,book,mode);
  return bars.map((r,i)=>r.map((v,j)=>i===0&&j>0&&j<5&&mode!=='source'?v*book.events[0][1]:v));
}

test('旧报价列出末次实际成交日，未成交和身份冲突分别显示',()=>{
  const t={...item(),short:'示例'};
  view.apply(t,pair,'forward');
  assert.equal(view.subtitle(t,'2025-04-02'),'示例');
  assert.match(view.subtitle(t,'2025-04-03'),/^2025-04-02 末次成交/);
  view.apply(t,[null,null,null,null,'无成交'],'forward');
  assert.match(view.subtitle(t,'2025-04-03'),/^无成交/);
  assert.match(view.subtitle({...t,identityIssue:'变更'},'2025-04-03'),/^身份待核/);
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
