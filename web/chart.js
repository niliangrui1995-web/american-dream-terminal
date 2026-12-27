'use strict';
const MA_COLORS={5:'#efb453',10:'#739aff',20:'#cc8efc',60:'#53d4df',120:'#e692ba',200:'#c2d677',250:'#ecd7b4'};
const MA_PERIODS=[5,10,20,60,120,200,250];
const VOLUME_PERIOD=20;
const VOLUME_COLOR=MA_COLORS[VOLUME_PERIOD];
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
// Apply event factors to daily observations before aggregating or drawing MAs.
// Entries take effect at the indicated index, so they never affect that day's bar.
function adjustedDaily(original,ledger,mode){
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
  const anchor=mode==='backward'?priceStep[0]:1;
  return original.map((bar,i)=>{
    const row=bar.slice(),factor=priceStep[i]/anchor;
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
function price(x, digits=x=>Math.abs(x)>=1||!x?2:Math.abs(x)>=.01?4:6) {
  if(x==null||!Number.isFinite(x)) return '—';
  const n=typeof digits==='function'?digits(x):digits;
  return x.toLocaleString('en-US',{minimumFractionDigits:n,maximumFractionDigits:n});
}
const signed=(x,d=2)=>x==null?'—':(x>0?'+':'')+price(x,d);
const trend=x=>x>0?'up':x<0?'down':'flat';
const change=(c,p)=>p?(c-p)/Math.abs(p)*100:null;
const percent=v=>v==null?'—':signed(v)+'%';
function volume(x){
  return x==null?'—':x>=1e8?price(x/1e8,2)+'亿':x>=1e4?price(x/1e4,2)+'万':price(x,0);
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
  install(item,dailyRows){
    this.item=item;this.dailyRows=dailyRows;this.legendKey='';
    this.cycle??='day';
    this.index=item.category==='index';
    // Some archives repeat yesterday's price throughout halts. Keep those
    // source records for audit, never draw them as traded candles.
    const traded=!this.index&&dailyRows.some(r=>r[5]===0)?dailyRows.filter(r=>r[5]>0):dailyRows;
    this.omitted=dailyRows.length-traded.length;
    const rows=this.rows=groupSessions(traded,this.cycle);
    this.geom=null;this.drag=null;this.contacts?.clear();
    if(!rows.length){
      this.start=this.n=0;this.defaultStart=0;this.pointer=null;
      this.ctx?.clearRect(0,0,this.canvas.width,this.canvas.height);
      for(const id of ['dateWindow','flags','maLegend','volLegend'])$(id).textContent='';
      return;
    }
    this.ma={};
    for(const n of MA_PERIODS)this.ma[n]=average(rows,4,n);
    this.volMA=this.index?[]:average(rows,5,VOLUME_PERIOD);
    this.range(this.months);
  }
  changeCycle(next){
    if(!Object.hasOwn(CYCLES,next)||next===this.cycle)return false;
    this.cycle=next;
    this.months=this.ranges[next];
    if(this.item)this.install(this.item,this.dailyRows);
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
  bind(){
    const c=this.canvas;
    const point=e=>{const r=c.getBoundingClientRect();return {x:e.clientX-r.left,y:e.clientY-r.top}};
    const span=()=>{let [a,b]=[...this.contacts.values()];return Math.max(10,Math.abs(a.x-b.x))};
    c.addEventListener('wheel',e=>{
      if(!this.geom||e.ctrlKey||e.metaKey)return;
      e.preventDefault();
      const {left,right}=this.geom;
      if(Math.abs(e.deltaX)>Math.abs(e.deltaY))this.setWindow(this.start+e.deltaX/this.geom.step,this.n);
      else this.zoom(e.deltaY>0?1.19:.84,Math.min(1,Math.max(0,(point(e).x-left)/(right-left))));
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
      if(e.key==='End'||e.key==='Home'){this.setWindow(e.key==='End'?this.rows.length-this.n:0,this.n);return}
      if(['+','=','-'].includes(e.key)){this.zoom(e.key==='-'?1.2:.82);return}
      if(!['ArrowRight','ArrowLeft'].includes(e.key))return;
      e.preventDefault();
      const g=this.geom;
      let i=this.pointer?this.hit(this.pointer.x):this.start+this.n;
      i=Math.max(0,Math.min(this.rows.length-1,i+(e.key==='ArrowLeft'?-1:1)));
      if(i<this.start)this.setWindow(i,this.n);
      if(i>=this.start+this.n)this.setWindow(i-this.n+1,this.n);
      this.pointer={x:g.left+(i-this.start+.5)*g.step,y:null};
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
    if(W<20||H<60)return;
    const d=Math.min(3,window.devicePixelRatio||1);
    if(c.width!==Math.round(W*d)||c.height!==Math.round(H*d)){c.width=Math.round(W*d);c.height=Math.round(H*d)}
    ctx.setTransform(d,0,0,d,0,0);
    ctx.fillStyle='#0e1117';ctx.fillRect(0,0,W,H);
    const css=getComputedStyle(c),up=css.getPropertyValue('--up').trim(),down=css.getPropertyValue('--down').trim();
    const axis='#8d98ad',text='#cbd4e6',grid='#222733',divider='#292e3b';
    const small=W<620, font=small?11:12;
    const sharp=x=>(Math.round(x*d-.5)+.5)/d;
    function line(a,b,x,y,color,width=1,dash=[]){
      ctx.lineWidth=width;ctx.strokeStyle=color;ctx.setLineDash(dash);
      ctx.beginPath();ctx.moveTo(sharp(a),sharp(b));ctx.lineTo(sharp(x),sharp(y));ctx.stroke();ctx.setLineDash([]);
    }
    function label(str,x,y,color=axis,align='left',size=font,bold=false){
      ctx.textAlign=align;ctx.textBaseline='middle';ctx.fillStyle=color;
      ctx.font=(bold?'600 ':'')+size+'px "Segoe UI","Microsoft YaHei UI",Arial,sans-serif';ctx.fillText(str,x,y);
    }
    function chip(str,x,y,width,bg,fg){
      ctx.fillStyle=bg;ctx.beginPath();ctx.roundRect(x,y-11,width,22,3);ctx.fill();
      label(str,x+width/2,y,fg,'center',font,true);
    }
    const {rows,prefs,start,n}=this,end=start+n-1;
    const enabled=MA_PERIODS.filter(p=>prefs.ma.includes(p));
    const hasVol=!this.index&&prefs.volume&&H>=200;
    const tickY=H-29,split=hasVol?Math.round(tickY*.735):tickY;
    const top=H<310?31:40,bottom=split-15,vTop=split+(H>390?34:25),vBase=tickY-1;
    const left=small?10:22;
    let hi=-Infinity,lo=Infinity,hiI=start,loI=start,vMax=0,maxAbs=0;
    for(let i=start;i<=end;i++){
      if(rows[i][2]>hi){hi=rows[i][2];hiI=i}
      if(rows[i][3]<lo){lo=rows[i][3];loI=i}
      vMax=Math.max(vMax,rows[i][5]||0,this.volMA[i]||0);
    }
    let highest=hi,lowest=lo;
    for(const p of enabled)for(let i=start;i<=end;i++){
      const x=this.ma[p][i];if(x!=null){highest=Math.max(highest,x);lowest=Math.min(lowest,x)}
    }
    maxAbs=Math.max(Math.abs(highest),Math.abs(lowest));
    const delta=highest-lowest||Math.max(maxAbs*.04,.001);
    const band=highest===lowest?.5:.085;
    const max=highest+delta*band,min=lowest-delta*band;
    const increment=niceStep((max-min)/Math.max(4,(bottom-top)/36));
    const digits=Math.min(7,Math.max(maxAbs<.1?4:2,1-Math.floor(Math.log10(increment))));
    const fmt=x=>price(x,digits);
    ctx.font=font+'px "Segoe UI",Arial';
    const gutter=Math.max(small?57:73,Math.ceil(ctx.measureText(fmt(maxAbs)).width)+19);
    const right=W-gutter,span=right-left;
    const step=span/(n<8?n:n+Math.max(.65,n*.027));
    const x=i=>left+(i-start+.5)*step;
    const y=p=>top+(max-p)/(max-min)*(bottom-top);
    const vy=v=>vBase-(vBase-vTop)*v/(vMax||1);
    this.geom={step,left,right};
    const last=rows[end],lastY=y(last[4]);
    const lastColor=last[4]>=last[1]?up:down;
    const cursor=this.pointer&&this.pointer.x>=left-5&&this.pointer.x<=right&&(this.pointer.y==null||this.pointer.y<tickY);
    const active=cursor?this.hit(this.pointer.x):end;
    const current=rows[active];
    const curY=cursor?(this.pointer.y==null?y(current[4]):this.pointer.y):0;
    line(right,0,right,tickY,divider);line(0,tickY,W,tickY,divider);
    if(hasVol)line(0,split,W,split,divider);
    const drawAxis=(str,pos)=>{
      if(Math.abs(pos-lastY)>19)label(str,right+10,pos);
    };
    const firstTick=Math.ceil(min/increment-1e-8);
    for(let k=0;k<32;k++){
      let p=(firstTick+k)*increment;if(p>max)break;
      const yy=y(p);
      if(prefs.grid)line(0,yy,right,yy,grid,.9,[3,4]);
      drawAxis(fmt(Math.abs(p)<increment*.00001?0:p),yy);
    }
    if(hasVol&&vMax>0){
      const vStep=niceStep(vMax/Math.max(1.8,(vBase-vTop)/34));
      for(let q=vStep;q<=vMax*1.05;q+=vStep){
        const yy=vy(q);
        if(prefs.grid)line(0,yy,right,yy,grid,.9,[3,4]);
        label(q>=1e8?+(q/1e8).toFixed(2)+'亿':q>=1e4?+(q/1e4).toFixed(2)+'万':String(+q.toPrecision(3)),right+10,yy);
      }
    }
    const minDx=this.cycle==='year'?50:small?62:86;
    const months=Number(rows[end][0].slice(0,4))*12+Number(rows[end][0].slice(5,7))-Number(rows[start][0].slice(0,4))*12-Number(rows[start][0].slice(5,7));
    let prevX=-Infinity;
    const stride=Math.max(1,Math.ceil(minDx/step));
    for(let i=start;i<=end;i++){
      const day=rows[i][0],previous=rows[i-1]?.[0];
      const boundary=previous?.slice(0,7)!==day.slice(0,7);
      const monthly=this.cycle==='day'&&months>4&&n>75;
      if(monthly?!boundary&&i!==start:(i-start)%stride!==0)continue;
      if(x(i)-prevX<minDx||x(i)>right-18)continue;
      if(i===start&&monthly&&Number(day.slice(8))>6)continue;
      const date=this.cycle==='day'||this.cycle==='week'
        ?(months>12&&step<minDx/2?day.slice(0,7):day.slice(5))
        :periodKey(day,this.cycle);
      const xx=Math.max(x(i),date.length>5?33:24);
      if(prefs.grid)line(x(i),top,x(i),tickY,grid,.9,[3,4]);
      label(date,xx,H-14,axis,'center');prevX=x(i);
    }
    const bw=Math.min(n<12?42:26,Math.max(1/d,Math.floor(step*.72*d)/d));
    ctx.save();ctx.beginPath();ctx.rect(0,0,right,tickY);ctx.clip();
    function series(data,color,map,width){
      ctx.beginPath();ctx.lineWidth=width;ctx.lineJoin='round';ctx.strokeStyle=color;
      let ongoing=false;
      for(let i=start;i<=end;i++){
        if(data[i]==null){ongoing=false;continue}
        if(ongoing)ctx.lineTo(x(i),map(data[i]));else ctx.moveTo(x(i),map(data[i])); ongoing=true;
      }
      ctx.stroke();
    }
    for(let i=start;i<=end;i++){
      const [,open,high,low,close,v]=rows[i],xx=x(i);
      const color=close>open?up:close<open?down:(close>=(rows[i-1]?.[4]??close)?up:down);
      const l=Math.round((xx-bw/2)*d)/d;
      if(hasVol&&v>0){
        ctx.fillStyle=color;ctx.globalAlpha=.66;
        ctx.fillRect(l,vy(v),bw,Math.max(1,vBase-vy(v)));ctx.globalAlpha=1;
      }
      if(onlyClose(rows[i])){
        ctx.beginPath();ctx.fillStyle='#a0bcff';ctx.arc(xx,y(close),Math.min(3,Math.max(1,bw/3)),0,Math.PI*2);
        ctx.fill();continue;
      }
      line(xx,y(high),xx,y(low),color,step<2?.7:1);
      ctx.fillStyle=color;
      ctx.fillRect(l,y(Math.max(open,close)),bw,Math.max(1,Math.abs(y(open)-y(close))));
    }
    for(const p of enabled)series(this.ma[p],MA_COLORS[p],y,1.45);
    if(hasVol)series(this.volMA,VOLUME_COLOR,vy,1.6);
    if(prefs.extremes&&n>6&&hi>lo&&H>290){
      const mark=(i,p,offset)=>{
        let dir=x(i)>right*.7?-1:1;
        const tx=x(i)+dir*19, ty=y(p)+offset;
        line(x(i),y(p)+Math.sign(offset)*3,x(i)+dir*8,ty,'#97a0b6',1);
        line(x(i)+dir*8,ty,tx,ty,'#97a0b6',1);
        label(fmt(p),tx+dir*4,ty,text,dir===1?'left':'right',11);
      };
      mark(hiI,hi,-11);mark(loI,lo,11);
    }
    line(0,lastY,right,lastY,lastColor,.9,[4,4]);
    ctx.restore();
    chip(fmt(last[4]),right+1,lastY,gutter-2,lastColor,'#0b171e');
    if(cursor){
      const cx=x(active),color='#909caf';
      line(cx,0,cx,tickY,color,.9,[4,4]);
      line(0,curY,right,curY,color,.9,[4,4]);
      const stamp=['day','week'].includes(this.cycle)?current[0]:periodKey(current[0],this.cycle);
      chip(stamp,Math.min(right-90,Math.max(0,cx-45)),H-14,90,'#394256','#fff');
      if(curY>=top-10&&curY<split){
        chip(fmt(max-(curY-top)*(max-min)/(bottom-top)),right,curY,gutter,'#434e64','#fff');
      }else if(hasVol&&curY>vTop){
        chip(volume(Math.max(0,vMax*(vBase-curY)/(vBase-vTop))),right,curY,gutter,'#434e64','#fff');
      }
      for(const p of enabled)if(this.ma[p][active]!=null){
        ctx.beginPath();ctx.arc(cx,y(this.ma[p][active]),3,0,Math.PI*2);ctx.fillStyle=MA_COLORS[p];ctx.fill();
      }
      if(hasVol&&this.volMA[active]!=null){
        ctx.beginPath();ctx.arc(cx,vy(this.volMA[active]),3,0,Math.PI*2);ctx.fillStyle=VOLUME_COLOR;ctx.fill();
      }
    }
    this.describe({active,enabled,hasVol,split,x:x(active),H,W,cursor,fmt});
    this.lastLayout={W,H,d,right,split};
  }

  describe({active,enabled,hasVol,split,x,H,W,cursor,fmt}){
    const r=this.rows[active],prev=this.rows[active-1]?.[4];
    const pct=change(r[4],prev);
    const key=[this.item.id,this.cycle,this.start,this.n,active,enabled,split,W,hasVol,cursor,this.prefs.tooltip].join('/');
    if(key===this.legendKey)return;
    this.legendKey=key;
    const end=this.rows[this.start+this.n-1][0];
    $('maLegend').innerHTML=enabled.map(n=>'<span style="color:'+MA_COLORS[n]+'"><i style="background:currentColor"></i>MA'+n+' <b>'+fmt(this.ma[n][active])+'</b></span>').join('');
    $('volLegend').hidden=!hasVol;$('volLegend').style.top=(split+4)+'px';
    $('volLegend').innerHTML=hasVol?'<span>成交量 <b class="'+trend(r[4]-r[1])+'">'+volume(r[5])+'</b></span>'+
      '<span style="color:'+VOLUME_COLOR+'"><i style="background:currentColor"></i>MA'+VOLUME_PERIOD+' <b>'+volume(this.volMA[active])+'</b></span>':'';
    if(this.index){
      $('volLegend').hidden=false;
      $('volLegend').style.top=(split-26)+'px';
      $('volLegend').innerHTML='<span class="noVol">指数不提供成交量</span>';
    }
    const unit=CYCLES[this.cycle].unit;
    $('dateWindow').innerHTML=icon('calendar',14)+firstDate(this.rows[this.start])+' — '+end+'<span>·　'+this.n+' 根'+unit+'K</span>';
    const msg=[];
    if(this.index&&this.rows.slice(this.start,this.start+this.n).some(onlyClose))msg.push('含仅收盘点位');
    if(!this.index&&this.conflictWarning)msg.push(this.conflictWarning);
    if(!this.index&&this.actionWarning)msg.push(this.actionWarning);
    if(this.rows.at(-1)[0]<window.asof)msg.push('末日 '+this.rows.at(-1)[0]);
    if(this.omitted)msg.push('已略过 '+this.omitted+' 条零成交记录');
    else if(this.index&&this.rows.some(b=>b[7]))msg.push('部分收盘待复核');
    else if(this.item.count<100)msg.push('历史 '+this.item.count+' 日');
    const flags=$('flags');
    flags.textContent=msg.join(' · ');flags.classList.toggle('warn',!!msg.length);
    const tip=$('hover');
    tip.hidden=!cursor||!this.prefs.tooltip;
    if(!tip.hidden){
      const pair=(k,v,cls='')=>'<p><span>'+k+'</span><b class="'+cls+'">'+v+'</b></p>';
      const warning=onlyClose(r)?'仅收盘点位，缺完整四价':r[7]?(this.index?'收盘点位待复核':'零成交量记录'):r[6]==='tencent_otc'?'场外交易记录':'';
      const dates=this.cycle==='day'?'':'<time>'+barDates(r)+'</time>';
      tip.innerHTML='<header>'+cycleTitle(r,this.cycle)+(dates?' · '+r[9]+' 个交易日':'')+dates+'</header>'+
        ['开盘','最高','最低','收盘'].map((k,i)=>pair(k,i<3&&onlyClose(r)?'—':fmt(r[i+1]),prev==null?'':trend(r[i+1]-prev))).join('')+
        pair('涨跌幅',percent(pct),trend(pct))+
        (this.index?'':pair('成交量',price(r[5],0)))+
        (hasVol?pair('20'+unit+'均量',volume(this.volMA[active])):'')+
        (warning?'<small>'+warning+'</small>':'');
      tip.style.top=Math.max(4,Math.min(46,H-tip.offsetHeight-5))+'px';
      tip.style.left=x>W*.49?'14px':'auto';
      tip.style.right=x<=W*.49?(W<550?8:86)+'px':'auto';
    }
  }
  save(){
    if(!this.rows.length)return;
    this.pointer=null;this.draw();
    const {W,H,d,split}=this.lastLayout;
    const copy=document.createElement('canvas'),ctx=copy.getContext('2d');
    copy.width=this.canvas.width;copy.height=Math.round((H+68)*d);
    ctx.scale(d,d);ctx.fillStyle='#0e1117';ctx.fillRect(0,0,W,H+68);
    ctx.drawImage(this.canvas,0,68,W,H);
    const end=this.rows[this.start+this.n-1];
    ctx.fillStyle='#f0f4fa';ctx.font='600 17px "Segoe UI","Microsoft YaHei"';
    const cycle=CYCLES[this.cycle];
    ctx.fillText(this.item.symbol+'   '+(this.item.short||'')+'   ·   '+cycle.unit+'K',18,25,W-130);
    ctx.textAlign='right';ctx.fillStyle='#89a7ff';ctx.fillText('美国梦',W-20,25);
    ctx.textAlign='left';ctx.font='13px "Segoe UI","Microsoft YaHei"';ctx.fillStyle='#adb8cc';
    ctx.fillText(firstDate(this.rows[this.start])+'  —  '+end[0]+'    收盘 '+price(end[4])+(this.index?' 点':' USD'),18,50,W-24);
    const lines=(id,y)=>{
      if($(id).hidden)return;
      let x=18;
      for(const span of $(id).children){
        ctx.fillStyle=getComputedStyle(span).color;
        const str=span.textContent;
        ctx.fillText(str,x,y);x+=ctx.measureText(str).width+20;
      }
    };
    lines('maLegend',88); if(!this.index)lines('volLegend',split+87);
    copy.toBlob(blob=>{
      if(!blob)return;
      const link=document.createElement('a');
      link.download=this.item.symbol+'_'+end[0]+'_'+cycle.code+'.png';link.href=URL.createObjectURL(blob);
      link.click();setTimeout(()=>URL.revokeObjectURL(link.href),30000);
    });
  }
}
