const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

function fixture(published=false){
  const nodes=new Map(),listeners={};
  function el(id){
    if(!nodes.has(id))nodes.set(id,{id,value:'',dataset:{},style:{},children:[],lastElementChild:{},parentElement:{},
      classList:{toggle(){},contains(){return false}},contains(){return false},querySelectorAll(){return []},
      querySelector:q=>q==='h3'?el('heading'):null,addEventListener(){},setAttribute(){},removeAttribute(){},hasAttribute:()=>false,
      getContext:()=>({}),replaceChildren(){},append(){},remove(){}});
    return nodes.get(id);
  }
  el('pickGroups').children=[{dataset:{group:'pass'},querySelector:()=>el('total'),setAttribute(){}}];
  el('html').hasAttribute=name=>published&&name==='data-published';
  const minutes={list(){},watch(){return null},header(){return null},liveHeader:()=>true,current:()=>true};
  const window={matchMedia:()=>({addEventListener(){}}),createMinuteView:()=>minutes,
    dreamProfile:published?{get:(_,fallback)=>fallback,status:()=>'saved'}:null,
    liveQuotes:{create:()=>({quote:()=>null})},
    companySearch:{normalize:x=>x,createLookup:map=>()=>[...map.values()]},
    addEventListener:(name,f)=>(listeners[name]??=[]).push(f),
    dispatchEvent:event=>listeners[event.type]?.forEach(f=>f(event))};
  const env=vm.createContext({window,minutesStub:minutes,AbortController,addEventListener(){},
    setTimeout:()=>1,clearTimeout(){},getComputedStyle:()=>({display:'none'}),
    document:{documentElement:el('html'),getElementById:el,querySelector:el,querySelectorAll:()=>[],
      createElement:el,addEventListener(){}},
    icon:()=>'',logo:()=>'',setupWatchlist:()=>()=>{},createMarketSync:()=>({}),createLocalLists:()=>({}),
    ResizeObserver:class{observe(){}},CustomEvent:class{constructor(type,{detail}={}){Object.assign(this,{type,detail})}},
    requestAnimationFrame:()=>1});
  const run=code=>vm.runInContext(code,env);
  for(const script of ['chart','quotes','updates','app']){
    run(readFileSync(join(__dirname,'web',script+'.js'),'utf8').replace(/^boot\(\);$/m,''));
  }
  run("window.asof='2026-12-29';catalogVersion=2;identityRevision='issuer';catalogRevision='cloud';"+
    "const t={id:'s:QA',symbol:'QA',name:'Example Inc.',short:'Example',category:'equity_candidate',"+
    "exchange:'NYSE',securityId:'new',last:window.asof,quoteDay:window.asof,close:11,pct:0,pair:[window.asof,11,11,11,'']};"+
    "byId.set(t.id,t);byId.set('s:QB',{...t,id:'s:QB',symbol:'QB',securityId:'other',close:15,pct:4});"+
    "selected=t.id;watch=historyOrder=[...byId.keys()];screenLists.set('pass',new Set(watch));"+
    "const rows=[['2025-12-29',11,11,11,11,100,'test',false],"+
    "['2026-12-28',11,11,11,11,200,'test',false],[window.asof,11,11,11,11,123,'test',false]];"+
    "chart.install(t,rows,{id:t.id,securityId:t.securityId,rows,version:2,cloudRevision:'cloud'});"+
    "sortBy='close';drawList();drawQuote(t);renderResults()");
  function status(changes={}){
    const update={day:'2026-12-29',version:2,identityRevision:'issuer',cloud:{revision:'cloud'},
      stocks:2,stockTotal:2,indices:0,indexTotal:0,review:{priorCloseOnly:['s:QA']},...changes};
    run('updatePanel.render('+JSON.stringify(update)+')');
  }
  return {run,status,html:id=>el(id).innerHTML,el};
}

