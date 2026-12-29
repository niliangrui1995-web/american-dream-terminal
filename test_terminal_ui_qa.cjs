const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

test('the standalone terminal restricts resources before loading its first asset', () => {
  const html=readFileSync(join(__dirname,'web','index.html'),'utf8');
  const head=html.slice(0,html.search(/<(?:link|style|script)\b/i));
  assert.match(head,/<meta name="referrer" content="no-referrer">/i);
  const policy=head.match(/<meta http-equiv="Content-Security-Policy" content="([^"]+)">/i);
  assert.ok(policy);
  const rules=new Map(policy[1].split(';').map(s=>{
    const [directive,...values]=s.trim().split(/\s+/);
    return [directive,values];
  }));
  for (const key of ['default-src','base-uri']) assert.deepEqual(rules.get(key),["'none'"],key);
  for (const key of ['script-src','connect-src','font-src','form-action']) {
    assert.deepEqual(rules.get(key),["'self'"],key);
  }
  assert.deepEqual(rules.get('img-src'),["'self'",'blob:','data:']);
  assert.deepEqual(rules.get('style-src'),["'self'","'unsafe-inline'"]);
  for (const [tag] of html.matchAll(/<script\b[^>]*>/gi)) {
    assert.match(tag,/\bsrc="[\w.-]+\.js"/,tag);
  }
});

function fixture(n=1,dreamProfile,published=false){
  const parts = new Map(), documentListeners = {}, windowListeners={};
  class Node {
    constructor(id) {
      this.id=id;this.value='';this.checked=['onlySingle','screenOnlySingle'].includes(id);
      this.hidden=true;this.dataset={};this.children=[];this.options=[];this.parentElement={};this.lastElementChild={};
      this.classes=new Set();this.listeners={};this.style={};
      this.classList={contains:k=>this.classes.has(k),add:k=>this.classes.add(k),
        remove:k=>this.classes.delete(k),toggle:(k,want)=>want?this.classes.add(k):this.classes.delete(k)};
    }
    setAttribute(name,value){this[name]=value}
    removeAttribute(name){delete this[name]}
    hasAttribute(name){return Object.hasOwn(this,name)}
    contains(){return false}
    addEventListener(name,cb){this.listeners[name]=cb}
    getContext(){return {clearRect(){}}}
    querySelectorAll(){return []}
    querySelector(q){return q==='[data-dismiss]'||q==='button'||q==='b'||q==='h3'?el(this.id+q):null}
    remove(){}
    replaceChildren(...a){this.children=a}
    append(...nodes){this.children.push(...nodes)}
    add(a){this.children.push(a)}
    showModal(){this.open=true}
    close(){this.open=false;this.listeners.close?.()}
    click(){if(!this.disabled)this.onclick?.()}
    closest(q){return this.id==='screenTicker'&&q==='.screenTicker'?this:null}
    matches(q){return q.includes(':not(#screenFind)')&&this.id.startsWith('screenCap')}
    focus(){doc.activeElement=this;this.listeners.focus?.()}
    blur(){doc.activeElement=null}
    scrollIntoView(){}
  }
  function el(id){if(!parts.has(id))parts.set(id,new Node(id));return parts.get(id)}
  for(const group of ['pass','path:MRGC','path:SXHCG','both']){
    const button=el('group'+group);button.dataset.group=group;el('pickGroups').children.push(button);
  }
  const doc={getElementById:el,createElement:tag=>new Node(tag),documentElement:el('html'),body:el('body'),hidden:false,
    addEventListener:(name,fn)=>documentListeners[name]=fn,querySelectorAll:()=>[],
    querySelector:q=>q==='dialog[open]'?null:el(q)};
  const errors=[], log=[], state={version:1, status:true, count:n, failBars:false, forReview:false, generation:1};
  if(published)el('html')['data-published']=true;
  const day='2026-11-27', first='2026-11-25';
  const name=i=>'QA'+String(i).padStart(3,'0');
  const all=Array.from({length:n},(_,i)=>name(i));
  const stock=symbol=>({id:'s:'+symbol, symbol,name:symbol+' Common Stock',category:'equity_candidate',
      securityId:'ID'+symbol,first,last:day,close:12,count:2,
      identityIssue:state.forReview?'待核实':'',repairedZeroDay:state.repairedDay});
  const row=(symbol,i)=>({symbol,last:day,first,bars:2,tradedBars:2,volume:100,close:12,rps120:100-i/10,
    securityId:state.wrongIssue?'retired':stock(symbol).securityId,issues:[],notes:[],marketCap:1e10+i*1e8,
    status:'pass',hits:i%2?['MRGC']:['MRGC','SXHCG'],values:[1,Number(!(i%2)),1],...state.changes?.[symbol]});
  function reply(url){
    log.push(url);
    const {version}=state;
    const id=decodeURIComponent(url.split('?id=')[1]||'');
    const symbol=id.slice(2),securityId='ID'+symbol;
    const basis={version,revision:'events',identityRevision:'issuer',through:day};
    const signature='sig'+state.generation, generated=state.generation;
    const screening={version,day,generated,signature,ready:state.status,step:state.step,preliminary:state.preliminary,
      waitingFor:state.waitingFor,
      reportVersion:state.reportVersion??version,running:false,stale:!!state.stale,cloud:{revision:state.revision}};
    switch(url.split('?')[0]){
      case '/api/instruments':{
        const reply={version,asof:day,identityRevision:'issuer',volumeRevision:state.volumeRevision,items:all.map(stock)};
        if(state.paused)return new Promise(resolve=>{state.resume=()=>resolve(reply)});
        return reply;
      }
      case '/api/quotes':return {...basis,quotes:Object.fromEntries(all.map(s=>['s:'+s,[day,12,
        state.forReview?null:10,state.forReview?null:10,state.forReview?'待核实':'']]))};
      case '/api/market-caps':return {version,identityRevision:'issuer',day,caps:{},revision:'caps'};
      case '/api/close-preview':return {...state.preview};
      case '/api/sparks':return {};
      case '/api/bars':
        if(state.failBars)throw Error('mock transient failure');
        return {version,id,securityId,rows:[[first,10,10,10,10,100,'mock',false],[day,12,12,12,12,100,'mock',false]]};
      case '/api/actions':
        if(state.failActions)throw Error('mock unavailable action plan');
        return {...basis,id,securityId,first,count:2,issues:[],events:[]};
      case '/api/update/status':
        if(state.failStatus)throw Error('update service unavailable');
        return {version,day,screening,stocks:n,stockTotal:n,indices:0,indexTotal:0,running:false,queued:false,
          volumeRevision:state.volumeRevision,review:state.audit,stages:state.stages,
          preview:state.preview,overdue:state.overdue,error:state.overdue?'云端行情未按时发布':'',
          cloud:published?{revision:state.revision,saved:123,signedIn:true}:null};
      case '/api/screen/status':return screening;
      case '/api/screen':return {version,day,generated:state.moved?generated+1:generated,signature,rows:all.map(row),samples:{50:n,120:n,250:n},
        step:state.step,preliminary:state.preliminary,review:state.review,waitingFor:state.waitingFor,
        history:state.review?{membershipVerified:!state.preliminary,priorDays:1}:undefined,audit:{day,signature},
        comparison:state.comparison,counts:{pass:n},covered:n,total:n,eventsThrough:day,meta:{title:'QA',rules:['MRGC','SXHCG',''].map(name=>({name,expr:'C>0'})),
          branches:{MRGC:[],SXHCG:[]},percent:[],minMarketCap:1e10}};
      default: throw Error(url)
    }
  }
  const matchMedia=()=>({addEventListener(){},matches:false});
  const env=vm.createContext({document:doc,window:{matchMedia,dreamProfile,addEventListener:(name,cb)=>windowListeners[name]=cb,
    dispatchEvent:ev=>windowListeners[ev.type]?.(ev),
    companySearch:{load:()=>({}),labels:t=>[t.name]}}, matchMedia,CustomEvent:class{constructor(type){this.type=type}},
    icon:()=>'',logo:()=>'',setupWatchlist:()=>()=>{}, ResizeObserver:class{observe(){}},
    requestAnimationFrame:()=>1,setTimeout:()=>1,clearTimeout(){}, Option:class{},AbortController,
    addEventListener(){},getComputedStyle:()=>({display:'none'}),
    location:{hash:'',protocol:'mock:'},localStorage:{},history:{replaceState(){}},
    console:{error:e=>errors.push(String(e))},fetch:async url=>({ok:true,json:()=>reply(url),
      headers:{get:key=>key==='X-Dream-Preview'?state.preview?.day:
        url==='/api/close-preview'&&state.previewRevision||url==='/api/screen'&&state.nextRevision||state.revision}})});
  const run=code=>vm.runInContext(code,env);
  Object.assign(env,vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+
    '\n({sameReview,advanceReview})'));
  for(const name of ['names.js','chart.js','quotes.js','market-sync.js','updates.js','app.js','review.js','screen.js']){
    const source=readFileSync(join(__dirname,'web',name),'utf8');
    run(source.replace(/^boot\(\);$/m,''));
    if(name==='names.js')env.window.companySearch.load=()=>({});
  }
  const settle=()=>new Promise(resolve=>setImmediate(resolve));
  async function ready(){await run('refreshCatalog(true)');await settle();assert.deepEqual(errors,[])}
  function key(id,k,extra={}){
    const ev={target:el(id),key:k,preventDefault(){this.defaultPrevented=true},...extra};
    el('screenDlg').listeners.keydown(ev);return ev;
  }
  return {el,errors,log,run,state,ready,key,settle,documentListeners};
}

