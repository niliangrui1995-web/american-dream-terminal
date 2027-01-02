'use strict';
// Exchange times come from the same XNYS calendar as the daily updater. Neither
// browser-local dates nor a feed's default 16:00 close determine the session.
window.marketSessions=(()=>{
  const positive=x=>Number.isFinite(x)&&x>0&&x<1e10;
  const usable=t=>!!(t&&t.securityId&&!t.identityIssue&&['equity_candidate','other'].includes(t.category)
    &&/^s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?$/.test(t.id));
  const indices=new Map(('DJI IXIC NBI NDX SOX RUA RUI RUT MID SP600 XSP '+
    'VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXIBM VXGS VXGOG VXAZN VXSMH '+
    'SPOTVOL COR1M COR3M COR6M COR9M COR1Y COR10D COR30D COR70D COR90D').split(' ').map(k=>['i:'+k,'^'+k]));
  indices.set('i:SPX','^GSPC');
  indices.set('i:DJTA','^DJT');
  indices.set('i:DJUA','^DJU');
  const indexSymbol=id=>indices.get(id);
  const minuteIndex=t=>t?.category==='index'&&t.securityId==null&&!t.identityIssue&&
    t.id==='i:'+t.symbol&&indices.has(t.id);
  const phases=['pre','regular','post'];
  const labels={pre:'盘前',regular:'盘中',post:'盘后'};
  const clock=minute=>String(Math.floor(minute/60)).padStart(2,'0')+':'+String(minute%60).padStart(2,'0');
  function calendar(hours){
    let previous='';
    const dates=[];
    for(const [day,open,close] of hours||[]){
      const wall=Date.parse(day+'T00:00:00Z')/1000;
      const offset=wall+570*60-open;
      if(day<=previous||!Number.isInteger(open)||!Number.isInteger(close)||
         ![-14400,-18000].includes(offset)||![210,390].includes((close-open)/60))throw Error('交易时段异常');
      const last=570+(close-open)/60;
      dates.push({day,previous,priorBell:dates.at(-1)?.close,midnight:open-570*60,wall,start:open-330*60,open,close,end:close+240*60,
        spans:{pre:[240,570],regular:[570,last],post:[last,last+240],all:[240,last+240]}});
      previous=day;
    }
    return dates;
  }
  function latest(dates,now){
    const session=dates.findLast(x=>x.start<=now);
    // Old or missing calendar snapshots must not guess the current exchange day.
    return session&&now-session.end<7*86400?session:null;
  }
  // Index charts show the index's own publication window. Keep the stock
  // calendar untouched for watchlist sessions and streaming subscriptions.
  function indexCalendar(dates,t){
    const vix=t.id==='i:VIX';
    return dates.map(d=>{
      const open=vix?d.midnight+195*60:d.open,close=d.close+(vix?900:0);
      return {...d,open,close,start:open,end:close,
        spans:{regular:[(open-d.midnight)/60,(close-d.midnight)/60]}};
    });
  }
  function activity(session,now){
    if(!session||now<session.start||now>=session.end)return null;
    return now<session.open?'pre':now<session.close?'regular':'post';
  }
  function nasdaqStamp(x,label){
    // Nasdaq's chart encodes New York WALL time as UTC milliseconds. The adjacent
    // ET label is a second check against a provider change to real UTC stamps.
    if(!Number.isSafeInteger(x)||x<=0||x>=8640000000000000||typeof label!=='string')return null;
    const parts=/^(\d{1,2}):(\d\d)(?::[0-5]\d)? (AM|PM) ET$/i.exec(label);
    if(!parts||+parts[1]<1||+parts[1]>12||+parts[2]>59)return null;
    const minute=((+parts[1]%12)+(parts[3].toUpperCase()==='PM'?12:0))*60+Number(parts[2]);
    const wall=Math.floor(x/86400000)*86400;
    return Math.floor((x/1000-wall)/60)===minute?[wall,x/1000-wall]:null;
  }
  function money(value){
    if(positive(value))return value;
    if(typeof value!=='string'||!/^\$?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$/.test(value))return null;
    const n=Number(value.replace(/[$,]/g,''));
    return positive(n)?n:null;
  }
  // A cent can be an entire penny stock. Limit discrepancies both in dollars
  // and relative to the cheaper quote, allowing single-precision source prices.
  const agree=(a,b)=>Math.abs(a-b)<=Math.min(Math.max(.0051,b*1e-7),Math.min(a,b)*.001);
  function cleanPrice(n){
    if(!positive(n))return null;
    const cents=Math.round(n*100)/100;
    return Math.fround(cents)===n?cents:n;
  }
  // Some extended-hours chart records land exactly on the previous close in
  // between two quotes far from it. Preserve the source value as a separate
  // sample, without drawing an apparent round trip through the reference price.
  function markReturns(group,prior){
    if(!prior)return;
    for(let i=1;i<group.length-1;i++){
      if(group[i].value!==prior)continue;
      const first=i;
      while(i+1<group.length&&group[i+1].value===prior)i++;
      const left=group[first-1],right=group[i+1];
      if(!right||right.m-left.m>5)continue;
      const a=left.value-prior,b=right.value-prior;
      if(a*b>0&&Math.min(Math.abs(a),Math.abs(b))>=prior*.001){
        for(let j=first;j<=i;j++)group[j].isolated=true;
      }
    }
  }
  function sameLedger(t,version,ledger){
    return ledger&&(ledger.id==null||ledger.id===t.id)&&(ledger.securityId==null||ledger.securityId===t.securityId)&&
      (ledger.version==null||ledger.version===version);
  }
  // A feed can repeat the true raw close in yesterday's share units. A
  // dated split or block overrides that match, not the next day's close.
  function actionGap(s,ledger){
    if(!ledger)return false;
    const between=d=>s.previous<d&&d<=s.day;
    return (ledger.blocked??ledger.issues)?.some(([d])=>between(d))||
      ledger.events?.some(e=>e[3]!=='cash'&&between(e[4]))||
      ledger.earningsSplits?.some(([d])=>between(d));
  }
  // Five-day responses have no dated historical previousClose. Only compare
  // two published raw bars when the selected issue's ledger covers both
  // and no change of share units or disputed interval separates them.
  function comparableArchive(s,daily,ledger){
    if(!daily.has(s.day)||!daily.has(s.previous)||!(ledger?.through>=s.day)||
      ledger.first>s.previous||ledger.usableFrom>s.previous||ledger.earningsFrom>s.previous||
      !Array.isArray(ledger.events))return false;
    const blocked=ledger.blocked??ledger.issues;
    return Array.isArray(blocked)&&!blocked.some(([d])=>d===s.previous);
  }
  function held(t,day,through=day){
    return (window.quoteView?.comparisonDay??window.quoteView?.priorDay)?.(t,day,through)||
      typeof priorCloseOnly==='function'&&priorCloseOnly(t,day);
  }
  function previewDay(t,day){
    return t.previewRow?.[0]===day||!!t.previewRows?.some(row=>row[0]===day);
  }
  // A verified close can corroborate the next session's feed without
  // becoming a new bar, an archived minute, or an input to valuation.
  function isolatedPrice(t,day){
    const p=t.isolatedClose;
    if(!p||!usable(t)||t.previewRow||p.securityId!==t.securityId||p.day!==day||
       !(day>t.last)||day<(t.issueStart||'')||day<(t.first||'')||held(t,day))return null;
    return positive(p.close)?p.close:null;
  }
  // quoteView checked the precise close against the raw preview. Use it
  // only when this feed independently echoes it, including float32 quotes.
  function previewReference(t,day,raw,observed){
    const row=t.previewRow,move=t.previewMove,base=t.confirmed;
    if(!usable(t)||!base||!positive(raw)||!positive(observed)||move?.feed!=='Nasdaq'||!move.preciseClose||move.factor!==1||
       !positive(move.exactClose)||move.pct!==t.pct||t.isolatedClose||t.quoteGap||
       base.id!==t.id||base.securityId!==t.securityId||base.identityIssue||
       !Array.isArray(row)||row[0]!==day||t.last!==day||t.quoteDay!==day||
       row[4]!==raw||t.close!==raw||t.pair?.[0]!==day||t.pair[1]!==raw||
       !Number.isSafeInteger(row[5])||row[5]<=0||
       (row[6]!=='tencent'&&row[6]!=='tencent_close'))return raw;
    const exact=move.exactClose;
    return observed===exact||observed===Math.fround(exact)?exact:raw;
  }
  function bases(t,s,series,feed,received,daily,ledger){
    // Keep timestamped trades, never append a carried close or use it as a
    // reference, even when a second feed repeats the same number.
    if(held(t,s.day))return {close:null,previous:null,conflict:false,confirmedPrevious:false};
    const last=t.quoteDay||(!t.pair?t.last:null);
    const at=d=>daily?.get(d)??(last===d?t.close:null);
    const official=Number.isInteger(series.regularTime)&&series.regularTime>=s.close&&
      series.regularTime<=Math.min(s.close+1800,received)&&positive(series.regular)?series.regular:null;
    const published=s.close<=received?previewReference(t,s.day,at(s.day),official):null;
    if(positive(published)&&official&&!agree(published,official))throw Error('两份收盘价不符');
    const close=cleanPrice(published)??cleanPrice(official);
    if(t.isolatedClose?.day===s.day){
      const price=isolatedPrice(t,s.day);
      const conflict=!!(price&&close&&!agree(price,close));
      return {close:conflict?null:close,previous:null,conflict,confirmedPrevious:false};
    }
    // A feed can repeat the unadjusted prior close and an old ledger can
    // overstate coverage. Only the preview's same-day close is a safe reference.
    // An approved split can arrive without a candle. quoteView already
    // bound the notice to this ticker, security ID and preview calendar.
    const missingSplit=t.last<s.day&&Array.isArray(t.pendingAdjustments)&&
      t.pendingAdjustments.some(event=>Array.isArray(event)&&event.length===2&&
        event[0]===s.day&&event[1]==='split');
    if(previewDay(t,s.day)||missingSplit||!s.previous||s.previous<(t.issueStart||'')||
       s.previous<(t.first||'')||held(t,s.previous,s.day)||actionGap(s,ledger))
      return {close,previous:null,conflict:false,confirmedPrevious:false};
    // A five-day chart's previousClose refers only to its newest day. Do not
    // apply it to earlier sessions. During pre-market the quote can be yesterday's.
    const stamp=series.regularTime;
    const priorBell=feed==='yahoo'&&Number.isSafeInteger(stamp)&&received<s.open&&
      stamp>=s.priorBell&&stamp<=s.priorBell+1800;
    let feedPrev=null;
    if(feed==='nasdaq')feedPrev=money(series.previous);
    else if(priorBell)feedPrev=money(series.regular);
    else if(feed==='yahoo'&&Number.isSafeInteger(stamp)&&stamp>=s.open&&stamp<=Math.min(received,s.close+1800))
      feedPrev=money(series.previous);
    if(t.isolatedClose?.day===s.previous){
      const value=isolatedPrice(t,s.previous);
      const compared=positive(value)&&positive(feedPrev);
      const ok=compared&&(feedPrev===value||Math.fround(value)===feedPrev);
      return {close,previous:ok?value:null,conflict:compared&&!ok,confirmedPrevious:ok};
    }
    const raw=at(s.previous)??(last===s.day&&!t.quoteNote?(t.pair?t.pair[2]:t.prev):null);
    const previous=cleanPrice(previewReference(t,s.previous,raw,feedPrev));
    const compared=positive(previous)&&positive(feedPrev);
    const conflict=compared&&!agree(previous,feedPrev);
    // During pre-market an undated "previousClose" may describe the day
    // preceding the last regular quote. Check both raw traded closes in order.
    const pair=t.pair,undated=money(series.previous);
    const matchesOlder=received<s.open&&compared&&last===s.previous&&pair?.[0]===s.previous&&
      !t.quoteNote&&!pair[4]&&positive(pair[1])&&agree(previous,pair[1])&&positive(pair[2])&&
      positive(undated)&&agree(undated,pair[2])&&!agree(undated,previous);
    // An uncorroborated daily close may be on the other side of a split.
    // Historical charts can use two dated bars. A dated prior-bell quote
    // alone is only a pre-market reference, never a valuation input.
    const confirmedPrevious=compared&&!conflict;
    const archived=feed==='recent'&&s.close<=received&&comparableArchive(s,daily,ledger);
    const ref=confirmedPrevious||archived?previous:priorBell&&!conflict?cleanPrice(feedPrev):null;
    return {close,previous:ref,conflict,confirmedPrevious,matchesOlder};
  }
  function summarize(points,base){
    const summaries={};
    for(const name of phases){
      const last=points[name].at(-1),ref=name==='post'?base.close:base.previous;
      summaries[name]={last,ref,pct:last&&ref?change(last.value,ref):null};
    }
    return summaries;
  }
  function checkCached(data,ledger){
    if(indices.has(data?.id)||!(data?.base.previous||data?.base.conflict)||!sameLedger(data,data.version,ledger)||!actionGap(data.s,ledger))return data;
    const base={close:data.base.close,previous:null,conflict:false,confirmedPrevious:false};
    // Isolated dots mean "returned to yesterday's close". That attribution
    // disappears with the comparison, while every observed print stays.
    const points={...data.points};
    for(const name of ['pre','post']){
      if(points[name].some(p=>p.isolated))points[name]=points[name].map(({isolated,...point})=>point);
    }
    return {...data,points,base,summaries:summarize(points,base),verifiedAlternate:false};
  }
  // Called only for two decoded replies to the same security, day and snapshot.
  // A slower pre-market series can confirm yesterday's close, never replace
  // a newer trade. Do not carry this exception into regular-session valuations.
  function confirmPreMarket(primary,other){
    if(primary.feed!=='nasdaq'||other.feed!=='yahoo'||primary.s!==other.s||
        primary.id!==other.id||primary.securityId!==other.securityId||primary.version!==other.version||
        !primary.base.conflict||!other.base.confirmedPrevious||
        !primary.base.matchesOlder||!other.base.matchesOlder||
        !primary.points.pre.length||!other.points.pre.length)return null;
    const base={...primary.base,previous:other.base.previous,conflict:false,confirmedPrevious:true};
    const points={...primary.points,pre:primary.points.pre.map(p=>({...p}))};
    markReturns(points.pre,base.previous);
    return {...primary,points,base,summaries:summarize(points,base),verifiedAlternate:true};
  }
  // Index bars have no traded volume or share ledger. Use only dated levels:
  // a five-day quote's previousClose can belong to a different session.
  function indexBases(t,s,received,daily,valid){
    const level=day=>daily.get(day)??(day&&t.last===day&&valid(t.close)?t.close:null);
    const previous=level(s.previous),close=received>=s.close?level(s.day):null;
    return {close,previous,conflict:false,confirmedPrevious:previous!=null};
  }
  function decode(reply,t,s,version,dayRows,ledger){
    const index=minuteIndex(t);
    if(!(index||usable(t))||reply.id!==t.id||reply.securityId!==(index?null:t.securityId)||reply.version!==version)
      throw Error('分时与证券身份或行情批次不一致');
    const {feed,series,received}=reply,nasdaq=feed==='nasdaq';
    const symbol=index?indexSymbol(t.id):nasdaq?t.symbol:t.symbol.replace('.','-');
    if(!['nasdaq','yahoo','recent'].includes(feed)||!Number.isSafeInteger(received)||received<s.start||
        !series||series.symbol!==symbol||index&&nasdaq||
        !Array.isArray(series.rows)||series.rows.length>(nasdaq?1600:8000))
      throw Error('分时格式或日期异常');
    if(s.day<t.first||s.day<(t.issueStart||''))throw Error('早于当前证券的有效日期');
    const raw=new Map(),seen=new Map();
    const valid=index&&t.id.startsWith('i:COR')?v=>Number.isFinite(v)&&Math.abs(v)<1e10:positive;
    for(const row of series.rows){
      if(!Array.isArray(row)||row.length!==(nasdaq?3:2))throw Error('分时格式异常');
      const value=row.at(-1);
      if(!valid(value))continue;
      let ts=row[0];
      if(nasdaq){
        const stamp=nasdaqStamp(ts,row[1]);
        if(!stamp||stamp[0]!==s.wall)continue;
        ts=s.midnight+stamp[1];
      }
      // The bell is an index observation. For stocks it is ambiguous and
      // must not be counted as a post-market trade.
      if(!Number.isSafeInteger(ts)||ts>received)continue;
      if(index?ts<s.open||ts>s.close:ts<s.start||ts>=s.end||ts===s.close)continue;
      const m=Math.floor((ts-s.midnight)/60);
      if(seen.has(ts)&&seen.get(ts)!==value)throw Error('同一时刻出现两种价格');
      seen.set(ts,value);
      const existing=raw.get(m);
      if(!existing||existing.ts<ts)raw.set(m,{ts,m,value:cleanPrice(value)??value});
    }
    const daily=new Map();
    if(dayRows)for(const row of dayRows){
      if((row[0]===s.day||row[0]===s.previous)&&(index||row[5]>0)&&valid(row[4]))daily.set(row[0],row[4]);
    }
    const base=index?indexBases(t,s,received,daily,valid):
      bases(t,s,series,feed,received,daily,sameLedger(t,version,ledger)?ledger:null);
    const points={pre:[],regular:[],post:[]};
    for(const p of [...raw.values()].sort((a,b)=>a.ts-b.ts)){
      const phase=index?'regular':activity(s,p.ts);
      if(phase)points[phase].push({...p,phase});
    }
    if(nasdaq){
      markReturns(points.pre,base.previous);
      markReturns(points.post,base.previous);
    }
    const count=raw.size;
    const last=points.regular.at(-1);
    if(last&&base.close!=null){
      if(last.ts!==s.close)points.regular.push({
        ts:s.close,m:s.spans.regular[1],value:base.close,phase:'regular',official:true
      });
      else {
        // A vendor's final sampled level can differ from the published
        // fixing. Keep the sample for the tooltip and draw one dated close.
        if(last.value!==base.close&&Math.fround(base.close)!==last.value&&!agree(last.value,base.close))
          last.bellPrint=last.value;
        last.value=base.close;last.official=true;
      }
    }
    return {id:t.id,securityId:t.securityId,version,s,points,summaries:summarize(points,base),
      count,feed,received,base,source:nasdaq?'Nasdaq':'Yahoo Finance'};
  }
  // A current regular-session price is usable for valuation only if its
  // previous close is on the same basis as the last published daily quote.
  function regularPrice(t,s,data){
    const p=data?.summaries.regular?.last;
    if(!p||minuteIndex(t)||t.isolatedClose||p.phase!=='regular'||s.day<=t.quoteDay||s.previous!==t.quoteDay||held(t,s.previous,s.day)||
      data.s!==s||!data.base.confirmedPrevious||data.base.conflict||!positive(data.base.previous)||!positive(t.close)||
      !agree(data.base.previous,t.close)||!positive(p.value)||!Number.isSafeInteger(p.ts)||
      p.ts<s.open||p.ts>s.close||p.ts===s.close&&!p.official)return null;
    return {day:s.day,price:p.value,ts:p.ts,stamp:s.day+' 美东 '+clock(p.m)+' · '+data.source+
      (p.official?' 收盘':' 常规时段（可能延迟）')};
  }
  function nearest(points,minute){
    if(!points.length)return -1;
    let lo=0,hi=points.length;
    while(lo<hi){
      const mid=(lo+hi)>>1;
      if(points[mid].m<minute)lo=mid+1;
      else hi=mid;
    }
    return lo===points.length||lo>0&&minute-points[lo-1].m<points[lo].m-minute?lo-1:lo;
  }
  return {usable,minuteIndex,indexSymbol,calendar,indexCalendar,latest,activity,previewDay,isolatedPrice,decode,checkCached,confirmPreMarket,regularPrice,nearest,phases,labels,clock,agree};
})();
