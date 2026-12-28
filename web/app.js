'use strict';
// Independent of boot and quote requests. CSS completes even if scripting is delayed.
(() => {
  const root = document.documentElement;
  if (!root.hasAttribute('data-published')) return;
  const intro = document.getElementById('dreamIntro');
  const events = new AbortController();
  const options = {capture:true, signal:events.signal};
  const timeout = setTimeout(finish, 1050);
  function finish() {
    clearTimeout(timeout);
    events.abort();
    intro.remove();
    delete root.dataset.arriving;
  }
  if (document.hidden || getComputedStyle(intro).display === 'none' ||
      getComputedStyle(intro).visibility === 'hidden') return finish();
  intro.addEventListener('animationend', event => {
    if (event.target === intro) finish();
  }, options);
  for (const type of ['pointerdown','keydown','visibilitychange']) {
    document.addEventListener(type, finish, options);
  }
})();

const TICKERS=['i:SPX','i:IXIC','i:DJI','i:NDX','i:VIX'];
const DEFAULTS=['AAPL','NVDA','TSLA','MSFT','AMZN','GOOGL','AMD','META','NFLX','AVGO','PLTR','INTC'].map(t=>'s:'+t);
const PRIORITY=[...DEFAULTS,...TICKERS,'i:RUT','i:SOX','i:MID','i:RUA','i:RUI','i:SP600'];
const initialPrefs={grid:true,tooltip:true,extremes:true,upColor:'red',ma:[5,10,20],volume:true,priceShare:DEFAULT_PRICE_SHARE};
const account=window.dreamProfile;
if(document.documentElement.hasAttribute('data-published')&&!account){
  $('notice').textContent='账号资料加载失败，请刷新网页后重新登录。';
  $('notice').hidden=false;
  throw Error('账号资料未加载');
}
function get(key,fallback){
  if(account)return account.get(key,fallback);
  try{return JSON.parse(localStorage['atlas.'+key])??fallback}catch{return fallback}
}
function put(key,value){
  if(account)return account.put(key,value);
  try{localStorage['atlas.'+key]=JSON.stringify(value)}catch{}
}
const prefs={...initialPrefs,...get('prefs',{})},chart=new DailyChart(prefs,get('chartScale',{}));
chart.saveLayout=()=>put('prefs',prefs);
// Migrate only the legacy palette. Watchlists and indicator choices are preserved.
delete prefs.red;
const byId=new Map(),cache=new Map();
const view=window.quoteView;
let basisRevision='',identityRevision='',capBatch=null;
let conflictDay='',conflicts=new Set();
function showConflict(){
  const warning=conflictDay===chart.item?.last&&conflicts.has(chart.item?.id)?'日线价量冲突 · 待核查':'';
  if(chart.conflictWarning!==warning){chart.conflictWarning=warning;chart.legendKey='';chart.paintSoon()}
}
function capValue(item,day=item?.last,securityId){
  return view.marketCap(item,capBatch,catalogVersion,identityRevision,day,securityId);
}
function companyMark(item){
  return logo(item,capValue(item),capBatch?.logos?.[item.id]);
}
function quoteMode(){return typeof priceMode==='undefined'?'source':priceMode}
function saveIssues(){
  if(account)return; // Cloud rows already include the original security ID.
  const pinned=get('savedIssues',{});
  for(const id of Object.keys(pinned))if(byId.has(id)&&!watch.includes(id)&&!recent.includes(id))delete pinned[id];
  for(const id of [...watch,...recent]){
    const issue=byId.get(id)?.securityId;
    if(issue)pinned[id]=issue;
  }
  if(identityRevision)put('savedIssues',pinned);
}
let appliedMode;
function updateReturns(reset=false){
  const mode=quoteMode();
  if(!reset&&mode===appliedMode)return;
  if(!reset)for(const t of byId.values())if(t.pair)view.apply(t,t.pair,mode);
  appliedMode=mode;
  document.querySelector('.listHead [data-key="pct"]').title=mode==='source'?
    '源行情日涨跌 · 仅比较实际成交日':'复权日涨跌 · 现金分红和拆股按主图口径处理';
}
const screenBadges=new Map(),screenLists=new Map();
let pickGroup='pass',priceMode=get('priceMode','forward');
if(!['source','forward','backward'].includes(priceMode))priceMode='forward';
let tab='watch',watch=account?[]:get('watch',DEFAULTS.slice()),recent=account?[]:get('recent',[]),sortBy='',direction=1,editing=false;
let selected='',requestNo=0,filter='all',found=[],focusRow=0,toastTimer;
const query=$('query');
let visibleIds=[],historyOrder=[],screenSequence=null;
const menuButtons=[['settings','settingsMenu'],['indicators','indicatorMenu'],['updates','updateMenu'],
  ['shortcuts','shortcutMenu'],['clockOpen','clockMenu']];
