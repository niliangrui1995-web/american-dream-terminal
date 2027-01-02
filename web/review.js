'use strict';

// Comparisons are against the last exchange session's verified primary
// strategy. Screen filters only change which of those differences are shown.
const reviewGroups=new Map([['pass','今日入选'],['new','新增入选'],['kept','连续入选'],
  ['exit','今日退出'],['upgraded','新增双强']]);
function reviewPath(r){
  if(r?.status!=='pass')return 0;
  return (Number(r.hits.includes('MRGC'))+2*Number(r.hits.includes('SXHCG')))||4;
}
function reviewMatch(report,r,group){
  const path=reviewPath(r);
  if(group==='pass')return !!path;
  if(!report?.review?.comparable)return false;
  const prior=report.review.items[r.securityId]?.previousPath||r.previousPath||0;
  if(group==='new')return !!path&&!prior;
  if(group==='kept')return !!path&&!!prior;
  if(group==='exit')return !path&&!!prior;
  if(group==='upgraded')return path===3&&prior!==3;
  return false;
}
function reviewReason(report,r){
  if(r.departed&&r.leftFor==='belowMinimum')return '当日收盘市值低于股票池门槛，未参与本期排名和选股。';
  if(r.departed&&r.leftFor==='noCap')return '当日市值尚未核实，暂未纳入本期股票池。';
  if(r.departed&&r.leftFor==='history')return '同一证券可核实的上市历史不足一年，暂未纳入本期股票池。';
  if(r.departed)return '本期股票池已无该证券身份，未关联同代码的新证券。';
  if(r.status==='review')return '转入待核查 · '+(r.issues[0]||'当日数据待核验');
  if(r.status==='pass')return '';
  if(r.values.at(-1)===1&&r.marketCap!=null&&r.marketCap<report.meta.minMarketCap)return '市值低于入选门槛';
  const failed=[];
  const rules=report.meta.rules;
  for(const [name,children] of Object.entries(report.meta.branches)){
    if(r.values[rules.findIndex(rule=>rule.name===name)]!==0)continue;
    const child=children.map(id=>rules.findIndex(rule=>rule.name===id)).find(i=>i>=0&&r.values[i]===0);
    if(child!=null)failed.push(rules[child].label||rules[child].name);
  }
  return '技术条件未通过'+(failed.length?' · '+failed.join(' / '):'');
}
function reviewScores(report,row){
  const a=report.review?.items[row.securityId];
  if(!a)return '';
  const labels=[50,120,250];
  const columns=labels.map((period,i)=>{
    const value=row['rps'+period],prev=a.previousRps?.[i],rank=a.ranks?.[i],old=a.previousRanks?.[i];
    const delta=rank&&old?old-rank:null;
    const move=delta==null?'':delta>0?' ↑'+qty(delta):delta<0?' ↓'+qty(-delta):' 持平';
    const label=rank?'第 '+qty(rank)+move:'—';
    const score=prev==null||value==null?'':' · 较前一交易日 '+signed(value-prev/10,1);
    return '<div title="RPS '+period+score+'"><small>RPS '+period+'</small><b>'+price(value,1)+
      '</b><span>'+label+'</span></div>';
  });
  return '<div class="reviewScores" title="按全池当日可用 RPS 降序，同分并列。箭头为较前一交易日的名次变化。">'+columns.join('')+'</div>';
}
function reviewNote(report,row){
  const a=report.review?.items[row.securityId];
  if(!a||!report.review.comparable)return '';
  if(reviewMatch(report,row,'exit'))return '退出 · '+reviewReason(report,row);
  const changed=reviewMatch(report,row,'upgraded')?' · 新增双强':'';
  const note=a.previousPath?'连续入选 '+qty(a.streak)+' 个交易日':
    '新增入选'+(a.previousStatus==='review'?' · 上期待核查':!a.previousStatus?' · 上期不在池内':'');
  return note+changed;
}

function prepareReviewChart(){
  minutes?.leave();
  if(chart.cycle!=='day'){chart.changeCycle('day');syncScale();rememberScale()}
  if(priceMode!=='forward'){priceMode='forward';put('priceMode',priceMode)}
}

