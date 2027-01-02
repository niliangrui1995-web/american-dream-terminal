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

function fixture(n=1,dreamProfile,published=false,{storage={},locks,hash='',onBoot,createMinuteView,withMinutes=false,loadedSite,
  liveQuotes,day='2026-11-27',first='2026-11-25'}={}){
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
  el('html').hidden=false;
  if(loadedSite)el('meta[name="dream-site"]').content=loadedSite;
  if(published)el('html')['data-published']=true;
  const name=i=>'QA'+String(i).padStart(3,'0');
  const all=Array.from({length:n},(_,i)=>name(i));
  const issue=symbol=>state.issues?.[symbol]??'ID'+symbol;
  const stock=symbol=>({id:'s:'+symbol, symbol,name:symbol+' Common Stock',category:'equity_candidate',
      securityId:issue(symbol),first,last:day,close:12,count:2,
      identityIssue:state.forReview?'待核实':'',repairedZeroDay:state.repairedDay,...state.listings?.[symbol]});
  const row=(symbol,i)=>({symbol,last:day,first,bars:2,tradedBars:2,volume:100,close:12,rps120:100-i/10,
    securityId:state.wrongIssue?'retired':stock(symbol).securityId,issues:[],notes:[],marketCap:1e10+i*1e8,
    status:'pass',hits:i%2?['MRGC']:['MRGC','SXHCG'],values:[1,Number(!(i%2)),1],...state.changes?.[symbol]});
  function reply(url){
    log.push(url);
    const {version}=state;
    const id=decodeURIComponent(url.split('?id=')[1]||'');
    const symbol=id.slice(2),securityId=issue(symbol);
    const basis={version,revision:'events',identityRevision:'issuer',through:state.actionThrough??day};
    const signature='sig'+state.generation, generated=state.generation;
    const screening={version,day,generated,signature,ready:state.status,step:state.step,preliminary:state.preliminary,
      waitingFor:state.waitingFor,
      reportVersion:state.reportVersion??version,running:false,stale:!!state.stale,cloud:{revision:state.revision}};
    switch(url.split('?')[0]){
      case '/api/instruments':{
        const reply={version,asof:day,identityRevision:'issuer',volumeRevision:state.volumeRevision,
          marketHours:state.marketHours,items:all.filter(s=>s!==state.missing).map(stock)};
        if(state.paused)return new Promise(resolve=>{state.resume=()=>resolve(reply)});
        return reply;
      }
      case '/api/quotes':return {...basis,quotes:Object.fromEntries(all.map(s=>['s:'+s,state.quotePair??[day,12,
        state.forReview?null:10,state.forReview?null:state.adjusted??10,state.forReview?'待核实':'']]))};
      case '/api/market-caps':return {version,identityRevision:'issuer',day,caps:{},revision:'caps',...state.marketCaps};
      case '/api/close-preview':return {...state.preview};
      case '/api/sparks':return {};
      case '/api/bars':
        if(state.failBars)throw Error('mock transient failure');
        return {version,id,securityId,rows:[[first,10,10,10,10,100,'mock',false],[day,12,12,12,12,100,'mock',false]],
          ...state.bars};
      case '/api/actions':
        if(state.failActions)throw Error('mock unavailable action plan');
        return {...basis,id,securityId,first,count:2,issues:state.actionIssues||[],events:state.events||[],
          blocked:state.actionBlocked};
      case '/api/update/status':
        if(state.failStatus)throw Error('update service unavailable');
        return {version,day,screening,stocks:n,stockTotal:n,indices:0,indexTotal:0,running:false,queued:false,
          volumeRevision:state.volumeRevision,review:state.audit,stages:state.stages,
          preview:state.preview,overdue:state.overdue,error:state.overdue?'云端行情未按时发布':'',
          cloud:published?{revision:state.revision,site:state.site,source:state.source,saved:123,signedIn:true}:null};
      case '/api/screen/status':return screening;
      case '/api/screen':{
        const pool=state.screenSymbols??all,size=pool.length;
        return {version,day,generated:state.moved?generated+1:generated,signature,rows:pool.map(row),samples:{50:size,120:size,250:size},
        step:state.step,preliminary:state.preliminary,review:state.review,waitingFor:state.waitingFor,verifiedAt:state.verifiedAt,
        history:state.history??(state.review?{membershipVerified:!state.preliminary,priorDays:1}:undefined),audit:{day,signature},
        comparison:state.comparison,counts:{pass:size},covered:size,total:size,eventsThrough:day,meta:{title:'QA',rules:['MRGC','SXHCG',''].map(name=>({name,expr:'C>0'})),
          branches:{MRGC:[],SXHCG:[]},percent:[],minMarketCap:1e10,completeWindows:state.completeWindows,...state.capMeta}};
      }
      default: throw Error(url)
    }
  }
  const matchMedia=()=>({addEventListener(){},matches:false});
  const env=vm.createContext({document:doc,window:{matchMedia,dreamProfile,createMinuteView,liveQuotes,navigator:{locks},addEventListener:(name,cb)=>(windowListeners[name]??=[]).push(cb),
    dispatchEvent:ev=>windowListeners[ev.type]?.forEach(cb=>cb(ev)),
    companySearch:{load:()=>({}),labels:t=>[t.name]}}, matchMedia,CustomEvent:class{constructor(type,init){this.type=type;this.detail=init?.detail}},
    icon:()=>'',logo:()=>'',setupWatchlist:()=>()=>{}, ResizeObserver:class{observe(){}},
    requestAnimationFrame:()=>1,setTimeout:()=>1,clearTimeout(){}, Option:class{},AbortController,
    addEventListener(){},getComputedStyle:()=>({display:'none'}),
    location:{hash,protocol:'mock:'},localStorage:storage,history:{replaceState(){}},
    console:{error:e=>errors.push(String(e))},fetch:async url=>({ok:true,json:()=>reply(url),
      headers:{get:key=>key==='X-Dream-Preview'?state.preview?.day:
        url==='/api/close-preview'&&state.previewRevision||url==='/api/screen'&&state.nextRevision||state.revision}})});
  const run=code=>vm.runInContext(code,env);
  Object.assign(env,vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+
    '\n({sameReview,advanceReview,canListIssue})'));
  const minuteScripts=withMinutes?['sessions.js','intraday.js']:[];
  for(const name of ['names.js','chart.js','quotes.js','watchlist.js','market-sync.js','updates.js',...minuteScripts,'app.js','review.js','screen.js']){
    const source=readFileSync(join(__dirname,'web',name),'utf8');
    if(name==='app.js'&&onBoot)onBoot(env,run);
    run(onBoot?source:source.replace(/^boot\(\);$/m,''));
    if(name==='watchlist.js')env.setupWatchlist=(_list,commit)=>{env.reorder=commit;return ()=>{}};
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

function publishedFixture(options){
  let checks=0;
  const account={
    attach(){},put(){},get:(key,fallback)=>fallback,replaced:()=>[],list:()=>[],status:()=>'saved',
    async check(){checks++;return true}
  };
  const app=fixture(2,account,true,options);
  app.state.revision='current';
  return {...app,checks:()=>checks};
}

function homeListings(){
  return {
    QA000:{id:'s:AAPL',symbol:'AAPL',securityId:'IDAAPL'},
    QA001:{id:'i:NDX',symbol:'NDX',category:'index',securityId:null}
  };
}

test('网页登录默认显示纳指100，保留指定标的与页内切换，不改写最近浏览',async()=>{
  for(const [hash,expected] of [['','i:NDX'],['#s%3AAAPL','s:AAPL'],['#s%3AMISSING','i:NDX']]){
    const {state,ready,run}=publishedFixture({hash});
    state.listings=homeListings();
    await ready();
    assert.equal(run('chart.item.id'),expected);
    assert.equal(run('location.hash'),hash);
    assert.equal(run('recent.length'),0);
    if(!hash){
      await run("select('s:AAPL',false);");
      await run('refreshCatalog()');
      assert.equal(run('chart.item.id'),'s:AAPL');
    }
  }
  const desktop=fixture(2);
  desktop.state.listings=homeListings();
  await desktop.ready();
  assert.equal(desktop.run('chart.item.id'),'s:AAPL');
});

function chartPage(hash='',published=true){
  const options={hash,withMinutes:true};
  const app=published?publishedFixture(options):fixture(2,null,false,options);
  const {state,el,run}=app;
  state.listings=homeListings();
  state.marketHours=[['2026-11-27',Date.parse('2026-11-27T14:30Z')/1000,Date.parse('2026-11-27T18:00Z')/1000]];
  run("Date.now=()=>Date.parse('2026-11-27T19:00Z')");
  el('minutePlot').getBoundingClientRect=()=>({width:0,height:0});
  el('minuteRefresh').querySelector=()=>el('refreshLabel');
  const cycles=el('cycles');
  cycles.querySelectorAll=()=>cycles.children;
  for(const cycle of ['day','week']){
    const button=el(cycle);
    button.dataset.cycle=cycle;
    button.closest=()=>button;
    cycles.append(button);
  }
  run('syncScale()');
  return app;
}

test('网页版首页和个股链接直接进入分时，手动选择的 K 线周期在页内刷新和切换标的时保留',async()=>{
  for(const [hash,id,cycle] of [['','i:NDX','day'],['#s%3AAAPL','s:AAPL','week']]){
    const {ready,run,el,errors}=chartPage(hash);
    run('account').get=(key,fallback)=>key==='chartScale'?{cycle,ranges:{}}:fallback;
    await ready();
    assert.equal(run('chart.item.id'),id);
    assert.equal(el('minutePanel').hidden,false);
    assert.equal(el('minuteRanges').hidden,id==='i:NDX');
    assert.equal(el('minuteTab')['aria-pressed'],'true');
    assert.match(el('quote').innerHTML,id==='i:NDX'?/盘中分时/:/全天分时/);
    run("applyAccount(['chartScale'])");
    assert.equal(run('chart.cycle'),cycle);
    assert.equal(el(cycle)['aria-pressed'],'false');
    el('cycles').onclick({target:el(cycle)});
    assert.equal(el('minutePanel').hidden,true);
    await run('refreshCatalog()');
    await run("select(selected==='i:NDX'?'s:AAPL':'i:NDX',false)");
    assert.equal(el('minuteTab')['aria-pressed'],'false');
    assert.equal(el(cycle)['aria-pressed'],'true');
    assert.equal(run('chart.cycle'),cycle);
    el('minuteTab').click();
    await run('refreshCatalog()');
    assert.equal(el('minutePanel').hidden,false);
    assert.deepEqual(errors,[]);
  }
});

test('没有交易日历时保留 K 线，桌面版仍以 K 线启动',async()=>{
  for(const published of [true,false]){
    const {state,el,ready}=chartPage('',published);
    if(published)state.marketHours=[];
    await ready();
    assert.equal(el('minuteTab').hidden,published);
    assert.equal(el('minutePanel').hidden,true);
    assert.equal(el('day')['aria-pressed'],'true');
  }
});

function listFixture(cloud,{saved=false,sid='US-'+'a'.repeat(24),...options}={}){
  const rows=saved?[['s:QA000',sid]]:[],fields={watch:rows,recent:rows};
  const storage={'atlas.localLists':JSON.stringify({version:1,revision:1,...fields})};
  const build=vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+'\ncreateAccountProfile',
    {CYCLES:{day:{span:6}},TextEncoder});
  const account=cloud?build({fields,tag:'test',revision:1},{
    visible:()=>false,cancel(){},status(){},later:()=>1,id:()=>1,request:()=>new Promise(()=>{})
  }):null;
  const app=fixture(2,account,cloud,{...options,storage});
  if(cloud)app.state.revision='current';
  app.state.issues={QA000:sid};
  return app;
}

test('本机和云端按相同的证券绑定加入自选和最近记录，目录暂缺不等于身份冲突',async()=>{
  for(const cloud of [false,true]){
    for(const [identityIssue,allowed,sid] of [
      ['',true],['当期交易所目录未列出',true],['交易所目录未就绪，暂停合并新日线',true],
      ['代码重新出现，证券身份待核实',false],['同代码的发行人 CIK 改变，待核实',false],
      ['当期交易所目录未列出，另有身份冲突',false],['',false,''],['当期交易所目录未列出',false,'']
    ]){
      const {run,ready,el,state,documentListeners,errors}=listFixture(cloud,{sid});
      state.listings={QA000:{identityIssue}};
      await ready();
      run("query.value='QA000';$('dropdown').hidden=false;renderResults()");
      assert.match(el('results').innerHTML,/data-pin="s:QA000"/);
      const pin=()=>documentListeners.click({target:{closest:key=>key==='[data-pin]'?{dataset:{pin:'s:QA000'}}:null}});
      pin();
      const context=JSON.stringify({cloud,identityIssue,sid});
      assert.equal(run("watch.includes('s:QA000')"),allowed,context);
      assert.match(el('toast').textContent,allowed?/已加入自选/:/核对证券身份/,context);
      await run("select('s:QA000',true)");
      assert.equal(run("recent.includes('s:QA000')"),allowed,context);
      if(allowed){pin();assert.equal(run("watch.includes('s:QA000')"),false)}
      assert.deepEqual(errors,[]);
    }
    const {run,ready,state}=listFixture(cloud,{saved:true});
    state.listings={QA000:{identityIssue:'代码重新出现，证券身份待核实'}};
    await ready();
    assert.equal(run("watch.includes('s:QA000')"),true);
    run("addOrRemove('s:QA000');tab='history';$('editList').click()");
    assert.equal(run("watch.length+recent.length"),0);
    const reused=listFixture(cloud,{saved:true});
    const prior=reused.state.issues.QA000;
    reused.state.issues.QA000='US-'+'b'.repeat(24);
    reused.state.listings={QA000:{identityIssue:'当期交易所目录未列出'}};
    await reused.ready();
    await reused.run("addOrRemove('s:QA000');select('s:QA000')");
    assert.equal(reused.run("watch.length+recent.length"),0);
    reused.state.issues.QA000=prior;
    await reused.run('refreshCatalog()');
    assert.equal(reused.run("watch.length+recent.length"),2);
  }
});

test('an open page distinguishes a new site from data-only publications without interrupting polling',async()=>{
  const loadedSite='1'.repeat(64),newSite='2'.repeat(64);
  const {ready,state,el,run,checks,log,errors}=publishedFixture({loadedSite});
  state.site=loadedSite;
  state.source='a'.repeat(40);
  await ready();
  const note=el('siteUpdate'),header=el('updates');
  assert.equal(note.hidden,true);
  state.revision='prices-only';state.source='b'.repeat(40);
  await run('marketSync.check()');
  assert.equal(run('catalogRevision'),state.revision);
  assert.equal(note.hidden,true);
  assert.equal(header.dataset.newSite,undefined);
  assert.match(el('cloudSaved').title,/云端发布.*GitHub 版本 b{12}/);
  const requests=log.filter(x=>x==='/api/instruments').length;
  state.site=newSite;
  await run('marketSync.check()');
  assert.equal(note.hidden,false);
  assert.match(note.textContent,/网页已更新.*整页刷新.*重新登录/);
  assert.equal(header.dataset.newSite,'true');
  assert.equal(header['aria-describedby'],'siteUpdate');
  assert.equal(run('reloadNeeded'),false);
  assert.equal(checks(),0);
  await el('checkNow').onclick();
  assert.equal(checks(),1);
  assert.match(el('toast').textContent,/网页有新版/);
  assert.equal(log.filter(x=>x==='/api/instruments').length,requests);
  state.failStatus=true;
  await run('marketSync.check()');
  assert.equal(header.dataset.verdict,'离线');
  assert.equal(note.hidden,false);
  state.failStatus=false;
  state.revision='next-prices';
  await run('marketSync.check()');
  assert.equal(run('catalogRevision'),state.revision);
  assert.equal(note.hidden,false);
  state.site=loadedSite;
  await run('marketSync.check()');
  assert.equal(note.hidden,true);
  assert.equal(note.textContent,'');
  assert.equal(header.dataset.newSite,undefined);
  assert.equal(header['aria-describedby'],undefined);
  assert.deepEqual(errors,[]);
});

test('no site mismatch is inferred from an old or malformed header, a source change or a local page',async()=>{
  const a='a'.repeat(64),b='b'.repeat(64);
  for(const [local,remote] of [[undefined,b],[a,undefined],[a,''],[a,b.slice(1)],[a,[b]],[a.toUpperCase(),b]]){
    const {ready,state,el}=publishedFixture({loadedSite:local});
    state.site=remote;state.source='c'.repeat(40);
    await ready();
    assert.equal(el('siteUpdate').hidden,true);
    assert.equal(el('updates').dataset.newSite,undefined);
  }
  const {el,run}=fixture(1,null,false,{loadedSite:a});
  run('updatePanel.checkSite({site:"'+b+'"})');
  assert.equal(el('siteUpdate').hidden,true);
});

test('a new website respects unsaved settings and survives a failed catalog switch',async()=>{
  const {ready,state,el,run,checks}=publishedFixture({loadedSite:'a'.repeat(64)});
  state.site='a'.repeat(64);
  await ready();
  run("account.dirty=()=>true;account.status=()=>'pending'");
  state.site='b'.repeat(64);
  state.revision='mismatch';
  state.preview={day:'2026-11-30',baseDay:'2026-11-26',version:2,rows:{}};
  await run('marketSync.check()');
  assert.equal(run('catalogRevision'),'current');
  assert.equal(el('siteUpdate').hidden,false);
  assert.match(el('siteUpdate').textContent,/保持本页打开.*同步/);
  assert.doesNotMatch(el('siteUpdate').textContent,/整页刷新/);
  run("account.dirty=()=>false;account.status=()=>'saving';window.dispatchEvent({type:'profile-status'})");
  assert.match(el('siteUpdate').textContent,/保持本页打开/);
  run("account.status=()=>'saved';account.problem=()=>'blocked';window.dispatchEvent({type:'profile-status'})");
  assert.match(el('siteUpdate').textContent,/保持本页打开/);
  run("account.status=()=>'defaults';account.problem=()=>'';window.dispatchEvent({type:'profile-status'})");
  assert.match(el('siteUpdate').textContent,/整页刷新/);
  assert.equal(checks(),0);
  assert.equal(run('reloadNeeded'),false);
  state.preview=null;
  await run('marketSync.check()');
  assert.equal(run('catalogRevision'),state.revision);
  assert.equal(el('siteUpdate').hidden,false);
});

test('a mixed published page preserves edits and requests a manual reload before fetching anything',async()=>{
  for(const missing of ['unsyncedLogout','marketRead','suspendLogout','visibleRows','capBasis','adjustmentNote',null]){
    const actions=[];
    const account={
      attach(){},put(){actions.push('put')},get:(key,fallback)=>fallback,replaced:()=>[],list:()=>[],
      status:()=>'pending',dirty:()=>true,suspendLogout(){actions.push('suspend')},
      sync(){actions.push('sync')},close(){actions.push('close')}
    };
    const app=fixture(1,account,true,{onBoot(env,run){
      env.location.reload=env.location.replace=()=>actions.push('leave');
      env.window.startWorldClocks=()=>actions.push('clock');
      for(const name of ['sessions.js','intraday.js'])run(readFileSync(join(__dirname,'web',name),'utf8'));
      if(missing==='unsyncedLogout'){
        const find=env.document.getElementById;
        env.document.getElementById=id=>id===missing?null:find(id);
      }
      if(missing==='marketRead')run('marketRead=undefined');
      if(missing==='suspendLogout')delete account.suspendLogout;
      if(missing==='visibleRows')env.window.createMinuteView=()=>({});
      if(missing==='capBasis')delete env.window.quoteView.capBasis;
      if(missing==='adjustmentNote')delete env.window.quoteView.adjustmentNote;
    }});
    await app.settle();
    assert.deepEqual(app.errors,[],missing);
    if(!missing){
      assert.ok(app.log.includes('/api/instruments'));
      assert.ok(app.log.includes('/api/screen'));
      assert.deepEqual(actions,['clock']);
      assert.equal(app.el('notice').hidden,true);
      continue;
    }
    app.run("window.dispatchEvent({type:'online'});window.dispatchEvent({type:'market-ready'})");
    await app.settle();
    assert.deepEqual(app.log,[],missing);
    assert.deepEqual(actions,[],missing);
    assert.equal(app.el('query').disabled,true);
    assert.equal(app.el('notice').hidden,false);
    assert.match(app.el('notice').textContent,/保存.*刷新.*登录/);
  }
});

test('screening and export remain usable on a page without the optional scope note',async()=>{
  const {run,ready,el,settle}=publishedFixture();
  run("const findNode=document.getElementById;document.getElementById=id=>id==='screenScope'?null:findNode(id)");
  await ready();
  el('screenOpen').click();await settle();
  el('screenFind').value='QA001';el('screenFind').oninput();
  assert.equal(el('screenSave').disabled,false);
  assert.match(el('screenSave').title,/1 只.*仅匹配结果/);
});

test('a verified one-year 5B pool appears on refresh and page filters never rerank or add smaller stocks',async()=>{
  const {state,el,ready,settle,run}=fixture(3);
  state.capMeta={capAsOf:'2026-11-27',capUniverse:true,minMarketCap:5_000_000_000,minListingYears:1};
  state.step=3;state.preliminary=true;state.screenSymbols=[];
  state.waitingFor=['等待当日市值核验','等待开盘前终核'];
  await ready();el('screenOpen').click();await settle();
  assert.match(el('screenInfo').textContent,/等待当日市值核验/);
  assert.match(el('screenGroupButtons').innerHTML,/全部入选 <b>—.*待核查 <b>—.*股票池 <b>—/);
  assert.equal(el('screenSave').disabled,true);
  state.waitingFor=['等待开盘前终核'];state.screenSymbols=['QA000','QA002'];
  state.changes={QA000:{marketCap:5_000_000_000,first:'2025-11-27'},
    QA001:{marketCap:4_999_999_999},QA002:{first:'2023-10-10'}};
  state.generation++;await run('marketSync.check()');
  assert.match(el('screenSub').textContent,/股票池.*收盘市值 ≥ 50 亿美元.*上市满 1 年/);
  assert.match(el('screenInfo').textContent,/有成交 2 \/ 2.*池内 RPS 样本 50 日 2.*120 日 2.*250 日 2/);
  assert.match(el('screenGroupButtons').innerHTML,/股票池 <b>2/);
  assert.match(el('screenList').innerHTML,/QA000.*QA002/);
  assert.doesNotMatch(el('screenList').innerHTML,/QA001/);
  el('screenCapMax').value='50';el('screenCapMax').oninput();
  assert.match(el('screenList').innerHTML,/QA000/);
  assert.doesNotMatch(el('screenList').innerHTML,/QA001|QA002/);
  assert.match(el('screenInfo').textContent,/RPS 样本 50 日 2/);
  assert.match(el('screenDetail').innerHTML,/入池条件.*50 亿美元.*上市满 1 年/);
  assert.match(run("reviewReason({},{departed:true,leftFor:'belowMinimum'})"),/市值低于/);
  assert.match(run("reviewReason({},{departed:true,leftFor:'noCap'})"),/尚未核实/);
});

test('screening preserves the cap source across a release and does not relabel fallback amounts',async()=>{
  for(const legacy of [true,false])for(const source of ['Nasdaq','Tencent']){
    const {run,state,ready,el,settle}=publishedFixture();
    const day='2026-11-27',fallback=source==='Tencent';
    state.marketCaps={source,asOf:day,caps:{'s:QA000':1e10}};
    state.capMeta=fallback?{capAsOf:day,capSource:source}:{capAsOf:day};
    // An already loaded entry script uses the previous Nasdaq-only helper.
    if(legacy)run(`delete view.capBasis;
      const cap=view.marketCap;
      view.marketCap=(t,b,...args)=>b?.source==='Nasdaq'?cap(t,b,...args):null;
      view.capTitle=v=>v==null?'暂无':'Nasdaq'`);
    await ready();el('screenOpen').click();await settle();
    el('screenFind').value='QA000';el('screenFind').oninput();
    assert.equal(el('screenSave').disabled,false);
    run(`let output;const URL={createObjectURL:parts=>{output=parts.join('');return 'memory'}};
      const Blob=class{constructor(parts){return parts}};
      document.createElement=()=>({click(){}})`);
    el('screenSave').click();
    const [header,row]=run('output').replace(/^\uFEFF/,'').split('\r\n').map(line=>line.slice(1,-1).split('","'));
    const values=Object.fromEntries(header.map((key,i)=>[key,row[i]]));
    const hidden=legacy&&fallback;
    assert.equal(values['市值（美元）'],hidden?'':'10000000000');
    assert.equal(values['市值日期依据'],hidden?'':fallback?'腾讯美股收盘':'Nasdaq 标注');
    for(const id of ['quote','screenList','screenDetail']){
      if(!hidden)assert.match(el(id).innerHTML,fallback?/腾讯/:/Nasdaq/);
      if(fallback)assert.doesNotMatch(el(id).innerHTML,/Nasdaq/);
    }
    if(hidden)assert.match(el('screenSub').textContent,/腾讯.*保存.*刷新/);
  }
});

