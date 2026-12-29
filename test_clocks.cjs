const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const {test}=require('node:test');
const vm=require('node:vm');

const code=readFileSync(join(__dirname,'web','clocks.js'),'utf8');
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function deferred(){
  let resolve;
  const promise=new Promise(done=>{resolve=done});
  return {promise,resolve};
}
function fixture({permission='prompt',initial='2026-12-28T02:03:04.355Z',off=false,landing=false,bootZone='',
                  ip='Asia/Jakarta',device='Europe/London',hidden=false,watch=false,asked=false,profile,settings}={}){
  const nodes=new Map(),timers=new Map(),listeners={};
  const state={now:Date.parse(initial),ip,device,zone:'Asia/Kathmandu'};
  let sequence=0;
  const el=id=>{
    if(!nodes.has(id))nodes.set(id,{textContent:'',hidden:true,
      setAttribute(k,v){this[k]=v},removeAttribute(k){delete this[k]}});
    return nodes.get(id);
  };
  const events={addEventListener(type,fn){listeners[type]=fn}};
  const root={dataset:{}},themes=[],zoneChanges=[],meta={};
  const document={...events,getElementById:el,hidden,documentElement:root,
    querySelector(selector){assert.equal(selector,'meta[name="theme-color"]');return meta},
    currentScript:{dataset:{zone:bootZone,...(landing?{login:''}:{})}}};
  const status={state:permission},positions=[],requests=[],stored=[],resolved=[],cleared=[];
  const fix=(coords={},timestamp=state.now)=>({timestamp,coords:{latitude:0,longitude:0,accuracy:35,...coords}});
  const navigator={
    geolocation:{getCurrentPosition(success,failure,settings){positions.push({success,failure,settings})}},
    permissions:{async query(){return status}}
  };
  if(watch)Object.assign(navigator.geolocation,{
    watchPosition(success,failure,settings){return positions.push({success,failure,settings})},
    clearWatch(id){cleared.push(id)}
  });
  const window={...events,dreamProfile:profile,async dreamTimeZoneAt(...args){resolved.push(args);return state.zone},
    dispatchEvent(event){
      if(event.type==='dreamzonechange')return zoneChanges.push(window.dreamLocalDateTime(state.now));
      assert.equal(event.type,'dreamthemechange');themes.push(root.dataset.theme);
    }};
  function DateTimeFormat(locale,options){
    return new Intl.DateTimeFormat(locale,options||{timeZone:state.device});
  }
  vm.runInNewContext(code,{
    window,document,navigator,AbortController,Event,Intl:{DateTimeFormat},
    async fetch(path,settings){
      assert.ok(landing);
      requests.push({path,settings});
      if(state.ip instanceof Error)throw state.ip;
      return {ok:true,headers:{get(key){assert.equal(key,'X-Dream-Time-Zone');return state.ip}}};
    },
    Date:class extends Date{static now(){return state.now}},
    localStorage:{getItem(key){return off?'off':settings?.[key]??null},setItem(...pair){stored.push(pair)}},
    sessionStorage:{getItem(){return asked?'1':null},setItem(){asked=true}},
    setTimeout(callback,delay){timers.set(++sequence,{callback,delay});return sequence},
    clearTimeout(id){timers.delete(id)}
  });
  async function load(path,settings){
    requests.push({path,settings});
    if(state.ip instanceof Error)throw state.ip;
    return {timeZone:await state.ip};
  }
  const runTimer=async delay=>{
    const next=[...timers].find(([,task])=>task.delay===delay);
    assert.ok(next,'timer '+delay);
    timers.delete(next[0]);
    next[1].callback();
    await settle();
  };
  async function start(){
    if(landing)listeners.DOMContentLoaded();
    else window.startWorldClocks(load);
    await settle();
  }
  async function click(id){el(id).onclick();await settle()}
  async function fire(type,event={}){listeners[type](event);await settle()}
  const text=id=>el(id).textContent;
  return {el,text,start,click,fire,runTimer,navigator,document,status,positions,requests,window,zoneChanges,
          stored,resolved,state,timers,cleared,fix,meta,themes,root};
}