test('late CTA receipt masks daily quotes and sort values but keeps volume and original bars',()=>{
  const {run,status,html}=fixture();
  const raw=run('JSON.stringify([t,rows])');
  assert.match(html('quote'),/0\.00%/);
  status();
  for(const id of ['results','instruments','quote']){
    assert.match(html(id),/CTA 仅有前收/);
    assert.doesNotMatch(html(id),/0\.00%/);
  }
  assert.match(html('quote'),/成交量.*0\.0123万/);
  assert.doesNotMatch(html('quote'),/<strong>11\.00|开盘<\/small><b[^>]*>11\.00/);
  assert.doesNotMatch(html('results'),/11\.00/);
  for(const tab of ['watch','history','screen']){
    run("tab='"+tab+"';drawList()");
    assert.doesNotMatch(html('instruments'),/11\.00|0\.00%/);
    assert.match(html('instruments'),/15\.00.*CTA 仅有前收/);
    assert.equal(run('visibleIds[0]'),'s:QB');
  }
  assert.equal(run('JSON.stringify([t,rows])'),raw);
  status({review:{}});
  for(const id of ['results','instruments','quote'])assert.match(html(id),/0\.00%/);
});

test('the review must match the catalog, day, stock identity and displayed daily series',()=>{
  const {run,status,html}=fixture();
  for(const change of [{version:3},{day:'2026-12-28'},{cloud:{revision:'next'}},{cloud:null},{identityRevision:'retired'}]){
    status();status(change);
    for(const id of ['results','instruments','quote'])assert.doesNotMatch(html(id),/CTA 仅有前收/);
  }
  status();
  for(const field of ["securityId:'old'","securityId:''","identityIssue:'待核'","previewRow:rows[1]",
                      "last:'2026-12-28'","quoteDay:'2026-12-28'"]){
    assert.equal(run('priorCloseOnly({...t,'+field+'})'),false,field);
  }
  run("chart.source.securityId='old';drawQuote(t)");
  assert.doesNotMatch(html('quote'),/CTA 仅有前收/);
});

test('a local review carries through the current week, month, quarter and year without inventing returns',()=>{
  const {run,status,html}=fixture();
  run("catalogRevision='';delete chart.source.cloudRevision");
  status({cloud:null});
  for(const cycle of ['week','month','quarter','year']){
    run("chart.changeCycle('"+cycle+"');drawQuote(t)");
    assert.match(html('quote'),/价格待核/);
    assert.match(html('quote'),/<strong>11\.00<\/strong>/);
    assert.match(html('quote'),/成交量.*0\.0323万/);
    assert.doesNotMatch(html('quote'),/0\.00%/);
    assert.equal(run('chart.dailyNote(0)'),'');
  }
  status({cloud:null,review:{}});
  assert.match(html('quote'),/0\.00%/);
  assert.doesNotMatch(html('quote'),/价格待核/);
});

test('a late review leaves intraday watch rows and the selected intraday panel alone',()=>{
  const {run,status,html}=fixture();
  run("minutesStub.watch=()=>({close:19,pct:5,title:'实时'});minutesStub.header=()=>'<b>19.00 实时</b>'");
  status();
  for(const id of ['instruments','quote']){
    assert.match(html(id),/19\.00/);
    assert.doesNotMatch(html(id),/CTA 仅有前收/);
  }
  assert.match(html('results'),/CTA 仅有前收/);
});

test('a live trade wins until it expires, then the daily quote stays masked',()=>{
  const {run,status,html}=fixture(true);
  run("live.quote=()=>({id:t.id,price:18,day:'2026-12-30',live:true,label:'实时',title:'实时',stamp:'10:30'})");
  status();
  assert.match(html('quote'),/18\.00.*实时/);
  assert.doesNotMatch(html('quote'),/CTA 仅有前收/);
  run('live.quote=()=>null;streamPanel(t)');
  assert.match(html('quote'),/CTA 仅有前收/);
  assert.doesNotMatch(html('quote'),/0\.00%/);
});

function rolled({tradeGap=false,missing=tradeGap,tail=false,extra=false}={}){
  const f=fixture();
  f.run(`
    const prior='2026-12-29';
    t.${tradeGap?'missingTradeDays':'priorCloseDays'}=[prior];t.first=rows[0][0];
    if(${missing})rows.pop();
    if(!${tail})rows.push(['2026-12-30',11,13,10,12,145,'test',false]);
    if(${extra})rows.push(['2026-12-31',12,16,11,15,166,'test',false]);
    t.count=rows.length;t.last=rows.at(-1)[0];window.asof='2026-12-31';
    const quote=${extra}?[t.last,15,12,12,'']:${tail}?
      (${missing}?[t.last,11,11,11,'']:[t.last,null,null,null,'CTA 仅有前收']):
      [t.last,12,null,null,'${tradeGap?'比较区间含缺失日线，涨跌待核':'CTA 仅有前收，比较待核'}'];
    const setup=()=>{
      view.apply(t,quote,'source');view.compare(t,rows,'source');
      chart.install(t,rows,{...chart.source,rows});drawQuote(t);drawList();renderResults()
    };
    const hover=i=>chart.describe({active:i,enabled:[],hasVol:true,split:300,x:140,H:450,W:320,cursor:true,fmt:String});
    prefs.tooltip=true;setup();
  `);
  return f;
}

