'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const vm=require('node:vm');
const load=extra=>{
  const context=vm.createContext({window:{},change:(a,b)=>b?(a-b)/b*100:null,price:n=>String(n),...extra});
  for(const path of ['web/sessions.js','web/live.js'])vm.runInContext(readFileSync(path,'utf8'),context,{filename:path});
  return context.window;
};
const market=load();
const day='2026-11-27',open=Date.parse(day+'T14:30Z')/1000,close=open+12600;
const previous='2026-11-25',at=open+47*60+1;
const hours=[[previous,open-172800,open-172800+23400],[day,open,close]];
const session=market.marketSessions.calendar(hours)[1];
const equity=(id,close=10)=>({id,securityId:'current-'+id,category:'equity_candidate',quoteDay:previous,close});
const a=equity('s:SPCX'),b=equity('s:BRK.B',20),index={id:'i:VIX',category:'index',last:previous,close:15};
const symbols=new Map([a,b,index].map(t=>[t.id,t]));
const lookup=id=>symbols.get(id);
const packet=(ids,now=at)=>({revision:'same',version:2,hours:hours[1],now,items:ids.map(id=>[id,lookup(id).securityId??null])});
const tick={id:a.id,price:10.25,prev:10,ts:at-2,volume:100,delayed:false};
function setup(disputed=()=>false){
  const book=market.liveQuotes.book(session,2,'same',lookup,disputed);
  const ids=[a.id,index.id],allowed=book.identity(packet(ids),ids);
  return {book,allow:allowed,add:(value,mode='stream')=>book.add(value,allowed,mode,at)};
}
test('a live price can never identify an old listing, different publication, session or unrequested symbol',()=>{
  const {book,add}=setup(),ids=[a.id];
  for(const override of [{revision:'older'},{version:3},{hours:hours[0]},{items:[[a.id,'prior-issue']]},
    {items:[[b.id,b.securityId]]},{items:[[a.id,a.securityId],[a.id,a.securityId]]}])
    assert.equal(book.identity({...packet(ids),...override},ids),null);
  for(const over of [{ts:open-1},{ts:close},{ts:at+10},{ts:at+.5},{price:0},{price:Infinity},{id:b.id},{delayed:1}])
    assert.equal(add({...tick,...over}),false);
  assert.equal(book.read(a,at,true),null);
  assert.equal(add(tick),true);
  assert.equal(book.read(a,at,true).stamp,'10:16:59');
  assert.equal(book.read(b,at,true),null);
  assert.equal(book.read(a,close,true),null);
  assert.equal(book.read({...a,securityId:'replacement'},at,true),null);
});
test('a matching live prior can confirm the last preview close without borrowing yesterday’s return',()=>{
  const {book,add}=setup();
  const row=[previous,9,11,9,10,800,'tencent_close',false];
  const preview={...a,last:previous,previewRow:row,confirmed:{...a,last:'2026-11-24'},
    pair:[previous,10,null,null,'raw'],pct:null,pendingAdjustments:[[previous,'cash']]};
  const original=JSON.stringify(preview);
  add(tick);
  const q=book.read(preview,at,true);
  assert.equal(q.refDay,previous);
  assert.equal(q.ref,10);
  assert.equal(q.pct,2.5);
  assert.match(q.title,/2026-11-25 预览收盘 10/);
  assert.equal(JSON.stringify(preview),original);
  for(const change of [{identityIssue:'hold'},{confirmed:{...a,securityId:'other'}},
    {quoteDay:'2026-11-24'},{last:day},{previewRow:[previous,9,11,9,10,0]},
    {previewRow:[previous,9,11,9,10.01,100]},{pendingAdjustments:[[day,'split']]}]){
    assert.equal(book.read({...preview,...change},at,true).pct,null);
  }
  assert.equal(book.read({...a,pendingAdjustments:[[day,'split']]},at,true).ref,null);
  add({...tick,ts:at-1,prev:10.004});
  assert.equal(book.read(preview,at,true).ref,null);
  add({...tick,ts:at,prev:Math.fround(10.23)});
  assert.equal(book.read({...preview,close:10.23,previewRow:[previous,9,11,9,10.23,800]},at,true).ref,10.23);
  const conflict=setup(()=>true);
  conflict.add(tick);
  assert.equal(conflict.book.read(preview,at,true).ref,null);
  const feed=setup(),price=Math.fround(339.34),prev=price-Math.fround(-.64);
  const stock={...preview,close:339.98,previewRow:[previous,338,341,335,339.98,2000]};
  assert.notEqual(prev,Math.fround(339.98));
  feed.add({...tick,price,prev});
  assert.equal(feed.book.read(stock,at,true).ref,339.98);
  feed.add({...tick,ts:at,price,prev:339.981});
  assert.equal(feed.book.read(stock,at,true).ref,null);
});
test('stream freshness expires, disconnect downgrades immediately, delayed prices and HTTP never acquire a real-time label',()=>{
  const {book,add}=setup();
  add(tick);
  assert.equal(book.read(a,at,true).label,'实时');
  assert.equal(book.read(a,at,false).label,'末次');
  assert.equal(book.read(a,at+14,true).label,'末次');
  add({...tick,ts:at,price:10.3},'snapshot');
  assert.equal(book.read(a,at,true).label,'快照');
  assert.equal(book.read(a,at+21,true).label,'末次');
  add({...tick,id:index.id,prev:15,price:16,delayed:true,ts:at-901});
  const v=book.read(index,at,true);
  assert.equal(v.label,'延迟15分');
  assert.equal(v.volume,undefined);
  assert.equal(v.live,false);
});
test('next-session ticks can corroborate an isolated close without borrowing the last candle',()=>{
  const {book,add}=setup(),last='2026-11-19';
  const isolatedClose={day:previous,close:5.04,securityId:a.securityId,source:'tencent_close'};
  const stock={...a,quoteDay:last,last,close:5.13,isolatedClose,pair:[last,5.13,5.1,null,'']};
  const original=JSON.stringify(stock);
  add({...tick,prev:Math.fround(5.04),price:5.12});
  const quote=book.read(stock,at,true);
  assert.equal(quote.ref,5.04);
  assert.equal(quote.refDay,previous);
  assert.equal(quote.isolated,true);
  assert.equal(quote.precise,'');
  assert.match(quote.title,/2026-11-25 单日收盘 5.04/);
  assert.ok(Math.abs(quote.pct-(5.12/5.04-1)*100)<1e-10);
  for(const over of [{day:last},{day},{securityId:'other'},{close:0},{close:5.0402}]){
    assert.equal(book.read({...stock,isolatedClose:{...isolatedClose,...over}},at,true).ref,null);
  }
  for(const over of [{last:previous},{previewRow:[previous]},{identityIssue:'pending'},
      {pendingAdjustments:[[day,'split']]}]){
    assert.equal(book.read({...stock,...over},at,true).ref,null);
  }
  const conflict=setup((t,d)=>d===previous);
  conflict.add({...tick,prev:5.04});
  assert.equal(conflict.book.read(stock,at,true).ref,null);
  for(const prev of [5.13,5.041,null]){
    add({...tick,prev,ts:at});
    assert.equal(book.read(stock,at,true).pct,null);
  }
  assert.equal(JSON.stringify(stock),original);
});

