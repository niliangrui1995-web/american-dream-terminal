'use strict';
const CHART_FONT='"Segoe UI","Microsoft YaHei UI","PingFang SC",Arial,sans-serif';
const MA_PERIODS=[5,10,20,60,120,200,250];
// Legend and menu markers can follow CSS directly. Canvas needs resolved colors.
const MA_COLORS=Object.fromEntries(MA_PERIODS.map(n=>[n,'var(--ma'+n+')']));
function plotColors(canvas){
  const style=getComputedStyle(canvas);
  return key=>style.getPropertyValue('--'+key)?.trim();
}
const VOLUME_PERIOD=20;
const VOLUME_COLOR=MA_COLORS[VOLUME_PERIOD];
const SIGNAL_NAMES=['','强势股','趋势股','双强股','正式入选'];
const signalDate=new Intl.DateTimeFormat('zh-CN',{timeZone:'America/New_York',
  year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
const DEFAULT_PRICE_SHARE=82,MIN_PRICE_SHARE=60;
function panelHeights(tickY,share){
  // Retain room for the volume legend and bars on short screens.
  const minVolume=Math.min(64,Math.round(tickY*.265));
  const max=Math.min(88,Math.floor((tickY-minVolume)*100/tickY));
  const percent=Math.max(MIN_PRICE_SHARE,Math.min(max,Number.isFinite(share)?Math.round(share):DEFAULT_PRICE_SHARE));
  return {split:Math.round(tickY*percent/100),percent,max};
}
const CYCLES={
  day:     {unit:'日',previous:'昨收',  code:'1D',span:6, min:1},
  week:    {unit:'周',previous:'上周收',code:'1W',span:36,min:3},
  month:   {unit:'月',previous:'上月收',code:'1M',span:60,min:6},
  quarter: {unit:'季',previous:'上季收',code:'1Q',span:60,min:12},
  year:    {unit:'年',previous:'上年收',code:'1Y',span:60,min:36},
};
const firstDate=row=>row[8]??row[0];
const quarterOf=day=>Math.ceil(Number(day.slice(5,7))/3);
const onlyClose=row=>row[6]?.endsWith('_eod');
// Check adjacent raw records before adjusting prices or skipping zero-volume days.
function unchangedCloses(item,source){
  if(item?.category==='index'||item?.identityIssue||!item?.securityId||
      !source?.rows||source.id!==item.id||source.securityId!==item.securityId)return null;
  const matches=new Map(),rows=source.rows;
  const traded=r=>!r[7]&&!onlyClose(r)&&Number.isFinite(r[5])&&r[5]>0&&
    Number.isFinite(r[1])&&Number.isFinite(r[2])&&Number.isFinite(r[3])&&r[3]>0&&
    r[3]<=r[1]&&r[1]<=r[2]&&r[3]<=r[4]&&r[4]<=r[2];
  for(let i=1;i<rows.length;i++){
    const r=rows[i],prev=rows[i-1];
    if(r[1]===r[4]&&r[2]===r[4]&&r[3]===r[4]&&r[4]===prev[4]&&
        prev[0]<r[0]&&prev[0]>=(item.issueStart||'')&&traded(r)&&traded(prev))
      matches.set(r[0],prev[0]);
  }
  return matches;
}
// Apply event factors to daily observations before aggregating or drawing MAs.
// Entries take effect at the indicated index, so they never affect that day's bar.
function adjustedDaily(original,ledger,mode){
  if(mode!=='source'&&mode!=='forward')throw Error('日线倍率只处理源行情或前复权');
  if(mode==='source'||!ledger?.events?.length)return original;
  const priceStep=new Float64Array(original.length).fill(1);
  const volStep=new Float64Array(original.length).fill(1);
  for(const [i,p,v] of ledger.events){
    if(!Number.isInteger(i)||i<1||i>=original.length||!Number.isFinite(p)||!Number.isFinite(v)||!(p>0&&v>0))throw Error('复权日期或倍率异常');
    priceStep[i-1]*=p;volStep[i-1]*=v;
  }
  let priceFactor=1,volFactor=1;
  for(let i=original.length-1;i>=0;i--){
    priceFactor*=priceStep[i];volFactor*=volStep[i];
    if(!Number.isFinite(priceFactor)||!Number.isFinite(volFactor)||priceFactor<=0||volFactor<=0)throw Error('复权超出可计算范围');
    priceStep[i]=priceFactor;volStep[i]=volFactor;
  }
  return original.map((bar,i)=>{
    const row=bar.slice(),factor=priceStep[i];
    for(let j=1;j<=4;j++)row[j]*=factor;
    if(row[5]!=null)row[5]*=volStep[i];
    return row;
  });
}
function periodKey(day,cycle){
  // Input dates already name US trading sessions. Use UTC only for calendar arithmetic.
  if(cycle==='week'){
    const d=new Date(day+'T00:00:00Z');
    d.setUTCDate(d.getUTCDate()-(d.getUTCDay()+6)%7);
    return d.toISOString().slice(0,10);
  }
  if(cycle==='month')return day.slice(0,7);
  if(cycle==='quarter')return day.slice(0,4)+' Q'+quarterOf(day);
  if(cycle==='year')return day.slice(0,4);
  return day;
}
function groupSessions(daily,cycle){
  if(cycle==='day')return daily;
  const result=[];
  let key,bar;
  // Keep the daily OHLCV layout, appending the first date and session count.
  // The date at index 0 is the last observed session, never a future period end.
  for(const row of daily){
    const next=periodKey(row[0],cycle);
    if(next!==key){
      key=next;
      bar=[...row.slice(0,8),row[0],1];
      result.push(bar);
      continue;
    }
    bar[0]=row[0];
    bar[2]=Math.max(bar[2],row[2]);
    bar[3]=Math.min(bar[3],row[3]);
    bar[4]=row[4];
    if(bar[5]!==null)bar[5]+=row[5];
    if(bar[6]!==row[6])bar[6]=onlyClose(bar)||onlyClose(row)?'mixed_eod':'mixed';
    bar[7]=bar[5]===null?bar[7]||row[7]:bar[5]===0;
    bar[9]++;
  }
  return result;
}
function cycleTitle(row,cycle){
  const date=row[0],year=date.slice(0,4);
  if(cycle==='week')return '周K';
  if(cycle==='month')return year+' 年 '+Number(date.slice(5,7))+' 月';
  if(cycle==='quarter')return year+' 年第 '+quarterOf(date)+' 季度';
  if(cycle==='year')return year+' 年';
  return date+'　'+['周日','周一','周二','周三','周四','周五','周六'][new Date(date).getUTCDay()];
}
function barDates(row){
  const start=firstDate(row),end=row[0];
  if(start===end)return start;
  return start+' 至 '+(start.slice(0,4)===end.slice(0,4)?end.slice(5):end);
}
const $=s=>document.getElementById(s);
const priceFormats=new Map();
function price(x, digits=x=>Math.abs(x)>=1||!x?2:Math.abs(x)>=.01?4:6) {
  if(x==null||!Number.isFinite(x)) return '—';
  const n=typeof digits==='function'?digits(x):digits;
  if(!priceFormats.has(n))priceFormats.set(n,new Intl.NumberFormat('en-US',{
    minimumFractionDigits:n,maximumFractionDigits:n
  }));
  return priceFormats.get(n).format(x);
}
const signed=(x,d=2)=>x==null?'—':(x>0?'+':'')+price(x,d);
const trend=x=>x>0?'up':x<0?'down':'flat';
// A verified decimal close may follow the same quote stored as float32.
// Require an exact round trip, not a blanket tolerance on small returns.
function priceChange(a,b,relative,decimalPair){
  const d=a-b;
  if(d===0)return 0;
  // Source prices use up to six decimals. Subtract exact integer units
  // first, so e.g. (0.827 - 0.800) / 0.800 is exactly 3.375% at display.
  // A finer or adjusted price must round-trip unchanged to use this path.
  const scale=1e6,x=Math.round(a*scale),y=Math.round(b*scale);
  const amount=(x-y)*(relative?100:1);
  const exact=Number.isSafeInteger(x)&&Number.isSafeInteger(y)&&Number.isSafeInteger(amount)&&
    x/scale===a&&y/scale===b;
  // Two authenticated decimal prices can coincide after float32 conversion.
  if(!(decimalPair&&exact)&&Math.abs(d)<.00005&&(
    Math.fround(a)===b&&Number(a.toFixed(a<1?6:4))===a||
    Math.fround(b)===a&&Number(b.toFixed(b<1?6:4))===b))return 0;
  if(exact)return amount/(relative?Math.abs(y):scale);
  return relative?d/Math.abs(b)*100:d;
}
const priceDelta=(a,b,decimalPair=false)=>priceChange(a,b,false,decimalPair);
const change=(c,p,decimalPair=false)=>p?priceChange(c,p,true,decimalPair):null;
const percent=v=>v==null?'—':v&&Math.abs(v)<.005?
  (Math.abs(v)<.00005?(v<0?'微跌':'微涨'):signed(v,4)+'%'):signed(v)+'%';
const volumeInWan=x=>Number.isFinite(x)&&x>=0?x/10000:null;
const smallVolume=new Intl.NumberFormat('en-US',{maximumFractionDigits:6});
function volume(x){
  const v=volumeInWan(x);
  if(v==null)return '—';
  if(v>0&&v<.000001)return '＜0.000001万';
  return (v<1?smallVolume.format(v):price(v,2))+'万';
}
function average(rows,col,n){
  return rows.map((r,i)=>{
    if(i<n-1)return null;
    // Very old reverse-split prices can exceed later prices by 15+ digits.
    // Sum this window alone so an expired price cannot corrupt a later MA.
    let sum=0;
    for(let j=i-n+1;j<=i;j++)sum+=rows[j][col];
    return sum/n;
  });
}
function niceStep(target) {
  let b=10**Math.floor(Math.log10(target));
  return [1,2,2.5,5,10].map(k=>k*b).find(x=>x>=target)||10*b;
}
// Keep fine price increments distinct even when a split or a long history
// puts a sub-dollar quote and much larger values in the same window.
function chartFormatter(range,slots){
  const precision=Math.max(2,Math.min(8,1-Math.floor(Math.log10(range/slots))));
  return x=>{
    if(!Number.isFinite(x))return '—';
    const a=Math.abs(x);
    if(a>=1e12||(a>0&&a<1e-7))return x.toExponential(4);
    const digits=Math.max(precision,a===0||a>=1?2:a>=.01?4:a>=.0001?6:8);
    return price(x,digits);
  };
}
function since(day,months){
  const d=new Date(day+'T12:00:00Z'), initial=d.getUTCDate();
  d.setUTCDate(1); d.setUTCMonth(d.getUTCMonth()-months);
  const end=new Date(+d);end.setUTCMonth(d.getUTCMonth()+1,0);
  d.setUTCDate(Math.min(initial,end.getUTCDate()));
  return d.toISOString().slice(0,10);
}
class DailyChart{
  constructor(prefs,scale={}){
    this.canvas=$('plot');this.ctx=this.canvas.getContext('2d');
    this.prefs=prefs;this.rows=[];this.dailyRows=[];
    this.cycle=Object.hasOwn(CYCLES,scale.cycle)?scale.cycle:'day';
    this.ranges={};
    for(const [key,settings] of Object.entries(CYCLES)){
      const n=scale.ranges?.[key];
      this.ranges[key]=[1,3,6,12,36,60,120].includes(n)&&n>=settings.min?n:settings.span;
    }
    this.months=this.ranges[this.cycle];
    this.pointer=null;this.contacts=new Map();this.frame=0;
    this.resize=new ResizeObserver(()=>this.paintSoon());
    this.resize.observe(this.canvas);
    this.bind();
  }
  install(item,dailyRows,source){
    if(!item||this.item?.securityId!==item.securityId)this.signals=null;
    this.marketMarker=null;
    this.item=item;this.dailyRows=dailyRows;this.legendKey='';
    this.cycle??='day';
    this.index=item?.category==='index';
    this.source=source;
    this.unchanged=unchangedCloses(item,source);
    // A missing first or last daily bar still belongs to its calendar period.
    this.priorPeriods=null;
    if(this.cycle!=='day'&&(item?.priorCloseDays?.length||item?.missingTradeDays?.length)){
      this.priorPeriods=new Map();
      const lookup=window.quoteView?.comparisonDay??window.quoteView?.priorDay;
      for(const dates of [item.priorCloseDays,item.missingTradeDays]){
        if(!Array.isArray(dates))continue;
        for(const day of dates){
          if(!lookup?.(item,day)||!Number.isFinite(Date.parse(day)))continue;
          const key=periodKey(day,this.cycle);
          if(day>(this.priorPeriods.get(key)||''))this.priorPeriods.set(key,day);
        }
      }
    }
    // Some archives repeat yesterday's price throughout halts. Keep those
    // source records for audit, never draw them as traded candles.
    const traded=!this.index&&dailyRows.some(r=>r[5]===0)?dailyRows.filter(r=>r[5]>0):dailyRows;
    this.omitted=dailyRows.length-traded.length;
    const rows=this.rows=groupSessions(traded,this.cycle);
    // Keep the existing bar-count averages, but don't join samples across
    // a known missing trade. Calendar gaps alone are not evidence.
    this.gapBreaks=null;
    if(item?.missingTradeDays?.length&&this.priorBound()){
      this.gapBreaks=new Set();
      for(let i=1;i<rows.length;i++){
        if(window.quoteView?.missingDay?.(item,rows[i-1][0],rows[i][0]))this.gapBreaks.add(i);
      }
    }
    this.geom=null;this.drag=null;this.contacts?.clear();
    if(!rows.length){
      this.start=this.n=0;this.defaultStart=0;this.pointer=null;
      this.lastLayout=null;
      $('chartDivider').hidden=true;
      this.ctx?.clearRect(0,0,this.canvas.width,this.canvas.height);
      for(const id of ['dateWindow','flags','maLegend','volLegend'])$(id).textContent='';
      $('hover').hidden=true;$('flags').title='';
      return;
    }
    this.ma={};
    for(const n of MA_PERIODS){
      let line;
      Object.defineProperty(this.ma,n,{enumerable:true,get:()=>line??=average(rows,4,n)});
    }
    this.volMA=this.index?[]:average(rows,5,VOLUME_PERIOD);
    this.range(this.months);
  }
  // A guide on the price axis only. Never add a partial bar, rescale a
  // backward-adjusted quote or place today's marker over an older viewport.
  markMarket(q,mode){
    const last=this.rows?.at(-1);
    const exact=this.item?.previewRow&&this.item.previewMove?.exactClose;
    let next=null;
    if(q&&this.item?.id===q.id&&last&&this.cycle==='day'&&
       (!q.refDay||q.refDay===last[0])&&
       (!this.item.previewRow||(q.refDay===last[0]&&this.item.previewRow[0]===last[0]&&
         this.item.previewRow[4]===last[4]&&(q.securityId??null)===(this.item.securityId??null)))&&
       (this.index||mode!=='backward')&&q.day>last[0]&&last[0]===(this.item.quoteDay||this.item.last)&&
       q.ref>0&&(priceDelta(last[4],q.ref)===0||q.precise&&q.ref===exact)&&Number.isFinite(q.price)&&q.price>0&&
       (q.live||q.label==='快照'||q.delayed)){
      next={price:q.price,kind:q.live?'盘中':q.delayed?'延迟':'快照',move:priceDelta(q.price,q.ref)};
    }
    if(this.marketMarker?.price===next?.price&&this.marketMarker?.kind===next?.kind&&
       this.marketMarker?.move===next?.move)return;
    this.marketMarker=next;
    this.paintSoon();
  }
  isPreviewBar(i){
    const day=this.rows[i][0];
    return !this.index&&!!this.item.previewRow&&
      (day===this.item.last||!!window.marketSessions?.previewDay?.(this.item,day));
  }
  dailyMove(i){
    const t=this.item,m=t.officialMove,r=this.rows[i];
    if(m&&this.cycle==='day'&&!this.index&&i===this.rows.length-1&&!t.previewRow&&
       !t.identityIssue&&!t.quoteGap&&m.securityId===t.securityId&&m.day===window.asof&&
       m.day===t.quoteDay&&m.day===r[0]&&m.close===r[4]&&r[5]>0&&m.source===r[6]&&
       this.priorSpan(i)===m.base)return m;
    return this.cycle==='day'&&!this.index&&t.previewMove&&t.pct!=null&&
      i===this.rows.length-1&&t.previewRow?.[0]===this.rows[i][0]&&
      t.last===this.rows[i][0]&&!this.priorSpan(i)?t.previewMove:null;
  }
  previousClose(i){
    const prior=this.rows[i-1]?.[4],bar=this.rows[i];
    if(this.isPreviewBar(i))return this.dailyMove(i)?.reference??null;
    // A fallback to raw candles cannot supply an adjusted period return.
    if(this.actionThrough!=null&&bar[0]>this.actionThrough)return null;
    if(this.priorSpan(i))return null;
    // Backward adjustment scales both prices, hiding their original float32
    // representation. Only reuse equality already checked against this pair.
    if(prior&&this.cycle==='day'&&i===this.rows.length-1&&this.item.pair&&
       this.item.quoteDay===bar[0]&&this.item.pct===0&&Math.abs(bar[4]/prior-1)<2**-23)return bar[4];
    return prior;
  }
  barDirection(i){
    const [,open,,,close]=this.rows[i];
    // A rounded flat candle can hide a move in either direction. Never
    // compare its rounded close to a more precise previous price.
    if(open===close&&this.item?.previewMove?.preciseClose&&this.dailyMove(i))return this.item.previewMove.amount;
    return priceDelta(close,open)||priceDelta(close,this.previousClose(i)??close);
  }
  changeCycle(next){
    if(!Object.hasOwn(CYCLES,next)||next===this.cycle)return false;
    this.cycle=next;
    this.months=this.ranges[next];
    // Do not aggregate a stock preview, even while select() is awaiting an
    // action ledger or a newer symbol has superseded the pending request.
    if(this.item?.previewRow&&!this.index&&next!=='day'){
      const base=this.item.confirmed;
      this.install(base,this.dailyRows.filter(r=>r[0]<=base.last),this.source);
    }else if(this.item)this.install(this.item,this.dailyRows,this.source);
    return true;
  }
  range(months){
    if(!this.rows.length)return;
    this.months=months;
    if(this.ranges)this.ranges[this.cycle]=months;
    const limit=since(this.rows.at(-1)[0],months);
    this.defaultStart=this.rows.findIndex(r=>r[0]>=limit);
    this.setWindow(this.defaultStart,this.rows.length-this.defaultStart);
  }
  setWindow(start,n,clear=true){
    const cap=this.rows.length;if(!cap)return;
    const minimum=Math.min(this.cycle==='day'?8:2,cap);
    this.n=Math.min(cap,Math.max(minimum,Math.round(n)));
    // Very short histories can contain fewer than eight bars within a calendar range.
    if(start===this.defaultStart && n===cap-start)this.n=n;
    this.start=Math.min(cap-this.n,Math.max(0,Math.round(start)));
    if(clear)this.pointer=null;
    const active=this.start===this.defaultStart&&this.start+this.n===cap;
    document.querySelectorAll('#ranges button').forEach(b=>{
      let on=active&&Number(b.dataset.months)===this.months;
      b.classList.toggle('on',on); b.setAttribute('aria-pressed',on);
    });
    $('rangeChoice').value=active?String(this.months):'';
    this.paintSoon();
  }
  paintSoon(){
    if(!this.frame)this.frame=requestAnimationFrame(()=>{this.frame=0;this.draw()});
  }
  zoom(factor,anchor=.65){
    if(!this.n)return;
    const minimum=Math.min(this.cycle==='day'?8:2,this.rows.length);
    const target=Math.round(this.n*factor);
    const next=target===this.n?this.n+Math.sign(factor-1):target;
    const n=Math.min(this.rows.length,Math.max(minimum,next));
    if(n===this.n)return;
    this.setWindow(this.start+anchor*(this.n-n),n);
  }
  bindDivider(){
    const divider=$('chartDivider');
    let drag=null;
    const change=percent=>{
      const layout=this.lastLayout;
      if(!layout||divider.hidden)return;
      this.prefs.priceShare=panelHeights(layout.H-28,percent).percent;
      this.pointer=null;
      this.paintSoon();
    };
    divider.onpointerdown=e=>{
      if(drag||!this.lastLayout||e.button!==0)return;
      divider.setPointerCapture(e.pointerId);
      drag={id:e.pointerId,y:e.clientY,split:this.lastLayout.split,previous:this.prefs.priceShare};
      divider.classList.add('dragging');
    };
    divider.onpointermove=e=>{
      if(drag?.id!==e.pointerId||!this.lastLayout)return;
      change((drag.split+e.clientY-drag.y)*100/(this.lastLayout.H-28));
    };
    divider.onpointerup=divider.onpointercancel=divider.onlostpointercapture=e=>{
      if(drag?.id!==e.pointerId)return;
      divider.classList.remove('dragging');
      if(e.type==='pointercancel'){this.prefs.priceShare=drag.previous;this.paintSoon()}
      else this.saveLayout?.();
      drag=null;
    };
    divider.ondblclick=()=>{this.prefs.priceShare=DEFAULT_PRICE_SHARE;this.paintSoon();this.saveLayout?.()};
    divider.onkeydown=e=>{
      if(!this.lastLayout||e.altKey||e.ctrlKey||e.metaKey)return;
      const {percent,max}=panelHeights(this.lastLayout.H-28,this.prefs.priceShare);
      const choices={ArrowUp:percent-1,ArrowDown:percent+1,Home:MIN_PRICE_SHARE,End:max,Enter:DEFAULT_PRICE_SHARE};
      if(!Object.hasOwn(choices,e.key)||e.shiftKey)return;
      e.preventDefault();e.stopPropagation();
      if(e.key==='Enter')divider.ondblclick();
      else{change(choices[e.key]);this.saveLayout?.()}
    };
  }
  bind(){
    this.bindDivider();
    window.addEventListener('dreamthemechange',()=>this.paintSoon());
    window.addEventListener('cta-prior-close',({detail})=>{
      this.priorCloseOnly=detail.ids.length?{...detail,ids:new Set(detail.ids)}:null;
      this.legendKey='';this.paintSoon();
    });
    const c=this.canvas;
    const point=e=>{const r=c.getBoundingClientRect();return {x:e.clientX-r.left,y:e.clientY-r.top}};
    const span=()=>{let [a,b]=[...this.contacts.values()];return Math.max(10,Math.abs(a.x-b.x))};
    c.addEventListener('wheel',e=>{
      if(!this.geom||e.ctrlKey||e.metaKey||(!e.deltaX&&!e.deltaY))return;
      e.preventDefault();
      const {left,right}=this.geom;
      const p=point(e);
      if(Math.abs(e.deltaX)>Math.abs(e.deltaY))this.setWindow(this.start+e.deltaX/this.geom.step,this.n);
      else this.zoom(e.deltaY>0?1.19:.84,Math.min(1,Math.max(0,(p.x-left)/(right-left))));
      this.pointer=p;this.paintSoon();
    },{passive:false});
    c.addEventListener('pointerdown',e=>{
      if(!this.geom||e.button!==0)return;
      c.setPointerCapture(e.pointerId);
      const p=point(e);this.contacts.set(e.pointerId,p);
      this.drag={...p,origin:this.start,n:this.n,moved:false};
      if(this.contacts.size===2)this.drag.span=span();
      this.pointer=p;this.paintSoon();
    });
    c.addEventListener('pointermove',e=>{
      if(!this.geom)return;
      const p=point(e);
      if(this.drag&&this.contacts.has(e.pointerId)){
        this.contacts.set(e.pointerId,p);
        if(this.contacts.size===2&&this.drag.span){
          const n=Math.round(this.drag.n*this.drag.span/span());
          this.setWindow(this.drag.origin+(this.drag.n-n)/2,n);this.drag.moved=true;return;
        }
        const dx=p.x-this.drag.x;
        if(this.drag.moved||Math.abs(dx)>5){
          this.drag.moved=true;c.style.cursor='grabbing';
          this.setWindow(this.drag.origin-dx/this.geom.step,this.n);return;
        }
      }
      this.pointer=p;this.paintSoon();
    });
    const release=e=>{
      this.contacts.delete(e.pointerId);
      if(this.drag?.moved||e.type==='pointercancel')this.pointer=null;
      if(!this.contacts.size){this.drag=null;c.style.cursor='';}
      else if(this.contacts.size===1){
        // Continue a pinch as a pan from the finger still on the canvas.
        this.drag={...this.contacts.values().next().value,origin:this.start,n:this.n,moved:true};
      }
      this.paintSoon();
    };
    c.addEventListener('pointerup',release);
    c.addEventListener('pointercancel',release);
    c.addEventListener('pointerleave',e=>{if(e.pointerType==='mouse'&&!this.drag){this.pointer=null;this.paintSoon()}});
    c.addEventListener('blur',()=>{this.pointer=null;this.paintSoon()});
    c.addEventListener('dblclick',()=>this.range(this.months));
    c.addEventListener('keydown',e=>{
      if(!this.geom)return;
      if(e.key==='Escape'){this.pointer=null;this.paintSoon();return}
      if(e.key==='End'||e.key==='Home'){e.preventDefault();this.setWindow(e.key==='End'?this.rows.length-this.n:0,this.n);return}
      if(['+','=','-'].includes(e.key)){this.zoom(e.key==='-'?1.2:.82);return}
      if(!['ArrowRight','ArrowLeft'].includes(e.key))return;
      e.preventDefault();
      const g=this.geom;
      let i=this.pointer?(this.pointer.index??this.hit(this.pointer.x)):this.start+this.n-1;
      i=Math.max(0,Math.min(this.rows.length-1,i+(e.key==='ArrowLeft'?-1:1)));
      if(i<this.start)this.setWindow(i,this.n);
      if(i>=this.start+this.n)this.setWindow(i-this.n+1,this.n);
      this.pointer={index:i,x:g.left+(i-this.start+.5)*g.step,y:null};
      this.paintSoon();
    });
    $('zoom').onclick=e=>{
      const b=e.target.closest('button'); if(!b)return;
      let z=Number(b.dataset.zoom);
      if(!z)this.setWindow(this.rows.length-this.n,this.n);
      else this.zoom(z>0?.8:1.25,this.start+this.n===this.rows.length?1:.5);
    }
  }
  hit(x){
    const g=this.geom;
    return this.start+Math.min(this.n-1,Math.max(0,Math.floor((x-g.left)/g.step)));
  }
  draw(){
    if(!this.rows.length)return;
    const c=this.canvas,ctx=this.ctx,r=c.getBoundingClientRect();
    const W=Math.round(r.width),H=Math.round(r.height);
    if(W<110||H<80){this.geom=this.lastLayout=null;$('chartDivider').hidden=true;return}
    const d=Math.min(3,window.devicePixelRatio||1);
    if(c.width!==Math.round(W*d)||c.height!==Math.round(H*d)){c.width=Math.round(W*d);c.height=Math.round(H*d)}
    ctx.setTransform(d,0,0,d,0,0);
    const ink=plotColors(c),bg=ink('plot'),axis=ink('axis'),up=ink('up'),down=ink('down');
    const grid=ink('grid'),divider=ink('divider'),cursorColor=ink('crosshair');
    const cursorBg=ink('cursor-bg'),cursorText=ink('cursor-text'),ma={};
    for(const period of MA_PERIODS)ma[period]=ink('ma'+period);
    ctx.fillStyle=bg;ctx.fillRect(0,0,W,H);
    const small=W<620,font=small?11:12;
    const face=(bold=false,size=font)=>(bold?'600 ':'')+size+'px '+CHART_FONT;
    const snap=v=>Math.round(v*d)/d;
    // Align stroke edges to device pixels even at fractional Windows scaling.
    function line(a,b,x,y,color,width=1,dash=[]){
      const pixels=Math.max(1,Math.round(width*d)),offset=(pixels%2)/2;
      const sharp=v=>(Math.round(v*d-offset)+offset)/d;
      ctx.lineWidth=pixels/d;ctx.strokeStyle=color;
      if(dash.length)ctx.setLineDash(dash);
      ctx.beginPath();ctx.moveTo(sharp(a),sharp(b));ctx.lineTo(sharp(x),sharp(y));ctx.stroke();
      if(dash.length)ctx.setLineDash([]);
    }
    function label(str,x,y,color=axis,align='left',bold=false,size=font){
      ctx.textAlign=align;ctx.textBaseline='middle';ctx.fillStyle=color;
      ctx.font=face(bold,size);ctx.fillText(str,snap(x),snap(y));
    }
    function chip(str,x,y,width,bg,fg){
      ctx.fillStyle=bg;ctx.beginPath();ctx.roundRect(snap(x),snap(y-10.5),width,21,3);ctx.fill();
      label(str,x+width/2,y,fg,'center',true);
    }
    const {rows,prefs,start,n,gapBreaks}=this,end=start+n-1;
    const enabled=MA_PERIODS.filter(p=>prefs.ma.includes(p));
    const hasVol=!this.index&&prefs.volume&&H>=200;
    const tickY=H-28,panels=panelHeights(tickY,prefs.priceShare),split=hasVol?panels.split:tickY;
    const dividerControl=$('chartDivider');
    if(dividerControl.hidden===hasVol)dividerControl.hidden=!hasVol;
    if(hasVol && (this.lastLayout?.H!==H || dividerControl.style.top!==split+'px')){
      dividerControl.style.top=split+'px';
      dividerControl.setAttribute('aria-valuemin',MIN_PRICE_SHARE);
      dividerControl.setAttribute('aria-valuemax',panels.max);
      dividerControl.setAttribute('aria-valuenow',panels.percent);
      dividerControl.setAttribute('aria-valuetext',panels.percent+'%');
    }
    const left=small?10:22;
    let hi=-Infinity,lo=Infinity,hiI=start,loI=start,vMax=0;
    for(let i=start;i<=end;i++){
      if(rows[i][2]>hi){hi=rows[i][2];hiI=i}
      if(rows[i][3]<lo){lo=rows[i][3];loI=i}
      vMax=Math.max(vMax,rows[i][5]||0,this.volMA[i]||0);
    }
    let highest=hi,lowest=lo;
    const mark=end===rows.length-1&&this.cycle==='day'?this.marketMarker:null;
    if(mark){highest=Math.max(highest,mark.price);lowest=Math.min(lowest,mark.price)}
    for(const p of enabled)for(let i=start;i<=end;i++){
      const a=this.ma[p][i];if(a!=null){highest=Math.max(highest,a);lowest=Math.min(lowest,a)}
    }
    const delta=highest-lowest||Math.abs(highest)*.04||.001;
    const fmt=chartFormatter(delta,Math.max(3,split/40));
    const last=rows[end],lastColor=mark?(mark.move>0?up:mark.move<0?down:axis):this.barDirection(end)>=0?up:down;
    const priceLabel=mark?mark.kind+' '+price(mark.price):fmt(last[4]);
    ctx.font=face(true);
    const samples=[fmt(highest),fmt(lowest),priceLabel];
    if(hasVol)samples.push(volume(vMax),volume(Math.min(vMax,9999)));
    const gutter=Math.min(Math.floor(W*.44),Math.max(small?57:72,...samples.map(s=>Math.ceil(ctx.measureText(s).width)+16)));
    const right=W-gutter,span=right-left;
    const step=span/(n<8?n:n+Math.max(.65,n*.027));
    this.geom={step,left,right};
    const x=i=>left+(i-start+.5)*step;
    const ptr=this.pointer;
    const cursor=!!ptr&&(ptr.index!=null||(ptr.x>=left-5&&ptr.x<=right&&ptr.y>=0&&ptr.y<tickY));
    const active=cursor?(ptr.index??this.hit(ptr.x)):end;
    const current=rows[active],cx=x(active);
    this.describe({active,enabled,hasVol,split,x:cx,H,W,right,cursor,fmt,mark});

    // Reserve the actual legend rows, including wrapped MAs on narrow charts.
    const legend=$('maLegend'),volLegend=$('volLegend');
    const legendEnd=enabled.length?(legend.offsetTop||6)+(legend.offsetHeight||20):0;
    const top=Math.min(split-40,Math.max(7,legendEnd+4));
    const signals=!this.index&&this.cycle==='day'&&this.signals?.size&&split>112&&
      rows.slice(start,end+1).some(row=>this.signals.has(row[0]));
    const bottom=split-(this.index?26:signals?17:1);
    const vBase=tickY-1,vTop=Math.min(vBase-12,split+(volLegend.offsetHeight||20)+7);
    const extremes=prefs.extremes&&n>6&&hi>lo&&bottom-top>135;
    const pad=Math.min((bottom-top)*.22,Math.max(extremes?21:13,(bottom-top)*.065));
    const height=bottom-top-2*pad,upper=highest===lowest?highest+delta/2:highest;
    const y=p=>top+pad+(upper-p)*height/delta;
    const atPrice=yy=>upper-(yy-top-pad)*delta/height;
    const vy=v=>vBase-(vBase-vTop)*v/(vMax||1);
    const lastY=y(mark?.price??last[4]),curY=cursor?(ptr.y??y(current[4])):null;
    const inPrice=cursor&&curY>=top&&curY<=bottom;
    const inVol=cursor&&hasVol&&curY>=vTop&&curY<=vBase;
    const cursorValue=inPrice?fmt(ptr.y==null?current[4]:atPrice(curY)):
      inVol?volume(vMax*(vBase-curY)/(vBase-vTop)):null;
    const cursorY=inVol?Math.min(tickY-11,curY):inPrice?Math.max(11,Math.min(split-11,curY)):null;
    const showLast=!inPrice||Math.abs(cursorY-lastY)>23;
    line(right,0,right,tickY,divider);line(0,tickY,W,tickY,divider);
    if(hasVol)line(0,split,W,split,divider);

    function tick(str,yy){
      if(prefs.grid)line(left,yy,right,yy,grid,.8);
      if(showLast&&Math.abs(yy-lastY)<20||cursorY!=null&&Math.abs(yy-cursorY)<20)return;
      label(str,W-10,yy,axis,'right');
    }
    const increment=niceStep(delta/Math.max(2,height/35));
    const firstTick=Math.ceil(atPrice(bottom-9)/increment-1e-8);
    for(let k=0;k<Math.ceil(H/30)+2;k++){
      const p=(firstTick+k)*increment,yy=y(p);
      if(yy<top+7)break;
      if(p>=0||lowest<0)tick(fmt(p),yy);
    }
    if(hasVol&&vMax>0){
      const vStep=niceStep(vMax/Math.max(1.8,(vBase-vTop)/33));
      for(let q=vStep;q<=vMax*1.00001;q+=vStep){
        const str=volume(q);
        tick(str,vy(q));
      }
    }
    // Keep the selected date clear of neighbouring ticks at both chart edges.
    const stamp=['day','week'].includes(this.cycle)?current[0]:periodKey(current[0],this.cycle);
    ctx.font=face(true);
    const stampWidth=Math.ceil(ctx.measureText(stamp).width)+20;
    const stampX=Math.max(2,Math.min(right-stampWidth-2,cx-stampWidth/2));
    const minDx=this.cycle==='year'?50:small?62:84;
    const month=day=>Number(day.slice(0,4))*12+Number(day.slice(5,7));
    const months=month(last[0])-month(rows[start][0]);
    const monthly=this.cycle==='day'&&months>4&&n>75;
    const stride=Math.max(1,Math.ceil(minDx/step));
    let prevX=-Infinity,prevYear='';
    ctx.font=face();
    for(let i=start;i<=end;i++){
      const day=rows[i][0],year=day.slice(0,4);
      if(monthly?i===start?Number(day.slice(8))>6:rows[i-1][0].slice(0,7)===day.slice(0,7):(i-start)%stride!==0)continue;
      if(x(i)-prevX<minDx)continue;
      const date=this.cycle==='day'||this.cycle==='week'
        ?months>12&&step<minDx/2?day.slice(0,7):prevYear&&year===prevYear?day.slice(5):day
        :periodKey(day,this.cycle);
      const half=ctx.measureText(date).width/2;
      const xx=Math.max(half+5,Math.min(right-half-5,x(i)));
      if(xx-prevX<minDx-6)continue;
      if(prefs.grid){
        line(x(i),top,x(i),bottom,grid,.8);
        if(hasVol)line(x(i),vTop,x(i),tickY,grid,.8);
      }
      if(!cursor||xx+half<stampX-5||xx-half>stampX+stampWidth+5)label(date,xx,H-14,axis,'center');
      prevX=xx;prevYear=year;
    }

    ctx.save();ctx.beginPath();ctx.rect(0,0,right,tickY);ctx.clip();
    function series(data,color,map,width){
      ctx.beginPath();ctx.lineWidth=width;ctx.lineJoin='round';ctx.strokeStyle=color;
      let ongoing=false;
      for(let i=start;i<=end;i++){
        if(data[i]==null){ongoing=false;continue}
        if(ongoing&&!gapBreaks?.has(i))ctx.lineTo(x(i),map(data[i]));else ctx.moveTo(x(i),map(data[i]));
        ongoing=true;
      }
      ctx.stroke();
    }
    // Candles and volume bars share their exact physical pixel boundaries.
    const bodyPx=Math.max(1,Math.round(Math.min(n<12?42:26,step*.7)*d));
    const wickPx=Math.min(bodyPx,Math.max(1,Math.round(d)));
    const bw=bodyPx/d;
    for(let i=start;i<=end;i++){
      const [,open,high,low,close,v]=rows[i],xx=x(i);
      const color=this.barDirection(i)>=0?up:down;
      const l=snap(xx-bw/2);
      ctx.fillStyle=color;
      if(hasVol&&v>0){
        const vy0=Math.min(snap(vy(v)),snap(vBase)-1/d);
        ctx.globalAlpha=cursor&&i===active ? .88 : .50;
        ctx.fillRect(l,vy0,bw,snap(vBase)-vy0);ctx.globalAlpha=1;
      }
      if(onlyClose(rows[i])){
        ctx.beginPath();ctx.fillStyle=ma[10];ctx.arc(xx,y(close),Math.min(3,Math.max(1,bw/3)),0,Math.PI*2);
        ctx.fill();continue;
      }
      const wickTop=snap(y(high)),bodyTop=snap(y(Math.max(open,close)));
      ctx.fillRect(snap(xx-wickPx/(2*d)),wickTop,wickPx/d,Math.max(1/d,snap(y(low))-wickTop));
      ctx.fillRect(l,bodyTop,bw,Math.max(1/d,snap(y(Math.min(open,close)))-bodyTop));
    }
    for(const p of enabled)series(this.ma[p],ma[p],y,1.45);
    if(hasVol)series(this.volMA,ma[VOLUME_PERIOD],vy,1.8);
    // A small rail below the price plot avoids concealing a wick or a label.
    // Positions always use the exact daily bar, never a neighbouring session.
    if(signals){
      const cy=split-10;
      for(let i=start;i<=end;i++){
        const signal=this.signals.get(rows[i][0]);
        if(!signal)continue;
        const kind=signal[0],xx=x(i),radius=cursor&&i===active?5:Math.max(.75,Math.min(3.5,step*.37));
        ctx.fillStyle=ink('signal'+kind)||axis;
        if(kind===2)ctx.fillRect(xx-radius,cy-radius,radius*2,radius*2);
        else{
          ctx.beginPath();
          if(kind===3){
            ctx.moveTo(xx,cy-radius*1.25);ctx.lineTo(xx+radius*1.18,cy);
            ctx.lineTo(xx,cy+radius*1.25);ctx.lineTo(xx-radius*1.18,cy);
          }else ctx.arc(xx,cy,radius,0,Math.PI*2);
          ctx.fill();
        }
      }
    }
    ctx.globalAlpha=.72;
    line(left,lastY,right,lastY,lastColor,.85,[4,4]);
    ctx.globalAlpha=1;
    if(extremes){
      const mark=(i,p,offset)=>{
        const xx=x(i),str=fmt(p);
        ctx.font=face(false,11);
        const need=ctx.measureText(str).width+25;
        const dir=xx+need<=right-5?1:-1;
        if(dir<0&&xx-need<2)return;
        const tx=xx+dir*17,ty=y(p)+offset;
        line(xx,y(p)+Math.sign(offset)*3,xx+dir*8,ty,axis,.85);
        line(xx+dir*8,ty,tx,ty,axis,.85);
        label(str,tx+dir*4,ty,ink('main'),dir===1?'left':'right',false,11);
      };
      mark(hiI,hi,-12);mark(loI,lo,12);
    }
    ctx.restore();
    if(showLast)chip(priceLabel,right+3,lastY,gutter-6,lastColor,bg);
    if(cursor){
      line(cx,top,cx,bottom,cursorColor,.85,[4,4]);
      if(hasVol)line(cx,vTop,cx,tickY,cursorColor,.85,[4,4]);
      chip(stamp,stampX,H-14,stampWidth,cursorBg,cursorText);
      if(cursorValue!=null){
        line(left,curY,right,curY,cursorColor,.85,[4,4]);
        chip(cursorValue,right+3,cursorY,gutter-6,cursorBg,cursorText);
      }
      const dot=(yy,color)=>{
        ctx.beginPath();ctx.arc(cx,yy,3.3,0,Math.PI*2);
        ctx.fillStyle=color;ctx.fill();ctx.lineWidth=1.3;ctx.strokeStyle=bg;ctx.stroke();
      };
      for(const p of enabled)if(this.ma[p][active]!=null)dot(y(this.ma[p][active]),ma[p]);
      if(hasVol&&this.volMA[active]!=null)dot(vy(this.volMA[active]),ma[VOLUME_PERIOD]);
    }
    this.lastLayout={W,H,d,right,split,top,vTop,close:fmt(last[4])};
  }

  priorBound(){
    const {item,source}=this;
    return !!(item?.securityId&&!this.index&&source?.securityId===item.securityId&&source.id===item.id);
  }
  // New catalogs retain per-issue dates. Older publications only carry the
  // current receipt, which can arrive before either its catalog or chart.
  hasPriorCloseOnly(day){
    const {item,source,priorCloseOnly:review}=this;
    if(!this.priorBound())return false;
    if(window.quoteView?.priorDay?.(item,day))return true;
    if(!review?.ids.has(item.id)||day!==review.day||
       day!==window.asof||day!==item.last||item.previewRow||item.identityIssue||
       source.version!==review.version||
       (source.cloudRevision||'')!==(review.revision||''))return false;
    if(typeof priorCloseOnly==='function')return priorCloseOnly(item,day);
    return !review.identityRevision||typeof identityRevision!=='undefined'&&identityRevision===review.identityRevision;
  }
  priorSpan(i){
    if(!this.item?.priorCloseDays?.length&&!this.item?.missingTradeDays?.length&&
       !this.priorCloseOnly?.ids.has(this.item?.id))return '';
    if(!this.priorBound())return '';
    const r=this.rows[i],day=r[0];
    if(this.hasPriorCloseOnly(day))return day;
    return this.priorPeriods?.get(periodKey(day,this.cycle))||
      (window.quoteView?.comparisonDay??window.quoteView?.priorDay)?.(this.item,this.rows[i-1]?.[0]||firstDate(r),day)||'';
  }
  laterPrior(i){
    if(i!==this.rows.length-1||!this.priorBound())return '';
    return (window.quoteView?.laterGap??window.quoteView?.laterPrior)?.(this.item,window.asof)||'';
  }
  dailyNote(i,displayedMove=null){
    const r=this.rows[i],held=this.priorSpan(i),later=this.laterPrior(i);
    const notes=[];
    const missing=held&&window.quoteView?.missingDay?.(this.item,held);
    if(held&&this.cycle!=='day'&&periodKey(held,this.cycle)!==periodKey(r[0],this.cycle)){
      const reason=missing?window.quoteView.gapText(this.item,held):held+' CTA 仅有前收';
      notes.push(reason+'，上期收盘待核，暂不比较涨跌');
    }else if(missing){
      // The legend and tooltip already show the move. Standalone titles need the full comparison.
      const move=displayedMove||this.item.officialMove&&this.dailyMove(i);
      notes.push(move?.official?(displayedMove?move.evidence:move.note):
        window.quoteView.gapText(this.item,held)+(this.cycle==='day'?'，暂不比较涨跌':'，本期价量不完整'));
    }else if(held===r[0])notes.push(this.cycle==='day'?'CTA 仅有前收，不能当作当日成交价':'本期含 CTA 仅前收的源日线，价格待核');
    else if(held)notes.push(held+' CTA 仅有前收，'+(this.cycle==='day'?'暂不比较涨跌':'本期价格待核'));
    if(later&&later!==held)notes.push(window.quoteView?.gapText?.(this.item,later)??later+' CTA 仅有前收，缺少该日 K 线');
    if(!this.index&&this.cycle==='day'){
      if(this.isPreviewBar(i)&&r[0]!==this.item.last)notes.push('收盘预览 · 源行情，暂不比较涨跌');
      const action=window.quoteView?.adjustmentNote?.(this.item,r[0]);
      if(action)notes.push(action);
      if(r[6]==='cta_nyse')notes.push('纽交所行情开盘价，CTA 综合高低收，全天成交量按整股显示');
      else if(!held&&i>0&&this.unchanged?.get(r[0])===this.rows[i-1][0])notes.push('源日线四价同前收，逐笔成交价可能不同');
    }
    return notes.join(' · ');
  }
  describe({active,enabled,hasVol,split,x,H,W,right=W-72,cursor,fmt,mark}){
    const r=this.rows[active],latest=active===this.rows.length-1;
    const unverified=this.item.identityIssue||latest&&this.cycle==='day'&&this.item.pair&&this.item.pct==null;
    const prev=unverified?null:this.previousClose(active);
    const move=this.dailyMove(active),pct=move?.pct??change(r[4],prev);
    const key=[this.item.id,this.cycle,this.start,this.n,active,enabled,split,W,H,hasVol,cursor,this.prefs.tooltip,!!mark].join('/');
    if(key===this.legendKey)return;
    this.legendKey=key;
    const end=this.rows[this.start+this.n-1][0];
    $('maLegend').innerHTML=enabled.map(n=>'<span style="color:'+MA_COLORS[n]+'"><i style="background:currentColor"></i>MA'+n+' <b>'+fmt(this.ma[n][active])+'</b></span>').join('');
    $('volLegend').hidden=!hasVol;$('volLegend').style.top=(split+4)+'px';
    const volumeDate=mark?r[0].slice(5).replace('-','/')+' ':'';
    $('volLegend').innerHTML=hasVol?'<span>'+volumeDate+'成交量 <b class="'+trend(this.barDirection(active))+'">'+volume(r[5])+'</b></span>'+
      '<span style="color:'+VOLUME_COLOR+'"><i style="background:currentColor"></i>MA'+VOLUME_PERIOD+' <b>'+volume(this.volMA[active])+'</b></span>':'';
    if(this.index){
      $('volLegend').hidden=false;
      $('volLegend').style.top=(split-26)+'px';
      $('volLegend').innerHTML='<span class="noVol">指数不提供成交量</span>';
    }
    const unit=CYCLES[this.cycle].unit;
    $('dateWindow').innerHTML=icon('calendar',14)+firstDate(this.rows[this.start])+' — '+end+'<span>·　'+this.n+' 根'+unit+'K</span>';
    const msg=[];
    const note=this.dailyNote(active,move);
    const comparison=move?(move.official?'独立前收 · ':'收盘预览 · ')+move.label:'';
    if(this.index&&this.rows.slice(this.start,this.start+this.n).some(onlyClose))msg.push('含仅收盘点位');
    if(!this.index&&this.conflictWarning)msg.push(this.conflictWarning);
    if(move)msg.push(comparison);
    else if(!this.index&&this.actionWarning)msg.push(this.actionWarning);
    const tip=$('hover');
    tip.hidden=!cursor||!this.prefs.tooltip;
    if(note&&tip.hidden&&(cursor||this.priorSpan(active)||this.laterPrior(active)||
        r[0]===this.item.last&&(r[0]===window.asof||r[6]==='cta_nyse')))msg.push(note);
    if(this.rows.at(-1)[0]<window.asof)msg.push('末日 '+this.rows.at(-1)[0]);
    if(this.omitted)msg.push('已略过 '+this.omitted+' 条零成交记录');
    else if(this.index&&this.rows.some(b=>b[7]))msg.push('部分收盘待复核');
    else if(this.item.count<100)msg.push('历史 '+this.item.count+' 日');
    const flags=$('flags');
    flags.title=flags.textContent=msg.join(' · ');
    flags.classList.toggle('warn',msg.some(s=>s!==comparison&&s!==move?.evidence&&!s.startsWith('收盘预览 · ')));
    if(!tip.hidden){
      const pair=(k,v,cls='')=>'<p><span>'+k+'</span><b class="'+cls+'">'+v+'</b></p>';
      const warning=onlyClose(r)?'仅收盘点位，缺完整四价':r[7]?(this.index?'收盘点位待复核':'零成交量记录'):
        this.cycle==='day'&&this.item.repairedZeroDay===r[0]?'零成交记录已订正 · 收盘价和股数已核对':
        r[6]==='tencent_otc'?'场外交易记录':'';
      const dates=this.cycle==='day'?'':'<time>'+barDates(r)+'</time>';
      const signal=!this.index&&this.cycle==='day'&&this.signals?.get(r[0]);
      const kind=signal?.[5],at=signal?.[4];
      const label=kind==='verified'?'核验于':kind==='generated'?'生成于':kind==='archive'?'档案时间':'';
      const stamp=label&&Number.isSafeInteger(at)&&at>0?new Date(at*1000):null;
      const time=stamp&&Number.isFinite(stamp.getTime())?'<time>'+label+' '+signalDate.format(stamp)+' 美东</time>':'';
      const signalInfo=Number.isInteger(signal?.[0])&&SIGNAL_NAMES[signal[0]]?'<div class="signalDetail" data-path="'+signal[0]+'">'+
        '<strong>'+SIGNAL_NAMES[signal[0]]+' · 终核</strong>'+
        [50,120,250].map((n,j)=>pair('RPS '+n,signal[j+1]==null?'—':price(signal[j+1]/10,1))).join('')+
        time+'</div>':'';
      const exact=move?.preciseClose;
      tip.innerHTML='<header>'+cycleTitle(r,this.cycle)+(dates?' · '+r[9]+' 个交易日':'')+dates+'</header>'+
        ['开盘','最高','最低',exact?'源收盘':'收盘'].map((k,i)=>pair(k,i<3&&onlyClose(r)?'—':fmt(r[i+1]),prev==null||exact?'':trend(priceDelta(r[i+1],prev)))).join('')+
        (move?pair(exact?'精确比较价':'上日比较价',move.value)+(exact?pair('精确收盘',exact,trend(move.amount)):'')+
          pair('涨跌额',move.net,trend(move.amount)):'')+
        pair('涨跌幅',percent(pct),trend(pct))+
        (this.index?'':pair('成交量',volume(r[5])))+
        (hasVol?pair('20'+unit+'均量',volume(this.volMA[active])):'')+
        (move?'<small>'+move.label+'</small>':'')+
        (warning?'<small>'+warning+'</small>':'')+(note?'<small>'+note+'</small>':'')+signalInfo;
      const margin=W<550?8:16;
      const onLeft=x>(right+margin)/2;
      const belowMA=($('maLegend').offsetHeight||20)+20;
      tip.style.top=Math.max(4,Math.min(belowMA,H-tip.offsetHeight-34))+'px';
      tip.style.left=onLeft?margin+'px':'auto';
      tip.style.right=onLeft?'auto':(W<550?margin:W-right+margin)+'px';
    }
  }
  save(){
    if(!this.rows.length)return;
    this.pointer=null;this.draw();
    if(!this.lastLayout)return;
    const {W,d,close}=this.lastLayout;
    const warning=$('flags').textContent,head=warning?88:68;
    const copy=document.createElement('canvas'),ctx=copy.getContext('2d');
    copy.width=this.canvas.width;copy.height=this.canvas.height+Math.round(head*d);
    const ink=plotColors(this.canvas);
    ctx.fillStyle=ink('plot');ctx.fillRect(0,0,copy.width,copy.height);
    ctx.drawImage(this.canvas,0,Math.round(head*d));
    ctx.scale(d,d);
    const end=this.rows[this.start+this.n-1];
    const cycle=CYCLES[this.cycle],symbol=this.item.symbol;
    const basis=this.index?'':$('basis').selectedOptions?.[0]?.textContent;
    ctx.fillStyle=ink('main');ctx.font='600 17px '+CHART_FONT;
    ctx.fillText(symbol+'   '+(this.item.short||'')+'   ·   '+cycle.unit+'K',20,25,W-120);
    ctx.textAlign='right';ctx.fillStyle=ink('ma10');ctx.fillText('美国梦',W-20,25);
    ctx.textAlign='left';ctx.font='13px '+CHART_FONT;ctx.fillStyle=ink('axis');
    ctx.fillText(firstDate(this.rows[this.start])+'  —  '+end[0]+'    收盘 '+close+
      (this.index?' 点':' USD')+(basis?'    '+basis:''),20,50,W-40);
    if(warning){ctx.fillStyle=ink('ma5');ctx.fillText(warning,20,71,W-40)}
    // Copy legend rows at their measured positions so wrapping matches the chart.
    const origin=this.canvas.getBoundingClientRect();
    ctx.textBaseline='middle';
    for(const id of ['maLegend','volLegend']){
      const legend=$(id);
      if(legend.hidden)continue;
      for(const span of legend.children){
        const box=span.getBoundingClientRect(),style=getComputedStyle(span);
        ctx.font=style.fontSize+' '+CHART_FONT;ctx.fillStyle=style.color;
        const x=box.left-origin.left,y=head+box.top-origin.top+box.height/2;
        const marker=span.querySelector('i')?.offsetWidth||0;
        if(marker)ctx.fillRect(x,y-1,marker,2);
        const indent=marker?marker+5:0;
        ctx.fillText(span.textContent,x+indent,y,box.width-indent);
      }
    }
    copy.toBlob(blob=>{
      if(!blob)return;
      const link=document.createElement('a');
      link.download=symbol+'_'+end[0]+'_'+cycle.code+'.png';link.href=URL.createObjectURL(blob);
      link.click();setTimeout(()=>URL.revokeObjectURL(link.href),30000);
    });
  }
}