test('CTA evidence survives date rollover and hides only affected returns, including a missing bar',()=>{
  for(const missing of [false,true]){
    const {run,html,status}=rolled({missing,extra:true});
    const raw=run('JSON.stringify(rows)');
    status({review:{}});
    if(!missing){
      run('hover(2)');
      assert.match(html('hover'),/收盘.*>11<.*涨跌幅.*>—<.*CTA 仅有前收/);
    }
    run('hover(chart.rows.length-2)');
    assert.match(html('hover'),/收盘.*>12<.*涨跌幅.*>—<.*2026-12-29.*CTA 仅有前收/);
    run('hover(chart.rows.length-1)');
    assert.match(html('hover'),/25\.00%/);
    assert.doesNotMatch(html('hover'),/CTA/);
    assert.match(html('quote'),/25\.00%/);
    for(const cycle of ['week','month','quarter','year']){
      run("chart.changeCycle('"+cycle+"');drawQuote(t);hover(chart.rows.length-1)");
      assert.match(html('quote'),/价格待核/);
      assert.match(html('hover'),/涨跌幅.*>—<.*CTA/);
      assert.equal(run('chart.dailyNote(0)'),'');
    }
    assert.equal(run('JSON.stringify(rows)'),raw);
  }
});

test('a stale CTA-only last record and a later missing CTA day are dated separately from real daily prices',()=>{
  for(const missing of [false,true]){
    const {run,html,el}=rolled({missing,tail:true});
    for(const id of ['quote','results','instruments']){
      assert.match(html(id),/CTA 仅有前收/);
      assert.match(html(id),/2026-12-29/);
      if(!missing)assert.doesNotMatch(html(id),/11\.00|0\.00%/);
    }
    if(missing){
      assert.match(html('quote'),/<strong>11\.00/);
      assert.equal(el('barStamp').dateTime,'2026-12-28');
    }else assert.doesNotMatch(el('barStamp').title,/有效交易日/);
    run('hover(chart.rows.length-1)');
    assert.match(html('hover'),/CTA 仅有前收/);
  }
});

test('a verified close after CTA remains visible without a misleading previous close or recalculated change',()=>{
  for(const missing of [false,true]){
    const {run,html}=rolled({missing});
    assert.match(html('quote'),/2026-12-29 CTA 仅有前收.*<strong>12\.00.*前收待核/);
    for(const id of ['instruments','results'])assert.match(html(id),/12\.00.*涨跌待核/);
    assert.doesNotMatch(html('quote'),/9\.09%|昨收<\/small><b[^>]*>11\.00/);
    for(const mode of ['source','forward','backward']){
      run("view.apply(t,quote,'"+mode+"');view.compare(t,rows,'"+mode+"')");
      assert.equal(run('t.pct'),null);
      assert.equal(run('t.close'),12);
    }
    run("delete t.pair;t.pct=9;view.compare(t,rows,'source')");
    assert.equal(run('t.pct'),null);
    assert.equal(run('t.close'),12);
    run("chart.source.securityId='former'");
    assert.equal(run("chart.hasPriorCloseOnly(prior)"),false);
  }
});

test('a positive trade without a daily bar blocks only comparisons crossing that date',()=>{
  const {run,html}=rolled({tradeGap:true});
  assert.match(html('quote'),/2026-12-29.*缺少日线.*<strong>12\.00.*前收待核/);
  assert.match(html('quote'),/成交量.*0\.0145万/);
  assert.doesNotMatch(html('quote'),/CTA|9\.09%|昨收<\/small><b[^>]*>11\.00/);
  for(const id of ['results','instruments']){
    assert.match(html(id),/12\.00.*涨跌待核/);
    assert.doesNotMatch(html(id),/CTA/);
  }
  assert.equal(run('priorCloseOnly(t,prior)||chart.hasPriorCloseOnly(prior)'),false);
  for(const mode of ['source','forward','backward']){
    run("view.apply(t,quote,'"+mode+"');view.compare(t,rows,'"+mode+"')");
    assert.equal(run('t.pct'),null);
    assert.equal(run('t.close'),12);
  }
  run("delete t.pair;t.pct=9;view.compare(t,rows,'source')");
  assert.equal(run('t.pct'),null);
  run("chart.source.securityId='former'");
  assert.equal(run('chart.priorSpan(2)'),'');
});