test('local tabs bind identities to each list and rebase overlapping edits onto the latest stored version',async()=>{
  for(const serialize of [false,true]){
    const writes=[],locks=serialize?{request(name,fn){writes.push(fn);return Promise.resolve()}}:null;
    const storage={'atlas.watch':'[]'};
    const flush=()=>{while(writes.length)writes.shift()()};
    const tab=()=>fixture(3,null,false,{storage,locks});
    const a=tab(),b=tab(),read=()=>JSON.parse(storage['atlas.localLists']);
    const refresh=app=>app.run("window.dispatchEvent({type:'storage',key:'atlas.localLists'})");
    await a.ready();await b.ready();flush();
    a.run("addOrRemove('s:QA001')");
    await b.run("select('s:QA000')");
    b.run("addOrRemove('s:QA002')");
    flush();refresh(a);refresh(b);
    const before=read();
    assert.deepEqual(before.watch,[['s:QA002','IDQA002'],['s:QA001','IDQA001']]);
    assert.deepEqual(before.recent,[['s:QA000','IDQA000']]);
    assert.deepEqual(Array.from(a.run('watch')),['s:QA002','s:QA001']);
    a.run("addOrRemove('s:QA001')");
    b.run("reorder(['s:QA001','s:QA002'],'s:QA001',0)");
    await b.run("select('s:QA001')");
    flush();refresh(a);refresh(b);
    assert.ok(read().revision>before.revision);
    assert.deepEqual(read().watch,[['s:QA002','IDQA002']]);
    assert.deepEqual(read().recent,[['s:QA001','IDQA001'],['s:QA000','IDQA000']]);
    a.run("tab='history';$('editList').click()");
    await b.run("select('s:QA002')");flush();refresh(a);
    assert.deepEqual(read().recent,[['s:QA002','IDQA002']]);
    assert.deepEqual(read().watch,[['s:QA002','IDQA002']]);
  }
});

test('local migration preserves missing issues and quarantines an unbound legacy stock',async()=>{
  const storage={'atlas.watch':'["s:QA001","s:QA002"]','atlas.savedIssues':'{"s:QA001":"IDQA001"}'};
  const app=fixture(3,null,false,{storage});
  app.state.missing='QA001';
  await app.ready();
  assert.deepEqual(Array.from(app.run('watch')),[]);
  app.state.missing=null;await app.run('refreshCatalog()');
  assert.deepEqual(Array.from(app.run('watch')),['s:QA001']);
  app.state.issues={QA001:'NEW'};await app.run('refreshCatalog()');
  assert.deepEqual(Array.from(app.run('watch')),[]);
  assert.match(app.el('toast').textContent,/证券身份/);
  await app.run("select('s:QA001')");
  assert.deepEqual(Array.from(app.run('watch')),[]);
  const stored=JSON.parse(storage['atlas.localLists']);
  assert.deepEqual(stored.watch,[['s:QA001','IDQA001'],['s:QA002',null]]);
  assert.deepEqual(stored.recent,[['s:QA001','NEW']]);
  app.run("addOrRemove('s:QA001')");
  assert.deepEqual(Array.from(app.run('watch')),['s:QA001']);
});

test('a stale desktop cannot discard another tab’s newly bound issue under the same symbol',async()=>{
  const storage={'atlas.watch':'["s:QA001"]','atlas.savedIssues':'{"s:QA001":"IDQA001"}'};
  const old=fixture(2,null,false,{storage}),current=fixture(2,null,false,{storage});
  await old.ready();
  current.state.issues={QA001:'NEW'};
  await current.ready();current.run("addOrRemove('s:QA001')");
  old.run("addOrRemove('s:QA001')");
  await old.run("select('s:QA000')");
  assert.deepEqual(JSON.parse(storage['atlas.localLists']).watch,[['s:QA001','NEW']]);
  assert.deepEqual(Array.from(old.run('watch')),[]);
  // A storage event updates the list, not the stale tab's security directory.
  old.run("window.dispatchEvent({type:'storage',key:'atlas.localLists'});addOrRemove('s:QA001')");
  assert.deepEqual(JSON.parse(storage['atlas.localLists']).watch,[['s:QA001','NEW']]);
});

test('a direct chart cannot silently change issuer even outside all saved lists',async()=>{
  for(const cloud of [true,false]){
    const app=cloud?publishedFixture():fixture(2);
    app.run("location.hash='#s%3AQA001';if(account)account.visit=id=>[id]");
    await app.ready();
    assert.equal(app.run('chart.item.securityId'),'IDQA001');
    const reads=()=>app.log.filter(x=>x==='/api/bars?id=s%3AQA001').length;
    app.state.issues={QA001:'NEXT'};app.state.version++;
    await app.run('marketSync.check()');await app.settle();
    assert.equal(app.run('chart.rows.length'),0);
    assert.equal(app.run('selected'),'');
    assert.equal(app.el('notice').hidden,false);
    assert.match(app.el('notice').innerHTML,/证券身份/);
    assert.equal(app.el('photo').disabled,true);
    await app.run('refreshCatalog()');
    assert.equal(reads(),1);
    app.el('notice').querySelector('button').click();await app.settle();
    assert.equal(app.run('chart.item.securityId'),'NEXT');
    assert.equal(reads(),2);
    await app.run('refreshCatalog()');
    assert.equal(app.run('chart.item.securityId'),'NEXT');
    assert.equal(app.el('notice').hidden,true);
  }
});

test('acquiring a verified identity does not retroactively identify a chart with no binding',async()=>{
  const {run,state,ready,el}=fixture(2);
  state.issues={QA000:''};
  await ready();
  state.issues={QA000:'new-issue'};
  await run('refreshCatalog()');
  assert.equal(run('selected'),'');
  assert.equal(run('chart.rows.length'),0);
  assert.match(el('notice').innerHTML,/证券身份/);
});

test('a blocked account explains why and only the manual sync action invokes resolution',async()=>{
  const {run,el,ready}=publishedFixture();
  await ready();
  run(`let resolutions=0;
    Object.assign(window.dreamProfile,{
      status:()=>'pending',dirty:()=>true,problem:()=>'本次修改超过上限',
      resolve:async()=>{resolutions++;return false}
    });
    window.dispatchEvent(new CustomEvent('profile-status'))`);
  assert.equal(el('watchSync').textContent,'待处理');
  assert.match(el('watchSync').title,/超过上限/);
  assert.match(el('watchSync')['aria-label'],/超过上限/);
  run('checkAccountList()');
  assert.equal(run('resolutions'),0);
  await el('watchSync').onclick();
  assert.equal(run('resolutions'),1);
  assert.equal(el('toast').textContent,'本次修改超过上限');
  run("window.dispatchEvent({type:'profile-notice',detail:'证券身份已变化'})");
  assert.equal(el('toast').textContent,'证券身份已变化');
});

function browserProfile(){
  const seed={fields:{watch:[]},revision:1,tag:'1'.repeat(36)};
  const events={},posts=[],leaving=[];
  function warns(){
    let blocked=false;
    events.beforeunload({preventDefault(){blocked=true}});
    return blocked;
  }
  const env={window:{dispatchEvent(){}},Event:class{},CustomEvent:class{},
    document:{documentElement:{hasAttribute:()=>true},body:{},addEventListener(){},
      querySelector:()=>({content:encodeURIComponent(JSON.stringify(seed)),remove(){}})},
    addEventListener:(name,cb)=>events[name]=cb,matchMedia:()=>({matches:false}),
    setTimeout(){},clearTimeout(){},crypto:{randomUUID:()=>String(posts.length+1)},
    location:{replace:url=>leaving.push([url,warns()])},AbortController,TextEncoder,CYCLES:{day:{span:12,min:1}},
    fetch:(url,options)=>new Promise(resolve=>posts.push({url,options,resolve}))};
  vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8'),env);
  const account=env.window.dreamProfile;
  account.attach(new Map([['s:ABC',{securityId:'US-'+'a'.repeat(24)}]]),[],{},()=>null,()=>{});
  function answer(i,status=200){
    const {options,resolve}=posts[i];
    const fields=JSON.parse(options.body).fields;
    Object.assign(seed.fields,fields);seed.revision++;
    resolve({status,json:async()=>structuredClone(seed)});
  }
  return {account,events,posts,warns,leaving,answer};
}

test('unloading warns throughout a save, including a queued edit and an in-flight pagehide',async()=>{
  const {account,events,posts,warns,answer,leaving}=browserProfile();
  assert.equal(warns(),false);
  account.pin('s:ABC',false);
  account.put('priceMode','source');
  assert.equal(account.status(),'saving');
  assert.equal(warns(),true);
  events.pagehide();
  assert.equal(posts.length,1);
  assert.equal(posts[0].options.keepalive,true);
  answer(0);await new Promise(resolve=>setImmediate(resolve));
  assert.equal(warns(),true);
  assert.equal(JSON.parse(posts[1].options.body).fields.priceMode,'source');
  answer(1);assert.equal(await account.check(),true);
  assert.equal(warns(),false);
  account.close();
  assert.deepEqual(leaving,[['/',false]]);
});

test('confirmed discard and passive session loss release the unload guard before navigating',async()=>{
  for(const cause of ['discard','account',401,403,412]){
    const {account,warns,answer,leaving,posts}=browserProfile();
    account.pin('s:ABC',false);
    assert.equal(warns(),true);
    if(cause==='discard'){account.suspendLogout(true);account.close()}
    else if(cause==='account')account.event('a different session',2);
    else {
      answer(0,cause);
      const check=account.check();
      if(cause===401){
        await new Promise(resolve=>setImmediate(resolve));
        assert.equal(posts[1].options.method,'GET');
        posts[1].resolve({status:401});
      }
      await check;
    }
    assert.equal(account.dirty(),false);
    assert.deepEqual(leaving,[['/',false]]);
  }
});

test('a rotated cookie for the same account retains unsaved edits and retries the original request',async()=>{
  const {account,warns,leaving,posts,answer}=browserProfile();
  account.pin('s:ABC',false);
  const saving=account.check();
  posts[0].resolve({status:401});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(posts[1].options.method,'GET');
  assert.equal(posts[1].options.headers['X-Dream-Profile'],account.tag);
  posts[1].resolve({status:204});
  assert.equal(await saving,false);
  assert.equal(warns(),true);
  assert.deepEqual(leaving,[]);
  const retry=account.sync();
  assert.equal(posts[2].options.body,posts[0].options.body);
  answer(2);
  assert.equal(await retry,true);
  assert.equal(warns(),false);
});

test('profile keepalive uses UTF-8 bytes and a rejected save still warns',async()=>{
  const {account,warns,posts,answer}=browserProfile();
  account.put('screenCapRange',['中'.repeat(21000),'']);
  const saving=account.sync();
  const {body,keepalive}=posts[0].options;
  assert.ok(body.length<60000&&Buffer.byteLength(body)>60000);
  assert.equal(keepalive,false);
  answer(0,422);assert.equal(await saving,false);
  assert.equal(warns(),true);
});

test('an expired market request closes the active profile before redirecting',async()=>{
  const {run}=publishedFixture();
  run(`let closed=0, redirects=0;
    account.close=()=>closed++;
    location.protocol='https:'; location.replace=()=>redirects++;
    fetch=async()=>({status:401,ok:false})`);
  await assert.rejects(run("load('/api/instruments')"),/401/);
  assert.equal(run('closed'),1);
  assert.equal(run('redirects'),0);
});

test('a late status 401 after same-account login refreshes the market within the original check',async()=>{
  const {run,el,ready,state}=publishedFixture();
  await ready();
  state.revision='next';
  run(`location.protocol='https:';
    const prior=fetch,signals=[];
    let confirmed=0,closed=0;
    account.currentSession=async()=>{confirmed++;return true};
    account.close=()=>closed++;
    fetch=async(url,opts)=>{
      if(url==='/api/update/status'){
        signals.push(opts.signal);
        if(signals.length===1)return {status:401,ok:false};
      }
      return prior(url,opts);
    }`);
  await run('marketSync.check()');
  assert.equal(run('confirmed'),1);
  assert.equal(run('closed'),0);
  assert.equal(run('signals.length===2&&signals[0]===signals[1]'),true);
  assert.equal(run('catalogRevision'),'next');
  assert.equal(el('updateState').textContent,'云端日线');
});

test('a rotated cookie retries only a bodyless market GET and never loops on a second 401',async()=>{
  const {run}=publishedFixture();
  run(`location.protocol='https:';
    let reads=0,checks=0;
    account.currentSession=async()=>{checks++;return true};
    fetch=async()=>{reads++;return {status:401,ok:false}}`);
  for(const [url,opts,expected] of [
    ['/api/bars?id=s%3AQA001',{method:'GET'},2],
    ['/api/instruments',{method:'POST'},1],['/api/quotes',{body:''},1],
    ['/api/security',{},1],['/api/security',{method:'POST'},1],
    ['/logout',{method:'POST'},1],['/api/update/check',{method:'POST'},1]
  ]){
    run('reads=checks=0');
    await assert.rejects(run('(url,opts)=>load(url,opts)')(url,opts),/401/);
    assert.equal(run('reads'),expected,url);
    assert.equal(run('checks'),1,url);
  }
});

test('a cancelled, timed-out, inconclusive or superseded account check never reissues market reads',async()=>{
  for(const cause of ['cancel','timeout','offline','switched','hidden']){
    const {run,settle}=publishedFixture();
    run(`location.protocol='https:';
      const controller=new AbortController();
      let reads=0,closed=0,finish,deadline;
      setTimeout=(fn,ms)=>{if(ms===20000)deadline=fn;return 1};
      account.close=()=>closed++;
      account.currentSession=()=>new Promise((resolve,reject)=>{
        finish=offline=>offline?reject(Error('offline')):resolve(true);
      });
      fetch=async()=>{reads++;return {status:401,ok:false}}`);
    const pending=run(cause==='cancel'?"load('/api/quotes',{signal:controller.signal})":"load('/api/quotes')");
    await settle();
    if(cause==='cancel')run('controller.abort()');
    if(cause==='timeout')run('deadline()');
    if(cause==='switched')run('window.dreamProfile={tag:"replacement"}');
    if(cause==='hidden')run('document.documentElement.hidden=true');
    run(cause==='offline'?'finish(true)':'finish(false)');
    await assert.rejects(pending);
    await settle();
    assert.equal(run('reads'),1,cause);
    assert.equal(run('closed'),0,cause);
  }
});

function securityFixture(original=false,{published=true,storage={},loadedSite}={}){
  const now=Math.floor(Date.now()/1000),calls=[],prompts=[];
  const info={now,read:200,write:204,confirm:true,closed:0,dirty:false,saved:false,syncs:0,
    data:{count:2,sessions:[true,false].map((current,i)=>({current,created:now-i*500,expires:now+3600-i*500})),audit:null}};
  const account={tag:'page-account',original,legacyOwner:!original,attach(){},get:(k,d)=>d,replaced:()=>[],list:()=>[],
    status:()=>'saved',dirty:()=>info.dirty,suspendLogout:on=>info.suspended=on,
    sync(){info.syncs++;if(info.saved)info.dirty=false;return info.saved},
    close(){info.closed++;info.dirty=false}};
  const app=fixture(2,account,published,{storage,loadedSite});
  if(published)app.state.revision='current';
  app.run(`(api,confirm,clock)=>{
    const old=fetch;
    window.confirm=confirm;
    Date.now=clock;
    fetch=(url,opts)=>url==='/api/security'||url==='/logout'?api(url,opts):old(url,opts);
  }`)(async(url,opts)=>{
    calls.push({url,...opts});
    if(info.block)await info.block;
    const post=opts.method==='POST',status=post?info.write:info.read;
    if(status==='error')throw Error('offline');
    if(post&&status===204&&opts.headers['X-Dream-Revoke']==='others'){
      info.data.count=1;info.data.sessions.length=1;
    }
    return {status,ok:status<300,json:()=>info.data};
  },text=>{prompts.push(text);return info.confirm},()=>info.now*1000);
  const text=id=>app.el(id).children.map(li=>li.children.map(span=>span.textContent).join(' ')).join('\n');
  return {...app,info,calls,prompts,text};
}

test('login management is opt-in for secondary accounts and absent on desktop',async()=>{
  const desktop=securityFixture(true,{published:false});
  await desktop.ready();
  assert.equal(desktop.el('securityOpen').hidden,true);
  assert.deepEqual(desktop.calls,[]);
  const {el,ready,info,calls,text,run}=securityFixture();
  info.data.audit={events:[{kind:'publish_denied',at:info.now,count:1,alert:true}]};
  await ready();
  assert.equal(el('securityOpen').hidden,false);
  assert.deepEqual(calls,[]);
  await el('securityOpen').onclick();
  assert.equal(calls[0].url,'/api/security');
  assert.equal(calls[0].method,'GET');
  assert.equal(calls[0].headers['X-Dream-Profile'],'page-account');
  assert.equal(calls[0].cache,'no-store');
  assert.equal(calls[0].redirect,'error');
  assert.equal(calls[0].credentials,'same-origin');
  assert.equal(el('securityAudit').hidden,true);
  assert.equal(text('securityEvents'),'');
  assert.equal(el('updates').dataset.security,undefined);
  assert.match(text('sessionRows'),/当前会话 登录 .* 到期 .*\n其他会话 登录 .* 到期 /);
  run("window.dreamLocalDateTime=t=>'zone'+t;window.dispatchEvent({type:'dreamzonechange'})");
  assert.match(text('sessionRows'),new RegExp('登录 zone'+info.now*1000));
  el('securityClose').click();
  assert.equal(text('sessionRows'),'');
});

test('owner reminders use market renders, retain only read timestamps and coexist with site updates',async()=>{
  const saved=new Map(),storage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v)};
  const {el,ready,run,state,settle,info,calls,text}=securityFixture(true,{storage,loadedSite:'a'.repeat(64)});
  state.site='b'.repeat(64);
  const events=[{kind:'login_ok',at:info.now,count:1,alert:false,source:'do-not-show'},
    {kind:'login_failed',at:info.now-86401,count:5,alert:true},
    {kind:'not-an-event',at:info.now,count:1,alert:true}];
  info.data.audit={events,reviewedAt:info.now};
  await ready();
  const header=el('updates');
  assert.equal(calls.length,1);
  assert.equal(header.dataset.security,undefined);
  state.revision='prices-only';
  await run('marketSync.check()');
  assert.equal(calls.length,1);
  assert.equal(run('catalogRevision'),'prices-only');
  const advance=async()=>{info.now+=900;await run('marketSync.check()');await settle()};
  events.unshift({kind:'publish_changed',at:info.now,count:1,alert:false,source:'a123456bcdef'});
  await advance();
  assert.equal(header.dataset.security,'change');
  assert.equal(header['aria-describedby'],'siteUpdate securityNotice');
  events.unshift({kind:'login_failed',at:info.now,count:5,alert:true});
  await advance();
  assert.equal(header.dataset.security,'alert');
  assert.equal(saved.size,0);
  await el('securityOpen').onclick();
  assert.match(text('securityEvents'),/提醒 · 登录失败 × 5/);
  assert.match(text('securityEvents'),/发布版本变更 · a123456bcdef/);
  assert.doesNotMatch(text('securityEvents'),/do-not-show|not-an-event/);
  assert.match(el('securityReviewed').textContent,/上次每日复核/);
  assert.equal(header['aria-describedby'],'siteUpdate');
  assert.deepEqual([...saved.values()],[String(events[0].at),String(events[1].at)]);
  assert.match(el('securityReviewed').textContent,/短时重复事件合并计数，拒绝请求抽样记录/);
  el('securityClose').click();
  assert.equal(text('securityEvents'),'');
  await advance();
  assert.equal(header.dataset.security,undefined);
  const reopened=securityFixture(true,{storage});
  reopened.info.data.audit=info.data.audit;
  reopened.info.now=info.now;
  await reopened.ready();
  assert.equal(reopened.el('updates').dataset.security,undefined);
  info.data.audit=null;
  await el('securityOpen').onclick();
  assert.match(el('securityReviewed').textContent,/暂不可用/);
  assert.equal(text('securityEvents'),'');
});

test('a full security list renders and acknowledges the retained alert and release at positions 19 and 20',async()=>{
  const saved=new Map(),storage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v)};
  const {el,ready,info,text}=securityFixture(true,{storage});
  const events=Array.from({length:18},(_,i)=>({kind:'login_ok',at:info.now-i*601,count:1,alert:false}));
  const alertAt=info.now-19*601,changeAt=info.now-20*601;
  events.push({kind:'publish_failed',at:alertAt,count:1,alert:true},
    {kind:'publish_changed',at:changeAt,count:1,alert:false,source:'fedcba987654'});
  info.data.audit={events,reviewedAt:info.now};
  await ready();
  assert.equal(el('updates').dataset.security,'alert');
  assert.equal(saved.size,0);
  await el('securityOpen').onclick();
  const rows=el('securityEvents').children;
  assert.equal(rows.length,20);
  assert.equal(rows[18].className,'securityAlert');
  assert.match(text('securityEvents').split('\n')[19],/fedcba987654/);
  assert.deepEqual([...saved.values()],[String(alertAt),String(changeAt)]);
  assert.equal(el('updates').dataset.security,undefined);
});

test('revoke others requires confirmation, excludes this session and keeps its pending edits',async()=>{
  const {el,ready,info,calls,prompts}=securityFixture();
  info.confirm=false;
  await ready();await el('securityOpen').onclick();
  info.dirty=true;
  el('revokeOthers').click();el('revokeAll').click();
  assert.equal(calls.length,1);
  assert.equal(prompts.length,2);
  info.confirm=true;
  const pending=el('revokeOthers').onclick();
  el('revokeOthers').click();el('revokeAll').click();
  await pending;
  assert.deepEqual(calls.map(c=>c.method),['GET','POST','GET']);
  const post=calls[1];
  assert.equal(post.url,'/api/security');
  assert.equal(post.headers['X-Atlas-Request'],'update');
  assert.equal(post.headers['X-Dream-Profile'],'page-account');
  assert.equal(post.headers['X-Dream-Revoke'],'others');
  assert.equal(post.body,undefined);
  assert.equal(info.closed,0);
  assert.equal(info.syncs,0);
  assert.equal(info.dirty,true);
  assert.match(el('securityStatus').textContent,/已退出其他会话.*未到期会话 1 个/);
  assert.equal(el('revokeOthers').disabled,true);
});

test('a same-second release read never hides a later alert, even during a log outage',async()=>{
  const saved=new Map(),storage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v)};
  const {el,ready,info,run,settle}=securityFixture(true,{storage});
  const at=info.now,release={kind:'publish_changed',count:1,alert:false,at};
  const alert={kind:'login_limited',count:1,alert:true,at};
  info.data.audit={events:[release],reviewedAt:at};
  await ready();await el('securityOpen').onclick();el('securityClose').click();
  const [[key,newValue]]=saved;
  info.data.audit.events.unshift(alert);
  info.now+=900;
  await run('marketSync.check()');await settle();
  const badge=()=>el('updates').dataset.security;
  assert.equal(badge(),'alert');
  run('ev=>window.dispatchEvent(ev)')({type:'storage',key,newValue});
  assert.equal(badge(),'alert');
  for(const audit of [null,{events:[{...alert,kind:'unknown'}]}]){
    info.data.audit=audit;
    await el('securityOpen').onclick();
    run("window.dispatchEvent({type:'focus'})");
    assert.match(el('securityReviewed').textContent,/暂不可用/);
    assert.equal(badge(),'alert');
    assert.equal(saved.size,1);
    el('securityClose').click();
  }
  info.data.audit={events:[alert,release],reviewedAt:at};
  await el('securityOpen').onclick();
  assert.equal(saved.size,2);
  assert.equal(badge(),undefined);
  info.data.audit={events:[],reviewedAt:at};
  el('securityClose').click();await el('securityOpen').onclick();
  assert.match(el('securityReviewed').textContent,/暂无记录/);
});

test('an inactive security dialog does not consume an alert, and only this account can clear its reminder',async()=>{
  const saved=new Map(),storage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v)};
  const page=securityFixture(true,{storage}),other=securityFixture(true,{storage});
  const event={kind:'login_limited',at:page.info.now,count:1,alert:true};
  for(const tab of [page,other]){
    tab.info.data.audit={events:[event]};
    await tab.ready();
    assert.equal(tab.el('updates').dataset.security,'alert');
  }
  const emit=other.run('ev=>window.dispatchEvent(ev)');
  page.run('document.hidden=true');
  await page.el('securityOpen').onclick();
  assert.equal(saved.size,0);
  assert.match(page.el('securityReviewed').textContent,/暂无每日复核时间/);
  page.run("document.hidden=false;window.dispatchEvent({type:'focus'})");
  assert.equal(saved.size,1);
  const [[key,newValue]]=saved;
  emit({type:'storage',key:key+'-another',newValue});
  assert.equal(other.el('updates').dataset.security,'alert');
  emit({type:'storage',key,newValue});
  assert.equal(other.el('updates').dataset.security,undefined);
  assert.equal(other.calls.length,1);
});

test('a timed-out login check releases pending state and never draws a late session list',async()=>{
  const {el,ready,info,calls,run,settle,text}=securityFixture();
  await ready();
  run('let deadline; setTimeout=(fn,ms)=>{if(ms===10000)deadline=fn;return 1}');
  let finish;
  info.block=new Promise(resolve=>{finish=resolve});
  const pending=el('securityOpen').onclick();
  run('deadline()');
  await pending;
  assert.equal(calls[0].signal.aborted,true);
  assert.match(el('securityStatus').textContent,/暂时无法读取/);
  finish();await settle();
  assert.equal(text('sessionRows'),'');
  el('securityClose').click();
  await el('securityOpen').onclick();
  assert.equal(calls.length,2);
  assert.match(text('sessionRows'),/当前会话/);
});

test('revoke all preserves the original action through unsynced choices and requires a 204',async()=>{
  for(const choice of ['stay','retry','discard','error','old','switched']){
    const {el,ready,info,calls,run}=securityFixture();
    await ready();await el('securityOpen').onclick();
    info.dirty=true;
    await el('revokeAll').onclick();
    assert.equal(el('securityDlg').open,false);
    assert.equal(el('unsyncedLogout').open,true);
    assert.equal(calls.length,1);
    if(choice==='error')info.write='error';
    if(choice==='old')info.write=200;
    if(choice==='retry')info.saved=true;
    if(choice==='switched')run('window.dreamProfile={tag:"new-account"}');
    await el(choice==='stay'?'logoutStay':choice==='retry'?'logoutRetry':'logoutDiscard').onclick();
    if(choice==='stay'||choice==='switched'){
      assert.equal(calls.length,1);
      assert.equal(info.dirty,true);
      continue;
    }
    assert.equal(calls.length,2);
    assert.equal(calls[1].url,'/api/security');
    assert.equal(calls[1].headers['X-Dream-Revoke'],'all');
    assert.equal(calls[1].headers['X-Dream-Profile'],'page-account');
    const failed=['error','old'].includes(choice);
    assert.equal(info.closed,failed?0:1);
    assert.equal(info.dirty,failed);
    if(failed){
      assert.equal(info.suspended,false);
      assert.equal(el('body').inert,false);
      assert.match(el('toast').textContent,/未能确认/);
    }
  }
});