const menuSelector=['.menu',...menuButtons.map(([btn])=>'#'+btn)].join(',');
const escapeHTML=str=>String(str).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const normal=s=>s.normalize('NFKC').toLowerCase().replace(/[\s.&^,_\-\/·・]/g,'');
const qty=n=>n.toLocaleString('en-US');
function priceDiff(v,p){
  if(p==null)return '—';
  const delta=priceDelta(v,p),small=Math.abs(delta);
  if(small&&small<.0000005)return delta<0?'微跌':'微涨';
  return signed(delta,small&&small<.00005?6:Math.abs(v)<1||small&&small<.005?4:2);
}
const isIndex=t=>t.category==='index';
const cats={index:'指数',preferred:'优先股',warrant:'权证',unit:'单位证券',right:'权利',debt:'债券',other:'证券',equity_candidate:'股票'};
function notify(str){
  $('toast').textContent=str;$('toast').hidden=false;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,2200);
}
async function load(url,options){
  const r=await fetch(url,options);
  if(r.status===401&&location.protocol==='https:')location.replace('/');
  if(!r.ok)throw Error('数据加载失败 '+r.status);
  const value=await r.json(), revision=r.headers?.get('X-Dream-Revision');
  if(revision)Object.defineProperty(value,'cloudRevision',{value:revision});
  return value;
}
const starButton=id=>{
  const saved=watch.includes(id),title=saved?'移出自选':'加入自选';
  return '<button data-pin="'+id+'" class="icon '+(saved?'favorite':'')+'" title="'+title+'" aria-label="'+title+'">'+icon('star')+'</button>';
};
function addOrRemove(id){
  const t=byId.get(id),remove=watch.includes(id);
  if(!t)return;
  if(account)watch=account.pin(id,remove);
  else {
    if(remove)watch=watch.filter(k=>k!==id);else watch.unshift(id);
    put('watch',watch);
    saveIssues();
  }
  notify(t.symbol+(remove?' 已移出自选':' 已加入自选'));
  drawList();if(chart.item?.id===id)drawQuote(t);
  if($('searchWrap').classList.contains('open'))renderResults(false);
}
function spark(values,id,cls){
  if(!values?.length)return '';
  const min=Math.min(...values),max=Math.max(...values);
  const coords=values.map((v,i)=>[i*100/Math.max(1,values.length-1),29-25*(v-min)/(max-min||1)].map(n=>n.toFixed(1)).join(',')).join(' ');
  return '<svg class="'+cls+'" viewBox="0 0 100 34" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="g'+id+'" x1="0" y1="0" x2="0" y2="1"><stop stop-color="currentColor" stop-opacity=".25"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs><polygon points="0,34 '+coords+' 100,34" fill="url(#g'+id+')" /><polyline points="'+coords+'" vector-effect="non-scaling-stroke" stroke-linejoin="round" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>';
}
function tape(data){
  const titles=['标普 500','纳斯达克','道琼斯','纳指 100','恐慌 VIX'];
  $('tape').innerHTML=TICKERS.map((id,i)=>{
    const t=byId.get(id);if(!t)return '';
    const cl=trend(t.pct);
    return '<button class="ticker" aria-current="'+(id===selected)+'" data-id="'+id+'" title="'+t.symbol+' · 近21日走势"><div><span>'+titles[i]+'</span><strong>'+price(t.close)+'</strong><b class="'+cl+'">'+percent(t.pct)+'</b></div>'+spark(data[id],t.symbol,cl)+'</button>';
  }).join('');
}
const refreshWatchOrder=setupWatchlist($('instruments'),(ids,id,to)=>{
  const before=new Set(watch);
  if(tab!=='watch'||ids.length!==watch.length||ids.some(key=>!before.delete(key)))return false;
  const sorted=!!sortBy;
  watch=account?account.order(ids,id,sorted):ids;sortBy='';direction=1;
  if(!account)put('watch',watch);
  drawList();
  const where=to===0?'已置顶':to===ids.length-1?'已置底':'已移至第 '+(to+1)+' 位';
  const saved=!!account||JSON.stringify(get('watch',null))===JSON.stringify(watch);
  notify(byId.get(id).symbol+' '+where+(!saved?' · 仅本次有效':sorted?' · 已切换为手动排序':''));
  return true;
});
function filteredPicks(){
  let visible=[];
  for(const button of $('pickGroups').children){
    const key=button.dataset.group, active=key===pickGroup;
    const ids=screenLists.get(key);
    if(key.startsWith('path:'))button.title=$('onlySingle').checked?'仅单强，已排除双强股':'包含双强股';
    button.querySelector('b').textContent=qty(ids?.size??0);
    button.setAttribute('aria-pressed',String(active));
    if(active&&ids)visible=Array.from(ids);
  }
  return visible;
}
// A screen walk follows the dialog's filtered sort, including across page boundaries.
// It is never written to storage or merged with the verified picks on the left.
function browseTarget(step){
  const ids=screenSequence?.ids||visibleIds;
  const current=ids.indexOf(selected);
  if(!ids.length)return;
  if(current===-1)return step>0?ids[0]:ids.at(-1);
  return ids[(current+step+ids.length)%ids.length];
}
function updateBrowse(){
  const ids=screenSequence?.ids||visibleIds,position=ids.indexOf(selected);
  const list=$('tabs').querySelector('.on')?.textContent||'';
  const amount=position===-1?' · '+qty(ids.length):' '+qty(position+1)+' / '+qty(ids.length);
  $('browse').hidden=!ids.length;
  $('browsePosition').hidden=!!screenSequence;
  $('browsePosition').textContent=list+amount;
  $('resumeScreen').hidden=$('endSequence').hidden=!screenSequence;
  if(screenSequence)$('resumeScreen').textContent=screenSequence.label+amount;
  for(const step of [-1,1]){
    const button=$(step>0?'nextSymbol':'previousSymbol'),id=browseTarget(step);
    button.disabled=!id||id===selected;
    button.title=(step>0?'下一个':'上一个')+' · '+(byId.get(id)?.symbol||'—')+(step>0?'（↓）':'（↑）');
    button.setAttribute('aria-label',button.title);
  }
}
function endScreenSequence(){
  if(!screenSequence)return;
  screenSequence=null;
  updateBrowse();
}
function browseSymbol(step){
  const id=browseTarget(step);
  if(!id||id===selected)return;
  select(id,true,false,true);
}
$('previousSymbol').onclick=()=>browseSymbol(-1);
$('nextSymbol').onclick=()=>browseSymbol(1);
$('endSequence').onclick=endScreenSequence;
$('resumeScreen').onclick=()=>$('screenOpen').click();