test('trade order survives late snapshots, float32 round trips, volume corrections and conflicting split bases',()=>{
  const {book,add}=setup();
  add({...tick,price:Math.fround(10.3),prev:Math.fround(9.999999)});
  add({...tick,price:9,ts:at-5,volume:30,range:[9,10,8]},'snapshot');
  const q=book.read(a,at,true);
  assert.equal(q.price,10.3);
  assert.equal(q.source,'stream');assert.equal(q.volume,100);
  assert.equal(q.range[1],10.3);
  add({...tick,ts:at-1,price:9.5,volume:110});
  add({...tick,ts:at-2,range:[10,10.1,9.7],volume:90},'snapshot');
  const revised=book.read(a,at,true);
  assert.deepEqual([...revised.range],[10,10.3,9.5]);
  assert.equal(revised.volume,110);
  assert.equal(q.ref,10);
  assert.ok(Math.abs(q.pct-3)<1e-8);
  assert.equal(a.close,10);assert.equal(a.quoteDay,previous);
  add({...tick,ts:at,prev:5,price:5.3,volume:102});
  assert.equal(book.read(a,at,true).price,5.3);
  assert.equal(book.read(a,at,true).pct,null);
  const conflict=setup(()=>true);
  conflict.add(tick);
  assert.equal(conflict.book.read(a,at,true).ref,null);
  assert.equal(book.read({...a,quoteDay:'2026-11-24'},at,true).ref,null);
});