test('opening the list checks the account, replaces defaults, then shows the verified total',async()=>{
  let refresh, checks=0, saved=false;
  const account={
    attach(map,defaults,prefs,parse,onChange){refresh=onChange},
    get:(k,fallback)=>fallback,replaced:()=>[],
    list:key=>key==='watch'?Array.from({length:saved?5:12},(_,i)=>'s:QA'+String(i).padStart(3,'0')):[],
    status:()=>saved?'saved':'defaults',
    async check(){checks++;saved=true;refresh(['watch']);return true}
  };
  const {el,ready,run}=fixture(12,account);
  await ready();
  assert.equal(el('watchSync').textContent,'默认自选');
  assert.equal(el('listCount').textContent,'12 个标的');
  run('showList(true)');
  assert.equal(checks,1);
  assert.equal(el('listCount').textContent,'5 个标的');
  assert.equal(el('watchSync').textContent,'已同步');
  run('showList(false)');
  assert.equal(checks,1);
  el('tabs').onclick({target:{dataset:{tab:'watch'}}});
  assert.equal(checks,2);
  await el('watchSync').onclick();
  assert.equal(el('toast').textContent,'自选和偏好已同步 · 5 个标的');
});

function publishedFixture(){
  let checks=0;
  const account={
    attach(){},put(){},get:(key,fallback)=>fallback,replaced:()=>[],list:()=>[],status:()=>'saved',
    async check(){checks++;return true}
  };
  const app=fixture(2,account,true);
  app.state.revision='current';
  return {...app,checks:()=>checks};
}

