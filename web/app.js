'use strict';
// Independent of boot and quote requests. CSS completes even if scripting is delayed.
(() => {
  const root = document.documentElement;
  if (!root.hasAttribute('data-published')) return;
  const intro = document.getElementById('dreamIntro');
  const mark = document.getElementById('arrivalMark');
  const events = new AbortController();
  const options = {capture:true, signal:events.signal};
  const timeout = setTimeout(finish, 1050);
  function finish() {
    clearTimeout(timeout);
    events.abort();
    intro.remove();
    mark?.remove();
    delete root.dataset.arriving;
  }
  if (document.hidden || getComputedStyle(intro).display === 'none' ||
      getComputedStyle(intro).visibility === 'hidden') return finish();
  if(root.hasAttribute('data-arriving')&&mark?.animate){
    const box=document.querySelector('.brand img').getBoundingClientRect();
    const center='translate(calc(50vw - 16.5px),calc(50vh - 14px))';
    const target='translate('+box.x+'px,'+box.y+'px)';
    mark.animate([
      {transform:center+' scale(.8)',opacity:0,offset:0},
      {transform:center+' scale(1.75)',opacity:1,offset:.22,easing:'cubic-bezier(.48,.02,.08,1)'},
      {transform:target+' scale('+(box.width/33)+')',opacity:1,offset:1}
    ],{duration:530,delay:134,fill:'both'});
  }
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
let basisRevision='',identityRevision='',priorRevision='',capBatch=null;
let previewDay='',hidePreview='';
let conflictDay='',conflicts=new Set(),conflictReview=null;
function reviewForCatalog(u){
  return !!u&&!u.preview&&!previewDay&&u.day===window.asof&&u.version===catalogVersion&&
    (u.cloud?.revision||'')===catalogRevision&&(u.priorRevision||'')===priorRevision&&
    (u.identityRevision||'')===identityRevision&&(u.volumeRevision==null||u.volumeRevision===volumeRevision);
}
function showConflict(){
  const warning=conflictDay===chart.item?.last&&conflicts.has(chart.item?.id)?
    priorCloseOnly(chart.item,conflictDay)?'暂无当日综合价':'日线价量冲突 · 待核查':'';
  if(chart.conflictWarning!==warning){chart.conflictWarning=warning;chart.legendKey='';chart.paintSoon()}
}
function priorCloseOnly(t,day=t?.quoteDay||t?.last){
  if(!t?.securityId||byId.get(t.id)?.securityId!==t.securityId)return false;
  if(view.priorDay?.(t,day))return true;
  if(priorRevision)return false;
  const review=chart.priorCloseOnly;
  return !!(review?.ids.has(t.id)&&!t.identityIssue&&!t.previewRow&&
    review.day===window.asof&&review.day===day&&day===t.last&&t.quoteDay===t.last&&
    review.version===catalogVersion&&(review.revision||'')===catalogRevision&&
    (!review.identityRevision||review.identityRevision===identityRevision));
}
// An index can lag either a full publication or a raw preview. Never infer
// a missed exchange session from the browser clock.
function lateIndex(t){return isIndex(t)&&t.last<window.asof}
// A stock can have a legitimate gap (halt or no trade). Bind only confirmed
// outstanding gaps to the current catalog objects, never to a reused ticker.
let missingStocks=new Set(),noTradeSessions=new Map();
function updateMissingStocks(u){
  if(!identityRevision||!reviewForCatalog(u)||u.running||!Array.isArray(u.missingSymbols))return false;
  const halted=new Set(Array.isArray(u.haltedSymbols)?u.haltedSymbols:[]);
  const empty=new Set(Array.isArray(u.emptySymbols)?u.emptySymbols:[]);
  const excluded=new Set([...empty,...halted]);
  const next=new Set();
  for(const id of u.missingSymbols){
    const t=byId.get(id);
    // A disputed zero can be dated today even though the last trade was earlier.
    if(t?.securityId&&!t.identityIssue&&id.startsWith('s:')&&(t.quoteDay||t.last)<u.day&&!excluded.has(id))next.add(t);
  }
  // Keep the last traded return available on the dated chart. Today's
  // watchlist and search must not rank a confirmed halt as a fresh move.
  const noTrade=new Map();
  const disputed=new Set([u.missingSymbols,u.identityHolds,u.review?.conflicts,u.review?.zeroPending,
    u.review?.priorCloseOnly].filter(Array.isArray).flat());
  for(const id of excluded){
    const t=byId.get(id);
    if(!t?.securityId||!t.id.startsWith('s:')||t.identityIssue||t.quoteGap||t.previewRow||
       disputed.has(id)||halted.has(id)===empty.has(id)||view.comparisonDay?.(t,u.day)||
       !(t.last<u.day||t.pair&&t.quoteDay&&t.quoteDay<u.day))continue;
    noTrade.set(t,halted.has(id)?'halted':'empty');
  }
  if(next.size===missingStocks.size&&[...next].every(t=>missingStocks.has(t))&&
     noTrade.size===noTradeSessions.size&&[...noTrade].every(([t,v])=>noTradeSessions.get(t)===v))return false;
  noTradeSessions=noTrade;
  missingStocks=next;
  return true;
}
function isolatedClose(t){
  const p=t?.isolatedClose;
  return p&&p.day===previewDay&&p.securityId===t.securityId&&byId.get(t.id)===t?p:null;
}
function isolatedNote(p){
  if(p.source==='paired_close')return '双源收盘价一致，未合成日线'+(p.volumeDispute?' · 成交股数有分歧':'');
  return p.barDispute?'收盘价已单独核对，日线其他字段有分歧':'';
}
const quoteDate=day=>(day.slice(0,4)===window.asof?.slice(0,4)?day.slice(5):day).replaceAll('-','/');
const sessionLabels={
  prior:['仅有前收','有成交量，CTA 仅有前收'],
  halted:['全天停牌','交易所确认全天停牌'],
  empty:['无成交','已确认无成交'],
  missing:['缺日线','暂无完整日线']
};
function previewSession(t){
  const n=t?.sessionNote;
  if(!n||!Object.hasOwn(sessionLabels,n.kind)||n.day!==previewDay||n.day!==window.asof||n.securityId!==t.securityId||
     t.previewRow||t.isolatedClose||t.identityIssue||byId.get(t.id)!==t)return null;
  return sessionTag(n.day,n.kind);
}
function sessionTag(day,kind){
  const [label,text]=sessionLabels[kind],date=quoteDate(day);
  return {date,label,card:date+'<br>'+(kind==='prior'?'CTA ':'')+label,title:day+' 美东 · '+text+' · 暂不比较涨跌'};
}
function heldReturn(t){
  // A gap years ago does not explain an unavailable comparison today.
  return !t.identityIssue&&t.close>0&&t.pct==null&&t.quoteNote&&
    (t.quoteNote.includes('CTA')||t.missingTradeDays?.length&&t.quoteNote.includes('涨跌待核'));
}
function dailySession(t){
  if(previewDay)return previewSession(t);
  const day=window.asof;
  if(!t?.securityId||t.identityIssue||byId.get(t.id)!==t)return null;
  if(noTradeSessions.has(t)&&(t.quoteDay||t.last)<day)return sessionTag(day,noTradeSessions.get(t));
  if(!(t.last<day))return null;
  // Today's dated receipt takes precedence over a warning on the last historical bar.
  if(view.priorDay?.(t,day))return {...sessionTag(day,'prior'),receiptDay:day};
  if(missingStocks.has(t)&&(priorCloseOnly(t)||heldReturn(t))){
    const date=quoteDate(day),label='日线待补';
    return {date,label,card:date+'<br>'+label,title:day+' 日线待补 · 暂不比较涨跌'};
  }
  return null;
}
// Mask only the daily readout. The source bar and its volume remain available for inspection.
function priorQuote(t){
  if(lateIndex(t))return {close:t.close,pct:null,note:'末次',name:t.last+' 末次 · '+t.short,
    title:t.name+' · '+t.last+' 末次收盘 · '+window.asof+' 暂无指数日线'};
  const directory=view.directoryStatus?.(t);
  if(directory){
    const close=t.quoteDay&&!priorCloseOnly(t)&&t.close>0?t.close:null;
    return {close,pct:null,note:directory,stamp:close?'历史价':'',title:t.name+' · '+view.title(t,quoteMode())};
  }
  const day=t.quoteDay||t.last,later=(view.laterGap??view.laterPrior)?.(t,window.asof);
  const note=later?' · '+(view.gapText?.(t,later)??later+' CTA 仅有前收，缺少该日 K 线'):'';
  const action=view.adjustmentNote?.(t),pending=action?' · '+action:'';
  const p=isolatedClose(t);
  if(p){
    const mode=p.move?'独立收盘':'仅收盘';
    return {close:p.close,pct:p.move?.pct??null,label:p.move?.feed,name:quoteDate(p.day)+' '+mode+' · '+t.short,
      title:[t.name,p.day+' 美东',mode,isolatedNote(p),p.move?.note,
        '图表保留历史日线'+(p.move?'':'，暂不比较涨跌')+note+pending].filter(Boolean).join(' · ')};
  }
  const session=dailySession(t);
  if(session){
    const held=priorCloseOnly(t),history=t.quoteDay&&quoteDate(t.quoteDay)+(held?' 源记录':' 历史');
    const comparison=!previewDay&&heldReturn(t)?' · '+t.quoteNote:'';
    return {close:held||!history?null:t.close,pct:null,note:session.label,sessionDate:session.date,
      stamp:history&&!held&&!pending?'历史价':'',
      name:history?history+' · '+t.short:t.short,
      title:t.name+' · '+session.title+(history?' · '+t.quoteDay+(held?' 源记录，CTA 仅有前收':' 历史收盘'):'')+
        comparison+(later===session.receiptDay?'':note)+pending};
  }
  if(later&&t.pair&&!t.quoteDay)return {close:null,pct:null,note:view.missingDay?.(t,later)?'缺日线':'仅有前收',title:t.name+note+pending};
  if(priorCloseOnly(t))return {close:null,pct:null,note:'仅有前收',title:t.name+' · '+day+' · 有成交量，CTA 仅有前收'+note+pending};
  if(later)return {close:t.close,pct:null,note:'末次',title:t.name+' · '+view.title(t,quoteMode())+note};
  const move=t.officialMove;
  if(move&&!previewDay&&move.day===window.asof&&move.securityId===t.securityId&&day===move.day&&
     !t.identityIssue&&!t.quoteGap&&!pending&&move.close===t.close&&byId.get(t.id)===t)
    return {close:t.close,pct:move.pct,label:move.feed,name:quoteDate(day)+' 独立前收 · '+t.short,
      title:t.name+' · 独立前收 · '+move.note};
  if(heldReturn(t))
    return {close:t.close,pct:null,note:'涨跌待核',title:t.name+' · '+view.title(t,quoteMode())};
  // Leave the historical return on the chart, outside today's sorting.
  if((missingStocks.has(t)||previewDay&&day<previewDay)&&t.id.startsWith('s:')&&!t.previewRow&&t.close>0&&!t.identityIssue)
    return {close:t.close,pct:null,note:'末次',title:t.name+' · '+day+' 末次成交 · '+window.asof+
      (previewDay?' 暂无收盘预览':' 日线待补')+pending};
  return null;
}
function capValue(item,day=item?.last,securityId){
  return view.marketCap(item,capBatch,catalogVersion,identityRevision,day,securityId);
}
function companyMark(item){
  return logo(item,capValue(item.confirmed||item),capBatch?.logos?.[item.id],
    view.priorLogoDay(item,capBatch,catalogVersion,identityRevision));
}
function listingTitle(t,text=t.name){
  const change=t.listingChange;
  if(!change)return text;
  const tail=text===t.name?'':text.startsWith(t.name+' · ')?text.slice(t.name.length):' · '+text;
  return change.name+' · '+change.exchange+' · '+change.day+' 生效 · 原 '+t.name+' · '+t.exchange+tail;
}
function quoteMode(){return typeof priceMode==='undefined'?'source':priceMode}
const lists=account||createLocalLists({get,put,notify,locks:window.navigator?.locks,
  changed:()=>applyAccount(['watch','recent'])});
if(!account)window.addEventListener('storage',event=>{
  if(event.key==='atlas.localLists')lists.reload();
});
let appliedMode;
function updateReturns(builtMode){
  const mode=quoteMode();
  if(builtMode===undefined&&mode===appliedMode)return;
  if(builtMode!==mode)for(const t of byId.values()){
    if(t.pair&&!t.previewRow)view.apply(t,t.pair,mode);
    if(t.confirmed?.pair)view.apply(t.confirmed,t.confirmed.pair,mode);
  }
  appliedMode=mode;
  const column=document.querySelector('.listHead [data-key="pct"]');
  const daily=mode==='source'?'源行情日涨跌 · 仅比较实际成交日':'复权日涨跌 · 现金分红和拆股按主图口径处理';
  column.title=column.dataset.dailyTitle=previewDay?
    '收盘预览优先显示核准的 Nasdaq 涨跌。「源价」按相邻两日未复权收盘价计算。正式行情使用'+daily:daily;
}
const screenBadges=new Map(),screenLists=new Map();
let pickNotice='等待最新选股结果';
let pickGroup='pass',priceMode=get('priceMode','forward');
if(!['source','forward','backward'].includes(priceMode))priceMode='forward';
let tab='watch',watch=[],recent=[],sortBy='',direction=1,editing=false;
let selected='',isolatedSelection='',chartPending='',chartRead,requestNo=0,filter='all',found=[],focusRow=0,toastTimer;
const query=$('query');
let visibleIds=[],historyOrder=[],screenSequence=null,reviewUI=null,drawnGroup,drawnSort;
const menuButtons=[['settings','settingsMenu'],['indicators','indicatorMenu'],['updates','updateMenu'],
  ['shortcuts','shortcutMenu'],['clockOpen','clockMenu']];
const menuSelector=['.menu',...menuButtons.map(([btn])=>'#'+btn)].join(',');
const escapeHTML=str=>String(str).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const normal=window.companySearch.normalize;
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
function load(url,options){
  return marketRead(signal=>readJSON(url,{...options,signal}),options?.signal);
}
const marketReads=new Set(['/api/update/status','/api/instruments','/api/quotes','/api/market-caps',
  '/api/close-preview','/api/sparks','/api/bars','/api/actions','/api/screen','/api/intraday','/api/valuation']);
async function readJSON(url,options){
  let r=await fetch(url,options);
  if(options.signal.aborted)throw options.signal.reason;
  if(r.status===401&&location.protocol==='https:'){
    if(!account)location.replace('/');
    else{
      // Another tab may have replaced the cookie. Re-read only market data,
      // once, with the same deadline and only after confirming the account.
      const current=await account.currentSession?.();
      if(options.signal.aborted)throw options.signal.reason;
      if(account===window.dreamProfile&&!document.documentElement.hidden){
        if(!current)account.close();
        else if((options.method===undefined||options.method==='GET')&&options.body==null&&
                typeof url==='string'&&marketReads.has(url.split('?',1)[0])){
          r=await fetch(url,options);
          if(options.signal.aborted)throw options.signal.reason;
        }
      }
    }
  }
  if(!r.ok)throw Error('数据加载失败 '+r.status);
  const value=await r.json(), revision=r.headers?.get('X-Dream-Revision');
  if(revision)Object.defineProperty(value,'cloudRevision',{value:revision});
  if(url==='/api/instruments'&&revision){
    const day=r.headers?.get('X-Dream-Preview');
    if(/^\d{4}-\d\d-\d\d$/.test(day))Object.defineProperty(value,'previewDay',{value:day});
  }
  return value;
}
const starButton=id=>{
  const saved=watch.includes(id),title=saved?'移出自选':'加入自选';
  return '<button data-pin="'+id+'" class="icon '+(saved?'favorite':'')+'" title="'+title+'" aria-label="'+title+'">'+icon('star')+'</button>';
};
function addOrRemove(id){
  const t=byId.get(id),remove=watch.includes(id);
  if(!t)return;
  watch=lists.pin(id,remove);
  if(watch.includes(id)===remove){
    notify(account?.problem?.()||'自选未更新，请先核对证券身份');
  }else notify(t.symbol+(remove?' 已移出自选':' 已加入自选')+(!account&&!lists.persistent()?' · 仅本次有效':''));
  drawList();if(chart.item?.id===id)drawQuote(chart.item);
  if($('searchWrap').classList.contains('open'))renderResults(false);
}
function spark(values,id,cls){
  if(!values?.length)return '';
  const min=Math.min(...values),max=Math.max(...values);
  const coords=values.map((v,i)=>[i*100/Math.max(1,values.length-1),29-25*(v-min)/(max-min||1)].map(n=>n.toFixed(1)).join(',')).join(' ');
  return '<svg class="'+cls+'" viewBox="0 0 100 34" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="g'+id+'" x1="0" y1="0" x2="0" y2="1"><stop stop-color="currentColor" stop-opacity=".25"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs><polygon points="0,34 '+coords+' 100,34" fill="url(#g'+id+')" /><polyline points="'+coords+'" vector-effect="non-scaling-stroke" stroke-linejoin="round" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>';
}
function tapeQuote(t,q){
  const last=!q&&lateIndex(t),pct=q?q.pct:last?null:t.pct;
  return {label:q?.label||(last?'末次':live?.active()?'收盘':''),amount:price(q?q.price:t.close),
    text:last?t.last.slice(5).replace('-','/'):percent(pct),cl:trend(pct),
    title:t.symbol+' · '+(q?q.title:t.last+(last?' 末次收盘':t.previewRow?' 收盘预览':' 收盘')+' · 近21日走势')};
}
function tape(data){
  const titles=['标普 500','纳斯达克','道琼斯','纳指 100','恐慌 VIX'];
  $('tape').innerHTML=TICKERS.map((id,i)=>{
    const t=byId.get(id);if(!t)return '';
    const {label,amount,text,cl,title}=tapeQuote(t);
    const feed=label?' data-feed="'+label+'"':'';
    const values=t.previewRow&&data[id]?[...data[id],...(t.previewRows||[t.previewRow]).map(r=>r[4])].slice(-21):data[id];
    return '<button class="ticker" aria-current="'+(id===selected)+'" data-id="'+id+'" title="'+escapeHTML(title)+'"'+feed+'><div><span>'+titles[i]+'</span><strong>'+amount+'</strong><b class="'+cl+'">'+escapeHTML(text)+'</b></div>'+spark(values,t.symbol,cl)+'</button>';
  }).join('');
  streamTape();
}
const refreshWatchOrder=setupWatchlist($('instruments'),(ids,id,to)=>{
  const before=new Set(watch);
  if(tab!=='watch'||ids.length!==watch.length||ids.some(key=>!before.delete(key)))return false;
  const sorted=!!sortBy;
  watch=lists.order(ids,id,sorted);sortBy='';direction=1;
  drawList();
  const where=to===0?'已置顶':to===ids.length-1?'已置底':'已移至第 '+(to+1)+' 位';
  const saved=!!account||lists.persistent();
  notify(byId.get(id).symbol+' '+where+(!saved?' · 仅本次有效':sorted?' · 已切换为手动排序':''));
  return true;
});
function filteredPicks(){
  let visible=[];
  for(const button of $('pickGroups').children){
    const key=button.dataset.group, active=key===pickGroup;
    const ids=screenLists.get(key);
    if(key.startsWith('path:'))button.title=$('onlySingle').checked?'仅单强，已排除双强股':'包含双强股';
    button.querySelector('b').textContent=pickNotice?'—':qty(ids?.size??0);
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
function updateBrowse(refreshReview=true){
  const ids=screenSequence?.ids||visibleIds,position=ids.indexOf(selected);
  const list=$('tabs').querySelector('.on')?.textContent||'';
  const amount=position===-1?' · '+qty(ids.length):' '+qty(position+1)+' / '+qty(ids.length);
  $('browse').hidden=!ids.length;
  $('browsePosition').hidden=!!screenSequence;
  $('browsePosition').textContent=list+amount;
  $('resumeScreen').hidden=$('endSequence').hidden=!screenSequence;
  if(screenSequence)$('resumeScreen').textContent=screenSequence.label+amount;
  if(refreshReview)reviewUI?.render();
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

function drawList(refreshReview=true){
  const focused=$('instruments').contains(document.activeElement);
  $('pickGroups').hidden=tab!=='screen';
  $('pickSingle').hidden=tab!=='screen'||!pickGroup.startsWith('path:');
  minutes?.list(tab==='watch'&&!editing);
  let ids=(tab==='watch'?watch:tab==='history'?historyOrder:tab==='screen'?filteredPicks():[...byId.values()].filter(isIndex).sort((a,b)=>a.rank-b.rank).map(t=>t.id)).filter(id=>byId.has(id));
  const quotes=new Map(),sessionRows=new Set();
  for(const id of ids){
    const t=byId.get(id),session=tab==='watch'&&!editing&&minutes?.watch(t);
    if(session)sessionRows.add(id);
    const entry=session||priorQuote(t);
    if(entry)quotes.set(id,entry);
  }
  if(sortBy)ids.sort((a,b)=>{
    const column=id=>sortBy!=='symbol'&&quotes.has(id)?quotes.get(id):byId.get(id);
    const x=column(a)[sortBy],y=column(b)[sortBy];
    return x==null?(y==null?0:1):y==null?-1:direction*(typeof x==='string'?x.localeCompare(y):x-y)
  });
  visibleIds=ids;
  drawnGroup=tab==='screen'?pickGroup:null;
  drawnSort=sortBy;
  if(!ids.length)editing=false;
  $('tabs').querySelectorAll('[data-tab]').forEach(b=>{
    const active=b.dataset.tab===tab;
    b.classList.toggle('on',active);b.setAttribute('aria-pressed',String(active));
  });
  document.querySelectorAll('.listHead button').forEach(b=>{
    b.dataset.order=b.dataset.key===sortBy?(direction===1?'↑':'↓'):'';
  });
  $('instruments').innerHTML=ids.map(id=>{
    const t=byId.get(id),quote=quotes.get(id),row=quote||t;
    const name=escapeHTML(quote?.name||view.subtitle(t,window.asof));
    const title=escapeHTML(listingTitle(t,quote?.title||t.name+' · '+view.title(t,quoteMode())));
    const formatted=quote?.note||percent(row.pct);
    const preview=!quote&&t.previewRow&&t.pair;
    const origin=quote?.label||quote?.sessionDate||(preview&&t.previewMove?.feed);
    const feed=origin?' data-feed="'+escapeHTML(origin)+'"':'';
    const stamp=quote?.stamp?' data-stamp="'+escapeHTML(quote.stamp)+'"':
      !sessionRows.has(id)&&view.adjustmentNote?.(t)?' data-stamp="待复权"':'';
    const last=editing?'<span class="remove" data-pin="'+id+'" title="移出自选">'+icon('minus',16)+'</span>':'<span class="pill '+trend(row.pct)+'"'+feed+'>'+formatted+'</span>';
    const badge=tab==='screen'&&screenBadges.get(id);
    const code='<strong class="ellipsis">'+escapeHTML(t.symbol)+'</strong>';
    const seen=badge?'<span class="seenPick" aria-label="已复盘" title="已复盘"'+
      (reviewUI?.viewed(id)?'':' hidden')+'>✓</span>':'';
    const heading=badge?'<span class="pickCode">'+code+badge+seen+'</span>':code;
    return '<button class="listRow '+(id===selected?'selected':'')+'" aria-current="'+(id===selected)+'" data-id="'+id+'" title="'+title+'"><div class="name">'+companyMark(t)+'<div class="labels">'+heading+'<small class="ellipsis">'+name+'</small></div></div><span class="price"'+stamp+'>'+price(row.close)+'</span>'+last+'</button>';
  }).join('')||'<div class="blank">'+(tab==='watch'?'还没有自选标的':'暂无浏览记录')+'<br><button data-search>搜索股票或指数</button></div>';
  refreshWatchOrder(tab==='watch',editing,!!sortBy);
  if(focused)$('instruments').querySelector('.selected')?.focus({preventScroll:true});
  updateBrowse(refreshReview);
  const limited=tab==='screen'&&$('screenCap').dataset.active==='true';
  if(tab==='screen'&&!ids.length){
    const message=pickNotice||(pickGroup!=='pass'?'当前筛选条件下暂无入选股票':limited?'当前市值范围内暂无入选股票':'暂无入选股票');
    $('instruments').innerHTML='<div class="blank">'+message+
      '<br><button id="screenEmptyOpen">'+(limited?'调整市值范围':'打开选股')+'</button></div>';
    $('screenEmptyOpen').onclick=()=>$('screenOpen').click();
  }
  const pickLabel=$('screenOpen').dataset.preview==='true'?' 只初选':' 只入选';
  $('listCount').textContent=tab==='screen'&&pickNotice?pickNotice:
    ids.length+(tab==='index'?' 个指数':tab==='screen'?pickLabel:' 个标的');
  if(account)renderProfileStatus(false);
  $('editList').hidden=tab==='index'||!ids.length;
  $('editList').innerHTML=tab==='history'?'清空记录':editing?'完成':icon('edit',15)+'编辑自选';
  if(tab==='screen')$('editList').textContent=limited?'调整市值范围':'查看规则与结果';
}
// The last traded bar can precede both the market snapshot and the live quote.
// A deadline can also pass without the catalog or the selected symbol changing.
let barNotice='';
function stampQuote(notice){
  if(notice===barNotice)return;
  if(notice!==undefined)barNotice=notice;
  const single=chart.cycle==='day'&&isolatedClose(chart.item);
  const stamp=$('barStamp'),day=single?.day||chart.rows?.at(-1)?.[0];
  if(!stamp||!day)return;
  if(single){
    stamp.dateTime=day;
    stamp.textContent=quoteDate(day)+(single.move?' 独立收盘':' 仅收盘')+(barNotice?' · '+barNotice:'');
    stamp.classList.toggle('pending',!!barNotice);
    stamp.title=$('quote').title;
    return;
  }
  const behind=day<window.asof,unit=CYCLES[chart.cycle].unit+'K';
  const preview=chart.item?.previewRow&&day===chart.item.last;
  const prior=chart.hasPriorCloseOnly?.(day);
  const session=chart.cycle==='day'&&dailySession(chart.item);
  const pending=preview&&view.adjustmentNote?.(chart.item);
  const directory=view.directoryStatus?.(chart.item);
  const status=barNotice||(prior?'源记录':directory)||(session?'历史':pending?'待复权':preview?'预览':behind?'末次':'');
  const caption=quoteDate(day)+' '+(status||unit);
  stamp.dateTime=day;
  stamp.textContent=caption;
  stamp.classList.toggle('pending',!!status&&status!==directory&&status!=='预览'&&status!=='历史');
  stamp.title=unit+(prior?' 源记录 · CTA 仅有前收 ':session||directory?' 历史价量 ':' 最新有效交易日 ')+day+' 美东'+
    (directory?' · '+chart.item.identityIssue:'')+
    (session?' · '+session.title:behind?' · 行情截至 '+window.asof:'')+
    (preview?' · '+view.title(chart.item,'source'):'')+
    (barNotice?' · '+barNotice:'');
}
// Render trading-day quotes independently from the date, adjustments and
// crosshair of the historical candles. A tick never replaces a catalog row.
let streamMarkup='';
function panel(t,q){
  const ref=q.ref,kind=trend(q.pct),[o,h,l]=q.range||[];
  const stat=(name,value,color='',tip='')=>'<div class="metric" title="'+escapeHTML(tip)+'"><small>'+name+
    '</small><b class="'+color+'">'+value+'</b></div>';
  const level=(label,n)=>stat(label,price(n),ref&&n?trend(priceDelta(n,ref)):'');
  const cap=t.isolatedClose?null:capValue(t);
  const stamp=q.live?'live':q.delayed?'delay':'stored';
  return '<div class="value '+kind+'" title="'+escapeHTML(q.title)+'">'+
    '<div class="barPrice"><strong>'+price(q.price)+'</strong><time class="streamStamp '+stamp+'">'+
    q.label+' '+q.stamp+'</time></div><span>'+priceDiff(q.price,ref)+'<br>'+
    (ref?percent(q.pct):'<small class="quoteUnit">暂无可比前收</small>')+'</span></div>'+
    '<div class="stats">'+level('今开',o)+level('最高',h)+level('最低',l)+
    stat(q.precise?'精确前收':'前收',q.precise?escapeHTML(q.precise):price(ref),'',q.isolated?q.title:'')+
    (isIndex(t)?'':stat('成交量',volume(q.volume),'',q.title)+stat('收盘市值',view.capText(cap),'',
    view.capTitle(cap,t.last,capBatch?.asOf,capBatch?.source)))+'</div>';
}
function primary(t){
  if(!live||t.id!==selected||!minutes?.liveHeader())return null;
  // Changing the historical chart basis does not change the live session.
  const current=byId.get(t.id);
  if(!current||current.securityId!==t.securityId||(current!==t&&current.confirmed!==t))return null;
  const q=live.quote(current);
  return q&&minutes.current(q)?q:null;
}
function streamPanel(t){
  const q=primary(t),area=$('streamPanel');
  chart.markMarket(q,t.previewRow?'source':priceMode);
  if(!area||!q){
    if(!!area!==!!q)drawQuote(t);
    return;
  }
  const html=panel(byId.get(t.id),q);
  if(streamMarkup!==html){
    area.innerHTML=streamMarkup=html;
    $('quote').title=q.title;
  }
}
function streamTape(){
  if(!live)return;
  for(const b of $('tape').querySelectorAll('.ticker')){
    const t=byId.get(b.dataset.id);
    if(!t)continue;
    const {label,amount,text,cl,title}=tapeQuote(t,live.quote(t));
    if(!label&&!b.dataset.feed)continue;
    if(label)b.dataset.feed=label;else delete b.dataset.feed;
    const value=b.querySelector('strong'),pct=b.querySelector('b');
    if(value.textContent!==amount)value.textContent=amount;
    if(pct.textContent!==text){pct.textContent=text;pct.className=cl}
    b.title=title;
  }
}
function streamList(){
  if(tab!=='watch'||editing||!minutes?.watchingLive()||document.querySelector('.watchMoving'))return;
  const rows=minutes.visibleRows();
  if(!rows.length)return;
  const status=live.status(),date=$('watchDate');
  date.textContent=status||date.dataset.session;
  date.title=date.dataset.session+' · '+(status||'按最新成交时间显示，蓝点表示近期推送');
  const timed=new Map();
  for(const el of rows){
    const id=el.dataset.id,t=byId.get(id);
    if(!t)continue;
    const row=minutes.watch(t);
    if(!row)continue;
    timed.set(id,row);
    const value=el.querySelector('.price'),pct=el.querySelector('.pill');
    const p=price(row.close),ret=percent(row.pct);
    if(value.textContent!==p)value.textContent=p;
    if(pct.textContent!==ret){pct.textContent=ret;pct.className='pill '+trend(row.pct)}
    if(value.dataset.stamp!==row.stamp)value.dataset.stamp=row.stamp;
    if(pct.dataset.feed!==row.label)pct.dataset.feed=row.label;
    const title=listingTitle(t,row.title)+' · 拖动排序，右键置顶或置底';
    if(el.title!==title)el.title=title;
  }
  if((sortBy==='close'||sortBy==='pct')&&!$('instruments').contains(document.activeElement)){
    // Ordering is global, even though only visible rows need DOM updates.
    const value=id=>{
      if(!timed.has(id))timed.set(id,minutes.watch(byId.get(id)));
      return timed.get(id)?.[sortBy];
    };
    for(let i=1;i<visibleIds.length;i++){
      const a=value(visibleIds[i-1]),b=value(visibleIds[i]);
      if(b!=null&&(a==null||direction*(a-b)>0)){drawList();break}
    }
  }
}
function streamUpdate(){
  if(chart.item?.id===selected&&$('quote').firstElementChild){
    minutes?.pulse();
    streamPanel(chart.item);
  }
  streamTape();streamList();
}
function drawQuote(t){
  const cycle=CYCLES[chart.cycle],r=chart.rows.at(-1);
  // Historical and adjusted views can deliberately use the frozen series.
  // The header still identifies today's listing for that exact security.
  const current=byId.get(t.id);
  const label=current?.confirmed===t&&current.listingChange?current:t;
  const exchange=label.listingChange?.exchange||label.exchange;
  const identity='<div class="identity" title="'+escapeHTML(listingTitle(label))+'">'+companyMark(t)+
    '<div class="assetName"><div class="miniTitle">'+escapeHTML(t.symbol)+starButton(t.id)+
    '</div><small class="ellipsis">'+escapeHTML(label.short)+' · '+escapeHTML(exchange||'指数')+
    '</small></div></div>';
  $('quote').classList.toggle('longPrices',!!r&&r.slice(1,5).some(value=>value>=1000));
  const q=primary(t);
  if(live)chart.markMarket(q,t.previewRow?'source':priceMode);
  $('quote').setAttribute('aria-live',q?'off':'polite');
  const detail=q?null:minutes?.header(t);
  const single=!q&&!detail&&chart.cycle==='day'&&isolatedClose(t);
  if(q||single){
    if(single){
      const history=r?'图至 '+quoteDate(r[0]):'暂无历史日线';
      const move=single.move;
      const delta=move?'源价 '+percent(move.pct):'涨跌 —';
      $('quote').innerHTML=identity+'<div class="value '+(move?trend(move.pct):'flat')+'"><div class="barPrice"><strong>'+
        price(single.close)+'</strong><time id="barStamp"></time></div><span>'+delta+'<br><small class="quoteUnit">'+
        history+'</small></span></div>';
      $('quote').title=listingTitle(t,priorQuote(t).title)+(r?' · 图表截至 '+r[0]:'');
      stampQuote();
      document.title=t.symbol+' '+label.short+' · 美国梦';
      return;
    }
    streamMarkup=panel(byId.get(t.id),q);
    $('quote').innerHTML=identity+'<div id="streamPanel">'+streamMarkup+'</div>';
    $('quote').title=q.title;
    document.title=t.symbol+' '+label.short+' · 盘中 · 美国梦';
    return;
  }
  if(detail){
    $('quote').innerHTML=identity+detail;
    $('quote').title='分时原始报价 · 美东时间 · '+(isIndex(t)?'指数点位':'美元')+' · 可能延迟';
    document.title=t.symbol+' '+label.short+' · 分时 · 美国梦';
    return;
  }
  const session=chart.cycle==='day'&&dailySession(t);
  const directory=view.directoryStatus?.(t);
  if(!r){
    $('quote').title=directory?view.title(t,quoteMode()):session?session.title:'暂无有效 K 线';
    $('quote').innerHTML=identity+
      (session||directory?'<div class="value flat"><strong>—</strong><span>'+(directory||session.card)+'</span></div>':'');
    document.title=t.symbol+' '+label.short+' · 美国梦';
    return;
  }
  const [,o,h,l,c,v]=r,unverified=t.identityIssue||(chart.cycle==='day'&&t.pair&&t.pct==null);
  const i=chart.rows.length-1,prior=t===chart.item&&(chart.priorSpan?.(i)??(chart.hasPriorCloseOnly?.(r[0])?r[0]:''));
  const dailyPrior=chart.cycle==='day'&&prior===r[0];
  const verified=t===chart.item&&chart.dailyMove?.(i);
  // Mask only the current card, not a historical hover or a deliberate
  // switch to verified history for a stock that has a preview.
  const missingDaily=!directory&&chart.cycle==='day'&&(lateIndex(t)||missingStocks.has(t)||r[0]<previewDay&&!byId.get(t.id)?.previewRow);
  const later=chart.laterPrior?.(i),held=prior||later;
  const warning=[directory&&t.identityIssue,
    missingDaily&&!session?window.asof+(previewDay?' 暂无收盘预览':isIndex(t)?' 暂无指数日线':' 日线待补')+'，显示末次日线':'',
    held?chart.dailyNote(i):t.previewRow?view.title(t,quoteMode()):'',
    later&&later===session?.receiptDay?'':session?.title,
    session||!held&&!t.previewRow?view.adjustmentNote?.(t):'',t.quoteGap].filter(Boolean).join(' · ');
  const pc=unverified||prior||missingDaily||session?null:chart.previousClose(i),diff=verified?.pct??change(c,pc),cl=trend(diff);
  const field=value=>dailyPrior||onlyClose(r)?'—':price(value);
  const move=session?session.card:
    prior&&!verified?.official?(dailyPrior?'有成交量<br>CTA 仅有前收':chart.cycle==='day'?'前收待核<br>暂不比较':cycle.unit+'线<br>价格待核'):
    missingDaily?(previewDay?'暂无预览':'缺当日日线')+'<br>涨跌 —':
    (verified?.net??priceDiff(c,pc))+'<br><small class="quoteUnit">'+(verified?.feed??cycle.unit)+'</small>'+percent(diff);
  const prefix=chart.cycle==='day'?'':cycle.unit;
  const metric=(label,value,color='',tip='')=>'<div class="metric" title="'+tip+'"><small>'+label+'</small><b class="'+color+'">'+value+'</b></div>';
  const cmp=n=>prior||pc==null||verified?.preciseClose?'':trend(priceDelta(n,pc));
  const amount=capValue(t);
  const hold=capBatch?.capReview?.[t.id];
  const note=amount==null && hold?.[0] && hold[0]===t.securityId && capBatch.day===t.last &&
    capBatch.version===catalogVersion && capBatch.identityRevision===identityRevision?hold[1]:'';
  const cap=isIndex(t)?'':metric('市值 · 美元',note?'待核':view.capText(amount),'',
    escapeHTML(note||view.capTitle(amount,t.last,capBatch?.asOf,capBatch?.source)));
  let volumeNote=chart.cycle!=='day'?'':t.repairedZeroDay===r[0]?
    ' · 原零成交记录已订正，收盘价和成交股数已与 Nasdaq 核对':
    t.volumeDay===r[0]?' · Nasdaq 逐股成交量':'';
  const review=capBatch?.volumeReview?.[t.id],baseDay=capBatch?.volumeDay;
  if(chart.cycle==='day'&&t.securityId&&!t.identityIssue&&Array.isArray(review)&&
      review[0]===t.securityId&&typeof review[1]==='string'&&review[1]&&
      (capBatch.source==='Nasdaq'||(capBatch.source==='Tencent'&&capBatch.volumeSource==='Nasdaq'))&&
      capBatch.version===catalogVersion&&capBatch.identityRevision===identityRevision&&
      baseDay>=t.first&&baseDay>=(t.issueStart||'')&&baseDay<=r[0]){
    volumeNote+=(baseDay===r[0]?' · ':' · 历史成交量 · ')+escapeHTML(review[1]);
  }
  $('quote').innerHTML=identity+
    '<div class="value '+cl+'" title="'+barDates(r)+' · '+(warning||cycle.unit+'涨跌幅 · '+(isIndex(t)?'点':'USD'))+'">'+
    '<div class="barPrice"><strong>'+price(dailyPrior?null:c)+'</strong><time id="barStamp"></time></div>'+
    '<span>'+move+'</span></div>'+
    '<div class="stats">'+metric(prefix+'开盘',field(o),cmp(o))+metric(prefix+'最高',field(h),cmp(h))+metric(prefix+'最低',field(l),cmp(l))+
    (verified?metric(verified.preciseClose?'精确比较价':verified.factor===1?'上日比较价':'合股比较价',verified.value,'',warning):
      metric(cycle.previous,price(pc),'','前一根'+cycle.unit+'K收盘价'))+
    metric(session?'历史量':verified?.priceOnly?'源成交量':prefix+'成交量',volume(v),'',
      v==null?'指数不提供成交量':volume(v)+'股'+volumeNote+(verified?.priceOnly?' · 成交量沿用源日线':''))+cap+'</div>';
  $('quote').title=(session||directory?'历史':'最新')+cycle.unit+'线 '+barDates(r)+(isIndex(t)?'':' · 美元')+(warning?' · '+warning:'');
  stampQuote();
  document.title=t.symbol+' '+label.short+' · 美国梦';
}
function errorNotice(text,fn){
  $('notice').hidden=false;$('notice').innerHTML=text+'<button>重新加载</button>';
  $('notice').querySelector('button').onclick=fn;
}
function isolateSelection(id){
  const t=byId.get(id);
  ++requestNo;selected='';chartPending='';isolatedSelection=id;
  chartRead?.abort();
  valuations?.reset();minutes?.loading(null);
  chart.install(null,[]);
  $('photo').disabled=$('eventsOpen').disabled=$('basis').disabled=true;
  $('adjustTools').hidden=true;
  $('quote').textContent=$('quote').title='';
  document.title='证券身份待核 · 美国梦';
  const notice=$('notice');
  notice.hidden=false;
  notice.textContent=id.slice(2)+' 的证券身份无法确认，请重新选择。';
  if(t?.securityId&&!t.identityIssue){
    notice.innerHTML=escapeHTML(t.symbol)+' 的证券身份已变更或原记录缺少身份信息。'+
      '<button>查看当前证券 '+escapeHTML(t.short)+'</button>';
    notice.querySelector('button').onclick=()=>select(id);
  }
}
function staleLocalBars(reply){
  // A correction can change the local OHLCV without appending a bar.
  return !publishedTerminal&&reply.volumeRevision!==undefined&&reply.volumeRevision!==volumeRevision;
}
// A missing manifest is a market-wide limitation, not a dated action for
// every stock. Keep its coverage cutoff and all genuine issue-level blocks.
function issueLedger(ledger,last){
  if(!ledger||ledger.through>=last)return ledger;
  const global=['公司行动清单尚未覆盖当日','尚无公司行动清单','公司行动数据校验失败','缺少公司行动'];
  const local=([day,message])=>day!==last||!global.includes(message);
  return {...ledger,issues:ledger.issues?.filter(local),blocked:ledger.blocked?.filter(local)};
}
// A symbol change cancels only the chart, not the whole market refresh.
async function chartInputs(t,entry,parent){
  const controller=chartRead=new AbortController(),signal=controller.signal;
  const cancel=()=>controller.abort();
  if(parent?.aborted)cancel();
  else parent?.addEventListener('abort',cancel,{once:true});
  const timer=parent?null:setTimeout(cancel,20000);
  try{
    const key=encodeURIComponent(t.id);
    const inputs=await Promise.all([
      entry?.reply||load('/api/bars?id='+key,{signal}),
      isIndex(t)?null:load('/api/actions?id='+key,{signal}).catch(()=>null)
    ]);
    if(signal.aborted)throw signal.reason;
    return inputs;
  }catch(error){
    cancel();
    throw error;
  }finally{
    if(!parent)clearTimeout(timer);
    parent?.removeEventListener('abort',cancel);
    if(chartRead===controller)chartRead=null;
  }
}
// Only after checking the generation, issue and history boundaries can a
// selected instrument recover its price independently of the comparison pair.
function recoverQuote(t,entry){
  if(!t.pair||t.previewRow||t.identityIssue)return t;
  const row=entry.reply.rows.findLast(r=>r[5]>0);
  // A plausible date inside the catalog can still be a different trade.
  if(!t.quoteGap){
    if((row?.[0]??null)===t.quoteDay&&(t.close==null||priceDelta(row[4],t.close)===0))return t;
    clearComparison(t,'报价基准有误');
  }
  if(t.quoteDay||!row)return t;
  const [day,o,h,l,c,v]=row;
  if(!t.securityId||row[7]||!catalogDay(day)||day<t.first||day>t.last||
     day<(t.issueStart||'')||day<(entry.ledger?.usableFrom||'')||!Number.isSafeInteger(v)||
     ![o,h,l,c].every(Number.isFinite)||l<=0||Math.min(o,c)<l||Math.max(o,c)>h||
     day===t.last&&priceDelta(c,t.catalogClose)!==0)throw Error('日线与证券或价格不一致');
  view.apply(t,[day,c,null,null,t.quoteGap],quoteMode());
  const project=t.retryPreview;
  delete t.retryPreview;
  if(project)t=project(t);
  byId.set(t.id,t);
  return t;
}
async function select(id,remember=true,refresh=false,sequence=false,options){
  let t=byId.get(id);if(!t)return;
  if(id!==selected)hidePreview='';
  const base=t.confirmed||t,previous=selected;
  const req=++requestNo;selected=id;chartPending='';isolatedSelection='';
  chartRead?.abort();
  live?.pick(id);
  valuations?.reset();
  minutes?.loading(t);
  $('notice').hidden=false;$('notice').textContent='正在读取 '+t.symbol+'…';
  if(!refresh){
    if(!sequence)screenSequence=null;
    closePopups();showList(false);
    // Opening a result can also switch the sidebar from another tab or group.
    if(tab==='screen'&&(drawnGroup!==pickGroup||drawnSort!==sortBy))drawList(false);
    for(const el of document.querySelectorAll('.ticker,.listRow')){
      if(el.dataset.id!==previous&&el.dataset.id!==id)continue;
      const active=el.dataset.id===id;
      el.setAttribute('aria-current',String(active));
      if(el.classList.contains('listRow'))el.classList.toggle('selected',active);
    }
    updateBrowse();
  }else reviewUI?.render();
  $('quote').textContent=$('quote').title='';$('photo').disabled=true;
  $('eventsOpen').disabled=$('basis').disabled=true;
  $('eventsOpen').classList.toggle('warn',false);
  $('eventsOpen').setAttribute('aria-label','除权记录');
  $('dateWindow').textContent=$('flags').textContent='';
  $('hover').hidden=true;
  try{
    let entry=cache.get(id);
    if(entry&&staleLocalBars(entry.reply)){
      cache.delete(id);
      entry=null;
    }
    if(!entry||(!entry.ledger&&!isIndex(t))){
      const [reply,ledger]=await chartInputs(t,entry,options?.signal);
      if(req!==requestNo)return;
      if(options?.signal?.aborted)throw options.signal.reason;
      if(reply.version!==catalogVersion||staleLocalBars(reply)||(ledger&&ledger.version!==catalogVersion)||
         (catalogRevision&&(reply.cloudRevision!==catalogRevision||ledger&&ledger.cloudRevision!==catalogRevision))){
        if(refresh)throw Error('行情版本已更新，请重试');
        await refreshCatalog();return;
      }
      if(!view.verify(base,reply,ledger,basisRevision,identityRevision))throw Error('日线与证券或公司行动版本不一致');
      entry={reply,ledger:issueLedger(ledger,base.last)};
      if(!cache.has(id)&&cache.size>=48)cache.delete(cache.keys().next().value);
      cache.set(id,entry);
    }
    if(req!==requestNo)return;
    const ledger=entry.ledger,available=ledger?.through>=base.last;
    const {pair,close,pct,quoteDay,previewMove}=t;
    const modeChanged=appliedMode!==quoteMode();
    t=recoverQuote(t,entry);
    if(t.officialMove&&!view.matchesOfficial?.(t,entry.reply.rows,ledger)){
      delete t.officialMove;
      drawList(false);
      if(!$('dropdown').hidden)renderResults(false);
    }else if(t.quoteGap&&!$('dropdown').hidden)renderResults(false);
    const canPreview=!!t.previewRow&&(isIndex(t)||chart.cycle==='day');
    const preview=canPreview&&(isIndex(t)||hidePreview!==id);
    const shown=preview?t:base;
    if(!isIndex(t)&&basisRevision&&priceMode!=='source'&&!ledger&&!preview)throw Error('未取得同版公司行动');
    const mode=preview?'source':available?priceMode:'source';
    updateReturns();
    const raw=entry.reply.rows,daily=view.verifiedVolume(base,raw,capBatch,catalogVersion,identityRevision);
    if(t.previewRow&&raw.at(-1)?.[4]!==base.close)throw Error('收盘预览与历史基准不一致');
    shown.volumeDay=daily!==raw?capBatch.volumeDay:null;
    const extension=t.previewRow?(t.previewRows||[t.previewRow]):[];
    const rows=view.series(preview?[...daily,...extension]:daily,ledger,mode,adjustedDaily);
    const move=shown.previewMove;
    view.compare(shown,rows,mode);
    if(move&&!shown.previewMove&&byId.get(id)===shown){
      const field=move.priceOnly?'priceMoves':move.feed==='源价'?'sourceMoves':'moves';
      if(window.closingCoverage?.[field])window.closingCoverage[field]--;
      updatePanel.recount?.();
      if(!$('dropdown').hidden)renderResults(false);
    }
    $('adjustTools').hidden=isIndex(t);
    $('eventsOpen').disabled=false;
    $('previewBasis').hidden=!canPreview;
    $('basis').value=preview?'preview':mode;$('basis').disabled=!available;
    const pendingActions=view.adjustmentNote?.(t);
    chart.actionThrough=!isIndex(t)&&ledger&&!available&&priceMode!=='source'?ledger.through||'':null;
    // Older ledgers did not distinguish informational notes from blocks.
    const identityWarning=view.directoryStatus?.(t)?'':t.identityIssue;
    const notes=view.actionNotes?.(t,ledger)??ledger?.issues;
    const blocked=!!(identityWarning||(ledger?.blocked??notes)?.length);
    $('eventsOpen').classList.toggle('warn',!!pendingActions||blocked);
    $('eventsOpen').setAttribute('aria-label',pendingActions?'除权记录，'+pendingActions:
      blocked?'除权记录，含待核事项':notes?.length?'除权记录，含备注':'除权记录');
    chart.actionWarning=isIndex(t)?'':preview?'收盘预览 · 源行情':identityWarning||(!available?'复权数据未就绪':
      rows.length&&rows.length<raw.length?'已隔离存疑区间 · 自 '+rows[0][0]+' 起':blocked?'含待核记录':'');
    if(remember){
      recent=lists.visit(id);
      // Browsing '最近' cannot move each visited item to the head of the active list.
      if(tab==='history')historyOrder=[...recent.filter(key=>!historyOrder.includes(key)),...historyOrder.filter(key=>recent.includes(key))];
      if(location.hash.slice(1)!==encodeURIComponent(id))history.replaceState(null,'','#'+encodeURIComponent(id));
    }
    const old=refresh&&chart.item?.id===id&&chart.rows.length?{n:chart.n,first:chart.rows[chart.start][0],
      latest:chart.start+chart.n===chart.rows.length,auto:chart.start===chart.defaultStart}:null;
    chart.install(shown,rows,entry.reply);showConflict();drawQuote(shown);
    // An ordinary screen walk only changes the selected row and seen marker.
    // A recovered quote or new comparison basis can also change list order.
    if(tab!=='screen'||refresh||modeChanged||t.pair!==pair||t.close!==close||
       t.pct!==pct||t.quoteDay!==quoteDay||t.previewMove!==previewMove)drawList(false);
    if(chart.rows.length)valuations?.install(t,catalogVersion,catalogRevision,window.asof,
      conflictDay===t.last&&conflicts.has(t.id)||priorCloseOnly(t),ledger);
    minutes?.install(t,t.previewRow?[...raw,...extension]:raw,ledger);
    if(!chart.rows.length){
      const pending=(view.laterGap??view.laterPrior)?.(shown,window.asof);
      const session=dailySession(shown);
      $('notice').textContent=isolatedClose(shown)?'当日收盘价已核实，暂无可绘制的历史日线。':
        session?session.title+'，暂无可绘制的历史日线。':
        pending&&view.missingDay?.(shown,pending)?view.gapText(shown,pending)+'。':
        pending?pending+' 有成交量，CTA 仅有前收，暂无可核实的 K 线。':
        ledger?.usableFrom?'证券或复权资料待核实，暂不绘制存疑区间。':'当前仅有零成交记录，暂无可核实的 K 线。';
      $('volumeCheck').disabled=true;return;
    }
    if(old&&(!old.latest||!old.auto)){
      const i=old.latest?chart.rows.length-old.n:chart.rows.findIndex(r=>r[0]>=old.first);
      chart.setWindow(Math.max(0,i),old.n);
    }
    $('notice').hidden=true;$('photo').disabled=false;
    reviewUI?.chartReady();
    $('volumeCheck').disabled=isIndex(t);
    $('volLabel').title=isIndex(t)?'指数数据无成交量':'';
    $('volLabel').classList.toggle('disabled',isIndex(t));
    if(!refresh){
      const list=$('instruments'),row=list.querySelector('.selected');
      if(row&&row!==document.activeElement&&list.contains(document.activeElement))row.focus({preventScroll:true});
      row?.scrollIntoView({block:'nearest'});
    }
  }catch(e){
    if(req!==requestNo)return;
    chart.install(null,[]);
    chartPending=id;
    if(!options?.signal?.aborted)console.error(e);
    errorNotice('未能读取 '+t.symbol+' 日线，请稍后重试。',()=>select(id));
  }
}
const lookup=window.companySearch.createLookup(byId,group=>
  group==='index'?PRIORITY.filter(k=>k[0]==='i'):[...recent,...DEFAULTS,...TICKERS]);
function renderResults(reset=true){
  const term=query.value.trim();
  if(reset){focusRow=0;$('results').scrollTop=0}
  const matches=lookup(term,filter);
  found=matches.slice(0,100);
  focusRow=Math.max(0,Math.min(focusRow,found.length-1));
  $('resultTitle').textContent=term?(matches.length>100?'前 100 条匹配 · 可输入更多字符':'找到 '+matches.length+' 个标的'):(filter==='index'?'主要指数':'常用标的');
  $('results').innerHTML=found.map((t,i)=>{
    const quote=priorQuote(t),row=quote||t;
    return '<div role="option" id="result'+i+'" class="result '+(i===focusRow?'focused':'')+'" data-k="'+i+'" data-id="'+t.id+'" aria-selected="'+(i===focusRow)+'">'+companyMark(t)+
    '<div class="labels"><strong class="ellipsis">'+escapeHTML(t.symbol)+'<span>'+escapeHTML(quote?.name||view.subtitle(t,window.asof))+'</span></strong><small class="ellipsis">'+escapeHTML(t.listingChange?.name||t.name)+'</small></div>'+
    '<span class="type">'+(cats[t.category]||'证券')+'</span><span class="resultQuote" title="'+escapeHTML(listingTitle(t,quote?.title||view.title(t,quoteMode())))+'">'+
    (quote?.sessionDate&&row.close!=null?'历史 ':'')+price(row.close)+'<small class="'+trend(row.pct)+'">'+(quote?.sessionDate?quote.sessionDate+' ':'')+
    (quote?.note||percent(row.pct))+'</small></span>'+starButton(t.id)+'</div>';
  }).join('')||'<div class="blank">没有匹配的标的<br>可试试代码、英文名、中文名或拼音首字母</div>';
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
function showList(open,restoreFocus=false){
  const wasOpen=!$('shade').hidden;
  if(open)reviewUI?.close();
  $('showList').setAttribute('aria-expanded', String(open));
  $('shade').hidden=!open;
  $('side').classList.toggle('shown',open);
  if(open){
    checkAccountList();
    $('side').focus({preventScroll:true});
  }else if(wasOpen&&restoreFocus)$('showList').focus({preventScroll:true});
  if(open!==wasOpen)minutes?.scheduleWatch();
}
$('dock').onclick=()=>{
  const switching=!$('reviewPane').hidden&&matchMedia('(max-width:1399px)').matches;
  if(switching){reviewUI?.close();document.body.classList.remove('listCollapsed')}
  const collapsed=switching?false:document.body.classList.toggle('listCollapsed'),dock=$('dock');
  dock.title=collapsed?'展开行情列表':'收起行情列表';
  dock.setAttribute('aria-label',dock.title);
  dock.setAttribute('aria-expanded',String(!collapsed));
  dock.innerHTML=icon(collapsed?'undock':'dock');
  if(!collapsed)checkAccountList();
  minutes?.scheduleWatch();
};
$('showList').onclick=()=>showList($('shade').hidden,true);
$('shade').onclick=()=>showList(false,true);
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
    if(next!=='screen')reviewUI?.setOpen(false);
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
  if($('basis').value==='preview'){hidePreview='';select(selected,false,true);return}
  if(byId.get(selected)?.previewRow)hidePreview=selected;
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
    recent=lists.visit(null);historyOrder=recent.slice();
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
    else if(!$('shade').hidden)showList(false,true);
    else if(reviewUI?.close(true))return;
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
    if(open&&btn==='updates')marketSync.check();
  };
}
const rangeButtons=Array.from($('ranges').querySelectorAll('button'));
for(const b of rangeButtons)$('rangeChoice').add(new Option(b.textContent,b.dataset.months));
function rememberScale(){
  put('chartScale',{cycle:chart.cycle,ranges:chart.ranges});
}
function syncScale(){
  const {unit,min}=CYCLES[chart.cycle];
  const showingK=$('minutePanel').hidden;
  for(const b of $('cycles').querySelectorAll('button')){
    const active=b.dataset.cycle===chart.cycle;
    b.classList.toggle('on',active);b.setAttribute('aria-pressed',String(showingK&&active));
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
  if(byId.get(selected)?.previewRow&&!isIndex(byId.get(selected)))return select(selected,false,true);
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
let catalogVersion=-1,catalogRevision='',volumeRevision=0,loadNumber=0;
function renderProfileStatus(refreshReview=true){
  const button=$('watchSync'),state=account.status(),problem=account.problem?.();
  button.hidden=!problem&&tab!=='watch'&&(state==='saved'||state==='defaults');
  button.dataset.state=state;
  button.textContent=problem?'待处理':{saved:'已同步',defaults:'默认自选',saving:'同步中',pending:'待同步',offline:'离线'}[state];
  button.title=problem||(state==='defaults'?'云端还没有自选列表，点击重新检查':
    state==='pending'?'修改暂未保存，请保持此页打开，点击重试':'自选和偏好随账号同步，点击立即检查');
  button.setAttribute('aria-label',problem||(state==='defaults'?'默认自选，点击检查云端':'账号资料'+button.textContent+'，点击同步'));
  if(refreshReview)reviewUI?.render();
}
if(account){
  window.addEventListener('profile-status',renderProfileStatus);
  window.addEventListener('profile-notice',e=>{renderProfileStatus();notify(e.detail)});
  $('watchSync').onclick=async()=>{
    const saved=await (account.resolve?.()??account.check());
    if(saved)notify(account.status()==='defaults'?'云端还没有自选列表，当前显示默认自选':
      '自选和偏好已同步 · '+watch.length+' 个标的');
    else notify(account.problem?.()||(account.dirty()?'暂未保存，请保持此页打开，稍后自动重试':'暂未连接，将自动重试'));
  };
}
function applyAccount(keys,initial=false){
  if(!byId.size)return;
  if(keys.includes('watch'))watch=lists.list('watch');
  if(keys.includes('recent')){
    recent=lists.list('recent');
    historyOrder=account?recent.slice():[...recent.filter(id=>!historyOrder.includes(id)),...historyOrder.filter(id=>recent.includes(id))];
  }
  if(keys.includes('prefs')){
    Object.assign(prefs,initialPrefs,get('prefs',{}));
    updatePrefs(false);
  }
  if(keys.includes('screenCapRange'))window.dispatchEvent(new CustomEvent('profile-cap'));
  if(keys.includes('reviewProgress'))reviewUI?.restore();
  if(keys.includes('showSignals'))reviewUI?.attachSignals();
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
  if(mode!==priceMode){
    // The chart can be loading or isolated after a ticker change. Its
    // successful installation must not be a prerequisite for list prices.
    updateReturns();
    drawList();
    if(!$('dropdown').hidden)renderResults(false);
  }
  if(keys.includes('watch')||keys.includes('recent')){
    reviewUI?.render();
    if(mode===priceMode&&((tab==='watch'&&keys.includes('watch'))||(tab==='history'&&keys.includes('recent'))))drawList();
    for(const star of document.querySelectorAll('button[data-pin]')){
      const saved=watch.includes(star.dataset.pin);
      star.classList.toggle('favorite',saved);
      star.title=saved?'移出自选':'加入自选';
      star.setAttribute('aria-label',star.title);
    }
  }
  if(chart.item?.id===selected){
    if(mode!==priceMode||(scale&&byId.get(selected)?.previewRow))select(selected,false,true);
    else if(scale)drawQuote(chart.item);
  }
}
function catalogDay(day){
  if(typeof day!=='string'||!/^\d{4}-\d\d-\d\d$/.test(day))return false;
  const time=Date.parse(day);
  return Number.isFinite(time)&&new Date(time).toISOString().slice(0,10)===day;
}
const shortName=name=>name.replace(/\s+(-\s+)?(Common Stock|Ordinary Shares|Class [A-Z] Common Stock|American Depositary Shares).*$/i,'');
function listingLabels(t,directory){
  const next=t.listingChange;
  if(!next)return t;
  // Preserve aliases bound to the original catalog. New labels must match the
  // full current name, venue and class. Historical exports still use t.name.
  const labels=window.companySearch.labels({...t,name:next.name,exchange:next.exchange},directory);
  const en=normal(next.name);
  t.short=labels[0]||(en===t.en?t.short:shortName(next.name));
  t.labels=[...new Set([...t.labels,t.en,...labels.map(normal)])];
  t.en=en;
  return t;
}
function clearComparison(t,note){
  t.quoteGap=note;
  t.prev=null;
  view.apply(t,[null,null,null,null,note],quoteMode());
}
function catalogQuote(t,pair,mode,validDay){
  // The catalog tail alone can be a zero-volume placeholder.
  t.catalogClose=t.close;
  if(pair!=null){
    try{
      if(!Array.isArray(pair)||pair.length!==5||typeof pair[4]!=='string'||
         (pair[0]===null?pair[1]!=null:!validDay(pair[0]))||
         pair[0]&&pair[1]==null&&!view.priorDay?.(t,pair[0])&&!pair[4].includes('CTA')||
         pair[1]==null&&pair[2]!=null||pair[2]==null&&pair[3]!=null||
         pair[0]===t.last&&pair[1]!=null&&priceDelta(pair[1],t.close)!==0)
        throw Error('报价基准与目录不符');
      view.apply(t,pair,mode);
      return;
    }catch{/* Only this comparison is unusable. The daily bars have their own checks. */}
  }
  clearComparison(t,pair==null?'缺少比较基准':'报价基准有误');
}
async function refreshCatalog(initial=false,options,update){
    const sequence=++loadNumber;
    const [payload,directory,basis,marketCaps]=await Promise.all([
      load('/api/instruments',options),marketRead(signal=>window.companySearch.load(signal),options?.signal).catch(()=>({})),
      load('/api/quotes',options).catch(()=>null),load('/api/market-caps',options).catch(()=>null)]);
    const preview=payload.previewDay?await load('/api/close-preview',options):null;
    if(options?.signal.aborted)throw options.signal.reason;
    if(sequence!==loadNumber)return;
    const dates=new Map();
    function validDay(day){
      if(!dates.has(day))dates.set(day,catalogDay(day));
      return dates.get(day);
    }
    if(payload.previewDay&&(!preview||!validDay(preview.day)||preview.day!==payload.previewDay||preview.day<=payload.asof||
       preview.cloudRevision!==payload.cloudRevision||preview.baseDay!==payload.asof||
       preview.baseIdentity!==payload.identityRevision||preview.baseVersion!==payload.version||
       !Number.isSafeInteger(preview.version)||preview.version<=payload.version||!preview.rows||
       typeof preview.rows!=='object'||Array.isArray(preview.rows)))throw Error('收盘预览与正式行情版本不符');
    let extend;
    if(preview?.trail!==undefined){
      if(typeof view.closingSeries!=='function'||typeof chart.isPreviewBar!=='function'||
         typeof window.marketSessions?.previewDay!=='function')
        throw Error('收盘预览组件版本不一致，请确认修改已保存后整页刷新并重新登录');
      extend=view.closingSeries(preview,payload.marketHours);
    }
    const nextVolumeRevision=payload.volumeRevision||0;
    if(!Array.isArray(payload.items)||!payload.items.length||!validDay(payload.asof)||!Number.isSafeInteger(payload.version)||
       basis&&(!basis.quotes||typeof basis.quotes!=='object'||Array.isArray(basis.quotes))||
       (payload.identityRevision&&(!basis||basis.version!==payload.version||basis.identityRevision!==payload.identityRevision))||
       (payload.priorRevision||'')!==(basis?.priorRevision||'')||
       (update&&(update.priorRevision||'')!==(payload.priorRevision||''))||
       (update?.cloud&&(update.cloud.revision!==payload.cloudRevision||update.version!==payload.version||
         (update.day&&update.day!==payload.asof)||(update.preview?.day||'')!==(preview?.day||'')||
         update.preview?.version!==preview?.version))||
       (!publishedTerminal&&update?.volumeRevision!=null&&update.volumeRevision!==nextVolumeRevision)||
       (payload.cloudRevision&&[basis,marketCaps].some(x=>x&&x.cloudRevision!==payload.cloudRevision))){
      throw Error('行情目录和复权基准正在更新');
    }
    // Build the entire generation before retiring the last usable one. In
    // particular, a failed load must not advance the revision used by polling.
    const builtMode=quoteMode(),next=new Map();
    const project=t=>{
      // A retry after validating the last trade must start with the original
      // labels too. Never capture a preview name in the frozen chart item.
      delete t.listingChange;
      const names=window.companySearch.labels(t,directory);
      t.short=names[0]||shortName(t.name);
      t.en=normal(t.name);t.code=normal(t.symbol);t.labels=names.map(normal);
      t.rank=PRIORITY.includes(t.id)?PRIORITY.indexOf(t.id):names.length?100:500;
      if(!preview)return t;
      return listingLabels(extend?extend(t):view.closingItem(t,preview),directory);
    };
    let moves=0,sourceMoves=0,priceMoves=0,isolatedCloses=0,isolatedMoves=0;
    for(const t of payload.items){
      if(!t||typeof t.symbol!=='string'||!t.symbol||typeof t.name!=='string'||next.has(t.id)||
         t.id!==(isIndex(t)?'i:':'s:')+t.symbol||!validDay(t.last)||t.last>payload.asof||
         t.first!=null&&(!validDay(t.first)||t.first>t.last))throw Error('行情目录记录无效');
      if(basis&&!isIndex(t))catalogQuote(t,basis.quotes[t.id],builtMode,validDay);
      else t.pct=change(t.close,t.prev);
      delete t.officialMove;
      if(!preview&&basis?.officialMoves?.[t.id]){
        const move=view.officialMove?.(t,basis,payload);
        if(move)t.officialMove=move;
      }
      const display=project(t);
      if(preview?.rows[t.id]&&!isIndex(t)&&t.last===preview.baseDay&&t.quoteDay!==t.last)display.retryPreview=project;
      if(display.previewMove?.feed==='源价')sourceMoves++;
      else if(display.previewMove?.priceOnly)priceMoves++;
      else if(display.previewMove)moves++;
      if(display.isolatedClose)isolatedCloses++;
      if(display.isolatedClose?.move)isolatedMoves++;
      next.set(t.id,display);
    }
    const coverage=preview?{day:preview.day,stats:preview.coverage,moves,sourceMoves,revision:payload.cloudRevision||''}:null;
    if(priceMoves)coverage.priceMoves=priceMoves;
    if(isolatedCloses)coverage.isolatedCloses=isolatedCloses;
    if(isolatedMoves)coverage.isolatedMoves=isolatedMoves;
    // A symbol switch can discover the correction before the pending status
    // request returns. The market-ready event will request a matching status.
    if(!publishedTerminal&&!update&&catalogVersion>=0&&volumeRevision!==nextVolumeRevision)marketSync.stop();
    basisRevision=basis?.revision||'';identityRevision=payload.identityRevision||'';priorRevision=payload.priorRevision||'';
    volumeRevision=nextVolumeRevision;
    catalogVersion=payload.version;catalogRevision=payload.cloudRevision||'';capBatch=marketCaps;
    minutes?.reset(payload.marketHours,catalogVersion,catalogRevision);
    window.dispatchEvent(new CustomEvent('market-changing'));
    const prior=byId.get(selected),priorStock=prior&&!isIndex(prior);
    byId.clear();cache.clear();missingStocks.clear();noTradeSessions.clear();
    screenLists.clear();
    if(previewDay!==(preview?.day||''))hidePreview='';
    previewDay=preview?.day||'';
    window.asof=previewDay||payload.asof;
    for(const [id,t] of next)byId.set(id,t);
    updateMissingStocks(update);
    window.closingCoverage=coverage;
    endScreenSequence();
    if(account){
      account.attach(byId,DEFAULTS,initialPrefs,values=>{
        const cap=view.capRange(...values);
        return cap.error?null:[view.capInYi(cap.min),view.capInYi(cap.max)];
      },applyAccount,view.directoryStatus);
    }else lists.attach(byId,DEFAULTS,view.directoryStatus);
    applyAccount(account&&initial?['watch','recent','prefs','screenCapRange','chartScale','priceMode']:['watch','recent'],true);
    const changedIds=lists.replaced();
    if(changedIds.length)notify('证券身份已变更或缺少绑定，原自选或记录已隔离 · '+changedIds.map(k=>k.slice(2)).join(' '));
    // Attaching this account may have imported a different legacy price mode.
    updateReturns(builtMode);
    // Never carry a same-ticker objection across catalog generations.
    if(!reviewForCatalog(conflictReview)){
      conflictDay='';conflicts.clear();conflictReview=null;
    }
    if(update)updatePanel.render(update);
    // A separate catalog read has no evidence about the close verification.
    if(!payload.identityRevision||update?.day!==payload.asof||update?.version!==payload.version||
       (catalogRevision&&update?.cloud?.revision!==catalogRevision)){
      $('updated').dateTime=window.asof;
      $('updated').textContent=previewDay?previewDay.slice(5)+' 美东 · 收盘预览':'截至 '+payload.asof;
      if(!payload.identityRevision)$('updated').textContent+=' · 请退出托盘后重新启动以启用证券核验';
    }
    query.disabled=false;
    let id=selected||isolatedSelection;if(!id)try{id=decodeURIComponent(location.hash.slice(1))}catch{}
    const home=publishedTerminal?'i:NDX':'s:AAPL';
    const chosen=byId.has(id)||isolatedSelection||priorStock?id:byId.has(home)?home:byId.keys().next().value;
    // A direct link need not be present in either saved list. Protect the
    // displayed issue separately, and honor a later explicit selection.
    const hold=isolatedSelection||priorStock&&(!byId.has(chosen)||byId.get(chosen).securityId!==prior.securityId)||
      !priorStock&&changedIds.includes(chosen);
    live?.reset(payload.marketHours,catalogVersion,catalogRevision);
    if(hold)isolateSelection(chosen);
    drawList();tape({});
    const indices=publishedTerminal?TICKERS:TICKERS.filter(k=>byId.has(k));
    if(indices.length)load('/api/sparks?ids='+encodeURIComponent(indices.join(','))).then(values=>{
      if(sequence===loadNumber&&(!catalogRevision||values.cloudRevision===catalogRevision))tape(values)
    }).catch(()=>{});
    if(!$('dropdown').hidden)renderResults(false);
    if(!hold)await select(chosen,false,!initial,false,options);
    if(sequence===loadNumber)window.dispatchEvent(new CustomEvent('market-ready'));
}
const publishedTerminal=document.documentElement.hasAttribute('data-published');
let sessionChannel,logoutCheck;
function receiveLogout({data}){
  if(document.documentElement.hidden)return;
  const profile=window.dreamProfile;
  if(data?.type==='signed-out'){
    if(profile?.tag&&data.tag===profile.tag)profile.close();
    return;
  }
  if(data!=='signed-out')return;
  if(!profile)return location.replace('/');
  // An old tab cannot identify the account it signed out. Verify without
  // flushing, discarding or replaying any pending profile edits.
  return logoutCheck??=sessionRequest(profile).then(({status})=>{
    if((status===401||status===412)&&profile===window.dreamProfile&&!document.documentElement.hidden)profile.close();
  }).catch(()=>{}).finally(()=>{logoutCheck=null});
}
if(publishedTerminal){
  // A restored history entry must not flash the previous chart before re-login.
  addEventListener('pagehide',event=>{if(event.persisted)document.documentElement.hidden=true});
  addEventListener('pageshow',event=>{if(event.persisted)location.reload()});
  // In-app stock selection uses replaceState and never emits hashchange.
  addEventListener('hashchange',()=>location.replace('/'+location.hash));
  if('BroadcastChannel' in window){
    sessionChannel=new BroadcastChannel('dream-session');
    sessionChannel.onmessage=receiveLogout;
  }
}
// Bind every read and revoke to the page's account, even after a different
// account signs in on another tab. Only a 204 confirms a revocation.
function sessionRequest(profile,action){
  const headers=action?{'X-Atlas-Request':'update'}:{};
  if(profile)headers['X-Dream-Profile']=profile.tag;
  if(action==='others'||action==='all')headers['X-Dream-Revoke']=action;
  return marketRead(async signal=>{
    const url=action==='logout'?'/logout':'/api/security';
    const r=await fetch(url,{method:action?'POST':'GET',headers,signal,cache:'no-store',
      mode:'same-origin',credentials:'same-origin',redirect:'error'});
    // A late 401 can belong to the old cookie. Keep a confirmed replacement
    // session and its edits, and never replay a revocation on the new cookie.
    if(r.status===401&&await profile?.currentSession?.())throw Error('session changed');
    return {status:r.status,ok:r.ok,data:!action&&r.status===200?await r.json():null};
  },null,10000);
}
async function signOut(discard=false,action='logout'){
  const button=$('cloudLogout');
  if(button.disabled)return;
  const profile=window.dreamProfile,label=button.textContent;
  if(action==='all'&&(!profile?.tag||profile!==account||document.documentElement.hidden))return;
  button.disabled=true;
  try{
    if(!discard&&profile?.dirty()){
      let saved=false;
      try{saved=await profile.sync()}catch{/* Keep edits in the active profile. */}
      // Session expiry may already have closed the account and hidden the page.
      if(document.documentElement.hidden||profile!==window.dreamProfile)return;
      if(!saved||profile.dirty()){
        const dialog=$('unsyncedLogout');
        profile.suspendLogout?.(true);
        let leaving=false;
        dialog.addEventListener('close',()=>{
          if(!leaving)profile.suspendLogout?.(false);
        },{once:true});
        $('logoutReason').textContent=profile.problem?.()||'暂时无法确认修改已保存到云端。';
        $('logoutStay').onclick=()=>dialog.close();
        const again=drop=>{
          leaving=true;
          dialog.close();
          if(!drop)profile.suspendLogout?.(false);
          if(profile===window.dreamProfile)return signOut(drop,action);
        };
        $('logoutRetry').onclick=()=>again(false);
        $('logoutDiscard').onclick=()=>again(true);
        dialog.showModal();
        return;
      }
    }
    profile?.suspendLogout?.(true);
    button.textContent='正在退出…';
    document.body.inert=true;
    const r=await sessionRequest(profile,action);
    if(document.documentElement.hidden||profile!==window.dreamProfile){
      if(!document.documentElement.hidden)document.body.inert=false;
      return;
    }
    if(r.status===412)return profile?profile.close():location.replace('/');
    if(action==='all'&&r.status===401)return profile.close();
    if(action==='all'?r.status!==204:!r.ok&&r.status!==401)throw Error();
    try{sessionChannel?.postMessage(profile?.tag?{type:'signed-out',tag:profile.tag}:'signed-out')}
    catch{/* A closed channel must not hold a signed-out page open. */}
    if(profile)profile.close();else location.replace('/');
  }catch{
    if(!document.documentElement.hidden){
      document.body.inert=false;
      profile?.suspendLogout?.(false);
      notify(action==='all'?'未能确认全部会话已退出，请重新查看登录安全':'退出失败，请重试');
    }
  }finally{button.disabled=false;button.textContent=label}
}
$('cloudLogout').onclick=()=>signOut();
const updatePanel=createUpdatePanel({
  $,byId,escapeHTML,qty,notify,account,publishedTerminal,check:options=>marketSync.check(options),
  sessions:action=>sessionRequest(account,action),signOutAll:()=>signOut(false,'all'),
  onConflicts(day,keys,u){
    if(!u||!u.preview&&!reviewForCatalog(u))return;
    conflictReview=keys.length?u:null;
    conflictDay=day;conflicts=new Set(keys);showConflict();
    if(chart.item?.last===day&&conflicts.has(selected))valuations?.reset();
  }
});
async function applyMarketUpdate(u,live,options){
  // A failed catalog read should not hide a confirmed page update.
  updatePanel.checkSite?.(u.cloud);
  const changed=catalogVersion>=0&&(u.version!==catalogVersion||(catalogRevision&&u.cloud?.revision!==catalogRevision)||
      (u.priorRevision||'')!==priorRevision||
      (u.volumeRevision!=null&&u.volumeRevision!==volumeRevision)||
      previewDay!==(u.preview?.day||'')||
      (u.basisRevision&&u.basisRevision!==basisRevision)||
      (u.identityRevision&&u.identityRevision!==identityRevision));
  if(!changed||!u.cloud)updatePanel.render(u);
  if(!changed&&updateMissingStocks(u)){
    drawList();
    if(!$('dropdown').hidden)renderResults(false);
    if(chart.item?.id===selected&&!$('photo').disabled)drawQuote(chart.item);
    window.dispatchEvent(new CustomEvent('daily-receipts'));
  }
  if(changed){
    // Retire stale results immediately, even if the catalog download fails.
    if(u.cloud&&u.overdue&&u.screening?.stale){
      $('syncPicks').dataset.final='false';
      $('syncPicks').textContent='上次选股结果已过期，等待核验';
      window.dispatchEvent(new CustomEvent('screen-overdue',{detail:u.error}));
    }
    await refreshCatalog(false,options,u);
  }
  else if(chartPending&&chartPending===selected)await select(selected,false,true,false,options);
  else if(catalogVersion>=0&&!u.running&&u.capRevision!=null&&
      (capBatch?.revision!==u.capRevision||capBatch?.version!==catalogVersion||
       capBatch?.identityRevision!==identityRevision)){
    const next=await load('/api/market-caps',options).catch(()=>null);
    if(live()&&next&&next.version===catalogVersion&&next.identityRevision===identityRevision&&
       next.revision===u.capRevision&&(!catalogRevision||next.cloudRevision===catalogRevision)){
      capBatch=next;
      drawList();
      if(!$('dropdown').hidden)renderResults(false);
      if(chart.item?.id===selected&&byId.has(selected))await select(selected,false,true,false,options);
      window.dispatchEvent(new CustomEvent('caps-ready'));
    }
  }
  if(live())stampQuote(u.preview?'':u.overdue==='market'?'待更新':u.overdue?'待核验':'');
  return changed;
}
let reloadNeeded=false;
const marketSync=createMarketSync({
  load,published:publishedTerminal,visible:()=>!document.hidden&&!reloadNeeded,
  menuOpen:()=>!$('updateMenu').hidden,screenOpen:()=>$('screenDlg').open,
  apply:applyMarketUpdate,offline(){updatePanel.offline();stampQuote('离线')},
  confirm:changed=>notify(chartPending?'目录已更新，图表读取失败，请重试':updatePanel.hasNewSite?.()?
    '行情已刷新，网页有新版 · 见更新详情':changed?'已加载新发布的行情':'已是最新发布的行情')
});
window.addEventListener('cta-prior-close',()=>{
  if(catalogVersion<0)return;
  drawList();
  if(!$('dropdown').hidden)renderResults(false);
  if(priorCloseOnly(chart.item))valuations?.reset();
  if(chart.item?.id===selected&&!$('photo').disabled)drawQuote(chart.item);
});
window.addEventListener('market-ready',()=>marketSync.check({catalog:true}));
function resumeMarket(){
  if(document.hidden)marketSync.stop();
  else if(catalogVersion>=0)marketSync.check();
}
document.addEventListener('visibilitychange',resumeMarket);
window.addEventListener('online',resumeMarket);
async function boot(){
  query.disabled=true;
  // HTML and scripts are independent requests during a snapshot switch.
  // Never reload an open page or post profile changes to recover from a mix.
  if(publishedTerminal&&(!$('unsyncedLogout')||typeof account.suspendLogout!=='function'||
      typeof marketRead!=='function'||typeof minutes?.visibleRows!=='function'||typeof view?.capBasis!=='function'||
      typeof view?.adjustmentNote!=='function')){
    reloadNeeded=true;
    const notice=$('notice');
    notice.setAttribute('role','alert');
    notice.textContent='网页组件版本不一致，请先确认修改已保存，再整页刷新并重新登录。';
    notice.hidden=false;
    return;
  }
  updatePrefs(!account);syncScale();
  try{
    await refreshCatalog(true);
  }catch(e){console.error(e);errorNotice('行情服务连接失败，请稍后重试。',boot)}
}
const valuations=window.valuationView?.create(load);
const live=publishedTerminal&&window.liveQuotes?.create({
  lookup:id=>byId.get(id),indices:TICKERS,repaint:streamUpdate,
  disputed:(t,day=t.last)=>conflictDay===day&&conflicts.has(t.id)||priorCloseOnly(t,day),
  transition:on=>minutes?.regular(on),refresh:()=>marketSync.check({catalog:true})
})||null;
const minutes=window.createMinuteView?.({
  startInMinutes:publishedTerminal,
  load,lookup:id=>byId.get(id),ledgerFor:t=>cache.get(t.id)?.ledger,redrawList:drawList,live,
  regularQuote:(t,point)=>valuations?.current(t,point),
  changeSort(){sortBy='';direction=1;endScreenSequence()},
  redrawQuote(){if(chart.item?.id===selected)drawQuote(chart.item)},
  closeMenus,chart
});
boot();
if(!reloadNeeded)window.startWorldClocks?.(load);