function terminal(t,start=at){
  t.mock.timers.enable({apis:['setTimeout','Date'],now:start*1000});
  const sockets=[],requests=[],answers=[],exits=[],states=[];
  const doc=new EventTarget(),window=new EventTarget(),navigator={onLine:true};
  doc.hidden=false;
  class WS{
    constructor(url){this.url=url;sockets.push(this)}
    close(){this.closed=true}
    send(raw){this.ids=JSON.parse(raw)}
    message(value){this.onmessage({data:JSON.stringify(value)})}
    ready(){this.onopen();this.message({...packet(this.ids,Math.floor(Date.now()/1000)),type:'ready'})}
    push(q){this.message({type:'trade',now:Math.floor(Date.now()/1000),tick:q})}
  }
  window.WebSocket=WS;
  let refreshed=0,painted=0;
  const {liveQuotes}=load({window,document:doc,WebSocket:WS,navigator,AbortController,
    Date,setTimeout,clearTimeout,location:{host:'test.invalid',replace:url=>exits.push(url)},
    requestAnimationFrame:fn=>setTimeout(fn,16),
    fetch:(url,options)=>new Promise(resolve=>{
      const ids=JSON.parse(options.body);
      requests.push({url,options,ids});
      answers.push((ticks,status=200)=>resolve({ok:status===200,status,
        json:async()=>({...packet(ids,Math.floor(Date.now()/1000)),ticks})}));
    })});
  const api=liveQuotes.create({indices:[index.id],lookup,disputed:()=>false,repaint:()=>painted++,
    transition:active=>states.push(active),refresh:()=>refreshed++});
  const advance=ms=>t.mock.timers.tick(ms);
  const hide=value=>{doc.hidden=value;doc.dispatchEvent(new Event('visibilitychange'))};
  const stop=()=>window.dispatchEvent(new Event('pagehide'));
  api.reset(hours,2,'same');api.pick(a.id);api.watch([b.id,index.id]);advance(200);
  return {api,sockets,requests,answers,exits,states,advance,hide,stop,navigator,window,
    get refreshed(){return refreshed},get painted(){return painted}};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));

test('all built-in index capabilities agree with the worker, with unsupported rows omitted from the batch',async t=>{
  const {liveDirectory}=await import('./cloud/live.mjs');
  const names=vm.runInNewContext(readFileSync('web/names.js','utf8')+'\nwindow.securityNames',{window:{}});
  const tracked=Object.keys(names).filter(id=>id.startsWith('i:'));
  const snapshot={revision:'same',info:{version:2,liveHours:hours}};
  const check=ids=>liveDirectory(snapshot,ids,id=>({id}),at);
  const available=id=>market.liveQuotes.supported({...index,id});
  assert.equal(tracked.length,39);
  for(const id of [...tracked,'i:UNKNOWN']){
    assert.equal(available(id),!check([id]).code,id);
  }
  assert.equal(check(['i:COR9M',index.id]).code,400);
  assert.equal(available('i:COR9M'),false);
  const app=terminal(t),unsupported={...index,id:'i:COR9M'};
  symbols.set(unsupported.id,unsupported);
  t.after(()=>{symbols.delete(unsupported.id);app.stop()});
  app.api.pick(unsupported.id);app.api.watch([index.id,unsupported.id]);app.advance(200);
  app.sockets.at(-1).ready();
  assert.deepEqual(app.sockets.at(-1).ids,[index.id]);
  assert.ok(app.requests.every(r=>!r.ids.includes(unsupported.id)));
});

