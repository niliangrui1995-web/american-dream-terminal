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
function fixture({permission='prompt',initial='2026-12-28T02:03:04.355Z',off=false,
                  ip='Asia/Jakarta',device='Europe/London',hidden=false}={}){
  const nodes=new Map(),timers=new Map(),listeners={};
  const state={now:Date.parse(initial),ip,device,zone:'Asia/Kathmandu'};
  let sequence=0;
  const el=id=>{
    if(!nodes.has(id))nodes.set(id,{textContent:'',hidden:true,
      setAttribute(k,v){this[k]=v},removeAttribute(k){delete this[k]}});
    return nodes.get(id);
  };
  const events={addEventListener(type,fn){listeners[type]=fn}};
  const document={...events,getElementById:el,hidden};
  const status={state:permission},positions=[],requests=[],stored=[],resolved=[];
  const navigator={
    geolocation:{getCurrentPosition(success,failure,settings){positions.push({success,failure,settings})}},
    permissions:{async query(){return status}}
  };
  const window={...events,async dreamTimeZoneAt(...args){resolved.push(args);return state.zone}};
  function DateTimeFormat(locale,options){
    return new Intl.DateTimeFormat(locale,options||{timeZone:state.device});
  }
  vm.runInNewContext(code,{
    window,document,navigator,AbortController,Intl:{DateTimeFormat},
    Date:class extends Date{static now(){return state.now}},
    localStorage:{getItem(){return off?'off':null},setItem(...pair){stored.push(pair)}},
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
  async function start(){window.startWorldClocks(load);await settle()}
  async function click(id){el(id).onclick();await settle()}
  async function fire(type,event={}){listeners[type](event);await settle()}
  const text=id=>el(id).textContent;
  return {el,text,start,click,fire,runTimer,navigator,document,status,positions,requests,
          stored,resolved,state,timers};
}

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

test('a network gateway in a different domestic time zone is corrected without a location prompt',async()=>{
  const f=fixture({ip:'Asia/Jakarta',device:'Asia/Singapore'});
  await f.start();
  assert.equal(f.text('localZone'),'UTC+8 · Asia/Makassar');
  assert.equal(f.text('localTime'),f.text('bjTime'));
  assert.match(f.text('clockSource'),/设备和 IP 校正/);
  assert.match(f.text('clockSummary'),/当地/);
  assert.equal(f.positions.length,0);
  f.state.device='Asia/Jayapura';
  await f.runTimer(300000);
  assert.equal(f.text('localOffset'),'UTC+9');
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
  assert.doesNotMatch(f.text('clockSource'),/校正/);
  assert.equal(f.positions.length,0);
});
test('an authorized position wins over a calibrated zone and fallback never reuses another network',async()=>{
  const f=fixture({ip:'Asia/Pontianak',device:'Asia/Singapore',permission:'granted'});
  await f.start();
  assert.equal(f.text('localOffset'),'UTC+8');
  f.state.zone='Asia/Jayapura';
  await f.positions[0].success({coords:{latitude:-2.54,longitude:140.72}});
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

test('IP and device fallbacks never request ungranted location, even on manual refresh',async()=>{
  const f=fixture();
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
  await f.click('clockLocate');
  f.status.state='granted';
  f.status.onchange();
  assert.equal(f.positions.length,1);
  const coords={latitude:27.7172,longitude:85.324};
  await f.positions[0].success({coords});
  assert.deepEqual(f.resolved,[[coords.latitude,coords.longitude]]);
  assert.equal(f.text('localTime'),'07:48:04');
  assert.match(f.text('clockSource'),/定位/);
  assert.equal(f.text('clockLocate'),'停用定位');
  await f.click('clockLocate');
  assert.equal(f.text('localTime'),'09:03:04');
  f.state.ip='Europe/Paris';
  await f.fire('online');
  assert.equal(f.positions.length,1);
  assert.equal(f.text('localTime'),'03:03:04');
  assert.deepEqual(f.stored,[['atlas.clockLocation','on'],['atlas.clockLocation','off']]);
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
  await next.positions[0].success({coords});
  assert.equal(next.resolved.length,0);
});

test('existing permission allows relocation, loss of permission or unusable positions restore IP',async()=>{
  const f=fixture({permission:'granted'});
  const coords={latitude:0,longitude:0};
  await f.start();
  await f.positions[0].success({coords});
  assert.equal(f.text('localOffset'),'UTC+5:45');
  f.state.zone='Australia/Eucla';
  await f.runTimer(300000);
  await f.positions[1].success({coords});
  assert.equal(f.text('localOffset'),'UTC+8:45');
  f.state.zone=null;
  await f.click('clockRefresh');
  await f.positions[2].success({coords});
  assert.match(f.text('clockSource'),/IP/);
  await f.click('clockRefresh');
  await f.positions[3].success({coords:{latitude:91,longitude:0}});
  assert.equal(f.resolved.length,3);
  await f.click('clockRefresh');
  f.positions[4].failure({code:3});
  assert.match(f.text('clockHint'),/暂时/);
  f.state.zone='UTC';
  await f.click('clockRefresh');
  await f.positions[5].success({coords});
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
  const lookup=f.positions[0].success({coords:{latitude:10,longitude:20}});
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