function previewFixture(){
  const app=publishedFixture();
  Object.assign(app.state,{overdue:'market',stale:true,status:false,preview:{
    day:'2026-11-30',baseDay:'2026-11-27',baseVersion:1,baseIdentity:'issuer',version:3,
    stocks:1,indices:0,step:2,rows:{
      's:QA000':['IDQA000','2026-11-25',2,12,13,15,11,14,195,'tencent_close'],
      's:QA001':['former','2026-11-25',2,12,13,15,11,14,195,'tencent_close']
    }
  }});
  return app;
}

test('preview displays only an anchored raw daily close, preserving verified history and user settings',async()=>{
  const {ready,el,run,state,log,errors}=previewFixture();
  await ready();
  const stamp=el('barStamp');
  assert.equal(stamp.textContent,'11/30 待复权');
  assert.equal(el('updated').textContent,'11-30 美东 · 收盘预览');
  assert.equal(el('syncStocks').textContent,'1 可预览');
  assert.equal(el('basis').value,'preview');
  assert.equal(run('chart.rows.at(-1)[4]'),14);
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.item.pct'),null);
  assert.equal(run('priceMode'),'forward');
  assert.equal(run('byId.get("s:QA001").last'),'2026-11-27');
  const switchCycle=cycle=>el('cycles').onclick({target:{closest:()=>({dataset:{cycle}})}});
  for(const cycle of ['week','month','quarter','year']){
    await switchCycle(cycle);
    assert.equal(stamp.dateTime,'2026-11-27');
    assert.equal(run('chart.rows.at(-1)[4]'),12);
    assert.equal(el('previewBasis').hidden,true);
    await switchCycle('day');
    assert.equal(stamp.dateTime,'2026-11-30');
    assert.equal(run('chart.rows.length'),3);
  }
  for(const mode of ['forward','backward','source','preview']){
    el('basis').value=mode;
    el('basis').onchange();
    assert.equal(stamp.dateTime,mode==='preview'?'2026-11-30':'2026-11-27');
    assert.equal(run('chart.rows.length'),mode==='preview'?3:2);
    assert.equal(run('cache.get(selected).reply.rows.length'),2);
  }
  assert.equal(run('priceMode'),'source');
  assert.equal(log.filter(x=>x==='/api/close-preview').length,1);
  assert.equal(log.filter(x=>x.startsWith('/api/bars?')).length,1);
  state.preview=null;
  await run('marketSync.check()');
  assert.equal(stamp.textContent,'11/27 待更新');
  assert.equal(run('chart.rows.length'),2);
  assert.equal(el('previewBasis').hidden,true);
  assert.deepEqual(errors,[]);
});

test('a mismatched close, security, date, volume or catalog revision cannot extend the series',async()=>{
  for(const [i,bad] of [[0,'old'],[1,'2020-01-01'],[2,4],[3,99],[4,0],[5,1],[6,20],[7,99],[8,0],[8,1.1]]){
    const {ready,run,state}=previewFixture();
    state.preview.rows['s:QA000'][i]=bad;
    await ready();
    assert.equal(run('chart.rows.length'),2);
  }
  const {state,run}=previewFixture();
  state.previewRevision='other';
  await assert.rejects(run('refreshCatalog(true)'),/版本不符/);
  state.previewRevision='';
  state.preview.baseIdentity='new';
  await assert.rejects(run('refreshCatalog(true)'),/版本不符/);
  assert.equal(run('byId.size'),0);
});

test('the cloud refresh button reuses one status and refreshes a changed catalog in place',async()=>{
  const {ready,el,log,state,run,checks}=publishedFixture();
  await ready();
  assert.equal(log.filter(p=>p==='/api/update/status').length,1);
  const button=el('checkNow');
  await button.onclick();
  assert.equal(button.disabled,false);
  assert.match(el('toast').textContent,/最新发布/);
  assert.equal(log.filter(p=>p==='/api/instruments').length,1);
  state.revision='new';state.step=4;state.preliminary=false;
  await button.onclick();
  assert.equal(run('catalogRevision'),'new');
  assert.equal(el('updated').textContent,'11-27 美东 · 已终核');
  assert.equal(log.filter(p=>p==='/api/instruments').length,2);
  assert.equal(log.filter(p=>p==='/api/update/status').length,3);
  assert.equal(log.includes('/api/screen/status'),false);
  assert.equal(checks(),2);
  assert.match(el('toast').textContent,/已加载/);
  state.reportVersion=state.version-1;
  await run('marketSync.check()');
  assert.equal(el('updated').textContent,'11-27 美东 · 待核验');
  assert.equal(run('[...screenLists.values()].every(group=>group.size===0)'),true);
  assert.equal(el('screenSave').disabled,true);
});