test('login and terminal use the same local day from the first frame, including the Kendari gateway case',async()=>{
  for(const landing of [true,false]){
    const f=fixture({landing,bootZone:'Asia/Jakarta',device:'Asia/Singapore',initial:'2026-12-27T22:03:04Z'});
    assert.equal(f.root.dataset.theme,'light');
    assert.equal(f.meta.content,'#f7f5f0');
    await f.start();
    assert.equal(f.el('clockOpen').hidden,false);
    assert.equal(f.el('localClock').hidden,true);
    assert.equal(f.text('bjTime'),'06:03:04');
    assert.equal(f.text('nyTime'),'17:03:04');
    assert.equal(f.text('nyShift'),'−1日');
    assert.doesNotMatch(f.el('clockOpen').title,/当地/);
    assert.deepEqual(f.themes,[]);
    if(landing){
      assert.equal(f.window.dreamLocalDateTime,undefined);
      assert.equal(f.positions.length,0);
      assert.equal(f.requests.length,0);
      assert.equal(f.el('minute').transform,'rotate(18 10 10)');
    }else assert.equal(f.el('localRow').hidden,true);
    f.state.ip='Europe/London';
    await f.fire('online');
    assert.equal(f.el('localClock').hidden,false);
    assert.equal(f.text('localTime'),'22:03:04');
    assert.equal(f.text('localShift'),'−1日');
    assert.equal(f.root.dataset.theme,'dark');
    assert.equal(f.meta.content,'#101318');
    assert.match(f.el('clockOpen').title,/当地/);
    if(landing){
      const {path,settings}=f.requests[0];
      assert.equal(path,'/login');
      assert.equal(settings.method,'HEAD');
      assert.equal(settings.credentials,'omit');
      assert.equal(settings.cache,'no-store');
      assert.equal(f.positions.length,0);
      assert.deepEqual(f.stored,[]);
    }else assert.equal(f.el('localRow').hidden,false);
    f.state.ip='Asia/Makassar';
    await f.runTimer(300000);
    assert.equal(f.el('localClock').hidden,true);
    assert.deepEqual(f.themes,['dark','light']);
  }
});

test('day and night change exactly once at 06:00 and 18:00 local, including fractional zones',async()=>{
  for(const landing of [true,false]){
    const f=fixture({landing,ip:'Asia/Kathmandu',bootZone:'Asia/Kathmandu',device:'Asia/Tokyo',
      initial:'2026-12-28T00:14:59.750Z'});
    assert.equal(f.root.dataset.theme,'dark');
    await f.start();
    assert.equal(f.text('localTime'),'05:59:59');
    f.state.now+=250;
    await f.runTimer(250);
    assert.equal(f.text('localTime'),'06:00:00');
    assert.equal(f.root.dataset.theme,'light');
    f.state.now=Date.parse('2026-12-28T12:14:59Z');
    await f.runTimer(1000);
    assert.equal(f.root.dataset.theme,'light');
    assert.equal(f.text('bjTime'),'20:14:59');
    f.state.now+=1000;
    await f.runTimer(1000);
    assert.equal(f.text('localTime'),'18:00:00');
    assert.equal(f.root.dataset.theme,'dark');
    assert.deepEqual(f.themes,['light','dark']);
    f.document.hidden=true;
    await f.fire('visibilitychange');
    assert.equal(f.timers.size,0);
    f.state.now=Date.parse('2026-12-29T01:00:00Z');
    f.document.hidden=false;
    await f.fire('visibilitychange');
    assert.equal(f.root.dataset.theme,'light');
    assert.equal(f.text('localTime'),'06:45:00');
    if(landing)assert.equal(f.positions.length,0);
  }
});

