'use strict';
// On-demand view only. Candles, watchlist order, technical indicators and
// screening inputs never receive minute values.
window.createMinuteView=({load,lookup,ledgerFor,redrawList,changeSort,redrawQuote,regularQuote,closeMenus,chart,live,startInMinutes=false})=>{
  const model=window.marketSessions;
  const {clock,labels,phases}=model;
  const modes=['all',...phases];
  const tones={pre:'dawn',regular:'noon',post:'dusk'};
  const strip=$('sessionStrip'), panel=$('minutePanel'), tab=$('minuteTab'), picker=$('minuteDate');
  const plot=$('minutePlot'), refresh=$('minuteRefresh'), watchBox=$('watchHours');
  const now=()=>Math.floor(Date.now()/1000);
  const timePrice=v=>v==null?'—':price(v,Math.abs(v)<.01?6:Math.abs(v)<1?4:2);
  const detailPrice=v=>v==null?'—':price(v,v>=1?4:6).replace(/(\.\d\d)0+$/,'$1').replace(/(\.\d{3,}?)0+$/,'$1');
  const cursorTime=p=>p.stamp||clock(p.m);
  const index=t=>model.minuteIndex?.(t)===true;
  const pointLabel=(p,d,last=true)=>p.official?'收盘':last&&index(item)&&now()>=d.close?'末点':labels[p.phase];
  const supported=t=>!!latest&&(model.usable(t)||index(t));
  let generation=0,version,revision,dates=[],chartDates=[],latest,watchLatest,item,raw,ledger;
  // Only a new page sets the default. A catalog refresh keeps the user's choice.
  let active=startInMinutes,phase='all',historyDay='';
  let watchMode='daily',showWatch=false,watchTimer,renderTimer,tickTimer,loadTimer;
  let offset=null,frame=0,selectedPoint=null;
  const records=new Map(),pending=new Set(),archive=new Map(),inflight=new Map();
  // Provisional regular-session observations for this chart only.
  const tail=[];
  const requested=()=>index(item)?'regular':active?phase:'all';
  const day=()=>historyDay&&active?chartDates.find(s=>s.day===historyDay):latest;
  const actions=t=>index(t)?null:item===t?ledger:ledgerFor?.(t);
  const key=(t,d,mode=requested())=>t.securityId+'|'+t.id+'|'+d.day+'|'+mode;
  function entry(t,d,mode=requested()){
    if(!t||!d)return null;
    // The four requests cache full replies, not just the selected range.
    // Pick one intact series for a plot or a quote, regardless of which tab
    // obtained it. The key and reset() isolate issue, day and publication.
    let saved=records.get(key(t,d,mode))||records.get(key(t,d,'all'));
    for(const other of modes){
      if(other===mode)continue;
      const record=records.get(key(t,d,other)),data=record?.data;
      if(!data?.count||data===saved?.data||mode!=='all'&&!data.summaries[mode].last)continue;
      if(prefer(data,saved?.data,d,mode,'cache'))saved=record;
    }
    return saved;
  }
  function put(map,k,value,limit){
    map.delete(k);map.set(k,value);
    while(map.size>limit)map.delete(map.keys().next().value);
  }
  function scope(){return phase==='all'?phases:[phase]}
  function updateClock(){
    const prior=latest,watchDay=watchLatest?.day;
    watchLatest=model.latest(dates,now());
    latest=chartDates===dates?watchLatest:model.latest(chartDates,now());
    if(prior?.day!==latest?.day){
      archive.clear();historyDay='';selectedPoint=null;tail.length=0;
      updateDates();
    }
    if(showWatch&&watchDay!==watchLatest?.day)redrawList();
  }
  function updateDates(){
    const available=chartDates.filter(d=>latest&&d.day<=latest.day&&
      (!item||d.day>=item.first&&d.day>=(item.issueStart||''))).slice(-5).reverse();
    picker.replaceChildren(...available.map((d,i)=>new Option(d.day+(i?'':' · 最近'),d.day)));
    if(!available.some(d=>d.day===historyDay))historyDay='';
    picker.value=(historyDay||latest?.day||'');
  }
  async function request(t,d,feed,seq,force,indexRows){
    const cacheKey=t.securityId+'|'+t.id+'|'+feed;
    const ttl=feed==='recent'?300:45;
    let reply=archive.get(cacheKey);
    if(force||!reply||reply.received+ttl<=now()){
      let work=inflight.get(cacheKey);
      if(!work){
        const url='/api/intraday?id='+encodeURIComponent(t.id)+'&feed='+feed;
        // A tab opened across publication can still be using the old loader.
        work=typeof marketRead==='function'?marketRead(signal=>load(url,{signal}),null,12000):load(url);
        inflight.set(cacheKey,work);
      }
      try{reply=await work}
      finally{if(inflight.get(cacheKey)===work)inflight.delete(cacheKey)}
      if(seq!==generation||reply.feed!==feed||revision&&reply.cloudRevision!==revision)
        throw Error('行情批次已更新，请刷新');
    }
    // Check the latest feed against dated actions too. A five-day reply
    // still cannot supply an undated prior close for the current session.
    const result=model.decode(reply,t,d,version,item===t?raw:indexRows,
      feed!=='recent'||d!==latest?actions(t):null);
    if(seq===generation)put(archive,cacheKey,reply,feed==='recent'?12:36);
    return result;
  }
  // Score one unmodified series at a time. The requested phase takes priority
  // over the last timestamp of another session, e.g. a post-only quote at night.
  function needed(d,mode){
    return (mode==='all'?phases:[mode]).filter(p=>now()>=d.midnight+d.spans[p][0]*60);
  }
  function complete(data,d,mode){
    return data?.count&&needed(d,mode).every(p=>data.summaries[p].last&&(p!=='post'||data.base.close));
  }
  function needsPrior(data,d,mode){
    return !!data&&!data.base.previous&&needed(d,mode).some(p=>p!=='post'&&data.summaries[p].last);
  }
  function coversTimes(candidate,prior,target){
    return target.every(p=>{
      const last=prior.summaries[p].last;
      return !last||candidate.summaries[p].last?.ts>=last.ts;
    });
  }
  function prefer(a,b,d,mode,operation='fetch'){
    if(!b?.count)return true;
    if(!a?.count)return false;
    const target=needed(d,mode),focus=mode==='all'?model.activity(d,now()):mode;
    // More phases do not compensate for rewinding any already displayed
    // phase. Keep an intact series until its replacement covers those times.
    if(operation!=='fetch'&&mode==='all'&&!coversTimes(a,b,target))return false;
    // A new check can lose or dispute the reference for the same trade.
    // Use receipt time to withdraw that comparison across cached views.
    const dispute=operation!=='fetch'&&(needsPrior(a,d,mode)||needsPrior(b,d,mode));
    const score=data=>[
      target.filter(p=>data.summaries[p].last).length,
      Number(!!data.summaries[focus]?.last),
      Number(!!complete(data,d,mode)),
      Math.max(0,...target.map(p=>data.summaries[p].last?.ts||0)),
      dispute?data.received:0,
      // Receipts are rounded to one second. Keep the safer interpretation
      // of an otherwise identical trade until a later check resolves it.
      Number(dispute&&needsPrior(data,d,mode)),
      Number(mode!=='post'&&!!data.base.confirmedPrevious),
      target.reduce((n,p)=>n+data.points[p].length,0),data.count,data.received
    ];
    const left=score(a),right=score(b);
    const i=left.findIndex((v,i)=>v!==right[i]);
    return i<0?operation!=='cache':left[i]>right[i];
  }
  // Use server receipt time for the two-minute threshold. An inactive phase,
  // an archived chart or an inaccurate device clock must not force a retry.
  function backupReason(data,d,mode,old){
    if(data.feed!=='nasdaq')return null;
    if(needsPrior(data,d,mode))return 'prior';
    const live=model.activity(d,data.received);
    if(!live||live!==model.activity(d,now())||mode!=='all'&&mode!==live)return null;
    const last=data.summaries[live].last;
    if(last&&(data.received-last.ts>=120||last.ts<old?.summaries[live].last?.ts))return live;
    return null;
  }
  // Switch entire series only if it preserves the requested phase coverage,
  // timestamps and comparison bases. Never copy prints between feeds.
  function selectBackup(candidate,primary,d,mode,reason){
    const checked=candidate.feed==='yahoo'&&!candidate.base.conflict&&
      (mode==='post'?candidate.base.close:candidate.base.confirmedPrevious);
    const target=needed(d,mode);
    const covers=checked&&coversTimes(candidate,primary,target)&&target.every(p=>
      !primary.summaries[p].last||!primary.summaries[p].ref||candidate.summaries[p].ref);
    if(reason==='prior')return covers?{...candidate,verifiedAlternate:true}:
      model.confirmPreMarket(primary,candidate)??primary;
    return covers&&candidate.summaries[reason].last?.ts>primary.summaries[reason].last.ts?
      {...candidate,fresherAlternate:true}:primary;
  }
  function feedOrder(t,d){
    if(d!==latest&&d!==watchLatest)return ['recent'];
    // The multi-day response can still contain the last session when a
    // holiday makes the one-day response empty. Reuse it for date changes.
    if(index(t))return now()>=d.close+1800?['recent','yahoo']:['yahoo','recent'];
    const feeds=t.symbol.includes('.')?['yahoo']:['nasdaq','yahoo'];
    if(now()>=d.end+1800)feeds.push('recent');
    return feeds;
  }
  async function fetchDay(t,d,seq,force,mode,old){
    // Carry the dated closes through a switch while either range is in flight.
    const indexRows=index(t)&&item===t?raw:null;
    let best,error,reason;
    for(const feed of feedOrder(t,d)){
      if(seq!==generation)return;
      if(reason&&feed!=='yahoo')break;
      try{
        const result=await request(t,d,feed,seq,force,indexRows);
        if(reason)return selectBackup(result,best,d,mode,reason);
        if(prefer(result,best,d,mode))best=result;
        const live=model.activity(d,now());
        if(complete(best,d,mode)||mode==='all'&&live&&complete(best,d,live)){
          reason=backupReason(best,d,mode,old);
          if(!reason)break;
        }
      }catch(e){error=e}
    }
    if(!best)throw error||Error('未取得分时');
    return best;
  }
  function nextLoad(s,failed,data,mode){
    const n=now();
    if(failed)return n+(n>s.end+1800?600:90);
    if(!s.spans.all&&n>s.close+1800)return n+(data?.count?3600:900);
    if(n>s.end+1800)return n+(complete(data,s,'all')&&data.received>=s.end+1800?3600:s===latest?300:900);
    if(mode!=='all'&&n>s.midnight+s.spans[mode][1]*60+1200&&complete(data,s,mode))return n+1800;
    return n+60;
  }
  async function ensure(t,d,force=false,mode=requested()){
    if(!supported(t)||!d||document.hidden)return;
    const k=key(t,d,mode),old=records.get(k);
    if(pending.has(k)||!force&&old?.until>now())return;
    const seq=generation,visible=entry(t,d,mode)?.data;
    pending.add(k);
    if(item===t&&day()===d)render();
    let data,failed=false,retained=false;
    try{data=await fetchDay(t,d,seq,force,mode,visible)}
    catch{failed=true}
    if(seq!==generation)return;
    pending.delete(k);
    // A tab's first refresh may already have a quote from a sibling request.
    // Keep exactly what was visible and report its age if this attempt fails.
    const shown=entry(t,d,mode)?.data||visible;
    if(shown?.count&&(mode==='all'||shown.summaries[mode].last)&&!prefer(data,shown,d,mode,'refresh')){
      retained=!failed;
      data=shown;
    }
    // The ledger may have arrived while comparing two feeds.
    if(data&&model.checkCached)data=model.checkCached(data,actions(t));
    put(records,k,{data,failed,retained,checked:now(),until:nextLoad(d,failed,data,mode)},96);
    // A reselected index has a new calendar object for the same trading day.
    if(t===item&&day()?.day===d.day)render();
    if(showWatch&&watchMode!=='daily'&&watchMode!=='regular'&&d===watchLatest){
      clearTimeout(renderTimer);
      renderTimer=setTimeout(()=>{
        if(!document.querySelector('.watchMoving'))redrawList();
      },140);
      scheduleWatch();
    }
  }
  function scheduleWatch(){
    clearTimeout(watchTimer);
    if(showWatch&&watchMode!=='daily')watchTimer=setTimeout(loadVisible,135);
  }
  function visibleRows(){
    const list=$('instruments'),box=list.getBoundingClientRect();
    if(box.width<=0||box.right<=0||box.height<=0)return [];
    // Both the subscription and the quote renderer use the same viewport.
    // Rows can have different heights, so search their actual boundaries.
    const rows=list.querySelectorAll('.listRow'),visible=[];
    let lo=0,hi=rows.length;
    while(lo<hi){
      const mid=(lo+hi)>>1;
      if(rows[mid].getBoundingClientRect().bottom<=box.top)lo=mid+1;
      else hi=mid;
    }
    for(;lo<rows.length&&rows[lo].getBoundingClientRect().top<box.bottom;lo++)visible.push(rows[lo]);
    return visible;
  }
  function loadVisible(){
    if(document.hidden||!watchLatest||!showWatch||watchMode==='daily'||watchBox.hidden)return;
    const regular=watchMode==='regular',visible=[];
    // Only request visible rows. Completed and missing segments have distinct retry intervals.
    for(const row of visibleRows()){
      if(regular?visible.length>=26:pending.size>=3)break;
      const t=lookup(row.dataset.id);
      if(regular){if(window.liveQuotes.supported(t))visible.push(t.id);continue}
      if(!model.usable(t))continue;
      const bounds=watchLatest.spans[watchMode];
      const minute=(now()-watchLatest.midnight)/60;
      if(minute>=bounds[0])ensure(t,watchLatest,false,watchMode);
    }
    if(regular)live?.watch(visible);
  }
  function regular(on){
    const button=watchBox.querySelector('[data-watch=regular]');
    if(!button||button.hidden===!on)return;
    button.hidden=!on;
    if(on&&watchMode==='daily')watchMode='regular';
    if(!on&&watchMode==='regular')watchMode='daily';
    if(showWatch)redrawList();
    if(item)render();
  }
  function list(visible){
    showWatch=visible&&!!watchLatest;
    watchBox.hidden=!showWatch;
    const mode=showWatch?watchMode:'daily';
    if(mode!=='regular')live?.watch([]);
    for(const b of watchBox.querySelectorAll('button'))b.setAttribute('aria-pressed',String(b.dataset.watch===mode));
    const date=$('watchDate');
    date.textContent=date.dataset.session=mode==='daily'?'':watchLatest.day.slice(5)+' 美东';
    date.title='';
    const priceColumn=document.querySelector('.listHead [data-key=close]');
    const pctColumn=document.querySelector('.listHead [data-key=pct]');
    priceColumn.textContent=mode==='daily'?'收盘价':labels[mode]+'价';
    pctColumn.textContent=mode==='daily'?'日涨跌幅':'涨跌幅';
    if(mode!=='daily'){
      pctColumn.title=mode==='post'?'盘后相对当日收盘价':labels[mode]+'相对前收盘价';
      scheduleWatch();
    }else pctColumn.title=pctColumn.dataset.dailyTitle||'常规交易时段的日涨跌幅';
  }
  function watch(t){
    if(!showWatch||watchMode==='daily')return null;
    if(watchMode==='regular'){
      const tick=live?.quote(t,true);
      const label=tick?.label||(window.liveQuotes.supported(t)?live.status()||'待报价':'不适用');
      return {close:tick?.price??null,pct:tick?.pct??null,name:t.short,stamp:tick?.stamp||'',label,
        title:t.name+' · '+(tick?.title||label)};
    }
    const saved=entry(t,watchLatest,watchMode),sum=saved?.data?.summaries[watchMode],p=sum?.last;
    const notYet=now()<watchLatest.midnight+watchLatest.spans[watchMode][0]*60;
    const stamp=p?cursorTime(p):!model.usable(t)?'不适用':notYet?'未开始':
      saved?.failed?'暂不可用':saved?'暂无报价':'…';
    const note=((saved?.failed||saved?.retained)&&p?'上次 ':'')+stamp;
    return {close:p?.value??null,pct:sum?.pct??null,name:note+' · '+t.short,
      title:[t.name,watchLatest.day+' 美东 '+note+' '+labels[watchMode],p&&detailPrice(p.value),
        saved?.data?.source,'报价可能延迟'].filter(Boolean).join(' · ')};
  }
  watchBox.addEventListener('click',event=>{
    const next=event.target.closest('button')?.dataset.watch;
    if(!next||next===watchMode)return;
    watchMode=next;changeSort();redrawList();
  });
  $('instruments').addEventListener('scroll',scheduleWatch,{passive:true});
  new ResizeObserver(scheduleWatch).observe($('instruments'));
  function loadSelection(force=false){
    if(!supported(item))return;
    const d=day(),mode=requested(),live=d===latest&&model.activity(d,now());
    ensure(item,d,force,mode);
    // A finished phase can be cached for 30 minutes. Continue updating the
    // live quote and valuation while it is open. Both requests share inflight.
    if(live&&mode!=='all'&&mode!==live)ensure(item,d,force,live);
  }
  function tick(){
    clearTimeout(tickTimer);
    if(document.hidden)return;
    updateClock();
    loadSelection();
    if(showWatch)scheduleWatch();
    const current=now(),next=chartDates.find(d=>d.start>current);
    const extended=showWatch&&(watchMode==='pre'||watchMode==='post');
    const awake=latest&&current<=latest.end+1800||extended&&watchLatest&&current<=watchLatest.end+1800;
    const delay=awake?30:Math.min(300,Math.max(1,(next?.start||current+300)-current));
    tickTimer=setTimeout(tick,(delay+.2)*1000);
  }
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden){clearTimeout(tickTimer);clearTimeout(loadTimer)}
    else {tick();render()}
  });
  function reset(hours,v,r){
    generation++;records.clear();archive.clear();inflight.clear();pending.clear();clearTimeout(loadTimer);
    version=v;revision=r;latest=null;historyDay='';item=null;raw=null;ledger=null;tail.length=0;
    try{dates=model.calendar(hours)}catch{dates=[]}
    chartDates=dates;watchLatest=latest=model.latest(dates,now());tick();
  }
  function clearPlot(){
    selectedPoint=null;offset=null;tail.length=0;
    $('minuteReadout').replaceChildren();
    plot.getContext('2d')?.clearRect(0,0,plot.width,plot.height);
  }
  function loading(t){
    clearTimeout(loadTimer);
    if(t?.id!==item?.id){historyDay='';selectedPoint=null}
    if(index(item)&&!index(t))phase='all';
    clearPlot();
    $('minuteFoot').textContent=$('minuteHint').textContent='';
    $('minuteHint').hidden=true;
    if(t)document.title=t.symbol+' · 美国梦';
    item=null;raw=null;ledger=null;strip.hidden=true;tab.hidden=true;
    chartDates=index(t)?model.indexCalendar(dates,t):dates;
    latest=model.latest(chartDates,now());
    if(!supported(t))active=false;
    toggle(false);
  }
  function install(t,rows,book){
    if(!supported(t))return;
    item=t;raw=rows;ledger=book;
    const isIndex=index(t);
    if(isIndex)phase='regular';
    tab.title=isIndex?'查看指数分时走势':'盘前、盘中与盘后分时';
    $('minuteRanges').hidden=isIndex;
    $('minuteSession').hidden=!isIndex;
    // A watchlist may already hold quotes from before the ledger arrived.
    // Withdraw only their comparison, even while offline.
    if(ledger&&model.checkCached)for(const record of records.values()){
      if(record.data?.id===t.id&&record.data.securityId===t.securityId)
        record.data=model.checkCached(record.data,ledger);
    }
    updateDates();strip.hidden=false;tab.hidden=false;
    toggle(active);render();
    const d=day();
    loadTimer=setTimeout(()=>{if(item===t&&day()===d)tick()},110);
  }
  function toggle(on){
    $('main').classList.toggle('minute-mode',on);
    $('main').classList.toggle('index-session',index(item));
    tab.setAttribute('aria-pressed',String(on));
    panel.hidden=$('minuteTools').hidden=$('minuteFoot').hidden=!on;
    for(const button of $('cycles').children)button.setAttribute('aria-pressed',String(!on&&button.classList.contains('on')));
  }
  function enter(which){
    if(!item||!modes.includes(which))return;
    closeMenus();active=true;phase=index(item)?'regular':which;selectedPoint=null;
    toggle(true);render();loadSelection();
  }
  function leave(){
    if(!active)return;
    active=false;clearPlot();historyDay='';updateDates();toggle(false);
    render();redrawQuote();chart.paintSoon();ensure(item,latest);
  }
  for(const el of [strip,$('minuteRanges')]){
    el.addEventListener('click',e=>{
      const b=e.target.closest('button[data-phase]');
      if(b)enter(b.dataset.phase);
    });
  }
  tab.onclick=()=>enter('all');
  picker.onchange=()=>{
    historyDay=picker.value===latest.day?'':picker.value;selectedPoint=null;
    render();loadSelection();
  };
  refresh.onclick=()=>loadSelection(true);

  const values=record=>record?.data?scope().flatMap(p=>record.data.points[p]):[];
  const empty=(d,name)=>{
    const [start,end]=d.spans[name];
    if(now()<d.midnight+start*60)return labels[name]+'尚未开始';
    return clock(start)+' – '+clock(end)+' 美东时段暂无可核实报价';
  };
  function header(t){
    if(!active||!item||item.id!==t.id)return null;
    const saved=entry(item,day()),d=saved?.data,points=values(saved),p=points.at(-1);
    if(!p)return '<div class="value"><span>'+day().day+' · '+(labels[phase]||'全天')+'分时</span></div>';
    const ref=d.summaries[p.phase].ref,ret=change(p.value,ref),kind=trend(ret);
    const val=points.map(p=>p.value);
    const measure=(label,n)=>'<div class="metric"><small>'+label+'</small><b>'+timePrice(n)+'</b></div>';
    return '<div class="value timeValue '+kind+'"><strong>'+timePrice(p.value)+'</strong><span>'+
      '<small>'+pointLabel(p,d.s)+' '+cursorTime(p)+'</small>'+percent(ret)+'</span></div>'+
      '<div class="stats">'+measure('首个报价',val[0])+measure('分时最高',Math.max(...val))+
      measure('分时最低',Math.min(...val))+measure('前收',d.base.previous)+measure('收盘',d.base.close)+'</div>';
  }
  function current(q){
    if(!item||!latest||day()!==latest)return true;
    const last=entry(item,latest,'regular')?.data?.summaries.regular.last;
    return q.day===latest.day&&!last?.official&&!(last?.ts>q.ts);
  }
  function liveTick(){
    if(!item||!latest||day()!==latest)return null;
    const point=live?.quote(item);
    return point&&current(point)?point:null;
  }
  function liveHeader(){
    return active?day()===latest&&(phase==='all'||phase==='regular'):chart.cycle==='day';
  }
  // A quote can be inside a minute. Keep the first observation after a gap
  // so the second can draw a line even before the first minute bar arrives.
  const adjacent=(a,b)=>b.ts>a.ts&&Math.floor(b.m)-Math.floor(a.m)<=1;
  function appendQuote(points,point){
    const end=points.at(-1),prior=points.at(-2);
    const sameMinute=end&&Math.floor(end.m)===Math.floor(point.m);
    if(end?.ts===point.ts||sameMinute&&prior&&adjacent(prior,end))points.pop();
    points.push(point);
  }
  function trackQuote(q){
    if(!q){
      const changed=tail.length>0;
      tail.length=0;
      return changed;
    }
    const end=tail.at(-1),source=q.source==='stream'?'推送':'快照';
    if(end?.ts>q.ts)return false;
    if(end?.ts===q.ts&&end.value===q.price&&end.ref===q.ref&&end.label===q.label&&end.source===source)return false;
    // Replace the open minute's tip, never accumulate every tick in a busy stock.
    appendQuote(tail,{ts:q.ts,m:q.m,phase:'regular',value:q.price,ref:q.ref,stamp:q.stamp,label:q.label,source});
    return true;
  }
  function plotSeries(data){
    const base=data?.points??{pre:[],regular:[],post:[]};
    if(!tail.length||!liveHeader())return base;
    const last=base.regular.at(-1),tip=tail.at(-1);
    if(base.post.length||last?.official||last?.ts>tip.ts)return base;
    // Confirmed minutes replace temporary samples. Only the current quote
    // can supersede a bar at the same timestamp, and only on the canvas.
    while(last&&tail.length>1&&Math.floor(tail[0].m)<=last.m)tail.shift();
    const regular=base.regular.slice();
    for(const point of tail)appendQuote(regular,point);
    return {...base,regular};
  }
  function pulse(rendering=false){
    const q=liveTick();
    const button=strip.querySelector('[data-phase=regular]');
    if(q&&button){
      button.dataset.feed=q.label;
      button.querySelector('span').textContent='盘中';
      button.querySelector('b').textContent=timePrice(q.price);
      const pct=button.querySelector('em');
      pct.textContent=percent(q.pct);pct.className=trend(q.pct);
      const time=button.querySelector('time');
      time.textContent=q.stamp;
      time.dataset.basis=' · '+q.label;
      button.title=q.title+' · 点击看分时';
      if(!index(item)&&q.ref&&!q.isolated)regularQuote?.(item,{day:q.day,price:q.price,ts:q.ts,stamp:q.title});
    }else if(button?.dataset.feed){
      delete button.dataset.feed;
      return render();
    }
    if(active&&liveHeader()&&trackQuote(q)){
      // The live subscription already batches paints. Update the path in
      // the same animation frame as the price strip and the main quote.
      if(!rendering)draw();
    }
  }
  function render(){
    if(!item||!latest)return;
    const d=day(),saved=entry(item,d),data=saved?.data;
    const isIndex=index(item),unit=isIndex?' 点':' 美元';
    const range=d.spans.regular.map(clock).join('–');
    const busy=pending.has(key(item,d)),date=d.day.slice(5).replace('-','/');
    $('sessionDay').textContent=date+' 美东';
    if(isIndex)$('minuteSession').textContent=range+' 美东';
    for(const b of document.querySelectorAll('#sessionStrip [data-phase],#minuteRanges [data-phase]')){
      b.setAttribute('aria-pressed',String(active&&phase===b.dataset.phase));
    }
    const regular=entry(item,d,'regular');
    for(const button of strip.querySelectorAll('.sessionQuote')){
      const name=button.dataset.phase;
      button.hidden=isIndex&&name!=='regular';
      if(button.hidden){
        // Clear generated time labels from the preceding stock as well.
        button.title='';
        delete button.querySelector('time').dataset.basis;
        continue;
      }
      if(name==='regular')delete button.dataset.feed;
      const quote=name==='regular'?regular:entry(item,d,name);
      const sum=quote?.data?.summaries[name],p=sum?.last;
      const due=now()>=d.midnight+d.spans[name][0]*60;
      const desc=p?clock(p.m):!due?'未开始':busy?'读取中':'无报价';
      button.querySelector('span').textContent=p?pointLabel(p,d):labels[name];
      button.querySelector('b').textContent=p?timePrice(p.value):!due?'未开始':busy?'…':'—';
      const pct=button.querySelector('em');
      pct.textContent=p?percent(sum.pct):'';pct.className=trend(sum?.pct);
      const time=button.querySelector('time');
      time.textContent=p?desc:'';
      time.dataset.basis=p?(sum.ref?(name==='post'?' · 较收盘':' · 较前收'):isIndex?'':' · 基准待核'):'';
      button.title=d.day+' '+labels[name]+' · 美东 '+desc+(p?' · '+detailPrice(p.value)+unit+
        (sum.ref?' · 相对'+(name==='post'?'收盘':'前收')+' '+detailPrice(sum.ref):isIndex?'':' · 比较基准待核对')+
        ' · '+quote.data.source+(quote.failed||quote.retained?' · 保留上次报价':''):'')+' · 点击看分时';
    }
    const pendingPrior=!isIndex&&needsPrior(data,d,requested());
    const warning=saved?.failed?(data?'更新失败 · 保留上次':'获取失败'):pendingPrior?'前收待核':
      saved?.retained?'暂无新报价 · 保留上次':'';
    const source=data?.source||'';
    const stamp=data?.points&&(active?scope():phases).flatMap(p=>data.points[p]).at(-1);
    const interval=isIndex?'1 分钟 · 指数点位':'1 分钟 · 未复权';
    const note=[d.day+' 美东',source,interval,'报价可能延迟',warning,
      data?.verifiedAlternate&&'已用日线与 Yahoo Finance 核对前收',
      data?.fresherAlternate&&'本时段 Yahoo Finance 报价较新，已采用整段分时',
      saved?.retained&&'本次报价较早或不完整，未覆盖已有记录',
      stamp&&('分钟线末点 '+clock(stamp.m)),live?.active?.()&&liveHeader()&&'盘中曲线末端跟随最新报价',
      isIndex?range:'盘前较前收，盘后较当日收盘',
      isIndex?stamp?.official&&'收盘点取自当日日线':'不合并隔夜和收盘整点原始记录',
      stamp?.bellPrint!=null&&'同刻分钟报价 '+detailPrice(stamp.bellPrint)+' 点'].filter(Boolean).join(' · ');
    refresh.title=note+' · 点击刷新';
    refresh.dataset.error=String(!!(saved?.failed||pendingPrior));
    refresh.setAttribute('aria-busy',String(busy));
    refresh.querySelector('span').textContent=warning||(isIndex&&data&&!data.count?'暂无分钟线':
      source?'分钟线 · '+source:busy?'读取中':'分时');
    if(!isIndex&&d===latest&&regular?.data&&!regular.failed&&!regular.retained){
      const point=model.regularPrice(item,d,regular.data);
      if(point)regularQuote?.(item,point);
    }
    if(live)pulse(true);
    if(!active)return;
    redrawQuote();
    const foot=$('minuteFoot');
    foot.textContent=[d.day+' 美东',source,interval,warning||'报价可能延迟'].filter(Boolean).join(' · ');
    foot.title=note;
    const points=values(saved);
    const hint=$('minuteHint');
    hint.hidden=points.length>0||liveHeader()&&tail.length>0;
    if(!hint.hidden){
      hint.textContent=busy||!saved?'正在读取分钟报价…':saved.failed?'分时来源暂不可用，日 K 数据不受影响':
        isIndex?'数据源暂未提供该交易日的指数分钟报价':
        phase==='all'?'该交易日暂无可核实的分钟报价':empty(d,phase);
      if(!busy&&saved&&saved.failed){
        const retry=document.createElement('button');retry.textContent='刷新分时';retry.onclick=refresh.onclick;hint.append(retry);
      }
      if(!busy&&saved&&item.id==='i:RVX'){
        const link=document.createElement('a');
        link.href='https://www.cboe.com/us/indices/dashboard/RVX/';
        link.target='_blank';link.rel='noopener noreferrer';
        link.textContent='到 Cboe 查看 RVX 最新走势 ↗';hint.append(link);
      }
    }
    selectedPoint=null;draw();
  }
  function paint(){
    if(active&&!frame)frame=requestAnimationFrame(()=>{frame=0;if(active)draw()});
  }
  new ResizeObserver(paint).observe(plot);
  window.addEventListener('dreamthemechange',paint);
  function draw(){
    const {width:w,height:h}=plot.getBoundingClientRect();
    if(!item||w<140||h<90)return;
    const data=entry(item,day())?.data,series=plotSeries(data);
    const points=scope().flatMap(name=>series[name]);
    const g=plot.getContext('2d');
    const ratio=Math.min(3,window.devicePixelRatio||1);
    if(plot.width!==Math.round(w*ratio)||plot.height!==Math.round(h*ratio)){
      plot.width=Math.round(w*ratio);plot.height=Math.round(h*ratio);
    }
    g.setTransform(ratio,0,0,ratio,0,0);g.clearRect(0,0,w,h);
    $('minuteReadout').replaceChildren();
    if(!points.length){offset=null;return}
    $('minuteHint').hidden=true;
    const ink=plotColors(plot),axis=ink('minute-axis'),grid=ink('minute-grid'),tick=ink('minute-tick');
    const colors={};
    for(const name of phases)colors[name]=ink(tones[name]);
    const spans=day().spans;
    const [from,to]=spans[phase];
    const compact=w<600,showLabels=phase==='all'&&h>=230;
    const top=showLabels?66:46,base=h-32,left=compact?12:22;
    const figures=points.map(p=>p.value);
    const high=Math.max(...figures),low=Math.min(...figures);
    const step=niceStep((high-low||Math.abs(high)*.005||.01)/Math.max(2,Math.min(8,Math.floor((base-top)/55))));
    const topPrice=Math.ceil(high/step+.3)*step;
    const botPrice=Math.floor(low/step-.3)*step;
    const f=chartFormatter(topPrice-botPrice,Math.max(2,(base-top)/55));
    const font=(bold=false,size=compact?11:12)=>(bold?'600 ':'')+size+'px "Segoe UI",Arial,"Microsoft YaHei",sans-serif';
    g.font=font(true);
    const gutter=Math.min(w*.34,Math.max(compact?60:74,Math.ceil(g.measureText(f(high)).width)+20));
    const right=w-gutter,span=right-left;
    const x=m=>left+(m-from)/(to-from)*span;
    const y=v=>top+(topPrice-v)/(topPrice-botPrice)*(base-top);
    const last=points.at(-1),hover=selectedPoint!=null&&!!points[selectedPoint];
    const p=hover?points[selectedPoint]:last,xp=x(p.m),yp=y(p.value);
    offset={left,right,from,to,points};
    const info=p.stamp?p:data.summaries[p.phase],pct=change(p.value,info.ref);
    const caption=p.stamp?(p===last?p.label:p.source):pointLabel(p,data.s,p===last);
    const guide=p.phase==='post'?'收盘':'前收';
    $('minuteReadout').innerHTML='<b style="color:var(--'+tones[p.phase]+')"><i class="dot" style="background:currentColor"></i>'+
      caption+'</b><span>'+cursorTime(p)+' ET</span><b>'+detailPrice(p.value)+(index(item)?' 点':'')+'</b>'+
      '<b class="'+trend(pct)+'">'+percent(pct)+'</b>'+
      '<span class="basis">'+(info.ref?'较'+guide+' '+detailPrice(info.ref):index(item)?'':guide+'待核对')+
      (p.isolated?' · 源报价短暂回到前收，单独标点':'')+'</span>';
    function line(a,b,u,v,color,dash=[]){
      g.beginPath();g.lineWidth=1;g.strokeStyle=color;g.setLineDash(dash);
      g.moveTo(a,b);g.lineTo(u,v);g.stroke();g.setLineDash([]);
    }
    function label(s,a,b,color=axis,align='center',bold=false,limit=w){
      g.font=font(bold);g.textAlign=align;g.textBaseline='middle';g.fillStyle=color;g.fillText(s,a,b,limit);
    }
    function chip(text,a,b,width,bg,fg){
      g.fillStyle=bg;g.beginPath();g.roundRect(a,b-11,width,22,3);g.fill();
      label(text,a+width/2,b,fg,'center',true,width-6);
    }
    const cursorY=Math.min(base-10,Math.max(top+10,yp));
    const cursorX=Math.min(right-26,Math.max(left+26,xp));
    for(const name of scope()){
      const [a,b]=spans[name];
      if(name!=='regular'){
        const wash=g.createLinearGradient(0,top,0,base);
        wash.addColorStop(0,colors[name]+'0b');wash.addColorStop(1,colors[name]+'05');
        g.fillStyle=wash;g.fillRect(x(a),top,x(b)-x(a),base-top);
      }
      if(showLabels&&x(b)-x(a)>76)label(labels[name],(x(a)+x(b))/2,top-13,colors[name]+'e3');
    }
    for(let v=botPrice,k=0;v<=topPrice+step*.001&&k<20;v=botPrice+(++k)*step){
      const yy=Math.round(y(v))+.5;
      line(left,yy,right,yy,grid);
      if(Math.abs(yy-cursorY)>19)label(f(v),right+10,yy,tick,'left',false,gutter-13);
    }
    const marks=phase==='all'?[from,570,spans.regular[1],to]:[from,to];
    const gap=compact?60:76;
    for(let m=from+60;m<to;m+=60){
      if(marks.every(n=>Math.abs(x(n)-x(m))>=gap))marks.push(m);
    }
    for(const m of marks){
      const a=x(m);
      if(phase==='all'&&(m===570||m===spans.regular[1]))line(a,top,a,base,'#606f80',[4,4]);
      else line(a,top,a,base,grid);
      const at=m===from?left:m===to?right:a;
      if(!hover||Math.abs(at-cursorX)>(m===from||m===to?68:50))
        label(clock(m),at,base+16,axis,m===from?'left':m===to?'right':'center');
    }
    for(const name of scope()){
      const group=series[name],color=colors[name],end=group.at(-1);
      const ref=end?.stamp?end.ref:data?.summaries[name].ref;
      const [a,b]=spans[name];
      if(ref&&ref<topPrice&&ref>botPrice){
        line(x(a),y(ref),x(b),y(ref),ink('minute-ref'),[5,4]);
      }
      if(!group.length)continue;
      const fill=g.createLinearGradient(0,top,0,base);
      fill.addColorStop(0,color+'38');fill.addColorStop(1,color+'02');
      for(let i=0;i<group.length;){
        const first=i;
        while(i+1<group.length&&!group[i].isolated&&!group[i+1].isolated&&adjacent(group[i],group[i+1]))i++;
        if(i===first){
          g.beginPath();g.arc(x(group[i].m),y(group[i].value),1.85,0,2*Math.PI);
          if(group[i].isolated){g.strokeStyle=color;g.lineWidth=1;g.stroke()}
          else {g.fillStyle=color;g.fill()}
        }else{
          g.beginPath();g.moveTo(x(group[first].m),y(group[first].value));
          for(let k=first+1;k<=i;k++)g.lineTo(x(group[k].m),y(group[k].value));
          g.lineJoin='round';g.lineCap='round';g.lineWidth=1.7;g.strokeStyle=color;g.stroke();
          g.lineTo(x(group[i].m),base);g.lineTo(x(group[first].m),base);
          g.closePath();g.fillStyle=fill;g.fill();
        }
        i++;
      }
    }
    if(hover){
      line(xp,top,xp,base,axis,[4,4]);line(left,yp,right,yp,axis,[4,4]);
      chip(clock(Math.floor(p.m)),cursorX-26,base+15,52,'#38475a','#fff');
    }else line(xp,yp,right,yp,colors[p.phase]+'b4',[4,3]);
    chip(f(p.value),right+2,cursorY,gutter-5,colors[p.phase],ink('plot'));
    for(const [r,c] of [[7,colors[p.phase]+'3f'],[3.5,colors[p.phase]]]){
      g.beginPath();g.arc(xp,yp,r,0,2*Math.PI);g.fillStyle=c;g.fill();
    }
  }
  function pointAt(e){
    if(!active||!offset)return;
    const {left,right,from,to,points}=offset;
    const x=e.clientX-plot.getBoundingClientRect().left;
    const m=from+(x-left)/(right-left)*(to-from);
    const pos=model.nearest(points,m);
    selectedPoint=pos>=0&&Math.abs(points[pos].m-m)<Math.max(2,(to-from)*10/(right-left))?pos:null;
    paint();
  }
  plot.addEventListener('pointermove',pointAt);
  plot.addEventListener('pointerdown',pointAt);
  plot.addEventListener('pointerleave',()=>{selectedPoint=null;paint()});
  plot.addEventListener('keydown',e=>{
    if(!active||!offset||e.altKey||e.ctrlKey||e.metaKey)return;
    const end=offset.points.length-1;
    if(e.key==='Home')selectedPoint=0;
    else if(e.key==='End')selectedPoint=end;
    else if(e.key==='ArrowLeft')selectedPoint=Math.max(0,(selectedPoint??end)-1);
    else if(e.key==='ArrowRight')selectedPoint=Math.min(end,(selectedPoint??end)+1);
    else if(e.key==='Escape')selectedPoint=null;
    else return;
    e.preventDefault();paint();
  });
  return {reset,loading,install,leave,list,watch,header,paint,scheduleWatch,visibleRows,regular,liveHeader,pulse,current,
    watchingLive:()=>showWatch&&watchMode==='regular'};
};
