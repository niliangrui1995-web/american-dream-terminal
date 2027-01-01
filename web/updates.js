'use strict';

// Rendering and user controls are independent of polling and catalog state.
function createUpdatePanel({$,byId,escapeHTML,qty,notify,onConflicts,account,publishedTerminal,check}){
  let userChecking=false,lastTimes,priorSignature='';
  const loadedSite=publishedTerminal&&document.querySelector('meta[name="dream-site"]')?.content;
  const validSite=value=>typeof value==='string'&&/^[a-f0-9]{64}$/.test(value);
  let newSite=false;
  function updateSiteNote(){
    const note=$('siteUpdate');
    if(!note||!newSite)return;
    const pending=account?.dirty?.()||account?.problem?.()||['saving','pending'].includes(account?.status?.());
    const text=pending?'网页已更新。请保持本页打开，先在自选列表底部确认修改已同步。':
      '网页已更新。行情仍会自动刷新。要使用新版，请整页刷新并重新登录。';
    if(note.textContent!==text)note.textContent=text;
  }
  // Never turn a change of client code into an overdue market, or navigate
  // away from a user's edits. The original page digest stays fixed for this tab.
  function checkSite(cloud){
    const note=$('siteUpdate');
    if(!note||!validSite(loadedSite))return;
    const changed=validSite(cloud?.site)&&loadedSite!==cloud.site;
    if(changed===newSite)return;
    newSite=changed;
    const button=$('updates');
    if(changed){
      updateSiteNote();
      button.dataset.newSite='true';
      button.setAttribute('aria-describedby','siteUpdate');
    }else{
      delete button.dataset.newSite;
      button.removeAttribute('aria-describedby');
      note.textContent='';
    }
    note.hidden=!changed;
  }
  if(validSite(loadedSite))window.addEventListener('profile-status',updateSiteNote);
  function localDateTime(epoch){
    if(!epoch||!Number.isFinite(new Date(epoch*1000).getTime()))return '—';
    if(window.dreamLocalDateTime)return window.dreamLocalDateTime(epoch*1000);
    const d=new Date(epoch*1000),pad=v=>String(v).padStart(2,'0');
    return [d.getFullYear(),pad(d.getMonth()+1),pad(d.getDate())].join('-')+' '+pad(d.getHours())+':'+pad(d.getMinutes());
  }
  function linkGap(el){
    const item=byId.get(el.dataset.id);
    el.disabled=!item;
    el.title=item?.name||'尚无可用日线';
  }
  // A status update may be drawn before its new catalog has arrived.
  window.addEventListener('market-ready',()=>{
    for(const el of $('updateMenu').querySelectorAll('.gapRows button'))linkGap(el);
  });
  function addSymbols(box,keys){
    for(const key of keys){
      const el=document.createElement('button');el.dataset.id=key;el.textContent=key.slice(2);
      linkGap(el);box.append(el);
    }
  }
  function drawGaps(section,title,container,keys,text){
    $(section).hidden=!keys.length;
    if(!keys.length)$(section).open=false;
    $(title).textContent=text+' · '+qty(keys.length)+' 个标的';
    const box=$(container), sig=keys.join(',');
    if(box.dataset.ids===sig)return;
    box.dataset.ids=sig;box.replaceChildren();
    addSymbols(box,keys);
  }
  const reasons=[
    ['unavailable','数据源请求失败或受限'],['conflict','价量、代码或零成交记录有分歧'],
    ['rejected','报价或代码未通过校验，待复查'],['unsupported','腾讯常规日线不支持此代码'],
    ['zero','零量记录待核，未确认无成交'],
    ['positive','有成交回执，缺完整日线'],['prior','有成交量，CTA 仅有前收'],
    ['identity','证券身份待核'],['invalid','报价或日线字段待核'],
    ['unanswered','查过，未取得当日有效记录'],['pending','尚无核验结论']
  ];
  function symbols(keys){
    return Array.isArray(keys)?[...new Set(keys.filter(k=>typeof k==='string'&&/^[si]:[^,\s]{1,64}$/.test(k)))]:[];
  }
  function renderMissing(keys,groups){
    const box=$('gapGroups'),rest=new Set(keys);
    const parts=[];
    if(box&&groups&&keys.length){
      for(const [name,label] of reasons){
        const ids=symbols(groups[name]).filter(k=>rest.delete(k));
        if(ids.length)parts.push([label,ids]);
      }
    }
    // Older publications lack a breakdown. Never hide an unassigned symbol.
    const grouped=!!parts.length&&!rest.size;
    if(box){
      box.hidden=!grouped;
      const sig=grouped?JSON.stringify(parts):'';
      if(sig!==box.dataset.groups){
        box.dataset.groups=sig;box.replaceChildren();
        if(grouped)for(const [label,ids] of parts){
          const section=document.createElement('details'),title=document.createElement('summary');
          title.textContent=label+' · '+qty(ids.length);
          const rows=document.createElement('div');rows.className='gapRows';
          addSymbols(rows,ids);section.append(title,rows);box.append(section);
        }
      }
    }
    $('gapRows').hidden=grouped;
    if(grouped){
      $('syncGaps').hidden=false;
      $('gapTitle').textContent='暂无完整日线 · '+qty(keys.length)+' 个标的，按原因查看';
      if($('gapRows').dataset.ids){$('gapRows').dataset.ids='';$('gapRows').replaceChildren()}
    }else drawGaps('syncGaps','gapTitle','gapRows',keys,'暂无有效日线');
  }
  function renderPriorClose(u,keys){
    const shown=symbols(keys).filter(k=>k.startsWith('s:'));
    if($('syncPriorClose'))drawGaps('syncPriorClose','priorCloseTitle','priorCloseRows',shown,'有成交量，CTA 仅有前收');
    // Never attach preview verdicts to the older published catalog.
    const ids=u.preview?[]:shown;
    const revision=u.cloud?.revision,identityRevision=u.identityRevision;
    const signature=ids.length?[u.day,u.version,revision,identityRevision,...ids].join(','):'';
    if(signature===priorSignature)return;
    priorSignature=signature;
    window.dispatchEvent(new CustomEvent('cta-prior-close',{detail:{day:u.day,version:u.version,revision,identityRevision,ids}}));
  }
  function renderTimes(){
    if(!lastTimes)return;
    const {stages,step,combined,running,checked,next,retry,saved}=lastTimes;
    $('lastCheck').textContent=localDateTime(checked);
    $('nextClose').textContent=localDateTime(next);
    $('nextRetry').textContent=localDateTime(retry);
    if(saved!==undefined)$('cloudSaved').textContent='上次发布 '+localDateTime(saved/1000);
    $('syncProgress').hidden=!stages.length;
    $('syncStages').innerHTML=stages.map(({name,at},i)=>{
      const kind=i<step?'done':i===step?'next':'';
      const done=combined?.includes(i+1)?'已合并':'已检查';
      const state=i<step?done:i===step?(running&&at<=Date.now()/1000?'检查中':'下一步'):'待检查';
      const time=localDateTime(at);
      return '<li class="'+kind+'"><span>'+escapeHTML(name)+'</span><time title="'+time+'">'+
        (time.slice(5)||time)+'</time><small>'+state+'</small></li>';
    }).join('');
  }
  window.addEventListener('dreamzonechange',renderTimes);
  function renderStages(u){
    const audit=u.review||{}, s=u.screening||{};
    lastTimes={stages:u.stages||[],step:u.step||0,combined:audit.combined,running:u.running,
      checked:u.checked,next:u.next,retry:u.retry,saved:u.cloud?.saved};
    renderTimes();
    const confirmed=audit.volumeConfirmed>0?' · 成交量订正 '+qty(audit.volumeConfirmed)+' 只':'';
    $('syncVerdict').textContent=audit.market==='ready'?'市场日文件已核对 · 跨源比对 '+qty(audit.compared)+' 只'+confirmed:
      audit.market==='waiting'?(u.cloud?'全市场日文件待下次核验':'全市场日文件暂未就绪，将自动补查'):
      audit.market==='installed'?'已复用本地历史日线':'';
    const fresh=s.ready&&!s.stale&&s.day===u.day;
    $('syncPicks').dataset.final=String(!!(fresh&&!s.preliminary&&!s.running));
    $('syncPicks').textContent=s.running?'选股中 · '+(s.note||'正在计算'):s.error||
      (fresh?(s.preliminary?['初选名单',...(s.waitingFor||[]).map(
        v=>v==='等待复权清单终核'?'公司行动清单终核中':v)].join(' · '):'正式名单已更新'):'等待当日选股数据');
    // The server includes prior-only closes in the comparison veto. Display
    // each of those in its dedicated group, without declaring a price error.
    const held=symbols(audit.conflicts),prior=new Set($('syncPriorClose')?
      symbols(audit.priorCloseOnly).filter(k=>k.startsWith('s:')):[]);
    drawGaps('syncConflicts','conflictTitle','conflictRows',held.filter(k=>!prior.has(k)),'日线价量待核查');
    renderPriorClose(u,audit.priorCloseOnly);
    onConflicts(u.day,u.preview?[]:held,u);
  }
  function showCloudSync(cloud){
    $('cloudPanel').hidden=false;
    $('cloudSaved').title=cloud.source?'云端发布 · GitHub 版本 '+cloud.source.slice(0,12):'';
    $('cloudLogout').hidden=!cloud.signedIn;
    $('updateMenu').querySelector('h3').textContent='云端日线';
    $('updates').setAttribute('aria-label','查看云端日线更新');
    $('updates').dataset.cloud='true';
    $('nextClose').parentElement.hidden=false;
    $('retryRow').hidden=true;
    $('updateState').textContent='云端日线';
    $('syncHint').textContent='检查与发布时间按当地时间显示，交易日按美东时间显示。';
    $('checkNow').lastElementChild.textContent='刷新网页行情';
  }
  // Opening the frozen bars can invalidate a previously reported source.
  let previewStatus;
  function coverage(u){
    const c=window.closingCoverage;
    return c?.day===u.preview.day&&c?.revision&&c.revision===u.cloud?.revision?c:null;
  }
  function recount(){
    if(!previewStatus)return;
    const {preview,day,error}=previewStatus;
    const {moves,sourceMoves,priceMoves=0,isolatedCloses,isolatedMoves=0}=coverage(previewStatus)||{};
    const count=Number.isSafeInteger(moves)&&moves>0&&moves<=preview.stocks?
      qty(moves)+' 只股票已核对 Nasdaq 涨跌。':'';
    const raw=Number.isSafeInteger(sourceMoves)&&sourceMoves>0&&moves+sourceMoves<=preview.stocks?
      qty(sourceMoves)+' 只按相邻两日源价计算涨跌。':'';
    const prices=Number.isSafeInteger(priceMoves)&&priceMoves>0&&moves+sourceMoves+priceMoves<=preview.stocks?
      qty(priceMoves)+' 只按两日市场原价核对 Nasdaq 涨跌，成交量沿用源日线。':'';
    const validSingles=Number.isSafeInteger(isolatedCloses)&&isolatedCloses>0&&
      Number.isSafeInteger(isolatedMoves)&&isolatedMoves>=0&&isolatedMoves<=isolatedCloses;
    const separate=validSingles&&isolatedMoves?
      '另有 '+qty(isolatedMoves)+' 只按相邻两日独立收盘价计算涨跌，不补画日 K。':'';
    const single=validSingles&&isolatedCloses>isolatedMoves?
      '另有 '+qty(isolatedCloses-isolatedMoves)+' 只标为「仅收盘」，不计算涨跌，也不补画日 K。':'';
    const note=count+prices+raw+separate+single+'股票日 K 预览使用源行情。复权及更长周期截至 '+day;
    $('syncNote').textContent=[error,note].filter(Boolean).join(' · ');
  }
  function renderUpdate(u){
    checkSite(u.cloud);
    const preview=u.preview;
    previewStatus=preview?u:null;
    if(preview){
      // The official catalog is deliberately unchanged. Never reuse its counts,
      // gaps, verdicts or timestamps for the next day's raw close.
      const stats=coverage(u)?.stats,review=stats?.review;
      u={...u,...preview,review:{priorCloseOnly:symbols(review?.priorCloseOnly),conflicts:symbols(review?.conflicts)},
        backlog:0,missingSymbols:symbols(stats?.missingSymbols),gapReasons:stats?.gapReasons,
        emptySymbols:symbols(stats?.emptySymbols),haltedSymbols:symbols(stats?.haltedSymbols)};
    }
    const busy=u.running||u.queued, state=busy?'loading':preview?'preview':u.phase;
    $('updates').dataset.phase=state;
    $('updateState').textContent=busy?'更新中':u.error?'待重试':'自动更新';
    $('targetDay').textContent=u.day?u.day+' 美东':'';
    const s=u.screening,verified=s?.ready&&!s.stale&&!s.running&&!s.error&&s.day===u.day&&!s.waiting&&
      s.version===u.version&&(s.reportVersion??s.version)===u.version;
    const brief=preview?'收盘预览':u.overdue?'已过期':busy||s?.running?'核验中':u.error||s?.error?'待重试':
      !verified?'待核验':s.preliminary?'初选':s.preliminary===false&&s.step===4?'已终核':'待核验';
    if(u.day){
      $('updated').textContent=u.day.slice(5)+' 美东 · '+brief;
      $('updated').dateTime=u.day;
      $('updates').title=u.day+' 美东收盘 · '+(brief==='已终核'?'日线已核验 · 正式名单':brief)+' · 查看更新详情';
    }
    $('updates').dataset.verdict=brief;
    if(preview)recount();
    else $('syncNote').textContent=[u.error,u.message,u.backlog?'另有 '+u.backlog+' 个交易日待复查':''].filter(Boolean).join(' · ');
    $('syncStocks').textContent=preview?qty(u.stocks)+' 可预览':qty(u.stocks)+' / '+qty(u.stockTotal);
    $('syncIndices').textContent=preview?qty(u.indices)+' 可预览':qty(u.indices)+' / '+qty(u.indexTotal);
    renderStages(u);
    $('retryRow').hidden=!u.retry;
    renderMissing(symbols(u.missingSymbols),u.gapReasons);
    drawGaps('syncEmpty','emptyTitle','emptyRows',u.emptySymbols||[],'无成交记录');
    drawGaps('syncHalts','haltTitle','haltRows',u.haltedSymbols||[],'交易所确认全天停牌');
    $('checkNow').disabled=busy;
    $('checkNow').lastElementChild.textContent=busy?'正在检查…':'检查更新';
    if(u.cloud){
      showCloudSync(u.cloud);
      if(u.overdue){
        $('updateState').textContent=preview?'云端日线':u.overdue==='market'?'行情过期':'核验超时';
        if(preview)$('syncHint').textContent='检查与发布时间按当地时间显示。「源价」比较相邻两日的未复权收盘价。缺少可比价格时涨跌留空，缺项按计划复查。';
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
  $('checkNow').onclick=async()=>{
    if(publishedTerminal){
      $('checkNow').disabled=true;
      account.check();
      try{return await check({manual:true})}
      finally{$('checkNow').disabled=false}
    }
    $('checkNow').disabled=true;userChecking=true;
    try{
      const r=await fetch('/api/update/check',{method:'POST',headers:{'X-Atlas-Request':'update'}});
      if(!r.ok)throw Error();
    }catch{userChecking=false;notify('检查失败，请稍后重试')}
    return check({afterWrite:true});
  };
  function offline(){
    previewStatus=null;
    $('updates').dataset.phase='error';$('updateState').textContent='服务离线';
    $('updates').dataset.verdict='离线';$('updates').title='未连上行情服务，显示上次行情';
    $('updated').textContent=($('updated').dateTime||'').slice(5)+' · 离线';
    $('syncNote').textContent='未连上行情服务，请检查连接后重试。';
    $('checkNow').disabled=false;$('checkNow').lastElementChild.textContent='重新连接';
    userChecking=false;
  }
  return {render:renderUpdate,offline,recount,checkSite,hasNewSite:()=>newSite};
}