test('a change of verified position repaints the theme without a reload or a price request',async()=>{
  const f=fixture({permission:'granted',watch:true,device:'Asia/Makassar',ip:'Asia/Makassar'});
  await f.start();
  const watch=f.positions[0];
  assert.equal(f.el('localClock').hidden,true);
  f.state.zone='America/New_York';
  await watch.success(f.fix());
  assert.equal(f.el('localClock').hidden,false);
  assert.equal(f.root.dataset.theme,'dark');
  f.state.zone='Asia/Singapore';
  await watch.success(f.fix());
  assert.equal(f.el('localClock').hidden,true);
  assert.deepEqual(f.themes,['dark','light']);
  assert.deepEqual(f.requests.map(r=>r.path),['/api/timezone']);
});

test('a scheduled instant follows a trip even on a device set to the original zone',async()=>{
  const f=fixture({permission:'granted',watch:true,device:'Asia/Makassar',ip:'Asia/Makassar'});
  await f.start();
  const format=f.window.dreamLocalDateTime;
  const at=Date.parse('2026-12-28T21:30:00Z'),watch=f.positions[0];
  assert.equal(format(at),'2026-12-29 05:30');
  f.state.zone='Asia/Jakarta';
  await watch.success(f.fix());
  assert.equal(format(at),'2026-12-29 04:30');
  assert.equal(f.el('localClock').hidden,false);
  await watch.success(f.fix());
  assert.deepEqual(f.zoneChanges,['2026-12-28 09:03']);
  f.state.zone='Asia/Kathmandu';
  await watch.success(f.fix());
  assert.equal(format(at),'2026-12-29 03:15');
  f.state.zone='America/New_York';
  await watch.success(f.fix());
  assert.equal(format(at),'2026-12-28 16:30');
  assert.equal(format(Date.parse('2027-03-12T21:30:00Z')),'2027-03-12 16:30');
  assert.equal(format(Date.parse('2027-03-15T12:30:00Z')),'2027-03-15 08:30');
  assert.equal(format(Date.parse('2027-11-05T20:30:00Z')),'2027-11-05 16:30');
  assert.equal(format(Date.parse('2027-11-08T13:30:00Z')),'2027-11-08 08:30');
  assert.equal(f.zoneChanges.length,3);
  assert.deepEqual(f.requests.map(r=>r.path),['/api/timezone']);
});

test('visible times are derived from one instant, with the date and offset relative to Beijing',async()=>{
  const f=fixture({ip:'America/St_Johns'});
  await f.start();
  assert.equal(f.el('clockOpen').hidden,false);
  assert.equal(f.text('nyTime'),'21:03:04');
  assert.equal(f.text('nyShift'),'−1日');
  assert.equal(f.text('bjTime'),'10:03:04');
  assert.equal(f.text('localTime'),'22:33:04');
  assert.equal(f.text('localShift'),'−1日');
  assert.equal(f.text('localOffset'),'UTC−3:30');
  assert.equal(f.text('localFull'),'2026-12-27 周日　22:33:04');
  assert.equal(f.el('localFull').dateTime,'2026-12-27T22:33:04-03:30');
  assert.equal(f.text('localZone'),'UTC−3:30 · America/St_Johns');
  const spoken=f.text('clockSummary');
  f.state.now=Date.parse('2026-12-28T02:03:05Z');
  await f.runTimer(645);
  assert.equal(f.text('localTime'),'22:33:05');
  assert.equal(f.text('clockSummary'),spoken);
  assert.equal(f.requests.length,1);
  f.state.now=Date.parse('2026-12-31T10:00:00Z');
  f.state.ip='Pacific/Kiritimati';
  await f.fire('online');
  assert.equal(f.text('localFull'),'2027-01-01 周五　00:00:00');
  assert.equal(f.text('localShift'),'+1日');
  f.state.ip='Asia/Shanghai';
  await f.runTimer(300000);
  assert.equal(f.text('localTime'),f.text('bjTime'));
  assert.equal(f.text('localShift'),'');
  assert.equal(f.el('clockOpen').hidden,false);
});