test('offline and hidden selections are recomputed before the first resumed subscription',t=>{
  const app=terminal(t),{api,window,navigator,advance,sockets,hide}=app;
  const next=equity('s:NEW');
  symbols.set(next.id,next);
  t.after(()=>{symbols.delete(next.id);app.stop()});
  sockets[0].ready();
  navigator.onLine=false;window.dispatchEvent(new Event('offline'));
  api.watch([]);api.pick(b.id);api.pick(next.id);advance(500);
  assert.equal(sockets.length,1);
  navigator.onLine=true;window.dispatchEvent(new Event('online'));advance(300);
  sockets[1].ready();
  assert.deepEqual(sockets[1].ids,[next.id,index.id]);
  assert.ok(app.requests.at(-1).ids.includes(next.id));
  hide(true);api.pick(a.id);api.watch([b.id]);advance(1000);hide(false);advance(300);
  sockets[2].ready();
  assert.deepEqual(sockets[2].ids,[a.id,index.id,b.id]);
});

test('scrolling a sorted static watchlist retains timed prices and settles its subscription',t=>{
  const app=terminal(t),{api,advance,sockets,requests}=app;
  const extras=['C','D','E','F'].map(s=>equity('s:'+s));
  for(const item of extras)symbols.set(item.id,item);
  t.after(()=>{for(const item of extras)symbols.delete(item.id);app.stop()});
  const watch=[a,b,...extras];
  const price=t=>api.quote(t,true)?.price??Infinity;
  const order=()=>watch.slice().sort((x,y)=>price(x)-price(y));
  let seen=0;
  function update(first){
    api.watch(order().slice(first,first+2).map(t=>t.id));advance(300);
    for(;seen<sockets.length;seen++){
      const ws=sockets[seen];
      if(ws.closed)continue;
      ws.ready();
      for(const item of watch)if(ws.ids.includes(item.id))
        ws.push({...tick,id:item.id,price:20-watch.indexOf(item),prev:item.close});
    }
  }
  update(0);
  for(let i=0;i<6;i++)update(2);
  const total=[sockets.length,requests.length];
  for(let i=0;i<18;i++)update(2);
  assert.deepEqual([sockets.length,requests.length],total);
  assert.equal(api.quote(extras[0],true).price,18);
  assert.equal(api.quote(extras[0],true).label,'末次');
  assert.equal(api.quote(extras[0]),null);
  assert.equal(api.quote({...a,securityId:'former'},true),null);
  sockets.at(-1).push({...tick,id:b.id,price:14,ts:at+2});
  assert.equal(order()[0],b);
  api.reset(hours,3,'next');
  assert.equal(api.quote(a,true),null);
});