test('travel updates preview and cloud timestamps without changing the trade date or requesting bars',async()=>{
  const {ready,el,run,log}=publishedFixture();
  run("window.dispatchEvent({type:'dreamzonechange'})");
  await ready();
  run("window.dreamLocalDateTime=ms=>new Date(ms+8*3600000).toISOString().slice(0,16).replace('T',' ')");
  const at=Date.parse('2026-12-28T21:30:00Z')/1000;
  const update={day:'2026-12-24',overdue:'market',cloud:{signedIn:true,saved:(at+120)*1000},
    preview:{day:'2026-12-28',stocks:45,indices:7,step:1,checked:at+60,next:at+86400,retry:at+1200,
      stages:[{name:'收盘初选',at},{name:'补查',at:at+5400}]}};
  run('updatePanel.render('+JSON.stringify(update)+')');
  assert.match(el('syncStages').innerHTML,/12-29 05:30/);
  assert.equal(el('cloudSaved').textContent,'上次发布 2026-12-29 05:32');
  assert.match(el('syncHint').textContent,/当地时间/);
  const before=log.slice();
  run("window.dreamLocalDateTime=ms=>new Date(ms+7*3600000).toISOString().slice(0,16).replace('T',' ')");
  run("window.dispatchEvent({type:'dreamzonechange'})");
  assert.equal(el('targetDay').textContent,'2026-12-28 美东');
  assert.equal(el('updated').textContent,'12-28 美东 · 收盘预览');
  assert.match(el('syncStages').innerHTML,/12-29 04:30.*已检查.*12-29 06:00.*下一步/);
  assert.equal(el('lastCheck').textContent,'2026-12-29 04:31');
  assert.equal(el('cloudSaved').textContent,'上次发布 2026-12-29 04:32');
  assert.equal(el('nextClose').textContent,'2026-12-30 04:30');
  assert.equal(el('nextRetry').textContent,'2026-12-29 04:50');
  assert.deepEqual(log,before);
});

test('full Nasdaq halts are distinct from gaps and never carried into a preview',async()=>{
  const {ready,el,run}=publishedFixture();
  await ready();
  const update={day:'2026-12-24',stocks:10,stockTotal:13,indices:1,indexTotal:1,
    missingSymbols:['s:A'],emptySymbols:['s:B'],haltedSymbols:['s:C']};
  run('updatePanel.render('+JSON.stringify(update)+')');
  assert.equal(el('haltTitle').textContent,'交易所确认全天停牌 · 1 个标的');
  assert.equal(el('haltRows').dataset.ids,'s:C');
  assert.equal(el('haltRows').children[0].textContent,'C');
  assert.equal(el('haltRows').children[0].disabled,true);
  assert.equal(el('emptyRows').dataset.ids,'s:B');
  assert.equal(el('gapRows').dataset.ids,'s:A');
  update.preview={day:'2026-12-28',stocks:11,indices:1,step:1};
  run('updatePanel.render('+JSON.stringify(update)+')');
  assert.equal(el('syncHalts').hidden,true);
  assert.equal(el('haltRows').dataset.ids,'');
});

test('a volume-only update invalidates bars exactly once and reports verified changes',async()=>{
  const {ready,el,state,run,log}=publishedFixture();
  await ready();
  const catalogs=()=>log.filter(x=>x==='/api/instruments').length;
  const count=catalogs();
  state.volumeRevision=17;
  state.audit={market:'ready',compared:120,volumeConfirmed:17};
  state.stages=[{name:'交叉核验',at:1700000000}];
  await run('marketSync.check()');
  assert.equal(catalogs(),count+1);
  assert.equal(run('volumeRevision'),17);
  assert.match(el('syncVerdict').textContent,/跨源比对 120 只 · 成交量订正 17 只/);
  await run('marketSync.check()');
  assert.equal(catalogs(),count+1);
});

test('quote date follows status changes and recovery without refetching daily bars',async()=>{
  const {ready,el,state,run,log}=publishedFixture();
  await ready();
  const stamp=el('barStamp'),requests=()=>log.filter(p=>p.startsWith('/api/bars')).length;
  assert.match(el('quote').innerHTML,/<time id="barStamp">/);
  assert.equal(stamp.dateTime,'2026-11-27');
  assert.equal(stamp.textContent,'11/27 日K');
  const before=requests();
  for(const [reason,label] of [['market','待更新'],['review','待核验'],['final','待核验']]){
    state.overdue=reason;
    await run('marketSync.check()');
    assert.equal(stamp.textContent,'11/27 '+label);
    assert.equal(stamp.classList.contains('pending'),true);
  }
  state.failStatus=true;
  await run('marketSync.check()');
  assert.equal(stamp.textContent,'11/27 离线');
  state.overdue=null;state.failStatus=false;
  await run('marketSync.check()');
  assert.equal(stamp.textContent,'11/27 日K');
  assert.equal(stamp.classList.contains('pending'),false);
  assert.equal(requests(),before);
});

test('quotes use the last traded day for every cycle, even after a zero-volume session',async()=>{
  const {ready,el,run}=publishedFixture();
  await ready();
  const stamp=el('barStamp');
  run('chart.dailyRows.at(-1)[5]=0;chart.install(chart.item,chart.dailyRows)');
  for(const [cycle,unit] of [['day','日'],['week','周'],['month','月'],['quarter','季'],['year','年']]){
    run('chart.changeCycle("'+cycle+'");drawQuote(chart.item)');
    assert.equal(stamp.dateTime,'2026-11-25');
    assert.equal(stamp.textContent,'11/25 末次');
    assert.ok(stamp.title.startsWith(unit+'K 最新有效交易日 2026-11-25 美东'));
    assert.match(stamp.title,/行情截至 2026-11-27/);
  }
  run('window.asof="2027-01-04";drawQuote(chart.item)');
  assert.equal(stamp.textContent,'2026/11/25 末次');
  run('chart.install(chart.item,[]);drawQuote(chart.item)');
  assert.doesNotMatch(el('quote').innerHTML,/barStamp/);
  assert.equal(el('quote').title,'暂无有效 K 线');
});

