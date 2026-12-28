'use strict';

// Wall clocks are independent of the trading date, chart and update schedule.
window.startWorldClocks=load=>{
  const el=id=>document.getElementById(id);
  const put=(id,text)=>{const node=el(id);if(node.textContent!==text)node.textContent=text};
  function zone(name){
    if(typeof name!=='string'||name.length>80||
        !/^(?:UTC|GMT|[A-Za-z]+(?:\/[A-Za-z0-9_+-]+){1,2})$/.test(name))return null;
    try{
      return {name,format:new Intl.DateTimeFormat('en-GB',{timeZone:name,hourCycle:'h23',
        year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'})};
    }catch{return null}
  }
  const beijing=zone('Asia/Shanghai'),ny=zone('America/New_York'),utc=zone('UTC');
  if(!beijing||!ny||!utc)return;
  const deviceZone=()=>zone(Intl.DateTimeFormat().resolvedOptions().timeZone)||utc;
  const pad=n=>String(n).padStart(2,'0');
  function reading(place,ms){
    const parts={};
    for(const {type,value} of place.format.formatToParts(ms))parts[type]=value;
    const {year,month,day,hour,minute,second}=parts;
    const date=year+'-'+month+'-'+day, time=hour+':'+minute+':'+second;
    // Use the offset at this instant. It can change while the page is open.
    const midnight=Date.UTC(year,month-1,day);
    const delta=Math.round((Date.UTC(year,month-1,day,hour,minute,second)-ms)/60000);
    const minutes=Math.abs(delta),h=Math.floor(minutes/60),m=minutes%60;
    const offset='UTC'+(minutes?(delta<0?'−':'+')+h+(m?':'+pad(m):''):'');
    const iso=date+'T'+time+(delta<0?'-':'+')+pad(h)+':'+pad(m);
    const weekday='周'+'日一二三四五六'[new Date(midnight).getUTCDay()];
    return {place,midnight,date,time,weekday,offset,iso};
  }
  const preference='atlas.clockLocation';
  let disabled=false;
  try{disabled=localStorage.getItem(preference)==='off'}catch{}
  const canLocate=!!navigator.geolocation?.getCurrentPosition&&typeof window.dreamTimeZoneAt==='function';
  let device=deviceZone(),ip=null,geo=null,permission=null,locating=false;
  let seconds,periodic,controller,generation=0;

  function paint(){
    const now=Date.now(),bj=reading(beijing,now),exchange=reading(ny,now),local=reading(geo||ip||device,now);
    function draw(id,item){
      const shift=(item.midnight-bj.midnight)/86400000;
      put(id+'Time',item.time);
      if(id!=='bj')put(id+'Shift',shift<0?'−1日':shift>0?'+1日':'');
      put(id+'Full',item.date+' '+item.weekday+'　'+item.time);
      el(id+'Full').dateTime=item.iso;
      put(id+'Zone',item.offset+' · '+item.place.name);
    }
    draw('ny',exchange);
    draw('bj',bj);
    draw('local',local);
    put('localOffset',local.offset);
    // The accessible description only changes once per minute or when the zone changes.
    const short=item=>item.date.slice(5)+' '+item.time.slice(0,5);
    const summary='纽约 '+short(exchange)+' · 北京 '+short(bj)+' · 所在地 '+short(local)+' '+local.offset;
    if(el('clockOpen').title!==summary){
      el('clockOpen').title=summary;
      put('clockSummary',summary);
    }
    el('clockOpen').hidden=false;
  }
  function tick(){
    if(document.hidden)return;
    paint();
    seconds=setTimeout(tick,1000-Date.now()%1000);
  }
  function showSource(){
    const usingGeo=canLocate&&!disabled&&(locating||geo||permission?.state==='granted');
    put('clockSource',geo?'所在地取自浏览器定位':ip?'所在地按 IP 推断':device===utc?'暂用协调世界时':'所在地取自设备时区');
    put('clockLocate',usingGeo?'停用定位':'使用定位');
    el('clockLocate').disabled=!canLocate;
    paint();
  }
  async function readIP(token){
    const request=controller=new AbortController();
    const timeout=setTimeout(()=>request.abort(),7000);
    let current=null;
    try{
      const result=await load('/api/timezone',{mode:'same-origin',credentials:'same-origin',
        redirect:'error',cache:'no-store',signal:request.signal});
      current=zone(result?.timeZone);
    }catch{}finally{clearTimeout(timeout)}
    if(token!==generation)return;
    ip=current;
    el('clockRefresh').removeAttribute('aria-busy');
    showSource();
  }
  async function locate(token,explicit){
    if(!canLocate)return;
    // Only a direct button press may open the browser's permission prompt.
    if(!explicit){
      let status=null;
      try{status=await navigator.permissions?.query({name:'geolocation'})}catch{}
      if(token!==generation)return;
      if(permission)permission.onchange=null;
      permission=status;
      if(status)status.onchange=()=>{
        if(!disabled&&!document.hidden&&(!locating||status.state!=='granted'))refresh();
      };
      if(disabled||status?.state!=='granted'){
        geo=null;
        if(!disabled&&status?.state==='denied')put('clockHint','要使用定位，请在浏览器的网站权限中允许访问位置。');
        showSource();
        return;
      }
    }
    locating=true;
    put('clockHint','正在确认所在地时区…');
    showSource();
    function finish(result,message){
      if(token!==generation)return;
      geo=result;
      locating=false;
      put('clockHint',result?'':message);
      showSource();
    }
    function failed(error){
      finish(null,error?.code===1?'未获定位权限，请在浏览器中允许访问位置。':'暂时无法取得位置，可稍后刷新时区。');
    }
    try{
      navigator.geolocation.getCurrentPosition(async position=>{
        if(token!==generation)return;
        let result=null;
        try{
          const {latitude,longitude}=position.coords;
          if(Number.isFinite(latitude)&&Math.abs(latitude)<=90&&Number.isFinite(longitude)&&Math.abs(longitude)<=180)
            result=zone(await window.dreamTimeZoneAt(latitude,longitude));
        }catch{}
        finish(result,'暂时无法识别该位置的时区。');
      },failed,{enableHighAccuracy:false,maximumAge:60000,timeout:10000});
    }catch{failed()}
  }
  function cancel(){
    generation++;
    controller?.abort();
    clearTimeout(periodic);
    locating=false;
  }
  function refresh(explicit=false){
    cancel();
    if(document.hidden)return;
    device=deviceZone();
    if(disabled)geo=null;
    put('clockHint',canLocate?'':'当前浏览器不支持定位。');
    el('clockRefresh').setAttribute('aria-busy','true');
    readIP(generation);
    locate(generation,explicit);
    showSource();
    periodic=setTimeout(refresh,5*60*1000);
  }
  el('clockRefresh').onclick=()=>refresh();
  el('clockLocate').onclick=()=>{
    disabled=!disabled&&!!(locating||geo||permission?.state==='granted');
    try{localStorage.setItem(preference,disabled?'off':'on')}catch{}
    refresh(!disabled);
  };
  window.addEventListener('storage',event=>{
    if(event.key!==preference)return;
    disabled=event.newValue==='off';
    refresh();
  });
  function pause(){
    cancel();
    clearTimeout(seconds);
    if(permission)permission.onchange=null;
    permission=ip=geo=null;
  }
  function resume(){
    clearTimeout(seconds);
    if(!document.hidden){tick();refresh()}
  }
  window.addEventListener('online',()=>refresh());
  window.addEventListener('pagehide',pause);
  window.addEventListener('pageshow',event=>{if(event.persisted)resume()});
  document.addEventListener('visibilitychange',()=>document.hidden?pause():resume());
  resume();
};
