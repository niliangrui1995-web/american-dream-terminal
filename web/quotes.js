'use strict';
// A quote always refers to the latest traded session. The price in a list is
// in today's dollars. Forward/backward share the same percentage return.
window.quoteView = (() => {
  const dated=(t,d)=>typeof d==='string'&&d>=(t.issueStart||'')&&/^\d{4}-\d\d-\d\d$/.test(d);
  // The catalog binds sorted dates to the current issue. A date can have no
  // source candle at all. Look up the whole interval without scanning every
  // prior receipt for each painted bar.
  function receiptDay(t,days,from,to=from) {
    if(!t?.securityId||!t.id?.startsWith('s:')||!Array.isArray(days)||!from||!to)return '';
    let lo=0,hi=days.length;
    while(lo<hi){
      const mid=(lo+hi)>>>1;
      if(days[mid]<=to)lo=mid+1;else hi=mid;
    }
    const d=days[lo-1];
    return d>=from&&dated(t,d)?d:'';
  }
  const priorDay=(t,from,to)=>receiptDay(t,t?.priorCloseDays,from,to);
  const missingDay=(t,from,to)=>receiptDay(t,t?.missingTradeDays,from,to);
  function comparisonDay(t,from,to) {
    const prior=priorDay(t,from,to),missing=missingDay(t,from,to);
    return prior>missing?prior:missing;
  }
  function gapText(t,day) {
    return day+(priorDay(t,day)?' CTA 仅有前收，缺少该日 K 线':' 有成交量，缺少日线');
  }
  function laterGap(t,asof,lookup=comparisonDay) {
    const last=t.pair&&!t.quoteDay?'0001-01-01':t.quoteDay||t.last,day=lookup(t,last,asof);
    return day>last?day:'';
  }
  const laterPrior=(t,asof)=>laterGap(t,asof,priorDay);
  function apply(t, pair, mode) {
    if (!t.id.startsWith('s:') || !pair) return;
    const [day, close, previous, adjusted, warning] = pair;
    if ((day && (day > t.last || day < t.first)) ||
        [close, previous, adjusted].some(x => x != null && (!Number.isFinite(x) || x <= 0))) {
      throw Error('报价基准与目录不符');
    }
    t.pair = pair;
    t.quoteDay = day;
    const held=priorDay(t,day);
    t.close = held?null:close;
    t.quoteNote = t.identityIssue || warning || (held?'CTA 仅有前收':'');
    const prev = mode === 'source' ? previous : adjusted;
    t.pct = !t.identityIssue && t.close && prev ? change(t.close,prev) : null;
  }
  function adjustmentNote(t, day) {
    const events=t?.pendingAdjustments;
    if(!events?.length||t.actionVetoOnly)return '';
    return events.filter(([d])=>!day||day===d)
      .map(([d,kind])=>d+' '+(kind==='split'?'拆合股':'现金分配')+'待复权').join(' · ');
  }
  // These two catalog states restrict new data but do not establish an issuer change.
  // Keep identityIssue intact for every quote, account and trading-session check.
  function directoryStatus(t){
    if(!t?.id?.startsWith('s:'))return '';
    if(t.identityIssue==='当期交易所目录未列出')return '目录未列';
    if(t.identityIssue==='交易所目录未就绪，暂停合并新日线')return '目录未就绪';
    return '';
  }
  function actionNotes(t,ledger){
    const issues=ledger?.issues||[];
    // The server attaches the directory notice to the last bar for transport.
    // That date is not the effective date of a corporate action.
    return directoryStatus(t)?issues.filter(([d,text])=>d!==t.last||text!==t.identityIssue):issues;
  }
  function title(t, mode) {
    if(directoryStatus(t)){
      const day=t.quoteDay;
      const history=day&&priorDay(t,day)?day+' CTA 仅有前收':
        day&&t.close>0?day+' 历史收盘':t.quoteGap||'暂无有效成交记录';
      return [t.identityIssue,history].join(' · ');
    }
    if(t.previewRow)return [t.last,'收盘预览','源行情',t.previewMove?.note||
      (t.pair?'暂不比较涨跌':''),adjustmentNote(t)].filter(Boolean).join(' · ');
    if (!t.pair) return t.last;
    if(!t.quoteDay)return [t.quoteGap||'暂无有效成交记录',t.identityIssue,adjustmentNote(t)].filter(Boolean).join(' · ');
    return [t.quoteDay, t.quoteGap?'':mode === 'source' ? '源行情日涨跌' : '复权日涨跌',
      t.quoteNote, t.quoteDay && t.quoteDay !== t.last ? '已跳过零成交记录' : '',
      adjustmentNote(t),t.securityId ? '证券 ID ' + t.securityId : ''].filter(Boolean).join(' · ');
  }
  // This corroborates one daily move only. Never populate the ledger pair or
  // rescale historical bars with a preview's comparison price.
  const movePrice=new Intl.NumberFormat('en-US',{minimumFractionDigits:2,maximumFractionDigits:6});
  const tencent=source=>source==='tencent'||source==='tencent_close';
  const marketSources=new Set(['tencent','tencent_close','marketparquet','market_history']);
  const stockSources=new Set([...marketSources,'cta_nyse']);
  function exactOrRounded(exact,raw,source,priceOnly=false){
    // Check each raw price independently. A legacy cent-rounded packet
    // must also reproduce the Tencent quote at its sub-dollar precision.
    const text=String(exact);
    if(!/^\d+(?:\.\d{1,6})?$/.test(text))return false;
    if(exact===raw)return true;
    if(source!=null&&!tencent(source))return false;
    const [whole,part='']=text.split('.'),digits=part.padEnd(4,'0');
    const matches=places=>{
      const units=Number(whole+digits.slice(0,places))+Number(digits[places]>='5');
      return Number.isSafeInteger(units)&&units/10**places===raw;
    };
    const finer=exact<1||/^\d+\.\d{3}$/.test(String(raw));
    return finer?matches(3)&&(priceOnly||matches(2)):matches(2);
  }
  function checkedMove(t,packet,c,source){
    const precise=!Object.hasOwn(packet.moves??{},t.id);
    const priceOnly=Object.hasOwn(packet.priceMoves??{},t.id);
    if(priceOnly&&(!precise||[packet.preciseMoves,packet.sourceMoves,packet.isolatedCloses]
       .some(set=>Object.hasOwn(set??{},t.id))))return null;
    const record=(priceOnly?packet.priceMoves:precise?packet.preciseMoves:packet.moves)?.[t.id];
    if(!Array.isArray(record)||record.length!==(priceOnly?9:7))return null;
    const [sid,base,reference,close,amount,pct,factor,anchor,priorSource]=record;
    if(sid!==t.securityId||base!==t.close||![base,reference,close,amount,pct,factor].every(Number.isFinite)||
       base<=0||reference<=0||close<=0)return null;
    const split=t.id==='s:SLBT'&&packet.day==='2026-12-30';
    if(precise){
      if(priceOnly&&(anchor!==packet.baseDay||!marketSources.has(priorSource)||!marketSources.has(source)||
         t.previewRow&&t.previewRow[6]!==priorSource))return null;
      if(split||factor!==1||(reference===base&&close===c)||
         !exactOrRounded(reference,base,priceOnly?priorSource:t.previewRow?.[6],priceOnly)||
         !exactOrRounded(close,c,source,priceOnly))return null;
    }else if(close!==c)return null;
    else if(split){
      if(packet.baseDay!=='2026-12-29'||factor!==20||![.16,.1599].includes(base)||
         reference!==3.198||close!==3.36)return null;
    }else if(factor!==1||reference!==base)return null;
    const delta=close-reference;
    if(Math.abs(delta-amount)>1e-8||Math.sign(amount)!==Math.sign(delta)||
       (pct!==0&&Math.sign(pct)!==Math.sign(delta))||
       Math.abs(delta/reference*100-pct)>.0005+1e-9)return null;
    const label=(precise?'Nasdaq 精确涨跌':'Nasdaq 涨跌')+(factor===1?'':' · 20 股合 1 股')+(priceOnly?' · 源量':'');
    const value=movePrice.format(reference),net=(amount>0?'+':'')+movePrice.format(amount);
    const preciseClose=precise?movePrice.format(close):'';
    const prices=precise?'与源日线展示精度不同 · 上日精确比较价 '+value+' 美元 · 当日精确收盘 '+preciseClose:'上日比较价 '+value;
    const note=label+' · '+prices+' 美元 · '+net+' 美元（'+(pct>0?'+':'')+pct+'%）'+
      (priceOnly?' · 涨跌按两日市场原价核对，成交量沿用源日线':'');
    return {reference,amount,pct,factor,label,value,net,note,preciseClose,priceOnly,priorSource,
      exactClose:precise?close:null,feed:'Nasdaq'};
  }
  function sourceMove(t, packet, anchor) {
    // Never replace a rejected provider record by silently changing the basis.
    const pair=packet.sourceMoves?.[t.id];
    if(!Array.isArray(pair)||pair.length!==5||Object.hasOwn(packet.moves??{},t.id)||
       Object.hasOwn(packet.preciseMoves??{},t.id)||Object.hasOwn(packet.priceMoves??{},t.id)||!stockSources.has(t.previewRow[6])||
       (t.id==='s:SLBT'&&packet.day==='2026-12-30'))return null;
    const [sid,base,prior,day,close]=pair;
    if(!sid||sid!==t.securityId||base!==anchor||day!==packet.day||day!==t.last||
       prior!==t.prev||close!==t.close||![prior,close].every(p=>Number.isFinite(p)&&p>0))return null;
    return sourceComparison(base,prior,day,close);
  }
  function sourceComparison(base,prior,day,close,decimalPair=false){
    const amount=priceDelta(close,prior,decimalPair),pct=change(close,prior,decimalPair);
    if(!Number.isFinite(pct))return null;
    const value=movePrice.format(prior),net=(amount>0?'+':'')+movePrice.format(amount);
    const label='源价涨跌',note=label+' · 相邻两日未复权收盘价 · '+base+' 收盘 '+value+
      ' 美元 · '+day+' 收盘 '+movePrice.format(close)+' 美元 · '+net+' 美元（'+percent(pct)+'）';
    return {reference:prior,amount,pct,factor:1,label,value,net,note,feed:'源价'};
  }
  // A missing prior candle leaves the normal pair empty. Check the
  // independently corroborated sale only for this stock and session.
  function officialMove(t,basis,catalog){
    const pair=basis?.officialMoves?.[t.id];
    if(!Array.isArray(pair)||pair.length!==7||!t.id.startsWith('s:')||t.identityIssue||t.quoteGap||
       t.previewRow||t.isolatedClose||t.pendingAdjustments?.length||catalog.previewDay||
       !t.securityId||!catalog.identityRevision||!basis.revision||!catalog.priorRevision||
       catalog.priorRevision!==basis.priorRevision||catalog.identityRevision!==basis.identityRevision||
       catalog.version!==basis.version||!Array.isArray(t.pair)||t.pair[2]!==null||t.pair[3]!==null||
       t.pair[4]!=='比较区间含缺失日线，涨跌待核')return null;
    const [sid,base,prior,kind,day,close,source]=pair;
    if(sid!==t.securityId||kind!=='paired_close'||!marketSources.has(source)||
       !dated(t,day)||day!==catalog.asof||day!==t.last||day!==t.quoteDay||day!==t.pair[0]||
       !dated(t,basis.through)||basis.through<day||!dated(t,base)||base>=day||base<t.first||
       missingDay(t,base,day)!==base||priorDay(t,base,day)||close!==t.close||t.pair[1]!==close||
       ![prior,close].every(p=>Number.isFinite(p)&&p>0&&p<=Number.MAX_SAFE_INTEGER))return null;
    try{
      if(window.marketSessions.calendar(catalog.marketHours).find(s=>s.day===day)?.previous!==base)return null;
    }catch{return null}
    const move=sourceComparison(base,prior,day,close,tencent(source)||source==='market_history');
    if(!move)return null;
    const evidence='前收由腾讯和 Nasdaq 分别核实，'+base+' 缺少日线';
    return {...move,official:true,base,day,close,source,securityId:sid,evidence,note:move.note+' · '+evidence};
  }
  function matchesOfficial(t,rows,ledger){
    const m=t.officialMove,last=rows.at(-1);
    return !!m&&m.securityId===t.securityId&&m.day===last?.[0]&&m.close===last[4]&&last[5]>0&&
      last[6]===m.source&&m.day===t.quoteDay&&m.close===t.close&&!t.identityIssue&&!t.quoteGap&&
      ledger?.through>=m.day&&ledger.securityId===m.securityId&&
      ledger.pair?.length===5&&t.pair.every((value,i)=>ledger.pair[i]===value)&&
      !(ledger.blocked??ledger.issues??[]).some(([day])=>day>=m.base&&day<=m.day)&&
      !(ledger.events??[]).some(e=>e[4]>=m.base&&e[4]<=m.day);
  }
  function pendingFor(t,packet,sessions) {
    const entry=packet.pendingAdjustments?.[t.id];
    if(!Array.isArray(entry)||entry.length!==2||entry[0]!==t.securityId||
       !Array.isArray(entry[1])||entry[1].length>2*sessions.length)return [];
    const events=[];
    let previous='';
    for(const event of entry[1]){
      if(!Array.isArray(event)||event.length!==2)return [];
      const [day,kind]=event;
      if(!dated(t,day)||day<=packet.baseDay||day>packet.day||!sessions.includes(day)||
         (kind!=='cash'&&kind!=='split')||day+kind<=previous)return [];
      previous=day+kind;
      events.push([day,kind]);
    }
    return events;
  }
  // A venue transfer or name change can take effect while the main catalog
  // is frozen. Never use this display annotation to bind a price or a filing.
  const venues=new Set(['Nasdaq','NYSE','NYSE American','NYSE Arca','Cboe BZX','TXSE']);
  const listingName=s=>typeof s==='string'&&s.length>0&&s.length<=512&&s===s.trim()&&
    !/[<>\p{Cc}\p{Cf}\u2028\u2029]/u.test(s);
  function listingFor(t,packet,sessions){
    const changes=packet.listingChanges;
    if(!changes||typeof changes!=='object'||Array.isArray(changes)||!Object.hasOwn(changes,t.id))return null;
    const entry=changes[t.id];
    if(!Array.isArray(entry)||entry.length!==6||t.category!=='equity_candidate')return null;
    const [sid,day,oldName,oldExchange,name,exchange]=entry;
    if(typeof sid!=='string'||sid!==t.securityId||sid.trim()!==sid||oldName!==t.name||oldExchange!==t.exchange||
       !listingName(name)||!listingName(oldName)||!venues.has(exchange)||!venues.has(oldExchange)||
       name===oldName&&exchange===oldExchange||t.first>packet.baseDay||
       ![packet.baseDay,day,packet.day].every(d=>dated(t,d)&&new Date(d).toJSON()?.slice(0,10)===d)||
       day<=packet.baseDay||day>packet.day||!sessions.includes(day))return null;
    const c=packet.coverage;
    if(!consistentIdentity(t.id,c,packet.day))return null;
    for(const group of [packet.rows,packet.isolatedCloses,packet.sessionNotes,packet.pendingAdjustments,
        packet.moves,packet.preciseMoves,packet.priceMoves,packet.sourceMoves,...(packet.trail??[]).map(p=>p.rows)]){
      if(Object.hasOwn(group??{},t.id)&&(!Array.isArray(group[t.id])||group[t.id][0]!==sid))return null;
    }
    return {day,name,exchange};
  }
  function consistentIdentity(id,c,day){
    return [c?.day,c?.review?.day].every(d=>d===undefined||d===day)&&
      (c?.gapReasons===undefined||c.gapReasons&&typeof c.gapReasons==='object'&&!Array.isArray(c.gapReasons))&&
      [c?.identityHolds,c?.gapReasons?.identity].every(ids=>ids===undefined||Array.isArray(ids)&&!ids.includes(id));
  }
  // This price has no continuous path back to the frozen chart. Keep its
  // identity and date separate from the historical pair and daily candles.
  function isolatedFor(t,packet) {
    const entry=packet.isolatedCloses?.[t.id];
    if(!Array.isArray(entry)||entry.length!==4)return null;
    const [securityId,day,close,source]=entry,paired=source==='paired_close';
    if(typeof securityId!=='string'||securityId!==t.securityId||!dated(t,day)||day!==packet.day||
       day<=packet.baseDay||t.first>packet.baseDay||!Number.isFinite(close)||close<=0||
       close>Number.MAX_SAFE_INTEGER||(!paired&&!stockSources.has(source))||comparisonDay(t,day)||
       [packet.moves,packet.preciseMoves,packet.priceMoves,packet.sourceMoves].some(set=>Object.hasOwn(set??{},t.id)))return null;
    // A conflict can concern volume or the range alone. Veto only evidence
    // contradicting a current trade, its identity or its closing price.
    const c=packet.coverage,r=c?.review,g=c?.gapReasons;
    if([paired?r?.conflicts:c?.missingSymbols,c?.emptySymbols,c?.haltedSymbols,r?.priorCloseOnly,r?.zeroPending,
        g?.zero,g?.prior,g?.identity].some(keys=>keys!=null&&(!Array.isArray(keys)||keys.includes(t.id))))return null;
    if(paired){
      // This source requires two agreeing closes AND an explicitly missing
      // candle. Keep its original gap classification and volume warning.
      if(!Array.isArray(c?.missingSymbols)||!c.missingSymbols.includes(t.id)||!g||
         ![c.emptySymbols,c.haltedSymbols,r?.priorCloseOnly,r?.conflicts].every(Array.isArray))return null;
      const groups=Object.keys(g).filter(k=>!Array.isArray(g[k])||g[k].includes(t.id));
      if(groups.length!==1||!['positive','conflict'].includes(groups[0])||!Array.isArray(g[groups[0]]))return null;
      return {day,close,source,securityId,volumeDispute:groups[0]==='conflict'};
    }
    // The close was checked separately. A general bar conflict does not
    // identify which of open, high, low or volume differed.
    if(Array.isArray(r?.conflicts)&&r.conflicts.includes(t.id))
      return {day,close,source,securityId,barDispute:true};
    return {day,close,source,securityId};
  }
  // Only the calendar-checked multi-session reader can bind a second
  // independent close. Never attach its pair to a chart or a live feed.
  function isolatedMove(t,p,packet,sessions,events){
    const pair=packet.isolatedMoves?.[t.id];
    if(sessions.length<2||!Array.isArray(pair)||pair.length!==7||!marketSources.has(p.source)||
       !consistentIdentity(t.id,packet.coverage,packet.day)||
       (t.id==='s:SLBT'&&packet.day==='2026-12-30')||
       events.some(([d,k])=>d===packet.day&&k==='split')||
       (Object.hasOwn(packet.pendingAdjustments??{},t.id)&&!events.length)||
       packet.trail.some(part=>Object.hasOwn(part.rows,t.id)))return null;
    const [sid,base,prior,previousSource,day,close,source]=pair;
    const paired=previousSource==='paired_close';
    if(!sid||sid!==t.securityId||base!==sessions.at(-2)||!dated(t,base)||(!paired&&!marketSources.has(previousSource))||
       day!==p.day||close!==p.close||source!==p.source||!Number.isFinite(prior)||prior<=0||
       prior>Number.MAX_SAFE_INTEGER||priorDay(t,base,day)||missingDay(t,paired?day:base,day))return null;
    // A parquet price may itself be a float32; preserve the normal check there.
    const move=sourceComparison(base,prior,day,close,paired&&(tencent(source)||source==='market_history'));
    if(move&&paired)move.note+=' · 上个交易日收盘由腾讯和 Nasdaq 分别核实，缺少日线';
    return move;
  }
  // A preview verdict describes this session only. Never merge it into the
  // frozen issue's price pair, history or action ledger.
  function sessionNoteFor(t,packet){
    const entry=packet.sessionNotes?.[t.id],c=packet.coverage,day=packet.day;
    if(!Array.isArray(entry)||entry.length!==2||typeof entry[0]!=='string'||entry[0]!==t.securityId||
       !dated(t,day)||day<=packet.baseDay||t.first>packet.baseDay||
       new Date(day).toJSON()?.slice(0,10)!==day)return null;
    const rejects=ids=>ids!==undefined&&(!Array.isArray(ids)||ids.includes(t.id));
    if(!consistentIdentity(t.id,c,day))return null;
    const groups=[c?.review?.priorCloseOnly,c?.haltedSymbols,c?.emptySymbols,c?.missingSymbols];
    if(!groups.every(Array.isArray))return null;
    const [prior,halted,empty,missing]=groups.map(ids=>ids.includes(t.id));
    // A carried close can also lack a source candle. All other combinations conflict.
    if(Number(prior||missing)+Number(halted)+Number(empty)!==1)return null;
    if((halted||empty)&&(rejects(c.review.conflicts)||Object.values(c.gapReasons??{}).some(rejects)))return null;
    const kind=prior?'prior':halted?'halted':empty?'empty':'missing';
    return entry[1]===kind?{day,kind,securityId:entry[0]}:null;
  }
  function annotate(t, shown, packet, sessions) {
    if(!t.id.startsWith('s:')||!t.securityId||t.identityIssue||!dated(t,packet.baseDay)||t.last>packet.baseDay)return shown;
    const listingChange=listingFor(t,packet,sessions);
    // A missing price anchor cannot certify an incomplete series. A separately
    // matched listing can still identify the same issue in the watchlist.
    if(t===shown&&Object.hasOwn(packet.rows??{},t.id))return listingChange?{...t,listingChange}:t;
    const events=pendingFor(t,packet,sessions);
    // Old packets have only the individually authenticated 1-for-20 comparison.
    if(packet.pendingAdjustments===undefined&&shown.previewMove?.factor===20)
      events.push([packet.day,'split']);
    if(!consistentIdentity(t.id,packet.coverage,packet.day)){
      // Unresolved identity cannot support a close or an action label.
      // Retain only the split veto used by minute and live comparisons.
      if(events.some(([d,k])=>d===packet.day&&k==='split')){
        if(shown!==t)clearMove(shown);
        return {...shown,pendingAdjustments:[[packet.day,'split']],actionVetoOnly:true};
      }
      if(shown===t)return t;
      events.length=0;
    }
    if(t===shown){
      const isolatedClose=isolatedFor(t,packet);
      const sessionNote=isolatedClose?null:sessionNoteFor(t,packet);
      if(!isolatedClose&&!sessionNote&&!events.length&&!listingChange)return t;
      const item={...t};
      if(isolatedClose){
        const move=isolatedMove(t,isolatedClose,packet,sessions,events);
        if(move)isolatedClose.move=move;
        item.isolatedClose=isolatedClose;
      }
      if(sessionNote)item.sessionNote=sessionNote;
      if(events.length)item.pendingAdjustments=events;
      if(listingChange)item.listingChange=listingChange;
      return item;
    }
    if(listingChange)shown.listingChange=listingChange;
    if(events.length)shown.pendingAdjustments=events;
    if(t.quoteGap||events.some(([d,k])=>d===packet.day&&k==='split')&&shown.previewMove?.factor!==20){
      clearMove(shown);
    }else if(!shown.previewMove){
      const raw=sourceMove(shown,packet,sessions.at(-2)??packet.baseDay);
      if(raw){
        shown.previewMove=raw;
        shown.pct=raw.pct;
        shown.pair[4]=shown.quoteNote=raw.note;
      }
    }
    return shown;
  }
  function appendRow(t, packet) {
    // A page which only knows how to append one candle must not skip a trail.
    if(packet?.trail!==undefined)return t;
    const row=packet?.rows?.[t.id];
    if(!Array.isArray(row)||row.length!==10||t.last!==packet.baseDay||t.identityIssue||
        !/^\d{4}-\d\d-\d\d$/.test(packet.day)||packet.day<=t.last)return t;
    const [sid,first,count,prior,o,h,l,c,v,source]=row,stock=t.id.startsWith('s:');
    if(first!==t.first||count!==t.count||prior!==t.close||!Number.isFinite(prior)||
       ![o,h,l,c].every(Number.isFinite)||Math.min(o,c)<l||Math.max(o,c)>h||
       (l<=0&&!t.id.startsWith('i:COR'))||typeof source!=='string'||!/^[a-z_]+$/.test(source))return t;
    if(stock){
      if(!sid||sid!==t.securityId||t.quoteDay!==packet.baseDay||!Number.isSafeInteger(v)||v<=0||
         comparisonDay(t,t.last,packet.day))return t;
    }else if(!t.id.startsWith('i:')||t.category!=='index'||sid!==null||v!==null)return t;
    const previewMove=stock?checkedMove(t,packet,c,source):null;
    const note=previewMove?.note||(stock?'收盘预览 · 源行情':'');
    return {...t,confirmed:t,previewRow:[packet.day,o,h,l,c,v,source,false],previewMove,last:packet.day,
      count:count+1,close:c,prev:prior,quoteDay:packet.day,quoteNote:note,
      pair:stock?[packet.day,c,null,null,note]:null,pct:stock?previewMove?.pct??null:change(c,prior)};
  }
  function closingItem(t,packet) {
    if(!packet||packet.trail!==undefined)return t;
    return annotate(t,appendRow(t,packet),packet,[packet.day]);
  }
  // Validate the shared timeline once, before replacing any loaded catalog.
  // Never infer a missing US session from calendar dates or the browser clock.
  function closingSeries(packet,hours){
    const {trail,baseDay,day}=packet;
    const sessions=window.marketSessions.calendar(hours).filter(s=>s.day>=baseDay&&s.day<=day);
    if(!Array.isArray(trail)||sessions.length!==trail.length+2||sessions[0].day!==baseDay||
       sessions.at(-1).day!==day)throw Error('收盘预览与交易日历不符');
    const steps=[...trail,packet].map((part,i)=>{
      if(part?.day!==sessions[i+1].day||!part.rows||typeof part.rows!=='object'||Array.isArray(part.rows))
        throw Error('收盘预览交易日不连续');
      return i===trail.length?{...packet,trail:undefined,baseDay:sessions[i].day}:
        {day:part.day,baseDay:sessions[i].day,rows:part.rows};
    });
    const indexSources=new Set(['cnyes','cboe','benjaminpo','tencent']);
    const dates=steps.map(s=>s.day);
    return t=>{
      const previewRows=[],sources=t.id.startsWith('s:')?stockSources:indexSources;
      let current=t;
      for(const step of steps){
        const next=appendRow(current,step);
        if(next===current||!sources.has(next.previewRow[6]))return annotate(t,t,packet,dates);
        previewRows.push(next.previewRow);
        current=next;
      }
      // Keep the frozen catalog as the only anchor for bars and actions. The
      // last adjacent pair is solely for this preview's verified daily move.
      current.confirmed=t;
      current.previewRows=previewRows;
      return annotate(t,current,packet,dates);
    };
  }
  function subtitle(t, asof) {
    if(directoryStatus(t)){
      const day=t.quoteDay;
      return (day?day+(priorDay(t,day)?' 源记录':' 历史'):t.quoteGap||'暂无有效成交记录')+' · '+t.short;
    }
    if (!t.pair) return t.short;
    if (t.identityIssue) return '身份待核 · ' + t.short;
    if (!t.quoteDay) return (t.quoteGap||(laterGap(t,asof)?'暂无有效日线':'暂无有效成交记录'))+' · '+t.short;
    if (priorDay(t,t.quoteDay)) return t.quoteDay+' 源日线 · '+t.short;
    if (missingDay(t,t.quoteDay,asof)) return t.quoteDay+' 末次日线 · '+t.short;
    return t.quoteDay < asof ? t.quoteDay + ' 末次成交 · ' + t.short : t.short;
  }
  function matchingDates(t,ledger,field) {
    const days=t[field]??[],evidence=ledger[field]??[];
    return Array.isArray(days)&&Array.isArray(evidence)&&days.length===evidence.length&&
      days.every((d,i)=>t.securityId&&d===evidence[i]&&dated(t,d)&&(!i||d>days[i-1]));
  }
  function verify(t, response, ledger, revision, identityRevision) {
    if (response.id !== t.id || response.rows.length !== t.count ||
        response.rows[0]?.[0] !== t.first || response.rows.at(-1)?.[0] !== t.last ||
        (t.securityId && response.securityId !== t.securityId)) return false;
    if(t.missingTradeDays?.length&&response.rows.some(r=>missingDay(t,r[0])))return false;
    if (!ledger) return true;
    return ledger.id === t.id && (!t.securityId || ledger.securityId === t.securityId) &&
      matchingDates(t,ledger,'priorCloseDays')&&matchingDates(t,ledger,'missingTradeDays')&&
      !t.missingTradeDays?.some(d=>priorDay(t,d))&&
      (!identityRevision || ledger.identityRevision === identityRevision) &&
      (!ledger.first || ledger.first === t.first) && (ledger.count == null || ledger.count === t.count) &&
      (!revision || ledger.revision === revision);
  }
  function series(original, ledger, mode, adjust) {
    let first = ledger?.usableFrom || '';
    if (mode !== 'source') {
      for (const [day] of ledger?.blocked || []) if (day > first) first = day;
    }
    // Event indices refer to the original array. Filter only after applying
    // events, then anchor backward prices to the first visible traded bar.
    const full = adjust(original, ledger, mode === 'backward' ? 'forward' : mode);
    let pos = full.findIndex(r => r[0] >= first && (r[5] == null || r[5] > 0));
    if (pos < 0) return [];
    const start = first ? pos : 0;
    const rows = full.slice(start);
    if (mode !== 'backward') return rows;
    const factor = original[pos][4] / full[pos][4];
    if (!Number.isFinite(factor) || factor <= 0) throw Error('后复权基准无效');
    return rows.map(bar => {
      const row = bar.slice();
      for (let i=1; i<=4; i++) {
        row[i] *= factor;
        if (!Number.isFinite(row[i]) || row[i] <= 0) throw Error('后复权数值异常');
      }
      return row;
    });
  }
  function clearMove(t){
    t.previewMove=t.pct=null;
    t.pair[4]=t.quoteNote='收盘预览 · 源行情';
  }
  function compare(t, rows, mode) {
    if (!t.id.startsWith('s:')) return;
    const traded = rows.filter(r => r[5] > 0);
    const last = traded.at(-1), prev = traded.at(-2);
    if (!last) return;
    if(t.pair&&t.quoteDay!==last[0])throw Error('实际成交日期不一致');
    const held=comparisonDay(t,prev?.[0]||last[0],last[0]);
    if(t.previewRow&&t.previewMove){
      const previous=t.previewRows?.at(-2);
      if(!held&&mode==='source'&&prev?.[0]===(previous?.[0]??t.confirmed.last)&&
         (!t.previewMove.priceOnly||prev[6]===t.previewMove.priorSource)&&
         (!t.previewMove.preciseClose||t.previewMove.reference===prev[4]||prev[6]==null||tencent(prev[6]))&&
         prev[4]===(previous?.[4]??t.confirmed.close)&&last[4]===t.close)return;
      clearMove(t);
    }
    if(held){
      t.quoteDay=last[0];
      if(priorDay(t,last[0]))t.close=null;
      else if(!t.pair&&mode!=='backward')t.close=last[4];
      t.pct=null;
      return;
    }
    if (t.pair) {
      if (t.pct != null) {
        // Validate original returns before applying the presentation rule.
        const base = t.pair[mode==='source'?2:3],close = t.pair[1];
        if (!prev || !base || t.pct!==change(close,base) ||
            Math.abs((last[4]-prev[4])/prev[4]*100 - (close-base)/base*100) > 1e-7)
          throw Error('复权基准不一致');
      }
    } else {
      // Older local servers may still be running while the files are updated.
      t.quoteDay = last[0];
      if (mode !== 'backward') t.close = last[4];
      t.pct = prev ? change(last[4],prev[4]) : null;
    }
  }
  function capBasis(day, asOf, source) {
    if (source === 'Tencent') return day && asOf === day ? '腾讯美股收盘' : '';
    if (source !== 'Nasdaq' || (asOf != null && asOf !== day)) return '';
    return asOf ? 'Nasdaq 标注' : '收盘价量匹配';
  }
  function matchesBatch(t, batch, version, identity, day) {
    return batch && t?.id?.startsWith('s:') && !t.identityIssue && t.securityId &&
      batch.version === version && batch.identityRevision === identity &&
      batch.day === day && !!capBasis(day,batch.asOf,batch.source) && day === t.last && t.quoteDay === day;
  }
  function priorLogoDay(t, batch, version, identity) {
    if (!batch?.logoDay || !matchesBatch(t,batch,version,identity,t?.last) ||
        batch.asOf != null || !batch.caps || Object.keys(batch.caps).length ||
        batch.logos?.[t.id]?.[0] !== t.securityId) return null;
    const day=batch.logoDay;
    return typeof day==='string' && /^\d{4}-\d\d-\d\d$/.test(day) && day<t.last && day>=t.first ? day : null;
  }
  function marketCap(t, batch, version, identity, day, securityId) {
    // Dollar values are tied to the original traded close, independent of chart adjustments.
    if (!matchesBatch(t,batch,version,identity,day) || (securityId && securityId !== t.securityId)) return null;
    const value = batch.caps?.[t.id];
    return Number.isSafeInteger(value) && value > 0 ? value : null;
  }
  function verifiedVolume(t, rows, batch, version, identity) {
    const entry = batch?.volumes?.[t.id];
    // Only Nasdaq can corroborate a historical volume, even on a fallback cap day.
    const nasdaqVolume = (batch?.source === 'Nasdaq' && batch.volumeSource === undefined) ||
      (batch?.volumeSource === 'Nasdaq' && (batch.source === 'Nasdaq' || batch.source === 'Tencent'));
    if (!Array.isArray(entry) || !t.id.startsWith('s:') || t.identityIssue || !t.securityId ||
        !nasdaqVolume || batch.version !== version || batch.identityRevision !== identity ||
        entry[0] !== t.securityId) return rows;
    const [,close,raw,exact] = entry;
    const i = rows.findIndex(r => r[0] === batch.volumeDay);
    if (i < 0 || rows[i][6] !== 'ayush' || rows[i][4] !== close || rows[i][5] !== raw ||
        !Number.isSafeInteger(raw) || raw <= 0 || raw % 100 || !Number.isSafeInteger(exact) ||
        exact <= 0 || Math.abs(raw-exact) > 50) return rows;
    const copy = rows.slice();
    copy[i] = rows[i].slice();
    copy[i][5] = exact;
    return copy;
  }
  function capText(value) {
    if (!Number.isSafeInteger(value) || value <= 0) return '—';
    for (const [factor, unit] of [[1e12, '万亿'], [1e8, '亿'], [1e4, '万']]) {
      if (value >= factor) {
        const n = value / factor;
        return n.toFixed(n >= 1000 ? 0 : n >= 100 ? 1 : 2) + unit;
      }
    }
    return value.toLocaleString('en-US');
  }
  function capTitle(value, day, asOf, source) {
    // A previous page script may omit the source. A date alone no longer
    // distinguishes the two providers.
    if (source === undefined && asOf && day === asOf && value != null)
      return day + ' 美东收盘 · 市值来源待核对，请确认修改已保存后刷新网页';
    const basis = capBasis(day,asOf,source === undefined ? 'Nasdaq' : source);
    if (!basis || value == null) return '暂无可核实的当日市值';
    const provider = source === 'Tencent' ? '腾讯美股（备用）' :
      (asOf ? 'Nasdaq 标注日期' : '来源未标日期，按收盘价量匹配') + ' · Nasdaq';
    return day + ' 美东收盘 · ' + provider + ' 市值 ' + value.toLocaleString('en-US') +
      ' 美元 · 按该证券口径展示，多股类或存托凭证请勿跨代码相加';
  }
  // Convert 亿美元 to whole dollars by shifting decimal digits. Comparing a
  // rounded display string (or multiplying a float) loses exact endpoints.
  function capLimit(text) {
    const input = text.normalize('NFKC').trim();
    if (!input) return null;
    if (!/^(?:(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{0,8})?|\.\d{1,8})$/.test(input)) return NaN;
    const [whole, fraction=''] = input.replaceAll(',', '').split('.');
    const dollars = Number(whole + fraction.padEnd(8, '0'));
    return Number.isSafeInteger(dollars) ? dollars : NaN;
  }
  function capRange(low, high) {
    const min = capLimit(low), max = capLimit(high);
    const reversed = min != null && max != null && min > max;
    const invalidMin = reversed || Number.isNaN(min), invalidMax = reversed || Number.isNaN(max);
    const error = reversed ? '最低市值不能高于最高市值' :
      invalidMin || invalidMax ? '市值请填非负数字，最多保留 8 位小数' : '';
    return {min, max, active:min != null || max != null, invalidMin, invalidMax, error};
  }
  function inCapRange(value, range) {
    if (!range.active) return true;
    return !range.error && Number.isSafeInteger(value) && value > 0 &&
      (range.min == null || value >= range.min) && (range.max == null || value <= range.max);
  }
  function capInYi(value) {
    if (!Number.isSafeInteger(value) || value < 0) return '';
    const digits = String(value).padStart(9, '0');
    return (digits.slice(0,-8) + '.' + digits.slice(-8)).replace(/\.?0+$/, '');
  }
  function sameIssue(ids, identities, lookup) {
    return ids.filter(id => {
      const item = lookup.get(id);
      return item && (!identities[id] || !item.securityId || identities[id] === item.securityId);
    });
  }
  return {apply, title, subtitle, officialMove, matchesOfficial, adjustmentNote, closingItem, closingSeries, verify, series, compare, priorDay, missingDay, comparisonDay, laterPrior, laterGap, gapText,
    directoryStatus, actionNotes, sameIssue, marketCap, priorLogoDay, verifiedVolume, capText, capTitle, capBasis,
    capRange, inCapRange, capInYi};
})();