test('a network gateway in another domestic time zone is corrected with location switched off',async()=>{
  const f=fixture({ip:'Asia/Jakarta',device:'Asia/Singapore',off:true});
  await f.start();
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Makassar');
  assert.equal(f.text('localTime'),f.text('bjTime'));
  assert.match(f.text('clockSource'),/设备和 IP 估算/);
  assert.doesNotMatch(f.text('clockSummary'),/当地/);
  assert.equal(f.el('localClock').hidden,true);
  assert.equal(f.el('localRow').hidden,true);
  assert.equal(f.positions.length,0);
  f.state.device='Asia/Jayapura';
  await f.runTimer(300000);
  assert.equal(f.text('localOffset'),'UTC+9');
  assert.equal(f.el('localClock').hidden,false);
  assert.equal(f.el('localRow').hidden,false);
  assert.match(f.text('clockSummary'),/当地/);
  f.state.device='Asia/Shanghai';
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Makassar');
  f.state.ip='America/New_York';
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC−5 · America/New_York');
  f.state.ip='Asia/Jakarta';
  f.state.device='Asia/Jakarta';
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC+7 · Asia/Jakarta');
  assert.doesNotMatch(f.text('clockSource'),/设备和 IP/);
  assert.equal(f.positions.length,0);
});
test('an authorized position wins over a calibrated zone and fallback never reuses another network',async()=>{
  const f=fixture({ip:'Asia/Pontianak',device:'Asia/Singapore',permission:'granted'});
  await f.start();
  assert.equal(f.text('localOffset'),'UTC+8');
  f.state.zone='Asia/Jayapura';
  await f.positions[0].success(f.fix({latitude:-2.54,longitude:140.72}));
  assert.equal(f.text('localOffset'),'UTC+9');
  assert.match(f.text('clockSource'),/定位/);
  await f.click('clockLocate');
  assert.equal(f.text('localOffset'),'UTC+8');
  f.state.ip=null;
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Singapore');
  assert.match(f.text('clockSource'),/设备时区/);
});
test('avoid guesses based on a coincidental seasonal offset or several plausible time zones',async()=>{
  const f=fixture({ip:'Asia/Jakarta',device:'Australia/Perth'});
  await f.start();
  assert.equal(f.text('localOffset'),'UTC+8');
  f.state.device='Asia/Bangkok';
  f.state.ip='Asia/Makassar';
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Makassar');
  f.state.device='Africa/Abidjan';
  f.state.ip='Atlantic/Azores';
  await f.fire('online');
  assert.equal(f.text('localZone'),'UTC−1 · Atlantic/Azores');
});
test('both US DST boundaries update the local and exchange offsets without reloading',async()=>{
  for(const [start,before,after,offset] of [
    ['2026-03-08T06:59:59Z','01:59:59','03:00:00','UTC−4'],
    ['2026-11-01T05:59:59Z','01:59:59','01:00:00','UTC−5']
  ]){
    const f=fixture({initial:start,ip:'America/New_York'});
    await f.start();
    assert.equal(f.text('localTime'),before);
    f.state.now+=1000;
    await f.runTimer(1000);
    assert.equal(f.text('localTime'),after);
    assert.equal(f.text('nyTime'),after);
    assert.equal(f.text('localOffset'),offset);
    assert.equal(f.requests.length,1);
  }
});