test('the next real close restores the day comparison while the affected week through year stay marked',()=>{
  const {run,html}=rolled({tradeGap:true,extra:true});
  assert.match(html('quote'),/25\.00%/);
  run('hover(2)');
  assert.match(html('hover'),/收盘.*>12<.*涨跌幅.*>—<.*2026-12-29.*缺少日线/);
  assert.doesNotMatch(html('hover'),/CTA/);
  run('hover(3)');
  assert.match(html('hover'),/25\.00%/);
  for(const cycle of ['week','month','quarter','year']){
    run("chart.changeCycle('"+cycle+"');drawQuote(t);hover(chart.rows.length-1)");
    assert.match(html('quote'),/价格待核/);
    assert.match(html('hover'),/涨跌幅.*>—<.*2026-12-29.*缺少日线/);
    assert.doesNotMatch(html('hover'),/CTA/);
  }
  run("delete t.missingTradeDays;chart.changeCycle('day');setup();hover(2)");
  assert.match(html('hover'),/9\.09%/);
});

test('a year-end gap affects its own period and only the comparison in the next period',()=>{
  for(const tradeGap of [true,false]){
    const {run,html}=rolled({tradeGap,missing:true});
    run(`
      t.${tradeGap?'missingTradeDays':'priorCloseDays'}=['2026-12-31'];
      rows.push(['2027-01-04',14,15,13,14,112,'test',false]);
      t.last=window.asof=rows.at(-1)[0];t.count=rows.length;
      view.apply(t,[t.last,14,null,null,'涨跌待核'],'source');
      view.compare(t,rows,'source');
      chart.install(t,rows,{...chart.source,rows});
    `);
    for(const cycle of ['week','month','quarter','year']){
      run("chart.changeCycle('"+cycle+"');drawQuote(t);hover(chart.rows.length-1)");
      for(const id of ['quote','hover']){
        assert.match(html(id),/2026-12-31 .*上期收盘待核，暂不比较涨跌/);
        assert.doesNotMatch(html(id),/本期/);
      }
      assert.match(html('hover'),/收盘.*>14<.*涨跌幅.*>—</);
      run('hover(chart.rows.length-2)');
      assert.match(html('hover'),tradeGap?/本期价量不完整/:/本期价格待核/);
      assert.doesNotMatch(html('hover'),/上期收盘待核/);
    }
  }
});

test('a later missing trade keeps the last available daily price dated separately',()=>{
  const {run,html,el}=rolled({tradeGap:true,tail:true});
  assert.equal(el('barStamp').dateTime,'2026-12-28');
  run('hover(1)');
  for(const id of ['quote','instruments','results','hover']){
    assert.match(html(id),/2026-12-29.*缺少日线/);
    assert.doesNotMatch(html(id),/CTA|无成交|2026-12-28 末次成交/);
  }
  assert.match(html('quote'),/<strong>11\.00/);
});

test('actions detail distinguishes a carried record, a missing session and a later verified close',()=>{
  for(const [args,expected] of [
    [{tail:true},/源行情记录 2026-12-29.*CTA 仅有前收/],
    [{tail:true,missing:true},/最近成交 2026-12-28 · 收盘 11\.00.*2026-12-29 CTA 仅有前收/],
    [{tail:true,tradeGap:true},/末次日线 2026-12-28 · 收盘 11\.00.*2026-12-29.*缺少日线/],
    [{tradeGap:true},/最近成交 2026-12-30 · 收盘 12\.00.*复权比较基准 —.*缺失日线/],
    [{missing:true},/最近成交 2026-12-30 · 收盘 12\.00.*复权比较基准 —.*CTA 仅有前收/]
  ]){
    const {run,html,el}=rolled(args);
    run("function createReview(){};marketSync.connect=marketSync.check=()=>{}");
    for(const id of ['screenDlg','actionDlg']){
      el(id).querySelector=()=>el('dismiss');
      el(id).showModal=()=>el(id).open=true;
    }
    run(readFileSync(join(__dirname,'web','screen.js'),'utf8'));
    el('eventsOpen').onclick();
    assert.match(html('actionBody'),expected);
    assert.doesNotMatch(html('actionBody'),/最近成交 2026-12-29/);
    if(args.tradeGap)assert.doesNotMatch(html('actionBody'),/CTA/);
  }
});