test('the desktop screener still works without an updater, but cloud failures disable export',async()=>{
  const local=fixture(), cloud=publishedFixture();
  local.state.failStatus=true;
  await local.ready();
  assert.equal(local.log.includes('/api/screen/status'),true);
  assert.equal(local.run("screenLists.get('pass').size"),1);
  await cloud.ready();
  cloud.state.failStatus=true;
  await cloud.run('marketSync.check()');
  assert.equal(cloud.log.includes('/api/screen/status'),false);
  assert.equal(cloud.el('screenSave').disabled,true);
  assert.equal(cloud.run("screenLists.size"),0);
  cloud.state.failStatus=false;
  await cloud.run('marketSync.check()');
  assert.equal(cloud.run("screenLists.get('pass').size"),2);
});

test('a delayed catalog arriving after hiding cannot replace the current view',async()=>{
  const {ready,state,run,settle}=publishedFixture();
  await ready();
  state.revision='next';
  state.paused=true;
  const pending=run('marketSync.check()');
  await settle();
  run('document.hidden=true;resumeMarket()');
  state.paused=false;
  state.resume();
  await pending;
  assert.equal(run('catalogRevision'),'current');
  run('document.hidden=false;resumeMarket()');
  await settle();
  assert.equal(run('catalogRevision'),'next');
  assert.equal(run("screenLists.get('pass').size"),2);
});

test('zero stays neutral while genuine small moves retain their direction',async()=>{
  const {run}=fixture();
  for(const [close,previous,amount,pct,cls] of [
    [10.06,Math.fround(10.06),'0.00','0.00%','flat'],
    [Math.fround(2.69),2.69,'0.00','0.00%','flat'],
    [293.69,293.70,'-0.01','-0.0034%','down'],
    [16.7602,16.76,'+0.0002','+0.0012%','up'],
    [882000.01,882000,'+0.01','微涨','up'],
    [300.00001,300,'+0.000010','微涨','up'],
    [5,5,'0.00','0.00%','flat']
  ]){
    assert.equal(run(`priceDiff(${close},${previous})`),amount);
    assert.equal(run(`percent(change(${close},${previous}))`),pct);
    assert.equal(run(`trend(change(${close},${previous}))`),cls);
  }
  assert.equal(run('percent(change(1,null))'),'—');
});

test('the clock shares popup dismissal, Escape focus return and search shortcuts',async()=>{
  const {el,ready,documentListeners,run}=fixture();
  await ready();
  el('settings').click();
  el('clockOpen').click();
  assert.equal(el('settingsMenu').hidden,true);
  assert.equal(el('clockMenu').hidden,false);
  assert.equal(el('clockOpen')['aria-expanded'],'true');
  documentListeners.keydown({key:'Escape',target:el('clockRefresh')});
  assert.equal(el('clockMenu').hidden,true);
  assert.equal(el('clockOpen')['aria-expanded'],'false');
  assert.equal(run('document.activeElement.id'),'clockOpen');
  el('clockOpen').click();
  documentListeners.pointerdown({target:el('plot')});
  assert.equal(el('clockMenu').hidden,true);
  el('clockOpen').click();
  documentListeners.keydown({key:'/',target:el('clockOpen'),preventDefault(){}});
  assert.equal(el('clockMenu').hidden,true);
  assert.equal(el('dropdown').hidden,false);
});

test('a missing session and a disputed zero stay blank in the screen and CSV, with a separate zero filter',async()=>{
  const {el,state,ready,run,settle}=fixture(3);
  const pending={status:'review',hits:[],marketCap:null};
  state.changes={
    QA000:{...pending,volume:0,issues:['无有效成交量','零成交记录与同日成交证据不符，等待日线复核']},
    QA001:{...pending,last:'2026-11-25',close:789,volume:9999,issues:['缺当日日线']},
    QA002:{...pending,close:45,volume:194,issues:['有效成交历史不足 279 根']}
  };
  await ready();el('screenOpen').click();await settle();
  const group=value=>el('screenGroups').onclick({target:{closest:()=>({dataset:{group:value}})}});
  group('review');
  assert.match(el('screenDetail').innerHTML,/收盘价<\/small><strong>—<\/strong>.*成交量<\/small><strong>—/);
  assert.doesNotMatch(el('screenList').innerHTML,/789\.00|12\.00/);
  assert.match(el('screenList').innerHTML,/45\.00/);
  for(const reason of ['conflict','zero']){
    el('screenReason').value=reason;el('screenReason').onchange();
    assert.match(el('screenList').innerHTML,/QA000/);
    assert.doesNotMatch(el('screenList').innerHTML,/QA001|QA002/);
  }
  el('screenReason').value='';el('screenReason').onchange();
  el('screenCols').onclick({target:{closest:()=>({dataset:{sort:'close'}})}});
  assert.ok(el('screenList').innerHTML.indexOf('QA002')<el('screenList').innerHTML.indexOf('QA000'));
  run(`let output;const URL={createObjectURL:parts=>{output=parts.join('');return 'memory'}};
    const Blob=class{constructor(parts){return parts}};
    document.createElement=()=>({click(){}})`);
  el('screenSave').click();
  const rows=run('output').split('\r\n').slice(1).map(line=>line.slice(1,-1).split('","'));
  assert.deepEqual(rows.map(row=>[row[1],row[4],row[10]]),[
    ['QA002','45','0.0194'],['QA000','',''],['QA001','','']
  ]);
});

test('a verified day explains its repaired volume only on the correct daily candle',async()=>{
  const {el,state,ready,run}=fixture();
  state.repairedDay='2026-11-27';await ready();
  assert.match(el('quote').innerHTML,/原零成交记录已订正/);
  const show=i=>run('chart.describe({active:'+i+',enabled:[5],hasVol:true,split:270,x:80,H:410,W:620,cursor:true,fmt:String})');
  show(1);assert.match(el('hover').innerHTML,/零成交记录已订正/);
  show(0);assert.doesNotMatch(el('hover').innerHTML,/零成交记录已订正/);
  el('eventsOpen').click();
  assert.match(el('actionBody').innerHTML,/2026-11-27.*同日未复权日线.*Nasdaq/);
});

