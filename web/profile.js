'use strict';

// Additions need a bound issue. A temporary directory notice does not break
// that binding. Existing rows use their own SID for display and removal.
function canListIssue(id,issue,directoryStatus=globalThis.window?.quoteView?.directoryStatus){
  return !!issue&&(id.startsWith('i:')||typeof issue.securityId==='string'&&!!issue.securityId.trim()&&
    (!issue.identityIssue||!!directoryStatus?.(issue)));
}

// Review only an exact screen edition. Browser tabs can mark different issues
// in parallel; on conflict apply the individual edit to the latest account.
function sameReview(a,b){
  return !!a&&!!b&&a.day===b.day&&a.signature===b.signature&&a.generated===b.generated;
}
function advanceReview(old,batch,sid,seen){
  const {day,signature,generated}=batch;
  if(old&&(old.day>day||old.day===day&&old.generated>generated))return old;
  const done=new Set(sameReview(old,batch)?old.seen:[]);
  if(seen)done.add(sid);else done.delete(sid);
  return {day,signature,generated,current:sid,seen:[...done].slice(-8192)};
}

// A page gets its own snapshot on the one authorized /market navigation.
// Send edits only. On a concurrent change, replay the user's intentions on
// the latest list instead of overwriting an entire account from an old tab.
function createAccountProfile(seed,io){
  // Matches cloud/profile.mjs and the most recent request IDs retained by
  // the account transaction in cloud/worker.mjs.
  const pollMs=10000, maxBytes=640*1024, receipts=64;
  const isolated=Symbol('different issue');
  const copy=value=>JSON.parse(JSON.stringify(value));
  const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  const {tag,legacy}=seed;
  let current=seed.fields, fields={...current}, revision=seed.revision;
  let edits=[], batch=null, busy=null, changed=()=>{}, timer=0, stopped=false;
  let suspendingLogout=false;
  let retry=1000, needsRead=false, status='saved', basePrefs, baseScale, blocked=null;
  const label=()=>status==='saved'&&!Object.hasOwn(current,'watch')?'defaults':status;
  let displayed=label();
  function state(next){
    status=next;
    const value=label();
    if(displayed!==value){displayed=value;io.status(value)}
  }
  function project(){
    const before=fields;
    fields={...current};
    let conflict=false;
    edits=edits.filter(({key,apply})=>{
      const next=apply(fields[key]);
      if(next===isolated){conflict=true;return false}
      if(same(next,fields[key]))return false;
      fields[key]=next;
      return true;
    });
    const keys=Object.keys({...before,...fields}).filter(k=>!same(before[k],fields[k]));
    if(keys.length)changed(keys);
    if(conflict)io.notice?.('同代码的证券身份已变更，已保留云端记录，请刷新行情后核对');
  }
  function schedule(delay){
    io.cancel(timer);
    if(!stopped&&!suspendingLogout&&!blocked&&(edits.length||io.visible()))timer=io.later(()=>{
      if(edits.length||io.visible())return sync();
    },delay);
  }
  // Freeze automatic writes while the user decides whether to discard
  // unsaved work, and while logout is in flight. Keep the pending request ID
  // intact if the user stays, retries, or the logout request fails.
  function suspendLogout(on){
    if(stopped||suspendingLogout===on)return;
    suspendingLogout=on;
    if(on)io.cancel(timer);
    else schedule(edits.length?retry:0);
  }
  function close(){
    if(stopped)return;
    stopped=true;
    io.cancel(timer);
    edits=[];
    batch=blocked=null;
    current=fields={};
    io.leave();
  }
  function edit(key,apply,delay=0){
    if(stopped)return;
    const next=apply(fields[key]);
    if(next===isolated){
      io.notice?.('该代码对应另一证券，已保留原记录，请核对证券身份');
      return;
    }
    if(same(fields[key],next))return;
    fields[key]=next;
    edits.push({key,apply});
    if(blocked?.reply)return;
    blocked=null;
    state('saving');
    if(delay)schedule(delay);else sync();
  }
  function pause(message,reply){
    blocked={message,reply};
    io.cancel(timer);
    state('pending');
    io.notice?.(message);
  }
  function prepare(){
    if(batch||!edits.length)return;
    // A cancelled edit must not resubmit an invalid or no longer necessary patch.
    edits=edits.filter(({key})=>!same(fields[key],current[key]));
    if(!edits.length)return;
    const patch={};
    for(const {key} of edits)patch[key]=fields[key];
    if(patch.watch?.length>8192)return pause('自选超过 8192 个，请移除部分标的后再同步');
    const body=JSON.stringify({revision,request:io.id(),fields:patch});
    if(body.length>maxBytes||body.length>maxBytes/3&&/[^\x00-\x7f]/.test(body)&&
       new TextEncoder().encode(body).length>maxBytes)
      return pause('本次修改超过 640 KiB，请减少自选或复盘记录后再同步');
    batch={count:edits.length,body,attempts:0};
  }
  // A second tab may have rotated the browser's cookie after this page
  // opened its socket. Verify the current cookie against the original tag
  // without writing, clearing or replaying unsaved edits.
  async function currentSession(){
    if(stopped)return false;
    const res=await io.request(tag,revision);
    if(stopped||[401,403,412].includes(res.status))return false;
    if(res.status===204)return true;
    if(res.status===200)return (await res.json())?.tag===tag;
    throw Error('profile unavailable');
  }
  async function exchange(){
    prepare();
    if(blocked)return;
    const writing=batch;
    needsRead=false;
    if(writing)writing.attempts++;
    const res=await io.request(tag,revision,writing?.body);
    if(stopped)return;
    if(res.status===401&&await currentSession())throw Error('session changed, retry');
    if([401,403,412].includes(res.status))return close();
    if(res.status===204&&!writing)return;
    if(writing&&[413,422].includes(res.status)){
      // This request was explicitly refused. Keep intentions, never retry
      // the rejected body. A correction may already be queued behind it.
      batch=null;
      if(edits.length===writing.count)
        pause('账号资料未通过校验，请撤销或修正刚才的修改后再同步');
      return;
    }
    if(res.status!==200&&!(writing&&res.status===409))throw Error('profile unavailable');
    const reply=await res.json();
    if(reply?.tag!==tag)return close();
    if(!Number.isSafeInteger(reply.revision)||reply.revision<revision||!reply.fields||
       (writing&&reply.revision===revision))throw Error('profile revision');
    if(writing&&res.status===409&&writing.attempts>1&&reply.revision-revision>receipts){
      // The first attempt could have committed as revision+1 and fallen
      // out of the server's receipt window. A 409 no longer proves it failed.
      return pause('旧修改的保存结果无法确认，请点击「待处理」选择要保留的版本',reply);
    }
    current=reply.fields;
    revision=reply.revision;
    if(writing){
      // Retain the same request ID across network retries. Acknowledging
      // an already committed write must not replay it after a later removal.
      if(res.status===200){
        edits.splice(0,writing.count);
        io.signal(tag,revision);
      }
      batch=null;
    }
    project();
  }
  function sync(){
    if(stopped||suspendingLogout||blocked)return Promise.resolve(false);
    if(busy){needsRead=true;return busy}
    io.cancel(timer);
    busy=(async()=>{
      try{
        do {await exchange()} while(!stopped&&!blocked&&!suspendingLogout&&(edits.length||needsRead));
        if(stopped||blocked||suspendingLogout)return false;
        retry=1000;
        state('saved');
        schedule(pollMs);
        return true;
      }catch{
        state(edits.length?'pending':'offline');
        schedule(retry);
        retry=Math.min(30000,retry*2);
        return false;
      }finally{busy=null}
    })();
    return busy;
  }
  // Only the explicit sidebar action can decide on an unacknowledged batch.
  // Focus, pagehide, and logout must never silently drop or replay it.
  function resolve(){
    if(!blocked?.reply)return sync();
    const choice=io.decide?.();
    if(!['cloud','retry'].includes(choice))return Promise.resolve(false);
    if(choice==='cloud')edits.splice(0,batch.count);
    current=blocked.reply.fields;
    revision=blocked.reply.revision;
    blocked=batch=null;
    state('saving');
    project();
    return sync();
  }
  // A focus event, opening the sidebar and switching tabs can arrive together.
  // Reuse the pending read. A newer version notification still forces a recheck.
  function check(){return busy??sync()}
  // Browsers often dispatch focus, online and visibility in one burst. Never
  // delay an edit, an explicit refresh or a newer revision notification.
  function wake(){
    if(stopped||busy)return;
    if(edits.length)return check();
    schedule(75);
  }
  function get(key,fallback){
    return Object.hasOwn(fields,key)?copy(fields[key]):fallback;
  }
  function put(key,value){
    if(!['prefs','priceMode','chartScale','screenCapRange','showSignals'].includes(key))return;
    const data=copy(value);
    const changes=(old,next)=>Object.fromEntries(Object.entries(next).filter(([k,v])=>!same(old?.[k],v)));
    if(key==='prefs'){
      const patch=changes(fields.prefs??basePrefs,data);
      if(Object.keys(patch).length)edit(key,prior=>({...basePrefs,...prior,...patch}),160);
    }else if(key==='chartScale'){
      const was=fields.chartScale??baseScale;
      const patch=changes(was?.ranges,data.ranges);
      const switchCycle=data.cycle!==was?.cycle;
      if(switchCycle||Object.keys(patch).length)edit(key,(prior=baseScale)=>({
        cycle:switchCycle?data.cycle:prior.cycle,ranges:{...prior.ranges,...patch}
      }),160);
    }else edit(key,()=>data,160);
  }
  let lookup, canAdd, defaults=[];
  const item=id=>[id,lookup.get(id)?.securityId||''];
  const visible=([id,sid])=>lookup.has(id)&&(id.startsWith('i:')||!!sid)&&item(id)[1]===sid;
  const packed=ids=>ids.filter(id=>lookup.has(id)).map(item);
  function list(key){
    const rows=fields[key]??(key==='watch'?defaults:[]);
    return rows.filter(visible).map(row=>row[0]);
  }
  function replaced(){
    const items=[...(fields.watch??defaults),...(fields.recent??[])];
    return [...new Set(items.filter(r=>lookup.has(r[0])&&!visible(r)).map(r=>r[0]))];
  }
  function attach(catalog,standard,initialPrefs,parseCap,onChange,directoryStatus){
    const first=!lookup;
    lookup=catalog;
    canAdd=id=>canListIssue(id,lookup.get(id),directoryStatus);
    changed=onChange;
    basePrefs=copy(initialPrefs);
    baseScale={cycle:'day',ranges:Object.fromEntries(Object.entries(CYCLES).map(([k,v])=>[k,v.span]))};
    if(!defaults.length)defaults=standard.filter(canAdd).map(item);
    // Only the original account owned the pre-sync browser settings.
    // Missing cloud fields can be seeded once. An explicit [] is authoritative.
    if(legacy&&io.legacy){
      const read=io.legacy, saved=read('savedIssues')||{};
      const validSid=sid=>typeof sid==='string'&&/^US-[a-f0-9]{24}$/.test(sid);
      const imports=[],unbound=new Set();
      for(const key of ['watch','recent']){
        // Bootstrap an old list from the desktop web terminal only. A phone
        // can still make explicit edits to the same account after login.
        if(key==='watch'&&io.touchOnly)continue;
        if(Object.hasOwn(fields,key))continue;
        const prior=read(key);
        if(!Array.isArray(prior))continue;
        const ids=[...new Set(prior)].filter(id=>{
          if(typeof id!=='string'||!/^[si]:[A-Z0-9.$_^-]{1,25}$/.test(id))return false;
          if(id.startsWith('i:'))return lookup.has(id);
          if(validSid(saved[id]))return true; // Keep the original binding across a directory gap.
          const issue=lookup.get(id);
          return validSid(issue?.securityId)&&!issue.identityIssue;
        }).slice(0,key==='watch'?8192:30);
        if(prior.length&&!ids.length)continue;
        for(const id of ids)if(id.startsWith('s:')&&!validSid(saved[id]))unbound.add(id);
        imports.push([key,ids]);
      }
      const adopt=unbound.size&&io.adoptLegacy?.([...unbound]);
      for(const [key,ids] of imports){
        const rows=ids.filter(id=>!unbound.has(id)||adopt).map(id=>
          id.startsWith('s:')&&validSid(saved[id])?[id,saved[id]]:item(id));
        edit(key,old=>old??rows,120);
      }
      const prefs=read('prefs'),scale=read('chartScale'),price=read('priceMode'),cap=read('screenCapRange');
      if(prefs&&typeof prefs==='object'){
        const clean={...initialPrefs};
        for(const k of ['grid','volume','tooltip','extremes'])if(typeof prefs[k]==='boolean')clean[k]=prefs[k];
        if(['green','red'].includes(prefs.upColor))clean.upColor=prefs.upColor;
        if(Number.isInteger(prefs.priceShare)&&prefs.priceShare>=60&&prefs.priceShare<=88)clean.priceShare=prefs.priceShare;
        if(Array.isArray(prefs.ma))clean.ma=[5,10,20,60,120,200,250].filter(n=>prefs.ma.includes(n));
        if(!same(clean,initialPrefs))edit('prefs',old=>old??clean,120);
      }
      if(scale&&typeof scale.cycle==='string'&&Object.hasOwn(CYCLES,scale.cycle)){
        const ranges={};
        for(const [k,c] of Object.entries(CYCLES)){
          const n=scale.ranges?.[k];
          ranges[k]=[1,3,6,12,36,60,120].includes(n)&&n>=c.min?n:c.span;
        }
        edit('chartScale',old=>old??{cycle:scale.cycle,ranges},120);
      }
      if(['forward','source','backward'].includes(price))edit('priceMode',old=>old??price,120);
      if(Array.isArray(cap)&&cap.length===2&&cap.every(x=>typeof x==='string'&&x.length<=24)){
        const canonical=parseCap(cap);
        if(canonical)edit('screenCapRange',old=>old??canonical,120);
      }
      io.legacy=null;
    }
    // Market assets may take time to load. The login snapshot can already
    // be behind another device when the stock directory becomes ready.
    schedule(edits.length||first?0:pollMs);
  }
  function promote(key,id,delay){
    const row=item(id);
    const fallback=key==='watch'?defaults:[];
    const original=(fields[key]??fallback).find(r=>r[0]===id);
    if(!canAdd(id))return;
    if(key==='watch'&&original&&!same(row,original)&&
       (lookup.get(id).identityIssue||!io.replaceIssue?.(id)))return;
    edit(key,(old=fallback)=>{
      const existing=old.find(r=>r[0]===id);
      if(lookup.has(id)&&(!visible(row)||!canAdd(id)))return isolated;
      if(existing&&!same(existing,row)){
        // An explicit pin may replace a hidden row the user already had.
        // A rebased edit cannot displace a different issue from another tab.
        // A watch entry says nothing about which issuer a later visit used.
        if(key==='recent'||!same(existing,original))return isolated;
      }
      const next=[row,...old.filter(r=>r[0]!==id)];
      return key==='recent'?next.slice(0,30):next;
    },delay);
  }
  function pin(id,remove){
    if(remove){
      const row=item(id);
      edit('watch',(old=defaults)=>old.filter(r=>!same(r,row)));
    }else promote('watch',id);
    return list('watch');
  }
  function order(ids,id,sorted){
    const rows=packed(ids), moved=item(id), to=ids.indexOf(id);
    edit('watch',(old=defaults)=>{
      const live=new Map(old), has=([key,issue])=>live.get(key)===issue;
      if(!has(moved))return old;
      if(sorted){
        // Preserve additions and unavailable symbols from other devices.
        const ordered=rows.filter(has);
        const known=new Map(ordered);
        let i=0;
        return old.map(r=>known.get(r[0])===r[1]?ordered[i++]:r);
      }
      const result=old.filter(r=>!same(moved,r));
      let index=to===0?0:result.length;
      if(to>0&&to<rows.length-1){
        const after=rows.slice(to+1).find(has);
        if(after)index=result.findIndex(r=>same(r,after));
        else {
          const before=rows.slice(0,to).reverse().find(has);
          if(before)index=result.findIndex(r=>same(r,before))+1;
        }
      }
      result.splice(index,0,moved);
      return result;
    });
    return list('watch');
  }
  function visit(id){
    if(id)promote('recent',id,180);
    else {
      const prior=new Map((fields.recent??[]).filter(visible));
      edit('recent',(old=[])=>old.filter(([key,sid])=>prior.get(key)!==sid),180);
    }
    return list('recent');
  }
  function review(batch,id,seen){
    const sid=lookup.get(id)?.securityId;
    if(!sid||!id.startsWith('s:'))return;
    const {day,signature,generated}=batch;
    edit('reviewProgress',old=>advanceReview(old,{day,signature,generated},sid,seen),140);
  }
  return {tag,original:legacy===true,currentSession,get,put,attach,pin,order,visit,review,list,replaced,sync,check,wake,close,suspendLogout,
    status:label,resolve,problem:()=>blocked?.message||'',
    dirty:()=>!!edits.length,
    event(key,version){
      if(key!==tag)close();
      else if(version>revision)sync();
    }};
}