test('security errors, legacy and late replies cannot block updates or expose another account',async()=>{
  for(const result of [401,412,404,503,'error','bad','late']){
    const {el,ready,info,run,calls,state,settle,text}=securityFixture(true);
    let finish;
    info.block=new Promise(resolve=>{finish=resolve});
    if(result==='bad')info.data.sessions[0].current=false;
    else if(result!=='late')info.read=result;
    await ready();
    const pending=el('securityOpen').onclick();
    state.revision='new-data';
    await run('marketSync.check()');
    assert.equal(run('catalogRevision'),'new-data');
    assert.equal(calls.length,1);
    if(result==='late')run('window.dreamProfile={tag:"different"}');
    finish();await pending;await settle();
    assert.equal(info.closed,[401,412].includes(result)?1:0);
    assert.equal(text('sessionRows'),'');
    assert.equal(el('securityActions').hidden,true);
    if(result===404)assert.match(el('securityStatus').textContent,/暂不支持/);
    if(['error',503,'bad'].includes(result))assert.match(el('securityStatus').textContent,/暂时无法读取/);
    assert.equal(el('cloudLogout').hidden,false);
    assert.equal(el('checkNow').disabled,false);
  }
});

test('only a matching logout notice or confirmed session loss closes a tab with unsaved work',async()=>{
  for(const read of [200,401,412,404,503,'error']){
    const {info,calls,run,ready}=securityFixture();
    await ready();
    info.dirty=true;info.read=read;
    await run("receiveLogout({data:{type:'signed-out',tag:'other-account'}})");
    assert.equal(info.closed,0);
    assert.equal(calls.length,0);
    await run("Promise.all([receiveLogout({data:'signed-out'}),receiveLogout({data:'signed-out'})])");
    assert.equal(calls.length,1);
    assert.equal(calls[0].method,'GET');
    assert.equal(calls[0].headers['X-Dream-Profile'],'page-account');
    assert.equal(info.syncs,0);
    assert.equal(info.dirty,![401,412].includes(read));
    if(info.dirty)await run("receiveLogout({data:{type:'signed-out',tag:'page-account'}})");
    assert.equal(info.closed,1);
    assert.equal(calls.length,1);
  }
});

test('a late 401 during account management cannot discard the new session or replay a revoke',async()=>{
  for(const action of ['read','old-message','others','all']){
    const {el,ready,run,info,calls}=securityFixture();
    await ready();
    run('let checks=0;account.currentSession=async()=>{checks++;return true}');
    if(action!=='all')info.dirty=true;
    if(action==='read'||action==='old-message'){
      info.read=401;
      if(action==='read')await el('securityOpen').onclick();
      else await run("receiveLogout({data:'signed-out'})");
      assert.equal(calls.length,1);
    }else{
      await el('securityOpen').onclick();
      info.write=401;
      await el(action==='all'?'revokeAll':'revokeOthers').onclick();
      assert.equal(calls.filter(r=>r.method==='POST').length,1);
      assert.equal(el('body').inert||false,false);
    }
    assert.equal(run('checks'),1);
    assert.equal(info.closed,0);
    assert.equal(info.dirty,action!=='all');
  }
});

test('revoking all notifies only this account and a late reply cannot sign out its replacement',async()=>{
  for(const replacement of ['none','hidden','switched','channel-closed']){
    const {info,el,run,ready}=securityFixture();
    await ready();await el('securityOpen').onclick();
    let finish;
    info.block=new Promise(resolve=>{finish=resolve});
    run("const messages=[];sessionChannel={postMessage:value=>messages.push(value)}");
    const pending=el('revokeAll').onclick();
    if(replacement==='hidden')run('document.documentElement.hidden=true');
    if(replacement==='switched')run("window.dreamProfile={tag:'replacement'}");
    if(replacement==='channel-closed')run('sessionChannel.postMessage=()=>{throw Error()}');
    finish();await pending;
    assert.equal(info.closed,['none','channel-closed'].includes(replacement)?1:0);
    assert.deepEqual(JSON.parse(run('JSON.stringify(messages)')),
      replacement==='none'?[{type:'signed-out',tag:'page-account'}]:[]);
  }
});

test('logout keeps unsaved edits after refusal or exception until retry or explicit discard',async()=>{
  for(const choice of ['retry','discard','expired','success']){
    const {run,el,ready}=publishedFixture();
    await ready();
    run(`const priorFetch=fetch;
      let dirty=true,locked=false,closed=0,syncs=0,logouts=0,reason='本次修改超过上限';
      Object.assign(window.dreamProfile,{
        dirty:()=>dirty,problem:()=>reason,tag:'same',close(){closed++;dirty=false},
        async resolve(){throw Error('wrong operation')},
        async sync(){
          syncs++;
          if(locked){this.close();document.documentElement.hidden=true;return false}
          if(reason==='throw')throw Error('network');
          if(reason)return false;
          dirty=false;return true;
        }
      });
      fetch=async(url,options)=>{
        if(url!=='/logout')return priorFetch(url,options);
        if(options.headers['X-Dream-Profile']!=='same')throw Error('wrong profile');
        logouts++;return {ok:true,status:204};
      }`);
    if(choice==='expired')run('locked=true');
    if(choice==='success')run("reason=''");
    const button=el('cloudLogout'),dialog=el('unsyncedLogout');
    await button.onclick();
    if(choice==='expired'||choice==='success'){
      assert.equal(run('closed'),1);
      assert.equal(run('logouts'),choice==='success'?1:0);
      assert.ok(!dialog.open);
      continue;
    }
    assert.equal(run('dirty&&logouts===0&&closed===0'),true);
    assert.equal(dialog.open,true);
    assert.match(el('logoutReason').textContent,/超过上限/);
    el('logoutStay').click();
    assert.equal(dialog.open,false);
    run("reason='throw'");await button.onclick();
    assert.equal(dialog.open,true);
    assert.equal(run('dirty&&logouts===0&&closed===0'),true);
    if(choice==='retry')run("reason=''");
    await el(choice==='retry'?'logoutRetry':'logoutDiscard').onclick();
    assert.equal(run('syncs'),choice==='retry'?3:2);
    assert.equal(run('logouts'),1);
    assert.equal(run('closed'),1);
    assert.equal(run('dirty'),false);
    assert.equal(dialog.open,false);
  }
});

test('logout pauses automatic retries until the user stays or retries, even if the network returns',async()=>{
  const profile=vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+'\ncreateAccountProfile',
    {CYCLES:{day:{span:12,min:1}}});
  for(const choice of ['stay','escape','discard','timeout']){
    let online=false,closed=false;
    const timers=new Map(),writes=[];
    const account=profile({fields:{},tag:'test',revision:0},{
      visible:()=>true,signal(){},status(){},id:()=>'id',leave(){closed=true},
      cancel:key=>timers.delete(key),later(fn,ms){timers.set(fn,ms);return fn},
      async request(tag,revision,body){
        if(!online)throw Error('offline');
        if(!body)return {status:204};
        const {fields}=JSON.parse(body);writes.push(fields);
        return {status:200,json:()=>({tag,revision:revision+1,fields})};
      }
    });
    const {ready,run,state,el,settle}=fixture(2,account,true);
    state.revision='current';await ready();
    run(`let finishLogout,timeoutLogout,logoutSignal;
      setTimeout=(fn,ms)=>{if(ms===10000)timeoutLogout=fn;return 1};
      const beforeLogout=fetch;
      fetch=(url,opts)=>url!=='/logout'?beforeLogout(url,opts):new Promise(resolve=>{
        logoutSignal=opts.signal;finishLogout=()=>resolve({ok:true,status:204})
      })`);
    account.put('priceMode','source');
    await el('cloudLogout').onclick();
    assert.equal(el('unsyncedLogout').open,true);
    online=true;
    assert.equal(timers.size,0);
    await account.wake();await account.check();account.event('test',4);await settle();
    assert.deepEqual(writes,[]);
    if(choice==='stay')el('logoutStay').click();
    else if(choice==='escape')el('unsyncedLogout').close();
    else{
      const pending=el('logoutDiscard').onclick();
      assert.equal(el('body').inert,true);
      await account.wake();await account.check();await settle();
      assert.deepEqual(writes,[]);
      if(choice==='discard'){
        run('finishLogout()');await pending;
        assert.equal(closed,true);
        assert.equal(account.dirty(),false);
        assert.deepEqual(writes,[]);
        continue;
      }
      run('timeoutLogout()');await pending;
      assert.equal(run('logoutSignal.aborted'),true);
      assert.equal(el('body').inert,false);
      run('finishLogout()');await settle();
    }
    assert.equal(closed,false);
    assert.equal(account.dirty(),true);
    assert.equal(await account.sync(),true);
    assert.deepEqual(writes,[{priceMode:'source'}]);
  }
});

test('an old profile poll cannot submit a late chart visit while signing out',async()=>{
  const profile=vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+'\ncreateAccountProfile',
    {CYCLES:{day:{span:12,min:1}}});
  let finishPoll;
  const writes=[];
  const account=profile({fields:{},tag:'test',revision:0},{
    visible:()=>true,signal(){},status(){},id:()=>'id',leave(){},cancel(){},later(){},
    async request(tag,revision,body){
      if(!body)return new Promise(resolve=>{finishPoll=()=>resolve({status:204})});
      const {fields}=JSON.parse(body);writes.push(fields);
      return {status:200,json:()=>({tag,revision:revision+1,fields})};
    }
  });
  const {ready,run,state,el}=fixture(2,account,true);
  state.revision='current';await ready();
  run(`let finishLogout;const beforeLogout=fetch;
    fetch=(url,opts)=>url!=='/logout'?beforeLogout(url,opts):new Promise(resolve=>{
      finishLogout=()=>resolve({ok:true,status:204})
    })`);
  const poll=account.check(),logout=el('cloudLogout').onclick();
  account.visit('s:QA001');finishPoll();await poll;
  assert.deepEqual(writes,[]);
  run('finishLogout()');await logout;
  assert.equal(account.dirty(),false);
});

test('a migrated price mode applies to both the directory and chart on the first boot',async()=>{
  const profile=vm.runInNewContext(readFileSync(join(__dirname,'web','profile.js'),'utf8')+'\ncreateAccountProfile',
    {CYCLES:{day:{span:12,min:1}}});
  for(const migrate of [true,false]){
    const account=profile({fields:{},tag:'test',revision:0,legacy:migrate},{
      visible:()=>true,signal(){},status(){},id:()=>'id',cancel(){},later:()=>0,leave(){},
      legacy:k=>k==='priceMode'?'source':null});
    const {ready,run,state,el,errors}=fixture(2,account,true);
    Object.assign(state,{revision:'same',adjusted:5,events:[[1,.5,2,'split','2026-11-27',.5]]});
    await ready();
    for(const mode of [migrate?'source':'forward','backward','source']){
      if(run('priceMode')!==mode)await run("priceMode='"+mode+"';select(selected,false,true)");
      for(const reload of [false,true]){
        if(reload)await run('refreshCatalog()');
        assert.equal(run('appliedMode'),mode);
        assert.equal(run('byId.get(selected).pct'),mode==='source'?20:140);
        assert.equal(run('chart.rows[0][4]'),mode==='forward'?5:10);
        assert.match(el('.listHead [data-key="pct"]').title,mode==='source'?/源行情/:/复权/);
        assert.equal(el('notice').hidden,true);
        assert.deepEqual(errors,[]);
      }
    }
  }
});

test('the daily volume warning is bound to the issue, base day and verified batch',async()=>{
  const {ready,el,run}=fixture(2);
  await ready();
  run(`const review={source:'Nasdaq',volumeDay:'2026-11-27',
    volumeReview:{[selected]:[chart.item.securityId,'2026-11-27 核验 "待补" <保留源行情>']}};
    const displayVolume=patch=>{capBatch={...capBatch,version:catalogVersion,identityRevision,...review,...patch};
      drawQuote(chart.item)}`);
  run('displayVolume()');
  const quote=()=>el('quote').innerHTML;
  assert.match(quote(),/0\.01万股 · 2026-11-27 核验 &quot;待补&quot; &lt;保留源行情&gt;/);
  run("displayVolume({volumeDay:'2026-11-25',volumeReview:{[selected]:[chart.item.securityId,'2026-11-25 保留源行情']}})");
  assert.match(quote(),/历史成交量.*2026-11-25 保留源行情/);
  for(const patch of ["version:-1","identityRevision:'old'","volumeDay:'2026-11-30'","volumeDay:''",
    "source:'other'","volumeReview:{[selected]:['old','待补']}","volumeReview:{[selected]:['','待补']}"]){
    run('displayVolume({'+patch+'})');
    assert.doesNotMatch(quote(),/待补/);
  }
  run("chart.changeCycle('week');displayVolume()");
  assert.doesNotMatch(quote(),/待补/);
});

test('remote price preferences also update the list when no chart can be installed',async()=>{
  const {ready,run,state,el}=publishedFixture();
  Object.assign(state,{adjusted:5,events:[[1,.5,2,'split','2026-11-27',.5]]});
  await ready();
  state.issues={QA000:'NEW'};state.version++;
  await run('refreshCatalog()');
  assert.equal(run('isolatedSelection'),'s:QA000');
  assert.equal(run("byId.get('s:QA001').pct"),140);
  run("account.get=k=>k==='priceMode'?'source':null;applyAccount(['priceMode'])");
  assert.equal(run('appliedMode'),'source');
  assert.equal(run("byId.get('s:QA001').pct"),20);
  assert.match(el('.listHead [data-key="pct"]').title,/源行情/);
  assert.equal(run('selected'),'');
  assert.equal(run('chart.rows.length'),0);
});

test('hung child reads respect the refresh deadline, allow retry and cannot install a late response',async()=>{
  for(const endpoint of ['bars','actions']){
    const {ready,run,state,el,settle}=publishedFixture();
    await ready();state.version++;
    run(`const baseFetch=fetch, deadlines=[];
      setTimeout=(fn,ms)=>{deadlines.push({fn,ms});return deadlines.length};
      let stalled,attempts=0;
      fetch=(url,opts)=>{
        if(!url.startsWith('/api/${endpoint}?')||++attempts>1)return baseFetch(url,opts);
        return new Promise(resolve=>{stalled={signal:opts?.signal,finish:()=>resolve(baseFetch(url,opts))}});
      }`);
    const first=run('marketSync.check({manual:true})');
    await settle();run('deadlines.find(t=>t.ms===20000).fn()');await settle();
    assert.equal(run('stalled.signal?.aborted'),true,endpoint);
    assert.equal(el('notice').hidden,false);
    assert.doesNotMatch(el('toast').textContent||'',/已加载新|已是最新/);
    const retry=run('marketSync.check({manual:true})');
    assert.notEqual(first,retry);
    await retry;
    assert.equal(run('attempts'),2);
    assert.equal(el('notice').hidden,true);
    await run("select('s:QA001',false)");
    run('stalled.finish()');await first;await settle();
    assert.equal(run('chart.item.id'),'s:QA001');
  }
});

test('a chart failure leaves the same catalog eligible for another manual refresh',async()=>{
  for(const failure of ['failBars','failActions']){
    const {ready,run,state,el,log}=publishedFixture();
    await ready();state.version++;state[failure]=true;
    await run('marketSync.check({manual:true})');
    assert.equal(el('notice').hidden,false);
    assert.match(el('toast').textContent,/图表.*重试/);
    assert.equal(run('chart.item===byId.get(selected)'),false);
    state[failure]=false;
    await run('marketSync.check({manual:true})');
    assert.equal(run('chart.item===byId.get(selected)'),true);
    assert.equal(el('notice').hidden,true);
    const path=failure==='failBars'?'/api/bars?':'/api/actions?';
    assert.equal(log.filter(url=>url.startsWith(path)).length,3);
  }
});

test('switching symbols cancels a never-ending body without waiting for the catalog deadline',async()=>{
  const {ready,run,state,settle,el}=publishedFixture();
  await ready();state.version++;
  run(`const before=fetch;let stuck;
    fetch=async(url,opts)=>{
      const response=await before(url,opts);
      if(!url.startsWith('/api/bars?')||stuck)return response;
      return {...response,json:()=>new Promise(resolve=>{stuck={signal:opts.signal,finish:()=>resolve(response.json())}})};
    }`);
  const pending=run('marketSync.check({manual:true})');await settle();
  await run("select('s:QA001',false)");await settle();
  assert.equal(run('stuck.signal.aborted'),true);
  assert.notEqual(run('marketSync.check()'),pending);
  run('stuck.finish()');await pending;await settle();
  assert.equal(run('chart.item.id'),'s:QA001');
  assert.equal(el('notice').hidden,true);
});