test('cloud comparison retains its verified revision across refreshes with or without pending caps',async()=>{
  for(const pending of [true,false]){
    const {el,state,ready,run,settle,log}=publishedFixture();
    state.preliminary=pending;
    state.step=pending?2:4;
    if(pending){
      state.waitingFor=['等待开盘前终核','等待当日市值核验'];
      state.changes={QA000:{status:'review',marketCap:null,hits:[]},QA001:{status:'fail',marketCap:null,hits:[]}};
    }
    state.comparison={meta:{title:'QA',drawdownMode:'tdx',strategyId:'other',percent:[],
      rules:['MRGC','SXHCG',''].map(name=>({name,expr:'C>1'})),branches:{MRGC:[],SXHCG:[]}},
      added:[],removed:[],counts:{},changes:{}};
    await ready();
    el('screenOpen').click();await settle();
    assert.doesNotMatch(el('screenStatus').textContent,/身份或行情版本已变化/);
    if(pending)assert.match(el('screenStatus').textContent,/等待当日市值核验/);
    el('screenCompare').click();
    assert.match(el('screenSub').textContent,/仅对照.*通达信/);
    await run('marketSync.check()');
    assert.match(el('screenSub').textContent,/仅对照.*通达信/);
    assert.equal(log.filter(path=>path==='/api/screen').length,1);
    assert.equal(el('screenSave').disabled,pending);
    el('screenCompare').click();
    assert.doesNotMatch(el('screenSub').textContent,/仅对照/);
    state.generation++;
    state.nextRevision='foreign';
    await run('marketSync.check()');
    assert.match(el('screenStatus').textContent,/正在切换/);
    assert.equal(el('screenSave').disabled,true);
  }
});

test('drawdown comparison stays local and expires together with the primary screen',async()=>{
  const {el,state,ready,run,settle}=fixture(2);
  state.comparison={meta:{title:'QA',drawdownMode:'tdx',strategyId:'other',percent:[],
    rules:['MRGC','SXHCG',''].map(name=>({name,expr:'C>1'})),branches:{MRGC:[],SXHCG:[]}},
    added:[],removed:['QA000'],counts:{pass:1,fail:1},
    changes:{QA000:{columns:[[2,0]],hits:[],status:'fail'}}};
  await ready();
  el('screenOpen').click();await settle();
  assert.equal(el('screenCompare').hidden,false);
  el('screenCompare').click();
  assert.match(el('screenSub').textContent,/仅对照.*通达信/);
  assert.equal(run("screenLists.get('pass').size"),2);
  assert.doesNotMatch(el('screenList').innerHTML,/QA000/);
  el('screenCompare').click();
  assert.match(el('screenList').innerHTML,/QA000/);
  state.stale=true;
  run("window.dispatchEvent(new CustomEvent('market-ready'))");await settle();
  assert.equal(el('screenCompare').hidden,true);
  assert.equal(el('screenList').textContent,'');
  assert.equal(el('screenSave').disabled,true);
});

test('keyboard navigation follows the filtered screen across a page boundary; numeric inputs and IME keep control', async()=>{
 const {el,run,key,ready,settle}=fixture(84);await ready();el('screenOpen').click();await settle();
 assert.equal(el('screenPage').textContent,'1 / 2');
 assert.match(el('screenDetail').innerHTML,/成交量.*0\.01万/);
 assert.equal(run('screenLists.get("pass").size'),84);assert.equal(run('screenLists.get("path:MRGC").size'),42);
 for(let i=0;i<80;i++)key('screenFind','ArrowDown');
 assert.equal(el('screenPage').textContent,'2 / 2');
 assert.match(el('screenDetail').innerHTML,/QA080/);
 key('screenFind','ArrowUp',{isComposing:true});key('screenCapMax','ArrowUp');key('screenFind','Enter',{repeat:true});
 assert.ok(el('screenDlg').open);
 key('screenFind','Enter');await settle();assert.equal(run('selected'),'s:QA080');
 assert.equal(run('browseTarget(1)'),'s:QA081');
 el('resumeScreen').click();await settle();
 assert.match(el('screenDetail').innerHTML,/QA080/);
 el('screenCapMax').value='102';el('screenCapMax').oninput();assert.equal(run('screenLists.get("pass").size'),3);
 assert.equal(el('screenPage').textContent,'1 / 1');
});

test('a catalog revision keeps corporate actions available even when bar count is unchanged',async()=>{
 const {el,run,state,ready,settle}=fixture();await ready();
 assert.equal(run('cache.has(selected)'),true);state.version++;
 await run('refreshCatalog()');await settle();
 el('eventsOpen').click();
 assert.match(el('actionBody').innerHTML,/公司行动截至 2026-11-27/);
});

test('identity holds suppress an unverified return also in the chart tooltip',async()=>{
 const {el,run,state,ready}=fixture();state.forReview=true;await ready();
 assert.equal(run('chart.item.pct'),null);
 run('chart.describe({active:1,enabled:[5],hasVol:true,split:270,x:80,H:410,W:620,cursor:true,fmt:String})');
 assert.doesNotMatch(el('hover').innerHTML,/20.00%/);
});