function drawList(){
  const focused=$('instruments').contains(document.activeElement);
  $('pickGroups').hidden=tab!=='screen';
  $('pickSingle').hidden=tab!=='screen'||!pickGroup.startsWith('path:');
  minutes?.list(tab==='watch'&&!editing);
  let ids=(tab==='watch'?watch:tab==='history'?historyOrder:tab==='screen'?filteredPicks():[...byId.values()].filter(isIndex).sort((a,b)=>a.rank-b.rank).map(t=>t.id)).filter(id=>byId.has(id));
  const timed=new Map();
  if(tab==='watch'&&!editing&&minutes)for(const id of ids){
    const entry=minutes.watch(byId.get(id));
    if(entry)timed.set(id,entry);
  }
  if(sortBy)ids.sort((a,b)=>{
    const column=id=>sortBy!=='symbol'&&timed.has(id)?timed.get(id):byId.get(id);
    const x=column(a)[sortBy],y=column(b)[sortBy];
    return x==null?(y==null?0:1):y==null?-1:direction*(typeof x==='string'?x.localeCompare(y):x-y)
  });
  visibleIds=ids;
  if(!ids.length)editing=false;
  $('tabs').querySelectorAll('[data-tab]').forEach(b=>{
    const active=b.dataset.tab===tab;
    b.classList.toggle('on',active);b.setAttribute('aria-pressed',String(active));
  });
  document.querySelectorAll('.listHead button').forEach(b=>{
    b.dataset.order=b.dataset.key===sortBy?(direction===1?'↑':'↓'):'';
  });
  $('instruments').innerHTML=ids.map(id=>{
    const t=byId.get(id),timedRow=timed.get(id),row=timedRow||t;
    const name=escapeHTML(timedRow?.name||view.subtitle(t,window.asof));
    const title=escapeHTML(timedRow?.title||t.name+' · '+view.title(t,quoteMode()));
    const formatted=percent(row.pct);
    const last=editing?'<span class="remove" data-pin="'+id+'" title="移出自选">'+icon('minus',16)+'</span>':'<span class="pill '+trend(row.pct)+'">'+formatted+'</span>';
    const badge=tab==='screen'&&screenBadges.get(id);
    const code='<strong class="ellipsis">'+escapeHTML(t.symbol)+'</strong>';
    const heading=badge?'<span class="pickCode">'+code+badge+'</span>':code;
    return '<button class="listRow '+(id===selected?'selected':'')+'" aria-current="'+(id===selected)+'" data-id="'+id+'" title="'+title+'"><div class="name">'+companyMark(t)+'<div class="labels">'+heading+'<small class="ellipsis">'+name+'</small></div></div><span class="price">'+price(row.close)+'</span>'+last+'</button>';
  }).join('')||'<div class="blank">'+(tab==='watch'?'还没有自选标的':'暂无浏览记录')+'<br><button data-search>搜索股票或指数</button></div>';
  refreshWatchOrder(tab==='watch',editing,!!sortBy);
  if(focused)$('instruments').querySelector('.selected')?.focus({preventScroll:true});
  updateBrowse();
  const limited=tab==='screen'&&$('screenCap').dataset.active==='true';
  if(tab==='screen'&&!ids.length){
    const message=pickGroup!=='pass'?'当前筛选条件下暂无入选股票':limited?'当前市值范围内暂无入选股票':'暂无入选股票';
    $('instruments').innerHTML='<div class="blank">'+message+
      '<br><button id="screenEmptyOpen">'+(limited?'调整市值范围':'打开选股')+'</button></div>';
    $('screenEmptyOpen').onclick=()=>$('screenOpen').click();
  }
  const pickLabel=$('screenOpen').dataset.preview==='true'?' 只初选':' 只入选';
  $('listCount').textContent=ids.length+(tab==='index'?' 个指数':tab==='screen'?pickLabel:' 个标的');
  if(account)renderProfileStatus();
  $('editList').hidden=tab==='index'||!ids.length;
  $('editList').innerHTML=tab==='history'?'清空记录':editing?'完成':icon('edit',15)+'编辑自选';
  if(tab==='screen')$('editList').textContent=limited?'调整市值范围':'查看规则与结果';
}
function drawQuote(t){
  const cycle=CYCLES[chart.cycle],r=chart.rows.at(-1);
  $('quote').classList.toggle('longPrices',!!r&&r.slice(1,5).some(value=>value>=1000));
  const detail=minutes?.header(t);
  if(detail){
    $('quote').innerHTML='<div class="identity" title="'+escapeHTML(t.name)+'">'+companyMark(t)+'<div class="assetName"><div class="miniTitle">'+t.symbol+starButton(t.id)+'</div><small class="ellipsis">'+escapeHTML(t.short)+' · '+escapeHTML(t.exchange)+'</small></div></div>'+detail;
    $('quote').title='分时原始报价 · 美东时间 · 美元 · 可能延迟';
    document.title=t.symbol+' '+t.short+' · 分时 · 美国梦';
    return;
  }
  if(!r){
    $('quote').innerHTML='<div class="identity">'+companyMark(t)+'<div class="assetName"><div class="miniTitle">'+
      escapeHTML(t.symbol)+starButton(t.id)+'</div><small>'+escapeHTML(t.short)+'</small></div></div>';
    document.title=t.symbol+' '+t.short+' · 美国梦';
    return;
  }
  const [,o,h,l,c,v]=r,unverified=t.identityIssue||(chart.cycle==='day'&&t.pair&&t.pct==null);
  const pc=unverified?null:chart.previousClose(chart.rows.length-1),diff=change(c,pc),cl=trend(diff);
  const field=value=>onlyClose(r)?'—':price(value);
  const prefix=chart.cycle==='day'?'':cycle.unit;
  const metric=(label,value,color='',tip='')=>'<div class="metric" title="'+tip+'"><small>'+label+'</small><b class="'+color+'">'+value+'</b></div>';
  const cmp=n=>pc==null?'':trend(priceDelta(n,pc));
  const amount=capValue(t);
  const hold=capBatch?.capReview?.[t.id];
  const note=amount==null && hold?.[0] && hold[0]===t.securityId && capBatch.day===t.last &&
    capBatch.version===catalogVersion && capBatch.identityRevision===identityRevision?hold[1]:'';
  const cap=isIndex(t)?'':metric('市值 · 美元',note?'待核':view.capText(amount),'',
    escapeHTML(note||view.capTitle(amount,t.last,capBatch?.asOf)));
  const volumeNote=chart.cycle!=='day'?'':t.repairedZeroDay===r[0]?
    ' · 原零成交记录已订正，收盘价和成交股数已与 Nasdaq 核对':
    t.volumeDay===r[0]?' · Nasdaq 逐股成交量':'';
  const name=escapeHTML(t.short),desc=escapeHTML(t.name);
  $('quote').innerHTML='<div class="identity" title="'+desc+'">'+companyMark(t)+'<div class="assetName"><div class="miniTitle">'+t.symbol+starButton(t.id)+'</div><small class="ellipsis">'+name+(t.exchange?' · '+t.exchange:' · 指数')+'</small></div></div>'+
    '<div class="value '+cl+'" title="'+barDates(r)+' · '+cycle.unit+'涨跌幅 · '+(isIndex(t)?'点':'USD')+'"><strong>'+price(c)+'</strong><span>'+priceDiff(c,pc)+'<br>'+percent(diff)+'</span></div>'+
    '<div class="stats">'+metric(prefix+'开盘',field(o),cmp(o))+metric(prefix+'最高',field(h),cmp(h))+metric(prefix+'最低',field(l),cmp(l))+metric(cycle.previous,price(pc),'','前一根'+cycle.unit+'K收盘价')+
    metric(prefix+'成交量',volume(v),'',v==null?'指数不提供成交量':volume(v)+'股'+volumeNote)+cap+'</div>';
  $('quote').title='最新'+cycle.unit+'线 '+barDates(r)+(isIndex(t)?'':' · 美元');
  document.title=t.symbol+' '+t.short+' · 美国梦';
}
function errorNotice(text,fn){
  $('notice').hidden=false;$('notice').innerHTML=text+'<button>重新加载</button>';
  $('notice').querySelector('button').onclick=fn;
}
async function select(id,remember=true,refresh=false,sequence=false){
  const t=byId.get(id);if(!t)return;
  const req=++requestNo;selected=id;
  valuations?.reset();
  minutes?.loading(t);
  if(!refresh){
    if(!sequence)endScreenSequence();
    closePopups();showList(false);
    for(const el of document.querySelectorAll('.ticker,.listRow')){
      const active=el.dataset.id===id;
      el.setAttribute('aria-current',String(active));
      if(el.classList.contains('listRow'))el.classList.toggle('selected',active);
    }
    updateBrowse();
  }
  $('notice').hidden=false;$('notice').textContent='正在读取 '+t.symbol+'…';
  $('quote').textContent='';$('photo').disabled=true;
  $('eventsOpen').disabled=$('basis').disabled=true;
  $('dateWindow').textContent=$('flags').textContent='';
  $('hover').hidden=true;
  try{
    let entry=cache.get(id);
    if(!entry||(!entry.ledger&&!isIndex(t))){
      const [reply,ledger]=await Promise.all([
        entry?.reply||load('/api/bars?id='+encodeURIComponent(id)),
        isIndex(t)?null:load('/api/actions?id='+encodeURIComponent(id)).catch(()=>null)
      ]);
      if(req!==requestNo)return;
      if(reply.version!==catalogVersion||(ledger&&ledger.version!==catalogVersion)||
         (catalogRevision&&(reply.cloudRevision!==catalogRevision||ledger&&ledger.cloudRevision!==catalogRevision))){
        if(refresh)throw Error('行情版本已更新，请重试');
        await refreshCatalog();return;
      }
      if(!view.verify(t,reply,ledger,basisRevision,identityRevision))throw Error('日线与证券或公司行动版本不一致');
      entry={reply,ledger};
      if(!cache.has(id)&&cache.size>=48)cache.delete(cache.keys().next().value);
      cache.set(id,entry);
    }
    if(req!==requestNo)return;
    const ledger=entry.ledger,available=ledger?.through>=t.last;
    if(!isIndex(t)&&basisRevision&&priceMode!=='source'&&!ledger)throw Error('未取得同版公司行动');
    const mode=available?priceMode:'source';
    updateReturns();
    const raw=entry.reply.rows,daily=view.verifiedVolume(t,raw,capBatch,catalogVersion,identityRevision);
    t.volumeDay=daily!==raw?capBatch.volumeDay:null;
    const rows=view.series(daily,ledger,mode,adjustedDaily);
    view.compare(t,rows,mode);
    $('adjustTools').hidden=isIndex(t);
    $('eventsOpen').disabled=false;
    $('basis').value=mode;$('basis').disabled=!available;
    $('eventsOpen').classList.toggle('warn',!available||!!ledger.issues?.length);
    chart.actionWarning=isIndex(t)?'':t.identityIssue||(!available?'复权数据未就绪':
      rows.length&&rows.length<raw.length?'已隔离存疑区间 · 自 '+rows[0][0]+' 起':ledger.issues.length?'含待核记录':'');
    if(remember){
      if(account)recent=account.visit(id);
      else {recent=[id,...recent.filter(x=>x!==id)].slice(0,30);put('recent',recent)}
      // Browsing '最近' cannot move each visited item to the head of the active list.
      if(tab==='history')historyOrder=[...recent.filter(key=>!historyOrder.includes(key)),...historyOrder.filter(key=>recent.includes(key))];
      saveIssues();
      if(location.hash.slice(1)!==encodeURIComponent(id))history.replaceState(null,'','#'+encodeURIComponent(id));
    }
    const old=refresh&&chart.item?.id===id&&chart.rows.length?{n:chart.n,first:chart.rows[chart.start][0],
      latest:chart.start+chart.n===chart.rows.length,auto:chart.start===chart.defaultStart}:null;
    chart.install(t,rows);showConflict();drawQuote(t);drawList();
    if(chart.rows.length)valuations?.install(t,catalogVersion,catalogRevision,window.asof,
      conflictDay===t.last&&conflicts.has(t.id),ledger);
    minutes?.install(t,raw);
    if(!chart.rows.length){
      $('notice').textContent=ledger?.usableFrom?'证券或复权资料待核实，暂不绘制存疑区间。':'当前仅有零成交记录，暂无可核实的 K 线。';
      $('volumeCheck').disabled=true;return;
    }
    if(old&&(!old.latest||!old.auto)){
      const i=old.latest?chart.rows.length-old.n:chart.rows.findIndex(r=>r[0]>=old.first);
      chart.setWindow(Math.max(0,i),old.n);
    }
    $('notice').hidden=true;$('photo').disabled=false;
    $('volumeCheck').disabled=isIndex(t);
    $('volLabel').title=isIndex(t)?'指数数据无成交量':'';
    $('volLabel').classList.toggle('disabled',isIndex(t));
    if(!refresh)$('instruments').querySelector('.selected')?.scrollIntoView({block:'nearest'});
  }catch(e){console.error(e);if(req===requestNo)errorNotice('未能读取 '+t.symbol+' 日线，请稍后重试。',()=>select(id))}
}
function rank(t,q,raw){
  if(raw.startsWith('^')&&!isIndex(t))return 99;
  if(raw===t.symbol.toLowerCase()||raw==='^'+t.symbol.toLowerCase())return 0;
  if(t.code===q)return 1;
  if(t.labels.includes(q))return 2;
  if(t.code.startsWith(q))return 3;
  if(t.labels.some(x=>x.startsWith(q)))return 4;
  if(t.en.startsWith(q))return 5;
  // Short initials should match a name prefix, not the middle of "pingguo".
  if(!/^[a-z]{1,2}$/.test(q)&&t.labels.some(x=>x.includes(q)))return 6;
  if(t.code.includes(q))return 7;
  if(t.en.includes(q))return 8;
  return 99;
}
function lookup(raw,group='all'){
  const q=normal(raw);
  const allow=t=>group==='all'||(group==='index')===isIndex(t);
  if(!q){
    const ids=group==='index'?PRIORITY.filter(k=>k[0]==='i'):[...recent,...DEFAULTS,...TICKERS];
    return [...new Set(ids)].map(id=>byId.get(id)).filter(t=>t&&allow(t)).slice(0,18);
  }
  const results=[],lower=raw.toLowerCase();
  for(const t of byId.values()){
    if(!allow(t))continue;
    const v=rank(t,q,lower);if(v<99)results.push([v,t]);
  }
  results.sort((a,b)=>a[0]-b[0]||a[1].rank-b[1].rank||a[1].symbol.localeCompare(b[1].symbol));
  return results.map(x=>x[1]);
}
function renderResults(reset=true){
  const term=query.value.trim();
  if(reset){focusRow=0;$('results').scrollTop=0}
  const matches=lookup(term,filter);
  found=matches.slice(0,100);
  focusRow=Math.max(0,Math.min(focusRow,found.length-1));
  $('resultTitle').textContent=term?(matches.length>100?'前 100 条匹配 · 可输入更多字符':'找到 '+matches.length+' 个标的'):(filter==='index'?'主要指数':'常用标的');
  $('results').innerHTML=found.map((t,i)=>
    '<div role="option" id="result'+i+'" class="result '+(i===focusRow?'focused':'')+'" data-k="'+i+'" data-id="'+t.id+'" aria-selected="'+(i===focusRow)+'">'+companyMark(t)+
    '<div class="labels"><strong class="ellipsis">'+escapeHTML(t.symbol)+'<span>'+escapeHTML(view.subtitle(t,window.asof))+'</span></strong><small class="ellipsis">'+escapeHTML(t.name)+'</small></div>'+
    '<span class="type">'+(cats[t.category]||'证券')+'</span><span class="resultQuote" title="'+escapeHTML(view.title(t,quoteMode()))+'">'+
    price(t.close)+'<small class="'+trend(t.pct)+'">'+percent(t.pct)+'</small></span>'+starButton(t.id)+'</div>').join('')||'<div class="blank">没有匹配的标的<br>可试试代码、英文名、中文名或拼音首字母</div>';
  if(found.length)query.setAttribute('aria-activedescendant','result'+focusRow);else query.removeAttribute('aria-activedescendant');
  document.querySelectorAll('#filters button').forEach(b=>b.classList.toggle('on',b.dataset.group===filter));
}
function focusResult(n,scroll=false){
  if(!found.length)return;
  focusRow=(n+found.length)%found.length;
  $('results').querySelectorAll('.result.focused').forEach(e=>{e.classList.remove('focused');e.setAttribute('aria-selected','false')});
  const row=$('result'+focusRow);row.classList.add('focused');row.setAttribute('aria-selected','true');
  query.setAttribute('aria-activedescendant',row.id);
  if(scroll)row.scrollIntoView({block:'nearest'});
}
function closeSearch(){
  if($('dropdown').hidden)return;
  $('dropdown').hidden=true;$('searchWrap').classList.remove('open');
  query.setAttribute('aria-expanded','false');query.removeAttribute('aria-activedescendant');
  query.blur();query.value='';filter='all';
}
function openSearch(){
  if(query.disabled)return;
  showList(false);closeMenus();$('searchWrap').classList.add('open');$('dropdown').hidden=false;query.setAttribute('aria-expanded','true');
  if(document.activeElement!==query)query.focus({preventScroll:true});else renderResults();
}
function closeMenus(){
  for(const [btn,box] of menuButtons){
    $(btn).classList.remove('active');
    $(btn).setAttribute('aria-expanded','false');
    $(box).hidden=true;
  }
}
function closePopups(){closeSearch();closeMenus()}
function checkAccountList(){
  if(tab==='watch'||tab==='history')account?.check();
}
function showList(open){
  $('showList').setAttribute('aria-expanded', String(open));
  $('shade').hidden=!open;
  $('side').classList.toggle('shown',open);
  if(open){
    checkAccountList();
    minutes?.scheduleWatch();
  }
}
$('dock').onclick=()=>{
  const collapsed=document.body.classList.toggle('listCollapsed'),dock=$('dock');
  dock.title=collapsed?'展开行情列表':'收起行情列表';
  dock.setAttribute('aria-label',dock.title);
  dock.setAttribute('aria-expanded',String(!collapsed));
  dock.innerHTML=icon(collapsed?'undock':'dock');
  if(!collapsed)checkAccountList();
};
$('showList').onclick=()=>showList($('shade').hidden);
$('shade').onclick=()=>showList(false);
window.matchMedia('(max-width: 925px)').addEventListener('change',()=>showList(false));