test('changing only priorRevision refreshes local catalogs and mismatched quotes cannot replace the last good list',async()=>{
  const {run,html}=fixture();
  await run(`
  marketSync.check=minutesStub.reset=()=>{};
  Object.assign(lists,{attach(){},list:()=>[t.id],replaced:()=>[]});
  window.companySearch.labels=()=>[];function marketRead(){return Promise.resolve({})}
  select=tape=()=>{};let generation='a',quotesGeneration='a',count=0;
  load=async url=>{
    const packet={version:2,identityRevision:'issuer',cloudRevision:'cloud',priorRevision:generation};
    if(url==='/api/instruments'){
      count++;
      return {...packet,items:[{...t,priorCloseDays:generation==='a'?[window.asof]:undefined,
        missingTradeDays:generation==='b'?['2026-12-28']:undefined}],asof:window.asof}
    }
    if(url==='/api/quotes')return {...packet,priorRevision:quotesGeneration,quotes:{[t.id]:generation==='a'?
      [window.asof,null,null,null,'CTA']:generation==='b'?[window.asof,11,null,null,'比较区间含缺失日线，涨跌待核']:t.pair}};
    return null;
  };
  const refresh=()=>applyMarketUpdate({day:window.asof,version:2,identityRevision:'issuer',cloud:{revision:'cloud'},priorRevision:generation,
    stocks:1,stockTotal:1,indices:0,indexTotal:0,review:{}},()=>true,{signal:new AbortController().signal});
  refresh()
  `);
  assert.equal(run('count'),1);
  assert.match(html('instruments'),/CTA 仅有前收/);
  await run('refresh()');
  assert.equal(run('count'),1);
  await assert.rejects(run("generation='';refresh()"),/行情目录和复权基准正在更新/);
  assert.equal(run('priorRevision'),'a');
  assert.match(html('instruments'),/CTA 仅有前收/);
  await run("generation=quotesGeneration='b';refresh()");
  assert.equal(run('priorRevision'),'b');
  assert.match(html('instruments'),/缺失日线.*11\.00.*涨跌待核/);
  assert.doesNotMatch(html('instruments'),/CTA/);
  await run("generation=quotesGeneration='';refresh()");
  assert.equal(run('priorRevision'),'');
  assert.match(html('instruments'),/0\.00%/);
  assert.doesNotMatch(html('instruments'),/CTA/);
});

test('prior-only dates bind the action ledger and cannot validate a preview or a recycled ticker',()=>{
  const {run}=rolled({tail:true});
  run(`
    const reply={...chart.source},ledger={id:t.id,securityId:t.securityId};
    const verify=patch=>view.verify(t,reply,{...ledger,...patch});
    const preview={baseDay:t.last,day:'2026-12-31',rows:{
      [t.id]:[t.securityId,t.first,t.count,11,11,12,10,12,100,'test']}};
    const previewed=days=>!!view.closingItem({...t,close:11,priorCloseDays:days},preview).previewRow;
  `);
  assert.equal(run("verify({priorCloseDays:[t.last]})"),true);
  assert.equal(run("verify({})"),false);
  assert.equal(run("verify({priorCloseDays:['2026-12-28']})"),false);
  assert.equal(run("verify({securityId:'former',priorCloseDays:[t.last]})"),false);
  assert.equal(run("previewed([t.last])"),false);
  assert.equal(run("previewed(['2026-12-30'])"),false);
  assert.equal(run("previewed(['2026-12-28'])"),true);
  assert.equal(run("view.priorDay({...t,issueStart:'2026-12-30'},t.last)"),'');
  assert.equal(run("view.priorDay({...t,id:'i:QA'},t.last)"),'');
  assert.equal(run("view.priorDay({...t,securityId:null},t.last)"),'');
  run("delete t.priorCloseDays");
  assert.equal(run("verify({})"),true);
  assert.equal(run("verify({priorCloseDays:[t.last]})"),false);
});

