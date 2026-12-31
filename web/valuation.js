'use strict';
// Reported EPS and forecast EPS are separate series. This view never modifies
// bars, company actions, market caps or screening inputs.
window.valuationView=(()=>{
  const DAY=86400000,months='Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(' ');
  const labels=['市盈率TTM','市盈率(静)','市盈率(动)'];
  const quarters={Q1:'003',Q2:'008',Q3:'006',Q4:'007',Q6:'002',Q9:'004',FY:'001'};
  const numeric=v=>typeof v==='number'&&Number.isFinite(v);
  function dateNumber(day){
    if(typeof day!=='string'||!/^20\d\d-\d\d-\d\d(?: 00:00:00)?$/.test(day))return NaN;
    const iso=day.slice(0,10),ms=Date.parse(iso+'T00:00:00Z');
    return Number.isFinite(ms)&&new Date(ms).toISOString().slice(0,10)===iso?ms/DAY:NaN;
  }
  const iso=d=>new Date(d*DAY).toISOString().slice(0,10);
  const decimals=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:6,minimumFractionDigits:2});
  const amount=v=>decimals.format(v);
  const quotePrice=n=>Number(n.toFixed(n>=1?2:n>=.01?4:6));
  const missing=reason=>({reason});
  const unavailable=reason=>[missing(reason),missing(reason)];
  function measure(eps,period,source,extra={}){
    return {eps:Math.round(eps*1e9)/1e9,period,source,...extra};
  }
  // Raw prices and per-share earnings must refer to the same share unit.
  // Restatements can update one comparative quarter without updating its
  // neighbours. Never apply a chart's dividend/adjustment multiplier to EPS.
  function onCurrentBasis(r,reports,splits){
    const actions=splits.filter(([date])=>date>r.last);
    if(!actions.length)return r.eps;
    if(!Number.isFinite(r.notice)||actions.some(([date])=>r.notice===date))return null;
    // A supplier may restate EPS but leave the original announcement date.
    // Compare all possible share bases with a post-split report. Do not select
    // a basis when both (e.g. a small split) or neither fit the share count.
    const basis=[1];
    for(const [,factor] of actions)basis.push(basis.at(-1)*factor);
    const published=actions.filter(([date])=>date<r.notice).length;
    const eps=r.eps*(basis.at(-1)/basis[published]);
    const refs=reports.filter(q=>q.last>=actions.at(-1)[0]&&q.ccy===r.ccy&&
      q.income&&Math.abs(q.eps)>.05&&q.income/q.eps>0&&
      (q.label!=='Q4'||!uncertainFourth(q,reports.find(a=>a.label==='FY'&&a.year===q.year))));
    if(refs.length&&r.income&&Math.abs(r.eps)>=.05){
      const matches=n=>n>=.8&&n<=1.25;
      for(const next of refs){
        // Quarterly and cumulative results can share a closing date.
        if(next.last!==refs[0].last)break;
        const units=(r.income/eps)/(next.income/next.eps);
        if(!matches(units)||basis.some(b=>Math.abs(b/basis[published]-1)>1e-10&&
            matches(units*b/basis[published])))return null;
      }
    }else if(published){
      return null;
    }
    r.split=true;
    return numeric(eps)&&Math.abs(eps)<1e7?eps:null;
  }
  // Some feeds divide Q4 income by the full year's weighted share count.
  // A single fiscal-year denominator is unreliable after an IPO, issuance
  // or restatement. Check on the original share basis, before split handling.
  function uncertainFourth(q,fy){
    if(!numeric(q?.eps))return false;
    if(Math.abs(q.eps*100-Math.round(q.eps*100))>1e-7)return true;
    if(!fy||fy.last!==q.last||fy.ccy!==q.ccy||!numeric(q.notice)||fy.notice!==q.notice||
        !q.income||!fy.income||!fy.eps)return false;
    const fraction=q.income/fy.income;
    // Allow rounding to four places in the provider's calculation and
    // two in the annual report. A coincident match is held for review.
    return Math.abs(q.eps-fraction*fy.eps)<=.00005+Math.abs(fraction)*.005+1e-9;
  }
  function rollingLoss(seen,current,fy,first){
    if(!fy||fy.ccy!==current.ccy||!numeric(fy.income)||!numeric(fy.eps)||
       Math.abs(current.last-first+1-365)>18)return false;
    if(current.label==='Q4')return fy.last===current.last&&fy.first===first&&fy.income<0&&fy.eps<0;
    const label={Q1:'Q1',Q2:'Q6',Q3:'Q9'}[current.label];
    const now=seen.get(current.year+'/'+label),prior=seen.get(fy.year+'/'+label);
    if(!now||!prior||current.year!==fy.year+1||now.first!==fy.last+1||now.last!==current.last||
       prior.first!==fy.first||prior.last+1!==first||prior.ccy!==fy.ccy||now.ccy!==fy.ccy||
       !numeric(now.income)||!numeric(prior.income))return false;
    const net=fy.income-prior.income+now.income;
    return numeric(net)&&net<0;
  }
  function history(rows,t,day,ledger){
    const cutoff=dateNumber(day);
    if(!Number.isFinite(cutoff)||!Array.isArray(rows)||!rows.length||rows.length>24)
      return unavailable('暂无可核实的财报');
    if(ledger&&(!Array.isArray(ledger.events)||ledger.through<t.last||
        (ledger.securityId&&ledger.securityId!==t.securityId)||
        ledger.blocked?.some(([d])=>dateNumber(d)>=cutoff-480)))
      return unavailable('相关期间的公司行动待核实');
    const chart=(ledger?.events||[]).filter(e=>e[3]==='split').map(e=>[e[4],e[5]]);
    // Older snapshots only prove the events strictly after the first bar.
    // Do not extrapolate their empty event array to earlier earnings.
    const complete=ledger?.earningsSplits!==undefined;
    const sourceSplits=complete?ledger.earningsSplits:chart;
    if(!Array.isArray(sourceSplits))return unavailable('拆股历史待核实');
    const splits=[],ratios=new Map();
    for(const entry of sourceSplits){
      if(!Array.isArray(entry)||entry.length!==2)return unavailable('拆股记录待核实');
      const [d,factor]=entry,at=dateNumber(d);
      if(!Number.isFinite(at)||at>cutoff||ratios.has(at)||!numeric(factor)||factor<=0)
        return unavailable('拆股日期或倍率待核实');
      ratios.set(at,factor);
      splits.push([at,factor]);
    }
    splits.sort((a,b)=>a[0]-b[0]);
    if(complete&&chart.some(([d,f])=>ratios.get(dateNumber(d))!==f))
      return unavailable('拆股记录与图表不一致');
    const floor=complete?ledger.earningsFrom:ledger?.first||t.first;
    if((complete||floor)&&!Number.isFinite(dateNumber(floor)))return unavailable('公司行动起日待核实');
    if(ledger?.usableFrom&&!Number.isFinite(dateNumber(ledger.usableFrom)))
      return unavailable('证券或公司行动仍待核实');
    const coveredFrom=Math.max(floor?dateNumber(floor):0,dateNumber(t.issueStart)||0,
      dateNumber(ledger?.usableFrom)||0);
    const brk=['BRK.A','BRK.B'].includes(t.symbol);
    const code=t.symbol.replace('.','_')+'.',seen=new Map();
    const market={Nasdaq:'O',NYSE:'N','NYSE American':'A'}[t.exchange];
    if(!market)return unavailable('上市市场待核实');
    let issuer=null;
    for(const row of rows){
      if(!Array.isArray(row)||row.length!==10)return unavailable('财报格式变更');
      const [org,id,ccy,period,kind,from,to,value,income,published]=row;
      if(typeof org!=='string'||!/^\d+$/.test(org)||issuer&&issuer!==org||id!==code+market||
         brk&&(org!=='10088434'||t.issuerCik!==1067983||id!==code+'N'))
        return unavailable('证券身份或上市市场不符');
      issuer=org;
      const first=dateNumber(from),last=dateNumber(to),notice=dateNumber(published);
      if(!Number.isFinite(first)||!Number.isFinite(last)||first>last||last>cutoff||
         (published!=null&&(!Number.isFinite(notice)||notice<last||notice>cutoff)))
        return unavailable('财报日期与报价不一致');
      if(cutoff-last>800||last<dateNumber(t.issueStart))continue;
      const part=/^(20\d\d)\/(Q[123469]|FY)$/.exec(period);
      if(!part||quarters[part[2]]!==kind)return unavailable('财报期标识不一致');
      const year=Number(part[1]),label=part[2],n=label==='FY'?4:label==='Q6'?2:label==='Q9'?3:1;
      if(seen.has(period))return unavailable('同一财报期出现重复记录');
      const valid=Math.abs(last-first+1-91.31*n)<=17;
      let eps=valid&&numeric(value)?value:null;
      // Berkshire reports equivalent Class A earnings. Its Class B earnings
      // rights are 1/1,500 of A. Round each period in its own quoted unit.
      if(brk&&eps!==null)eps=t.symbol==='BRK.A'?Math.round(eps):Math.round(eps/15)/100;
      seen.set(period,{first,last,year,label,ccy,eps,income:valid&&numeric(income)?income:null,notice});
    }
    const reports=[...seen.values()].sort((a,b)=>b.last-a.last);
    if(!reports.length)return unavailable('没有覆盖报价日的财报');
    const last=reports[0].last,annual=reports.find(r=>r.label==='FY');
    const periods=reports.filter(r=>/^Q[1-4]$/.test(r.label)).slice(0,4);
    const current=periods[0];
    // The directory uses universe.US_DEPOSITARY. Older catalogues lack this flag.
    const adr=typeof t.depositary==='boolean'?t.depositary:
      /\bAmerican\s+deposit[oa]ry\b|\bA\.?D\.?[RS]s?\b(?!-)/i.test(t.name||'');
    const source=brk?'东方财富 · 伯克希尔等值股财报':'东方财富 · 美股财报';
    function earnings(records){
      const reasons=new Set();
      const values=records.map(r=>{
        if(r.last<coveredFrom)reasons.add('可核实的每股收益资料未覆盖所需报告期');
        else if(!numeric(r.eps)||Math.abs(r.eps)>=1e7)reasons.add('每股收益超出可核实范围');
        else{
          const eps=onCurrentBasis(r,reports,splits);
          if(eps!=null)return eps;
          reasons.add('拆股前后的每股收益口径待核实');
        }
        return null;
      });
      return {values,issue:reasons.size?missing([...reasons].join('。')):null};
    }
    function reported(eps,period,r,extra){
      if(r.ccy!=='USD'||adr){
        return eps<0?{loss:true,period,source,reason:'报告期亏损。报告币种或存托股换算未核实'}:
          missing('报告币种或存托股换算未核实');
      }
      return measure(eps,period,source,{...extra,equivalent:brk});
    }
    let fixed=missing('最新年报未提供可核实的稀释每股收益');
    if(annual&&cutoff-annual.last<=480&&last-annual.last<=300&&numeric(annual.eps)){
      const {values,issue}=earnings([annual]);
      fixed=issue||reported(values[0],iso(annual.first)+' 至 '+iso(annual.last),annual,
        {fiscal:annual.year,split:annual.split});
    }
    let ttm=missing('最近四个连续财季的稀释每股收益不全');
    if(current&&current.last===last&&cutoff-last<=190){
      const contiguous=periods.length===4&&periods.every((r,i)=>{
        const later=periods[i-1];
        return numeric(r.eps)&&r.ccy===current.ccy&&(!i||(later.first===r.last+1&&
          later.year*4+Number(later.label[1])===r.year*4+Number(r.label[1])+1));
      });
      const fourth=seen.get((current.year-(current.label==='Q4'?0:1))+'/Q4');
      const fy=fourth&&seen.get(fourth.year+'/FY');
      if(!brk&&uncertainFourth(fourth,fy)){
        const reason='第四季每股收益可能按全年股数推算，暂不计算滚动倍数';
        const first=contiguous?periods[3].first:current.label==='Q3'?fourth.first:null;
        ttm=first!=null&&rollingLoss(seen,current,fy,first)
          ?{loss:true,period:iso(first)+' 至 '+iso(last),source,reason:'同期累计净利润为负。'+reason}
          :missing(reason);
      }else if(contiguous&&Math.abs(last-periods[3].first+1-365)<=18){
        const {values,issue}=earnings(periods);
        const series=values.reverse();
        ttm=issue||reported(series.reduce((a,b)=>a+b,0),
          iso(periods[3].first)+' 至 '+iso(last),current,{series,split:periods.some(r=>r.split)});
      }else if(current.label==='Q3'){
        // New listings may report an aggregate without standalone Q1/Q2.
        // Use the sign of two non-overlapping losses, never invent an EPS.
        const nine=seen.get(current.year+'/Q9'),q4=seen.get((current.year-1)+'/Q4');
        if(nine&&q4&&nine.last===last&&nine.first===q4.last+1&&
           Math.abs(last-q4.first+1-365)<=18&&nine.ccy===q4.ccy&&current.ccy===nine.ccy&&
           nine.eps<0&&q4.eps<0&&q4.income<0&&nine.income<0){
          ttm={loss:true,period:iso(q4.first)+' 至 '+iso(last),source,
            reason:'当年前九个月与上年第四季均亏损。缺少单季每股收益，未计算倍数'};
        }
      }
    }
    return [ttm,fixed];
  }

  // Nasdaq supplies consensus EPS per fiscal quarter, not a fiscal-year P/E
  // or a licensed S&P profit forecast. Use the intersection with the next
  // twelve months. Boundary quarters are apportioned by actual calendar days.
  function estimate(rows,day){
    const first=dateNumber(day)+1;
    const none=missing('未来连续财季的一致预期不足');
    if(!Number.isFinite(first)||!Array.isArray(rows)||!rows.length||rows.length>12)return none;
    const start=new Date(first*DAY);
    const end=Date.UTC(start.getUTCFullYear()+1,start.getUTCMonth(),start.getUTCDate())/DAY;
    const forecasts=[];
    for(const row of rows){
      if(!Array.isArray(row)||row.length!==3)return none;
      const [stamp,eps,count]=row;
      const period=/^([A-Z][a-z]{2}) (20\d\d)$/.exec(stamp);
      const month=period?months.indexOf(period[1]):-1;
      if(month<0)return none;
      const year=Number(period[2]);
      const from=Date.UTC(year,month-2,1)/DAY,to=Date.UTC(year,month+1,1)/DAY;
      if(to<=first||from>=end)continue;
      if(!numeric(eps)||Math.abs(eps)>=1e7||!Number.isSafeInteger(count)||count<1)return none;
      forecasts.push({from,to,eps,count});
    }
    forecasts.sort((a,b)=>a.from-b.from);
    if(forecasts.length<4||forecasts.length>5||forecasts[0].from>first||
       forecasts.some((q,i)=>i&&q.from!==forecasts[i-1].to))return none;
    const complete=forecasts.at(-1).to>=end;
    if(!complete&&forecasts.length!==4)return none;
    const value=forecasts.reduce((s,q)=>s+q.eps*(complete?
      (Math.min(q.to,end)-Math.max(q.from,first))/(q.to-q.from):1),0);
    return measure(value,iso(complete?first:forecasts[0].from)+' 至 '+
      iso((complete?end:forecasts.at(-1).to)-1),'Nasdaq · 分析师季度 EPS 一致预期',
      {forecast:true,complete,estimates:forecasts.map(q=>({month:iso(q.to-1).slice(0,7),eps:q.eps,count:q.count}))});
  }
  function text(value,price){
    if(!value)return '…';
    const note=value.forecast&&!value.complete?'*':'';
    if(value.loss||value.eps<0)return value.forecast?'预亏'+note:'亏损';
    if(!numeric(price)||price<=0||!numeric(value.eps)||value.eps<=0)return '—';
    const ratio=price/value.eps;
    const figure=ratio<.005?'<0.01':ratio>=10000?(ratio/10000).toFixed(2)+'万':ratio.toFixed(2);
    return (value.forecast?'≈':'')+figure+note;
  }
  function validate(data,t,feed,version,revision){
    if(!data||data.feed!==feed||data.id!==t.id||data.securityId!==t.securityId||
      !t.securityId||t.identityIssue||t.id!=='s:'+t.symbol||data.version!==version||
      (revision&&data.cloudRevision!==revision)||data.series?.symbol!==t.symbol||
      !Array.isArray(data.series.rows))throw Error('证券身份或批次不符');
    return data.series.rows;
  }

  function create(load){
    const trigger=document.getElementById('peSummary'),panel=document.getElementById('peDetails');
    const saved=new Map(), cells=Array.from(trigger.querySelectorAll('b'));
    let selection=null,timer;
    const eligible=t=>t&&['equity_candidate','other'].includes(t.category)&&
      t.securityId&&!t.identityIssue&&/^s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?$/.test(t.id);
    function hide(){
      if(panel.hidePopover&&panel.matches(':popover-open'))panel.hidePopover();
    }
    function reset(){
      selection=null;
      clearTimeout(timer);
      hide();
      trigger.hidden=true;
    }
    function detail(value,i){
      if(!value)return ['正在加载…'];
      if(!value.period)return [value.reason];
      const output=[value.period+' · '+value.source];
      if(value.loss)return output.concat(value.reason);
      if(value.forecast){
        output.push((value.complete?'未来 12 个月，按季末月份估算覆盖天数并加权':'* 仅有四个财季的合计预测，未覆盖完整未来 12 个月')+
          ' · 预计每股 '+amount(Number(value.eps.toFixed(4)))+' 美元');
        output.push(value.estimates.map(v=>v.month.slice(2).replace('-','/')+' '+amount(v.eps)).join('  ·  '));
      }else{
        const unit=value.equivalent?'等值股每股收益 ':'稀释每股收益 ';
        output.push((i?'财年 '+value.fiscal+' · ':'')+unit+amount(value.eps)+' 美元');
        if(value.split)output.push('已核对拆股日期，采用当前股数口径');
        if(value.series)output.push('四季分别为 '+value.series.map(amount).join('、'));
      }
      if(value.eps===0)output.push('每股收益为零，倍数无定义');
      return output;
    }
    function render(){
      if(!selection)return;
      const {t,price,stamp,values}=selection;
      const add=(parent,tag,content)=>{
        const el=document.createElement(tag);
        if(content!=null)el.textContent=content;
        parent.append(el);
        return el;
      };
      const body=document.getElementById('peBody');
      body.replaceChildren();
      document.getElementById('peTitle').textContent=t.symbol+' · 市盈率';
      add(body,'p',stamp+' · 未复权 '+amount(price)+' 美元');
      cells.forEach((cell,i)=>{
        const v=values[i],display=text(v,price),details=detail(v,i);
        cell.textContent=display;
        cell.parentElement.title=[labels[i]+' '+display,stamp,...details,'点击查看计算口径'].join('\n');
        cell.dataset.state=display==='—'||!v?'none':v.forecast?'forecast':'actual';
        const row=add(body,'section'),heading=add(row,'div');
        add(heading,'strong',labels[i]);
        add(heading,'b',display);
        for(const line of details)add(row,'p',line);
      });
      trigger.setAttribute('aria-busy',String(values.some(v=>!v)));
      trigger.setAttribute('aria-label','查看市盈率与计算口径，'+cells.map((c,i)=>labels[i]+' '+c.textContent).join('，'));
    }
    async function request(state,feed){
      const {t,version,revision}=state;
      const key=JSON.stringify([revision,version,t.id,t.securityId,feed]);
      let entry=saved.get(key);
      if(!entry||entry.expires<=Date.now()){
        const url='/api/valuation?id='+encodeURIComponent(t.id)+'&feed='+feed;
        const ttl=(feed==='reported'?21600:3600)*1000;
        entry={expires:Date.now()+ttl};
        entry.promise=load(url).then(data=>{
          const rows=validate(data,t,feed,version,revision);
          // Spend only the remaining lifetime of a server-cached result.
          if(Number.isSafeInteger(data.received)&&data.received>0)
            entry.expires=Math.min(entry.expires,data.received*1000+ttl);
          return rows;
        });
        saved.delete(key);
        if(saved.size>=128)saved.delete(saved.keys().next().value);
        saved.set(key,entry);
      }
      const forecast=feed==='forecast';
      try{
        const rows=await entry.promise;
        if(state!==selection)return;
        if(forecast)state.values[2]=estimate(rows,state.day);
        else [state.values[0],state.values[1]]=history(rows,t,state.day,state.ledger);
      }catch{
        entry.expires=Math.min(entry.expires,Date.now()+90000);
        if(state!==selection)return;
        if(forecast)state.values[2]=missing('暂无可核实的分析师季度预测');
        else [state.values[0],state.values[1]]=unavailable('暂未取得匹配的财报');
      }
      if(state===selection)render();
    }
    function install(t,version,revision,asof,conflict,ledger){
      if(!eligible(t)||t.previewRow||!ledger||!ledger.through||ledger.through<t.last||
          t.last!==asof||t.quoteDay!==asof||!numeric(t.close)||t.close<=0||conflict){
        reset();return;
      }
      clearTimeout(timer);
      trigger.hidden=false;
      const state=selection={t,version,revision,ledger,price:quotePrice(t.close),day:asof,
        stamp:asof+' 美东收盘',values:[null,null,null]};
      render();
      timer=setTimeout(()=>{
        if(selection!==state)return;
        request(state,'reported');
        request(state,'forecast');
      },135);
    }
    function current(t,point){
      const state=selection;
      if(!state||state.t!==t||!point||point.day<=t.quoteDay||!numeric(point.price)||point.price<=0)return;
      if(!Number.isSafeInteger(point.ts)||point.ts<state.ts||state.day>point.day||
        state.price===quotePrice(point.price)&&state.stamp===point.stamp)return;
      state.price=quotePrice(point.price);state.stamp=point.stamp;state.ts=point.ts;
      if(state.day!==point.day){
        state.day=point.day;
        request(state,'forecast');
        request(state,'reported');
      }
      render();
    }
    trigger.addEventListener('click',()=>{
      if(selection){
        request(selection,'reported');
        request(selection,'forecast');
      }
      const rect=trigger.getBoundingClientRect();
      const top=Math.max(6,Math.min(rect.bottom+9,window.innerHeight-350));
      panel.style.top=top+'px';
      panel.style.maxHeight=Math.max(120,window.innerHeight-top-10)+'px';
    });
    return {reset,install,current,hide};
  }
  return {history,estimate,text,validate,create};
})();
