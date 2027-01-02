'use strict';
(() => {
  const dialog=$('screenDlg'), actionDialog=$('actionDlg'), esc=escapeHTML;
  reviewUI=createReview();
  const columns=[['symbol','股票'],['close','收盘'],['marketCap','市值（亿美元）'],['rps50','RPS 50'],
    ['rps120','RPS 120'],['rps250','RPS 250'],['hits','入选路径']];
  const names={pass:'入选',review:'待核查',fail:'未入选',departed:'已离池'};
  const capsWaiting='等待当日市值核验';
  // Keep the engine's branch IDs for rule lookups. The overlap is a view, not a new signal.
  const pathNames=new Map([['MRGC','强势股'],['SXHCG','趋势股']]);
  const pathName=k=>pathNames.get(k)??k;
  const both=r=>r.status==='pass'&&r.hits.includes('MRGC')&&r.hits.includes('SXHCG');
  function pathLabels(r){
    if(r.status!=='pass')return [];
    if(both(r))return ['双强股',...r.hits.filter(k=>!pathNames.has(k))];
    return r.hits.map(pathName);
  }
  function routeTag(label,compact=false){
    const kind=label==='双强股'?' both':label==='趋势股'?' trend':'';
    const tip=label==='双强股'?'双强股 · 同时符合强势股和趋势股':'单强 · 仅符合'+label;
    return '<span class="routeTag'+kind+'"'+(compact?' title="'+esc(tip)+'" aria-label="'+esc(tip)+'"':'')+'>'+
      esc(compact?label.slice(0,-1):label)+'</span>';
  }
  const onlySingle=$('onlySingle'),screenOnlySingle=$('screenOnlySingle');
  function matches(r,group){
    if(reviewGroups.has(group)&&group!=='pass')return report===primary&&reviewMatch(report,r,group);
    if(group==='difference')return different.has(r.symbol);
    if(group==='both')return both(r);
    if(group.startsWith('path:')){
      const key=group.slice(5);
      return r.status==='pass'&&r.hits.includes(key)&&(!onlySingle.checked||!pathNames.has(key)||!both(r));
    }
    return group==='all'||group===r.status;
  }
  const pageSize=80;
  let report=null, key='rps120', order=-1, page=0, group='pass', scope='', current='', rows=[], token=0;
  let dictionary=new Map(), fresh=false;
  let primary=null,different=new Set(),priorSymbols=new Set();
  const modeText=m=>({tdx:'通达信兼容',window:'窗口最大回撤',custom:'自定义'})[m]||'';
  const compare=$('screenCompare');
  function deriveReport(source,changes){
    // load() binds the verified HTTP revision as a non-enumerable property.
    // Keep it on local views without copying it into exported market data.
    const next={...source,...changes};
    const revision=Object.getOwnPropertyDescriptor(source,'cloudRevision');
    if(revision)Object.defineProperty(next,'cloudRevision',revision);
    return next;
  }
  function switchReport(alternate){
    const comparison=primary?.comparison;
    report=primary;
    if(alternate&&comparison){
      const rows=primary.rows.map(row=>{
        const change=comparison.changes[row.symbol];
        if(!change)return row;
        const {columns=[],...other}=change,values=row.values.slice();
        for(const [index,value] of columns)values[index]=value;
        return {...row,...other,values};
      });
      report=deriveReport(primary,{rows,counts:comparison.counts,meta:comparison.meta});
    }
    different=new Set(comparison?[...comparison.added,...comparison.removed]:[]);
    compare.hidden=!comparison;
    compare.setAttribute('aria-pressed',String(report!==primary));
    if(comparison){
      compare.textContent=report===primary?'对照'+modeText(comparison.meta.drawdownMode):'返回主策略';
      compare.title=primary.pendingCaps?'等待当日市值核验后自动计算':'对照模式只影响本窗口。新增 '+(comparison.added.join('、')||'无')+
        '。移出 '+(comparison.removed.join('、')||'无');
    }
  }
  compare.onclick=()=>{
    if(!fresh||!primary?.comparison)return;
    endScreenSequence();
    switchReport(report===primary);
    updateUniverse();render();
  };
  const num=(x,n=1)=>x==null?'—':price(x,n);
  const pct=x=>x==null?'—':price(x,2)+'%';
  const notice=s=>{$('screenStatus').hidden=!s;$('screenStatus').textContent=s};
  function showDailyGaps(history){
    const panel=$('screenGaps');
    if(!panel)return;
    const title=$('screenGapSummary'),groups=$('screenGapGroups'),codes=history?.missingDaily;
    panel.open=false;
    groups.replaceChildren();
    title.textContent='';
    panel.hidden=!Array.isArray(codes)||!codes.length;
    if(panel.hidden)return;
    // A listing may lack its first bar even after a no-trade receipt clears it.
    // Only the membership check determines which symbols still block the screen.
    const pending=new Set(Array.isArray(history.pendingListings)?history.pendingListings:[]);
    title.textContent='待补日线明细 · '+qty(codes.length)+' 只'+(codes.length<=3?'　'+codes.join('、'):'');
    function addGroup(label,symbols){
      if(!symbols.length)return;
      const term=document.createElement('dt'),list=document.createElement('dd');
      term.textContent=label+' · '+qty(symbols.length)+' 只';
      list.textContent=symbols.join('　');
      groups.append(term,list);
    }
    const volumes=history.gapVolumes,cta=[],disputed=[],first=[],missing=[];
    const record=x=>x&&typeof x==='object'&&!Array.isArray(x);
    const shares=n=>Number.isSafeInteger(n)&&n>0;
    for(const symbol of codes){
      const pair=record(volumes)&&Object.hasOwn(volumes,symbol)?volumes[symbol]:null;
      const differs=record(pair)&&Object.hasOwn(pair,'tencent')&&Object.hasOwn(pair,'nasdaq')&&
        shares(pair.tencent)&&shares(pair.nasdaq)&&pair.tencent!==pair.nasdaq;
      const group=priorSymbols.has(symbol)?cta:pending.has(symbol)?first:differs?disputed:missing;
      if(!differs)group.push(symbol);
      else if(group===disputed)group.push(symbol+'（'+qty(pair.tencent)+' / '+qty(pair.nasdaq)+'）');
      else group.push(symbol+'（腾讯 '+qty(pair.tencent)+' / Nasdaq '+qty(pair.nasdaq)+' 股）');
    }
    addGroup('有成交量，CTA 仅有前收',cta);
    addGroup('成交量不一致（腾讯 / Nasdaq，股）',disputed);
    addGroup('暂无首根日线',first);
    addGroup('缺当日日线',missing);
    $('screenGapBody').scrollTop=0;
  }
  const sec=s=>byId.get('s:'+s);
  function chartItem(row){
    if(row.departed)return null;
    const t=sec(row.symbol);
    return row.securityId&&t?.securityId&&t.securityId!==row.securityId?null:t;
  }
  // The engine keeps the source row for investigation. It can be a previous
  // day's close or a zero placeholder, neither of which is a trade today.
  const dayBar=r=>r.last===report.day&&Number.isFinite(r.volume)&&r.volume>0?r:null;
  // The CTA can report valid volume alongside a prior session's last sale.
  const dayClose=r=>priorSymbols.has(r.symbol)?null:dayBar(r)?.close;
  const barHint=r=>r.last!==report.day?(priorSymbols.has(r.symbol)?
    'CTA 有成交量但仅有前收，缺少当日源日线，末条记录为 '+r.last:'缺少当日日线，末条记录为 '+r.last):
    !dayBar(r)?'当日没有有效成交量，暂不显示收盘价和成交量':
    priorSymbols.has(r.symbol)?'CTA 仅有前收，保留成交量，暂不显示当日收盘价':'';
  const capSource=()=>report.meta.capSource??'Nasdaq';
  function capBasis(){
    const asOf=report.meta.capAsOf;
    if(typeof view.capBasis==='function')return view.capBasis(report.day,asOf,capSource());
    // The old entry script can load this file beside its Nasdaq-only quotes.
    // Keep its original date checks and never send a fallback amount to it.
    if(capSource()!=='Nasdaq'||asOf!=null&&asOf!==report.day)return '';
    return asOf?'Nasdaq 标注':'收盘价量匹配';
  }
  const amount=r=>{
    if(r.departed)return null;
    const t=sec(r.symbol);
    if(r.last!==report.day||report.version!==catalogVersion||!t||t.identityIssue||
       t.securityId!==r.securityId||t.last!==report.day||!capBasis())return null;
    if('marketCap' in r)return r.marketCap;
    return capBatch?.source===capSource()?capValue(t,report.day,r.securityId):null;
  };
  function screenMark(t,r,cap){
    if(!t||r.securityId!==t.securityId||r.last!==report.day||report.version!==catalogVersion)return '';
    return cap!=null||view.priorLogoDay(t,capBatch,catalogVersion,identityRevision)?companyMark(t):'';
  }
  const capRule=meta=>'市值 ≥ '+view.capInYi(meta.minMarketCap)+' 亿美元';
  const poolRule=meta=>'收盘'+capRule(meta)+(meta.minListingYears?' · 上市满 '+meta.minListingYears+' 年':'');
  const capMin=$('screenCapMin'),capMax=$('screenCapMax'),capClear=$('screenCapClear');
  const capFormat=new Intl.NumberFormat('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
  const capText=v=>v==null?'—':v<1e6?'&lt;0.01':capFormat.format(v/1e8);
  const capTip=v=>(v==null?'':view.capInYi(v)+' 亿美元 · ')+view.capTitle(v,report.day,report.meta.capAsOf,capSource());
  let range, rangedRows=[], missingCaps=[], missingCount=0, groupStats;
  const pick=(r,k)=>k==='close'?dayClose(r):k==='marketCap'?amount(r):k==='hits'?pathLabels(r).join(' · ')||names[r.status]:r[k];
  const cmp=(a,b)=>{
    const x=pick(a,key),y=pick(b,key);
    if(x==null||y==null)return (x==null)-(y==null)||a.symbol.localeCompare(b.symbol);
    return order*(typeof x==='string'?x.localeCompare(y):x-y)||a.symbol.localeCompare(b.symbol);
  };
  const val=(r,name)=>r.values[dictionary.get(name)];
  const dot=v=>v===1?'yes':v===0?'no':'na';
  const badge=v=>'<span class="ruleFlag '+dot(v)+'">'+(v===1?'通过':v===0?'未过':'缺数')+'</span>';
  const pendingZero=/零成交记录与同日成交证据不符/;
  const conflict=/收盘价不符|成交量不符|日文件与本地|同日成交证据不符/;
  const hasReason=(row,pattern)=>typeof pattern==='function'?pattern(row):row.issues.some(text=>pattern.test(text));
  const onlyPrior=row=>priorSymbols.has(row.symbol)&&!hasReason(row,conflict);
  const reasons=[
    ['history','历史过短',/历史不足/],
    ['gaps','缺交易日或成交量',/缺当日日线|缺 .*交易日|无有效成交量|含零成交|累计 COUNT/],
    ['prior','仅有前收',onlyPrior],
    ['conflict','价量冲突',conflict],
    ['zero','零成交待核',pendingZero],
    ['identity','证券身份',/证券身份|发行人|股类或交易所|身份不一致/],
    ['marketCap','市值待核实',/当日市值/],
    ['action','公司行动与行情',/^\d{4}-\d\d-\d\d |证券或公司行动|复权|经核实的连续/],
    ['missing','指标缺数',/规则中|规则所需/]
  ];
  function reviewGuide(row,meta){
    if(row.status!=='review')return '';
    const tips=[];
    if(hasReason(row,/当日市值/))tips.push('当日市值核实后重新选股。');
    if(row.tradedBars!=null&&row.tradedBars<meta.history){
      tips.push('本策略需要 '+qty(meta.history)+' 个有效成交日，当前可用 '+qty(row.tradedBars)+' 个。');
    }
    if(hasReason(row,/身份|归属|复权|分拆|分派|除息|合股|并购|跨源分歧/)){
      tips.push('跨越存疑日期的涨幅暂不参与排名。核实后重新计算。');
    }
    if(onlyPrior(row)){
      tips.push('CTA 仅有前收，当日收盘价不参与选股。');
    }else if(!dayBar(row)||hasReason(row,conflict)){
      tips.push('等待当日收盘数据补齐或更正，再核对收盘价和成交量。');
    }
    if(!tips.length)tips.push('更新后重新核对，计算窗口内的缺口不会用前收价填充。');
    return '<div class="reviewGuide"><b>暂不入选</b>　'+tips.map(esc).join(' ')+'</div>';
  }
  // The selected group, search term and sort order never change these totals.
  // Count each matching reason independently, since a row can have several.
  function summarizeGroups(){
    const counts=new Map(), byReason=new Map(), departed=priorOnly();
    const add=(map,id)=>map.set(id,(map.get(id)||0)+1);
    const paths=Object.keys(report.meta.branches).map(k=>'path:'+k);
    const changes=report===primary&&report.review?.comparable?
      [...reviewGroups.keys()].filter(key=>key!=='pass'):[];
    counts.set('exit',departed.length);
    for(const row of rangedRows){
      add(counts,row.status);
      if(different.has(row.symbol))add(counts,'difference');
      if(row.status==='pass'){
        if(both(row))add(counts,'both');
        for(const id of paths)if(matches(row,id))add(counts,id);
      }else if(row.status==='review'){
        for(const [id,,pattern] of reasons)if(hasReason(row,pattern))add(byReason,id);
      }
      for(const id of changes)if(reviewMatch(report,row,id))add(counts,id);
    }
    return {counts,byReason,departed};
  }
  function refreshReasons(){
    const el=$('screenReason'),saved=el.value;
    el.hidden=group!=='review';
    if(el.hidden){el.value='';return}
    el.replaceChildren(new Option('全部待核查原因',''));
    for(const [id,label] of reasons){
      const n=groupStats.byReason.get(id)||0;
      if(n||id===saved)el.add(new Option(label+' · '+qty(n),id));
    }
    el.value=saved;
    if(el.selectedIndex<0)el.selectedIndex=0;
  }
  function priorOnly(){
    if(report!==primary||range.active||range.error||!report.review?.comparable)return [];
    return report.review.departed.map(row=>({...row,status:'departed',departed:true,hits:[],values:[],
      last:'',notes:[],issues:[reviewReason(report,{...row,departed:true})]}));
  }
  function changes(){
    const host=$('screenChanges'),audit=primary?.review;
    host.hidden=!fresh||!audit||report!==primary||!!primary.pendingCaps;
    if(host.hidden){host.textContent='';return}
    const day=esc(audit.priorDay||'上一交易日');
    const header=report.preliminary?'初选变化':'名单变化';
    const note=audit.comparable?'对比 '+day+' 正式名单':audit.reason==='strategy'?
      '策略已变更，暂不跨版本比较':'暂无可比数据 · '+day+' 缺少同策略正式记录';
    host.innerHTML='<div><strong>'+header+'</strong><small>'+note+'</small></div>'+
      [...reviewGroups].map(([key,label])=>{
        const enabled=key==='pass'||audit.comparable;
        const n=groupStats.counts.get(key)||0;
        const title=key==='exit'?'上期入选，本期未入选、转入待核查或已离池':
          key==='upgraded'?'本期双强，上期未入选或仅单强':label;
        return '<button data-change="'+key+'" title="'+title+'" aria-pressed="'+(group===key)+'"'+
          (enabled?'':' disabled')+'>'+label+'<b>'+(enabled?qty(n):'—')+'</b></button>';
      }).join('');
  }
  const pendingGroup=id=>report.pendingCaps&&(report.meta.capUniverse||id!=='review'&&id!=='all');
  function refreshGroups(){
    const branches=Object.keys(report.meta.branches);
    const paired=branches.includes('MRGC')&&branches.includes('SXHCG');
    const count=id=>groupStats.counts.get(id)||0;
    const sets=[['pass','全部入选',count('pass')],
      ...branches.map(k=>['path:'+k,pathName(k),count('path:'+k),
        paired&&pathNames.has(k)?(onlySingle.checked?'仅单强，已排除双强股':'包含双强股'):'']),
      ...(paired?[['both','双强股',count('both'),'同时满足强势股和趋势股条件']]:[]),
      ...(different.size?[['difference','入选差异',count('difference'),'主策略与对照模式入选名单的差集']]:[]),
      ['review','待核查',count('review')],['all','股票池',rangedRows.length]];
    if(!sets.some(a=>a[0]===group)&&!(report===primary&&report.review?.comparable&&reviewGroups.has(group)))group='pass';
    scope=sets.find(([id])=>id===group)?.[1]||reviewGroups.get(group);
    changes();
    screenOnlySingle.parentElement.hidden=!paired;
    $('screenGroupButtons').innerHTML=sets.map(([k,title,n,tip])=>'<button data-group="'+esc(k)+'"'+
      (tip?' title="'+esc(tip)+'"':'')+' aria-pressed="'+
      (k===group)+'">'+esc(title)+' <b>'+(pendingGroup(k)?'—':qty(n))+'</b></button>').join('');
  }
  // Apply market cap after the full-market ranks and signals are published.
  // Keep the list used by chart navigation in the same range as the dialog.
  function updateUniverse(){
    groupStats=null;
    const source=report?.rows||[];
    missingCaps=[];
    rangedRows=range.error?[]:!range.active?source:source.filter(r=>{
      const value=amount(r);
      if(value==null)missingCaps.push(r);
      return view.inCapRange(value,range);
    });
    // Local comparisons must not replace the primary list or its chart badges.
    const mainRows=report===primary?rangedRows:primary.rows.filter(r=>!range.active||
      (!range.error&&amount(r)!=null&&view.inCapRange(amount(r),range)));
    const passed=fresh?mainRows.filter(r=>r.status==='pass')
      .sort((a,b)=>b.rps120-a.rps120):[];
    for(const button of $('pickGroups').children){
      const key=button.dataset.group;
      screenLists.set(key,new Set(passed.filter(r=>matches(r,key)).map(r=>'s:'+r.symbol)));
    }
    if(tab==='screen')drawList();
  }
  function changeRange(save=true){
    endScreenSequence();
    range=view.capRange(capMin.value,capMax.value);
    capMin.setAttribute('aria-invalid',String(range.invalidMin));
    capMax.setAttribute('aria-invalid',String(range.invalidMax));
    capClear.disabled=!capMin.value&&!capMax.value;
    $('screenCap').dataset.active=String(range.active);
    $('screenCapNote').textContent=range.error;
    $('screenCapNote').hidden=!range.error;
    if(save&&!range.error)put('screenCapRange',[view.capInYi(range.min),view.capInYi(range.max)]);
    updateUniverse();
    if(dialog.open){current='';filterList()}
  }
  function restoreRange(){
    const saved=get('screenCapRange',null);
    const valid=Array.isArray(saved)&&saved.length===2&&saved.every(v=>typeof v==='string'&&v.length<=24)
      &&!view.capRange(...saved).error;
    [capMin.value,capMax.value]=valid?saved:['',''];
    changeRange(false);
  }
  capMin.oninput=capMax.oninput=()=>changeRange();
  capClear.onclick=()=>{
    capMin.value=capMax.value='';
    changeRange();
    capMin.focus();
  };
  dialog.addEventListener('close',()=>{if(range.error)restoreRange()});
  window.addEventListener('profile-cap',restoreRange);
  restoreRange();
  function filterList(reset=true){
    if(reset)endScreenSequence();
    if(!report)return;
    if(!groupStats)groupStats=summarizeGroups();
    if(groupStats.active!==group){
      refreshGroups();
      refreshReasons();
      groupStats.active=group;
    }
    const pattern=reasons.find(r=>r[0]===$('screenReason').value)?.[2];
    const term=normal($('screenFind').value.trim());
    const include=r=>{
      if(!matches(r,group))return false;
      if(pattern&&!hasReason(r,pattern))return false;
      if(!term)return true;
      const t=chartItem(r);
      return normal(r.symbol).includes(term)||t?.en.includes(term)||t?.labels.some(x=>x.includes(term));
    };
    rows=(group==='exit'?rangedRows.concat(groupStats.departed):rangedRows).filter(include).sort(cmp);
    missingCount=missingCaps.filter(include).length;
    if(reset)page=0;
    else if(screenSequence?.ids.includes(selected)||tab==='screen'&&current===selected.slice(2)){
      const at=rows.findIndex(row=>'s:'+row.symbol===selected);
      if(at>=0){page=Math.floor(at/pageSize);current=rows[at].symbol}
    }
    page=Math.max(0,Math.min(page,Math.ceil(rows.length/pageSize)-1));
    drawPage();
  }
  function drawPage(){
    const part=rows.slice(page*pageSize,(page+1)*pageSize);
    const candidates=report===primary&&fresh&&group!=='all'&&group!=='review'?
      rows.filter(r=>r.status==='pass').map(r=>'s:'+r.symbol):[];
    $('screenReview').hidden=!candidates.length;
    if(candidates.length){
      $('screenReview').textContent=reviewUI.text(candidates);
      $('screenReview').onclick=()=>{
        const id=reviewUI.nextUnread(candidates);
        const chosen=rows.find(r=>'s:'+r.symbol===id);
        if(fresh&&chosen)openChart(chosen);
      };
    }
    $('screenCols').innerHTML=columns.map(([field,title])=>'<th scope="col" aria-sort="'+
       (field!==key?'none':order===1?'ascending':'descending')+'"><button data-sort="'+field+'">'+title+
       (field===key?(order<0?' ↓':' ↑'):'')+'</button></th>').join('');
    $('screenList').innerHTML=part.map(r=>{
      const t=chartItem(r), code=esc(r.symbol), cap=amount(r);
      const hits=pathLabels(r).map(x=>routeTag(x)).join('')||
        '<span class="condition '+r.status+'">'+names[r.status]+'</span>';
      const note=report===primary?reviewNote(report,r):'';
      const seen=report===primary&&r.status==='pass'&&reviewUI.viewed('s:'+r.symbol);
      return '<tr data-symbol="'+code+'" title="'+esc(note)+'"><td><button class="screenTicker" aria-label="查看 '+code+' 的选股依据">'+
        screenMark(t,r,cap)+'<strong>'+
        code+'</strong>'+(seen?'<span class="seenPick" title="已复盘">✓</span>':'')+'<small>'+esc(t?.short||t?.name||'')+'</small></button></td>'+
        '<td title="'+esc(barHint(r))+'">'+price(dayClose(r))+'</td>'+
        '<td title="'+esc(capTip(cap))+'">'+capText(cap)+'</td>'+
        [50,120,250].map(n=>'<td class="'+(r['rps'+n]>=95?'leading':'')+'">'+num(r['rps'+n])+'</td>').join('')+
        '<td>'+hits+'</td></tr>';
    }).join('');
    $('screenScroll').scrollTop=0;
    const pages=Math.ceil(rows.length/pageSize);
    $('screenEmpty').hidden=!!rows.length;
    $('screenEmpty').textContent=range.error?'请调整市值范围':pendingGroup(group)?
      '等待当日市值核验，核验后自动更新股票池和排名。':range.active&&missingCaps.length===report.rows.length&&report.rows.length?
      '暂无可核实的当日市值，清空范围可查看股票':'没有找到相符的股票';
    $('screenCount').textContent=pendingGroup(group)?capsWaiting:
      '共 '+qty(rows.length)+' 只'+(missingCount?' · 缺市值 '+qty(missingCount)+' 只':'');
    $('screenCount').title=missingCount?'缺少当日可核实市值的股票已排除，清空范围可查看':'';
    $('screenPage').textContent=(pages?page+1:0)+' / '+pages;
    $('screenPrev').disabled=page===0;
    $('screenNext').disabled=page+1>=pages;
    $('screenSave').disabled=!rows.length||!fresh;
    const reason=reasons.find(([id])=>id===$('screenReason').value)?.[1];
    const single=group.startsWith('path:')&&pathNames.has(group.slice(5))&&onlySingle.checked;
    const summary=[scope,single&&'仅单强',reason,range.active&&'已筛选市值',qty(rows.length)+' 只'].filter(Boolean).join(' · ');
    const searching=!!$('screenFind').value.trim();
    const scopeNote=$('screenScope');
    if(scopeNote){
      scopeNote.hidden=!searching;
      scopeNote.textContent=searching?'搜索与导出范围 · '+summary+(pages>1?' · 含所有分页':''):'';
    }
    $('screenSave').title='导出 CSV · '+summary+(searching?' · 仅匹配结果':'')+(pages>1?' · 含所有分页':'');
    $('screenSave').setAttribute('aria-label',$('screenSave').title);
    const active=part.find(r=>r.symbol===current)||part[0];
    display(active);
    if(dialog.open&&active)revealChoice();
  }
  function ruleValue(r,i,rule){
    const v=r.values[i];
    if(v==null)return '—';
    if(report.meta.percent.includes(rule.name))return pct(100*v);
    if(!rule.name||((v===1||v===0)&&/[=<>]|\b(AND|OR|EVERY)\b/i.test(rule.expr)))return badge(v);
    return v.toLocaleString('en-US',{maximumFractionDigits:5});
  }
  function display(row){
    const host=$('screenDetail');
    host.scrollTop=0;
    if(!row){host.replaceChildren();return}
    current=row.symbol;
    document.querySelectorAll('#screenList tr').forEach(e=>{
      const chosen=e.dataset.symbol===current;
      e.classList.toggle('on',chosen);
      e.querySelector('button').setAttribute('aria-current',String(chosen));
    });
    const meta=report.meta,t=chartItem(row),bar=dayBar(row),hint=barHint(row);
    if(row.departed){
      host.innerHTML='<div class="detailHeading"><b>'+esc(row.symbol)+'</b></div>'+
        '<div class="reviewNote">'+esc(reviewReason(report,row))+'</div>';
      return;
    }
    const note=report===primary?reviewNote(report,row):'';
    const cap=amount(row);
    const metric=(label,v,title='')=>'<div title="'+esc(title)+'"><small>'+label+'</small><strong>'+v+'</strong></div>';
    const summary=Object.entries(meta.branches).map(([k,children])=>{
      return '<section class="pathGroup"><div class="pathHeader"><b>'+esc(pathName(k))+'</b>'+badge(val(row,k))+'</div>'+
        children.map(name=>{
          const rule=meta.rules[dictionary.get(name)];
          return '<div class="pathLine"><span class="signalDot '+dot(val(row,name))+'"></span><div><b>'+
            esc(name)+'</b> '+esc(rule.label||rule.expr)+'</div><span class="sr">'+
            (val(row,name)===1?'通过':val(row,name)===0?'未通过':'缺数')+'</span></div>';
        }).join('')+'</section>';
    }).join('');
    const gate=meta.minMarketCap?'<section class="pathGroup"><div class="pathHeader"><b>'+(meta.capUniverse?'入池条件':'入选条件')+' · '+
      (meta.capUniverse?poolRule(meta):capRule(meta))+'</b>'+badge(cap==null?null:Number(cap>=meta.minMarketCap))+'</div></section>':'';
    const ruleList=meta.rules.map((r,i)=>'<div class="rawRule"><div><b>'+esc(pathName(r.name)||'技术公式输出')+
      '</b><span>'+ruleValue(row,i,r)+'</span></div><code>'+esc(r.expr)+'</code></div>').join('');
    const issues=row.issues.concat(row.notes.map(n=>'历史提示 · '+n));
    const paths=pathLabels(row);
    host.innerHTML='<div class="detailHeading"><div><div class="detailCode">'+
      screenMark(t,row,cap)+'<b>'+esc(current)+'</b>'+
      (t?starButton(t.id):'')+'</div><small>'+esc(t?.short||'')+'</small></div>'+
      '<button id="screenChart"'+(t?'':' disabled')+'>看 K 线 <i>'+icon('candle',15)+'</i></button></div>'+
      '<div class="detailStatus '+row.status+(both(row)?' both':'')+'" data-path="'+reviewPath(row)+'">'+names[row.status]+(paths.length?' · '+paths.map(esc).join(' + '):'')+
      '</div>'+(note?'<p class="reviewNote">'+esc(note)+'</p>':'')+
      '<div class="detailTime">'+row.first+' 至 '+row.last+' · '+qty(row.bars)+' 根'+
        (row.tradedBars!=null&&row.tradedBars!==row.bars?' · '+qty(row.tradedBars)+' 个成交日参与计算':'')+'</div>'+
      (issues.length?'<div class="screenWarnings">'+issues.map(esc).join('<br>')+'</div>':'')+
      reviewGuide(row,meta)+
      '<div class="screenMetrics">'+metric('收盘价',price(dayClose(row)),hint)+metric('成交量',volume(bar?.volume),hint)+
        metric('市值 · 亿美元',capText(cap),capTip(cap))+'</div>'+
      ((report===primary&&reviewScores(report,row))||'<div class="screenMetrics">'+metric('RPS 50',num(row.rps50))+
        metric('RPS 120',num(row.rps120))+metric('RPS 250',num(row.rps250))+'</div>')+
      '<div class="signalLegend"><span class="yes">● 通过</span><span class="no">● 未过</span><span class="na">● 缺数</span></div>'+
      gate+summary+'<details class="ruleDetails"><summary>公式逐项值 · '+meta.rules.length+' 项</summary>'+ruleList+'</details>';
    $('screenChart').onclick=()=>openChart(row);
    const star=host.querySelector('[data-pin]');
    if(star)star.onclick=e=>{
      e.stopPropagation();addOrRemove(t.id);
      star.classList.toggle('favorite',watch.includes(t.id));
      star.title=watch.includes(t.id)?'移出自选':'加入自选';
      star.setAttribute('aria-label',star.title);
    };
  }
  function openChart(row){
      const t=chartItem(row);
      if(!fresh||!t||!rows.includes(row))return;
      dialog.close();
      endScreenSequence();
      if(fresh&&report.version===catalogVersion){
        if(row.status==='pass'&&report===primary){
          tab='screen';editing=false;sortBy='';
          pickGroup=screenLists.get(group)?.has(t.id)?group:'pass';
        }
        const label=$('screenGroups').querySelector('[aria-pressed=true]')?.firstChild.textContent.trim()||reviewGroups.get(group);
        screenSequence={label:(report===primary?'选股':'对照')+' · '+(label||'结果'),primary:report===primary,
          ids:rows.map(chartItem).filter(Boolean).map(item=>item.id)};
      }
      prepareReviewChart();
      select(t.id,true,false,true);
      reviewUI.setOpen(report===primary&&(row.status==='pass'||group==='exit'));
  }

  function revealChoice(focus=false){
    const row=$('screenList').querySelector('tr.on');
    if(!row)return;
    row.scrollIntoView({block:'nearest',inline:'nearest'});
    if(focus)row.querySelector('button').focus({preventScroll:true});
  }
  // Arrow keys traverse the full filtered sort. Inputs retain their native
  // editing behavior, including IME selection and the market-cap bounds.
  dialog.addEventListener('keydown',e=>{
    if(e.defaultPrevented||e.isComposing||e.keyCode===229||e.shiftKey||e.altKey||e.ctrlKey||e.metaKey)return;
    if(!rows.length||e.target.matches('select,input:not(#screenFind)'))return;
    const finder=e.target===$('screenFind');
    if(e.key==='Enter'&&(finder||e.target.closest('.screenTicker'))){
      e.preventDefault();if(!e.repeat)$('screenChart')?.click();return;
    }
    if(!['ArrowDown','ArrowUp'].includes(e.key))return;
    if(e.target.closest('#screenDetail')||e.target.closest('#screenStatus')||e.target.closest('#screenGaps'))return;
    e.preventDefault();
    const pos=rows.findIndex(r=>r.symbol===current);
    const target=Math.max(0,Math.min(rows.length-1,pos+(e.key==='ArrowDown'?1:-1)));
    const next=Math.floor(target/pageSize);
    if(next!==page){
      current=rows[target].symbol;page=next;drawPage();
    }else display(rows[target]);
    revealChoice(!finder);
  });

  function render(){
    if(!report)return;
    dictionary=new Map(report.meta.rules.map((r,i)=>[r.name,i]));
    $('screenSub').textContent=report.meta.title+'  /  '+report.day+' 美东 · 前复权'+
      (typeof view.capBasis!=='function'&&capSource()==='Tencent'?' · 旧版组件无法核对腾讯市值，已隐藏金额，请确认修改已保存后刷新网页':'')+
      (report.meta.excludeUSDepositary?' · 选股与排名排除 ADS/ADR':'')+
      (report.meta.minMarketCap?(report.meta.capUniverse?' · 股票池 · '+poolRule(report.meta):' · 入选须满足'+capRule(report.meta)):'')+
      (report===primary?(report.preliminary?' · 初选':report.step?' · 正式名单':''):' · 仅对照，不归档')+
      (report.meta.strategyId?' · '+modeText(report.meta.drawdownMode)+' '+report.meta.strategyId.slice(0,8):'');
    $('screenInfo').textContent=report.pendingCaps&&report.meta.capUniverse?'等待当日市值核验，暂不计算股票池与 RPS':
      '有成交 '+qty(report.covered)+' / '+qty(report.total)+
      (report.meta.capUniverse?'　池内 ':'　')+'RPS 样本 50 日 '+qty(report.samples[50])+' · 120 日 '+qty(report.samples[120])+' · 250 日 '+qty(report.samples[250])+
      '　公司行动截至 '+report.eventsThrough+
      (report.meta.completeWindows?'　严格窗口 · 观测不足转待核查':'')+
      (report.comparison&&!report.pendingCaps?'　主策略 '+qty(primary.counts.pass||0)+' 只 · 对照 '+qty(report.comparison.counts.pass||0)+' 只':'')+
      (report.preliminary?'　初选不写入历史排名':report.history?'　归档股票池 '+(report.history.membershipVerified?'已核验':'待核验')+
        (report.history.pendingListings?.length?' · '+qty(report.history.pendingListings.length)+' 只暂无首根日线':''):'')+
      (report.history?'　此前股票池快照 '+qty(report.history.priorDays)+
        (report.history.possiblePrior!=null?' / '+qty(report.history.possiblePrior):'')+' 日'+
        (report.history.firstPrior?' · 始于 '+report.history.firstPrior:'')+
        (report.history.gapsSinceFirst?' · 建档后缺 '+qty(report.history.gapsSinceFirst)+' 日，最近 '+report.history.lastGap:''):'');
    filterList(false);
  }
  function invalidate(){
    groupStats=null;
    endScreenSequence();fresh=false;screenLists.clear();screenBadges.clear();
    showDailyGaps(null);
    pickNotice='等待最新选股结果';
    reviewUI.setReport(null);
    $('screenChanges').hidden=$('screenReview').hidden=true;
    const scopeNote=$('screenScope');
    if(scopeNote)scopeNote.hidden=true;
    $('screenSave').disabled=true;
    if(tab==='screen')drawList();
  }
  function expire(message){
    invalidate();
    switchReportEmpty();
    notice(message);
  }
  function switchReportEmpty(){
    primary=report=null;rows=[];rangedRows=[];different.clear();priorSymbols.clear();
    compare.hidden=true;
    for(const id of ['screenSub','screenGroupButtons','screenList','screenDetail','screenInfo','screenCount','screenPage']){
      $(id).textContent='';
    }
    $('screenOpen').dataset.preview='false';
    $('screenEmpty').textContent='等待最新行情及选股结果';
    $('screenEmpty').hidden=false;
  }
  function matchesBatch(data,state){
    return data&&data.signature===state.signature&&data.generated===state.generated&&
      data.version===(state.reportVersion??state.version)&&data.day===state.day&&
      (!catalogRevision||data.cloudRevision===catalogRevision);
  }
  async function applyScreen(state,catalogChanged,live,options){
    if(catalogVersion<0||!live())return;
    const seq=++token;
    try{
      if(!state){
        expire('未连上选股服务，请稍后重试。');
        $('screenRun').disabled=false;
        return;
      }
      $('screenRun').disabled=state.running;
      const obsolete=state.stale||state.waiting||state.version!==catalogVersion||
        (state.reportVersion!=null&&state.reportVersion!==catalogVersion)||
        (catalogRevision&&state.cloud?.revision!==catalogRevision);
      const retry=state.retryIn!=null&&!state.running?'约 '+Math.max(1,Math.ceil(state.retryIn/60))+
        (state.error||state.preliminary?' 分钟后重试。':' 分钟后复查有分歧的收盘价量。'):'';
      notice([state.running?state.note:'',state.error||state.notice,state.waiting&&!state.error?'等待 '+state.expectedDay+' 收盘日线。':'',
        !obsolete&&state.preliminary&&!state.running?(state.waitingFor||[]).map(
          s=>s==='等待复权清单终核'?'公司行动清单终核中':s).join(' · ')+'，数据更新后自动重算。':'',
        obsolete&&state.ready?'上次结果已过期，请等待新一轮计算。':'',retry,
        !state.ready&&!state.running&&!state.error?'暂无计算结果，点击「重新选股」开始。':''].filter(Boolean).join('　'));
      const ready=state.ready&&!obsolete&&!state.running&&!state.error;
      const changed=ready&&!matchesBatch(report,state);
      const wasFresh=fresh;
      if(!ready||changed)invalidate();
      if(obsolete)switchReportEmpty();
      if(changed){
        const reply=await load('/api/screen',options);
        if(seq!==token||!live())return;
        if(!matchesBatch(reply,state)){
          notice('行情与选股正在切换，稍后自动核对。');
          return 5000;
        }
        // A missing whole-market batch cannot establish a zero-pick day or
        // exits. An empty capped universe is pending until its batch arrives.
        const pending=reply.preliminary&&reply.meta.minMarketCap>0&&
          reply.waitingFor?.includes(capsWaiting);
        primary=pending?deriveReport(reply,{pendingCaps:true,
          review:reply.review&&{...reply.review,comparable:false}}):reply;
        const prior=primary.history?.priorCloseOnly;
        priorSymbols=new Set(Array.isArray(prior)?prior:[]);
        switchReport(false);
        $('screenOpen').dataset.preview=String(!!report.preliminary);
      }
      // Every poll must enforce identity checks, even when the report is cached.
      fresh=!!(ready&&matchesBatch(report,state)&&report.total===report.rows.length&&
        report.rows.every(r=>{
          const item=sec(r.symbol);
          return item&&item.securityId===r.securityId&&(!identityRevision||!!r.securityId)&&
            (!report.meta.capUniverse||Number.isSafeInteger(r.marketCap)&&r.marketCap>=report.meta.minMarketCap)&&
            !(r.status==='pass'&&item.identityIssue);
        }));
      if(!fresh&&ready){
        invalidate();
        notice('证券身份或行情版本已变化，请重新选股。');
      }
      if(fresh&&(changed||!wasFresh||catalogChanged)){
        pickNotice=primary.pendingCaps?capsWaiting:'';
        showDailyGaps(primary.preliminary?primary.history:null);
        reviewUI.setReport(primary);
        screenBadges.clear();
        for(const row of primary.rows){
          if(row.status!=='pass')continue;
          const path=row.hits.find(k=>pathNames.has(k));
          if(path)screenBadges.set('s:'+row.symbol,routeTag(both(row)?'双强股':pathName(path),true));
        }
        const entry=cache.get(selected);
        if(entry&&(typeof chartPending==='undefined'||chartPending!==selected)&&!isIndex(byId.get(selected))&&chart.item?.id===selected&&
            (entry.ledger?.through||'')<report.eventsThrough){
          entry.ledger=null;
          await select(selected,false,true,false,options);
          if(seq!==token||!live())return;
        }
      }
      if(changed||wasFresh!==fresh||catalogChanged){
        endScreenSequence();
        updateUniverse();
        if(dialog.open)render();
      }
    }catch{
      if(seq!==token||!live())return;
      invalidate();
      $('screenRun').disabled=false;
      notice('未连上选股服务，请稍后重试。');
      return 30000;
    }
  }
  $('screenOpen').onclick=()=>{
    closePopups();showList(false);
    if(tab==='screen'&&!screenSequence&&primary&&fresh&&screenLists.get(pickGroup)?.has(selected)){
      switchReport(false);group=pickGroup;current=selected.slice(2);
      $('screenFind').value='';updateUniverse();
    }
    dialog.showModal();render();revealChoice(true);marketSync.check();
  };
  $('screenRun').onclick=async()=>{
    $('screenRun').disabled=true;
    try{
      const res=await fetch('/api/screen/run',{method:'POST',headers:{'X-Atlas-Request':'update'}});
      if(!res.ok)throw Error();
      marketSync.check({afterWrite:true});
    }catch{$('screenRun').disabled=false;notice('未能发起选股，请稍后重试。')}
  };
  onlySingle.onchange=screenOnlySingle.onchange=e=>{
    endScreenSequence();
    onlySingle.checked=screenOnlySingle.checked=e.target.checked;
    updateUniverse();
    if(tab==='screen')$('instruments').scrollTop=0;
    if(dialog.open)filterList();
  };
  $('screenGroups').onclick=e=>{
    const b=e.target.closest('button');
    if(b){group=b.dataset.group;current='';filterList()}
  };
  $('screenChanges').onclick=e=>{
    const button=e.target.closest('button');
    if(button&&!button.disabled&&fresh&&report===primary){
      group=button.dataset.change;current='';$('screenFind').value='';filterList();
    }
  };
  $('screenCols').onclick=e=>{
    const field=e.target.closest('button')?.dataset.sort;
    if(!field||!report)return;
    endScreenSequence();
    order=field===key?-order:field==='symbol'?1:-1;key=field;
    rows.sort(cmp);page=0;drawPage();
  };
  $('screenReason').onchange=()=>filterList();
  $('screenFind').oninput=()=>{
    if($('screenFind').value&&!range.active&&group!=='both'&&!group.startsWith('path:')&&
       (group==='pass'||!reviewGroups.has(group)))group='all';
    filterList();
  };
  $('screenPrev').onclick=()=>{if(page>0){page--;drawPage()}};
  $('screenNext').onclick=()=>{if((page+1)*pageSize<rows.length){page++;drawPage()}};
  $('screenList').onclick=e=>{
    const tr=e.target.closest('tr');
    if(!tr)return;
    display(rows.find(r=>r.symbol===tr.dataset.symbol));
    if(matchMedia('(max-width:770px)').matches)$('screenDetail').scrollIntoView({block:'start'});
    else tr.querySelector('button').focus({preventScroll:true});
  };
  $('screenSave').onclick=()=>{
    if(!fresh||!rows.length)return;
    const head=['美东日期','代码','证券 ID','公司名','收盘价','市值（亿美元）','市值（美元）','RPS50','RPS120','RPS250','成交量（万股）','状态','路径','待核查',
      '最低市值（美元）',...report.meta.rules.map(r=>pathName(r.name)||'技术公式输出'),'市值日期依据',
      '策略版本','回撤模式','核验状态','生成时间（UTC）','批次'];
    const status=(report===primary?'':'对照 · ')+(report.preliminary?'初选':'终核');
    const field=v=>{
      let s=String(v??'');
      if(typeof v==='string'&&/^[\s]*[=+@\x2d]/.test(s))s="'"+s;
      return '"'+s.replaceAll('"','""')+'"';
    };
    const lines=[head,...rows.map(r=>[report.day,r.symbol,r.securityId,chartItem(r)?.name,dayClose(r),view.capInYi(amount(r)),amount(r),r.rps50,r.rps120,r.rps250,
      volumeInWan(dayBar(r)?.volume),names[r.status],pathLabels(r).join(' + '),r.issues.join(' / '),report.meta.minMarketCap,...(r.departed?report.meta.rules.map(()=>null):r.values),
      amount(r)?capBasis():'',report.meta.strategyId,
      modeText(report.meta.drawdownMode),status,new Date(report.generated*1000).toISOString(),report.signature])];
    const url=URL.createObjectURL(new Blob(['\ufeff',lines.map(line=>line.map(field).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
    const a=document.createElement('a');
    a.href=url;a.download=['美国梦选股',report.day,status,report.meta.strategyId?.slice(0,8),report.generated].filter(Boolean).join('-')+'.csv';
    a.click();setTimeout(()=>URL.revokeObjectURL(url),3000);
  };
  function renderActions(){
    const ledger=cache.get(selected)?.ledger;
    const t=byId.get(selected);
    const issue=t?.securityId?'<p>证券 ID '+esc(t.securityId)+
      (t.issuerCik?' · SEC CIK '+esc(t.issuerCik):'')+'<br>首条日线 '+esc(t.first)+
      (t.issueStart&&t.issueStart!=='0001-01-01'?' · 证券起始界限 '+esc(t.issueStart):'')+'</p>':'';
    const pair=t?.pair;
    const prior=pair?.[0]&&t.securityId&&typeof chart!=='undefined'&&
      chart.item?.id===selected&&chart.item.securityId===t.securityId&&chart.hasPriorCloseOnly?.(pair[0]);
    const later=t&&(window.quoteView?.laterGap??window.quoteView?.laterPrior)?.(t,window.asof);
    const p=t&&typeof isolatedClose==='function'&&isolatedClose(t);
    const session=t&&(typeof dailySession==='function'?dailySession(t):
      typeof previewSession==='function'&&previewSession(t));
    const detail=p&&typeof isolatedNote==='function'&&isolatedNote(p);
    const single=p?'<p>'+esc(p.day)+(p.move?' · 独立收盘 ':' · 仅收盘 ')+price(p.close)+
      (p.move?'<br>'+esc(p.move.note):' · 暂不比较涨跌')+
      (detail?'<br>'+esc(detail):'')+'</p>':session?'<p>'+esc(session.title)+'</p>':'';
    const label=later&&window.quoteView?.missingDay?.(t,later)?'末次日线 ':p||session?'末次成交 ':'最近成交 ';
    // The preview has its own comparison evidence. Its official pair fields stay empty.
    const directory=window.quoteView?.directoryStatus?.(t);
    const comparison=directory?'<p>'+esc(t.identityIssue)+
      (prior?'<br>'+esc(pair[0])+' CTA 仅有前收，不能当作当日成交价':
        t.quoteDay&&t.close>0?'<br>历史收盘 '+esc(t.quoteDay)+' · '+price(t.close):'<br>'+esc(t.quoteGap||'暂无有效成交记录'))+'</p>':
      t?.officialMove&&!prior&&!later&&!session&&!p&&t.officialMove.day===window.asof?
      '<p>独立前收 · '+esc(t.officialMove.note)+'</p>':
      t?.previewRow&&pair?.[0]&&!prior?
      '<p>收盘预览 '+esc(pair[0])+' · 源行情收盘 '+price(pair[1])+'<br>'+esc(t.previewMove?.note||'暂不比较涨跌')+'</p>':
      pair&&pair[0]?'<p>'+(p||session?(prior?'历史':'正式行情'):'')+(prior?
      '源行情记录 '+esc(pair[0])+'<br>CTA 仅有前收，不能当作当日成交价':
      label+esc(pair[0])+' · 收盘 '+price(pair[1])+
      (p||session?'':'<br>源行情前收 '+price(pair[2])+' · 复权比较基准 '+price(pair[3],4)))+
      (t.quoteNote&&(!prior||t.identityIssue)?'<br>'+esc(t.quoteNote):'')+'</p>':'';
    const missing=later?'<p>'+esc(window.quoteView?.gapText?.(t,later)??later+' CTA 仅有前收，缺少该日 K 线')+'</p>':'';
    $('actionTitle').textContent=selected.slice(2)+' · 除权与核验';
    const issues=window.quoteView?.actionNotes?.(t,ledger)??ledger?.issues??[],blocked=ledger?.blocked??issues;
    const notes=issues.filter(([day,text])=>!blocked.some(([d,n])=>d===day&&n===text));
    const records=rows=>rows.map(([d,n])=>esc(d+' · '+n)).join('<br>');
    const steps=[...(ledger?.events||[])].reverse();
    const lines=steps.map(([,p,,kind,d,amount])=>{
      const desc=kind==='cash'?'每股折合 '+Number(amount.toPrecision(8))+' 美元':
        kind==='segment'?'核验区间修正':(amount>1?'合股 · '+num(amount,3)+' 股合 1 股':'拆股 · 1 股拆 '+num(1/amount,3)+' 股');
      return '<tr><td>'+esc(d)+'</td><td>'+desc+'</td><td>'+(p===1&&kind==='split'?'源价已调整':'× '+Number(p.toPrecision(8)))+'</td></tr>';
    });
    const repaired=t?.repairedZeroDay?'<p>'+esc(t.repairedZeroDay)+
      ' · 原行情报零成交量，已用同日未复权日线订正。收盘价与 Nasdaq 在允许精度内一致，成交股数相同。开盘、最高和最低价来自日线源。部分成交只计入成交量，未必改变高低价。</p>':'';
    const action=window.quoteView?.adjustmentNote?.(t);
    const pending=action?'<p class="screenWarnings">'+esc(action)+'</p>':'';
    $('actionBody').innerHTML=issue+pending+single+comparison+missing+repaired+'<p>公司行动截至 '+esc(ledger?.through||'尚未就绪')+
      '。前复权保留最新收盘价，后复权以首根可核实的成交日源价为基准。源行情可能已经调整过拆股。'+
      '股息按当前股数单位折算，现金分红不改成交量。指数不参与复权。</p>'+
      (blocked.length?'<div class="screenWarnings">'+records(blocked)+'</div>':'')+
      (notes.length?'<p>备注 · '+records(notes)+'</p>':'')+
      (lines.length?'<table><thead><tr><th>生效日</th><th>公司行动</th><th>此前价格</th></tr></thead><tbody>'+lines.join('')+
        '</tbody></table>':pending||blocked.length||notes.length?'':'<div class="blank">当前可用区间内没有可展示的记录</div>');
  }
  $('eventsOpen').onclick=()=>{renderActions();actionDialog.showModal()};
  function refreshActions(){
    if(!actionDialog.open)return;
    if($('eventsOpen').disabled||!byId.has(selected))actionDialog.close();
    else renderActions();
  }
  window.addEventListener('cta-prior-close',refreshActions);
  window.addEventListener('daily-receipts',refreshActions);
  window.addEventListener('market-ready',refreshActions);
  for(const el of [dialog,actionDialog]){
    el.querySelector('[data-dismiss]').onclick=()=>el.close();
    el.addEventListener('click',e=>{if(e.target===el)el.close()});
  }
  window.addEventListener('caps-ready',()=>{
    endScreenSequence();updateUniverse();
    if(dialog.open&&report)filterList(false);
  });
  marketSync.connect(applyScreen);
  window.addEventListener('market-changing',()=>{++token;invalidate()});
  window.addEventListener('screen-overdue',e=>{expire(e.detail)});
  if(catalogVersion>=0)marketSync.check({catalog:true});
})();
