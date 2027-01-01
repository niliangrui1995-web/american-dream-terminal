'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const scope={window:{}};
vm.runInNewContext(fs.readFileSync(__dirname+'/web/quotes.js','utf8'),scope);
vm.runInNewContext(fs.readFileSync(__dirname+'/web/chart.js','utf8'),scope);
vm.runInNewContext(fs.readFileSync(__dirname+'/web/sessions.js','utf8'),scope);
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
  const precise=(move,moves)=>view.closingItem(stock,{...packet,moves,preciseMoves:{[id]:move}});
  return {stock,packet,read,precise};
}

test('逐股预览校验净额、原列百分点与同一证券，单只错误只隐藏涨跌',()=>{
  const {stock,packet,read}=closePreview();
  const move=['issue-A',25.1,25.1,24.85,-.25,-.996,1];
  const t=read(move);
  assert.equal(t.pct,-.996);
  assert.equal(t.previewMove.reference,25.1);
  assert.match(view.title(t,'forward'),/Nasdaq 涨跌.*25\.10.*-0\.996%/);
  assert.doesNotMatch(view.title(t,'forward'),/待复权|复权尚未完成/);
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

test('转板信息按原目录核实，旧版本、错误名称或身份冲突都不影响可靠涨跌',()=>{
  const {stock,packet}=closePreview({id:'s:LGCY',baseDay:'2026-12-30',day:'2026-12-31'});
  const {id,securityId:sid}=stock,day=packet.day;
  const oldName='Legacy Education Inc. Common Stock',name='Legacy Education Inc. - Common Stock';
  const record=[sid,day,oldName,'NYSE American',name,'Nasdaq'];
  Object.assign(stock,{name:oldName,exchange:'NYSE American',category:'equity_candidate'});
  Object.freeze(stock);
  packet.moves={[id]:[sid,25.1,25.1,24.85,-.25,-.996,1]};
  const read=(row=record,patch={},base=stock)=>view.closingItem(base,{...packet,listingChanges:{[id]:row},...patch});
  const old=view.closingItem(stock,packet),next=read();
  assert.deepEqual({...next.listingChange},{day,name,exchange:'Nasdaq'});
  assert.equal(next.confirmed,stock);
  assert.equal(next.confirmed.listingChange,undefined);
  const {listingChange,...values}=next;
  assert.deepEqual(values,{...old});
  for(const bad of [null,{},record.slice(1),[...record,1],...[
    [0,'other'],[1,packet.baseDay],[1,'2027-01-04'],[1,day+'T00:00Z'],[2,name],[3,'NYSE'],
    [4,null],[4,''],[4,' Test '],[4,'Legacy\nName'],[4,'Untrusted\u202eName'],[4,'<b>Company</b>'],
    [5,'Nasdaq Global'],[5,'NASDAQ'],[5,'Nasdaq" onfocus="true']
  ].map(([i,x])=>record.with(i,x))]){
    assert.deepEqual(read(bad),old);
  }
  for(const coverage of [{identityHolds:[id]},{gapReasons:{identity:[id]}},{identityHolds:id},
      {day:packet.baseDay},{review:{day:packet.baseDay}},{gapReasons:[]}])
    assert.deepEqual(read(record,{coverage}),old);
  for(const patch of [{issueStart:day},{identityIssue:'待核实'},{category:'preferred'},{securityId:'other'}])
    assert.equal(read(record,{}, {...stock,...patch}).listingChange,undefined);
  const missing=read(record,{rows:{},moves:undefined});
  assert.equal(missing.listingChange.exchange,'Nasdaq');
  assert.equal(missing.close,stock.close);
  assert.equal(missing.last,stock.last);
  assert.equal(missing.previewRow,undefined);
  const separate=read(record,{rows:{},moves:undefined,isolatedCloses:{[id]:[sid,day,20,'tencent']}});
  assert.equal(separate.listingChange.exchange,'Nasdaq');
  assert.equal(separate.isolatedClose.close,20);
  assert.equal(separate.pair,stock.pair);
  assert.equal(read(record,{rows:{},moves:undefined,sessionNotes:{[id]:['other','missing']}}),stock);
  assert.equal(read([sid,'2026-02-30',...record.slice(2)],{rows:{},moves:undefined,
    day:'2026-02-30',baseDay:'2026-02-27'},{...stock,last:'2026-02-27'}).listingChange,undefined);
});

test('多日更名按实际交易日生效，只更新本证券，与待复权相互独立',()=>{
  const {stock,other,packet,hours}=trailFixture(),{id,securityId:sid}=stock;
  Object.assign(stock,{name:'Original',exchange:'NYSE',category:'equity_candidate'});
  const middle=packet.trail[1].day;
  packet.pendingAdjustments={[id]:[sid,[[middle,'cash']]]};
  const read=day=>view.closingSeries({...packet,listingChanges:{[id]:[sid,day,'Original','NYSE','Current','NYSE']}},hours);
  for(const day of [packet.trail[0].day,middle,packet.day]){
    const t=read(day)(stock);
    assert.equal(t.listingChange.day,day);
    assert.equal(t.previewMove.reference,11);
    assert.equal(t.pct,10);
    assert.match(view.adjustmentNote(t),/现金分配待复权/);
    assert.equal(t.confirmed,stock);
    assert.equal(read(day)(other).listingChange,undefined);
  }
  assert.equal(read('2026-12-25')(stock).listingChange,undefined);
  delete packet.rows[id];delete packet.moves[id];
  assert.equal(read(middle)(stock).listingChange.name,'Current');
  packet.trail[0].rows[id][0]='reissued';
  assert.equal(read(middle)(stock).listingChange,undefined);
});

test('单独核实的收盘只附在同一只股票，不改历史报价或跨缺口比较',()=>{
  const {stock,packet}=closePreview(),key=stock.id,{day}=packet,sid=stock.securityId;
  const last='2026-12-16',old={...stock,last,quoteDay:last,pair:[last,stock.close,22,22,''],
    priorCloseDays:[packet.baseDay],pct:14};
  const entry=[sid,day,5.04,'tencent_close'];
  const read=(row=entry,extra={},t=old)=>view.closingItem(t,{...packet,rows:{},isolatedCloses:{[key]:row},...extra});
  const shown=read(entry,{coverage:{review:{conflicts:[key]}}});
  assert.deepEqual({...shown.isolatedClose},{day,close:5.04,source:'tencent_close',securityId:sid,barDispute:true});
  for(const conflicts of [[],['s:OTHER'],null,key]){
    const info=read(entry,{coverage:{review:{conflicts}}}).isolatedClose;
    assert.deepEqual({...info},{day,close:5.04,source:'tencent_close',securityId:sid});
  }
  const {isolatedClose,...history}=shown;
  assert.deepEqual(history,old);
  assert.equal(old.isolatedClose,undefined);
  const notice=read(entry,{pendingAdjustments:{[key]:[sid,[[day,'split']]]}});
  assert.equal(notice.isolatedClose.close,5.04);
  assert.match(view.adjustmentNote(notice),/拆合股待复权/);
  for(const bad of [null,entry.slice(1),[...entry,1],['other',day,5.04,'tencent'],
    [sid,last,5.04,'tencent'],[sid,day,5.04,'unknown'],
    ...[null,'5.04',0,-1,NaN,Infinity,2**53,true].map(v=>[sid,day,v,'tencent'])])
    assert.equal(read(bad),old);
  for(const patch of [{identityIssue:'变更'},{securityId:'other'},{issueStart:day},
    {priorCloseDays:[day]},{missingTradeDays:[day]}])
    assert.equal(read(entry,{},{...old,...patch}).isolatedClose,undefined);
  for(const coverage of [{missingSymbols:[key]},{emptySymbols:[key]},{haltedSymbols:[key]},
    {review:{priorCloseOnly:[key]}},{review:{zeroPending:[key]}},{gapReasons:{zero:[key]}}])
    assert.equal(read(entry,{coverage}),old);
  for(const field of ['rows','moves','sourceMoves','preciseMoves','priceMoves'])
    assert.equal(read(entry,{[field]:{[key]:null}}),old);
  const full=read(entry,{rows:packet.rows},stock);
  assert.equal(full.previewRow[4],24.85);assert.equal(full.isolatedClose,undefined);
});

test('双源确认的收盘价和缺日线可以并存，只有正量差异才标出量分歧',()=>{
  const {stock,packet}=closePreview(),{id,securityId}=stock;
  const entry=[securityId,packet.day,23.83,'paired_close'];
  const coverage={missingSymbols:[id],emptySymbols:[],haltedSymbols:[],review:{priorCloseOnly:[],conflicts:[]},
    gapReasons:{positive:[id]}};
  const read=(extra={},record=entry)=>view.closingItem(stock,{...packet,rows:{},isolatedCloses:{[id]:record},
    coverage:{...coverage,...extra}});
  const shown=read();
  assert.deepEqual({...shown.isolatedClose},{day:packet.day,close:23.83,source:'paired_close',securityId,volumeDispute:false});
  assert.equal(shown.last,stock.last);assert.equal(shown.close,stock.close);assert.equal(shown.pair,stock.pair);
  assert.equal(shown.previewMove,undefined);assert.equal(shown.previewRow,undefined);
  assert.equal(read({gapReasons:{conflict:[id]}}).isolatedClose.volumeDispute,true);
  for(const extra of [{missingSymbols:[]},{emptySymbols:[id]},{haltedSymbols:[id]},
    {review:{priorCloseOnly:[id],conflicts:[]}},{review:{priorCloseOnly:[],conflicts:[id]}},
    {review:null},{gapReasons:null},{gapReasons:{positive:[id],conflict:[id]}},
    {gapReasons:{positive:[id],zero:[id]}},{gapReasons:{positive:id}},{gapReasons:{rejected:[id]}}])
    assert.equal(read(extra),stock);
  for(const record of [[securityId,packet.day,23.83,'tencent_close'],['wrong',packet.day,23.83,'paired_close'],
    [securityId,packet.baseDay,23.83,'paired_close'],[securityId,packet.day,0,'paired_close']])
    assert.equal(read({},record),stock);
});

test('预览日状态逐只核对身份与四份清单，仅允许前收和缺日线同时出现',()=>{
  const {stock,packet}=closePreview(),{id,securityId:sid}=stock;
  const keys=yes=>yes?[id]:[];
  const lists=mask=>({review:{priorCloseOnly:keys(mask&1),conflicts:keys(mask&9)},
    haltedSymbols:keys(mask&2),emptySymbols:keys(mask&4),missingSymbols:keys(mask&8)});
  const read=(entry,coverage,extra={},item=stock)=>view.closingItem(item,
    {...packet,rows:{},coverage,sessionNotes:{[id]:entry},...extra});
  for(let mask=0;mask<16;mask++){
    const allowed={1:'prior',2:'halted',4:'empty',8:'missing',9:'prior'}[mask];
    for(const kind of ['prior','halted','empty','missing']){
      const t=read([sid,kind],lists(mask));
      if(kind!==allowed){assert.equal(t,stock);continue}
      assert.deepEqual({...t.sessionNote},{day:packet.day,kind,securityId:sid});
      assert.equal(t.pair,stock.pair);assert.equal(t.last,stock.last);assert.equal(t.close,stock.close);
      assert.equal(t.previewRow,undefined);assert.equal(t.pendingAdjustments,undefined);
    }
  }
  const prior=[sid,'prior'],coverage=lists(1);
  for(const bad of [undefined,null,[],prior.slice(1),[...prior,packet.day],['old','prior'],[sid,'<img>']])
    assert.equal(read(bad,coverage),stock);
  for(const bad of [null,{}, {...coverage,review:{}},{...coverage,emptySymbols:id},{...coverage,day:packet.baseDay},
    {...coverage,review:{...coverage.review,day:packet.baseDay}},{...coverage,identityHolds:[id]},
    {...coverage,gapReasons:null},{...coverage,gapReasons:{identity:[id]}},{...coverage,gapReasons:{identity:id}}])
    assert.equal(read(prior,bad),stock);
  for(const [kind,mask] of [['empty',4],['halted',2]]){
    const c=lists(mask);
    for(const bad of [{...c,review:{...c.review,conflicts:[id]}},{...c,gapReasons:{positive:[id]}}])
      assert.equal(read([sid,kind],bad),stock);
    assert.equal(read([sid,kind],{...c,gapReasons:{positive:['s:Y']}}).sessionNote.kind,kind);
  }
  for(const extra of [{rows:{[id]:null}},{day:packet.baseDay},{day:'2027-02-30'},{sessionNotes:undefined}])
    assert.equal(read(prior,coverage,extra),stock);
  for(const patch of [{identityIssue:'待确认'},{issueStart:packet.day},{securityId:'other'}])
    assert.equal(read(prior,coverage,{},{...stock,...patch}).sessionNote,undefined);
  const continuous=read(prior,coverage,{rows:packet.rows});
  assert.equal(continuous.last,packet.day);assert.equal(continuous.sessionNote,undefined);
  const single=read([sid,'missing'],{...lists(8),review:{priorCloseOnly:[],conflicts:[]},gapReasons:{positive:[id]}},
    {isolatedCloses:{[id]:[sid,packet.day,21,'paired_close']}});
  assert.equal(single.isolatedClose.close,21);assert.equal(single.sessionNote,undefined);
});

test('多日包仅接收末日独立收盘，旧日及指数不补线',()=>{
  const {stock,index,other,packet,hours}=trailFixture();
  for(const step of [...packet.trail,packet])delete step.rows[other.id];
  const row=[other.securityId,packet.day,18,'marketparquet'];
  packet.isolatedCloses={[other.id]:row,[index.id]:[null,packet.day,18,'tencent']};
  const read=view.closingSeries(packet,hours);
  assert.equal(read(other).isolatedClose.close,18);
  assert.equal(read(other).previewRows,undefined);
  assert.equal(read(stock).pct,10);
  assert.equal(read(index).isolatedClose,undefined);
  row[1]=packet.trail.at(-1).day;
  assert.equal(read(other),other);
});

test('仅同一股、确已生效且尚未纳入正式账本的事项显示待复权',()=>{
  const {stock,packet}=closePreview(),key=stock.id,{securityId:sid}=stock,day=packet.day;
  const read=entry=>view.closingItem(stock,{...packet,pendingAdjustments:{[key]:entry}});
  const event=[day,'cash'];
  for(const bad of [null,undefined,true,'all',[],[sid,[]],[sid,[event],1],['other',[event]],
      [sid,[event,event]],[sid,[[stock.last,'split']]],[sid,[['2026-12-31','cash']]],
      [sid,[[day,'segment']]],[sid,[[day,'jump']]],[sid,[[day,'split',false]]],
      [sid,[[day,'split'],event]],[sid,[null]],[sid,[{}]],[sid,[[day,'<svg>']]]]){
    const t=read(bad);
    assert.doesNotMatch(view.title(t,'source'),/待复权/);
    assert.equal(t.close,24.85);
  }
  const ok=read([sid,[event]]);
  assert.equal(view.adjustmentNote(ok),day+' 现金分配待复权');
  assert.match(view.title(ok,'source'),/现金分配待复权/);
  assert.equal(view.adjustmentNote(ok.confirmed),'');
  assert.equal(view.adjustmentNote(stock),'');
  assert.equal(view.adjustmentNote(view.closingItem(stock,packet)),'');
  const noBar={...packet,rows:{},pendingAdjustments:{[key]:[sid,[[day,'split']]]}};
  const old=view.closingItem(stock,noBar);
  assert.equal(old.last,stock.last);assert.equal(old.close,stock.close);
  assert.match(view.title(old,'forward'),/拆合股待复权/);
  assert.equal(view.adjustmentNote(view.closingItem({...stock,identityIssue:'变更'},noBar)),'');
  assert.equal(view.adjustmentNote(view.closingItem({...stock,securityId:'next'},noBar)),'');
  assert.equal(view.adjustmentNote(view.closingItem({...stock,id:'i:X'},noBar)),'');
});

test('同一证券身份反证不显示独立收盘或待复权，也不恢复合股日涨跌',()=>{
  const {stock,packet}=closePreview({prior:10,close:11}),{id,securityId:sid}=stock,{day,baseDay}=packet;
  const original=JSON.stringify(stock);
  const read=(coverage,kind,extra={})=>view.closingItem(stock,{...packet,coverage,
    pendingAdjustments:{[id]:[sid,[[day,kind]]]},...extra});
  const single={rows:{},isolatedCloses:{[id]:[sid,day,11,'tencent_close']}};
  const raw={sourceMoves:{[id]:[sid,baseDay,10,day,11]}};
  const nasdaq={moves:{[id]:[sid,10,10,11,1,10,1]}};
  for(const coverage of [{identityHolds:[id]},{gapReasons:{identity:[id]}},{day:baseDay},{review:{day:baseDay}}]){
    assert.equal(read(coverage,'cash',single),stock);
    const absent=read(coverage,'split',single);
    assert.equal(absent.isolatedClose,undefined);
    assert.equal(view.adjustmentNote(absent),'');
    assert.equal(absent.pair,stock.pair);
    for(const move of [nasdaq,raw]){
      const shown=read(coverage,'split',move);
      assert.equal(shown.confirmed,stock);
      assert.equal(shown.close,11);
      assert.equal(shown.pct,null);
      assert.equal(shown.previewMove,null);
      assert.doesNotMatch(view.title(shown,'source'),/待复权|源价涨跌|Nasdaq/);
    }
  }
  for(const coverage of [undefined,{identityHolds:['s:OTHER']},{gapReasons:{identity:[],unavailable:[id]}},
      {review:{conflicts:[id]}}]){
    assert.equal(read(coverage,'cash',single).isolatedClose.close,11);
    assert.match(view.adjustmentNote(read(coverage,'split')),/拆合股待复权/);
    assert.equal(read(coverage,'cash',raw).pct,10);
  }
  assert.equal(JSON.stringify(stock),original);
});

test('源价涨跌只取两根实际相邻收盘，核实过的 Nasdaq 记录优先，反证不被替换',()=>{
  for(const [prior,close,expected] of [[10,11,10],[10,10,0],[10,9,-10],[.001,.0011,10]]){
    const {stock,packet}=closePreview({prior,close}),id=stock.id;
    const pair=[stock.securityId,stock.last,prior,packet.day,close];
    const read=(p=pair,extra={})=>view.closingItem(stock,{...packet,sourceMoves:{[id]:p},...extra});
    const t=read();
    assert.equal(t.previewMove.feed,'源价');
    assert.match(view.title(t,'source'),/相邻两日未复权收盘价/);
    assert.doesNotMatch(view.title(t,'source'),/待复权|Nasdaq/);
    assert.ok(Math.abs(t.pct-expected)<1e-9);
    assert.equal(t.pair[2],null);assert.equal(t.pair[3],null);
    const first=[stock.last,prior,prior,prior,prior,50];
    view.compare(t,[first,t.previewRow],'source');
    assert.ok(Math.abs(t.pct-expected)<1e-9);
    view.compare(t,[[...first.slice(0,4),2,50],t.previewRow],'source');
    assert.equal(t.pct,null);assert.equal(t.previewMove,null);
    assert.doesNotMatch(view.title(t,'source'),/待复权/);
    for(const [i,bad] of [[0,'former'],[1,'2026-12-28'],[2,prior+1],[3,stock.last],[4,close+1]]){
      const copy=[...pair];copy[i]=bad;assert.equal(read(copy).pct,null);
    }
    for(const bad of [null,{},pair.slice(1),[...pair,false]])assert.equal(read(bad).pct,null);
    for(const field of ['moves','preciseMoves'])assert.equal(read(pair,{[field]:{[id]:[]}}).pct,null);
    const exact=[stock.securityId,prior,prior,close,close-prior,expected,1];
    assert.equal(read(pair,{moves:{[id]:exact}}).previewMove.feed,'Nasdaq');
    const held=read(pair,{pendingAdjustments:{[id]:[stock.securityId,[[packet.day,'split']]]}});
    assert.equal(held.pct,null);assert.equal(held.close,close);
    assert.match(view.title(held,'source'),/拆合股待复权/);
  }
});

test('精确价按十进制进位，源日线、低价股、涨跌和真实零变动各自保留',()=>{
  for(const [prior,close,reference,exact,amount,pct] of [
    [1.01,1.02,1.005,1.015,.01,.995], // binary multiplication can put 1.005 below the half cent.
    [10,10,10.001,10.003,.002,.02],
    [10,10,9.999,9.998,-.001,-.01],
    [10,10,9.999,9.999,0,0],
    [.16,.1599,.15989,.1599,.00001,.006],
    [.1599,.16,.1599,.160001,.000101,.063],
    [.01,.01,.0095,.010499,.000999,10.516]
  ]){
    const {stock,precise}=closePreview({prior,close});
    const t=precise([stock.securityId,prior,reference,exact,amount,pct,1]);
    const raw=[stock.last,prior,prior,prior,prior,50,'tencent'];
    view.compare(t,[raw,t.previewRow],'source');
    assert.equal(t.pct,pct,reference+' → '+exact);
    assert.equal(t.previewMove.reference,reference);
    assert.equal(t.previewMove.amount,amount);
    assert.equal(Number(t.previewMove.preciseClose),exact);
    assert.equal(t.confirmed.close,prior);
    assert.equal(t.close,close);
    assert.equal(t.previewRow[4],close);
    assert.deepEqual(Array.from(t.pair).slice(1,4),[close,null,null]);
    const note=view.title(t,'source');
    assert.match(note,/Nasdaq 精确涨跌.*源日线.*精度不同.*上日精确比较价.*当日精确收盘/);
    assert.doesNotMatch(note,/待复权|复权尚未完成/);
    assert.ok(note.includes(t.previewMove.value)&&note.includes(t.previewMove.preciseClose));
  }
});

test('低价股价量核验不能用美分精度抹去分歧或倒转涨跌方向',()=>{
  for(const [prior,close,a,b] of [
    [.1,.101,.1049,.101],[.099,.1,.099,.0951],[.01,.01,.005,.014999],
    [.08,.081,.0828,.081],[.1,1,.1,.9951],[.396,.4,.3955,.3999]
  ]){
    const {stock,precise}=closePreview({prior,close});
    const pct=Number(((b-a)*100/a).toFixed(3));
    const t=precise([stock.securityId,prior,a,b,b-a,pct,1]);
    assert.equal(t.pct,null);
    assert.equal(t.close,close);
    assert.equal(t.previewRow[4],close);
    view.compare(t,[[stock.last,prior,prior,prior,prior,50,'tencent_close'],t.previewRow],'source');
    assert.equal(t.pct,null);
    assert.equal(t.previewMove,null);
  }
});

test('精确比较必须独立通过校验，不能容差近似、覆盖普通记录或绕过合股限制',()=>{
  const {stock,packet,precise}=closePreview({prior:10,close:10});
  const good=['issue-A',10,10.001,10.003,.002,.02,1];
  for(const [i,value] of [[0,'other'],[1,10.001],[2,10.005],[3,10.005],[4,.00201],[4,-.002],
    [5,.021],[5,-.02],[6,20],[6,1.01],...[1,2,3,4,5,6].flatMap(j=>
      [String(good[j]),null,Infinity,NaN,false,{toString:null}].map(x=>[j,x]))]){
    const bad=good.slice();bad[i]=value;
    assert.equal(precise(bad).pct,null);
  }
  for(const [a,b] of [[10,10],[10.005,10],[10,10.005],[10.0010001,10],[10,10.0010001],
    [10.006,10],[10,10.006],[0,10],[10,0],[-10,10],[10,-10]]){
    const rejected=precise(['issue-A',10,a,b,b-a,(b-a)/a*100,1]);
    assert.equal(rejected.pct,null,a+' → '+b);
    assert.equal(rejected.close,10);
  }
  // Matching a non-cent source exactly is fine, approximating it is not.
  assert.equal(closePreview({prior:.1601,close:.1601}).precise(['issue-A',.1601,.1602,.1602,0,0,1]).pct,null);
  assert.equal(closePreview({id:'s:SLBT',prior:10,close:10}).precise(good).pct,null);
  for(const rejected of [null,false,undefined,[],good,good.slice(1)])
    assert.equal(precise(good,{[stock.id]:rejected}).pct,null);
  assert.equal(precise(good,{[stock.id]:['issue-A',10,10,10,0,0,1]}).pct,0);
  assert.equal(precise(good,{'s:OTHER':null}).pct,.02);
  for(const bad of [null,[],good.slice(1),[...good,1],{}])assert.equal(precise(bad).pct,null);
  packet.rows[stock.id][9]='market_history';
  assert.equal(precise(good).pct,null);
  const onlyPrior=precise(['issue-A',10,10.001,10,-.001,-.01,1]);
  assert.equal(onlyPrior.pct,-.01);
  view.compare(onlyPrior,[[stock.last,10,10,10,10,100,'marketparquet'],onlyPrior.previewRow],'source');
  assert.equal(onlyPrior.pct,null);
  assert.equal(onlyPrior.previewMove,null);
});

test('两日价格核对按每个原价单独确定小数位，保留旧精确涨跌口径和源价量',()=>{
  for(const [base,prior,close,exact,ok] of [
    [.396,.3955,.397,.3965,true],[.396,.3955,.396,.3955,true],
    [.396,.3955,.395,.395499,true],[1,.9995,1.01,1.005,true],
    [.97,.97,1.022,1.0219,true],[.97,.97,1.021,1.0219,false],
    [.395,.3955,.397,.3965,false],[.396,.3955,.395,.3955,false],
    [.4,.3955,.397,.3965,false],[.396,.3955,1,1.005,false],
    [.396,.3955001,.397,.3965,false],[.396,.396,.397,.397,false]
  ]){
    const {stock,packet,precise}=closePreview({prior:base,close}),key=stock.id;
    const diff=exact-prior,pct=Number((diff/prior*100).toFixed(3));
    const move=[stock.securityId,base,prior,exact,diff,pct,1,stock.last,'tencent'];
    packet.priceMoves={[key]:move};
    const t=view.closingItem(stock,packet);
    assert.equal(t.pct,ok?pct:null,move.join(','));
    assert.equal(t.previewRow[4],close);
    assert.equal(t.previewRow[5],25);
    if(!ok)continue;
    assert.equal(t.previewMove.priceOnly,true);
    assert.equal(t.previewMove.exactClose,exact);
    assert.equal(t.previewMove.feed,'Nasdaq');
    assert.equal(t.pair[2],null);assert.equal(t.pair[3],null);
    const raw=[stock.last,base,base,base,base,80,'tencent'];
    view.compare(t,[raw,t.previewRow],'source');
    assert.equal(t.pct,pct);
    view.compare(t,[[...raw.slice(0,6),'market_history'],t.previewRow],'source');
    assert.equal(t.pct,null);
    delete packet.priceMoves;
    if(base===.396)assert.equal(precise(move.slice(0,7)).pct,null);
  }
});

test('两日核价拒绝混用数据、来源冲突、错误精度和跨合股日涨跌',()=>{
  const {stock,packet}=closePreview({prior:.396,close:.397}),id=stock.id;
  const move=[stock.securityId,.396,.3955,.397,.0015,.379,1,stock.last,'tencent'];
  const read=(row=move,extra={})=>view.closingItem(stock,{...packet,priceMoves:{[id]:row},...extra});
  packet.rows[id][9]='marketparquet';
  assert.equal(read().pct,.379);
  for(const [i,value] of [[0,'old'],[1,.395],[2,.396],[3,.3971],[4,.0016],[5,.38],
    [6,20],[7,'2026-12-28'],[8,'unknown'],[8,'market_history'],[8,'cta_nyse']]){
    const bad=[...move];bad[i]=value;
    assert.equal(read(bad).pct,null);
  }
  for(const bad of [null,move.slice(0,7),[...move,1]])assert.equal(read(bad).pct,null);
  for(const field of ['moves','preciseMoves','sourceMoves','isolatedCloses'])
    assert.equal(read(move,{[field]:{[id]:null}}).pct,null);
  const raw=[stock.securityId,stock.last,.396,packet.day,.397];
  assert.equal(read(null,{sourceMoves:{[id]:raw}}).pct,null);
  const pendingAdjustments={[id]:[stock.securityId,[[packet.day,'split']]]};
  assert.equal(read(move,{pendingAdjustments}).pct,null);
  const split=closePreview({id:'s:SLBT',prior:.396,close:.397});
  assert.equal(view.closingItem(split.stock,{...split.packet,priceMoves:{'s:SLBT':move}}).pct,null);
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
    assert.match(view.title(t,'source'),/2026-12-30 拆合股待复权/);
    for(const patch of [{id:'s:OTHER'},{day:'2026-12-31'},{day:'2026-12-29',baseDay:'2026-12-28'},{baseDay:'2026-12-28'}]){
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

function trailFixture(){
  const days=['2026-12-23','2026-12-24','2026-12-28','2026-12-29'];
  const hours=days.map(d=>[d,Date.parse(d+'T14:30:00Z')/1000,
    Date.parse(d+(d===days[1]?'T18:00:00Z':'T21:00:00Z'))/1000]);
  const {stock}=closePreview({baseDay:days[0],prior:10});
  const other={...stock,id:'s:Y',securityId:'issue-B'};
  const index={...stock,id:'i:SPX',category:'index',securityId:null,pair:null};
  const entry=(day,n,prior,close)=>({day,rows:Object.fromEntries([stock,other,index].map(t=>
    [t.id,[t.securityId,t.first,t.count+n,prior,close,close,close,close,t===index?null:100,t===index?'cboe':'tencent']]))});
  const packet={...entry(days[3],2,11,12.1),baseDay:days[0],
    trail:[entry(days[1],0,10,9),entry(days[2],1,9,11)],moves:{'s:X':['issue-A',11,11,12.1,1.1,10,1]}};
  return {stock,other,index,packet,hours};
}

test('连续日线和独立收盘显示同一涨跌，保留供应商已核准的原百分数',()=>{
  for(const [prior,close,expected,label] of [[.8,.827,3.375,'+3.38%'],[.48,.453,-5.625,'-5.63%']]){
    const {stock,packet,read}=closePreview({prior,close}),{id,securityId:sid}=stock;
    const raw=[sid,packet.baseDay,prior,packet.day,close];
    const direct=view.closingItem(stock,{...packet,sourceMoves:{[id]:raw}}).previewMove;
    const {stock:t,packet:p,hours}=trailFixture();
    for(const part of [p,...p.trail])delete part.rows[id];
    delete p.moves[id];
    p.isolatedCloses={[id]:[sid,p.day,close,'tencent_close']};
    p.isolatedMoves={[id]:[sid,p.trail.at(-1).day,prior,'tencent',p.day,close,'tencent_close']};
    const isolated=view.closingSeries(p,hours)(t).isolatedClose.move;
    for(const q of [direct,isolated]){
      assert.equal(q.pct,expected);
      assert.ok(q.note.includes(label));
    }
    const nasdaq=read([sid,prior,prior,close,close-prior,expected,1]);
    assert.equal(nasdaq.previewMove.pct,expected);
    assert.equal(nasdaq.previewMove.feed,'Nasdaq');
  }
});

test('仅凭上日两份经核实的收盘可比较源价，不能替代日线或覆盖前收异议',()=>{
  for(const [prior,close,pct] of [[23.83,23.31,-2.18],[11.09,11.09,0]]){
    const {stock:t,packet:p,hours}=trailFixture(),id=t.id,sid=t.securityId;
    const anchor=p.trail.at(-1).day;
    for(const part of [p,...p.trail])delete part.rows[id];
    delete p.moves[id];
    p.isolatedCloses={[id]:[sid,p.day,close,'tencent_close']};
    const pair=[sid,anchor,prior,'paired_close',p.day,close,'tencent_close'];
    p.isolatedMoves={[id]:pair};
    const read=(fields={},record=pair,changes={})=>view.closingSeries(
      {...p,isolatedMoves:{[id]:record},...changes},hours)({...t,...fields});
    const before=JSON.stringify([t,p]),shown=read(),{isolatedClose,...historical}=shown;
    assert.equal(Number(isolatedClose.move.pct.toFixed(2)),pct);
    assert.equal(isolatedClose.move.reference,prior);
    assert.match(isolatedClose.move.note,/上个交易日收盘由腾讯和 Nasdaq 分别核实，缺少日线/);
    assert.deepEqual(t,historical);
    assert.equal(read({missingTradeDays:[anchor]}).isolatedClose.move.reference,prior);
    assert.equal(read({priorCloseDays:[anchor]}).isolatedClose.move,undefined);
    assert.equal(read({missingTradeDays:[p.day]}).isolatedClose,undefined);
    assert.equal(read({},pair,{pendingAdjustments:{[id]:[sid,[[p.day,'split']]]}}).isolatedClose.move,undefined);
    for(const [index,bad] of [[0,'old'],[1,p.baseDay],[3,'unknown'],[5,close+1],[6,'paired_close']]){
      const row=pair.slice();row[index]=bad;
      assert.equal(read({},row).isolatedClose.move,undefined);
    }
    assert.equal(JSON.stringify([t,p]),before);
  }
});

test('上日双源十进制收盘与当日原价恰好可互转为 float32 时仍保留真实微幅涨跌',()=>{
  const {stock,packet:p,hours}=trailFixture(),{id,securityId:sid}=stock,base=p.trail.at(-1).day;
  for(const step of [p,...p.trail])delete step.rows[id];
  delete p.moves[id];
  const move=(prior,close,source='tencent_close',previous='paired_close')=>view.closingSeries({...p,
    isolatedCloses:{[id]:[sid,p.day,close,source]},
    isolatedMoves:{[id]:[sid,base,prior,previous,p.day,close,source]}},hours)(stock).isolatedClose.move;
  for(const whole of [512,1000]){
    const low=whole+.0156,high=whole+.015625;
    assert.equal(Math.fround(low),high);
    for(const source of ['tencent_close','tencent','market_history']){
      const down=move(high,low,source),up=move(low,high,source);
      assert.equal(down.amount,-.000025);
      assert.equal(up.amount,.000025);
      assert.match(down.note,/-0\.000025 美元（微跌）/);
      assert.match(up.note,/\+0\.000025 美元（微涨）/);
      assert.equal(move(low,low,source).pct,0);
    }
    assert.equal(move(low,high,'marketparquet').pct,0);
    assert.equal(move(high,low,'tencent_close','marketparquet').pct,0);
    const normal=closePreview({prior:high,close:low});
    normal.packet.sourceMoves={[id]:[sid,normal.packet.baseDay,high,normal.packet.day,low]};
    assert.equal(view.closingItem(normal.stock,normal.packet).pct,0);
  }
  assert.equal(move(10.06,Math.fround(10.06)).pct,0);
});

test('相邻两个独立收盘价只影响报价，不改变历史日线和累计涨跌',()=>{
  const {stock:t,other,packet:p,hours}=trailFixture(),id=t.id,sid=t.securityId;
  const last=p.trail.at(-1).day;
  for(const part of [p,...p.trail])delete part.rows[id];
  delete p.moves[id];
  p.isolatedCloses={[id]:[sid,p.day,12.1,'tencent_close']};
  const pair=[sid,last,11,'marketparquet',p.day,12.1,'tencent_close'];
  p.isolatedMoves={[id]:pair};
  p.coverage={day:p.day,review:{conflicts:[id]}};
  const before=JSON.stringify([t,p]);
  const read=(args={},stock=t)=>view.closingSeries({...p,...args},hours)(stock);
  const shown=read(),{isolatedClose,...historical}=shown;
  assert.equal(isolatedClose.barDispute,true);
  assert.equal(isolatedClose.move.reference,11);
  assert.ok(Math.abs(isolatedClose.move.pct-10)<1e-9);
  assert.match(isolatedClose.move.note,/源价涨跌.*2026-12-28 收盘 11.00.*2026-12-29 收盘 12.10/);
  assert.deepEqual(historical,t);
  assert.equal(shown.previewMove,undefined);
  assert.equal(shown.previewRow,undefined);
  assert.equal(read({},other).previewRow.at(0),p.day);
  assert.equal(JSON.stringify([t,p]),before);
  for(const [slot,bad] of [[0,'wrong'],[1,p.baseDay],[1,p.trail[0].day],[2,0],[2,-3],[2,'11'],[2,Infinity],
      [2,2**53],[3,'unknown'],[3,'cta_nyse'],[4,last],[5,12.09],[6,'market_history']]){
    const row=pair.slice();row[slot]=bad;
    const close=read({isolatedMoves:{[id]:row}}).isolatedClose;
    assert.equal(close.close,12.1);
    assert.equal(close.move,undefined);
  }
  for(const entry of [undefined,null,[],pair.slice(1),[...pair,0]])
    assert.equal(read({isolatedMoves:{[id]:entry}}).isolatedClose.move,undefined);
  for(const patch of [{priorCloseDays:[last]},{missingTradeDays:[last]}])
    assert.equal(read({},{...t,...patch}).isolatedClose.move,undefined);
  const actions=(day,kind)=>({pendingAdjustments:{[id]:[sid,[[day,kind]]]}});
  assert.equal(read(actions(p.day,'split')).isolatedClose.move,undefined);
  assert.equal(read(actions(p.day,'cash')).isolatedClose.move.reference,11);
  assert.equal(read(actions(last,'split')).isolatedClose.move.reference,11);
  assert.equal(read({coverage:{identityHolds:[id]}}),t);
  assert.equal(read({coverage:{haltedSymbols:[id]}}).isolatedClose,undefined);
  assert.equal(read({coverage:{emptySymbols:[id]}}).isolatedClose,undefined);
  assert.equal(read({isolatedCloses:undefined}),t);
  p.trail[0].rows[id]=[sid,t.first,t.count,10,9,9,9,9,100,'tencent'];
  assert.equal(read().isolatedClose.move,undefined);
});

test('多日原价预览按交易所日历衔接，使用正式目录核历史，只核最后相邻两日的涨跌',()=>{
  const {stock,index,packet,hours}=trailFixture();
  const before=JSON.stringify([stock,packet]);
  assert.equal(view.closingItem(stock,packet),stock);
  // A legacy page ignoring trail still sees the wrong count, even on a flat close.
  const {trail,...legacy}=packet;
  assert.equal(view.closingItem(stock,legacy),stock);
  assert.equal(view.closingItem({...stock,close:11},legacy).previewRow,undefined);
  const extend=view.closingSeries(packet,hours);
  const t=extend(stock),i=extend(index);
  assert.equal(t.confirmed,stock);
  assert.equal(t.count,stock.count+3);
  assert.deepEqual(Array.from(t.previewRows,r=>r[0]),hours.slice(1).map(h=>h[0]));
  assert.equal(t.previewRow,t.previewRows.at(-1));
  const raw=[stock.last,10,10,10,10,100];
  view.compare(t,[raw,...t.previewRows],'source');
  assert.equal(t.previewMove.reference,11);
  assert.equal(t.pct,10);
  assert.equal(t.pair[2],null);
  assert.equal(t.pair[3],null);
  assert.equal(i.confirmed,index);
  assert.equal(i.count,t.count);
  assert.ok(Math.abs(i.pct-10)<1e-9);
  assert.equal(i.previewMove,null);
  const bad=extend(stock);
  view.compare(bad,[raw,bad.previewRow],'source');
  assert.equal(bad.pct,null);
  assert.equal(JSON.stringify([stock,packet]),before);
});

test('跨日待处理的事项保留真实生效日，后续同口径的两日价格正常比较',()=>{
  const {stock,other,packet,hours}=trailFixture();
  const [first,second]=packet.trail;
  packet.pendingAdjustments={
    [stock.id]:[stock.securityId,[[first.day,'cash'],[second.day,'split']]],
    [other.id]:[other.securityId,[['2026-12-25','cash']]]
  };
  delete packet.moves;
  const p=[stock.securityId,second.day,11,packet.day,12.1];
  packet.sourceMoves={[stock.id]:p};
  const read=()=>view.closingSeries(packet,hours)(stock);
  const t=read();
  assert.equal(view.adjustmentNote(t,first.day),first.day+' 现金分配待复权');
  assert.equal(view.adjustmentNote(t,second.day),second.day+' 拆合股待复权');
  assert.equal(view.adjustmentNote(t,packet.day),'');
  assert.equal(view.adjustmentNote(view.closingSeries(packet,hours)(other)),'');
  assert.equal(view.adjustmentNote(t.confirmed),'');
  assert.ok(Math.abs(t.pct-10)<1e-9);assert.equal(t.previewMove.feed,'源价');
  p[1]=packet.baseDay;
  assert.equal(read().pct,null);
  packet.trail[0].rows[stock.id][0]='other';
  assert.equal(read(),stock);
});

test('多日精确涨跌只取最后相邻两日，已知的上日价差也必须来自腾讯',()=>{
  const {stock,other,packet,hours}=trailFixture();
  const move=['issue-B',11,11.001,12.1011,1.1001,10,1];
  packet.trail[1].preciseMoves={[other.id]:move};
  const read=()=>view.closingSeries(packet,hours)(other);
  assert.equal(read().pct,null);
  packet.preciseMoves={[other.id]:move};
  const valid=read();
  assert.equal(valid.pct,10);
  assert.equal(valid.previewMove.reference,11.001);
  assert.equal(valid.previewMove.preciseClose,'12.1011');
  assert.deepEqual(Array.from(valid.previewRows,r=>r[4]),[9,11,12.1]);
  view.compare(valid,valid.previewRows,'source');
  assert.equal(valid.pct,10);
  packet.trail[1].rows[other.id][9]='marketparquet';
  assert.equal(read().pct,null);
  assert.equal(view.closingSeries(packet,hours)(stock).pct,10);
});

test('两日价格核对只读取多日预览末对的日期、来源和价格',()=>{
  const {other,packet,hours}=trailFixture(),id=other.id,last=packet.trail.at(-1);
  const row=['issue-B',11,11.001,12.1011,1.1001,10,1,last.day,'tencent'];
  const read=()=>view.closingSeries(packet,hours)(other);
  last.priceMoves={[id]:row};
  assert.equal(read().pct,null);
  packet.priceMoves=last.priceMoves;
  assert.equal(read().pct,10);
  row[7]=packet.baseDay;assert.equal(read().pct,null);
  row[7]=last.day;row[8]='tencent_close';assert.equal(read().pct,null);
  row[8]='tencent';
  packet.sourceMoves={[id]:['issue-B',last.day,11,packet.day,12.1]};
  assert.equal(read().pct,null);
});

test('任一交易日缺行、错误标识、价量或前日锚只撤销该证券全部预览',()=>{
  for(const hop of [0,1,2]){
    for(const [field,bad] of [[0,'former'],[1,'2024-04-01'],[2,100],[3,99],[4,1],[5,1],
      [6,0],[7,100],[8,0],[8,2.5],[9,'unknown'],[9,'cboe'],[null,null]]){
      const {stock,other,index,packet,hours}=trailFixture();
      const {rows}=[...packet.trail,packet][hop];
      if(field==null)delete rows[stock.id];else rows[stock.id][field]=bad;
      const extend=view.closingSeries(packet,hours);
      assert.equal(extend(stock),stock,hop+' / '+field);
      assert.equal(extend(other).previewRows.length,3);
      assert.equal(extend(index).previewRows.length,3);
    }
    for(const field of ['missingTradeDays','priorCloseDays']){
      const {stock,packet,hours}=trailFixture();
      stock[field]=[hours[hop+1][0]];
      assert.equal(view.closingSeries(packet,hours)(stock),stock);
    }
    const {stock,index,packet,hours}=trailFixture();
    const record=[...packet.trail,packet][hop].rows[index.id];
    for(const [field,value] of [[0,'unexpected'],[2,5+hop],[3,90],[8,0],[9,'tencent_close']]){
      const old=record[field];record[field]=value;
      const extend=view.closingSeries(packet,hours);
      assert.equal(extend(index),index);
      assert.equal(extend(stock).pct,10);
      record[field]=old;
    }
  }
});

test('断档、乱序、重复或缺交易日历的多日包在安装前整体拒绝',()=>{
  const {packet,hours}=trailFixture();
  const [a,b]=packet.trail;
  for(const trail of [null,{},[],[a],[b],[b,a],[a,a],[a,null],[a,{...b,rows:[]}],
      [a,{...b,day:'2026-12-25'}],[a,{...b,day:packet.day}]]){
    assert.throws(()=>view.closingSeries({...packet,trail},hours),/交易日/);
  }
  for(const schedule of [null,[],hours.slice(1),hours.slice(0,-1),[hours[0],hours[2],hours[3]],
    [...hours,hours[2]],[...hours.slice(0,3),[hours[3][0],0,1]]]){
    assert.throws(()=>view.closingSeries(packet,schedule),/交易/);
  }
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

test('旧报价列出末次实际成交日，零量占位不推定无成交，身份冲突单列',()=>{
  const t={...item(),short:'示例'};
  view.apply(t,pair,'forward');
  assert.equal(view.subtitle(t,'2025-04-02'),'示例');
  assert.match(view.subtitle(t,'2025-04-03'),/^2025-04-02 末次成交/);
  view.apply(t,[null,null,null,null,'无成交'],'forward');
  assert.match(view.subtitle(t,'2025-04-03'),/^暂无有效成交记录/);
  assert.equal(view.title(t,'forward'),'暂无有效成交记录');
  assert.match(view.subtitle({...t,identityIssue:'变更'},'2025-04-03'),/^身份待核/);
});

test('目录暂缺不是发行人变更，不把历史收盘、零量占位或 CTA 前收当成今日行情',()=>{
  for(const [reason,label]of [['当期交易所目录未列出','目录未列'],['交易所目录未就绪，暂停合并新日线','目录未就绪']]){
    const t={...item(),short:'样例',identityIssue:reason};
    view.apply(t,pair,'source');
    assert.equal(view.directoryStatus(t),label);
    assert.match(view.subtitle(t,'2025-04-03'),/2025-04-02 历史/);
    assert.match(view.title(t,'source'),/2025-04-02 历史收盘/);
    assert.doesNotMatch(view.title(t,'source'),/日涨跌|身份待核|待复权/);
    assert.equal(t.pct,null);
    assert.equal(t.identityIssue,reason);
    t.priorCloseDays=[pair[0]];
    view.apply(t,pair,'source');
    assert.equal(t.close,null);
    assert.match(view.title(t,'source'),/CTA 仅有前收/);
    assert.doesNotMatch(view.title(t,'source'),/历史收盘/);
    view.apply(t,[null,null,null,null,'暂无有效成交记录'],'forward');
    assert.match(view.title(t,'forward'),/暂无有效成交记录/);
    assert.doesNotMatch(view.subtitle(t,t.last),/身份待核|2025-04-03/);
    assert.equal(view.directoryStatus({...t,id:'i:TEST'}),'');
  }
  for(const identityIssue of ['代码重新出现，证券身份待核实','同代码的发行人 CIK 改变，待核实',
      '同代码的证券名称、股类或交易所变更，待核实','当期交易所目录未列出，另有身份冲突']){
    const t={...item(),short:'样例',identityIssue};
    view.apply(t,pair,'forward');
    assert.equal(view.directoryStatus(t),'');
    assert.match(view.subtitle(t,t.last),/^身份待核/);
    assert.equal(t.pct,null);
  }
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
      const bars=view.series(source,ledger,mode);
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
    const bars=view.series(rows,ledger,mode);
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
});

test('只逆向查找最近两笔成交，跳过零量和指数，不修改原行情',()=>{
  for(const [tail,expected] of [[0,2],[150,152],[2499,2500],[2500,2500]]){
    const raw=Array.from({length:2500},(_,i)=>[String(i),0,0,0,i+1,i<2500-tail?1:0]);
    let reads=0;
    const list=new Proxy(raw,{get(data,key){if(/^\d+$/.test(String(key)))reads++;return data[key]}});
    view.compare({id:'i:SPX'},list,'source');
    assert.equal(reads,0);
    const t=item();
    view.compare(t,list,'source');
    assert.equal(reads,expected);
    assert.equal(t.close,tail===2500?undefined:2500-tail);
    if(tail>=2499)assert.equal(t.pct??null,null);
  }
});

test('不对存疑期间显示日涨跌或以占位记录为后复权基准',()=>{
  const t=item();
  view.apply(t,[...pair.slice(0,3),null,'跨期比较待核实'],'forward');
  assert.equal(t.pct,null);
  const zero=[[...rows[0]],rows[1],rows[2]];
  zero[0][5]=0;
  assert.equal(view.series(zero,ledger,'backward')[1][4],6.25);
  const cut=view.series(rows,{...ledger,blocked:[['2025-04-02','核实中']]},'forward');
  assert.equal(cut[0][0],'2025-04-02');
  assert.equal(view.series(rows,{...ledger,usableFrom:'9999-12-31'},'forward').length,0);
  assert.throws(()=>view.apply(t,['2025-04-04',6,5,5,''],'source'));
  view.apply(t,pair,'forward');
  assert.throws(()=>view.compare(t,rows,'forward'),/复权基准/);
});

test('正式行情按交易日和证券身份核对独立前收，复权基准与缺失日线保持原状',()=>{
  const base='2026-12-30',day='2026-12-31',code='s:X',sid='issue-A';
  const metadata={version:8,identityRevision:'issue',priorRevision:'gaps'};
  const catalog={...metadata,asof:day,marketHours:[base,day].map(d=>
    [d,Date.parse(d+'T14:30:00Z')/1000,Date.parse(d+'T21:00:00Z')/1000])};
  for(const [prior,close,result] of [[23.83,23.31,'-2.18%'],[11.09,11.09,'0.00%'],[.16,.165,'+3.13%']]){
    const t={...item(),last:day,missingTradeDays:[base]};
    const original=[day,close,null,null,'比较区间含缺失日线，涨跌待核'];
    view.apply(t,original,'forward');
    const values=[sid,base,prior,'paired_close',day,close,'tencent_close'];
    const basis={...metadata,revision:'action',through:day,officialMoves:{[code]:values}};
    const move=view.officialMove(t,basis,catalog);
    assert.equal(vm.runInContext('percent',scope)(move.pct),result);
    assert.equal(t.pct,null);
    assert.equal(t.pair,original);
    assert.equal(move.reference,prior);
    assert.equal(move.official,true);
    for(const changes of [{previewDay:day},{asof:base},{marketHours:[]},{version:9},{identityRevision:'old'},
       {priorRevision:'old'},{marketHours:[...catalog.marketHours,...catalog.marketHours]}])
      assert.equal(view.officialMove(t,basis,{...catalog,...changes}),null);
    for(const changes of [{missingTradeDays:[]},{missingTradeDays:[base,day]},{priorCloseDays:[base]},
      {securityId:'another'},{identityIssue:'held'},{pair:[day,close,prior,prior,'']},{pendingAdjustments:[[day,'cash']]}])
      assert.equal(view.officialMove({...t,...changes},basis,catalog),null);
    for(const [i,v] of [[0,null],[1,'2026-12-29'],[2,-1],[2,NaN],[2,'11.09'],[3,'tencent_close'],
       [4,base],[5,12],[6,'adjusted'],[7,17]]){
      const bad=values.slice();bad[i]=v;
      assert.equal(view.officialMove(t,{...basis,officialMoves:{[code]:bad}},catalog),null);
    }
  }
});
