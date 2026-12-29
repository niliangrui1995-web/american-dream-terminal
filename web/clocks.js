'use strict';

// Wall clocks are independent of the trading date, chart and update schedule.
(()=>{
  // Both pages run this script in the head, before displaying the first frame.
  const boot=document.currentScript?.dataset;
  const landing=boot?.login!==undefined;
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
  // Multi-zone countries and territories from IANA tzdb 2026f zone.tab.
  // Matching by timezone ID keeps the network response free of city and IP data.
  const groups=[
    'Antarctica/McMurdo Antarctica/Casey Antarctica/Davis Antarctica/DumontDUrville Antarctica/Mawson Antarctica/Palmer Antarctica/Rothera Antarctica/Syowa Antarctica/Troll Antarctica/Vostok', // AQ
    'America/Argentina/Buenos_Aires America/Argentina/Cordoba America/Argentina/Salta America/Argentina/Jujuy America/Argentina/Tucuman America/Argentina/Catamarca America/Argentina/La_Rioja America/Argentina/San_Juan America/Argentina/Mendoza America/Argentina/San_Luis America/Argentina/Rio_Gallegos America/Argentina/Ushuaia', // AR
    'Australia/Lord_Howe Antarctica/Macquarie Australia/Hobart Australia/Melbourne Australia/Sydney Australia/Broken_Hill Australia/Brisbane Australia/Lindeman Australia/Adelaide Australia/Darwin Australia/Perth Australia/Eucla', // AU
    'America/Noronha America/Belem America/Fortaleza America/Recife America/Araguaina America/Maceio America/Bahia America/Sao_Paulo America/Campo_Grande America/Cuiaba America/Santarem America/Porto_Velho America/Boa_Vista America/Manaus America/Eirunepe America/Rio_Branco', // BR
    'America/St_Johns America/Halifax America/Glace_Bay America/Moncton America/Goose_Bay America/Blanc-Sablon America/Toronto America/Iqaluit America/Atikokan America/Winnipeg America/Resolute America/Rankin_Inlet America/Regina America/Swift_Current America/Edmonton America/Cambridge_Bay America/Inuvik America/Vancouver America/Creston America/Dawson_Creek America/Fort_Nelson America/Whitehorse America/Dawson', // CA
    'Africa/Kinshasa Africa/Lubumbashi', // CD
    'America/Santiago America/Coyhaique America/Punta_Arenas Pacific/Easter', // CL
    'Asia/Shanghai Asia/Urumqi', // CN
    'Asia/Nicosia Asia/Famagusta', // CY
    'Europe/Berlin Europe/Busingen', // DE
    'America/Guayaquil Pacific/Galapagos', // EC
    'Europe/Madrid Africa/Ceuta Atlantic/Canary', // ES
    'Pacific/Chuuk Pacific/Pohnpei Pacific/Kosrae', // FM
    'America/Nuuk America/Danmarkshavn America/Scoresbysund America/Thule', // GL
    'Asia/Jakarta Asia/Pontianak Asia/Makassar Asia/Jayapura', // ID
    'Pacific/Tarawa Pacific/Kanton Pacific/Kiritimati', // KI
    'Asia/Almaty Asia/Qyzylorda Asia/Qostanay Asia/Aqtobe Asia/Aqtau Asia/Atyrau Asia/Oral', // KZ
    'Pacific/Majuro Pacific/Kwajalein', // MH
    'Asia/Ulaanbaatar Asia/Hovd', // MN
    'America/Mexico_City America/Cancun America/Merida America/Monterrey America/Matamoros America/Chihuahua America/Ciudad_Juarez America/Ojinaga America/Mazatlan America/Bahia_Banderas America/Hermosillo America/Tijuana', // MX
    'Asia/Kuala_Lumpur Asia/Kuching', // MY
    'Pacific/Auckland Pacific/Chatham', // NZ
    'Pacific/Tahiti Pacific/Marquesas Pacific/Gambier', // PF
    'Pacific/Port_Moresby Pacific/Bougainville', // PG
    'Asia/Gaza Asia/Hebron', // PS
    'Europe/Lisbon Atlantic/Madeira Atlantic/Azores', // PT
    'Europe/Kaliningrad Europe/Moscow Europe/Kirov Europe/Volgograd Europe/Astrakhan Europe/Saratov Europe/Ulyanovsk Europe/Samara Asia/Yekaterinburg Asia/Omsk Asia/Novosibirsk Asia/Barnaul Asia/Tomsk Asia/Novokuznetsk Asia/Krasnoyarsk Asia/Irkutsk Asia/Chita Asia/Yakutsk Asia/Khandyga Asia/Vladivostok Asia/Ust-Nera Asia/Magadan Asia/Sakhalin Asia/Srednekolymsk Asia/Kamchatka Asia/Anadyr', // RU
    'Europe/Simferopol Europe/Kyiv', // UA
    'Pacific/Midway Pacific/Wake', // UM
    'America/New_York America/Detroit America/Kentucky/Louisville America/Kentucky/Monticello America/Indiana/Indianapolis America/Indiana/Vincennes America/Indiana/Winamac America/Indiana/Marengo America/Indiana/Petersburg America/Indiana/Vevay America/Chicago America/Indiana/Tell_City America/Indiana/Knox America/Menominee America/North_Dakota/Center America/North_Dakota/New_Salem America/North_Dakota/Beulah America/Denver America/Boise America/Phoenix America/Los_Angeles America/Anchorage America/Juneau America/Sitka America/Metlakatla America/Yakutat America/Nome America/Adak Pacific/Honolulu', // US
    'Asia/Samarkand Asia/Tashkent', // UZ
  ].map(row=>row.split(' '));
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
  function reconcile(network,local){
    // An ISP can route through another time zone within the same country.
    // The device can disambiguate it, but a foreign home clock must not
    // override a new network unless its offset fits that country's rules.
    if(!network||local===utc||network.name===local.name)return null;
    const group=groups.find(names=>names.includes(network.name));
    if(!group)return null;
    const now=Date.now(),year=new Date(now).getUTCFullYear();
    if(reading(network,now).offset===reading(local,now).offset)return null;
    if(group.includes(local.name))return local;
    const instants=[now,Date.UTC(year,0,15),Date.UTC(year,6,15)];
    const offsets=instants.map(ms=>reading(local,ms).offset);
    const candidates=group.map(zone).filter(place=>place&&
      instants.every((ms,i)=>reading(place,ms).offset===offsets[i]));
    // Never assign a particular city when several zones are plausible.
    return candidates.length===1?candidates[0]:null;
  }
  function theme(local){
    const root=document.documentElement, hour=Number(local.time.slice(0,2));
    if(landing)root.dataset.localDay=local.date;
    const next=hour>=6&&hour<18?'light':'dark';
    if(root.dataset.theme===next)return;
    const previous=root.dataset.theme;
    root.dataset.theme=next;
    const meta=document.querySelector('meta[name="theme-color"]');
    if(meta)meta.content=next==='light'?'#f7f5f0':'#101318';
    if(previous)window.dispatchEvent(new Event('dreamthemechange'));
  }
  let device=deviceZone(),ip=zone(boot?.zone),adjusted=reconcile(ip,device);
  let localZone=adjusted||ip||device;
  theme(reading(localZone,Date.now()));
  // Use the displayed zone, but apply the rules on the date of each checkpoint.
  // A trip can change this zone even when the device stays on its home clock.
  if(!landing)window.dreamLocalDateTime=ms=>{
    const item=reading(localZone,ms);
    return item.date+' '+item.time.slice(0,5);
  };

  const suffix=!landing&&window.dreamProfile?.tag?'.'+window.dreamProfile.tag:'';
  const preference='atlas.clockLocation'+suffix;
  let disabled=false;
  if(!landing)try{
    const stored=localStorage.getItem(preference);
    disabled=stored==='off'||(stored==null&&window.dreamProfile?.legacyOwner&&localStorage.getItem('atlas.clockLocation')==='off');
  }catch{}
  const locationAPI=landing?null:navigator.geolocation;
  const canWatch=typeof locationAPI?.watchPosition==='function'&&typeof locationAPI.clearWatch==='function';
  let load,canLocate=false;
  let geo=null,permission=null,locating=false,first=true;
  let seconds,periodic,controller,generation=0;
  const promptKey='atlas.clockPermissionAsked'+suffix;
  let asked=false,watch=null,locationToken=0,fix=0,permissionQuery=0,allowed=false,declined=false;
  let priorPermission=null;
  if(!landing)try{asked=sessionStorage.getItem(promptKey)==='1'}catch{}
  function paint(){
    const now=Date.now(),bj=reading(beijing,now),exchange=reading(ny,now),local=reading(geo||adjusted||ip||device,now);
    const merged=local.offset===bj.offset;
    if(localZone.name!==local.place.name){
      localZone=local.place;
      if(!landing)window.dispatchEvent(new Event('dreamzonechange'));
    }
    theme(local);
    el('localClock').hidden=merged;
    function draw(id,item){
      const shift=(item.midnight-bj.midnight)/86400000;
      put(id+'Time',item.time);
      if(id!=='bj')put(id+'Shift',shift<0?'−1日':shift>0?'+1日':'');
      if(landing)return;
      put(id+'Full',item.date+' '+item.weekday+'　'+item.time);
      el(id+'Full').dateTime=item.iso;
      put(id+'Zone',item.offset+' · '+item.place.name);
    }
    draw('ny',exchange);
    draw('bj',bj);
    draw('local',local);
    if(landing){
      const [h,m]=exchange.time.split(':').map(Number);
      el('hour').setAttribute('transform','rotate('+(h*30+m/2)+' 10 10)');
      el('minute').setAttribute('transform','rotate('+m*6+' 10 10)');
    }else{
      el('localRow').hidden=merged;
      put('localOffset',local.offset);
    }
    // The accessible description only changes once per minute or when the zone changes.
    const short=item=>item.date.slice(5)+' '+item.time.slice(0,5);
    const summary='纽约 '+short(exchange)+' · 北京 '+short(bj)+
      (merged?'':' · 当地 '+short(local)+' '+local.offset);
    if(el('clockOpen').title!==summary){
      el('clockOpen').title=summary;
      if(!landing)put('clockSummary',summary);
    }
    el('clockOpen').hidden=false;
  }
  function tick(){
    if(document.hidden)return;
    paint();
    seconds=setTimeout(tick,1000-Date.now()%1000);
  }
  function showSource(){
    if(landing)return paint();
    const usingGeo=canLocate&&!disabled&&!declined&&(locating||geo||watch!==null||permission?.state==='granted');
    put('clockSource',geo?'已按定位自动识别时区':adjusted?'当地时间按设备和 IP 估算':
      ip?'当地时间按 IP 估算':device===utc?'暂用协调世界时':'当地时间取自设备时区');
    put('clockLocate',usingGeo?'停用定位':'使用定位');
    el('clockLocate').disabled=!canLocate;
    paint();
  }
  async function readIP(token){
    const request=controller=new AbortController();
    const timeout=setTimeout(()=>request.abort(),7000);
    let current=null;
    try{
      const options={mode:'same-origin',credentials:'same-origin',redirect:'error',cache:'no-store',signal:request.signal};
      if(landing){
        // Check the network without sending cookies or creating a new login challenge.
        const reply=await fetch('/login',{...options,method:'HEAD',credentials:'omit'});
        if(reply.ok)current=zone(reply.headers.get('X-Dream-Time-Zone'));
      }else current=zone((await load('/api/timezone',options))?.timeZone);
    }catch{}finally{clearTimeout(timeout)}
    if(token!==generation)return;
    ip=current;
    adjusted=reconcile(ip,device);
    if(!landing)el('clockRefresh').removeAttribute('aria-busy');
    showSource();
  }
  function stopLocation(){
    locationToken++;
    if(watch!==null){
      try{locationAPI.clearWatch(watch)}catch{}
      watch=null;
    }
    locating=false;
    geo=null;
  }
  function startLocation(explicit=false){
    if(disabled||document.hidden||!canLocate||watch!==null||locating)return;
    if(explicit)declined=false;
    const granted=permission?permission.state==='granted':allowed;
    if(!explicit&&(declined||!granted&&(asked||permission?.state==='denied'))){
      put('clockHint',permission?.state==='denied'?'请在浏览器的网站权限中允许访问位置。':
        '未获定位权限。点「使用定位」后可自动跟随位置。');
      showSource();
      return;
    }
    if(!asked){
      asked=true;
      try{sessionStorage.setItem(promptKey,'1')}catch{}
    }
    const token=++locationToken;
    let lastTimestamp=-Infinity;
    locating=true;
    put('clockHint',granted?'正在确认当地时区…':'允许浏览器访问位置后，时区会随移动自动更新。');
    showSource();
    function finish(result,message,seq){
      if(token!==locationToken||seq!==fix||document.hidden||disabled)return;
      geo=result;
      locating=false;
      put('clockHint',result?'':message);
      showSource();
    }
    function failed(error){
      if(token!==locationToken)return;
      if(error?.code===1){
        allowed=false;
        declined=true;
        stopLocation();
        put('clockHint','未获定位权限，请在浏览器中允许访问位置。');
        showSource();
      }else finish(null,'暂时无法定位，将自动重试。',++fix);
    }
    async function moved(position){
      if(token!==locationToken||document.hidden||disabled)return;
      if(Number.isFinite(position?.timestamp)&&position.timestamp<lastTimestamp)return;
      const seq=++fix;
      let result=null;
      try{
        const {latitude,longitude,accuracy}=position.coords;
        const age=Date.now()-position.timestamp;
        if(Number.isFinite(latitude)&&Math.abs(latitude)<=90&&Number.isFinite(longitude)&&
           Math.abs(longitude)<=180&&Number.isFinite(accuracy)&&accuracy>0&&accuracy<=100000&&
           Number.isFinite(age)&&age>=-1000&&age<=60000){
          lastTimestamp=position.timestamp;
          allowed=true;
          result=zone(await window.dreamTimeZoneAt(latitude,longitude,accuracy));
        }
      }catch{}
      finish(result,'定位精度不足或时区边界不明确，将自动重试。',seq);
    }
    const options={enableHighAccuracy:true,maximumAge:30000,timeout:15000};
    try{
      if(canWatch){
        const id=locationAPI.watchPosition(moved,failed,options);
        if(token!==locationToken)locationAPI.clearWatch(id);
        else if(id>0)watch=id;
        else failed();
      }else locationAPI.getCurrentPosition(moved,failed,options);
    }catch{failed()}
  }
  function permissionChanged(){
    if(!permission||disabled||document.hidden)return;
    priorPermission=permission.state;
    allowed=permission.state==='granted';
    declined=!allowed;
    if(!allowed)stopLocation();
    startLocation();
  }
  async function locate(explicit){
    if(!canLocate||disabled||document.hidden)return;
    const token=++permissionQuery;
    // Keep explicit retries in the user's click for gesture-gated browsers.
    if(explicit)startLocation(true);
    let status=null;
    try{status=await navigator.permissions?.query({name:'geolocation'})}catch{}
    if(token!==permissionQuery||disabled||document.hidden)return;
    if(permission)permission.onchange=null;
    permission=status;
    if(status){
      if(status.state==='granted'&&priorPermission!=='granted')declined=false;
      priorPermission=status.state;
      status.onchange=permissionChanged;
    }
    if(status?.state==='denied'||status?.state==='prompt'&&geo){
      allowed=false;
      stopLocation();
    }
    if(!explicit||status?.state==='denied')startLocation();
  }
  function cancel(){
    generation++;
    controller?.abort();
    clearTimeout(periodic);
  }
  function refresh(explicit=false,retry=false){
    cancel();
    if(document.hidden)return;
    device=deviceZone();
    adjusted=reconcile(ip,device);
    if(!landing){
      if(disabled||retry||watch!==null&&!geo&&!locating)stopLocation();
      if(disabled||!canLocate)put('clockHint',canLocate?'已停用定位。':'当前浏览器不支持定位。');
      el('clockRefresh').setAttribute('aria-busy','true');
      locate(explicit);
    }
    if(!first||!ip)readIP(generation);
    first=false;
    showSource();
    periodic=setTimeout(refresh,5*60*1000);
  }
  function pause(){
    cancel();
    permissionQuery++;
    stopLocation();
    clearTimeout(seconds);
    if(permission)permission.onchange=null;
    permission=ip=adjusted=geo=null;
  }
  function resume(){
    clearTimeout(seconds);
    if(!document.hidden){tick();refresh()}
  }
  function start(loader){
    // Only the terminal can request location. Its deferred map script has
    // finished loading by the time the terminal calls startWorldClocks.
    load=loader;
    canLocate=(canWatch||typeof locationAPI?.getCurrentPosition==='function')&&
      typeof window.dreamTimeZoneAt==='function';
    if(!landing){
      el('clockRefresh').onclick=()=>refresh(false,true);
      el('clockLocate').onclick=()=>{
        disabled=!disabled&&!declined&&!!(locating||geo||watch!==null||permission?.state==='granted');
        try{localStorage.setItem(preference,disabled?'off':'on')}catch{}
        refresh(!disabled);
      };
      window.addEventListener('storage',event=>{
        if(event.key!==preference)return;
        disabled=event.newValue==='off';
        refresh();
      });
    }
    window.addEventListener('online',()=>refresh());
    window.addEventListener('pagehide',pause);
    window.addEventListener('pageshow',event=>{if(event.persisted)resume()});
    document.addEventListener('visibilitychange',()=>document.hidden?pause():resume());
    resume();
  }
  if(landing)document.addEventListener('DOMContentLoaded',()=>start(),{once:true});
  else window.startWorldClocks=start;
})();