test('a dismissed location prompt is not repeated by network changes or manual time refresh',async()=>{
  const f=fixture({asked:true});
  await f.start();
  assert.equal(f.text('localTime'),'09:03:04');
  assert.match(f.text('clockSource'),/IP/);
  f.state.device='Asia/Kathmandu';
  for(const wrong of [null,3,'Not/AZone','+03:00','',{},new Error('network')]){
    f.state.ip=wrong;
    await f.click('clockRefresh');
    assert.equal(f.text('localOffset'),'UTC+5:45');
    assert.match(f.text('clockSource'),/设备/);
  }
  assert.equal(f.positions.length,0);
  f.status.state='denied';
  f.status.onchange();await settle();
  assert.equal(f.positions.length,0);
  assert.match(f.text('clockHint'),/权限/);
  delete f.navigator.permissions;
  await f.click('clockRefresh');
  assert.equal(f.positions.length,0);
  await f.click('clockLocate');
  assert.equal(f.positions.length,1);
});

test('only the in-browser lookup receives coordinates and opt-out survives IP changes',async()=>{
  const f=fixture();
  await f.start();
  f.status.state='granted';
  f.status.onchange();
  assert.equal(f.positions.length,1);
  const coords={latitude:27.7172,longitude:85.324};
  await f.positions[0].success(f.fix(coords));
  assert.deepEqual(f.resolved,[[coords.latitude,coords.longitude,35]]);
  assert.equal(f.text('localTime'),'07:48:04');
  assert.match(f.text('clockSource'),/定位/);
  assert.equal(f.text('clockLocate'),'停用定位');
  await f.click('clockLocate');
  assert.equal(f.text('localTime'),'09:03:04');
  f.state.ip='Europe/Paris';
  await f.fire('online');
  assert.equal(f.positions.length,1);
  assert.equal(f.text('localTime'),'03:03:04');
  assert.deepEqual(f.stored,[['atlas.clockLocation','off']]);
  for(const {path,settings} of f.requests){
    assert.equal(path,'/api/timezone');
    assert.equal(settings.mode,'same-origin');
    assert.equal(settings.cache,'no-store');
    assert.equal(settings.redirect,'error');
    assert.equal(settings.body,undefined);
    assert.equal(settings.headers,undefined);
  }
  const next=fixture({off:true,permission:'granted'});
  await next.start();
  assert.equal(next.positions.length,0);
  await next.fire('storage',{key:'atlas.clockLocation',newValue:'on'});
  assert.equal(next.positions.length,1);
  await next.fire('storage',{key:'atlas.clockLocation',newValue:'off'});
  await next.positions[0].success(next.fix(coords));
  assert.equal(next.resolved.length,0);
});

test('location choices use the signed-in profile on this browser and keep the original opt-out',async()=>{
  const settings={'atlas.clockLocation':'off','atlas.clockLocation.owner':'off'};
  const owner=fixture({permission:'granted',profile:{tag:'owner',legacyOwner:true},settings});
  const other=fixture({permission:'granted',profile:{tag:'other',legacyOwner:false},settings});
  await owner.start();await other.start();
  assert.equal(owner.positions.length,0);
  assert.equal(other.positions.length,1);
  await owner.fire('storage',{key:'atlas.clockLocation.other',newValue:'on'});
  assert.equal(owner.positions.length,0);
  await other.click('clockLocate');
  assert.deepEqual(other.stored,[['atlas.clockLocation.other','off']]);
  const migrated=fixture({permission:'granted',profile:{tag:'first',legacyOwner:true},settings});
  await migrated.start();
  assert.equal(migrated.positions.length,0);
});

test('existing permission allows relocation, loss of permission or unusable positions restore IP',async()=>{
  const f=fixture({permission:'granted'});
  const coords={latitude:0,longitude:0};
  await f.start();
  await f.positions[0].success(f.fix(coords));
  assert.equal(f.text('localOffset'),'UTC+5:45');
  f.state.zone='Australia/Eucla';
  await f.runTimer(300000);
  await f.positions[1].success(f.fix(coords));
  assert.equal(f.text('localOffset'),'UTC+8:45');
  f.state.zone=null;
  await f.click('clockRefresh');
  await f.positions[2].success(f.fix(coords));
  assert.match(f.text('clockSource'),/IP/);
  await f.click('clockRefresh');
  await f.positions[3].success(f.fix({latitude:91}));
  assert.equal(f.resolved.length,3);
  await f.click('clockRefresh');
  f.positions[4].failure({code:3});
  assert.match(f.text('clockHint'),/暂时/);
  f.state.zone='UTC';
  await f.click('clockRefresh');
  await f.positions[5].success(f.fix(coords));
  assert.equal(f.text('localOffset'),'UTC');
  f.status.state='denied';f.status.onchange();await settle();
  assert.match(f.text('clockSource'),/IP/);
  assert.match(f.text('clockHint'),/权限/);
});