function createReview(){
  let batch=null,expanded=false,bySymbol=new Map(),progress,done=new Set(),displayed=null;
  const pane=$('reviewPane'),toggle=$('reviewToggle'),launch=$('resumePicks');
  const esc=escapeHTML;
  const rowOf=id=>bySymbol.get(id);
  const viewed=id=>done.has(rowOf(id)?.securityId);
  const eligible=id=>rowOf(id)?.status==='pass';
  function read(){
    progress=get('reviewProgress',null);
    done=new Set(sameReview(batch,progress)&&Array.isArray(progress.seen)?progress.seen:[]);
  }
  function mark(seen){
    const row=rowOf(selected);
    if(!batch||row?.status!=='pass'||chart.item?.id!==selected||!chart.rows.length||
       chart.item.securityId!==row.securityId||chart.rows.at(-1)[0]!==batch.day||
       chart.item.identityIssue||chart.conflictWarning)return;
    if(account)account.review(batch,selected,seen);
    else put('reviewProgress',advanceReview(progress,batch,row.securityId,seen));
    read();
    if(tab==='screen'){
      const list=$('instruments'),badge=list.querySelector('.listRow.selected .seenPick');
      if(badge)badge.hidden=!viewed(selected);
      else if(seen&&list.querySelector('.listRow.selected .pickCode'))drawList(false); // older row template
    }
  }
  function attachSignals(){
    const item=chart.item,points=new Map(),host=$('signalHint');
    const enabled=get('showSignals',true)!==false;
    $('signalCheck').checked=enabled;
    const row=rowOf(selected);
    if(batch&&row&&item?.id===selected&&item.securityId===row.securityId&&!item.identityIssue&&!row.identityIssue){
      const ledger=cache.get(selected)?.ledger;
      // Local archives travel with the screen. Cloud archives belong to the
      // current issue's action ledger and must never fill gaps in local data.
      const history=batch.review?.series?batch.review.series[row.securityId]:
        ledger?.securityId===row.securityId?ledger.reviewSignals:null;
      if(Array.isArray(history)){
        for(const point of history){
          if(!Array.isArray(point)||point.length!==6)continue;
          const [day,path,r50,r120,r250,at]=point;
          if(typeof day==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(day)&&day>=row.first&&
             day>=(row.continuityFrom||'')&&day<batch.day&&Number.isSafeInteger(at)&&at>0&&at<=batch.generated&&
             Number.isInteger(path)&&path>=1&&path<=4&&
             [r50,r120,r250].every(n=>n===null||Number.isInteger(n)&&n>=0&&n<=1000)){
            points.set(day,[path,r50,r120,r250,at,'archive']);
          }
        }
      }
      if(row.status==='pass'&&row.last===batch.day&&batch.preliminary===false&&batch.step===4&&
         batch.history?.membershipVerified&&batch.audit?.signature===batch.signature&&
         batch.audit?.day===batch.day&&!chart.conflictWarning){
        const scores=[50,120,250].map(n=>row['rps'+n]==null?null:Math.round(row['rps'+n]*10));
        const {generated,verifiedAt}=batch;
        const verified=Number.isSafeInteger(generated)&&generated>0&&Number.isSafeInteger(verifiedAt)&&
          verifiedAt>=generated&&Number.isFinite(new Date(verifiedAt*1000).getTime());
        points.set(batch.day,[reviewPath(row),...scores,verified?verifiedAt:generated,verified?'verified':'generated']);
      }
    }
    host.textContent=!batch?'等待选股核验':points.size?'同策略已归档 '+qty(points.size)+' 个入选日，初选不标记':
      '暂无可核验的正式信号，初选不标记';
    chart.signals=enabled?points:null;
    chart.legendKey='';chart.paintSoon();
  }
  function setReport(value){
    batch=value;
    bySymbol=new Map(value?.rows.map(row=>['s:'+row.symbol,row])||[]);
    displayed=null;
    if(!batch)expanded=false;
    read();attachSignals();render();
  }
  function ready(id){
    const row=rowOf(id);
    return !!row&&chart.item?.id===id&&chart.item.securityId===row.securityId&&
      chart.rows.length>0&&$('notice').hidden;
  }
  function setOpen(value){
    if(value&&!$('shade').hidden)showList(false);
    expanded=value;
    if(value&&ready(selected))mark(true);
    render();
  }
  function chartReady(){
    attachSignals();
    if(expanded&&ready(selected)&&!pane.hidden)mark(true);
    render();
  }
  function nextUnread(ids){
    const at=sameReview(batch,progress)?ids.findIndex(id=>rowOf(id)?.securityId===progress.current):-1;
    const ordered=at<0?ids:ids.slice(at+1).concat(ids.slice(0,at+1));
    return ordered.find(id=>!viewed(id))||ids[0];
  }
  function count(ids){
    return ids.reduce((n,id)=>n+Number(viewed(id)),0);
  }
  function text(ids){
    const n=count(ids);
    return (n===0?'开始复盘':n===ids.length?'重新查看':'继续复盘')+' · '+n+' / '+ids.length;
  }
  function render(){
    const picks=tab==='screen'&&batch?visibleIds.filter(eligible):[];
    launch.hidden=!picks.length;
    if(picks.length)launch.textContent=text(picks);
    const ids=screenSequence?.primary?screenSequence.ids:screenSequence?[]:picks;
    const row=rowOf(selected),index=ids.indexOf(selected);
    const valid=!!row&&index>=0&&(row.status==='pass'||reviewMatch(batch,row,'exit'));
    toggle.hidden=!valid;
    pane.hidden=!(expanded&&valid);
    toggle.setAttribute('aria-expanded',String(!pane.hidden));
    toggle.textContent=pane.hidden?'复盘':'收起复盘';
    if(pane.hidden)return;
    $('reviewPosition').textContent=(index+1)+' / '+ids.length;
    if(displayed!==row){
      showRow(row);
      displayed=row;
    }
    controls(ids,index);
  }
  function showRow(row){
    const a=batch.review?.items[row.securityId]||{};
    const path=reviewPath(row),label=['已退出','强势股','趋势股','双强股','入选'][path];
    const note=reviewNote(batch,row);
    const line=(name,val)=>'<div><span>'+name+'</span><b>'+val+'</b></div>';
    const cap=row.marketCap==null?'—':price(row.marketCap/1e8,2);
    const checks=Object.keys(batch.meta.branches).map(name=>{
      const i=batch.meta.rules.findIndex(rule=>rule.name===name);
      const score=row.values[i];
      const title=({MRGC:'强势股',SXHCG:'趋势股'})[name]||name;
      return line(esc(title)+'条件',score===1?'✓ 通过':score===0?'未通过':'待核查');
    }).join('');
    $('reviewBody').innerHTML='<div class="reviewDate">'+esc(batch.day)+' 美东 · 前复权 · '+
      (batch.preliminary?'初选':'正式名单')+'</div><div class="reviewIdentity"><b>'+esc(row.symbol)+
      '</b><span data-path="'+path+'">'+label+'</span></div>'+
      (note?'<p class="reviewNote">'+esc(note)+'</p>':'')+
      reviewScores(batch,row)+'<div class="reviewData">'+
      line('距 250 日最高价',a.highGap==null?'—':percent(a.highGap*100))+
      line('120 日最大回撤',a.drawdown==null?'—':price(a.drawdown*100,2)+'%')+
      line('市值 · 亿美元',cap)+'</div><div class="reviewData">'+checks+
      '</div><button id="reviewRules">查看完整依据 ↗</button>';
    $('reviewRules').onclick=()=>$('screenOpen').click();
    $('reviewBody').scrollTop=0;
  }
  function controls(ids,index){
    const passed=ids.filter(eligible),n=count(passed);
    $('reviewProgress').textContent=passed.length?'已看 '+n+' / '+passed.length+
      (account?' · '+({saving:'同步中',pending:'待同步',offline:'离线'}[account.status()]||'已同步'):' · 本机保存'):'按当前名单浏览';
    $('reviewBar').hidden=!passed.length;
    $('reviewBar').max=passed.length||1;$('reviewBar').value=n;
    $('reviewPin').textContent=watch.includes(selected)?'移出自选':'加入自选';
    $('reviewPin').disabled=!ready(selected);
    $('reviewSkip').disabled=!ready(selected)||!eligible(selected)||ids.length<2;
    $('reviewNext').disabled=ids.length<2;
    $('reviewNext').textContent=index===ids.length-1?'回到首只':'下一只';
  }
  $('signalCheck').onchange=()=>{put('showSignals',$('signalCheck').checked);attachSignals()};
  launch.onclick=()=>{
    const target=nextUnread(visibleIds.filter(eligible));
    if(!target)return;
    endScreenSequence();expanded=true;prepareReviewChart();
    select(target);
  };
  toggle.onclick=()=>setOpen(pane.hidden);
  $('reviewClose').onclick=()=>{setOpen(false);toggle.focus({preventScroll:true})};
  $('reviewPin').onclick=()=>addOrRemove(selected);
  $('reviewSkip').onclick=()=>{mark(false);browseSymbol(1)};
  $('reviewNext').onclick=()=>browseSymbol(1);
  return {setReport,render,chartReady,setOpen,viewed,nextUnread,text,attachSignals,
    restore(){read();if(tab==='screen')drawList();else render()},
    close(restoreFocus=false){
      if(pane.hidden)return false;
      setOpen(false);
      if(restoreFocus)toggle.focus({preventScroll:true});
      return true;
    }};
}
