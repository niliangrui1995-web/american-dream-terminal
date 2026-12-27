'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const api = {};
vm.runInNewContext(fs.readFileSync(__dirname + '/web/watchlist.js', 'utf8'), api);
const {moveWatchItem, watchDropIndex} = api;

test('置顶、置底及拖动只改变指定项的位置，保留其他项目顺序', () => {
  const ids = Object.freeze(['s:AAPL','s:BRK.B','i:SPX','s:NVDA','s:TSLA']);
  for (let from=0; from<ids.length; from++) {
    for (let to=0; to<ids.length; to++) {
      const actual = moveWatchItem(ids,ids[from],to);
      if (from === to) { assert.equal(actual,null); continue; }
      assert.equal(actual[to],ids[from]);
      assert.deepEqual(actual.filter((_,i)=>i!==to),ids.filter((_,i)=>i!==from));
      assert.equal(new Set(actual).size,ids.length);
    }
  }
});

test('原位置、缺失代码和无效位置不写入新顺序', () => {
  const ids = ['s:A','s:B','s:C'];
  assert.equal(moveWatchItem(ids,'s:NEW',1),null);
  for (const bad of [1,-1,3,NaN,1.5,null]) assert.equal(moveWatchItem(ids,'s:B',bad),null);
  assert.equal(moveWatchItem(['s:A'],'s:A',0),null);
  assert.equal(moveWatchItem([],'s:A',0),null);
});

test('拖到目标行中心时向上与向下都能准确落到该行', () => {
  for (let from=0; from<8; from++) {
    for (let hover=0; hover<8; hover++) {
      for (const offset of [-.5,0,.5]) assert.equal(watchDropIndex(from,hover,offset),hover);
    }
  }
});

test('移动后按插入线落位，避开删除原项造成的偏移', () => {
  assert.equal(watchDropIndex(0,2,-12),1);
  assert.equal(watchDropIndex(0,2,12),2);
  assert.equal(watchDropIndex(3,2,-12),2);
  assert.equal(watchDropIndex(3,2,12),3);
  assert.equal(watchDropIndex(3,0,-12),0);
  assert.equal(watchDropIndex(2,2,12),2);
});

// Use a private event fixture. No running terminal, browser profile or network.
function panel(count=8) {
  let pending, hold, scroll=0, submitted=null;
  const button = edge => ({dataset:{edge},closest:()=>true,focus(){}});
  const actions=[button('top'),button('bottom')];
  function element() {
    const flags = new Set(), events = {};
    return {
      title:'',style:{},dataset:{},offsetWidth:180,offsetHeight:120,events,
      addEventListener(k,fn){events[k]=fn;},
      setAttribute(){}, focus(){}, scrollIntoView(){}, contains(){return false;},
      querySelectorAll:()=>actions,querySelector:()=>({}),
      setPointerCapture(){}, hasPointerCapture:()=>false,
      classList:{
        add:k=>flags.add(k),remove:(...keys)=>keys.forEach(k=>flags.delete(k)),
        toggle:(k,v)=>v?flags.add(k):flags.delete(k),contains:k=>flags.has(k)
      }
    };
  }
  const list=element(), doc=element(), children=[];
  const rows=Array.from({length:count},(_,i)=>({
    ...element(),dataset:{id:'s:T'+i},
    closest(k){return k==='.listRow'?this:null;},
    getBoundingClientRect:()=>({left:0,top:i*50-scroll,height:50})
  }));
  Object.defineProperty(list,'scrollTop',{get:()=>scroll,set:y=>{scroll=Math.max(0,Math.min(50*count-150,y));}});
  list.getBoundingClientRect=()=>({left:0,right:250,top:0,bottom:150});
  list.querySelectorAll=()=>rows;
  list.contains=row=>rows.includes(row);
  doc.body={append:(...nodes)=>children.push(...nodes)};
  doc.createElement=element;
  doc.elementFromPoint=(x,y)=>rows[Math.floor((y+scroll)/50)];
  const sandbox={window:element(),document:doc,innerWidth:390,innerHeight:800,
    requestAnimationFrame:fn=>{pending=fn;return 1;},cancelAnimationFrame:()=>{pending=null;},
    setTimeout:fn=>{hold=fn;return 1;},clearTimeout:()=>{hold=null;}};
  vm.runInNewContext(fs.readFileSync(__dirname+'/web/watchlist.js','utf8'),sandbox);
  const refresh=sandbox.setupWatchlist(list,(ids,id,to)=>{submitted={id,to};return true;});
  refresh(true,false,false);
  return {
    refresh,menu:children[0],badge:children[1],actions,list,doc,rows,get result(){return submitted;},
    tick(){const run=pending;pending=null;run?.();},
    hold(){hold?.();},
    send(kind,i,y,device='mouse',grip=false,x=36){
      const row=rows[i];
      const target=grip?{closest:k=>k==='.logo'?true:row.closest(k)}:row;
      const event={isPrimary:true,pointerId:1,pointerType:device,target,button:0,clientX:x,clientY:y,preventDefault(){}};
      list.events[kind](event);
    }
  };
}

test('长列表边缘持续滚动，拖至末尾和开头的名次正确',()=>{
  for(const down of [true,false]){
    const p=panel(15), source=down?0:14, y=down?149:1;
    p.list.scrollTop=down?0:600;
    p.send('pointerdown',source,down?25:125);
    p.send('pointermove',source,y);
    for(let i=0;i<100;i++)p.tick();
    assert.equal(p.list.scrollTop,down?600:0);
    assert.equal(p.badge.hidden,false);
    p.send('pointerup',source,y);
    assert.deepEqual(p.result,{id:'s:T'+source,to:down?14:0});
    assert.equal(p.badge.hidden,true);
  }
});

test('触摸拖图标排序，滑动名称保留滚动，长按弹出选项',()=>{
  const p=panel();
  p.send('pointerdown',0,25,'touch');
  p.send('pointermove',0,105,'touch');
  p.send('pointerup',0,105,'touch');
  assert.equal(p.result,null);
  p.send('pointerdown',0,25,'touch',true);
  p.send('pointermove',0,125,'touch',true);
  p.send('pointerup',0,125,'touch',true);
  assert.deepEqual(p.result,{id:'s:T0',to:2});
  const q=panel();
  q.send('pointerdown',1,75,'touch');
  q.hold();
  assert.equal(q.menu.hidden,false);
  q.menu.events.click({target:{closest:()=>q.actions[0]}});
  assert.deepEqual(q.result,{id:'s:T1',to:0});
});

test('单项不允许置顶置底，列表切换、失去捕获及拖到外部均不提交',()=>{
  const p=panel(1);
  p.send('contextmenu',0,20);
  assert.ok(p.actions.every(b=>b.disabled));
  p.refresh(false,false,false);
  p.send('contextmenu',0,20);
  assert.equal(p.menu.hidden,true);
  for(const event of ['pointercancel','lostpointercapture','refresh','outside']){
    const q=panel();
    q.send('pointerdown',0,25);
    q.send('pointermove',0,120);
    if(event==='refresh')q.refresh(true,false,false);
    else if(event!=='outside')q.send(event,0,120);
    q.send('pointerup',0,120,'mouse',false,event==='outside'?280:42);
    assert.equal(q.result,null);
    assert.equal(q.badge.hidden,true);
  }
});