test('no hidden polling, and late IP, permission and time-zone responses cannot overwrite a later selection',async()=>{
  const first=deferred(),lateZone=deferred(),permission=deferred();
  const f=fixture({ip:first.promise,permission:'granted',hidden:true});
  await f.start();
  assert.equal(f.requests.length+f.positions.length+f.timers.size,0);
  f.document.hidden=false;
  await f.fire('visibilitychange');
  f.state.zone=lateZone.promise;
  const lookup=f.positions[0].success(f.fix({latitude:10,longitude:20}));
  f.document.hidden=true;
  await f.fire('visibilitychange');
  assert.ok(f.requests[0].settings.signal.aborted);
  f.document.hidden=false;
  f.state.ip='Pacific/Honolulu';
  f.navigator.permissions.query=()=>permission.promise;
  await f.fire('visibilitychange');
  await f.fire('storage',{key:'atlas.clockLocation',newValue:'off'});
  permission.resolve(f.status);
  first.resolve('Europe/Paris');lateZone.resolve('Asia/Kathmandu');
  await lookup;await settle();
  assert.equal(f.positions.length,1);
  assert.equal(f.text('localOffset'),'UTC−10');
  assert.match(f.text('clockSource'),/IP/);
  await f.fire('pagehide');
  assert.equal(f.timers.size,0);
  f.state.ip='Asia/Tokyo';
  await f.fire('pageshow',{persisted:true});
  assert.equal(f.text('localOffset'),'UTC+9');
});

test('foreground watch follows movement without new IP, stale callbacks or duplicate watches',async()=>{
  const f=fixture({watch:true,hidden:true,device:'Asia/Singapore'});
  await f.start();
  assert.equal(f.positions.length,0);
  f.document.hidden=false;await f.fire('visibilitychange');
  assert.equal(f.positions.length,1);
  const watch=f.positions[0];
  assert.equal(watch.settings.enableHighAccuracy,true);
  assert.ok(watch.settings.maximumAge<=30000);
  f.status.state='granted';f.status.onchange();
  f.state.zone='Asia/Makassar';
  await watch.success(f.fix({latitude:-3.99,longitude:122.51}));
  assert.equal(f.text('localTime'),f.text('bjTime'));
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Makassar');
  assert.match(f.text('clockSource'),/自动识别/);
  const late=deferred();
  f.state.zone=late.promise;
  const old=watch.success(f.fix());
  f.state.zone='Asia/Jayapura';
  await watch.success(f.fix({latitude:-2.54,longitude:140.72}));
  late.resolve('America/New_York');await old;
  f.state.zone='Asia/Jakarta';
  await watch.success(f.fix({},f.state.now-5000));
  assert.equal(f.text('localOffset'),'UTC+9');
  f.state.ip='Europe/London';
  await f.fire('online');
  await f.runTimer(300000);
  assert.equal(f.positions.length,1);
  assert.equal(f.text('localOffset'),'UTC+9');
  assert.equal(f.requests.length,3);
  f.document.hidden=true;await f.fire('visibilitychange');
  assert.deepEqual(f.cleared,[1]);
  assert.equal(f.timers.size,0);
  f.document.hidden=false;await f.fire('visibilitychange');
  assert.equal(f.positions.length,2);
  assert.equal(f.text('localOffset'),'UTC');
  await watch.success(f.fix());
  assert.equal(f.text('localOffset'),'UTC');
  await f.positions[1].success(f.fix());
  assert.equal(f.text('localOffset'),'UTC+7');
  f.status.state='denied';f.status.onchange();
  assert.deepEqual(f.cleared,[1,2]);
  assert.equal(f.text('localOffset'),'UTC');
  assert.match(f.text('clockSource'),/估算/);
  await f.fire('online');
  assert.equal(f.positions.length,2);
});