function toggleFocus(){
  const active=document.body.classList.toggle('focusMode');
  $('expand').innerHTML=icon(active?'contract':'expand');
  $('expand').title=active?'还原视图（Esc）':'放大图表';
  $('expand').setAttribute('aria-label',active?'还原视图':'放大图表');
  closePopups();
}
function updatePrefs(save=true){
  if(save)put('prefs',prefs);
  document.documentElement.classList.toggle('greenUp',prefs.upColor==='green');
  $('maOptions').innerHTML=MA_PERIODS.map(n=>'<label><span><i style="background:'+MA_COLORS[n]+'"></i>MA'+n+'</span><input type="checkbox" data-period="'+n+'" '+(prefs.ma.includes(n)?'checked':'')+'></label>').join('');
  $('gridCheck').checked=prefs.grid;$('tooltipCheck').checked=prefs.tooltip;
  $('extremeCheck').checked=prefs.extremes;$('volumeCheck').checked=prefs.volume;
  $('colorMode').querySelectorAll('button').forEach(b=>{
    const on=prefs.upColor===b.dataset.val;
    b.classList.toggle('on',on);b.setAttribute('aria-pressed',String(on));
  });
  chart.legendKey='';chart.paintSoon();minutes?.paint();
}
query.addEventListener('focus',openSearch);
query.addEventListener('input',()=>renderResults());
query.addEventListener('keydown',e=>{
  if(e.isComposing||e.keyCode===229)return;
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();focusResult(focusRow+(e.key==='ArrowUp'?-1:1),true)}
  if(e.key==='Enter'&&found[focusRow]){e.preventDefault();select(found[focusRow].id)}
});
$('clearQuery').onclick=closeSearch;
document.querySelector('.searchBox').onclick=e=>{
  if(e.target!==query&&!e.target.closest('button'))openSearch();
};
$('filters').onclick=e=>{
  if(e.target.dataset.group){filter=e.target.dataset.group;query.focus();renderResults()}
};
$('results').addEventListener('mousemove',e=>{
  const r=e.target.closest('.result');if(r&&focusRow!==+r.dataset.k)focusResult(+r.dataset.k)
});
$('searchWrap').addEventListener('mousedown',e=>{if(e.target!==query)e.preventDefault()});
$('add').onclick=openSearch;
function dismissOutside(e){
  if(!e.target.closest('#searchWrap'))closeSearch();
  if(!e.target.closest(menuSelector))closeMenus();
}
document.addEventListener('pointerdown',dismissOutside);
document.addEventListener('focusin',dismissOutside);
document.addEventListener('click',e=>{
  const pin=e.target.closest('[data-pin]'),row=e.target.closest('[data-id]');
  if(pin){addOrRemove(pin.dataset.pin);return}
  if(row){select(row.dataset.id);return}
  if(e.target.closest('[data-search]'))openSearch();
});
$('tabs').onclick=e=>{
  const next=e.target.dataset.tab;
  if(next){
    endScreenSequence();
    if(next==='history')historyOrder=recent.slice();
    tab=next;editing=false;sortBy='';drawList();$('instruments').scrollTop=0;
    checkAccountList();
  }
};
$('pickGroups').onclick=e=>{
  const next=e.target.closest('button')?.dataset.group;
  if(!next||next===pickGroup)return;
  endScreenSequence();pickGroup=next;
  drawList();
  $('instruments').scrollTop=0;
};
$('basis').onchange=()=>{
  priceMode=$('basis').value;put('priceMode',priceMode);select(selected,false,true);
};
document.querySelector('.listHead').onclick=e=>{
  const k=e.target.dataset.key;if(!k)return;
  endScreenSequence();
  if(sortBy===k){if(direction===1)sortBy='';else direction=1}
  else{sortBy=k;direction=-1}
  drawList();
};
$('editList').onclick=()=>{
  if(tab==='screen'){$('screenOpen').click();return}
  if(tab==='watch')editing=!editing;
  if(tab==='history'){
    historyOrder=[];recent=[];
    if(account)account.visit(null);else put('recent',recent);
  }
  drawList();
};
document.addEventListener('keydown',e=>{
  if(e.defaultPrevented||e.isComposing||e.keyCode===229||document.querySelector('dialog[open]'))return;
  const menu=menuButtons.find(([,box])=>!$(box).hidden);
  if(e.key==='Escape'){
    if(valuations&&$('peDetails').hidePopover&&$('peDetails').matches(':popover-open'))return;
    if(!$('dropdown').hidden){closeSearch();$('plot').focus({preventScroll:true})}
    else if(menu){closeMenus();$(menu[0]).focus({preventScroll:true})}
    else if(editing){editing=false;drawList()}
    else if(!$('shade').hidden)showList(false);
    else if(document.body.classList.contains('focusMode'))toggleFocus();
    return;
  }
  if((e.ctrlKey||e.metaKey)&&!e.altKey&&!e.shiftKey&&e.key.toLowerCase()==='k'&&!query.disabled){
    e.preventDefault();openSearch();query.select();return;
  }
  if(e.target.matches('input,select,textarea')||e.ctrlKey||e.altKey||e.metaKey||
     e.target.closest('#watchMenu')||!$('dropdown').hidden)return;
  if(e.key==='/'||/^[a-zA-Z]$/.test(e.key)){
    if(query.disabled)return;
    e.preventDefault();query.value=e.key==='/'?'':e.key.toUpperCase();openSearch();return;
  }
  if(e.key==='?'){e.preventDefault();$('shortcuts').click();return}
  if(menu)return;
  if(e.key==='Enter'&&e.shiftKey){
    e.preventDefault();
    if(!e.repeat)toggleFocus();
    return;
  }
  if(e.shiftKey)return;
  if(/^[1-5]$/.test(e.key)){
    e.preventDefault();$('cycles').children[Number(e.key)-1].click();return;
  }
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){
    if(editing||!$('shade').hidden||document.querySelector('.watchMoving'))return;
    e.preventDefault();browseSymbol(e.key==='ArrowDown'?1:-1);
  }
});
for(const [btn,box] of menuButtons){
  $(btn).onclick=()=>{
    const open=$(box).hidden;
    closePopups();
    $(box).hidden=!open;$(btn).classList.toggle('active',open);
    $(btn).setAttribute('aria-expanded',String(open));
    if(open&&btn==='updates')pollUpdates();
  };
}
const rangeButtons=Array.from($('ranges').querySelectorAll('button'));
for(const b of rangeButtons)$('rangeChoice').add(new Option(b.textContent,b.dataset.months));
function rememberScale(){
  put('chartScale',{cycle:chart.cycle,ranges:chart.ranges});
}
function syncScale(){
  const {unit,min}=CYCLES[chart.cycle];
  for(const b of $('cycles').querySelectorAll('button')){
    const active=b.dataset.cycle===chart.cycle;
    b.classList.toggle('on',active);b.setAttribute('aria-pressed',String(active));
  }
  rangeButtons.forEach((b,i)=>{
    b.hidden=Number(b.dataset.months)<min;
    $('rangeChoice').options[i+1].disabled=b.hidden;
    $('rangeChoice').options[i+1].hidden=b.hidden;
  });
  $('rangeChoice').value=String(chart.months);
  $('maTitle').textContent='移动平均线 · '+unit+'K';
  $('volTitle').textContent='成交量及 20 '+unit+'均量';
  $('plot').setAttribute('aria-label',unit+'K线图，滚轮缩放，拖动平移，左右方向键逐根查看');
  $('photo').title='保存'+unit+'K图表 PNG';
}
$('cycles').onclick=e=>{
  const next=e.target.closest('button')?.dataset.cycle;
  if(!next)return;
  minutes?.leave();
  if(!chart.changeCycle(next))return;
  syncScale();rememberScale();
  if(chart.item?.id===selected)drawQuote(chart.item);
};
function setRange(months){chart.range(months);rememberScale()}
$('ranges').onclick=e=>{if(e.target.dataset.months)setRange(+e.target.dataset.months)};
$('rangeChoice').onchange=e=>{if(e.target.value)setRange(+e.target.value)};
$('reset').onclick=()=>chart.range(chart.months);
$('photo').onclick=()=>chart.save();
$('expand').onclick=toggleFocus;
$('maOptions').onchange=e=>{
  prefs.ma=[...$('maOptions').querySelectorAll('input:checked')].map(e=>+e.dataset.period);
  updatePrefs();
  $('maOptions').querySelector('[data-period="'+e.target.dataset.period+'"]')?.focus({preventScroll:true});
};
$('colorMode').onclick=e=>{if(e.target.dataset.val){prefs.upColor=e.target.dataset.val;updatePrefs()}};
for(const [input,key] of [['volumeCheck','volume'],['gridCheck','grid'],['extremeCheck','extremes'],['tooltipCheck','tooltip']]){
  $(input).onchange=()=>{prefs[key]=$(input).checked;updatePrefs()}
}
$('defaults').onclick=()=>{Object.assign(prefs,initialPrefs);updatePrefs();closeMenus()};
let catalogVersion=-1,catalogRevision='',loadNumber=0,syncTimer=0,syncRequest=0,userChecking=false;
function renderProfileStatus(){
  const button=$('watchSync'),state=account.status();
  button.hidden=tab!=='watch'&&(state==='saved'||state==='defaults');
  button.dataset.state=state;
  button.textContent={saved:'已同步',defaults:'默认自选',saving:'同步中',pending:'待同步',offline:'离线'}[state];
  button.title=state==='defaults'?'云端还没有自选列表，点击重新检查':
    state==='pending'?'修改暂未保存，请保持此页打开，点击重试':'自选和偏好随账号同步，点击立即检查';
  button.setAttribute('aria-label',state==='defaults'?'默认自选，点击检查云端':'账号资料'+button.textContent+'，点击同步');
}
if(account){
  window.addEventListener('profile-status',renderProfileStatus);
  $('watchSync').onclick=async()=>{
    const saved=await account.check();
    if(saved)notify(account.status()==='defaults'?'云端还没有自选列表，当前显示默认自选':
      '自选和偏好已同步 · '+watch.length+' 个标的');
    else notify(account.dirty()?'暂未保存，请保持此页打开，稍后自动重试':'暂未连接，将自动重试');
  };
}
function applyAccount(keys,initial=false){
  if(!byId.size)return;
  if(keys.includes('watch'))watch=account.list('watch');
  if(keys.includes('recent')){
    recent=account.list('recent');
    historyOrder=recent.slice();
  }
  if(keys.includes('prefs')){
    Object.assign(prefs,initialPrefs,get('prefs',{}));
    updatePrefs(false);
  }
  if(keys.includes('screenCapRange'))window.dispatchEvent(new CustomEvent('profile-cap'));
  const scale=keys.includes('chartScale')&&get('chartScale',null);
  if(scale){
    Object.assign(chart.ranges,scale.ranges);
    chart.changeCycle(scale.cycle);
    chart.months=chart.ranges[chart.cycle];
    if(!initial&&chart.rows.length)chart.range(chart.months);
    syncScale();
  }
  const mode=priceMode;
  if(keys.includes('priceMode'))priceMode=get('priceMode','forward');
  if(initial)return;
  if(keys.includes('watch')||keys.includes('recent')){
    if((tab==='watch'&&keys.includes('watch'))||(tab==='history'&&keys.includes('recent')))drawList();
    for(const star of document.querySelectorAll('button[data-pin]')){
      const saved=watch.includes(star.dataset.pin);
      star.classList.toggle('favorite',saved);
      star.title=saved?'移出自选':'加入自选';
      star.setAttribute('aria-label',star.title);
    }
  }
  if(chart.item?.id===selected){
    if(mode!==priceMode)select(selected,false,true);
    else if(scale)drawQuote(chart.item);
  }
}
async function refreshCatalog(initial=false){
    const sequence=++loadNumber;
    const [payload,directory,basis,marketCaps]=await Promise.all([load('/api/instruments'),window.companySearch.load(),
      load('/api/quotes').catch(()=>null),load('/api/market-caps').catch(()=>null)]);
    if(sequence!==loadNumber)return;
    if((payload.identityRevision&&(!basis||basis.version!==payload.version||basis.identityRevision!==payload.identityRevision))||
       (payload.cloudRevision&&[basis,marketCaps].some(x=>x&&x.cloudRevision!==payload.cloudRevision))){
      throw Error('行情目录和复权基准正在更新');
    }
    basisRevision=basis?.revision||'';identityRevision=payload.identityRevision||'';
    catalogVersion=payload.version;catalogRevision=payload.cloudRevision||'';capBatch=marketCaps;
    minutes?.reset(payload.marketHours,catalogVersion,catalogRevision);
    window.dispatchEvent(new CustomEvent('market-changing'));
    byId.clear();cache.clear();
    screenLists.clear();
    window.asof=payload.asof;
    for(const t of payload.items){
      const names=window.companySearch.labels(t,directory);
      t.short=names[0]||t.name.replace(/\s+(-\s+)?(Common Stock|Ordinary Shares|Class [A-Z] Common Stock|American Depositary Shares).*$/i,'');
      t.pct=change(t.close,t.prev);t.en=normal(t.name);t.code=normal(t.symbol);t.labels=names.map(normal);
      view.apply(t,basis?.quotes[t.id],quoteMode());
      t.rank=PRIORITY.includes(t.id)?PRIORITY.indexOf(t.id):names.length?100:500;
      byId.set(t.id,t);
    }
    endScreenSequence();
    let changedIds;
    if(account){
      account.attach(byId,DEFAULTS,initialPrefs,values=>{
        const cap=view.capRange(...values);
        return cap.error?null:[view.capInYi(cap.min),view.capInYi(cap.max)];
      },applyAccount);
      applyAccount(initial?['watch','recent','prefs','screenCapRange','chartScale','priceMode']:['watch','recent'],true);
      changedIds=account.replaced();
    }else{
      const previous=get('savedIssues',{}),oldWatch=watch,oldRecent=recent;
      watch=view.sameIssue(watch,previous,byId);recent=view.sameIssue(recent,previous,byId);
      historyOrder=historyOrder.filter(key=>recent.includes(key));
      changedIds=[...new Set([...oldWatch,...oldRecent].filter(k=>
        previous[k]&&byId.get(k)?.securityId&&previous[k]!==byId.get(k).securityId))];
      if(changedIds.length){
        put('previousIssues',[...get('previousIssues',[]),...changedIds.map(k=>[k,previous[k]])]);
        put('watch',watch);put('recent',recent);
      }
      saveIssues();
    }
    if(changedIds.length)notify('证券身份已变更，原自选或记录已隔离 · '+changedIds.map(k=>k.slice(2)).join(' '));
    updateReturns(true);
    $('updated').textContent='截至 '+payload.asof;
    if(!payload.identityRevision)$('updated').textContent+=' · 请退出托盘后重新启动以启用证券核验';
    query.disabled=false;
    let id=selected;if(!id)try{id=decodeURIComponent(location.hash.slice(1))}catch{}
    const chosen=byId.has(id)&&!changedIds.includes(id)?id:byId.has('s:AAPL')?'s:AAPL':byId.keys().next().value;
    drawList();tape({});
    const indices=publishedTerminal?TICKERS:TICKERS.filter(k=>byId.has(k));
    if(indices.length)load('/api/sparks?ids='+encodeURIComponent(indices.join(','))).then(values=>{
      if(sequence===loadNumber&&(!catalogRevision||values.cloudRevision===catalogRevision))tape(values)
    }).catch(()=>{});
    if(!$('dropdown').hidden)renderResults(false);
    await select(chosen,false,!initial);
    if(sequence===loadNumber)window.dispatchEvent(new CustomEvent('market-ready'));
}
function localDateTime(epoch){
  if(!epoch)return '—';
  const d=new Date(epoch*1000),pad=v=>String(v).padStart(2,'0');
  return [d.getFullYear(),pad(d.getMonth()+1),pad(d.getDate())].join('-')+' '+pad(d.getHours())+':'+pad(d.getMinutes());
}
function drawGaps(section,title,container,keys,text){
  $(section).hidden=!keys.length;
  $(title).textContent=text+' · '+qty(keys.length)+' 个标的';
  const box=$(container), sig=keys.join(',');
  if(box.dataset.ids===sig)return;
  box.dataset.ids=sig;box.replaceChildren();
  for(const key of keys){
    const el=document.createElement('button');el.dataset.id=key;el.textContent=key.slice(2);
    el.disabled=!byId.has(key);
    el.title=byId.get(key)?.name||'尚无可用日线';box.append(el);
  }
}
function renderStages(u){
  const stages=u.stages||[], step=u.step||0, audit=u.review||{}, s=u.screening||{};
  $('syncProgress').hidden=!stages.length;
  $('syncStages').innerHTML=stages.map(({name,at},i)=>{
    const kind=i<step?'done':i===step?'next':'';
    const done=audit.combined?.includes(i+1)?'已合并':'已检查';
    const state=i<step?done:i===step?(u.running&&at<=Date.now()/1000?'检查中':'下一步'):'待检查';
    return '<li class="'+kind+'"><span>'+escapeHTML(name)+'</span><time title="'+localDateTime(at)+'">'+
      localDateTime(at).slice(5)+'</time><small>'+state+'</small></li>';
  }).join('');
  $('syncVerdict').textContent=audit.market==='ready'?'市场日文件已核对 · 跨源比对 '+qty(audit.compared)+' 只':
    audit.market==='waiting'?(u.cloud?'全市场日文件待下次核验':'全市场日文件暂未就绪，将自动补查'):
    audit.market==='installed'?'已复用本地历史日线':'';
  const fresh=s.ready&&!s.stale&&s.day===u.day;
  $('syncPicks').dataset.final=String(!!(fresh&&!s.preliminary&&!s.running));
  $('syncPicks').textContent=s.running?'选股中 · '+(s.note||'正在计算'):s.error||
    (fresh?(s.preliminary?['初选名单',...(s.waitingFor||[])].join(' · '):'正式名单已更新'):'等待当日选股数据');
  drawGaps('syncConflicts','conflictTitle','conflictRows',audit.conflicts||[],'日线价量待核查');
  conflictDay=u.day;conflicts=new Set(audit.conflicts||[]);showConflict();
  if(chart.item?.last===conflictDay&&conflicts.has(selected))valuations?.reset();
}
const publishedTerminal=document.documentElement.hasAttribute('data-published');
let sessionChannel;
if(publishedTerminal){
  // A restored history entry must not flash the previous chart before re-login.
  addEventListener('pagehide',event=>{if(event.persisted)document.documentElement.hidden=true});
  addEventListener('pageshow',event=>{if(event.persisted)location.reload()});
  // In-app stock selection uses replaceState and never emits hashchange.
  addEventListener('hashchange',()=>location.replace('/'+location.hash));
  if('BroadcastChannel' in window){
    sessionChannel=new BroadcastChannel('dream-session');
    sessionChannel.onmessage=event=>{
      if(event.data==='signed-out')window.dreamProfile?window.dreamProfile.close():location.replace('/');
    };
  }
}
function showCloudSync(cloud){
  $('cloudPanel').hidden=false;
  $('cloudSaved').textContent='上次发布 '+localDateTime(cloud.saved/1000);
  $('cloudSaved').title=cloud.source?'GitHub 版本 '+cloud.source.slice(0,12):'';
  $('cloudLogout').hidden=!cloud.signedIn;
  $('updateMenu').querySelector('h3').textContent='云端日线';
  $('updates').setAttribute('aria-label','查看云端日线更新');
  $('updates').dataset.cloud='true';
  $('nextClose').parentElement.hidden=false;
  $('retryRow').hidden=true;
  $('updateState').textContent='云端日线';
  $('syncHint').textContent='显示已发布的行情和选股结果。计划时间为本机时间，市场日期按美东时间显示。';
  $('checkNow').lastElementChild.textContent='刷新网页行情';
}
$('cloudLogout').onclick=async()=>{
  try{
    const profile=window.dreamProfile;
    if(profile?.dirty())await profile.sync();
    const headers={'X-Atlas-Request':'update'};
    if(profile)headers['X-Dream-Profile']=profile.tag;
    const r=await fetch('/logout',{method:'POST',headers});
    if(r.status===412)return profile?profile.close():location.replace('/');
    if(!r.ok&&r.status!==401)throw Error();
    sessionChannel?.postMessage('signed-out');
    if(profile)profile.close();else location.replace('/');
  }catch{notify('退出失败，请重试')}
};
function renderUpdate(u){
  const busy=u.running||u.queued, state=busy?'loading':u.phase;
  $('updates').dataset.phase=state;
  $('updateState').textContent=busy?'更新中':u.error?'待重试':'自动更新';
  $('targetDay').textContent=u.day?u.day+' 美东':'';
  $('syncNote').textContent=[u.error,u.message,u.backlog?'另有 '+u.backlog+' 个交易日待复查':''].filter(Boolean).join(' · ');
  $('syncStocks').textContent=qty(u.stocks)+' / '+qty(u.stockTotal);
  $('syncIndices').textContent=qty(u.indices)+' / '+qty(u.indexTotal);
  renderStages(u);
  $('lastCheck').textContent=localDateTime(u.checked);
  $('nextClose').textContent=localDateTime(u.next);
  $('nextRetry').textContent=localDateTime(u.retry);
  $('retryRow').hidden=!u.retry;
  drawGaps('syncGaps','gapTitle','gapRows',u.missingSymbols,'暂无有效日线');
  drawGaps('syncEmpty','emptyTitle','emptyRows',u.emptySymbols,'无成交记录');
  $('checkNow').disabled=busy;
  $('checkNow').lastElementChild.textContent=busy?'正在检查…':'检查更新';
  if(u.cloud){
    showCloudSync(u.cloud);
    if(u.overdue){
      $('updateState').textContent=u.overdue==='market'?'行情过期':'核验超时';
      $('updates').setAttribute('aria-label',u.error);
      $('nextClose').parentElement.hidden=!u.next;
      if(u.screening?.stale)window.dispatchEvent(new CustomEvent('screen-overdue',{detail:u.error}));
    }
    userChecking=false;
    return;
  }
  if(!busy&&userChecking){
    userChecking=false;
    notify(u.added?'已新增 '+qty(u.added)+' 条日线':u.error?'部分数据源暂不可用，稍后自动重试':'已检查，没有新增日线');
  }
}
async function pollUpdates(manual=false){
  const token=++syncRequest;
  clearTimeout(syncTimer);
  if(publishedTerminal&&document.hidden)return;
  let delay=30000;
  try{
    const u=await load('/api/update/status');
    if(token!==syncRequest)return;
    renderUpdate(u);
    if(u.cloud)delay=90000;
    if(u.running||u.queued||(u.screening?.running&&!$('updateMenu').hidden))delay=1800;
    else if(!$('updateMenu').hidden)delay=8000;
    const changed=catalogVersion>=0&&(u.version!==catalogVersion||(catalogRevision&&u.cloud?.revision!==catalogRevision)||
        (u.basisRevision&&u.basisRevision!==basisRevision)||
        (u.identityRevision&&u.identityRevision!==identityRevision));
    if(changed)await refreshCatalog();
    else if(catalogVersion>=0&&!u.running&&u.capRevision!=null&&
        (capBatch?.revision!==u.capRevision||capBatch?.version!==catalogVersion||
         capBatch?.identityRevision!==identityRevision)){
      const next=await load('/api/market-caps').catch(()=>null);
      if(token===syncRequest&&next&&next.version===catalogVersion&&next.identityRevision===identityRevision&&
         next.revision===u.capRevision&&(!catalogRevision||next.cloudRevision===catalogRevision)){
        capBatch=next;
        drawList();
        if(!$('dropdown').hidden)renderResults(false);
        if(chart.item?.id===selected&&byId.has(selected))await select(selected,false,true);
        window.dispatchEvent(new CustomEvent('caps-ready'));
      }
    }
    if(manual&&u.cloud&&token===syncRequest&&!u.error)
      notify(changed?'已加载新发布的行情':'已是最新发布的行情');
  }catch{
    if(token!==syncRequest)return;
    $('updates').dataset.phase='error';$('updateState').textContent='服务离线';
    $('syncNote').textContent='未连上行情服务，请检查连接后重试。';
    $('checkNow').disabled=false;$('checkNow').lastElementChild.textContent='重新连接';
    userChecking=false;
  }finally{
    if(token===syncRequest)syncTimer=setTimeout(pollUpdates,delay);
  }
}
$('checkNow').onclick=async()=>{
  if(publishedTerminal){
    $('checkNow').disabled=true;
    account.check();
    return pollUpdates(true);
  }
  $('checkNow').disabled=true;userChecking=true;
  try{
    const r=await fetch('/api/update/check',{method:'POST',headers:{'X-Atlas-Request':'update'}});
    if(!r.ok)throw Error();
  }catch{userChecking=false;notify('检查失败，请稍后重试')}
  pollUpdates();
};
document.addEventListener('visibilitychange',()=>{if(!document.hidden)pollUpdates()});
async function boot(){
  query.disabled=true;updatePrefs(!account);syncScale();
  try{
    await refreshCatalog(true);pollUpdates();
  }catch(e){console.error(e);errorNotice('行情服务连接失败，请稍后重试。',boot)}
}
const valuations=window.valuationView?.create(load);
const minutes=window.createMinuteView?.({
  load,lookup:id=>byId.get(id),redrawList:drawList,
  regularQuote:(t,point)=>valuations?.current(t,point),
  changeSort(){sortBy='';direction=1;endScreenSequence()},
  redrawQuote(){if(chart.item?.id===selected)drawQuote(chart.item)},
  closeMenus,chart
});
boot();
window.startWorldClocks?.(load);