test('after a temporary bars error the reload button gets the correct symbol',async()=>{
 const {el,run,state,ready,settle}=fixture(2);await ready();
 state.failBars=true;await run('select("s:QA001")');assert.equal(el('notice').hidden,false);
 state.failBars=false;el('notice').querySelector('button').click();await settle();
 assert.equal(run('chart.item.id'),'s:QA001');assert.equal(el('notice').hidden,true);
});

test('the same stale identity stays quarantined on later polls without reloading the entire report',async()=>{
 const {el,run,state,log,ready,settle}=fixture();state.wrongIssue=true;await ready();
 for(let i=0;i<3;i++){
   el('screenOpen').click();await settle();
   assert.equal(el('screenSave').disabled,true);
   assert.equal(run('screenLists.get("pass")?.size||0'),0);
 }
 assert.equal(log.filter(r=>r==='/api/screen').length,1);
 state.wrongIssue=false;state.generation++;el('screenOpen').click();await settle();
 assert.equal(el('screenSave').disabled,false);
 state.stale=true;state.reportVersion=0;
 for(let i=0;i<3;i++){el('screenOpen').click();await settle()}
 assert.equal(el('screenSave').disabled,true);
 assert.equal(log.filter(r=>r==='/api/screen').length,2);
});

test('a report read across a publication boundary cannot enable export',async()=>{
 const {el,run,state,ready,settle}=fixture();state.revision='first';await ready();
 state.generation++;state.nextRevision='second';
 el('screenOpen').click();await settle();
 assert.equal(el('screenSave').disabled,true);
 assert.equal(run('screenLists.size'),0);
 state.nextRevision=null;state.moved=true;el('screenOpen').click();await settle();
 assert.equal(el('screenSave').disabled,true);
 state.moved=false;el('screenOpen').click();await settle();
 assert.equal(el('screenSave').disabled,false);
});

test('retrying a rejected action request keeps good bars and fetches the missing ledger again',async()=>{
 const {el,run,state,ready,log,settle}=fixture(2);await ready();
 state.failActions=true;await run('select("s:QA001")');assert.equal(el('notice').hidden,false);
 state.failActions=false;el('notice').querySelector('button').click();await settle();
 assert.equal(run('chart.item.id'),'s:QA001');assert.equal(el('notice').hidden,true);
 assert.equal(log.filter(s=>s.startsWith('/api/actions')&&s.endsWith('QA001')).length,2);
 assert.equal(log.filter(s=>s.startsWith('/api/bars')&&s.endsWith('QA001')).length,1);
});

function addReview(state){
  state.generation=1795800000;
  state.step=4;state.preliminary=false;
  state.changes={QA002:{hits:[],values:[0,0,0],status:'fail'}};
  state.review={priorDay:'2026-11-25',comparable:true,items:{
    IDQA000:{previousPath:1,streak:2,drawdown:.204,highGap:-.21,ranks:[null,1,4],previousRanks:[null,9,3]},
    IDQA001:{previousPath:0,streak:1},IDQA002:{previousPath:2},IDQA003:{previousPath:1,streak:3}},
    departed:[{securityId:'prior-issue',symbol:'QA000',previousPath:3}],
    series:{IDQA000:[['2026-11-25',1,920,994,912,state.generation-1],
      ['2026-11-24',2,980,950,960,state.generation-1],['2026-11-26',2,999,999,999,state.generation+1]]}};
}
test('a missing cap batch cannot turn the last official list into apparent exits',async()=>{
  const {state,el,ready,settle,run}=fixture(4);addReview(state);
  const recover=state.changes;
  state.step=3;state.preliminary=true;
  state.waitingFor=['等待开盘前终核','等待当日市值核验'];
  state.changes=Object.fromEntries([0,1,2,3].map(i=>['QA00'+i,
    {status:'review',marketCap:null,hits:[],issues:['缺少已核实的当日市值']}]));
  await ready();
  run("Object.assign(capBatch,{source:'Nasdaq',logoDay:'2026-11-25',logos:{'s:QA000':['IDQA000','inline','']}});"+
      "logo=(item,amount,ref,day)=>day&&amount==null?'<span>retained-mark</span>':''");
  assert.match(run("companyMark(byId.get('s:QA000'))"),/retained-mark/);
  assert.equal(run("capValue(byId.get('s:QA000'))"),null);
  run("tab='screen';drawList()");
  assert.equal(el('listCount').textContent,'等待当日市值核验');
  assert.equal(el('grouppassb').textContent,'—');
  el('screenOpen').click();await settle();
  assert.equal(el('screenChanges').hidden,true);
  assert.match(el('screenGroupButtons').innerHTML,/全部入选 <b>—.*待核查 <b>4.*股票池 <b>4/);
  assert.match(el('screenEmpty').textContent,/市值核验/);
  assert.equal(el('screenSave').disabled,true);
  const group=value=>el('screenGroups').onclick({target:{closest:()=>({dataset:{group:value}})}});
  group('review');
  assert.match(el('screenList').innerHTML,/QA000.*QA003/);
  assert.match(el('screenList').innerHTML,/retained-mark.*QA000/);
  assert.equal(el('screenList').innerHTML.split('retained-mark').length,2);
  assert.doesNotMatch(el('screenList').innerHTML,/退出 ·/);
  assert.doesNotMatch(el('screenDetail').innerHTML,/退出 ·/);
  group('pass');
  state.waitingFor=['等待开盘前终核'];state.changes=recover;state.generation++;
  await run('marketSync.check()');
  assert.equal(el('listCount').textContent,'3 只初选');
  assert.equal(el('screenChanges').hidden,false);
  assert.match(el('screenChanges').innerHTML,/今日入选<b>3.*今日退出<b>2/);
  assert.equal(el('screenSave').disabled,false);
  state.changes=Object.fromEntries([0,1,2,3].map(i=>['QA00'+i,
    {status:'fail',hits:[],values:[0,0,0]}]));
  state.generation++;
  await run('marketSync.check()');
  assert.equal(el('listCount').textContent,'0 只初选');
  assert.match(el('screenGroupButtons').innerHTML,/全部入选 <b>0/);
  assert.match(el('screenChanges').innerHTML,/今日入选<b>0.*今日退出<b>4/);
  state.stale=true;
  await run('marketSync.check()');
  assert.equal(el('listCount').textContent,'等待最新选股结果');
  assert.equal(el('screenChanges').hidden,true);
});

