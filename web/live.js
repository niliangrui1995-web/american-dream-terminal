'use strict';
// Private, in-memory overlay. Never mutate the published bars/catalog or account.
window.liveQuotes=(()=>{
  const model=window.marketSessions;
  const positive=x=>Number.isFinite(x)&&x>0&&x<1e10;
  // Keep the public capability check aligned with cloud/live.mjs. One
  // unsupported index would invalidate the entire live request.
  const liveIndices=new Set(('SPX DJI DJTA DJUA IXIC NBI NDX SOX RUA RUI RUT MID SP600 XSP '+
    'VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXIBM VXGS VXGOG VXAZN VXSMH '+
    'SPOTVOL COR1M COR3M COR6M COR1Y COR10D COR30D COR70D COR90D').split(' ').map(k=>'i:'+k));
  const supported=t=>!!t&&(model.usable(t)||(t.category==='index'&&liveIndices.has(t.id)));
  const clock=(s,ts)=>model.clock(Math.floor((ts-s.midnight)/60))+':'+String(ts%60).padStart(2,'0');
  function decimal(n){
    for(let places=2;places<=6;places++){
      const rounded=Number(n.toFixed(places));
      if(Math.fround(rounded)===n)return rounded;
    }
    return n;
  }
  function liveReference(t,day,q,today,isolated){
    const {prev}=q;
    if(!positive(isolated??t.close)||!positive(prev)||
        t.pendingAdjustments?.some(([d,kind])=>d===today&&kind==='split'))return null;
    // Price and change are separate float32 wire values. Their individual
    // rounding errors can survive the subtraction that yields the prior.
    const same=value=>positive(value)&&model.agree(prev,value)&&
      (Math.abs(value-prev)<=(q.source==='stream'?(q.price+Math.abs(q.price-prev)+value)*2**-24:0)||
       Math.fround(value)===prev);
    if(t.isolatedClose)return same(isolated)?isolated:null;
    if(!t.previewRow)return model.agree(prev,t.close)?t.close:null;
    // Yesterday's authenticated close is independent of the day before's
    // return. Require the same units today, including float32 wire prices.
    const row=t.previewRow,base=t.confirmed;
    if(!Array.isArray(row)||row[0]!==day||t.last!==day||row[4]!==t.close||
       base?.id!==t.id||base.identityIssue||base.securityId!==t.securityId||
       (t.category!=='index'&&(!t.securityId||!Number.isSafeInteger(row[5])||row[5]<=0)))return null;
    const move=t.previewMove;
    if(move?.feed==='Nasdaq'&&move.preciseClose&&same(move.exactClose))return move.exactClose;
    return same(t.close)?t.close:null;
  }
  function book(session,version,revision,lookup,disputed){
    const prices=new Map();
    function identity(packet,requested){
      if(!packet||packet.revision!==revision||packet.version!==version||
         packet.hours?.[0]!==session.day||packet.hours[1]!==session.open||packet.hours[2]!==session.close||
         !Array.isArray(packet.items)||packet.items.length>requested.length)return null;
      const ids=new Map();
      for(const row of packet.items){
        if(!Array.isArray(row)||row.length!==2)return null;
        const [id,sid]=row,t=lookup(id);
        if(!requested.includes(id)||ids.has(id)||!supported(t)||sid!==(t.securityId??null))return null;
        ids.set(id,sid);
      }
      return ids;
    }
    function add(tick,allowed,source,at){
      const id=tick?.id,t=lookup(id);
      if(!allowed?.has(id)||!supported(t)||!Number.isSafeInteger(at)||at<session.open||at>=session.close||
         !Number.isSafeInteger(tick.ts)||tick.ts<session.open||tick.ts>=session.close||tick.ts>at+2||
         !positive(tick.price)||typeof tick.delayed!=='boolean')return false;
      const securityId=t.securityId??null,saved=prices.get(id),{ts,range}=tick;
      if(allowed.get?.(id)!==securityId)return false;
      const old=saved?.securityId===securityId?saved:null;
      // A slower snapshot may supply today's session range, never rewind price.
      const older=old&&(old.ts>ts||old.ts===ts&&(old.source==='stream'&&source!=='stream'||
        (old.volume&&tick.volume&&tick.volume<old.volume)));
      const next=older?{...old}:{id,securityId,ts,source,price:decimal(tick.price),prev:positive(tick.prev)?tick.prev:null,
        delayed:tick.delayed,volume:old?.volume,volumeTime:old?.volumeTime,range:old?.range,rangeTime:old?.rangeTime};
      if(Number.isSafeInteger(tick.volume)&&tick.volume>0&&t.category!=='index'&&
          (ts>(next.volumeTime||0)||ts===next.volumeTime&&tick.volume>=next.volume)){
        next.volume=tick.volume;next.volumeTime=ts;
      }
      const freshRange=Array.isArray(range)&&range.length===3&&range.every(positive)&&ts>=(next.rangeTime||0)&&
         range[1]>=range[0]&&range[0]>=range[2];
      if(freshRange){
        next.range=range.map(decimal);next.rangeTime=ts;
      }
      // The first snapshot can arrive after several trades. Keep extrema
      // since the last authoritative range, even if price has since reversed.
      const reset=freshRange&&(!old||ts>old.ts);
      next.high=reset?next.price:Math.max(old?.high??next.price,next.price);
      next.low=reset?next.price:Math.min(old?.low??next.price,next.price);
      if(next.range){
        const [open,high,low]=next.range;
        next.range=[open,Math.max(high,next.high),Math.min(low,next.low)];
      }
      prices.set(id,next);
      return true;
    }
    function read(t,at,connected){
      const q=prices.get(t?.id);
      if(!q||q.securityId!==(t.securityId??null)||at<session.open||at>=session.close||q.ts>at+2)return null;
      const age=Math.max(0,at-q.ts),stamp=clock(session,q.ts);
      const live=connected&&q.source==='stream'&&age<=15&&!q.delayed;
      const label=q.delayed?'延迟'+Math.max(1,Math.floor(age/60))+'分':
        live?'实时':q.source==='snapshot'&&age<=20?'快照':'末次';
      const single=t.isolatedClose&&model.isolatedPrice?.(t,session.previous);
      const day=t.isolatedClose?(single?session.previous:null):t.quoteDay||(!t.pair?t.last:null);
      const ref=day===session.previous&&day>=(t.issueStart||'')&&day>=(t.first||'')&&
        !t.identityIssue&&!disputed(t,single?day:undefined)&&
        !(window.quoteView?.comparisonDay??window.quoteView?.priorDay)?.(t,day,session.day)?
        liveReference(t,day,q,session.day,single):null;
      const isolated=!!(ref&&single);
      const precise=ref&&!isolated&&ref!==t.close?t.previewMove.preciseClose:'';
      const pct=change(q.price,ref),source=q.source==='stream'?'推送':'快照';
      const title=[session.day+' 美东 '+stamp,'Yahoo Finance '+source,label,'未复权',
        precise?'较 '+day+' Nasdaq 精确收盘 '+precise:
          ref?(isolated?'较 '+day+' 单日收盘 ':t.previewRow?'较 '+day+' 预览收盘 ':'较前收 ')+price(ref):'缺少可比前收，暂不比较涨跌',
        q.rangeTime&&'开高低快照 '+clock(session,q.rangeTime),
        q.volumeTime&&'累计量 '+clock(session,q.volumeTime)].filter(Boolean).join(' · ');
      return {...q,ref,refDay:ref?day:null,isolated,precise,pct,label,live,stamp,title,day:session.day,m:(q.ts-session.midnight)/60};
    }
    return {add,read,identity,get:id=>prices.get(id)};
  }

  function create({lookup,disputed,indices,repaint,transition,refresh}){
    let dates=[],version,revision='',session,values,selected='',visible=[],ids=[],socket,request;
    let stopped=false,verifying=false,ready=false,drift=0,attempt=0,retry=0,lastFrame=0,lastTick=0;
    let nextRead=0,failures=0,timer,debounce,frame,picked=false,resuming=false;
    const checked=new Map(),received=new Set();
    const now=()=>Math.floor((Date.now()+drift)/1000);
    const awake=()=>!stopped&&!verifying&&!document.hidden&&navigator.onLine!==false;
    const paint=()=>{
      if(!frame)frame=setTimeout(()=>requestAnimationFrame(()=>{frame=0;repaint()}),120);
    };
    function disconnect(){
      const prior=socket;
      socket=null;ready=false;received.clear();
      if(prior)prior.close();
    }
    function cancel(){
      clearTimeout(debounce);
      disconnect();request?.abort();request=null;
      retry=nextRead=attempt=failures=0;
    }
    function lost(){
      stopped=true;cancel();values=null;
      if(window.dreamProfile)window.dreamProfile.close();else location.replace('/');
    }
    async function expired(){
      const profile=window.dreamProfile;
      if(!profile?.currentSession)return lost();
      if(stopped||verifying)return;
      // A socket uses its initial cookie, even after a fresh Google sign-in
      // in another tab. A replacement cookie must prove the same account.
      verifying=true;cancel();paint();
      try{
        const valid=await profile.currentSession();
        if(stopped||profile!==window.dreamProfile)return;
        if(!valid)return lost();
        verifying=false;resuming=true;tick();
      }catch{
        // A network outage alone cannot prove revocation. Stay disconnected.
        setTimeout(()=>{
          if(stopped||profile!==window.dreamProfile)return;
          verifying=false;
          expired();
        },15000);
      }
    }
    function stale(){
      cancel();values=null;session=null;revision='';
      transition(false);paint();refresh();
    }
    function accept(packet,requested){
      if(packet?.revision&&packet.revision!==revision){stale();return null}
      const allowed=values?.identity(packet,requested);
      if(!allowed?.size||!Number.isSafeInteger(packet.now)||packet.now<session.open||packet.now>=session.close)return null;
      drift=packet.now*1000-Date.now();
      return allowed;
    }
    function connect(){
      if(!awake()||!session||!ids.length||!window.WebSocket||socket||Date.now()<retry)return;
      const sub=ids;
      let ws,allowed;
      try{ws=new WebSocket('wss://'+location.host+'/api/live')}
      catch{retry=Date.now()+60000;return}
      socket=ws;lastFrame=lastTick=Date.now();
      ws.onopen=()=>{if(socket===ws)ws.send(JSON.stringify(sub))};
      ws.onmessage=event=>{
        if(ws!==socket||!awake())return;
        let message;
        try{message=JSON.parse(event.data)}catch{return ws.close()}
        lastFrame=Date.now();
        if(message?.type==='ready'&&!allowed){
          allowed=accept(message,sub);
          if(!allowed)return ws.close();
          ready=true;
        }else if(message?.type==='trade'&&allowed&&values.add(message.tick,allowed,'stream',message.now)){
          received.add(message.tick.id);
          lastTick=lastFrame;attempt=0;paint();
        }
      };
      ws.onerror=()=>{if(socket===ws)ws.close()};
      ws.onclose=event=>{
        if(socket!==ws)return;
        socket=null;ready=false;received.clear();
        if(event.code===4001)return expired();
        if(event.code===4009){refresh();retry=Date.now()+30000}
        else retry=Date.now()+Math.min(60000,1500*2**Math.min(6,attempt++))+Math.random()*600;
        paint();
      };
    }
    // Also covers indices with no push and seeds the first visible quotes.
    // Slow or silent rows rotate through bounded batches, newest trades win.
    async function snapshots(){
      const time=Date.now();
      if(!session||request||!ids.length||time<nextRead||!awake())return;
      const due=ids.filter(id=>{
        const q=values.get(id),elapsed=time-(checked.get(id)||0);
        if(!ready)return elapsed>=8000;
        if(id===selected&&elapsed>=40000)return true;
        return elapsed>=(q?.delayed?60000:15000)&&(!q||q.source!=='stream'||now()-q.ts>=12);
      });
      due.sort((a,b)=>Number(b===selected)-Number(a===selected)||(checked.get(a)||0)-(checked.get(b)||0));
      const batch=due.slice(0,6);
      if(!batch.length)return;
      for(const id of batch)checked.set(id,time);
      const controller=request=new AbortController();
      const timeout=setTimeout(()=>controller.abort(),8500);
      try{
        const reply=await fetch('/api/live',{method:'POST',credentials:'same-origin',cache:'no-store',
          signal:controller.signal,headers:{'Content-Type':'application/json','X-Atlas-Request':'live'},
          body:JSON.stringify(batch)});
        if(controller!==request)return;
        if(reply.status===401)return expired();
        if(reply.status===409)refresh();
        if(!reply.ok)throw Error('unavailable');
        const packet=await reply.json();
        if(request!==controller)return;
        const allowed=accept(packet,batch);
        if(!allowed||!Array.isArray(packet.ticks)||packet.ticks.length>batch.length)throw Error('identity');
        let valid=false;
        for(const tick of packet.ticks)if(values.add(tick,allowed,'snapshot',packet.now))valid=true;
        failures=valid?0:failures+1;
        paint();
      }catch{
        if(controller===request)failures++;
      }finally{
        clearTimeout(timeout);
        if(controller===request){
          request=null;nextRead=Date.now()+(failures?Math.min(90000,5000*2**Math.min(5,failures)):3500);
        }
      }
    }
    function subscribe(){
      clearTimeout(debounce);
      if(!awake()||!session||!values)return;
      const next=[...new Set([selected,...indices,...visible])].filter(id=>supported(lookup(id))).slice(0,32);
      if(next.length!==ids.length||next.some(id=>!ids.includes(id))){
        // Subscription membership follows the viewport. A sort still needs
        // the last timestamped prices of rows outside it for this session.
        cancel();ids=next;
      }
      if(selected&&picked){checked.delete(selected);nextRead=0;picked=false}
      connect();snapshots();paint();
    }
    function plan(){
      clearTimeout(debounce);
      if(awake()&&session)debounce=setTimeout(subscribe,150);
    }
    function tick(){
      clearTimeout(timer);
      if(stopped||!revision)return;
      if(!awake()){
        resuming=true;cancel();paint();
        if(!document.hidden)timer=setTimeout(tick,5000);
        return;
      }
      const at=now(),active=dates.find(s=>at>=s.open&&at<s.close);
      if(session!==active){
        cancel();ids=[];checked.clear();session=active;
        values=active?book(active,version,revision,lookup,disputed):null;
        transition(!!active);paint();
      }
      if(active){
        if(resuming){resuming=false;subscribe()}
        else if(!ids.length)plan();
        else{
          if(socket&&(Date.now()-lastFrame>(ready?35000:16000)||Date.now()-lastTick>75000)){
            disconnect();retry=Date.now()+3000;
          }
          connect();snapshots();
        }
        paint();
      }
      const until=(dates.find(d=>d.open>at)?.open||at+60)-at;
      timer=setTimeout(tick,active?1000:Math.min(60,Math.max(1,until))*1000);
    }
    function reset(hours,v,r){
      cancel();clearTimeout(timer);checked.clear();
      values=session=undefined;ids=[];visible=[];selected='';drift=0;version=v;revision=r;
      try{dates=model.calendar(hours)}catch{dates=[]}
      if(!revision||!dates.length){transition(false);return}
      tick();
      if(!session)transition(false);
    }
    document.addEventListener('visibilitychange',tick);
    window.addEventListener('offline',tick);
    window.addEventListener('online',tick);
    window.addEventListener('pagehide',()=>{stopped=true;cancel();clearTimeout(timer)});
    function status(){
      if(navigator.onLine===false)return '离线';
      if(!window.WebSocket)return '快照';
      if(ready)return '';
      if(failures>0||attempt>0)return '重连中';
      return '连接中';
    }
    return {reset,status,active:()=>!!session,
      quote(t,includeLast=false){
        if(!includeLast&&!ids.includes(t?.id))return null;
        return values?.read(t,now(),ready&&received.has(t?.id)&&awake())||null;
      },
      pick(id){if(selected!==id){selected=id;picked=true;plan()}},
      watch(list){visible=list;plan()}};
  }
  return {create,book,supported};
})();
