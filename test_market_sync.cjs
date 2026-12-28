'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const code=readFileSync(join(__dirname,'web','market-sync.js'),'utf8');

function fixture(){
  const timers=new Map(),requests=[],updates=[],reports=[],messages=[];
  const state={visible:true,now:1800000000000,update:{cloud:{revision:'a'},screening:{ready:true}}};
  let id=0;
  const build=vm.runInNewContext(code+'\ncreateMarketSync',{
    AbortController, Date:{now:()=>state.now},
    setTimeout(fn,ms){timers.set(++id,{fn,ms});return id},
    clearTimeout(n){timers.delete(n)}
  });
  const sync=build({
    published:true,visible:()=>state.visible,menuOpen:()=>state.menu,screenOpen:()=>state.dialog,
    async load(path,{signal}){
      requests.push({path,signal});
      if(state.fetch)return state.fetch(signal);
      return state.update;
    },
    apply(update){updates.push(update.cloud.revision);return !!state.changed},
    confirm:changed=>messages.push(changed),offline:()=>messages.push('offline')
  });
  sync.connect(async (report,refresh)=>{
    reports.push([report,refresh]);
    if(state.render)return state.render();
  });
  const next=()=>{
    assert.equal(timers.size,1);
    return [...timers.values()][0];
  };
  return {sync,state,requests,updates,reports,messages,timers,next};
}

test('concurrent menu, catalog and manual checks consume the same publication exactly once',async()=>{
  const {sync,state,requests,updates,reports,messages,next}=fixture();
  state.changed=true;
  const active=sync.check();
  assert.equal(sync.check({catalog:true}),active);
  assert.equal(sync.check({manual:true}),active);
  await active;
  assert.deepEqual(requests.map(r=>r.path),['/api/update/status']);
  assert.deepEqual(updates,['a']);
  assert.deepEqual(reports,[[state.update.screening,true]]);
  assert.deepEqual(messages,[true]);
  assert.equal(next().ms,90000);
});

test('one idle schedule replaces both polling loops and follows screen, menu and deadline changes',async()=>{
  const {sync,state,requests,reports,next}=fixture();
  await sync.check();
  for(let i=0;i<39;i++)await next().fn();
  assert.equal(requests.length,40);
  assert.equal(reports.length,40);
  state.dialog=true; await sync.check();assert.equal(next().ms,30000);
  state.menu=true; await sync.check();assert.equal(next().ms,8000);
  state.update.next=state.now/1000+3;
  await sync.check();assert.equal(next().ms,3250);
  state.menu=state.dialog=false;
  state.update.next=null;
  state.update.stages=[{at:state.now/1000-895}];
  await sync.check();assert.equal(next().ms,5250);
  state.update.screening.running=true;
  await sync.check();assert.equal(next().ms,1800);
});

test('a hidden or superseded status cannot restore stale data or create another timer',async()=>{
  const {sync,state,requests,updates,reports,timers,next}=fixture();
  let resume;
  state.fetch=()=>new Promise(resolve=>{resume=resolve});
  const late=sync.check();
  state.visible=false;
  sync.stop();
  assert.equal(timers.size,0);
  assert.equal(requests[0].signal.aborted,true);
  await sync.check();
  assert.equal(requests.length,1);
  state.visible=true;
  state.fetch=null;
  await sync.check();
  resume({cloud:{revision:'stale'},screening:{ready:false}});
  await late;
  assert.deepEqual(updates,['a']);
  assert.deepEqual(reports,[[state.update.screening,false]]);
  assert.equal(next().ms,90000);
  sync.stop();assert.equal(timers.size,0);
});

test('a deadline crossed during report loading is checked once, without polling past stages',async()=>{
  const {sync,state,next}=fixture();
  state.update.stages=[{at:state.now/1000-899},{at:state.now/1000-896}];
  state.update.screening.step=1;
  await sync.check();
  assert.equal(next().ms,4250);
  state.render=()=>{state.now+=5000};
  await sync.check();
  assert.equal(next().ms,0);
  await next().fn();
  assert.equal(next().ms,90000);
});

test('a lost response times out, clears the screen and can recover on the next check',async()=>{
  const {sync,state,reports,messages,next}=fixture();
  state.fetch=signal=>new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(Error('timeout'))));
  const pending=sync.check();
  assert.equal(next().ms,20000);
  next().fn();
  await pending;
  assert.deepEqual(messages,['offline']);
  assert.equal(reports[0][0],null);
  assert.equal(next().ms,30000);
  state.fetch=null;
  await sync.check();
  assert.equal(reports[1][0].ready,true);
  state.update={cloud:{revision:'broken'}};
  await sync.check();
  assert.equal(reports.at(-1)[0],null);
});

test('notifications during report loading request exactly one follow-up, without dropping catalog changes',async()=>{
  const {sync,state,requests,reports,next}=fixture();
  state.render=()=>{
    sync.check({afterWrite:true});
    sync.check({catalog:true});
    sync.check({afterWrite:true});
    state.render=null;
  };
  await sync.check();
  assert.equal(next().ms,0);
  await next().fn();
  assert.equal(requests.length,2);
  assert.equal(reports.at(-1)[1],true);
  assert.equal(next().ms,90000);
});