test('automatic permission is requested once per tab, never when denied, revoked or turned off',async()=>{
  for(const settings of [{permission:'denied'},{off:true},{asked:true}]){
    const f=fixture({...settings,watch:true});
    await f.start();await f.fire('online');await f.click('clockRefresh');
    assert.equal(f.positions.length,0);
  }
  const active=fixture({permission:'granted',watch:true});
  await active.start();
  active.status.state='prompt';active.status.onchange();
  await active.fire('online');
  assert.equal(active.positions.length,1);
  assert.deepEqual(active.cleared,[1]);
  active.status.state='granted';active.status.onchange();
  assert.equal(active.positions.length,2);
  active.positions[1].failure({code:1});
  await active.runTimer(300000);
  assert.equal(active.positions.length,2);
  assert.equal(active.text('clockLocate'),'使用定位');
  const f=fixture({watch:true});
  delete f.navigator.permissions;
  await f.start();
  assert.equal(f.positions.length,1);
  f.positions[0].failure({code:1});
  await f.fire('online');await f.runTimer(300000);await f.click('clockRefresh');
  assert.match(f.text('clockHint'),/权限/);
  assert.equal(f.positions.length,1);
  await f.click('clockLocate');
  assert.equal(f.positions.length,2);
  await f.positions[1].success(f.fix());
  assert.equal(f.text('localOffset'),'UTC+5:45');
  await f.click('clockLocate');
  assert.deepEqual(f.cleared,[1,2]);
  assert.match(f.text('clockSource'),/IP/);
});

test('unreliable fixes and delayed lookups do not override newer evidence',async()=>{
  const f=fixture({watch:true,permission:'granted'});
  await f.start();
  const {success,failure}=f.positions[0];
  for(const sample of [f.fix({},f.state.now-60001),f.fix({},f.state.now+80000),
    f.fix({accuracy:NaN}),f.fix({accuracy:-1}),f.fix({accuracy:0}),f.fix({accuracy:120000}),f.fix({longitude:Infinity})]){
    await success(sample);
    assert.match(f.text('clockSource'),/估算/);
  }
  assert.equal(f.resolved.length,0);
  f.state.zone=null;
  await success(f.fix());
  assert.match(f.text('clockHint'),/精度/);
  const late=deferred();
  f.state.zone=late.promise;
  const old=success(f.fix());
  failure({code:3});
  late.resolve('Asia/Shanghai');await old;
  assert.equal(f.text('localOffset'),'UTC+7');
  await f.runTimer(300000);
  assert.deepEqual(f.cleared,[1]);
  assert.equal(f.positions.length,2);
  f.state.zone='Asia/Makassar';
  await f.positions[1].success(f.fix());
  assert.equal(f.text('localOffset'),'UTC+8');
  assert.equal(f.text('clockHint'),'');
  await f.fire('pagehide');
  assert.deepEqual(f.cleared,[1,2]);
});

test('granting permission in browser settings during a hidden tab restores location on return',async()=>{
  const f=fixture({watch:true});
  await f.start();
  f.status.state='denied';f.status.onchange();
  f.document.hidden=true;await f.fire('visibilitychange');
  f.status.state='granted';
  f.document.hidden=false;await f.fire('visibilitychange');
  assert.equal(f.positions.length,2);
  await f.positions[1].success(f.fix());
  assert.match(f.text('clockSource'),/定位/);
});
