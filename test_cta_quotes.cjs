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
    ResizeObserver:class{observe(){}},CustomEvent:class{constructor(type,{detail}){Object.assign(this,{type,detail})}},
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
  return {run,status,html:id=>el(id).innerHTML};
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