// The desktop terminal keeps its existing browser-local storage. Published
// pages never use that storage as a fallback for a different account.
if(typeof document!=='undefined'&&document.documentElement.hasAttribute('data-published')){
  const meta=document.querySelector('meta[name="dream-profile"]');
  const seed=JSON.parse(decodeURIComponent(meta.content));
  meta.remove();
  if(!seed?.fields||!Number.isSafeInteger(seed.revision)||!/^[0-9a-f-]{36}$/.test(seed.tag))
    throw Error('账号资料未加载');
  // Bind unscoped settings to the first original owner on this browser.
  // Reconfiguring the owner must never re-import them into a different profile.
  let migrate=false;
  if(seed.legacy)try{
    const key='atlas.profileLegacyOwner';
    if(!localStorage.getItem(key))localStorage.setItem(key,seed.tag);
    migrate=localStorage.getItem(key)===seed.tag;
  }catch{}
  const bus=typeof BroadcastChannel==='function'?new BroadcastChannel('dream-profile'):null;
  const notify=(tag,revision)=>{
    bus?.postMessage({tag,revision});
    if(!bus)try{localStorage.setItem('atlas.profileEvent',JSON.stringify({tag,revision,stamp:Date.now()}))}catch{}
  };
  const profile=window.dreamProfile=createAccountProfile(seed,{
    touchOnly:matchMedia('(pointer: coarse) and (hover: none)').matches&&!matchMedia('(any-pointer: fine)').matches,
    visible:()=>!document.hidden,later:(fn,ms)=>setTimeout(fn,ms),cancel:id=>clearTimeout(id),id:()=>crypto.randomUUID(),
    status:()=>window.dispatchEvent(new Event('profile-status')),
    notice:message=>window.dispatchEvent(new CustomEvent('profile-notice',{detail:message})),
    adoptLegacy:ids=>window.confirm('原浏览器的自选或最近记录有 '+ids.length+' 只股票未绑定证券身份（'+
      ids.slice(0,8).map(id=>id.slice(2)).join('、')+(ids.length>8?' 等':'')+'）。\n'+
      '旧代码可能已由其他公司使用。确认全部按当前证券导入吗？取消将跳过这些代码，保留浏览器原记录。'),
    replaceIssue:id=>window.confirm(id.slice(2)+' 的证券身份与云端自选不同。\n请先核对公司和股类。确认要用本页证券替换云端记录吗？'),
    decide(){
      if(window.confirm('这批修改的保存结果无法确认，其他设备已多次更新。\n确定保留云端版本，放弃这批旧修改？后续新修改仍会同步。'))
        return 'cloud';
      if(window.confirm('确定要在云端重新应用这批旧修改？这可能恢复其他设备已删除的自选。\n取消则暂不处理，保留本页修改。'))
        return 'retry';
    },
    signal:notify,
    leave(){
      // Hide immediately, but keep the canvas nodes until navigation cancels
      // queued paint/resize callbacks from the previous document.
      document.documentElement.hidden=true;
      if(document.body)document.body.inert=true;
      location.replace('/');
    },
    legacy:migrate?key=>{
      try{return JSON.parse(localStorage.getItem('atlas.'+key))}catch{return null}
    }:null,
    async request(tag,revision,body){
      const headers={'X-Atlas-Request':'profile','X-Dream-Profile':tag};
      if(body)headers['Content-Type']='application/json';
      else headers['X-Dream-Version']=String(revision);
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);
      try{
        const res=await fetch('/api/profile',{method:body?'POST':'GET',body,headers,redirect:'error',
          cache:'no-store',mode:'same-origin',credentials:'same-origin',signal:controller.signal,
          keepalive:!!body&&new TextEncoder().encode(body).byteLength<60000});
        const value=res.status===200||res.status===409?await res.json():null;
        return {status:res.status,json:()=>value};
      }finally{clearTimeout(timer)}
    }
  });
  profile.legacyOwner=migrate;
  if(bus)bus.onmessage=({data})=>profile.event(data.tag,data.revision);
  else addEventListener('storage',e=>{
    if(e.key==='atlas.profileEvent'&&e.newValue){
      try{const data=JSON.parse(e.newValue);profile.event(data.tag,data.revision)}catch{}
    }
  });
  notify(seed.tag,seed.revision);
  addEventListener('online',profile.wake);
  addEventListener('focus',profile.wake);
  document.addEventListener('visibilitychange',profile.wake);
  addEventListener('pagehide',()=>{if(profile.dirty())profile.sync()});
  addEventListener('beforeunload',event=>{
    // pagehide cannot flush an edit queued behind a pending request.
    // Explicit logout and session expiry clear edits in close() first.
    if(profile.dirty()){
      event.preventDefault();event.returnValue=true;
    }
  });
}
