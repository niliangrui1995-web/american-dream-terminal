const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const asset = file => readFileSync(join(__dirname, 'web', file), 'utf8');

// Exercise the actual poller and comparison controls, including mixed HTML/JS releases.
function fixture(oldPage=false){
  const elements=new Map(), listeners={};
  function node(tag){
    return {tag,children:[],dataset:{},parentElement:{},hidden:true,value:'',listeners:{},
      addEventListener(name,fn){this.listeners[name]=fn},
      setAttribute(name,value){this[name]=value},
      replaceChildren(...nodes){this.children=nodes},
      append(...nodes){this.children.push(...nodes)},
      querySelector(q){return q==='[data-dismiss]'?{}:null}
    };
  }
  function $(id){
    if(oldPage&&id==='screenGaps')return null;
    if(!elements.has(id))elements.set(id,node(id));
    return elements.get(id);
  }
  let poll,reply,generation=0;
  const ctx={$,document:{createElement:node,querySelectorAll:()=>[]},window:{addEventListener(name,fn){listeners[name]=fn}},
    marketSync:{connect(fn){poll=fn},check(){}},load:async()=>reply,
    createReview:()=>({setReport(){},text:String,viewed:()=>false}),reviewUI:null,reviewGroups:new Map(),
    reviewNote:()=>'',reviewPath:()=>'',reviewScores:()=>'',companyMark:()=>'',starButton:()=>'',icon:()=>'',
    screenLists:new Map(),screenBadges:new Map(),pickNotice:'',tab:'watch',selected:'',screenSequence:null,
    catalogVersion:1,catalogRevision:'',cache:new Map(),identityRevision:'qa',endScreenSequence(){},
    byId:new Map([['s:ABC',{id:'s:ABC',securityId:'abc',last:'2026-12-29'}]]),
    view:{capRange:()=>({}),capTitle:()=>'',capInYi:String},get:()=>null,
    qty:String,price:String,volume:String,normal:String,escapeHTML:String};
  vm.runInNewContext(asset('screen.js'),ctx);
  $('screenDlg').open=true;
  async function refresh(history,{preliminary=true,stale=false,running=false}={}){
    const meta={title:'Test',rules:[],branches:{}};
    const state={day:'2026-12-29',version:1,signature:'gaps',generated:++generation,
      ready:true,preliminary,stale,running,waitingFor:['待核验']};
    const row={symbol:'ABC',securityId:'abc',status:'pass',last:state.day,close:10,volume:50,
      marketCap:1e10,hits:['MRGC'],values:[],issues:[],notes:[]};
    reply={...state,meta,history,rows:[row],total:1,covered:1,samples:{},counts:{},
      comparison:{meta,counts:{},changes:{},added:[],removed:[]}};
    assert.equal(await poll(state,false,()=>true),undefined);
  }
  return {$,refresh,listeners,groups:()=>$('screenGapGroups').children.map(el=>el.textContent)};
}

test('only unresolved daily bars appear, grouped separately from confirmed no-trade listings',async()=>{
  const {$,refresh,groups}=fixture();
  await refresh({missingDaily:['KBR.V','OTHER','TZIC.V'],pendingListings:['KBR.V','CLEARED','TZIC.V']});
  assert.equal($('screenGaps').hidden,false);
  assert.match($('screenGapSummary').textContent,/KBR\.V.*OTHER.*TZIC\.V/);
  assert.deepEqual(groups(),['暂无首根日线 · 2 只','KBR.V　TZIC.V','缺当日日线 · 1 只','OTHER']);
  $('screenGaps').open=true;
  $('screenCompare').onclick();
  assert.equal($('screenCompare')['aria-pressed'],'true');
  assert.equal($('screenGaps').open,true);
  assert.doesNotMatch(groups().join(''),/CLEARED/);
  await refresh({missingDaily:['NEW'],pendingListings:[]});
  assert.equal($('screenGaps').open,false);
  assert.deepEqual(groups(),['缺当日日线 · 1 只','NEW']);
});

test('CTA prior-close-only symbols split existing gaps without adding covered listings',async()=>{
  const {$,refresh,groups}=fixture();
  await refresh({missingDaily:['FIRST','BOTH','OLD'],pendingListings:['FIRST','BOTH'],
    priorCloseOnly:['BOTH','BOTH','COVERED']});
  assert.match($('screenGapSummary').textContent,/3 只/);
  assert.deepEqual(groups(),['有成交量，CTA 仅有前收 · 1 只','BOTH','暂无首根日线 · 1 只','FIRST','缺当日日线 · 1 只','OLD']);
  await refresh({missingDaily:[],priorCloseOnly:['COVERED']});
  assert.equal($('screenGaps').hidden,true);
  assert.deepEqual(groups(),[]);
});

test('missing, resolved, obsolete or invalidated batches never retain old codes',async()=>{
  const {$,refresh,groups,listeners}=fixture();
  const previous={missingDaily:['OLD'],pendingListings:['OLD']};
  for(const [history,flags] of [[{},{}],[{pendingListings:['OLD']},{}],[{missingDaily:[]},{}],
    [previous,{running:true}],[previous,{stale:true}],[previous,{preliminary:false}]]){
    await refresh(previous);
    $('screenGaps').open=true;
    await refresh(history,flags);
    assert.equal($('screenGaps').hidden,true);
    assert.equal($('screenGaps').open,false);
    assert.equal($('screenGapSummary').textContent,'');
    assert.deepEqual(groups(),[]);
  }
  assert.match($('screenInfo').textContent,/1 只暂无首根日线/);
  await refresh(previous);
  listeners['market-changing']();
  assert.deepEqual(groups(),[]);
  assert.equal($('screenGaps').hidden,true);
  await fixture(true).refresh(previous);
});

test('large lists are scrollable with keyboard access and use only plain text',async()=>{
  const {$,refresh,groups}=fixture();
  const codes=Array.from({length:155},(_,i)=>'QA'+i);
  await refresh({missingDaily:codes,pendingListings:[]});
  assert.match($('screenGapSummary').textContent,/155 只/);
  assert.doesNotMatch($('screenGapSummary').textContent,/QA/);
  assert.equal(groups()[1],codes.join('　'));
  assert.match(asset('index.html'),/<details id="screenGaps" hidden>\s*<summary id="screenGapSummary">/);
  assert.match(asset('index.html'),/id="screenGapBody"[^>]*tabindex="0"[^>]*aria-labelledby="screenGapSummary"/);
  assert.match(asset('screen.css'),/#screenGapBody\{[^}]*max-height:[^}]*overflow:auto/);
  const keydown=$('screenDlg').listeners.keydown;
  let intercepted=0;
  const event={target:{matches:()=>false,closest:q=>q==='#screenGaps'},preventDefault(){intercepted++}};
  for(const key of ['ArrowDown','ArrowUp','Enter',' '])keydown({...event,key});
  assert.equal(intercepted,0);
  event.target.closest=()=>null;
  keydown({...event,key:'ArrowDown'});
  assert.equal(intercepted,1);
  await refresh({missingDaily:['<b>QA</b>'],pendingListings:[]});
  assert.equal(groups()[1],'<b>QA</b>');
  assert.equal($('screenGapGroups').children[1].innerHTML,undefined);
});