function previewFixture(options){
  const app=publishedFixture(options);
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
  assert.equal(stamp.textContent,'11/30 预览');
  assert.doesNotMatch(stamp.title,/待复权/);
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
    if(mode!=='preview')assert.match(el('quote').innerHTML,/\+20\.00%/);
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

test('除权记录区分收盘预览和正式行情，撤回比较依据后不再显示旧涨跌',async()=>{
  const {ready,el,run,state,errors}=previewFixture(),p=state.preview,id='s:QA000';
  p.sourceMoves={[id]:['IDQA000',p.baseDay,12,p.day,14]};
  await ready();
  el('eventsOpen').click();
  const body=()=>el('actionBody').innerHTML;
  assert.match(body(),/收盘预览.*2026-11-30.*收盘 14\.00.*源价涨跌.*2026-11-27 收盘 12\.00.*\+16\.67%/);
  assert.doesNotMatch(body(),/源行情前收|复权比较基准|暂不比较涨跌|待复权/);
  assert.equal(run('chart.item.pair[2]'),null);
  assert.equal(run('chart.item.pair[3]'),null);
  delete p.sourceMoves;state.revision='no-move';
  await run('marketSync.check()');
  assert.match(body(),/收盘预览.*2026-11-30.*收盘 14\.00.*暂不比较涨跌/);
  assert.doesNotMatch(body(),/源价涨跌|16\.67%|源行情前收|复权比较基准|待复权/);
  state.preview=null;state.revision='no-preview';
  await run('marketSync.check()');
  assert.match(body(),/最近成交 2026-11-27.*源行情前收 10\.00.*复权比较基准 10\.0000/);
  assert.doesNotMatch(body(),/收盘预览|暂不比较涨跌|待复权/);
  assert.deepEqual(errors,[]);
});

test('only an outstanding event can mark one stock, even with the same preview on every row',async()=>{
  const {ready,el,run,state,errors}=previewFixture(),p=state.preview;
  const a='s:QA000',b='s:QA001';
  p.stocks=2;p.rows[b][0]='IDQA001';
  p.pendingAdjustments={[a]:['IDQA000',[[p.day,'cash']]],[b]:['former',[[p.day,'split']]]};
  p.moves={[a]:['IDQA000',12,12,14,2,16.667,1]};
  p.sourceMoves={[b]:['IDQA001',p.baseDay,12,p.day,14]};
  await ready();
  const draw=()=>run("watch=['s:QA000','s:QA001'];drawList();query.value='QA000';renderResults()");
  draw();
  const marked=()=>el('instruments').innerHTML.match(/data-stamp="待复权"/g)?.length||0;
  assert.equal(marked(),1);
  assert.match(el('instruments').innerHTML,/现金分配待复权.*data-feed="Nasdaq".*data-feed="源价"/);
  assert.match(el('results').innerHTML,/现金分配待复权/);
  assert.equal(el('barStamp').textContent,'11/30 待复权');
  assert.match(el('quote').innerHTML,/Nasdaq<\/small>\+16\.67%/);
  el('eventsOpen').click();
  assert.match(el('actionBody').innerHTML,/2026-11-30 现金分配待复权/);
  assert.match(el('actionBody').innerHTML,/收盘预览.*2026-11-30.*Nasdaq 涨跌.*上日比较价 12\.00/);
  assert.doesNotMatch(el('actionBody').innerHTML,/没有可展示的记录|源行情前收|复权比较基准/);
  assert.doesNotMatch(el('updateState').textContent,/待复权/);
  assert.match(el('syncNote').textContent,/1 只股票已核对 Nasdaq 涨跌。1 只按相邻两日源价计算涨跌/);
  assert.equal(run('window.closingCoverage.sourceMoves'),1);
  await run("select('s:QA001',false)");
  assert.equal(el('barStamp').textContent,'11/30 预览');
  assert.match(el('quote').innerHTML,/源价<\/small>\+16\.67%/);
  assert.doesNotMatch(el('quote').title,/待复权|Nasdaq/);
  assert.match(el('quote').title,/未复权收盘价/);
  assert.equal(run('chart.previousClose(2)'),12);
  await run("select('s:QA000',false)");
  delete p.pendingAdjustments;
  state.revision='updated';
  await run('marketSync.check()');draw();
  assert.equal(marked(),0);
  assert.equal(el('barStamp').textContent,'11/30 预览');
  for(const id of ['results','quote','instruments','actionBody'])
    assert.doesNotMatch(el(id).innerHTML+el(id).title,/待复权/);
  assert.equal(run('byId.get("s:QA000").pct'),16.667);
  assert.deepEqual(errors,[]);
});

test('a confirmed split without a comparable previous close leaves only the return blank',async()=>{
  const {ready,el,run,state,errors}=previewFixture(),p=state.preview,key='s:QA000';
  p.pendingAdjustments={[key]:['IDQA000',[[p.day,'split']]]};
  p.moves={[key]:['IDQA000',12,12,14,2,16.667,1]};
  p.sourceMoves={[key]:['IDQA000',p.baseDay,12,p.day,14]};
  await ready();
  assert.equal(run('chart.rows.at(-1)[4]'),14);
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.item.pct'),null);
  assert.equal(run('window.closingCoverage.moves + window.closingCoverage.sourceMoves'),0);
  assert.match(el('barStamp').title,/拆合股待复权/);
  state.preview=null;state.revision='official';state.status=true;state.stale=false;state.overdue=null;
  state.events=[[1,1,1,'split','2026-11-27',2]];
  await run('marketSync.check()');
  run("watch=['s:QA000'];drawList()");
  el('eventsOpen').click();
  assert.match(el('actionBody').innerHTML,/源价已调整/);
  for(const id of ['quote','actionBody','instruments','eventsOpen','barStamp']){
    const e=el(id);
    assert.doesNotMatch([e.innerHTML,e.textContent,e.title,e['aria-label']].join(' '),/待复权/);
  }
  assert.deepEqual(errors,[]);
});

test('verified daily previews use Nasdaq percentage points in the card, list, ordering and crosshair only',async()=>{
  const {ready,el,run,state,errors,log}=previewFixture(),packet=state.preview;
  packet.stocks=2;
  packet.rows['s:QA000'][7]=11.88061;
  packet.rows['s:QA001'][0]='IDQA001';
  packet.coverage={example:42};
  packet.moves={
    // At two display digits the unrounded return would read -0.99%, not -1.00%.
    's:QA000':['IDQA000',12,12,11.88061,-.11939,-.995,1],
    's:QA001':['IDQA001',12,12,14,2,16.667,1],
    's:OTHER':['IDQA000',12,12,14,2,16.667,1]
  };
  await ready();
  assert.deepEqual(JSON.parse(run('JSON.stringify(window.closingCoverage)')),
    {day:packet.day,stats:packet.coverage,moves:2,sourceMoves:0,revision:'current'});
  const hover=i=>run('chart.describe({active:'+i+',enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String})');
  assert.equal(run('chart.previousClose(2)'),12);
  assert.equal(run('chart.item.pct'),-.995);
  assert.equal(run('chart.item.pair[2]'),null);
  assert.equal(run('chart.item.pair[3]'),null);
  assert.match(el('quote').innerHTML,/Nasdaq<\/small>-1\.00%/);
  assert.match(el('quote').innerHTML,/上日比较价<\/small><b[^>]*>12\.00/);
  assert.match(el('quote').title,/Nasdaq 涨跌.*-0\.995%/);
  assert.doesNotMatch(el('quote').title,/待复权/);
  assert.doesNotMatch(el('barStamp').title,/暂不比较/);
  assert.match(el('.listHead [data-key="pct"]').title,/Nasdaq 涨跌/);
  hover(2);
  assert.match(el('hover').innerHTML,/上日比较价.*12\.00.*涨跌额.*-0\.11939.*-1\.00%.*Nasdaq 涨跌/);
  assert.doesNotMatch(el('hover').innerHTML,/待复权/);
  hover(1);
  assert.doesNotMatch(el('hover').innerHTML,/Nasdaq|比较价/);
  assert.match(el('hover').innerHTML,/\+20\.00%/);
  run("query.value='QA000';renderResults();watch=['s:QA000','s:QA001'];drawList()");
  for(const id of ['results','instruments']){
    assert.match(el(id).innerHTML,/Nasdaq 涨跌.*-1\.00%/);
    assert.doesNotMatch(el(id).innerHTML,/待复权/);
  }
  const sort=()=>el('.listHead').onclick({target:{dataset:{key:'pct'}}});
  sort();assert.equal(run('visibleIds[0]'),'s:QA001');
  sort();assert.equal(run('visibleIds[0]'),'s:QA000');
  for(const mode of ['source','backward','forward','preview']){
    el('basis').value=mode;el('basis').onchange();
    assert.equal(run('byId.get(selected).pct'),-.995);
    assert.equal(run('chart.item.pct'),mode==='preview'?-.995:20);
    assert.equal(run('chart.rows.length'),mode==='preview'?3:2);
  }
  for(const cycle of ['week','month','quarter','year','day']){
    await el('cycles').onclick({target:{closest:()=>({dataset:{cycle}})}});
    assert.equal(run('!!chart.dailyMove(chart.rows.length-1)'),cycle==='day');
    assert.equal(run('chart.rows.at(-1)[4]'),cycle==='day'?11.88061:12);
  }
  // A new revision with a corrupt move keeps that stock's prices and volume.
  run(`let shownCoverage;
    const showStatus=updatePanel.render;
    updatePanel.render=u=>{
      showStatus(u);
      if(u.preview&&u.cloud.revision===window.closingCoverage?.revision)shownCoverage=window.closingCoverage.moves;
    }`);
  packet.moves['s:QA000'][0]='reused';
  state.revision='next';
  const at=log.length;
  await run('marketSync.check()');
  for(const path of ['/api/update/status','/api/close-preview'])assert.equal(log.slice(at).filter(u=>u===path).length,1);
  assert.equal(run('window.closingCoverage.moves'),1);
  assert.equal(run('shownCoverage'),1);
  assert.equal(run('window.closingCoverage.revision'),'next');
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.rows.at(-1)[5]'),195);
  assert.equal(run('chart.item.pct'),null);
  assert.equal(run('byId.get("s:QA001").pct'),16.667);
  assert.match(el('barStamp').title,/暂不比较/);
  hover(2);
  assert.doesNotMatch(el('hover').innerHTML,/Nasdaq|比较价|-1\.00%/);
  run("watch=['s:QA000','s:QA001'];drawList()");
  assert.equal(run('visibleIds[0]'),'s:QA001');
  await run("select('s:QA001',false)");
  assert.match(el('quote').innerHTML,/Nasdaq<\/small>\+16\.67%/);
  state.preview=null;
  await run('marketSync.check()');
  assert.equal(run('window.closingCoverage'),null);
  assert.equal(run('chart.item.pct'),20);
  assert.doesNotMatch(el('quote').innerHTML,/Nasdaq 涨跌|比较价/);
  assert.deepEqual(errors,[]);
});

test('verified precise returns never replace rounded candles or color a flat candle in the opposite direction',async()=>{
  for(const sign of [1,-1]){
    const {ready,el,run,state,errors}=previewFixture();
    const id='s:QA000',packet=state.preview;
    packet.rows[id].splice(4,4,12,12,12,12);
    const ref=sign===1?12.001:11.999,exact=sign===1?12.003:11.997;
    packet.preciseMoves={[id]:['IDQA000',12,ref,exact,sign*.002,sign*.017,1]};
    state.bars={rows:[['2026-11-25',10,10,10,10,100,'mock',false],
      ['2026-11-27',12,12,12,12,100,'tencent',false]]};
    await ready();
    assert.equal(run('window.closingCoverage.moves'),1);
    assert.equal(run('chart.item.pct'),sign*.017);
    assert.equal(run('chart.rows.at(-1)[4]'),12);
    assert.equal(run('chart.previousClose(2)'),ref);
    assert.equal(run('Math.sign(chart.barDirection(2))'),sign);
    assert.match(el('quote').innerHTML,/<strong>12\.00<\/strong>.*Nasdaq<\/small>[+-]0\.02%.*精确比较价/);
    for(const title of [el('quote').title,el('barStamp').title]){
      assert.match(title,/Nasdaq 精确涨跌.*源日线.*精度不同/);
      assert.ok(title.includes(String(ref))&&title.includes(String(exact)));
    }
    const hover=i=>run('chart.describe({active:'+i+',enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:price})');
    hover(2);
    assert.match(el('hover').innerHTML,/源收盘.*12\.00.*精确比较价.*精确收盘.*涨跌额.*Nasdaq 精确涨跌/);
    assert.ok(el('hover').innerHTML.includes(String(exact)));
    hover(1);
    assert.doesNotMatch(el('hover').innerHTML,/精确|Nasdaq/);
    assert.deepEqual(errors,[]);
  }
});

test('a stock missing from the preview keeps its dated historical card but never sorts on its prior return',async()=>{
  for(const omitted of [true,false]){
    const {ready,el,run,state,errors}=previewFixture();
    if(omitted)delete state.preview.rows['s:QA001']; // Otherwise the row names an old security.
    state.preview.moves={'s:QA000':['IDQA000',12,12,14,2,16.667,1],'s:QA001':['IDQA001',12,12,14,2,16.667,1]};
    await ready();
    run("watch=historyOrder=['s:QA001','s:QA000'];screenLists.set('pass',new Set(watch));sortBy='pct'");
    for(const tab of ['watch','history','screen']){
      for(const direction of [-1,1]){
        run("tab='"+tab+"';direction="+direction+";drawList()");
        assert.equal(run('visibleIds.join()'),'s:QA000,s:QA001');
        assert.match(el('instruments').innerHTML,/\+16\.67%.*QA001.*2026-11-27.*末次/);
        assert.doesNotMatch(el('instruments').innerHTML,/20\.00%/);
      }
    }
    run("query.value='QA001';renderResults()");
    assert.match(el('results').innerHTML,/2026-11-27.*末次.*12\.00.*末次/);
    assert.doesNotMatch(el('results').innerHTML,/20\.00%/);
    assert.equal(run("priorQuote({id:'i:TEST',category:'index',last:window.asof,close:12,pct:20})"),null);
    await run("select('s:QA001',false)");
    assert.doesNotMatch(el('quote').innerHTML,/20\.00%|\+2\.00/);
    assert.match(el('quote').innerHTML,/暂无预览/);
    assert.match(el('quote').title,/2026-11-30 暂无收盘预览/);
    assert.equal(el('barStamp').textContent,'11/27 末次');
    assert.equal(run('chart.rows.length'),2);
    run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
    assert.match(el('hover').innerHTML,/\+20\.00%/);
    state.preview=null;
    await run('marketSync.check()');
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    run("query.value='QA001';renderResults()");
    assert.match(el('results').innerHTML,/\+20\.00%/);
    assert.deepEqual(errors,[]);
  }
});

function gapPreviewFixture(held,empty=false){
  const app=previewFixture();
  app.run(`const getQuoteData=fetch,held=${held},empty=${empty},close=held?12:10;
    fetch=async url=>{
      const response=await getQuoteData(url);
      return {...response,json:async()=>{
        const body=await response.json(),first='2026-11-24',last='2026-11-25';
        const meta={first,priorCloseDays:held?['2026-11-27']:[]};
        if(url==='/api/instruments')Object.assign(body.items[0],meta,{last,close});
        if(url==='/api/quotes')body.quotes['s:QA000']=empty?[null,null,null,null,'']:[last,close,10,10,''];
        if(url.startsWith('/api/actions?')&&body.id==='s:QA000')Object.assign(body,meta);
        if(url.startsWith('/api/bars?')&&body.id==='s:QA000')
          body.rows=[[first,10,10,10,10,empty?0:100,'mock',false],[last,close,close,close,close,empty?0:120,'mock',false]];
        return body;
      }};
    }`);
  return app;
}

function sessionVerdict(p,kind){
  const id='s:QA000',list=k=>k===kind?[id]:[];
  delete p.rows[id];if(p.moves)delete p.moves[id];
  p.sessionNotes={[id]:['IDQA000',kind]};
  p.coverage={missingSymbols:list('missing'),emptySymbols:list('empty'),haltedSymbols:list('halted'),
    review:{priorCloseOnly:list('prior'),conflicts:list('prior')}};
}

test('two consecutive CTA-only sessions date today’s verdict separately from yesterday’s source volume',async()=>{
  const {ready,run,el,state,errors}=previewFixture({first:'2026-12-28',day:'2026-12-29'}),p=state.preview;
  p.baseDay='2026-12-29';p.day='2026-12-30';sessionVerdict(p,'prior');
  run(`const getFrozen=fetch;
    account.list=k=>k==='watch'?['s:QA000']:[];
    fetch=async url=>{
      const response=await getFrozen(url);
      return {...response,json:async()=>{
        const body=await response.json(),day='2026-12-29';
        if(url==='/api/instruments')body.items[0].priorCloseDays=[day];
        if(url==='/api/quotes')body.quotes['s:QA000']=[day,null,null,null,'CTA 仅有前收'];
        if(url.startsWith('/api/actions?')&&body.id==='s:QA000')body.priorCloseDays=[day];
        return body;
      }};
    }`);
  await ready();
  run("query.value='QA000';renderResults();$('dropdown').hidden=false");
  el('eventsOpen').click();
  assert.equal(el('barStamp').textContent,'12/29 源记录');
  assert.match(el('quote').innerHTML,/12\/30<br>CTA 仅有前收.*历史量.*0\.01万/);
  assert.match(el('quote').title,/历史日线 2026-12-29.*CTA.*2026-12-30.*CTA/);
  assert.match(el('instruments').innerHTML,/12\/29 源记录.*data-feed="12\/30".*仅有前收/);
  assert.match(el('results').innerHTML,/12\/29 源记录.*12\/30 仅有前收/);
  assert.match(el('actionBody').innerHTML,/2026-12-30.*CTA 仅有前收.*源行情记录 2026-12-29/);
  for(const id of ['quote','instruments','results','actionBody'])
    assert.doesNotMatch(el(id).innerHTML,/12\.00|20\.00%|无成交|待复权|待核|暂无收盘预览/);
  assert.equal(run('chart.rows.length'),2);
  run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
  assert.match(el('hover').innerHTML,/2026-12-29.*收盘.*>12<.*涨跌幅.*>—<.*CTA 仅有前收/);
  assert.doesNotMatch(el('hover').innerHTML,/12-30/);
  for(const [kind,label] of [['halted','全天停牌'],['empty','无成交'],['missing','缺日线']]){
    sessionVerdict(p,kind);state.revision=kind;
    await run('marketSync.check()');
    assert.equal(el('barStamp').dateTime,p.baseDay);
    for(const id of ['quote','instruments','results'])assert.ok(el(id).innerHTML.includes(label),id);
    assert.doesNotMatch(el('quote').innerHTML,/12\.00|20\.00%|待复权|待核/);
  }
  state.revision='withdraw';delete p.sessionNotes;
  await run('marketSync.check()');
  assert.match(el('quote').title,/12-30 暂无收盘预览/);
  assert.doesNotMatch(el('results').innerHTML,/12\/30 缺日线/);
  assert.deepEqual(errors,[]);
});

test('a session verdict with no chart cannot convert positive CTA volume into a zero-trade message',async()=>{
  const {ready,state,el,run}=gapPreviewFixture(false,true);
  sessionVerdict(state.preview,'prior');
  await ready();
  assert.equal(run('chart.rows.length'),0);
  assert.match(el('quote').innerHTML,/11\/30<br>CTA 仅有前收/);
  assert.match(el('notice').textContent,/2026-11-30.*CTA 仅有前收.*暂无可绘制/);
  assert.doesNotMatch(el('notice').textContent,/无成交|零成交/);
});

test('a separately verified close updates the card, search and price sort without joining a historical gap',async()=>{
  const {ready,el,run,state,errors}=gapPreviewFixture(true),p=state.preview,a='s:QA000',b='s:QA001';
  delete p.rows[a];
  p.rows[b]=['IDQA001','2026-11-25',2,12,8,8,8,8,120,'tencent'];
  p.moves={[b]:['IDQA001',12,12,8,-4,-33.333,1]};
  p.isolatedCloses={[a]:['IDQA000',p.day,5.04,'tencent_close']};
  p.coverage={review:{conflicts:[a]}};
  await ready();
  assert.equal(run('window.closingCoverage.isolatedCloses'),1);
  assert.equal(run('window.closingCoverage.moves'),1);
  assert.match(el('syncNote').textContent,/另有 1 只.*仅收盘/);
  const check=()=>{
    assert.equal(el('barStamp').textContent,'11/30 仅收盘');
    assert.match(el('quote').innerHTML,/<strong>5\.04<\/strong>.*涨跌 —.*图至 11\/25/);
    assert.doesNotMatch(el('quote').innerHTML,/12\.00|成交量|开盘|市值|%|待复权/);
    assert.match(el('quote').title,/2026-11-30.*仅收盘.*2026-11-27 CTA 仅有前收/);
    assert.equal(run('chart.rows.length'),2);
    assert.equal(run('chart.rows.at(-1)[0]'),'2026-11-25');
    assert.equal(run('chart.item.pair[1]'),12);
    assert.equal(run('chart.item.pct'),20);
  };
  check();
  run("watch=historyOrder=['s:QA000','s:QA001'];screenLists.set('pass',new Set(watch))");
  for(const tab of ['watch','history','screen']){
    run("tab='"+tab+"';sortBy='close';direction=1;drawList()");
    assert.equal(run('visibleIds[0]'),a);
    assert.match(el('instruments').innerHTML,/QA000.*仅收盘.*5\.04.*—/);
    assert.doesNotMatch(el('instruments').innerHTML,/20\.00%|待复权/);
    run("sortBy='pct';drawList()");
    assert.equal(run('visibleIds.at(-1)'),a);
  }
  run("query.value='QA000';renderResults();$('dropdown').hidden=false");
  assert.match(el('results').innerHTML,/仅收盘.*5\.04.*—/);
  assert.doesNotMatch(el('results').innerHTML,/20\.00%|末次成交|12\.00/);
  run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
  assert.match(el('hover').innerHTML,/\+20\.00%/);
  assert.doesNotMatch(el('hover').innerHTML,/5\.04/);
  const cycle=name=>el('cycles').onclick({target:{closest:()=>({dataset:{cycle:name}})}});
  await cycle('week');
  assert.doesNotMatch(el('quote').innerHTML,/5\.04/);
  await cycle('day');check();
  el('basis').value='source';el('basis').onchange();check();
  state.revision='retracted';delete p.isolatedCloses;
  await run('marketSync.check()');
  assert.doesNotMatch(el('syncNote').textContent,/仅收盘/);
  assert.match(el('quote').innerHTML,/12\.00.*暂无预览/);
  assert.equal(el('barStamp').textContent,'11/25 末次');
  assert.doesNotMatch(el('results').innerHTML,/5\.04/);
  assert.deepEqual(errors,[]);
});

test('a current close is independent of an empty historical chart',async()=>{
  const {ready,run,el,state}=gapPreviewFixture(false,true),p=state.preview;
  delete p.rows['s:QA000'];
  p.isolatedCloses={'s:QA000':['IDQA000',p.day,5.04,'tencent_close']};
  await ready();
  assert.equal(run('chart.rows.length'),0);
  assert.equal(el('barStamp').textContent,'11/30 仅收盘');
  assert.match(el('quote').innerHTML,/5\.04.*涨跌 —.*暂无历史日线/);
  assert.match(el('notice').textContent,/暂无可绘制的历史日线/);
});

test('the isolated close shows a conflict only while the current snapshot reports it for this stock',async()=>{
  const {ready,run,el,state,errors}=previewFixture(),p=state.preview,id='s:QA000';
  delete p.rows[id];
  p.isolatedCloses={[id]:['IDQA000',p.day,5.04,'marketparquet']};
  p.coverage={missingSymbols:[],emptySymbols:[],haltedSymbols:[],review:{priorCloseOnly:[],conflicts:[id]},gapReasons:{}};
  await ready();
  el('eventsOpen').click();
  for(const conflict of [true,false]){
    if(!conflict){
      p.coverage.review.conflicts=['s:QA001'];
      state.revision='other-bar';
      await run('marketSync.check()');
    }
    for(const note of [el('quote').title,el('actionBody').innerHTML]){
      assert.match(note,/仅收盘/);
      assert.equal(note.includes('收盘价已单独核对，日线其他字段有分歧'),conflict);
      assert.doesNotMatch(note,/待复权|成交股数有分歧/);
    }
    assert.match(el('quote').innerHTML,/5\.04.*涨跌 —/);
  }
  assert.deepEqual(errors,[]);
});

test('an open actions dialog separates a dual-source close from its historical comparison and follows withdrawals',async()=>{
  const {ready,run,el,state,errors}=previewFixture(),p=state.preview,id='s:QA000';
  delete p.rows[id];
  p.isolatedCloses={[id]:['IDQA000',p.day,5.04,'paired_close']};
  p.coverage={missingSymbols:[id],emptySymbols:[],haltedSymbols:[],review:{priorCloseOnly:[],conflicts:[]},
    gapReasons:{conflict:[id]}};
  await ready();
  el('eventsOpen').click();
  for(const dispute of [true,false]){
    if(!dispute){
      p.coverage.gapReasons={positive:[id]};
      state.revision='positive';
      await run('marketSync.check()');
    }
    for(const note of [el('quote').title,el('actionBody').innerHTML]){
      assert.match(note,/双源收盘价一致，未合成日线/);
      assert.equal(note.includes('成交股数有分歧'),dispute);
    }
    assert.match(el('actionBody').innerHTML,/2026-11-30 · 仅收盘 5\.04.*暂不比较涨跌.*正式行情末次成交 2026-11-27 · 收盘 12\.00/);
    assert.doesNotMatch(el('actionBody').innerHTML,/源行情前收|复权比较基准|最近成交|待复权/);
  }
  state.preview=null;state.revision='full';
  await run('marketSync.check()');
  assert.match(el('actionBody').innerHTML,/最近成交 2026-11-27.*源行情前收 10\.00/);
  assert.doesNotMatch(el('actionBody').innerHTML,/仅收盘|双源|5\.04|分歧/);
  assert.deepEqual(errors,[]);
});

test('live and minute headers override an isolated close without reusing a prior market cap',async()=>{
  let tick,header,disputed;
  const live={quote:()=>tick,active:()=>true,pick(){},reset(){}};
  const {ready,run,el,minutes,state,errors}=trailFixture({liveQuotes:{create:opts=>{disputed=opts.disputed;return live}}});
  const p=state.preview,id='s:QA000';
  delete p.rows[id];delete p.trail[0].rows[id];delete p.moves[id];
  p.isolatedCloses={[id]:['IDQA000',p.day,5.04,'market_history']};
  state.marketCaps={source:'Nasdaq',caps:{[id]:10000000000}};
  Object.assign(minutes,{liveHeader:()=>true,current:()=>true,header:()=>header});
  await ready();
  const t=run('chart.item');
  assert.equal(run('capValue(chart.item)'),10000000000);
  assert.equal(minutes.bars.length,2);
  assert.equal(t.last,p.baseDay);
  assert.equal(t.isolatedClose.close,5.04);
  header='<span>分时</span>';run('drawQuote(chart.item)');
  assert.match(el('quote').innerHTML,/分时/);
  tick={id,day:'2026-12-02',price:6.30,refDay:p.day,ref:5.04,pct:25,isolated:true,
    stamp:'09:45',label:'实时',live:true,title:'live'};
  run('drawQuote(chart.item)');
  assert.match(el('quote').innerHTML,/6\.30.*实时.*\+25\.00%.*5\.04/);
  assert.doesNotMatch(el('quote').innerHTML,/100\.0亿|10,000,000,000/);
  assert.equal(run('chart.marketMarker'),null);
  header=tick=null;run('drawQuote(chart.item)');
  assert.equal(el('barStamp').textContent,'12/01 仅收盘');
  run("conflictDay='2026-12-01';conflicts.add(selected)");
  assert.equal(disputed(t,p.day),true);
  assert.equal(disputed(t),false);
  assert.deepEqual(errors,[]);
});

test('a last trade before the published market cannot supply a flat or positive preview return',async()=>{
  for(const held of [false,true]){
    const {ready,el,run,errors}=gapPreviewFixture(held);
    await ready();
    assert.equal(el('barStamp').textContent,'11/25 末次');
    assert.match(el('quote').innerHTML,/<strong>(10|12)\.00<\/strong>.*暂无预览/);
    assert.doesNotMatch(el('quote').innerHTML,/%/);
    assert.equal(el('quote').title.includes('2026-11-27 CTA 仅有前收'),held);
    run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
    assert.match(el('hover').innerHTML,held?/\+20\.00%/:/0\.00%/);
    assert.deepEqual(errors,[]);
  }
});

test('SLBT daily preview names the split basis, with no scaling of stored candles or prior days',async()=>{
  const {ready,el,run,state,errors}=previewFixture();
  Object.assign(state.preview,{day:'2026-12-30',baseDay:'2026-12-29',rows:{
    's:SLBT':['IDSLBT','2026-11-25',2,.16,3.4,3.42,3.2,3.36,6506,'tencent_close']
  },moves:{'s:SLBT':['IDSLBT',.16,3.198,3.36,.162,5.066,20]}});
  run(`const originalFetch=fetch;
    fetch=async url=>{
      const response=await originalFetch(url);
      return {...response,json:async()=>{
        const body=await response.json();
        const day='2026-12-29';
        if(url==='/api/instruments'){
          body.asof=day;body.items=[{...body.items[0],id:'s:SLBT',symbol:'SLBT',name:'SLBT',last:day,close:.16,securityId:'IDSLBT'}];
        }else if(url==='/api/quotes')body.quotes={'s:SLBT':[day,.16,.15,.15,'']};
        else if(url.startsWith('/api/bars?')){
          body.rows[0].fill(.15,1,5);body.rows[1][0]=day;body.rows[1].fill(.16,1,5);
        }else if(url.startsWith('/api/actions?'))body.through=day;
        return body;
      }};
    }`);
  await ready();
  assert.equal(run('chart.previousClose(2)'),3.198);
  assert.equal(run('chart.previousClose(1)'),.15);
  assert.equal(run('chart.rows[1][4]'),.16);
  assert.equal(run('cache.get(selected).reply.rows[1][4]'),.16);
  assert.match(el('quote').innerHTML,/\+0\.162.*\+5\.07%.*合股比较价<\/small><b[^>]*>3\.198/);
  assert.match(el('barStamp').title,/20 股合 1 股.*3\.198/);
  assert.equal(el('barStamp').textContent,'12/30 待复权');
  run('chart.describe({active:2,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
  assert.match(el('hover').innerHTML,/3\.198.*\+0\.162.*\+5\.07%.*20 股合 1 股/);
  assert.doesNotMatch(el('quote').innerHTML,/2,?000\.00%/);
  assert.deepEqual(errors,[]);
});

function trailFixture({liveQuotes,days=['2026-11-25','2026-11-27','2026-11-30','2026-12-01']}={}){
  const [first,baseDay,middle,day]=days;
  const minutes={reset(){},list(){},watch(){},header(){},loading(){},leave(){},paint(){},
    install(t,bars,ledger){Object.assign(this,{t,bars,ledger})}};
  const app=previewFixture({createMinuteView:()=>minutes,liveQuotes,first,day:baseDay});
  const stock=(id,count,prior,c)=>[id,first,count,prior,c,c,c,c,id?190:null,id?'tencent_close':'cboe'];
  app.state.preview={...app.state.preview,baseDay,day,indices:1,
    trail:[{day:middle,rows:{'s:QA000':stock('IDQA000',2,12,252),'i:SPX':stock(null,2,12,8)}}],
    rows:{'s:QA000':stock('IDQA000',3,252,277.2),'s:QA001':stock('IDQA001',3,252,277.2),'i:SPX':stock(null,3,8,10)},
    moves:{'s:QA000':['IDQA000',252,252,277.2,25.2,10,1],'s:QA001':['IDQA001',252,252,277.2,25.2,10,1]}};
  app.run(readFileSync(join(__dirname,'web','sessions.js'),'utf8'));
  app.run(`const originalFetch=fetch;
    let hours=${JSON.stringify(days)}.map(d=>
      [d,Date.parse(d+'T14:30:00Z')/1000,Date.parse(d+(d==='2026-11-27'?'T18:00:00Z':'T21:00:00Z'))/1000]);
    fetch=async url=>{
      const response=await originalFetch(url);
      return {...response,json:async()=>{
        const body=await response.json();
        if(url==='/api/instruments'){
          body.marketHours=hours;
          body.items.push({id:'i:SPX',symbol:'SPX',name:'Index',category:'index',
            first:'${first}',last:'${baseDay}',close:12,prev:10,count:2});
        }else if(url.startsWith('/api/bars?')&&body.id==='i:SPX'){
          for(const row of body.rows)row[5]=null;
        }
        return body;
      }};
    }`);
  const cycle=cycle=>app.el('cycles').onclick({target:{closest:()=>({dataset:{cycle}})}});
  const hover=i=>app.run('chart.describe({active:'+i+',enabled:[],hasVol:true,split:300,x:120,H:460,W:360,cursor:true,fmt:String})');
  return {...app,cycle,hover,minutes};
}

test('独立收盘的两日涨跌用于搜索、自选和当日报价，图表、分时和历史保持原样',async()=>{
  const {state,ready,run,el,hover,cycle,minutes,errors}=trailFixture(),p=state.preview,a='s:QA000',b='s:QA001';
  const sid='IDQA000',base=p.trail[0].day;
  p.trail[0].rows[b]=[...p.trail[0].rows[a]];p.trail[0].rows[b][0]='IDQA001';
  delete p.trail[0].rows[a];delete p.rows[a];delete p.moves[a];
  p.isolatedCloses={[a]:[sid,p.day,6.25,'tencent_close']};
  p.isolatedMoves={[a]:[sid,base,6.50,'marketparquet',p.day,6.25,'tencent_close']};
  p.coverage={day:p.day,review:{conflicts:[a]}};
  run("account.list=k=>k==='watch'?['s:QA000','s:QA001']:[]");
  await ready();
  const check=()=>{
    assert.equal(run('window.closingCoverage.isolatedCloses'),1);
    assert.equal(run('window.closingCoverage.isolatedMoves'),1);
    assert.equal(run('window.closingCoverage.moves'),1);
    assert.equal(run('window.closingCoverage.sourceMoves'),0);
    assert.match(el('syncNote').textContent,/另有 1 只按相邻两日独立收盘价计算涨跌，不补画日 K/);
    assert.doesNotMatch(el('syncNote').textContent,/仅收盘/);
    assert.equal(el('barStamp').textContent,'12/01 独立收盘');
    assert.match(el('quote').innerHTML,/<strong>6\.25<\/strong>.*源价 -3\.85%.*图至 11\/27/);
    assert.match(el('quote').title,/独立收盘.*日线其他字段有分歧.*源价涨跌.*2026-11-30 收盘 6\.50.*2026-12-01 收盘 6\.25.*图表截至 2026-11-27/);
    assert.doesNotMatch(el('quote').innerHTML,/12\.00|成交量|开盘|市值|待复权/);
    assert.equal(run('chart.rows.length'),2);
    assert.equal(run('chart.item.pair[1]'),12);
    assert.equal(run('chart.item.pct'),20);
    assert.equal(run('chart.item.previewRow'),undefined);
    assert.equal(run('chart.previousClose(1)'),10);
  };
  check();
  el('eventsOpen').click();
  assert.match(el('actionBody').innerHTML,/2026-12-01 · 独立收盘 6\.25.*源价涨跌.*2026-11-30 收盘 6\.50.*-3\.85%.*日线其他字段有分歧/);
  assert.doesNotMatch(el('actionBody').innerHTML,/暂不比较涨跌|仅收盘|待复权/);
  run("sortBy='pct';direction=1;drawList()");
  assert.equal(run('visibleIds[0]'),a);
  assert.match(el('instruments').innerHTML,/QA000.*独立收盘.*6\.25.*data-feed="源价".*-3\.85%/);
  run("query.value='QA000';renderResults();$('dropdown').hidden=false");
  assert.match(el('results').innerHTML,/独立收盘.*6\.25.*-3\.85%/);
  hover(1);
  assert.match(el('hover').innerHTML,/\+20\.00%/);
  assert.doesNotMatch(el('hover').innerHTML,/6\.25|-3\.85/);
  await cycle('week');
  assert.doesNotMatch(el('quote').innerHTML,/6\.25|-3\.85/);
  await cycle('day');check();
  minutes.header=()=>'<span>分时</span>';
  run('drawQuote(chart.item)');
  assert.match(el('quote').innerHTML,/分时/);
  assert.doesNotMatch(el('quote').innerHTML,/6\.25|-3\.85/);
  minutes.header=()=>null;
  delete p.isolatedMoves;state.revision='price-only';
  await run('marketSync.check()');
  assert.equal(el('barStamp').textContent,'12/01 仅收盘');
  assert.match(el('quote').innerHTML,/6\.25.*涨跌 —/);
  assert.doesNotMatch(el('instruments').innerHTML,/-3\.85%/);
  assert.equal(run('window.closingCoverage.isolatedMoves'),undefined);
  assert.match(el('actionBody').innerHTML,/2026-12-01 · 仅收盘 6\.25 · 暂不比较涨跌/);
  assert.doesNotMatch(el('actionBody').innerHTML,/独立收盘|源价涨跌|-3\.85%/);
  assert.deepEqual(errors,[]);
});

function transferredListing({state,run}){
  const id='s:QA000',p=state.preview,day=p.trail?.[0].day||p.day;
  const oldName='History Co. Common Stock',name='Future & Many "Holdings" - Common Stock';
  state.listings={QA000:{name:oldName,exchange:'NYSE American'}};
  p.listingChanges={[id]:['IDQA000',day,oldName,'NYSE American',name,'Nasdaq']};
  run("window.companySearch.load=()=>({'s:QA000':{name:'History Co. Common Stock',exchange:'NYSE American',category:'equity_candidate',labels:['历史公司','LSGS']}});account.list=k=>k==='watch'?['s:QA000']:[]");
  return {id,p,day,oldName,name};
}

test('an effective listing change updates headers, list and search without rewriting historical identity',async()=>{
  const app=trailFixture(),{ready,run,el,minutes,cycle,state,errors}=app;
  const {id,p,day,oldName,name}=transferredListing(app);
  await ready();
  const t=run("byId.get('s:QA000')");
  assert.equal(t.name,oldName);
  assert.equal(t.exchange,'NYSE American');
  assert.equal(t.confirmed.name,oldName);
  assert.equal(t.confirmed.exchange,'NYSE American');
  assert.equal(t.confirmed.short,'历史公司');
  assert.equal(t.confirmed.listingChange,undefined);
  assert.equal(t.short,'Future & Many "Holdings"');
  assert.equal(t.listingChange.name,name);
  assert.equal(t.listingChange.day,day);
  assert.equal(t.pct,10);
  assert.equal(t.previewMove.reference,252);
  assert.equal(run('watch[0]'),id);
  const title=/Future &amp; Many &quot;Holdings&quot; - Common Stock · Nasdaq · 2026-11-30 生效 · 原 History Co\. Common Stock · NYSE American/;
  for(const panel of ['quote','instruments']){
    assert.match(el(panel).innerHTML,title);
    assert.match(el(panel).innerHTML,/\+10\.00%/);
    assert.doesNotMatch(el(panel).innerHTML,/"Holdings"|待复权/);
  }
  for(const q of ['History Co','历史公司','LSGS','Future & Many']){
    run("query.value="+JSON.stringify(q)+";renderResults();$('dropdown').hidden=false");
    assert.match(el('results').innerHTML,title);
    assert.match(el('results').innerHTML,/Future &amp; Many &quot;Holdings&quot; - Common Stock<\/small>/);
  }
  await cycle('week');
  assert.match(el('quote').innerHTML,title);
  await cycle('day');
  assert.equal(run('chart.previousClose(3)'),252);
  minutes.header=()=>'<span>分时</span>';
  run('drawQuote(chart.item)');
  assert.match(el('quote').innerHTML,title);
  assert.match(el('quote').innerHTML,/分时/);
  minutes.header=()=>null;
  delete p.listingChanges;
  state.revision='old-format';
  await run('marketSync.check()');
  assert.equal(run("byId.get('s:QA000').short"),'历史公司');
  assert.match(el('quote').innerHTML,/历史公司 · NYSE American/);
  assert.doesNotMatch(el('instruments').innerHTML,/Future/);
  assert.doesNotMatch(el('results').innerHTML,/QA000/);
  assert.deepEqual(errors,[]);
});

test('a transfer can identify a missing session without adding a candle or crossing a reused symbol',async()=>{
  const app=previewFixture(),{ready,run,el,state,errors}=app;
  const {id,p}=transferredListing(app);
  delete p.rows[id];
  p.isolatedCloses={[id]:['IDQA000',p.day,5.04,'market_history']};
  await ready();
  assert.match(el('quote').innerHTML,/Future .* · Nasdaq.*5\.04/);
  assert.match(el('instruments').innerHTML,/Nasdaq.*5\.04/);
  assert.equal(run('chart.rows.length'),2);
  assert.equal(run('chart.item.last'),p.baseDay);
  assert.equal(run('chart.item.close'),12);
  state.issues={QA000:'reissued'};state.revision='another-issue';
  await run('marketSync.check()');
  assert.equal(run("byId.get('s:QA000').listingChange"),undefined);
  assert.equal(run('isolatedSelection'),id);
  assert.equal(el('quote').textContent,'');
  assert.match(el('notice').innerHTML,/证券身份已变更/);
  await run("select('s:QA000',false)");
  assert.equal(run('chart.item.securityId'),'reissued');
  assert.doesNotMatch(el('quote').innerHTML,/Future|Nasdaq|5\.04/);
  assert.doesNotMatch(el('instruments').innerHTML,/Future|Nasdaq|5\.04/);
  assert.deepEqual(errors,[]);
});

test('separate daily price recovery retains the current listing and the historical label',async()=>{
  const app=previewFixture(),{ready,run,el,state,errors}=app;
  const {id,p}=transferredListing(app);
  state.quotePair=[];
  run("location.hash='#s%3AQA001'");
  await ready();
  const before=run("byId.get('s:QA000')");
  assert.equal(before.previewRow,undefined);
  assert.equal(before.listingChange.exchange,'Nasdaq');
  assert.equal(before.last,p.baseDay);
  assert.match(el('instruments').innerHTML,/Future .* · Nasdaq/);
  await run("select('s:QA000',false)");
  const t=run('chart.item');
  assert.equal(t.id,id);
  assert.equal(t.last,p.day);
  assert.equal(t.confirmed.last,p.baseDay);
  assert.equal(t.confirmed.short,'历史公司');
  assert.equal(t.confirmed.listingChange,undefined);
  assert.equal(t.listingChange.exchange,'Nasdaq');
  assert.equal(t.pct,null);
  assert.match(el('quote').innerHTML,/Future .* · Nasdaq.*14\.00/);
  assert.deepEqual(errors,[]);
});

test('a cross-year verdict keeps the dated historical quote outside today’s returns and disappears after a fill',async()=>{
  const {ready,state,run,el,errors,hover,cycle}=trailFixture({days:['2026-12-29','2026-12-30','2026-12-31','2027-01-04']});
  const p=state.preview,full=structuredClone(p);
  sessionVerdict(p,'halted');
  p.pendingAdjustments={'s:QA000':['IDQA000',[[p.trail[0].day,'cash']]]};
  run("account.list=k=>k==='watch'?['s:QA000']:[]");
  await ready();
  run("query.value='QA000';renderResults();$('dropdown').hidden=false");
  assert.match(el('instruments').innerHTML,/2026\/12\/30 历史.*data-stamp="待复权".*12\.00.*data-feed="01\/04".*全天停牌/);
  assert.match(el('results').innerHTML,/2026\/12\/30 历史.*历史 12\.00.*01\/04 全天停牌/);
  assert.match(el('quote').innerHTML,/12\.00.*01\/04<br>全天停牌.*历史量/);
  assert.match(el('quote').title,/2026-12-30.*2027-01-04.*全天停牌.*2026-12-31 现金分配待复权/);
  assert.equal(el('barStamp').textContent,'2026/12/30 历史');
  for(const id of ['instruments','results','quote'])assert.doesNotMatch(el(id).innerHTML,/20\.00%|252\.00/);
  assert.equal(run('chart.item.pct'),20);
  hover(1);
  assert.match(el('hover').innerHTML,/2026-12-30.*\+20\.00%/);
  assert.doesNotMatch(el('hover').innerHTML,/全天停牌/);
  await cycle('week');
  assert.doesNotMatch(el('quote').innerHTML,/全天停牌/);
  await cycle('day');
  run("minutes.header=()=>'<span>minute-panel</span>';drawQuote(chart.item)");
  assert.match(el('quote').innerHTML,/minute-panel/);
  assert.doesNotMatch(el('quote').innerHTML,/全天停牌/);
  run('minutes.header=()=>null');
  delete p.pendingAdjustments;state.revision='notes-only';
  await run('marketSync.check()');
  assert.match(el('instruments').innerHTML,/data-stamp="历史价".*12\.00.*全天停牌/);
  assert.doesNotMatch(el('quote').title,/待复权/);
  state.preview=full;state.revision='repaired';
  await run('marketSync.check()');
  for(const id of ['instruments','results','quote']){
    assert.match(el(id).innerHTML,/277\.20.*\+10\.00%/);
    assert.doesNotMatch(el(id).innerHTML,/全天停牌|待复权|历史量/);
  }
  assert.deepEqual(errors,[]);
});

test('a price-only check keeps source volume and uses precise prices only on the matched day',async()=>{
  const {ready,el,run,errors,hover,state}=trailFixture(),id='s:QA000',p=state.preview;
  delete p.moves[id];
  p.trail[0].rows[id].splice(4,4,.396,.396,.396,.396);
  p.rows[id].splice(3,5,.396,.396,.396,.396,.396);
  p.priceMoves={[id]:['IDQA000',.396,.3955,.3964,.0009,.228,1,p.trail[0].day,'tencent_close']};
  await ready();
  assert.equal(run('window.closingCoverage.priceMoves'),1);
  assert.equal(run('window.closingCoverage.moves+window.closingCoverage.sourceMoves'),0);
  assert.match(el('syncNote').textContent,/1 只按两日市场原价核对 Nasdaq 涨跌，成交量沿用源日线/);
  assert.equal(run('chart.rows.at(-1)[5]'),190);
  assert.equal(run('chart.previousClose(3)'),.3955);
  assert.equal(run('chart.barDirection(3)'),.0009);
  assert.match(el('quote').innerHTML,/<strong>0\.3960<\/strong>.*Nasdaq<\/small>\+0\.23%.*源成交量/);
  assert.match(el('quote').title,/0\.3955.*0\.3964.*涨跌按两日市场原价核对，成交量沿用源日线/);
  run("query.value='QA000';renderResults();watch=['s:QA000'];drawList()");
  for(const id of ['instruments','results'])assert.match(el(id).innerHTML,/成交量沿用源日线.*\+0\.23%/);
  hover(3);assert.match(el('hover').innerHTML,/精确收盘.*0\.3964.*Nasdaq 精确涨跌 · 源量/);
  hover(2);assert.doesNotMatch(el('hover').innerHTML,/源量|Nasdaq/);
  for(const mode of ['forward','preview']){
    el('basis').value=mode;el('basis').onchange();
    assert.equal(el('quote').innerHTML.includes('源成交量'),mode==='preview');
  }
  p.priceMoves[id][8]='market_history';state.revision='wrong-source';
  await run('marketSync.check()');
  assert.equal(run('chart.item.pct'),null);
  assert.doesNotMatch(el('quote').innerHTML+el('syncNote').textContent,/源成交量|两日市场原价/);
  assert.deepEqual(errors,[]);
});

test('a frozen bar with a different source withdraws the move from the card, open search and coverage',async()=>{
  const {ready,el,run,state}=previewFixture(),id='s:QA001',p=state.preview;
  p.rows[id]=['IDQA001','2026-11-25',2,12,12,12,12,12,25,'tencent'];
  p.priceMoves={[id]:['IDQA001',12,12.001,12.003,.002,.017,1,p.baseDay,'tencent_close']};
  state.bars={rows:[['2026-11-25',10,10,10,10,100,'mock',false],
    [p.baseDay,12,12,12,12,100,'market_history',false]]};
  await ready();
  run("query.value='QA001';renderResults();$('dropdown').hidden=false");
  assert.match(el('results').innerHTML,/两日市场原价/);
  assert.match(el('syncNote').textContent,/1 只按两日市场原价/);
  await run("select('s:QA001',false,true)");
  assert.equal(run('window.closingCoverage.priceMoves'),0);
  assert.equal(run('chart.item.pct'),null);
  assert.doesNotMatch(el('quote').innerHTML+el('results').innerHTML+el('syncNote').textContent,/两日市场原价/);
});

for(const kind of ['moves','preciseMoves','priceMoves'])test('live reference stays on the latest session across chart modes, '+kind,async()=>{
  const exact=kind!=='moves';
  const live={active:()=>true,pick(){},reset(){},quote:()=>null};
  const {ready,run,el,minutes,settle,errors,state}=trailFixture({liveQuotes:{create:()=>live}});
  const id='s:QA000',prev=exact?277.204:277.2;
  if(exact){
    delete state.preview.moves[id];
    const move=['IDQA000',252,252,prev,25.204,10.002,1];
    if(kind==='priceMoves')move.push(state.preview.trail[0].day,'tencent_close');
    state.preview[kind]={[id]:move};
  }
  Object.assign(minutes,{liveHeader:()=>run("chart.cycle==='day'"),current:()=>true,pulse(){},watchingLive:()=>false});
  run(readFileSync(join(__dirname,'web','live.js'),'utf8'));
  await ready();
  const hours=d=>[d,Date.parse(d+'T14:30Z')/1000,Date.parse(d+'T21:00Z')/1000];
  const day=run('window.marketSessions').calendar([hours('2026-12-01'),hours('2026-12-02')])[1];
  const at=day.open+600,lookup=k=>run('byId.get('+JSON.stringify(k)+')'),t=lookup(id);
  const book=run('window.liveQuotes').book(day,3,'rev',lookup,()=>false);
  const allowed=book.identity({version:3,revision:'rev',hours:hours(day.day),items:[[id,t.securityId]]},[id]);
  const tick={id,price:280,prev,ts:at-2,volume:800,delayed:false};
  assert.ok(book.add(tick,allowed,'stream',at));
  live.quote=item=>book.read(item,at,true);
  run('drawQuote(chart.item)');
  for(const mode of ['source','forward','backward','preview']){
    el('basis').value=mode;
    el('basis').onchange();
    await settle();
    assert.match(el('quote').innerHTML,/\+1\.01%/);
    assert.match(el('quote').title,exact?/2026-12-01 Nasdaq 精确收盘 277\.204/:/2026-12-01 预览收盘 277\.20/);
    if(exact)assert.match(el('quote').innerHTML,/精确前收.*277\.204/);
    assert.equal(live.quote(t).ref,prev);
    assert.equal(t.close,277.2);
    assert.equal(run('chart.marketMarker?.price'),mode==='preview'?280:undefined);
  }
  assert.ok(book.add({...tick,prev:277.203,ts:at-1},allowed,'stream',at));
  run('drawQuote(chart.item)');
  assert.equal(run('chart.marketMarker'),null);
  assert.match(el('quote').innerHTML,/暂无可比前收/);
  assert.equal(run("primary({...chart.item,securityId:'previous'})"),null);
  assert.deepEqual(errors,[]);
});

test('a multi-session split is attached to the actual session and never to a live price or another stock',async()=>{
  const {ready,el,run,errors,hover,minutes,state}=trailFixture();
  const first=state.preview.trail[0].day;
  state.preview.pendingAdjustments={'s:QA000':['IDQA000',[[first,'split']]]};
  await ready();
  assert.match(el('quote').title,/2026-11-30 拆合股待复权/);
  assert.match(el('quote').innerHTML,/Nasdaq<\/small>\+10\.00%/);
  hover(1);assert.doesNotMatch(el('hover').innerHTML+el('flags').textContent,/待复权/);
  hover(2);assert.match(el('hover').innerHTML,/拆合股待复权/);
  hover(3);assert.doesNotMatch(el('hover').innerHTML,/待复权/);
  const draw=()=>run("watch=['s:QA000'];drawList()");
  draw();assert.match(el('instruments').innerHTML,/data-stamp="待复权"/);
  minutes.watch=()=>({close:11,pct:2,name:'盘前',title:'盘前交易'});
  draw();assert.doesNotMatch(el('instruments').innerHTML,/待复权/);
  minutes.watch=()=>({close:12,pct:1,stamp:'10:05',label:'实时',title:'盘中'});
  draw();assert.match(el('instruments').innerHTML,/data-stamp="10:05"/);
  assert.doesNotMatch(el('instruments').innerHTML,/待复权/);
  minutes.watch=()=>null;
  draw();assert.match(el('instruments').innerHTML,/data-stamp="待复权"/);
  assert.deepEqual(errors,[]);
});

test('multi-session stock preview isolates all interim returns, confirmed periods, minute and daily anchors',async()=>{
  const {ready,el,run,errors,cycle,hover,minutes,state}=trailFixture();
  await ready();
  assert.equal(run('window.closingCoverage.moves'),1);
  assert.equal(run('chart.rows.length'),4);
  assert.equal(run('chart.item.confirmed.last'),'2026-11-27');
  assert.equal(run('chart.item.prev'),252);
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.previousClose(3)'),252);
  assert.equal(run('chart.barDirection(2)'),0);
  assert.match(el('quote').innerHTML,/Nasdaq<\/small>\+10\.00%.*上日比较价.*252\.00/);
  assert.equal(run("byId.get('s:QA001').last"),'2026-11-27');
  assert.deepEqual(Array.from(minutes.bars,r=>r[4]),[10,12,252,277.2]);
  assert.equal(minutes.ledger.through,'2026-11-27');
  assert.equal(run('cache.get(selected).reply.rows.length'),2);
  hover(1);assert.match(el('hover').innerHTML,/\+20\.00%/);
  hover(2);assert.match(el('hover').innerHTML,/源行情，暂不比较涨跌/);
  assert.doesNotMatch(el('hover').innerHTML,/待复权/);
  assert.doesNotMatch(el('hover').innerHTML,/%|Nasdaq/);
  hover(3);assert.match(el('hover').innerHTML,/\+10\.00%.*Nasdaq/);
  for(const mode of ['source','forward','backward','preview']){
    el('basis').value=mode;el('basis').onchange();
    assert.equal(run('chart.rows.length'),mode==='preview'?4:2);
    assert.equal(run('chart.item.pct'),mode==='preview'?10:20);
    assert.equal(minutes.bars.length,4);
  }
  for(const period of ['week','month','quarter','year']){
    await cycle(period);
    assert.equal(run('chart.rows.at(-1)[0]'),'2026-11-27');
    assert.equal(run('chart.rows.at(-1)[5]'),200);
    assert.equal(el('previewBasis').hidden,true);
    await cycle('day');
    assert.equal(run('chart.previousClose(2)'),null);
  }
  state.preview=null;
  await run('marketSync.check()');
  assert.equal(run('chart.item.previewRow'),undefined);
  assert.equal(run('chart.rows.length'),2);
  assert.equal(minutes.bars.length,2);
  assert.equal(run('chart.item.pct'),20);
  assert.deepEqual(errors,[]);
});

test('multi-session index tape includes every close exactly once and caps its spark at 21 closes',async()=>{
  const {ready,el,run,cycle,errors}=trailFixture();
  await ready();await run("select('i:SPX',false)");
  assert.equal(run('chart.item.pct'),25);
  assert.equal(run('chart.previousClose(2)'),12);
  assert.equal(run('chart.previousClose(3)'),8);
  assert.match(el('quote').innerHTML,/\+25\.00%/);
  run("tape({'i:SPX':Array(21).fill(12)})");
  const points=el('tape').innerHTML.match(/<polyline points="([^"]+)"/)[1].split(' ');
  assert.equal(points.length,21);
  assert.deepEqual(points.slice(-3).map(pair=>pair.split(',').map(Number)),[[90,4],[95,29],[100,16.5]]);
  await cycle('week');
  assert.equal(run('chart.rows.at(-1)[1]'),8);
  assert.equal(run('chart.rows.at(-1)[4]'),10);
  await cycle('day');
  assert.equal(run('chart.rows.length'),4);
  assert.deepEqual(errors,[]);
});

const yearEnd=['2026-12-29','2026-12-30','2026-12-31','2027-01-04'];

test('missing index sessions show a dated last close without an old return, while good rows and late fills still work',async()=>{
  for(const single of [true,false]){
    const {ready,el,run,hover,state,errors}=trailFixture({days:yearEnd});
    const packet=state.preview,id='i:SPX';
    if(single){
      Object.assign(packet,packet.trail[0]);
      delete packet.trail;
      packet.rows['s:QA000'].fill(13.2,4,8);
      packet.moves={'s:QA000':['IDQA000',12,12,13.2,1.2,10,1]};
    }
    const complete=structuredClone(packet);
    delete packet.rows[id];
    if(!single)delete packet.trail[0].rows[id];
    packet.indices=0;
    await ready();
    assert.equal(run('window.asof'),packet.day);
    assert.match(el('quote').innerHTML,/Nasdaq<\/small>\+10\.00%/);
    assert.equal(run('window.closingCoverage.moves'),1);
    assert.match(el('tape').innerHTML,/2026-12-30.*末次.*12\.00.*12\/30/);
    assert.doesNotMatch(el('tape').innerHTML,/%/);
    run("query.value='SPX';renderResults();tab='index';drawList()");
    for(const part of ['instruments','results']){
      assert.match(el(part).innerHTML,/2026-12-30.*末次/);
      assert.doesNotMatch(el(part).innerHTML,/%/);
    }
    run("watch=historyOrder=['i:SPX','s:QA000'];sortBy='pct'");
    for(const tab of ['watch','history'])for(const direction of [1,-1]){
      run("tab='"+tab+"';direction="+direction+";drawList()");
      assert.equal(run("visibleIds.join()"),'s:QA000,i:SPX');
      assert.doesNotMatch(el('instruments').innerHTML,/20\.00%/);
    }
    await run("select('i:SPX',false)");
    assert.equal(el('barStamp').textContent,(single?'':'2026/')+'12/30 末次');
    assert.match(el('quote').innerHTML,/暂无预览/);
    assert.doesNotMatch(el('quote').innerHTML,/%/);
    hover(1);
    assert.match(el('hover').innerHTML,/\+20\.00%/);
    state.preview=complete;state.revision='fill';
    await run('marketSync.check()');
    assert.equal(el('barStamp').dateTime,complete.day);
    for(const part of ['quote','tape'])assert.match(el(part).innerHTML,single?/-33\.33%/:/\+25\.00%/);
    assert.equal(run("byId.get('s:QA000').pct"),10);
    assert.deepEqual(errors,[]);
  }
});

test('only a matched outstanding daily gap masks the last stock return until reclassification or a late bar',async()=>{
  for(const app of [fixture(2),publishedFixture()]){
    const {ready,el,run,state,errors}=app;
    run(`const original=fetch;
      let filled=false,verdict={identityRevision:'issuer',missingSymbols:['s:QA000','s:QA001']};
      fetch=async url=>{
        const response=await original(url);
        return {...response,json:async()=>{
          const body=await response.json(),first='2026-11-24',last='2026-11-25';
          if(url==='/api/update/status')Object.assign(body,verdict);
          if(!filled){
            if(url==='/api/instruments')Object.assign(body.items[0],{first,last});
            if(url==='/api/quotes')body.quotes['s:QA000'][0]=last;
            if(body.id==='s:QA000'){
              if(body.rows){body.rows[0][0]=first;body.rows[1][0]=last}
              else body.first=first;
            }
          }
          return body;
        }};
      }`);
    await ready();
    run("query.value='QA000';$('dropdown').hidden=false;renderResults();watch=historyOrder=['s:QA000','s:QA001'];sortBy='pct'");
    assert.equal(el('barStamp').textContent,'11/25 末次');
    assert.match(el('quote').title,/2026-11-27 日线待补/);
    for(const id of ['quote','results'])assert.doesNotMatch(el(id).innerHTML,/20\.00%/);
    assert.equal(run('chart.item.pct'),20);
    run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
    assert.match(el('hover').innerHTML,/\+20\.00%/);
    for(const tab of ['watch','history'])for(const direction of [-1,1]){
      run("tab='"+tab+"';direction="+direction+";drawList()");
      assert.equal(run("visibleIds.join()"),'s:QA001,s:QA000');
      assert.match(el('instruments').innerHTML,/QA001.*\+20\.00%.*QA000.*2026-11-25.*末次/);
    }
    // A status-only recheck can remove an outstanding gap without adding a bar.
    for(const reason of ['emptySymbols','haltedSymbols']){
      await run("verdict."+reason+"=['s:QA000'];marketSync.check()");
      for(const id of ['quote','results'])assert.match(el(id).innerHTML,/\+20\.00%/);
      assert.equal(run("visibleIds.join()"),'s:QA000,s:QA001');
      await run("delete verdict."+reason+";marketSync.check()");
      for(const id of ['quote','results'])assert.doesNotMatch(el(id).innerHTML,/%/);
    }
    await run('verdict.missingSymbols=[];marketSync.check()');
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    await run("verdict.day='2026-11-30';verdict.missingSymbols=['s:QA000'];marketSync.check()");
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    await run("delete verdict.day;verdict.identityRevision='another';marketSync.check()");
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    await run("verdict.identityRevision='issuer';marketSync.check()");
    assert.doesNotMatch(el('quote').innerHTML,/%/);
    state.version++;
    if(state.revision)state.revision='still-late';
    await run('marketSync.check()');
    assert.doesNotMatch(el('quote').innerHTML,/%/);
    state.version++;
    if(state.revision)state.revision='late-bar';
    await run('filled=true;verdict.missingSymbols=[];marketSync.check()');
    assert.equal(el('barStamp').textContent,'11/27 日K');
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    assert.equal(run("priorQuote(byId.get('s:QA000'))"),null);
    assert.deepEqual(errors,[]);
  }
});

test('a disputed zero at the catalog tail keeps the previous return out of the current ranking',async()=>{
  const minutes={reset(){},list(){},watch(){},header(){},loading(){},install(){},paint(){}};
  const {ready,el,run,state,errors}=publishedFixture({first:'2026-12-29',day:'2026-12-31',createMinuteView:()=>minutes});
  state.listings={QA000:{count:3}};
  run(`const original=fetch;
    account.list=key=>key==='watch'?['s:QA000','s:QA001']:[];
    let repaired=false;
    fetch=async url=>{
      const response=await original(url);
      return {...response,json:async()=>{
        const body=await response.json(),held=repaired?[]:['s:QA000'];
        if(url==='/api/update/status')Object.assign(body,{identityRevision:'issuer',missingSymbols:held,
          review:{zeroPending:held,conflicts:held}});
        if(url==='/api/quotes')body.quotes['s:QA000']=repaired?
          ['2026-12-31',12,12,12,'']:['2026-12-30',12,10,10,''];
        if(body.id==='s:QA000'){
          if(body.rows){
            body.rows.splice(1,0,['2026-12-30',12,12,12,12,100,'mock',false]);
            if(!repaired)body.rows[2][5]=0;
          }else body.count=3;
        }
        return body;
      }};
    }`);
  await ready();
  run("query.value='QA000';$('dropdown').hidden=false;renderResults();tab='watch';sortBy='pct';direction=1;drawList()");
  assert.equal(el('barStamp').textContent,'12/30 末次');
  assert.match(el('quote').title,/2026-12-31 日线待补/);
  for(const key of ['quote','results'])assert.doesNotMatch(el(key).innerHTML,/20\.00%/);
  assert.match(el('instruments').innerHTML,/QA001.*\+20\.00%.*QA000.*2026-12-30.*末次/);
  run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
  assert.match(el('hover').innerHTML,/\+20\.00%/);
  minutes.header=()=>'12/30 分时 +20.00%';
  run('drawQuote(chart.item)');
  assert.match(el('quote').innerHTML,/12\/30 分时 \+20\.00%/);
  minutes.header=()=>null;
  state.revision='zero-repaired';
  await run('repaired=true;marketSync.check()');
  assert.equal(el('barStamp').textContent,'12/31 日K');
  assert.equal(run('visibleIds.join()'),'s:QA000,s:QA001');
  for(const key of ['quote','results'])assert.match(el(key).innerHTML,/[^\d]0\.00%/);
  assert.deepEqual(errors,[]);
});

test('a new formal gap and a later CTA receipt take precedence over the historical comparison status',async()=>{
  for(const history of ['prior','missing','comparison']){
    const {ready,run,el,state,errors}=publishedFixture({first:'2026-12-28',day:'2026-12-31'});
    run(`const original=fetch,day='2026-12-31',previous='2026-12-30',id='s:QA000',historyKind='${history}';
      account.list=key=>key==='watch'?[id]:[];
      let receipt=false,bar=false;
      fetch=async url=>{
        const response=await original(url);
        return {...response,json:async()=>{
          const x=await response.json(),last=bar?day:previous,held=receipt?[id]:[];
          const dates={priorCloseDays:historyKind==='prior'?[previous]:historyKind==='comparison'?['2026-12-29']:[],
            missingTradeDays:historyKind==='missing'?['2026-12-29']:[]};
          if(receipt)dates.priorCloseDays.push(day);
          x.priorRevision=receipt?'two':'one';
          if(url==='/api/update/status')Object.assign(x,{identityRevision:'issuer',missingSymbols:bar?[]:[id],
            review:{priorCloseOnly:held,conflicts:held}});
          if(url==='/api/instruments')Object.assign(x.items[0],dates,{last,count:bar?3:2});
          if(url==='/api/quotes')x.quotes[id]=bar||historyKind==='prior'?[last,null,null,null,'CTA 仅有前收']:
            [previous,12,null,null,historyKind==='missing'?'比较区间含缺失日线，涨跌待核':'比较区间含 CTA 仅前收，涨跌待核'];
          if(x.id===id){
            if(x.rows){
              x.rows[1][0]=previous;
              if(bar)x.rows.push([day,12,12,12,12,200,'mock',false]);
            }else Object.assign(x,dates,{count:bar?3:2});
          }
          return x;
        }};
      }`);
    await ready();
    run("tab='watch';drawList();query.value='QA000';$('dropdown').hidden=false;renderResults()");
    const source=history==='prior',stamp=source?'12/30 源记录':'12/30 历史';
    for(const phase of ['initial','cta','withdrawn']){
      const receipt=phase==='cta';
      if(phase!=='initial'){
        state.revision=phase;
        await run('receipt='+receipt+';marketSync.check()');
      }
      assert.equal(el('barStamp').textContent,stamp);
      assert.match(el('quote').innerHTML,receipt?/12\/31<br>CTA 仅有前收.*历史量/:/12\/31<br>日线待补.*历史量/);
      assert.equal(el('quote').title.split('2026-12-31').length,2);
      for(const key of ['instruments','results']){
        assert.match(el(key).innerHTML,receipt?/12\/31.*仅有前收/:/12\/31.*日线待补/);
        assert.doesNotMatch(el(key).innerHTML,/20\.00%|待复权|无成交/);
        if(source)assert.doesNotMatch(el(key).innerHTML,/12\.00/);
        else assert.match(el(key).innerHTML,/12\.00/);
      }
      assert.equal(run('chart.item.quoteDay'),'2026-12-30');
      assert.equal(run('chart.rows.length'),2);
    }
    state.revision='source';
    await run('receipt=bar=true;marketSync.check()');
    assert.equal(el('barStamp').textContent,'12/31 源记录');
    assert.match(el('quote').innerHTML,/有成交量<br>CTA 仅有前收.*成交量.*0\.02万/);
    assert.doesNotMatch(el('quote').innerHTML,/日线待补|历史量|12\.00/);
    assert.deepEqual(errors,[]);
  }
});

test('a confirmed but lagging index keeps its history and only regains a current return after a matched update',async()=>{
  const {ready,el,run,hover,state,errors}=trailFixture({days:yearEnd});
  Object.assign(state,{preview:null,overdue:null,stale:false,status:true});
  run(`let delayed=true;
    const completeFetch=fetch;
    fetch=async url=>{
      const response=await completeFetch(url);
      return {...response,json:async()=>{
        const body=await response.json();
        if(delayed&&url==='/api/instruments')
          Object.assign(body.items.find(t=>t.id==='i:SPX'),{first:'2026-12-28',last:'2026-12-29'});
        if(delayed&&body.id==='i:SPX'&&body.rows){
          body.rows[0][0]='2026-12-28';body.rows[1][0]='2026-12-29';
        }
        return body;
      }};
    }`);
  await ready();await run("select('i:SPX',false)");
  assert.equal(el('barStamp').textContent,'12/29 末次');
  for(const id of ['quote','tape'])assert.doesNotMatch(el(id).innerHTML,/%|预览/);
  hover(1);
  assert.match(el('hover').innerHTML,/\+20\.00%/);
  state.revision='ready';
  await run('delayed=false;marketSync.check()');
  assert.equal(el('barStamp').textContent,'12/30 日K');
  for(const id of ['quote','tape'])assert.match(el(id).innerHTML,/\+20\.00%/);
  assert.deepEqual(errors,[]);
});

test('a live index tick takes priority and the tape falls back to its dated last close after disconnect',async()=>{
  let tick;
  const live={quote:t=>t.id==='i:SPX'?tick:null,active:()=>true,pick(){},reset(){}};
  const {ready,el,run,state,minutes,errors}=trailFixture({liveQuotes:{create:()=>live}});
  Object.assign(minutes,{liveHeader:()=>true,current:()=>true});
  delete state.preview.rows['i:SPX'];
  state.preview.indices=0;
  await ready();await run("select('i:SPX',false)");
  const value={},pct={},button={dataset:{id:'i:SPX'},querySelector:key=>key==='b'?pct:value};
  el('tape').querySelectorAll=()=>[button];
  const refresh=()=>run('streamTape();drawQuote(chart.item)');
  for(const reading of [null,{id:'i:SPX',label:'实时',title:'live',stamp:'11:00',live:true,
    day:'2026-12-02',price:15,pct:null,ref:null},null]){
    tick=reading;
    refresh();
    assert.equal(button.dataset.feed,tick?'实时':'末次');
    assert.equal(value.textContent,tick?'15.00':'12.00');
    assert.equal(pct.textContent,tick?'—':'11/27');
    assert.doesNotMatch(el('quote').innerHTML,/20\.00%/);
    assert.match(el('quote').innerHTML,tick?/实时 11:00.*暂无可比前收/:/暂无预览/);
  }
  Object.assign(state,{preview:null,revision:'current-day',overdue:null,stale:false,status:true});
  await run('marketSync.check()');
  tick={id:'i:SPX',label:'快照',title:'snapshot',stamp:'11:01',day:'2026-11-30',price:15,pct:25,ref:12};
  refresh();
  assert.equal(button.dataset.feed,'快照');
  assert.equal(pct.textContent,'+25.00%');
  assert.match(el('quote').innerHTML,/快照 11:01.*\+25\.00%/);
  tick=null;refresh();
  assert.equal(button.dataset.feed,'收盘');
  assert.equal(pct.textContent,'+20.00%');
  assert.match(el('quote').innerHTML,/\+20\.00%/);
  assert.deepEqual(errors,[]);
});

test('a late stock ledger cannot briefly aggregate preview dates or restore the wrong symbol after switching',async()=>{
  const {ready,run,cycle,settle,minutes,errors}=trailFixture();
  await ready();
  run(`const previousFetch=fetch;let release;
    fetch=async(url,options)=>{
      const response=await previousFetch(url,options);
      if(!release&&url.startsWith('/api/actions?')&&url.endsWith('QA000'))
        return {...response,json:()=>new Promise(done=>{release=()=>done(response.json())})};
      return response;
    };
    cache.get(selected).ledger=null`);
  const loading=cycle('week');
  await settle();
  assert.equal(run('typeof release'),'function');
  assert.equal(run('chart.rows.at(-1)[0]'),'2026-11-27');
  assert.equal(run('chart.rows.at(-1)[5]'),200);
  await run("select('s:QA001',false)");
  await cycle('day');
  run('release()');await loading;await settle();
  assert.equal(run('chart.item.id'),'s:QA001');
  assert.equal(run('chart.rows.length'),2);
  assert.equal(minutes.t.id,'s:QA001');
  assert.equal(minutes.bars.length,2);
  await run("select('s:QA000',false)");
  assert.equal(run('chart.rows.length'),4);
  assert.equal(run('chart.previousClose(2)'),null);
  assert.equal(run('chart.item.pct'),10);
  assert.deepEqual(errors,[]);
});

test('rejected trail or mixed scripts leave the last good loaded catalog and chart untouched',async()=>{
  for(const missing of ['hours','chart','sessions','quotes','day']){
    const {ready,run,state}=trailFixture();
    await ready();
    run('const oldChart=chart.item,oldCoverage=window.closingCoverage');
    state.revision='bad';
    if(missing==='hours')run('hours=null');
    if(missing==='chart')run('chart.isPreviewBar=undefined');
    if(missing==='sessions')run('delete window.marketSessions.previewDay');
    if(missing==='quotes')run('delete view.closingSeries');
    if(missing==='day')state.preview.trail[0].day='2026-11-28';
    await assert.rejects(run('refreshCatalog()'),/收盘预览/);
    assert.equal(run('chart.item===oldChart&&byId.get(selected)===oldChart&&window.closingCoverage===oldCoverage'),true);
    assert.equal(run('catalogRevision'),'current');
    assert.equal(run('chart.rows.length'),4);
  }
});

test('a malformed catalog is atomic and a single bad comparison cannot strand a cross-year preview',async()=>{
  const {ready,run,state,el,errors,settle}=trailFixture({days:['2026-12-29','2026-12-30','2026-12-31','2027-01-04']});
  const a='s:QA000',b='s:QA001',next=state.preview,first=next.trail[0];
  const single={...next,...first,pendingAdjustments:{[a]:['IDQA000',[[first.day,'split']]]},
    isolatedCloses:{[b]:['IDQA001',first.day,5.04,'tencent_close']}};
  delete single.trail;delete single.moves;
  delete next.rows[b];delete next.moves[b];
  next.version++;
  next.isolatedCloses={[b]:['IDQA001',next.day,5.31,'tencent_close']};
  run(`account.list=k=>k==='watch'?['s:QA000','s:QA001']:[];
    const current=fetch;let fault='',full=false;
    fetch=async url=>{
      const response=await current(url);
      return {...response,json:async()=>{
        const body=await response.json(),day='2027-01-04';
        if(full){
          if(url==='/api/instruments'){
            body.asof=day;
            for(const item of body.items)Object.assign(item,{last:day,count:4,close:15});
          }
          if(url==='/api/quotes'){
            body.through=day;
            for(const id in body.quotes)body.quotes[id]=[day,15,12,12,''];
            if(fault==='negative')body.quotes['s:QA001'][1]=-1;
          }
          if(url.startsWith('/api/actions?'))Object.assign(body,{through:day,count:4});
          if(url.startsWith('/api/bars?'))body.rows.push(['2026-12-31',12,12,12,12,100,'mock',false],
            [day,15,15,15,15,200,'mock',false]);
          if(url==='/api/update/status')body.day=body.screening.day=day;
        }
        if(url==='/api/instruments'&&fault==='duplicate')body.items.push({...body.items[0]});
        if(url==='/api/quotes'&&fault==='shape')body.quotes=[];
        if(url==='/api/quotes'&&fault==='identity')body.identityRevision='old';
        return body;
      }};
    }`);
  async function changeTo(preview,revision){
    Object.assign(state,{preview,revision,stale:!!preview,status:!preview,overdue:preview?'market':null});
    await run('marketSync.check()');await settle();
  }
  Object.assign(state,{preview:null,overdue:null,stale:false,status:true});
  await ready();
  await changeTo(single,'single');
  assert.match(el('barStamp').textContent,/12\/31 待复权/);
  await run("select('s:QA001',false)");
  el('eventsOpen').click();
  assert.match(el('actionBody').innerHTML,/2026-12-31 · 仅收盘 5\.04/);
  run("query.value='QA';renderResults();$('dropdown').hidden=false");
  run('const oldCoverage=window.closingCoverage,oldChart=chart.item,entry=cache.get(selected)');
  for(const fault of ['duplicate','shape','identity']){
    run("fault='"+fault+"'");
    await changeTo(next,'next');
    assert.equal(run('catalogRevision'),'single');
    assert.equal(run('window.asof'),first.day);
    assert.equal(run('window.closingCoverage===oldCoverage&&cache.get(selected)===entry&&chart.item===oldChart&&byId.get(selected)===oldChart'),true);
    assert.equal(run("byId.get('s:QA000').pendingAdjustments[0][0]"),first.day);
  }
  run("fault=''");
  await changeTo(next,'next');
  assert.equal(run('window.asof'),next.day);
  assert.match(el('actionBody').innerHTML,/2027-01-04 · 仅收盘 5\.31/);
  assert.doesNotMatch(el('actionBody').innerHTML,/最近成交|5\.04|待复权/);
  assert.match(el('instruments').innerHTML,/277\.20.*\+10\.00%/);
  run("full=true;fault='negative'");
  state.version=6;
  await changeTo(null,'full');
  assert.equal(run('catalogRevision'),'full');
  assert.equal(run('window.closingCoverage'),null);
  assert.equal(run('byId.size'),3);
  assert.equal(run("byId.get('s:QA000').pendingAdjustments"),undefined);
  assert.equal(run('chart.item===byId.get(selected)&&chart.rows.length===4'),true);
  assert.match(el('quote').innerHTML,/15\.00.*成交量/);
  assert.match(el('quote').title,/报价基准有误/);
  assert.doesNotMatch(el('quote').innerHTML,/%/);
  for(const part of ['instruments','results']){
    assert.match(el(part).innerHTML,/QA000.*15\.00.*\+25\.00%.*QA001.*15\.00.*—/);
    assert.doesNotMatch(el(part).innerHTML,/仅收盘|待复权|5\.31|\+10\.00%/);
  }
  run("fault=''");
  await changeTo(null,'repaired');
  assert.match(el('quote').innerHTML,/\+25\.00%/);
  assert.doesNotMatch(el('actionBody').innerHTML,/仅收盘|报价基准有误|待复权/);
  assert.deepEqual(errors,[]);
});

test('a missing pair or a malformed quote never borrows the previous catalog change',async()=>{
  for(const [pair,note] of [[null,'缺少比较基准'],[{},'报价基准有误'],[['2026-11-27',97,10,10,''],'报价基准有误'],
    [['2026-11-25',10,9,9,''],'报价基准有误'],
    [['2026-11-27',null,null,null,''],'报价基准有误'],
    [['2027-01-01',12,10,10,''],'报价基准有误']]){
    const {ready,run,state,el,errors}=previewFixture(),p=state.preview,id='s:QA000';
    p.moves={[id]:['IDQA000',12,12,14,2,16.667,1]};
    run(`const prior=fetch,pair=${JSON.stringify(pair)};
      fetch=async url=>{
        const response=await prior(url);
        if(url!=='/api/quotes')return response;
        const body=await response.json();
        if(pair===null)delete body.quotes['s:QA000'];
        else body.quotes['s:QA000']=pair;
        return {...response,json:()=>body};
      }`);
    await ready();
    assert.equal(run('window.closingCoverage.moves'),0);
    assert.equal(run('chart.rows.length'),3);
    assert.equal(run('chart.item.close'),14);
    assert.equal(run('chart.item.pct'),null);
    assert.equal(run('chart.item.confirmed.close'),12);
    assert.equal(run('chart.item.confirmed.pct'),null);
    assert.equal(run("byId.get('s:QA001').pct"),20);
    assert.ok(el('quote').title.includes(note));
    assert.doesNotMatch(el('quote').innerHTML,/%|待复权|97\.00/);
    run('chart.describe({active:2,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
    assert.doesNotMatch(el('hover').innerHTML,/16\.67%|20\.00%/);
    el('basis').value='source';await el('basis').onchange();
    assert.match(el('quote').innerHTML,/12\.00.*成交量/);
    assert.doesNotMatch(el('quote').innerHTML,/%|待复权/);
    assert.deepEqual(errors,[]);
  }
});

test('a catalog close cannot replace a missing traded pair until the matching source bars are checked',async()=>{
  const {ready,run,state,el,errors}=publishedFixture();
  run(`const verified=fetch;
    fetch=async url=>{
      const response=await verified(url);
      if(url!=='/api/quotes')return response;
      const body=await response.json();delete body.quotes['s:QA001'];
      return {...response,json:()=>body};
    }`);
  await ready();
  assert.equal(run("byId.get('s:QA001').close"),null);
  run("query.value='QA001';renderResults();$('dropdown').hidden=false");
  assert.match(el('results').innerHTML,/缺少比较基准/);
  assert.doesNotMatch(el('results').innerHTML,/未核|待核|待复权|有误|12\.00|20\.00%/);
  state.bars={rows:[['2026-11-25',10,10,10,10,100,'mock',false],['2026-11-27',12,12,12,12,0,'mock',true]]};
  await run("select('s:QA001',false,true)");
  assert.equal(run('chart.item.quoteDay'),'2026-11-25');
  assert.equal(run('chart.item.close'),10);
  assert.equal(run('chart.item.pct'),null);
  assert.match(el('results').innerHTML,/2026-11-25.*10\.00/);
  assert.doesNotMatch(el('quote').innerHTML,/12\.00|20\.00%/);
  assert.deepEqual(errors,[]);
  Object.assign(state,{revision:'new',bars:{securityId:'former'}});
  await run('marketSync.check()');
  assert.equal(run('chart.item'),null);
  assert.equal(run("byId.get('s:QA001').close"),null);
  assert.equal(run("byId.get('s:QA000').pct"),20);
  assert.match(errors[0],/日线与证券/);
  state.bars={};
  await run('marketSync.check()');
  assert.equal(run('chart.item.close'),12);
  assert.equal(run('chart.item.pct'),null);
});

test('a failed next-day preview retains the last loaded date, counts, gaps and timestamps until recovery',async()=>{
  const {ready,run,state,el}=trailFixture(),next=state.preview;
  const first=next.trail[0];
  state.preview={day:first.day,baseDay:next.baseDay,baseVersion:1,baseIdentity:'issuer',version:2,
    stocks:1,indices:1,rows:first.rows,checked:1796074500,coverage:{missingSymbols:['s:QA001']}};
  next.checked=1796160900;
  next.coverage={haltedSymbols:['s:QA001']};
  await ready();
  const checked=el('lastCheck').textContent;
  assert.equal(el('updated').dateTime,first.day);
  assert.equal(el('gapRows').dataset.ids,'s:QA001');
  state.revision='new';state.preview=next;
  run("const firstFetch=fetch;fetch=url=>url==='/api/close-preview'?Promise.reject(Error('network')):firstFetch(url)");
  for(const broken of ['network','calendar']){
    if(broken==='calendar')run('fetch=firstFetch; const validHours=hours; hours=hours.slice(0,-1)');
    await run('marketSync.check()');
    assert.equal(run('window.asof'),first.day);
    assert.equal(run('catalogRevision'),'current');
    assert.equal(el('updated').dateTime,first.day);
    assert.equal(el('updated').textContent,'11-30 · 离线');
    assert.equal(el('targetDay').textContent,first.day+' 美东');
    assert.equal(el('barStamp').textContent,'11/30 离线');
    assert.equal(el('lastCheck').textContent,checked);
    assert.equal(el('gapRows').dataset.ids,'s:QA001');
    assert.equal(el('syncHalts').hidden,true);
    assert.equal(el('screenSave').disabled,true);
  }
  run('hours=validHours');
  await run('marketSync.check()');
  assert.equal(el('updated').textContent,'12-01 美东 · 收盘预览');
  assert.notEqual(el('lastCheck').textContent,checked);
  assert.equal(el('syncGaps').hidden,true);
  assert.equal(el('haltRows').dataset.ids,'s:QA001');
  assert.equal(run('window.asof'),next.day);
  assert.equal(run('catalogRevision'),'new');
});

test('stale screening expires immediately while a pending close cannot announce itself before validation',async()=>{
  const {ready,run,state,el,settle}=previewFixture();
  const next={...state};
  Object.assign(state,{preview:null,status:true,overdue:null,stale:false});
  await ready();
  el('screenOpen').click();await settle();
  assert.equal(el('screenSave').disabled,false);
  assert.equal(el('syncPicks').dataset.final,'true');
  Object.assign(state,next,{revision:'new',paused:true});
  const pending=run('marketSync.check()');await settle();
  assert.equal(el('screenSave').disabled,true);
  assert.equal(run('screenBadges.size'),0);
  assert.equal(el('syncPicks').dataset.final,'false');
  assert.match(el('syncPicks').textContent,/过期/);
  assert.equal(el('updated').dateTime,'2026-11-27');
  assert.equal(el('syncStocks').textContent,'2 / 2');
  state.paused=false;state.resume();await pending;
  assert.equal(el('updated').dateTime,'2026-11-30');
  assert.equal(el('syncStocks').textContent,'1 可预览');
  assert.equal(el('screenSave').disabled,true);
});

test('a change in publication or preview deadline between status and catalog waits for a matching pair',async()=>{
  for(const mismatch of ['revision','day','version','withdrawn']){
    const {ready,run,state,el}=previewFixture(),next=state.preview;
    state.preview=null;
    await ready();
    state.preview=next;state.revision='new';
    run(`const before=fetch,mismatch='${mismatch}';
      fetch=async url=>{
        const response=await before(url);
        if(url!=='/api/update/status')return response;
        const status=await response.json();
        if(mismatch==='revision')status.cloud.revision='other';
        if(mismatch==='day')status.day='2026-11-25';
        if(mismatch==='version')status.preview={...status.preview,version:2};
        if(mismatch==='withdrawn')delete status.preview;
        return {...response,json:()=>status};
      }`);
    await run('marketSync.check()');
    assert.equal(el('updated').textContent,'11-27 · 离线',mismatch);
    assert.equal(run('catalogRevision'),'current');
    assert.equal(run('chart.rows.length'),2);
    assert.equal(el('screenSave').disabled,true);
    await run('fetch=before;marketSync.check()');
    assert.equal(el('updated').textContent,'11-30 美东 · 收盘预览');
    assert.equal(run('chart.rows.length'),3);
  }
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

test('daily reasons belong to one publication, never to the previous chart or a later preview',async()=>{
  const {ready,el,run,state,errors}=previewFixture();
  const packet=state.preview;
  packet.moves={'s:QA000':['IDQA000',12,12,14,2,16.667,1]};
  packet.coverage={
    missingSymbols:['s:ERR','s:UNKNOWN','s:TRADE','s:WAIT'],
    gapReasons:{positive:['s:TRADE'],unavailable:['s:ERR'],unanswered:['s:UNKNOWN'],identity:['s:WAIT']},
    haltedSymbols:['s:HALT'],emptySymbols:['s:NONE'],
    review:{priorCloseOnly:['s:OTHER'],conflicts:['s:DISPUTE']}
  };
  await ready();
  const update={day:packet.baseDay,cloud:{revision:run('catalogRevision')},overdue:'market',
    stocks:1,stockTotal:2,indices:0,indexTotal:0,
    preview:{day:packet.day,stocks:1,indices:0,step:2},missingSymbols:['s:PREVIOUS'],
    gapReasons:{unanswered:['s:PREVIOUS']},review:{priorCloseOnly:['s:QA000']}};
  const render=()=>run('updatePanel.render('+JSON.stringify(update)+')');
  render();
  assert.match(el('syncNote').textContent,/1 只股票已核对 Nasdaq 涨跌/);
  assert.match(el('gapTitle').textContent,/暂无完整日线 · 4 个标的/);
  assert.match(el('syncHint').textContent,/缺项按计划复查/);
  assert.equal(el('gapGroups').hidden,false);
  const parts=el('gapGroups').children;
  assert.equal(parts.length,4);
  assert.match(parts[0].children[0].textContent,/数据源请求失败或受限/);
  assert.deepEqual(parts.map(e=>e.children[1].children[0].textContent),['ERR','TRADE','WAIT','UNKNOWN']);
  assert.equal(el('emptyRows').dataset.ids,'s:NONE');
  assert.equal(el('haltRows').dataset.ids,'s:HALT');
  assert.equal(el('conflictRows').dataset.ids,'s:DISPUTE');
  assert.equal(el('priorCloseRows').dataset.ids,'s:OTHER');
  assert.equal(run('conflicts.size'),0);
  assert.equal(run('priorCloseOnly(chart.item)'),false);
  update.cloud.revision='not-the-current-publication';
  render();
  assert.equal(el('syncGaps').hidden,true);
  assert.equal(el('gapGroups').children.length,0);
  assert.equal(el('emptyRows').dataset.ids,'');
  assert.equal(el('priorCloseRows').dataset.ids,'');
  assert.doesNotMatch(el('syncNote').textContent,/已核对 Nasdaq 涨跌/);
  delete update.preview;
  render();
  assert.equal(el('gapGroups').hidden,false);
  assert.equal(el('gapGroups').children[0].children[1].children[0].textContent,'PREVIOUS');
  update.gapReasons={unanswered:['s:OTHER']};
  render();
  assert.equal(el('gapGroups').hidden,true);
  assert.equal(el('gapRows').dataset.ids,'s:PREVIOUS');
  assert.equal(el('gapRows').hidden,false);
  assert.deepEqual(errors,[]);
});

test('rejected quotes, unsupported codes and unconfirmed zeros stay distinct from proven conflicts',async()=>{
  const {ready,el,run,state}=previewFixture();
  state.preview.coverage={
    missingSymbols:['s:CHECK','s:CODE','s:ZERO','s:PRICE'],
    gapReasons:{rejected:['s:CHECK','s:CHECK'],unsupported:['s:CODE'],zero:['s:ZERO'],
      conflict:['s:PRICE'],positive:[],pending:['s:RESOLVED']}
  };
  await ready();
  const groups=()=>Object.fromEntries(el('gapGroups').children.map(section=>[
    section.children[0].textContent,section.children[1].children.map(button=>button.textContent)]));
  assert.deepEqual(groups(),{
    '报价或代码未通过校验，待复查 · 1':['CHECK'],
    '腾讯常规日线不支持此代码 · 1':['CODE'],
    '零量记录待核，未确认无成交 · 1':['ZERO'],
    '价量、代码或零成交记录有分歧 · 1':['PRICE']
  });
  assert.equal(el('syncEmpty').hidden,true);
  assert.equal(el('gapRows').hidden,true);
  const old={day:state.preview.baseDay,stocks:1,stockTotal:2,indices:0,indexTotal:0,
    missingSymbols:['s:OLD'],gapReasons:{invalid:['s:OLD']}};
  const render=()=>run('updatePanel.render('+JSON.stringify(old)+')');
  render();
  assert.deepEqual(groups(),{'报价或日线字段待核 · 1':['OLD']});
  delete old.gapReasons;
  render();
  assert.equal(el('gapGroups').hidden,true);
  assert.deepEqual(groups(),{});
  assert.equal(el('gapRows').dataset.ids,'s:OLD');
  old.missingSymbols=[];
  render();
  assert.equal(el('syncGaps').hidden,true);
});

test('CTA volume with prior close is distinct from gaps, conflicts, halts and empty sessions',async()=>{
  for(const f of [fixture(),publishedFixture()]){
    const {ready,el,run}=f;
    await ready();
    const day=run('window.asof'),version=run('chart.source.version');
    const update={day,version,identityRevision:'issuer',stocks:1,stockTotal:4,indices:0,indexTotal:0,
      missingSymbols:['s:MISSING'],emptySymbols:['s:EMPTY'],haltedSymbols:['s:HALT'],
      review:{conflicts:['s:QA000'],priorCloseOnly:['s:QA000','s:MISSING','s:QA000']}};
    if(run('publishedTerminal'))update.cloud={revision:run('chart.source.cloudRevision')};
    const render=u=>run('updatePanel.render('+JSON.stringify(u)+')');
    const hover=i=>run('chart.describe({active:'+i+',enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String})');
    el('eventsOpen').click();
    assert.match(el('actionBody').innerHTML,/最近成交/);
    render(update);
    assert.match(el('actionBody').innerHTML,/CTA 仅有前收/);
    assert.equal(el('syncPriorClose').hidden,false);
    assert.match(el('priorCloseTitle').textContent,/有成交量.*CTA.*前收.*2 个/);
    assert.deepEqual(el('priorCloseRows').children.map(e=>[e.textContent,e.disabled]),[['QA000',false],['MISSING',true]]);
    el('updateMenu').querySelectorAll=q=>q==='.gapRows button'?el('priorCloseRows').children:[];
    run("document.hidden=true;byId.set('s:MISSING',{name:'New listing'});window.dispatchEvent(new CustomEvent('market-ready'));document.hidden=false");
    assert.equal(el('priorCloseRows').children[1].disabled,false);
    assert.equal(el('priorCloseRows').children[1].title,'New listing');
    for(const [part,ids] of [['gap','s:MISSING'],['conflict',''],['empty','s:EMPTY'],['halt','s:HALT']])
      assert.equal(el(part+'Rows').dataset.ids,ids);
    assert.equal(el('syncConflicts').hidden,true);
    assert.equal(run("conflicts.has('s:QA000')"),true);
    render({...update,review:{...update.review,conflicts:['s:QA000','s:QA001','s:QA001']}});
    assert.equal(el('conflictRows').dataset.ids,'s:QA001');
    assert.match(el('conflictTitle').textContent,/日线价量待核查 · 1 个标的/);
    render(update);
    run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:140,H:450,W:320,cursor:false,fmt:String})');
    assert.match(el('flags').textContent,/CTA 仅有前收/);
    hover(1);
    assert.match(el('hover').innerHTML,/CTA 仅有前收，不能当作当日成交价/);
    assert.doesNotMatch(el('hover').innerHTML,/20\.00%/);
    assert.doesNotMatch(el('flags').textContent,/价量冲突/);
    assert.match(run('chart.conflictWarning'),/暂无当日综合价/);
    assert.match(el('actionBody').innerHTML,/源行情记录.*CTA 仅有前收，不能当作当日成交价/);
    assert.doesNotMatch(el('actionBody').innerHTML,/最近成交/);
    hover(0);
    assert.doesNotMatch(el('hover').innerHTML,/CTA/);
    for(const override of [{version:version+1},{cloud:{revision:'other'}},{identityRevision:'other'},{day:'2026-11-25'},
      {review:{}},{preview:{day:'2026-11-30',stocks:1,indices:0}}]){
      render(update);hover(1);
      assert.match(el('hover').innerHTML,/CTA/);
      render({...update,...override});hover(1);
      assert.doesNotMatch(el('hover').innerHTML,/CTA/);
      assert.doesNotMatch(el('actionBody').innerHTML,/CTA/);
    }
    assert.equal(el('syncPriorClose').hidden,true);
    assert.equal(el('priorCloseRows').dataset.ids,'');
    render({...update,review:{conflicts:['s:QA000']}});
    await run('document.hidden=true;refreshCatalog()');
    assert.equal(run("conflicts.has('s:QA000')"),true);
    assert.match(run('chart.conflictWarning'),/日线价量冲突/);
    render(update);
    f.state.issues={QA000:'replacement'};
    f.state.version++;
    if(update.cloud)f.state.revision='next';
    await run('document.hidden=true;refreshCatalog()');
    assert.equal(run('chart.item'),null);
    assert.equal(el('actionDlg').open,false);
    await run("select('s:QA000',false)");
    el('eventsOpen').click();
    assert.doesNotMatch(el('actionBody').innerHTML,/CTA/);
    assert.equal(run('conflicts.size'),0);
    assert.equal(run('chart.conflictWarning'),'');
    const next={...update,version:f.state.version,cloud:update.cloud&&{revision:'next'}};
    for(const override of [{identityRevision:'different'},{volumeRevision:999},{version:version-1},
      {priorRevision:'different'},{cloud:{revision:'different'}},{day:'2026-10-15'}]){
      render({...next,...override});
      assert.equal(run('conflicts.size'),0);
      assert.equal(run('chart.conflictWarning'),'');
    }
    assert.doesNotMatch(run('chart.dailyNote(1)'),/CTA/);
    render({...next,review:{conflicts:['s:QA000']}});
    assert.match(run('chart.conflictWarning'),/日线价量冲突/);
    render(next);
    assert.match(run('chart.dailyNote(1)'),/CTA/);
    assert.match(el('actionBody').innerHTML,/CTA/);
  }
});

test('local bars from a newer correction refresh the catalog even when the price sequence is unchanged',async()=>{
  const {ready,state,run,log}=fixture(2);
  state.volumeRevision=0;
  state.bars={volumeRevision:0};
  await ready();
  state.volumeRevision=1;
  state.bars={volumeRevision:1,rows:[['2026-11-25',10,10,10,10,100,'mock',false],
    ['2026-11-27',12,13,11,12,150,'mock',false]]};
  await run("select('s:QA001',false)");
  assert.equal(log.filter(x=>x==='/api/instruments').length,2);
  assert.equal(run('catalogVersion'),1);
  assert.equal(run('volumeRevision'),1);
  assert.equal(run('chart.source.volumeRevision'),1);
  assert.equal(run('chart.rows.at(-1).slice(1,6).join()'),'12,13,11,12,150');
  assert.equal(run('cache.size'),1);
});

test('stale local bars fail after one catalog retry and recover on a matching poll',async()=>{
  const {ready,state,run,log,el}=fixture(2);
  state.volumeRevision=1;
  await ready(); // Old servers can omit the revision on /bars.
  state.bars={volumeRevision:0};
  await run("select('s:QA001',false)");
  assert.equal(log.filter(x=>x==='/api/instruments').length,2);
  assert.equal(run('chartPending'),'s:QA001');
  assert.equal(run('cache.has(selected)'),false);
  assert.equal(el('notice').hidden,false);
  state.bars.volumeRevision=1;
  await run('marketSync.check()');
  assert.equal(run('chartPending'),'');
  assert.equal(run('chart.source.volumeRevision'),1);
  assert.equal(el('notice').hidden,true);
});

test('complete and ledger-only cache hits cannot reuse another local bar revision',async()=>{
  const {ready,state,run,log}=fixture();
  state.volumeRevision=2;
  state.bars={volumeRevision:2};
  await ready();
  const reads=()=>log.filter(x=>x.startsWith('/api/bars?')).length;
  await run('select(selected,false)');
  assert.equal(reads(),1);
  for(const missingLedger of [false,true]){
    const before=reads();
    run('cache.get(selected).reply={...cache.get(selected).reply,volumeRevision:1}');
    if(missingLedger)run('cache.get(selected).ledger=null');
    await run('select(selected,false)');
    assert.equal(reads(),before+1);
    assert.equal(run('chart.source.volumeRevision'),2);
  }
});

test('a delayed local status cannot restore cached picks across an OHLCV correction',async()=>{
  for(const chartFirst of [true,false]){
    const {ready,state,run,el,settle}=fixture(2);
    state.volumeRevision=0;
    state.bars={volumeRevision:0};
    await ready();
    el('screenOpen').click();
    await settle();
    assert.equal(run('screenBadges.size'),2);
    assert.equal(el('screenSave').disabled,false);
    run(`const originalFetch=fetch;let releaseStatus;
      fetch=async(url,opts)=>{
        const reply=await originalFetch(url,opts);
        if(url!=='/api/update/status')return reply;
        fetch=originalFetch;
        const older=await reply.json();
        return new Promise(done=>{releaseStatus=()=>done({...reply,json:()=>older})});
      }`);
    // The old status can arrive either after a symbol switch loaded a new
    // catalog or just before its own catalog request sees the next revision.
    if(!chartFirst)state.volumeRevision=1;
    const check=run('marketSync.check()');
    await settle();
    state.volumeRevision++;
    state.generation++;
    state.stale=true;
    state.bars={volumeRevision:state.volumeRevision,rows:[['2026-11-25',10,10,10,10,100,'mock',false],
      ['2026-11-27',12,13,11,12,150,'mock',false]]};
    if(chartFirst){
      await run("select('s:QA001',false)");
      await settle();
      assert.equal(run('chart.rows.at(-1)[5]'),150);
      assert.equal(el('screenSave').disabled,true);
    }
    run('releaseStatus()');
    await check;
    await settle();
    assert.equal(el('screenSave').disabled,true);
    assert.equal(run('screenBadges.size'),0);
    state.stale=false;
    state.changes={QA000:{volume:150},QA001:{volume:150}};
    await run('marketSync.check()');
    await settle();
    assert.equal(run('chart.source.volumeRevision'),state.volumeRevision);
    assert.equal(run('screenBadges.size'),2);
    assert.equal(el('screenSave').disabled,false);
  }
});

test('a volume-only update invalidates bars exactly once and reports verified changes',async()=>{
  const {ready,el,state,run,log}=publishedFixture();
  await ready();
  const catalogs=()=>log.filter(x=>x==='/api/instruments').length;
  const count=catalogs();
  state.volumeRevision=17;
  state.bars={volumeRevision:0}; // The cloud response is bound by the manifest revision.
  state.audit={market:'ready',compared:120,volumeConfirmed:17};
  state.stages=[{name:'交叉核验',at:1700000000}];
  await run('marketSync.check()');
  assert.equal(catalogs(),count+1);
  assert.equal(run('volumeRevision'),17);
  assert.equal(run('chartPending'),'');
  assert.equal(run('chart.source.cloudRevision'),state.revision);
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
    [.827,.8,'+0.0270','+3.38%','up'],
    [.453,.48,'-0.0270','-5.63%','down'],
    [1.605,1.6,'+0.01','+0.31%','up'],
    [1.6,1.605,'-0.01','-0.31%','down'],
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

test('search and CSV explicitly describe the active scope after group and market cap changes',async()=>{
  const {el,state,ready,settle}=fixture(82);
  state.changes={QA000:{status:'review',hits:[],issues:['缺当日日线']}};
  await ready();el('screenOpen').click();await settle();
  const group=value=>el('screenGroups').onclick({target:{closest:()=>({dataset:{group:value}})}});
  group('review');
  assert.match(el('screenSave').title,/待核查.*1 只/);
  el('screenFind').value='QA';el('screenFind').oninput();
  assert.equal(el('screenScope').hidden,false);
  assert.match(el('screenScope').textContent,/搜索.*导出.*股票池.*82 只/);
  assert.match(el('screenSave')['aria-label'],/股票池.*82 只/);
  el('screenCapMin').value='100';el('screenCapMin').oninput();
  group('review');el('screenFind').value='QA00';el('screenFind').oninput();
  assert.match(el('screenScope').textContent,/待核查.*市值.*1 只/);
  el('screenFind').value='';el('screenFind').oninput();
  assert.equal(el('screenScope').hidden,true);
});

test('搜索和排序复用整组统计，单强和市值范围变化重新统计交叉原因',async()=>{
  const {run,el,state,ready,settle}=fixture(120);
  state.review={comparable:true,priorDay:'2026-11-25',items:{},departed:[]};
  state.changes={
    QA000:{status:'review',hits:[],issues:['历史不足','缺当日日线']},
    QA001:{status:'review',hits:[],issues:['历史不足']}
  };
  run("Option=class{constructor(text,value){this.text=text;this.value=value}}");
  await ready();el('screenOpen').click();await settle();
  run("let checks=0;const oldMatch=reviewMatch;reviewMatch=(...a)=>{checks++;return oldMatch(...a)}");
  el('screenFind').value='QA001';el('screenFind').oninput();
  assert.equal(el('screenCount').textContent,'共 1 只');
  assert.equal(run('checks'),0);
  el('screenGroups').onclick({target:{closest:()=>({dataset:{group:'review'}})}});
  const choice=el('screenReason'),label=id=>choice.children.find(option=>option.value===id)?.text;
  assert.equal(label('history'),'历史过短 · 2');
  assert.equal(label('gaps'),'缺交易日或成交量 · 1');
  const options=choice.children;
  el('screenCols').onclick({target:{closest:()=>({dataset:{sort:'close'}})}});
  assert.equal(choice.children,options);
  assert.equal(run('checks'),0);
  assert.match(el('screenGroupButtons').innerHTML,/强势股 <b>59</);
  el('screenOnlySingle').onchange({target:{checked:false}});
  assert.match(el('screenGroupButtons').innerHTML,/强势股 <b>118</);
  el('screenCapMin').value='101';el('screenCapMin').oninput();
  assert.equal(label('history'),'历史过短 · 1');
  assert.equal(label('gaps'),undefined);
  assert.match(el('screenSave').title,/待核查.*1 只/);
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

test('CTA-only prior close is blank on screen and in CSV while preserving traded volume and unrelated prices',async()=>{
  const {el,state,ready,run,settle}=fixture(2);
  const pending={status:'review',hits:[],marketCap:null};
  state.history={priorDays:1,priorCloseOnly:['QA000'],missingDaily:[]};
  state.changes={
    QA000:{...pending,close:987,volume:194,issues:['CTA 有成交量，综合收盘价沿用 2026-11-25，无当日综合高低价']},
    QA001:{...pending,close:45,volume:402,issues:['有效成交历史不足 279 根']}
  };
  state.comparison={meta:{title:'QA',drawdownMode:'tdx',rules:[],branches:{}},
    changes:{},counts:{review:2},added:[],removed:[]};
  await ready();el('screenOpen').click();await settle();
  el('screenGroups').onclick({target:{closest:()=>({dataset:{group:'review'}})}});
  assert.doesNotMatch(el('screenList').innerHTML,/987\.00/);
  assert.match(el('screenList').innerHTML,/CTA.*45\.00/);
  assert.match(el('screenDetail').innerHTML,/收盘价<\/small><strong>—<\/strong>.*成交量<\/small><strong>0\.0194万/);
  assert.match(el('screenDetail').innerHTML,/CTA 仅有前收，当日收盘价不参与选股/);
  el('screenReason').value='prior';el('screenReason').onchange();
  assert.match(el('screenSave').title,/仅有前收 · 1 只/);
  assert.match(el('screenList').innerHTML,/QA000/);
  assert.doesNotMatch(el('screenList').innerHTML,/QA001/);
  el('screenReason').value='';el('screenReason').onchange();
  el('screenCompare').click();
  assert.match(el('screenSub').textContent,/仅对照/);
  assert.doesNotMatch(el('screenList').innerHTML,/987\.00/);
  el('screenCompare').click();
  el('screenCols').onclick({target:{closest:()=>({dataset:{sort:'close'}})}});
  assert.ok(el('screenList').innerHTML.indexOf('QA001')<el('screenList').innerHTML.indexOf('QA000'));
  run(`let output;const URL={createObjectURL:parts=>{output=parts.join('');return 'memory'}};
    const Blob=class{constructor(parts){return parts}};
    document.createElement=()=>({click(){}})`);
  el('screenSave').click();
  const lines=run('output').split('\r\n').slice(1).map(line=>line.slice(1,-1).split('","'));
  assert.deepEqual(lines.map(r=>[r[1],r[4],r[10]]),[['QA001','45','0.0402'],['QA000','','0.0194']]);
});

test('the prior-close filter never invents a conflict or hides independent price, volume or history issues',async()=>{
  const {el,state,ready,run,settle}=fixture(5);
  run('Option=class{constructor(text,value){this.text=text;this.value=value}}');
  state.preliminary=true;
  state.history={priorDays:0,priorCloseOnly:['QA000','QA001','QA002','QA003'],missingDaily:['QA003']};
  const pending={status:'review',hits:[],marketCap:null};
  const note='CTA 有成交量，综合收盘价沿用 2026-11-25，无当日综合高低价';
  state.changes={
    QA000:{...pending,issues:[note,'有效成交历史不足 279 根']},
    QA001:{...pending,issues:['日文件与本地最高价不符 / '+note]},
    QA002:{...pending,issues:[note,'Nasdaq 与本地成交量不符']},
    QA003:{...pending,last:'2026-11-25',issues:['缺当日日线',note]},
    QA004:{...pending,issues:['两源收盘价不符']}
  };
  await ready();el('screenOpen').click();await settle();
  el('screenGroups').onclick({target:{closest:()=>({dataset:{group:'review'}})}});
  const choice=el('screenReason');
  const label=id=>choice.children.find(option=>option.value===id)?.text;
  assert.equal(label('prior'),'仅有前收 · 2');
  assert.equal(label('conflict'),'价量冲突 · 3');
  const filter=id=>{
    choice.value=id;choice.onchange();
    return [...new Set(el('screenList').innerHTML.match(/QA\d{3}/g))].sort();
  };
  assert.deepEqual(filter('prior'),['QA000','QA003']);
  assert.deepEqual(filter('conflict'),['QA001','QA002','QA004']);
  assert.match(el('screenDetail').innerHTML,/再核对收盘价和成交量/);
  assert.deepEqual(filter('history'),['QA000']);
  assert.deepEqual(filter('gaps'),['QA003']);
});

test('CTA without a source bar keeps current price, volume and dependent outputs empty in preview and CSV',async()=>{
  const {el,state,ready,run,settle}=fixture(1);
  state.preliminary=true;
  state.waitingFor=['1 只股票待补日线'];
  state.history={priorDays:0,priorCloseOnly:['QA000'],missingDaily:['QA000']};
  state.capMeta={branches:{},rules:[{name:'当量',expr:'VOL'},{name:'前价',expr:'REF(C,1)'},{name:'',expr:'C>0'}]};
  state.changes={QA000:{status:'review',hits:[],last:'2026-11-25',volume:97531,close:38.5,marketCap:null,
    values:[null,38.5,null],issues:['缺当日日线'],rps120:null}};
  await ready();el('screenOpen').click();await settle();
  el('screenGroups').onclick({target:{closest:()=>({dataset:{group:'review'}})}});
  assert.match(el('screenDetail').innerHTML,/CTA 有成交量但仅有前收，缺少当日源日线/);
  assert.match(el('screenDetail').innerHTML,/收盘价<\/small><strong>—<\/strong>.*成交量<\/small><strong>—<\/strong>/);
  assert.match(el('screenDetail').innerHTML,/前价<\/b><span>38\.5<\/span>/);
  run(`let output;const URL={createObjectURL:parts=>{output=parts.join('');return 'memory'}};
    const Blob=class{constructor(parts){return parts}};
    document.createElement=()=>({click(){}})`);
  el('screenSave').click();
  const [head,row]=run('output').split('\r\n').map(line=>line.slice(1,-1).split('","'));
  const cell=name=>row[head.indexOf(name)];
  for(const key of ['收盘价','成交量（万股）','RPS120','当量','技术公式输出'])assert.equal(cell(key),'',key);
  assert.equal(cell('前价'),'38.5');
  assert.equal(cell('状态'),'待核查');
});

test('strict windows are visible and CSV preserves share units, ranks, branch labels and dollar amounts',async()=>{
  const {el,state,ready,run,settle}=fixture(1);
  state.completeWindows=true;
  state.changes={QA000:{volume:12345,marketCap:10000000001,close:12.81,rps50:0,rps120:87.6,rps250:null}};
  await ready();el('screenOpen').click();await settle();
  assert.match(el('screenInfo').textContent,/严格窗口.*待核查/);
  run(`let output;const URL={createObjectURL:parts=>{output=parts.join('');return 'memory'}};
    const Blob=class{constructor(parts){return parts}};
    document.createElement=()=>({click(){}})`);
  el('screenSave').click();
  const [header,row]=run('output').replace(/^\uFEFF/,'').split('\r\n').map(line=>line.slice(1,-1).split('","'));
  assert.equal(row.length,header.length);
  const values=Object.fromEntries(header.map((name,i)=>[name,row[i]]));
  assert.equal(values['证券 ID'],'IDQA000');
  assert.equal(values['收盘价'],'12.81');
  assert.equal(values['成交量（万股）'],'1.2345');
  assert.equal(values['市值（美元）'],'10000000001');
  assert.equal(values['市值（亿美元）'],'100.00000001');
  assert.deepEqual([values.RPS50,values.RPS120,values.RPS250],['0','87.6','']);
  assert.deepEqual([values['状态'],values['路径'],values['技术公式输出']],['入选','双强股','1']);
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

test('目录每批只验证一次重复日期，股票直接按正式基准计算，指数与旧目录保留原价',async()=>{
  const {run,ready,state,errors}=fixture(20);
  state.listings=Object.fromEntries(Array.from({length:20},(_,i)=>['QA'+String(i).padStart(3,'0'),{prev:8}]));
  run(`const read=fetch,dates=[],oldDate=catalogDay,oldChange=priceChange;
    let legacy=false,rawReturns=0;
    catalogDay=d=>{dates.push(d);return oldDate(d)};
    priceChange=(a,b,relative,...args)=>{
      if(relative&&b===8)rawReturns++;
      return oldChange(a,b,relative,...args);
    };
    fetch=async url=>{
      const r=await read(url);
      if(url==='/api/quotes'&&legacy)return {...r,ok:false,status:404};
      if(url!=='/api/instruments')return r;
      return {...r,json:async()=>{
        const x=await r.json();
        if(legacy)delete x.identityRevision;
        x.items.push({...x.items[0],id:'i:QA',category:'index',symbol:'QA',prev:6,securityId:null});
        return x;
      }};
    }`);
  await ready();
  assert.deepEqual(Array.from(run('dates')).sort(),['2026-11-25','2026-11-27']);
  assert.equal(run('rawReturns'),0);
  assert.equal(run("byId.get('i:QA').pct"),100);
  assert.equal(run("byId.get('s:QA008').pct"),20);
  await run('legacy=true;refreshCatalog()');
  assert.equal(run("byId.get('s:QA008').pct"),50);
  assert.equal(run("byId.get('i:QA').pct"),100);
  assert.equal(run("dates.filter(d=>d==='2026-11-25').length"),2);
  assert.deepEqual(errors,[]);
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

test('已不在目录的代码只列历史价，真实的复权异议和同代码重现仍独立处理',async()=>{
  const old='2026-12-28',absent='当期交易所目录未列出';
  const {run,el,ready,state,errors}=listFixture(true,{saved:true,day:'2026-12-31',first:'2026-12-24'});
  state.listings={QA000:{last:old,identityIssue:absent,missingTradeDays:['2026-12-23']}};
  state.actionIssues=[[old,absent]];state.actionBlocked=[];
  run(`const original=fetch;
    fetch=async url=>{
      const reply=await original(url);
      return {...reply,json:async()=>{
        const x=await reply.json();
        if(url==='/api/quotes')x.quotes['s:QA000']=['2026-12-28',12,null,null,'当期交易所目录未列出'];
        if(x.id==='s:QA000'){
          if(x.rows)x.rows[1][0]='2026-12-28';
          else x.missingTradeDays=['2026-12-23'];
        }
        return x;
      }};
    }`);
  await ready();
  run("query.value='QA000';$('dropdown').hidden=false;renderResults();tab='watch';drawList()");
  for(const key of ['results','instruments']){
    assert.match(el(key).innerHTML,/2026-12-28 历史.*12\.00.*目录未列/);
    assert.doesNotMatch(el(key).innerHTML,/身份待核|涨跌待核|待复权|20\.00%|2026-12-31/);
  }
  assert.equal(run('chart.item.pct'),null);
  assert.equal(run('chart.item.identityIssue'),absent);
  assert.equal(el('barStamp').textContent,'12/28 目录未列');
  assert.equal(el('barStamp').classList.contains('pending'),false);
  assert.match(el('quote').title,/历史日线.*2026-12-28.*目录未列出/);
  assert.equal(el('eventsOpen').classList.contains('warn'),false);
  assert.equal(run('chart.actionWarning'),'');
  el('eventsOpen').click();
  const body=el('actionBody');
  assert.equal(body.innerHTML.split(absent).length,2);
  assert.match(body.innerHTML,/历史收盘.*2026-12-28.*12\.00/);
  assert.doesNotMatch(body.innerHTML,/screenWarnings|复权比较基准|最近成交|2026-12-28 · 当期交易所目录/);
  run("addOrRemove('s:QA000')");
  assert.equal(run("watch.includes('s:QA000')"),false);
  run("addOrRemove('s:QA000')");
  assert.equal(run("watch.includes('s:QA000')"),true);
  assert.match(el('toast').textContent,/已加入自选/);
  assert.equal(run("heldReturn({close:12,pct:null,missingTradeDays:['2019-01-02'],quoteNote:'公司行动未就绪'})"),false);
  assert.equal(run("heldReturn({close:12,pct:null,missingTradeDays:['2026-12-23'],quoteNote:'比较区间含缺失日线，涨跌待核'})"),true);
  state.version++;
  const block=[old,'实际股数变化待核实'];
  state.actionIssues=[[old,absent],block];state.actionBlocked=[block];
  await run('marketSync.check()');
  assert.equal(el('eventsOpen').classList.contains('warn'),true);
  assert.match(body.innerHTML,/screenWarnings.*实际股数变化待核实/);
  state.version++;state.actionIssues=[];state.actionBlocked=[];
  state.listings.QA000.identityIssue='代码重新出现，证券身份待核实';
  await run("marketSync.check()");run("renderResults()");
  assert.match(el('results').innerHTML,/身份待核/);
  assert.doesNotMatch(el('results').innerHTML,/目录未列|涨跌待核/);
  assert.equal(el('eventsOpen').classList.contains('warn'),true);
  assert.deepEqual(errors,[]);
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
test('the list and review drawers are mutually exclusive, keep progress and restore keyboard focus',async()=>{
  const {state,el,ready,settle,run,documentListeners}=fixture(4);
  addReview(state);
  run('matchMedia=q=>({matches:q.includes("max-width"),addEventListener(){}})');
  await ready();el('screenOpen').click();await settle();el('screenReview').click();await settle();
  const before=el('reviewProgress').textContent;
  assert.equal(el('reviewPane').hidden,false);
  el('instruments').scrollTop=57;
  for(const dismiss of ['escape','shade']){
    el('showList').click();
    assert.equal(el('reviewPane').hidden,true);
    assert.equal(el('side').classList.contains('shown'),true);
    assert.equal(el('shade').hidden,false);
    assert.equal(run('document.activeElement.id'),'side');
    assert.equal(el('instruments').scrollTop,57);
    if(dismiss==='shade')el('shade').click();
    else documentListeners.keydown({key:'Escape',target:el('side')});
    assert.equal(el('side').classList.contains('shown'),false);
    assert.equal(el('shade').hidden,true);
    assert.equal(run('document.activeElement.id'),'showList');
    el('reviewToggle').click();
    assert.equal(el('reviewPane').hidden,false);
    assert.equal(el('reviewProgress').textContent,before);
  }
  documentListeners.keydown({key:'Escape',target:el('reviewClose')});
  assert.equal(run('document.activeElement.id'),'reviewToggle');
  el('showList').click();el('reviewToggle').click();
  assert.equal(el('reviewPane').hidden,false);
  assert.equal(el('shade').hidden,true);
});
test('corporate action warnings retain an accessible entry point beside the minute tools',async()=>{
  const {state,ready,el}=fixture();
  state.actionIssues=[['2026-11-27','待核实']];
  await ready();
  const styles=readFileSync(join(__dirname,'web','intraday.css'),'utf8');
  assert.doesNotMatch(styles,/#eventsOpen\s*\{\s*display\s*:\s*none/);
  for(const active of [false,true]){
    el('minuteTab').hidden=!active;
    assert.equal(el('adjustTools').hidden,false);
    assert.match(el('eventsOpen')['aria-label'],/除权记录.*待核/);
    el('eventsOpen').click();
    assert.equal(el('actionDlg').open,true);
    assert.match(el('actionBody').innerHTML,/待核实/);
    el('actionDlg').close();
  }
});
test('a delayed or unavailable manifest is not an issue-specific action or a source-price comparison',async()=>{
  const first='2025-12-23',day='2026-12-30';
  for(const reason of ['公司行动清单尚未覆盖当日','尚无公司行动清单','公司行动数据校验失败','缺少公司行动']){
    const {state,ready,run,el,errors}=fixture(2,undefined,false,{first,day});
    const current=reason==='公司行动清单尚未覆盖当日';
    state.stale=true;
    state.actionThrough=current?first:'';
    state.actionIssues=[[day,reason]];
    if(current||reason==='尚无公司行动清单')state.actionBlocked=state.actionIssues;
    state.quotePair=[day,12,current?0.5:null,null,'公司行动未就绪'];
    state.bars={rows:[[first,.5,.5,.5,.5,21,'mock',false],[day,12,12,12,12,100,'mock',false]]};
    await ready();
    const button=el('eventsOpen');
    assert.equal(button.classList.contains('warn'),false);
    assert.equal(button['aria-label'],'除权记录');
    assert.equal(run('chart.actionWarning'),'复权数据未就绪');
    assert.equal(el('basis').value,'source');
    assert.equal(el('basis').disabled,true);
    button.click();
    assert.doesNotMatch(el('actionBody').innerHTML,/screenWarnings|待复权/);
    for(const cycle of ['day','week','month','quarter','year']){
      el('cycles').onclick({target:{closest:()=>({dataset:{cycle}})}});
      assert.equal(run('chart.previousClose(1)'),null);
      assert.match(el('quote').innerHTML,/12\.00/);
      assert.doesNotMatch(el('quote').innerHTML,/%|待复权/);
      run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String})');
      assert.doesNotMatch(el('hover').innerHTML,/2,300\.00%/);
    }
    if(current){
      await run("priceMode='source';select(selected,false,true)");
      assert.equal(run('chart.previousClose(1)'),.5);
      assert.match(el('quote').innerHTML,/2,300\.00%/);
    }
    state.version++;state.actionThrough=day;state.actionIssues=[];state.actionBlocked=[];
    state.events=[[1,20,.05,'split',day,20]];state.quotePair=[day,12,.5,10,''];
    await run("priceMode='forward';marketSync.check()");
    assert.equal(run('chart.previousClose(1)'),10);
    assert.match(el('quote').innerHTML,/\+20\.00%/);
    assert.deepEqual(errors,[]);
  }
});
test('a global ledger delay does not hide a real block, a verified preview or its pending action',async()=>{
  const {state,ready,el,run}=previewFixture();
  const base=state.preview.baseDay,day=state.preview.day;
  state.actionThrough='2026-11-25';
  state.actionIssues=state.actionBlocked=[[base,'公司行动清单尚未覆盖当日'],[base,'本股拆股记录重复']];
  state.quotePair=[base,12,10,null,'公司行动未就绪'];
  state.preview.moves={'s:QA000':['IDQA000',12,12,14,2,16.667,1]};
  await ready();
  const button=el('eventsOpen');
  assert.equal(button.classList.contains('warn'),true);
  button.click();
  assert.match(el('actionBody').innerHTML,/本股拆股记录重复/);
  assert.doesNotMatch(el('actionBody').innerHTML,/公司行动清单尚未覆盖当日/);
  assert.match(el('quote').innerHTML,/\+16\.67%/);
  state.preview.pendingAdjustments={'s:QA000':['IDQA000',[[day,'cash']]]};
  await run('refreshCatalog()');
  assert.match(button['aria-label'],/现金分配待复权/);
  assert.match(el('quote').innerHTML,/\+16\.67%/);
});
test('only explicitly blocked actions warn when the ledger also includes neutral notes',async()=>{
  const {state,ready,el,run,errors}=fixture();
  const note=['2026-11-25','已核对 <源价>'],block=['2026-11-25','股数变化待核实'];
  state.actionIssues=[note];state.actionBlocked=[];
  await ready();
  const button=el('eventsOpen'),body=el('actionBody');
  button.click();
  assert.equal(button.classList.contains('warn'),false);
  assert.equal(button['aria-label'],'除权记录，含备注');
  assert.equal(run('chart.actionWarning'),'');
  assert.match(body.innerHTML,/备注 · 2026-11-25 · 已核对 &lt;源价&gt;/);
  assert.doesNotMatch(body.innerHTML,/screenWarnings|待核|<源价>|没有可展示/);
  state.version++;state.actionIssues=[note,block];state.actionBlocked=[[...block]];
  await run('marketSync.check()');
  assert.equal(button.classList.contains('warn'),true);
  assert.match(button['aria-label'],/含待核事项/);
  assert.equal(run('chart.actionWarning'),'含待核记录');
  assert.match(body.innerHTML,/<div class="screenWarnings">2026-11-25 · 股数变化待核实<\/div>/);
  assert.equal(body.innerHTML.split('股数变化待核实').length,2);
  assert.match(body.innerHTML,/<p>备注 · 2026-11-25 · 已核对 &lt;源价&gt;<\/p>/);
  state.version++;state.actionIssues=[note];state.actionBlocked=[];state.forReview=true;
  await run('marketSync.check()');
  assert.equal(button.classList.contains('warn'),true);
  assert.match(button['aria-label'],/待核/);
  assert.equal(run('chart.actionWarning'),'待核实');
  assert.deepEqual(errors,[]);
});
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

test('切换复盘股票只更新选中行和已看标记，加载和失败时保留列表位置并禁用操作',async()=>{
  const {state,run,el,ready,settle,errors}=fixture(4);addReview(state);
  await ready();el('screenOpen').click();await settle();
  run("tab='screen';drawList();reviewUI.setOpen(true)");
  const list=el('instruments'),badge={hidden:true},prior=el('priorPick'),next=el('nextPick');
  list.querySelector=q=>q==='.listRow.selected .seenPick'?badge:q==='.selected'?next:null;
  list.contains=node=>node===prior||node===next;
  prior.focus();
  list.scrollTop=123;
  run(`let draws=0,renders=0;
    const oldDraw=drawList,oldRender=reviewUI.render;
    drawList=(...a)=>{draws++;return oldDraw(...a)};
    reviewUI.render=(...a)=>{renders++;return oldRender(...a)}`);
  const pick=run("select('s:QA001',true,false,true)");
  assert.equal(el('reviewPin').disabled,true);
  assert.match(el('reviewBody').innerHTML,/QA001/);
  await pick;
  assert.equal(run('draws'),0);
  assert.ok(run('renders')<=2);
  assert.equal(badge.hidden,false);
  assert.equal(el('reviewPin').disabled,false);
  assert.equal(list.scrollTop,123);
  assert.equal(run('document.activeElement.id'),'nextPick');
  state.failBars=true;
  el('reviewSkip').click();await settle();
  assert.equal(badge.hidden,true);
  assert.equal(el('reviewPin').disabled,true);
  assert.equal(el('notice').hidden,false);
  assert.equal(run("reviewUI.viewed('s:QA003')"),false);
  assert.equal(errors.length,1);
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

test('signal tooltips distinguish local and cloud archive availability from the current verification clock',async()=>{
  for(const cloud of [false,true]){
    const {state,run,el,ready,settle,errors}=cloud?publishedFixture():fixture(4);
    addReview(state);
    const available=Date.parse('2026-11-25T21:20:00Z')/1000;
    const history=[['2026-11-25',1,920,994,912,available]];
    if(cloud){
      delete state.review.series;
      run(`const daily=fetch;fetch=async url=>{
        const response=await daily(url);
        if(!url.startsWith('/api/actions?'))return response;
        const ledger=await response.json();ledger.reviewSignals=${JSON.stringify(history)};
        return {...response,json:()=>ledger};
      }`);
    }else state.review.series.IDQA000=history;
    state.generation=Date.parse('2026-11-27T18:20:00Z')/1000;
    state.verifiedAt=state.generation+3600;
    await ready();await settle();
    const hover=i=>{
      run('chart.describe({active:'+i+',enabled:[],hasVol:true,split:300,x:140,H:450,W:360,cursor:true,fmt:String})');
      return el('hover').innerHTML;
    };
    assert.match(hover(0),/强势股 · 终核.*档案时间 2026\/11\/25 16:20 美东/);
    assert.doesNotMatch(hover(0),/核验于|生成于/);
    assert.match(hover(1),/双强股 · 终核.*核验于 2026\/11\/27 14:20 美东/);
    for(const invalid of [undefined,null,'1795807200',state.generation-1,state.generation+60.5,8640000000001]){
      state.generation++;state.verifiedAt=invalid;
      await run('marketSync.check()');
      assert.match(hover(1),/双强股 · 终核.*生成于 2026\/11\/27 13:20 美东/);
      assert.doesNotMatch(hover(1),/核验于|档案时间/);
      assert.equal(run('chart.signals.get("2026-11-27")[4]'),state.generation);
    }
    state.verifiedAt=++state.generation;
    await run('marketSync.check()');
    assert.match(hover(1),/核验于 2026\/11\/27 13:20 美东/);
    assert.match(hover(0),/档案时间/);
    assert.deepEqual(errors,[]);
  }
});

function formalPairFixture(fault=''){
  const app=publishedFixture({first:'2026-12-29',day:'2026-12-31'});
  app.run(readFileSync(join(__dirname,'web','sessions.js'),'utf8'));
  app.run(`const original=fetch,day='2026-12-31',previous='2026-12-30',id='s:QA000';
    const ordinary=[day,12,null,null,'比较区间含缺失日线，涨跌待核'];
    let revoked=false,fault=${JSON.stringify(fault)};
    account.list=k=>k==='watch'?[id,'s:QA001']:[];
    fetch=async url=>{
      const response=await original(url);
      return {...response,json:async()=>{
        const x=await response.json();
        const dates={missingTradeDays:[previous]};
        x.priorRevision='held-edition';
        if(url==='/api/instruments'){
          Object.assign(x.items[0],dates);
          x.marketHours=['2026-12-29',previous,day].map(d=>
            [d,Date.parse(d+'T14:30:00Z')/1000,Date.parse(d+'T21:00:00Z')/1000]);
        }
        if(url==='/api/quotes'){
          x.quotes[id]=ordinary;
          if(!revoked)x.officialMoves={[id]:[fault==='sid'?'old':'IDQA000',fault==='date'?'2026-12-29':previous,
            fault==='zero'?0:11,'paired_close',day,fault==='price'?12.01:12,'tencent_close']};
        }
        if(x.id===id){
          if(x.rows)x.rows[1][6]=fault==='source'?'marketparquet':'tencent_close';
          else Object.assign(x,dates,{pair:ordinary,blocked:fault==='action'?[[previous,'cash']]:[]});
        }
        return x;
      }};
    }`);
  return app;
}

test('independent preceding sale survives a formal roll without adding a candle or changing the ledger',async()=>{
  const {ready,run,el,errors,state}=formalPairFixture();
  await ready();
  run("query.value='QA000';$('dropdown').hidden=false;renderResults();tab='watch';sortBy='pct';direction=1;drawList()");
  assert.equal(run('chart.item.officialMove?.reference'),11);
  assert.equal(run('chart.previousClose(1)'),null);
  assert.equal(run('chart.item.pair[2]'),null);
  assert.equal(run('chart.item.pct'),null);
  assert.equal(run('chart.rows.length'),2);
  assert.equal(run('chart.rows[0][0]'),'2026-12-29');
  assert.equal(el('barStamp').textContent,'12/31 日K');
  for(const key of ['results','instruments','quote']){
    assert.match(el(key).innerHTML,/\+9\.09%/);
    assert.doesNotMatch(el(key).innerHTML,/涨跌待核|暂不比较涨跌|待复权/);
  }
  assert.match(el('quote').title,/2026-12-30 收盘 11.00.*Nasdaq.*缺少日线/);
  run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
  assert.match(el('hover').innerHTML,/上日比较价.*11.00.*\+9\.09%/);
  assert.doesNotMatch(el('hover').innerHTML,/收盘预览|暂不比较涨跌/);
  await el('eventsOpen').onclick();
  assert.match(el('actionBody').innerHTML,/独立前收.*9\.09%/);
  state.revision='disputed';
  await run('revoked=true;marketSync.check()');
  assert.equal(run('chart.item.officialMove'),undefined);
  for(const key of ['results','instruments','quote','actionBody'])assert.doesNotMatch(el(key).innerHTML,/9\.09%/);
  assert.match(el('quote').innerHTML,/前收待核/);
  assert.deepEqual(errors,[]);
});

test('独立前收只说明一次，已核实的涨跌不触发警告，也不掩盖其他异议',async()=>{
  const {ready,run,el,errors}=formalPairFixture();
  await ready();
  // Keep the separate short-history reminder out of this comparison.
  run('chart.item.count=150');
  const describe=(cursor,tooltip=true)=>{
    run(`chart.legendKey='';chart.prefs.tooltip=${tooltip};
      chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:${cursor},fmt:String})`);
    const flags=el('flags');
    assert.equal(flags.textContent,flags.title);
    assert.equal(flags.textContent.match(/源价涨跌/g)?.length,1);
    assert.match(flags.textContent,/独立前收 · 源价涨跌/);
    const detail=el('hover').hidden?flags.title:el('hover').innerHTML;
    assert.equal(detail.match(/源价涨跌/g)?.length,1);
    assert.equal(detail.match(/Nasdaq/g)?.length,1);
    assert.match(detail,/2026-12-30 缺少日线/);
    if(!el('hover').hidden)assert.equal(detail.match(/\+9\.09%/g)?.length,1);
    return flags.classList.contains('warn');
  };
  assert.equal(describe(false),false);
  assert.equal(describe(true),false);
  assert.equal(describe(true,false),false);
  assert.match(el('quote').title,/2026-12-30 收盘 11.00.*2026-12-31 收盘 12.00.*\+9\.09%/);
  run("chart.conflictWarning='成交量有异议'");
  assert.equal(describe(false),true);
  assert.match(el('flags').title,/成交量有异议/);
  assert.deepEqual(errors,[]);
});

test('a formal move cannot replace a price, issuer, exchange session, source row or action decision',async()=>{
  for(const fault of ['sid','date','price','zero','source','action']){
    const {ready,run,el,errors}=formalPairFixture(fault);
    await ready();
    assert.equal(run('chart.item.officialMove'),undefined,fault);
    assert.match(el('quote').innerHTML,/<strong>12\.00<\/strong>/,fault);
    if(fault!=='action')assert.match(el('quote').innerHTML,/前收待核/,fault);
    assert.doesNotMatch(el('quote').innerHTML,/9\.09%|20\.00%/,fault);
    assert.doesNotMatch(el('instruments').innerHTML,/9\.09%/,fault);
    assert.deepEqual(errors,[]);
  }
});

test('a dated formal halt or no-trade receipt retires only the current return and respects status-only updates',async()=>{
  for(const app of [fixture(2),publishedFixture()]){
    const {ready,run,el,errors}=app;
    run(`const original=fetch,id='s:QA000',previous='2026-11-25',first='2026-11-24';
      let receipt={identityRevision:'issuer',missingSymbols:[],haltedSymbols:[id],emptySymbols:[]};
      fetch=async url=>{
        const response=await original(url);
        return {...response,json:async()=>{
          const x=await response.json();
          if(url==='/api/update/status')Object.assign(x,receipt);
          if(url==='/api/instruments')Object.assign(x.items[0],{first,last:previous});
          if(url==='/api/quotes')x.quotes[id][0]=previous;
          if(x.id===id){
            if(x.rows){x.rows[0][0]=first;x.rows[1][0]=previous}
            else x.first=first;
          }
          return x;
        }};
      }`);
    await ready();
    run("query.value='QA000';$('dropdown').hidden=false;renderResults();watch=historyOrder=['s:QA000','s:QA001'];tab='watch';sortBy='pct';direction=-1;drawList()");
    await el('eventsOpen').onclick();
    const check=label=>{
      assert.equal(run("visibleIds.join()"),'s:QA001,s:QA000');
      assert.match(el('instruments').innerHTML,/QA001.*\+20\.00%.*QA000.*历史价/);
      for(const key of ['quote','instruments','results','actionBody'])assert.ok(el(key).innerHTML.includes(label),key);
      assert.doesNotMatch(el('results').innerHTML,/20\.00%|待复权|日线待补/);
      assert.doesNotMatch(el('quote').innerHTML,/20\.00%|待复权|日线待补/);
      assert.equal(el('barStamp').textContent,'11/25 历史');
      assert.equal(run('chart.item.pct'),20);
      run('chart.describe({active:1,enabled:[],hasVol:true,split:300,x:60,H:460,W:320,cursor:true,fmt:String})');
      assert.match(el('hover').innerHTML,/\+20\.00%/);
    };
    check('全天停牌');
    await run('receipt.haltedSymbols=[];receipt.emptySymbols=[id];marketSync.check()');
    check('无成交');
    await run('receipt.emptySymbols=[];marketSync.check()');
    for(const key of ['quote','instruments','results','actionBody'])assert.doesNotMatch(el(key).innerHTML,/全天停牌|无成交/);
    for(const condition of ["identityRevision:'wrong'","day:'2026-11-30'","running:true",
       "review:{zeroPending:[id]}","emptySymbols:[id]","identityHolds:[id]"]){
      await run("receipt={identityRevision:'issuer',missingSymbols:[],haltedSymbols:[id],"+condition+"};marketSync.check()");
      assert.doesNotMatch(el('results').innerHTML,/全天停牌|无成交/);
    }
    assert.deepEqual(errors,[]);
  }
});