test('one same-origin connection for visible rows, cancellation on selection, hidden page and sign-out',async t=>{
  const app=terminal(t),{api,sockets,requests,answers,advance,hide}=app;
  assert.equal(sockets.length,1);
  assert.equal(sockets[0].url,'wss://test.invalid/api/live');
  sockets[0].ready();
  assert.deepEqual(sockets[0].ids,[a.id,index.id,b.id]);
  assert.equal(requests[0].url,'/api/live');
  assert.equal(requests[0].options.headers['X-Atlas-Request'],'live');
  sockets[0].push(tick);
  assert.equal(api.quote(a).label,'实时');
  api.pick(b.id);api.watch([]);advance(200);
  assert.equal(sockets[0].closed,true);
  assert.equal(requests[0].options.signal.aborted,true);
  answers[0]([tick]);await flush();
  sockets[0].push(tick);
  assert.equal(api.quote(a),null);
  assert.equal(api.quote(a,true).price,tick.price);
  sockets[1].ready();
  assert.deepEqual(sockets[1].ids,[b.id,index.id]);
  sockets[1].push({...tick,id:b.id,prev:20,price:19});
  assert.equal(api.quote(b).price,19);
  hide(true);advance(18000);
  assert.equal(sockets[1].closed,true);assert.equal(sockets.length,2);
  assert.equal(api.quote(b).label,'末次');
  hide(false);advance(300);
  assert.equal(sockets.length,3);
  sockets[2].ready();sockets[2].onclose({code:4001});
  assert.deepEqual(app.exits,['/']);
  assert.equal(api.quote(b),null);
  app.stop();
});
test('loss falls back to a timestamped snapshot, reconnects with backoff, drops superseded releases',async t=>{
  const app=terminal(t),{api,sockets,answers,advance}=app;
  sockets[0].ready();sockets[0].push(tick);
  sockets[0].onclose({code:4010});
  assert.equal(api.quote(a).label,'末次');
  answers[0]([{...tick,price:10.4,ts:at}]);await flush();
  assert.equal(api.quote(a).label,'快照');
  advance(1000);assert.equal(sockets.length,1);
  advance(2500);assert.equal(sockets.length,2);
  sockets[1].onopen();
  sockets[1].message({...packet([a.id]),type:'ready',revision:'other'});
  assert.equal(app.refreshed,1);assert.equal(api.quote(a),null);
  assert.equal(sockets[1].closed,true);
  app.stop();
});
test('no requests beyond an early close or on a weekend',async t=>{
  const app=terminal(t,close-2);
  assert.equal(app.sockets.length,1);
  app.advance(2300);
  assert.deepEqual(app.states,[true,false]);
  assert.equal(app.sockets[0].closed,true);assert.equal(app.requests[0].options.signal.aborted,true);
  app.api.reset(hours,2,'same');app.advance(90000);
  assert.equal(app.sockets.length,1);
  app.stop();
});
for(const cause of ['HTTP 401','WebSocket 4001'])test(cause+' closes the account before the browser prompts about unsaved changes',async t=>{
  const app=terminal(t);
  let closed=0;
  app.window.dreamProfile={close(){closed++}};
  if(cause==='HTTP 401'){
    app.answers[0]([],401);await flush();
    assert.equal(app.sockets[0].closed,true);
  }else{
    app.sockets[0].onclose({code:4001});
    assert.equal(app.requests[0].options.signal.aborted,true);
  }
  assert.equal(closed,1);
  assert.deepEqual(app.exits,[]);
  app.stop();
});
test('a replaced socket reconnects only once the current cookie confirms the same profile',async t=>{
  const app=terminal(t);
  let resolve,closed=0;
  app.window.dreamProfile={close(){closed++},currentSession:()=>new Promise(done=>{resolve=done})};
  app.sockets[0].onclose({code:4001});
  assert.equal(app.requests[0].options.signal.aborted,true);
  app.advance(3000);
  assert.equal(app.sockets.length,1);
  resolve(true);await flush();
  assert.equal(closed,0);
  assert.equal(app.sockets.length,2);
  app.sockets[1].onclose({code:4001});resolve(false);await flush();
  assert.equal(closed,1);
  app.advance(5000);
  assert.equal(app.sockets.length,2);
  app.stop();
});
test('an inconclusive profile check holds the stream, preserves edits and recovers',async t=>{
  const app=terminal(t);
  let closed=0, checks=0;
  app.window.dreamProfile={close(){closed++},async currentSession(){
    if(!checks++)throw Error('offline');
    return true;
  }};
  app.sockets[0].onclose({code:4001});await flush();
  app.advance(14999);
  assert.equal(app.sockets.length,1);
  app.advance(1);await flush();
  assert.equal(closed,0);
  assert.equal(app.sockets.length,2);
  app.stop();
});
test('POST 401 cancels the socket even if a quote just arrived',async t=>{
  const app=terminal(t);app.sockets[0].ready();app.sockets[0].push(tick);
  app.answers[0]([],401);await flush();
  assert.equal(app.sockets[0].closed,true);assert.equal(app.api.quote(a),null);
  assert.deepEqual(app.exits,['/']);app.stop();
});
