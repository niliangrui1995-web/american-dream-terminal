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
  const preference='atlas.clockLocation';
  let disabled=false;
  try{disabled=localStorage.getItem(preference)==='off'}catch{}
  const canLocate=!!navigator.geolocation?.getCurrentPosition&&typeof window.dreamTimeZoneAt==='function';
  let device=deviceZone(),ip=null,adjusted=null,geo=null,permission=null,locating=false;
  let seconds,periodic,controller,generation=0;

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
  function paint(){
    const now=Date.now(),bj=reading(beijing,now),exchange=reading(ny,now),local=reading(geo||adjusted||ip||device,now);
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
    const summary='纽约 '+short(exchange)+' · 北京 '+short(bj)+' · 当地 '+short(local)+' '+local.offset;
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
    put('clockSource',geo?'当地时间取自浏览器定位':adjusted?'当地时间已按设备和 IP 校正':
      ip?'当地时间按 IP 推断':device===utc?'暂用协调世界时':'当地时间取自设备时区');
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
    adjusted=reconcile(ip,device);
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
    put('clockHint','正在确认当地时区…');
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
    adjusted=reconcile(ip,device);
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
    permission=ip=adjusted=geo=null;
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