test('missing trades require the same dated ledger and listing, independently of CTA evidence',()=>{
  const {run}=rolled({tradeGap:true,tail:true});
  run(`
    const ledger={id:t.id,securityId:t.securityId};
    const verify=(days,patch={})=>view.verify(t,chart.source,{...ledger,missingTradeDays:days,...patch});
    const preview={baseDay:t.last,day:'2026-12-30',rows:{
      [t.id]:[t.securityId,t.first,t.count,11,11,12,10,12,100,'test']}};
  `);
  assert.equal(run("verify([prior])"),true);
  assert.equal(run("verify()"),false);
  assert.equal(run("verify(['2026-12-30'])"),false);
  assert.equal(run("verify([prior],{securityId:'old'})"),false);
  assert.equal(run("view.verify({...t,missingTradeDays:[t.last]},chart.source,{...ledger,missingTradeDays:[t.last]})"),false);
  assert.equal(run("view.verify({...t,missingTradeDays:[prior,prior]},chart.source,{...ledger,missingTradeDays:[prior,prior]})"),false);
  assert.equal(run("!!view.closingItem(t,preview).previewRow"),false);
  assert.equal(run("view.laterPrior(t,window.asof)"),'');
  assert.equal(run("view.laterGap(t,window.asof)"),'2026-12-29');
  assert.equal(run("view.missingDay({...t,issueStart:'2026-12-30'},prior)"),'');
  assert.equal(run("view.missingDay({...t,id:'i:QA'},prior)"),'');
  run("t.priorCloseDays=[prior]");
  assert.equal(run("verify([prior],{priorCloseDays:[prior]})"),false);
  run("delete t.priorCloseDays;delete t.missingTradeDays");
  assert.equal(run("verify([prior])"),false);
  assert.equal(run("verify()"),true);
  assert.equal(run("!!view.closingItem(t,preview).previewRow"),true);
});

test('a missing trade never supplies an intraday base, while the next close and valuation remain usable',()=>{
  const {run,el}=rolled({tradeGap:true});
  for(const script of ['sessions','live','valuation'])run(readFileSync(join(__dirname,'web',script+'.js'),'utf8'));
  run(`
    const model=window.marketSessions;
    const [,gap,after,next]=model.calendar([28,29,30,31].map(n=>['2026-12-'+n,
      ...['14:30','21:00'].map(s=>Date.parse('2026-12-'+n+'T'+s+':00Z')/1000)]));
    const ledger={through:after.day,events:[],blocked:[],issues:[],missingTradeDays:[gap.day]};
    const decode=(s,previous,feed='yahoo')=>model.decode({id:t.id,securityId:t.securityId,version:2,received:s.end,feed,series:{
      symbol:'QA',rows:[[s.open+60,12.5],[s.close+60,13]],regular:12,regularTime:s.close,previous}},t,s,2,rows,ledger);
    const tick=(s,previous)=>{
      const book=window.liveQuotes.book(s,2,'cloud',id=>byId.get(id),()=>false);
      book.add({id:t.id,price:13,prev:previous,ts:s.open+60,delayed:false},new Map([[t.id,t.securityId]]),'stream',s.open+60);
      return book.read(t,s.open+60,true);
    };
    const pe=window.valuationView.create(()=>Promise.resolve({}));
    pe.install(t,2,'cloud',after.day,priorCloseOnly(t),ledger);
  `);
  assert.equal(el('peSummary').hidden,false);
  for(const feed of ['recent','yahoo']){
    assert.equal(run("decode(gap,11,'"+feed+"').base.close"),null);
    assert.equal(run("decode(after,11,'"+feed+"').summaries.regular.pct"),null);
    assert.equal(run("decode(after,11,'"+feed+"').summaries.post.ref"),12);
  }
  assert.equal(run("decode(next,12).base.previous"),12);
  assert.equal(run("tick(next,12).ref"),12);
  run("t.quoteDay=t.last=gap.previous;t.close=11;t.pair=[t.last,11,11,11,''];t.quoteNote=''");
  assert.equal(run('tick(gap,11).ref'),null);
  assert.equal(run('decode(gap,11).base.confirmedPrevious'),false);
  run('delete t.missingTradeDays');
  assert.equal(run('tick(gap,11).ref'),11);
  assert.equal(run('decode(gap,11).base.confirmedPrevious'),true);
});