test('verified deltas filter and sort independently, including old tickers with no current chart',async()=>{
  const {state,el,ready,settle,run}=fixture(4);addReview(state);
  await ready();el('screenOpen').click();await settle();
  const change=key=>el('screenChanges').onclick({target:{closest:()=>({dataset:{change:key}})}});
  assert.equal(el('screenChanges').hidden,false);
  assert.match(el('screenChanges').innerHTML,/今日入选<b>3.*新增入选<b>1.*连续入选<b>2.*今日退出<b>2.*新增双强<b>1/);
  change('new');assert.match(el('screenList').innerHTML,/QA001/);
  assert.doesNotMatch(el('screenList').innerHTML,/QA000/);
  change('kept');assert.match(el('screenList').innerHTML,/QA000.*QA003/);
  change('upgraded');assert.match(el('screenDetail').innerHTML,/新增双强.*第 1 ↑8/);
  change('exit');assert.match(el('screenList').innerHTML,/QA002.*已离池/);
  assert.match(el('screenDetail').innerHTML,/退出 · 技术条件未通过/);
  el('screenList').onclick({target:{closest:()=>({dataset:{symbol:'QA000'},querySelector:()=>el('old')})}});
  assert.match(el('screenDetail').innerHTML,/未关联同代码/);
  assert.doesNotMatch(el('screenDetail').innerHTML,/screenChart|data-pin/);
  assert.equal(run('screenLists.get("pass").size'),3);
  el('screenCapMin').value='102';el('screenCapMin').oninput();
  assert.equal(el('screenCount').textContent,'共 1 只');
  assert.doesNotMatch(el('screenList').innerHTML,/已离池/);
});

test('resume skips seen issues, deliberately skipped or failed charts stay unread, new batches reset',async()=>{
  const {state,el,ready,settle,run,errors}=fixture(4);addReview(state);await ready();
  el('screenOpen').click();await settle();el('screenReview').click();await settle();
  assert.equal(el('reviewPane').hidden,false);
  assert.match(el('reviewBody').innerHTML,/双强股.*21.00%.*20.40%/);
  assert.match(el('reviewProgress').textContent,/已看 1 \/ 3/);
  assert.match(el('instruments').innerHTML,/已复盘/);
  el('reviewSkip').click();await settle();
  assert.equal(run('selected'),'s:QA001');
  assert.equal(run('reviewUI.viewed("s:QA000")'),false);
  assert.equal(run('reviewUI.viewed("s:QA001")'),true);
  state.failBars=true;el('reviewNext').click();await settle();
  assert.equal(run('reviewUI.viewed("s:QA003")'),false);
  assert.equal(el('notice').hidden,false);
  assert.equal(errors.length,1);
  state.failBars=false;el('notice').querySelector('button').click();await settle();
  assert.equal(run('reviewUI.viewed("s:QA003")'),true);
  el('reviewClose').click();el('resumePicks').click();await settle();
  assert.equal(run('selected'),'s:QA000');
  assert.equal(el('reviewToggle').textContent,'收起复盘');
  state.generation++;await run('marketSync.check()');await settle();
  assert.equal(el('reviewPane').hidden,true);
  assert.equal(run('reviewUI.viewed("s:QA000")'),false);
  assert.match(el('resumePicks').textContent,/开始复盘/);
  run('chart.changeCycle("week");priceMode="raw"');
  el('resumePicks').click();await settle();
  assert.equal(run('selected'),'s:QA000');
  assert.equal(run('chart.cycle'),'day');
  assert.equal(run('priceMode'),'forward');
});

test('signals require confirmed identities and a fresh batch, hide on demand, and never mark a preview',async()=>{
  const {state,run,el,ready,settle}=fixture(4);addReview(state);
  state.preliminary=true;state.step=3;
  state.review.series.IDQA000.push(null,['2026-11-26',1,988,999,999,-1],
    ['2026-11-26',2,1111,900,null,state.generation-1],
    ['2026-11-26',4,900,950,950,null]);
  await ready();await settle();
  assert.equal(run('chart.signals.size'),1);
  assert.equal(run('chart.signals.get("2026-11-25")[0]'),1);
  assert.match(el('updated').textContent,/初选/);
  state.preliminary=false;state.step=4;state.generation+=2;
  await run('marketSync.check()');
  assert.equal(run('chart.signals.get("2026-11-27")[0]'),3);
  assert.match(el('updated').textContent,/已终核/);
  el('signalCheck').checked=false;el('signalCheck').onchange();
  assert.equal(run('chart.signals'),null);
  el('signalCheck').checked=true;el('signalCheck').onchange();
  assert.equal(run('chart.signals.has("2026-11-27")'),true);
  state.stale=true;await run('marketSync.check()');
  assert.equal(run('chart.signals.size'),0);
  assert.equal(el('screenChanges').hidden,true);
  assert.equal(el('screenReview').hidden,true);
  assert.equal(el('reviewToggle').hidden,true);
});
