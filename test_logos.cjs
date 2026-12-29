const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const {readFileSync}=require('node:fs');
const script=readFileSync(__dirname+'/web/icons.js','utf8');
const manifest=JSON.parse(readFileSync(__dirname+'/company_logos.json','utf8'));

function render(extras={}){
  return vm.runInNewContext(script+'\nlogo;',{
    document:{querySelectorAll:()=>[]},...extras
  });
}
test('stock and inline logos require matching identity, exact dollar floor, and a known style',()=>{
  const logo=render();
  for(const [symbol,[sid,style,,hash]] of Object.entries(manifest)){
    const item={symbol,securityId:sid,id:'s:'+symbol,category:'equity_candidate'};
    const ref=[sid,style,hash];
    const out=logo(item,1e10,ref);
    assert.match(out,style==='inline'?/<svg/:/<company-logo/,symbol);
    assert.match(out,/aria-hidden="true"/);
    assert.doesNotMatch(out,/https?:\/\//);
    for(const dollars of [null,undefined,NaN,'10000000000',9999999999]){
      assert.doesNotMatch(logo(item,dollars,ref),/<svg|<company-logo/);
    }
    for(const change of [{identityIssue:true},{securityId:'retired'},{id:'s:X'+symbol}]){
      assert.match(logo({...item,...change},1e10,ref),/logo fallback/);
    }
  }
  const asset={id:'s:ANT',symbol:'ANT',securityId:'verified'};
  for(const ref of [null,['verified','other','abc'],['verified','paper','bad']]){
    assert.doesNotMatch(logo(asset,1e10,ref),/<company-logo/);
  }
  assert.match(logo({symbol:'SPX',id:'i:SPX',category:'index'}),/fallback.*<svg/);
});

test('a qualified prior day preserves both kinds of marks, never a changed issuer or a known small cap',()=>{
  const logo=render(),day='2026-12-24';
  for(const symbol of ['CRL','NTSK','NVDA','SPCX','ANT']){
    const [sid,style,,hash]=manifest[symbol];
    const item={symbol,id:'s:'+symbol,securityId:sid,last:'2026-12-28'};
    const ref=[sid,style,hash];
    const shown=logo(item,null,ref,day);
    assert.match(shown,style==='inline'?/<svg/:/<company-logo/);
    assert.match(shown,/2026-12-24.*当日市值待核/);
    assert.doesNotMatch(logo(item,9_999_999_999,ref,day),/<svg|<company-logo/);
    assert.doesNotMatch(logo({...item,securityId:'new'},null,ref,day),/<svg|<company-logo/);
    assert.doesNotMatch(logo({...item,identityIssue:true},null,ref,day),/<svg|<company-logo/);
    for(const invalid of [null,'2026-12-28','2026-12-29','2026-12-24" onload="bad']){
      assert.doesNotMatch(logo(item,null,ref,invalid),/<svg|<company-logo|onload/);
    }
  }
});

function ui(){
  let Mark,observe;
  const calls=[],waiting=[];
  const scope={
    queueMicrotask,customElements:{define(name,ctor){Mark=ctor}},
    HTMLElement:class{
      isConnected=true;
      classList={add(){},remove(){}};
      replaceChildren(image){this.image=image}
    },
    IntersectionObserver:class{
      constructor(fn){observe=fn}
      observe(){}unobserve(){}
    },
    Image:class{
      async decode(){if(this.src.endsWith('ZQ=='))throw new Error('unreadable')}
      cloneNode(){return this}
    },
    fetch:(path,opts)=>{
      calls.push({path,opts});
      return new Promise(resolve=>waiting.push(image=>resolve({ok:!!image,json:async()=>({image})})));
    }
  };
  render(scope);
  function add(ticker,hash){
    const m=new Mark();
    m.dataset={hash,ticker};m.connectedCallback();
    return m;
  }
  function visible(...nodes){observe(nodes.map(target=>({target,isIntersecting:true})))}
  return {add,visible,calls,waiting};
}
const draw=()=>new Promise(resolve=>setImmediate(resolve));
const img='data:image/png;base64,YQ==';
test('visible occurrences share one authenticated request and reject stale and undecodable results',async()=>{
  const {add,visible,calls,waiting}=ui();
  const a=add('A','a'.repeat(43)),b=add('B','a'.repeat(43));
  assert.equal(calls.length,0);
  visible(a,b);
  assert.equal(calls.length,1);
  assert.equal(calls[0].path,'/api/logo?id=s%3AA&v='+'a'.repeat(43));
  assert.equal(calls[0].opts.mode,'same-origin');
  b.isConnected=false;b.disconnectedCallback();
  waiting.shift()(img);await draw();
  assert.equal(a.image.src,img);assert.equal(b.image,undefined);
  const c=add('A','a'.repeat(43));await draw();
  assert.equal(c.image.src,img);assert.equal(calls.length,1);
  for(const [i,value] of [null,'data:image/png;base64,ZQ==','data:image/svg+xml;base64,QQ==','https://example.org/img'].entries()){
    const bad=add('X',String(i).repeat(43));visible(bad);
    waiting.shift()(value);await draw();
    assert.equal(bad.image,undefined);
  }
});
test('at most four loads start at once and a removed search result is not fetched',async()=>{
  const {add,visible,calls,waiting}=ui();
  const nodes=Array.from({length:6},(_,n)=>add('T'+n,String(n).repeat(43)));
  visible(...nodes);assert.equal(calls.length,4);
  nodes[4].isConnected=false;nodes[4].disconnectedCallback();
  waiting.shift()(img);await draw();
  assert.equal(calls.length,5);
  assert.ok(calls.at(-1).path.includes('T5'));
  for(const reply of waiting)reply(img);
  await draw();
  assert.equal(nodes.filter(n=>n.image).length,5);
});