test('a CTA-only date is never a session reference, even when archived, independently quoted or repeated live',()=>{
  const {run}=fixture();
  for(const script of ['sessions','live'])run(readFileSync(join(__dirname,'web',script+'.js'),'utf8'));
  run(`
    const model=window.marketSessions;
    const [,before,after]=model.calendar(['2026-12-28','2026-12-29','2026-12-30'].map(d=>[d,...['14:30','21:00'].map(s=>Date.parse(d+'T'+s+':00Z')/1000)]));
    t.first=rows[0][0];t.priorCloseDays=[before.day];
    const decode=(s,feed='recent')=>model.decode({id:t.id,securityId:t.securityId,version:2,received:s.end,feed,series:{
      symbol:'QA',rows:[[s.open+60,12]],regular:11,regularTime:s.close,previous:11}},t,s,2,[...rows,[after.day,11,12,11,11,27]],{through:s.day,events:[],blocked:[]});
    const book=window.liveQuotes.book(after,2,'cloud',id=>byId.get(id),()=>false);
    book.add({id:t.id,price:12,prev:11,ts:after.open+60,delayed:false},new Map([[t.id,t.securityId]]),'stream',after.open+60);
    const tick=()=>book.read(t,after.open+60,true);
  `);
  for(const feed of ['recent','yahoo']){
    assert.equal(run("decode(before,'"+feed+"').base.close"),null);
    assert.equal(run("decode(before,'"+feed+"').points.regular.length"),1);
    assert.equal(run("decode(after,'"+feed+"').base.previous"),null);
    assert.equal(run("decode(after,'"+feed+"').summaries.regular.pct"),null);
    assert.equal(run("decode(after,'"+feed+"').base.close"),11);
  }
  assert.equal(run('tick().price'),12);
  assert.equal(run('tick().ref'),null);
  assert.equal(run('tick().pct'),null);
  run('t.priorCloseDays=[before.previous]');
  assert.equal(run('decode(after).base.previous'),11);
  assert.equal(run('tick().ref'),11);
  assert.ok(run('tick().pct')>0);
});

test('a missing last session in a calendar period blocks that period and an adjoining comparison only',()=>{
  const {run}=rolled({tail:true,missing:true});
  run(`
    rows.push(['2027-01-05',11,12,10,12,180],['2027-01-12',12,15,12,15,160]);
    window.asof=t.last=rows.at(-1)[0];
    view.apply(t,[t.last,15,12,12,''],'source');
    chart.install(t,rows,chart.source);
  `);
  for(const cycle of ['week','month','quarter','year']){
    run("chart.changeCycle('"+cycle+"')");
    assert.equal(run('chart.priorSpan(1)'),'2026-12-29');
    assert.equal(run('chart.previousClose(1)'),null);
    assert.equal(run('chart.previousClose(2)'),null);
    if(cycle==='week')assert.equal(run('chart.previousClose(3)'),12);
    assert.equal(run('chart.dailyNote(0)'),'');
  }
  run("chart.changeCycle('day')");
  assert.equal(run('chart.previousClose(1)'),11);
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.previousClose(3)'),12);
});

test('an issue with only placeholders cannot be labeled no trades after positive CTA volume',async()=>{
  const {run,el,html}=fixture();
  await run(`
    const placeholders=rows.map(r=>{const b=[...r];b[5]=0;b[7]=true;return b;});
    t.first=rows[0][0];t.count=rows.length;t.priorCloseDays=[window.asof];
    chart.ctx.clearRect=minutesStub.loading=minutesStub.install=()=>{};
    view.apply(t,[null,null,null,null,'无成交'],'source');
    cache.set(t.id,{reply:{...chart.source,rows:placeholders},ledger:{events:[],issues:[],through:t.last,priorCloseDays:t.priorCloseDays}});
    select(t.id,false,true)
  `);
  run('renderResults()');
  assert.match(el('notice').textContent,/2026-12-29 有成交量，CTA 仅有前收/);
  for(const id of ['instruments','results']){
    assert.match(html(id),/CTA 仅有前收/);
    assert.doesNotMatch(html(id),/无成交/);
  }
});
