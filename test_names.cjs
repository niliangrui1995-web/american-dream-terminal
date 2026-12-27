'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = path => fs.readFileSync(__dirname + '/web/' + path, 'utf8');

function search(fetch) {
  const ctx = { window:{}, fetch, byId:new Map(), isIndex:t=>t.category==='index' };
  vm.runInNewContext(read('names.js'), ctx);
  const app = read('app.js');
  const normal = app.match(/^const normal=.*$/m)[0];
  const lookup = app.slice(app.indexOf('function rank('), app.indexOf('function renderResults('));
  vm.runInNewContext(normal + '\nthis.norm=normal;\n' + lookup, ctx);
  const {labels, load} = ctx.window.companySearch;
  function add(symbol, name, category='equity_candidate', directory={}) {
    const id = (category==='index' ? 'i:' : 's:') + symbol;
    const item = {id,symbol,name,category,exchange:'NYSE'};
    const aliases = labels(item, directory);
    ctx.byId.set(id, {...item,labels:aliases.map(ctx.norm),code:ctx.norm(symbol),en:ctx.norm(name),rank:100});
    return aliases;
  }
  const find = (q,group) => Array.from(ctx.lookup(q,group), x=>x.id);
  return {add,find,load};
}

test('中文、拼音首字母、大小写、全角和原有英文别名共用搜索', () => {
  const {add,find} = search();
  add('NVDA','NVIDIA Corporation');
  add('TSM','Taiwan Semiconductor Manufacturing');
  add('BABA','Alibaba Group Holding');
  add('IXIC','NASDAQ Composite','index');
  add('BRK.B','Berkshire Hathaway');
  for (const q of ['英伟达','YWD','ywd','ＹＷＤ','Y W D','NVIDIA','yingweida']) {
    assert.equal(find(q)[0], 's:NVDA');
  }
  assert.equal(find('tjd')[0],'s:TSM');
  assert.equal(find('ALBB')[0],'s:BABA');
  assert.equal(find('NZ','index')[0],'i:IXIC');
  assert.equal(find('BKXEB')[0],'s:BRK.B');
  assert.equal(find('BRK-B')[0],'s:BRK.B');
  assert.deepEqual(find('ywd','index'),[]);
});

test('代码精确匹配优先，首字母同名时保留所有证券', () => {
  const {add,find} = search();
  add('AAPL','Apple Inc.');
  add('PG','Procter & Gamble');
  add('GOOGL','Alphabet Class A');
  add('GOOG','Alphabet Class C');
  assert.deepEqual(find('PG').slice(0,2), ['s:PG','s:AAPL']);
  assert.deepEqual(find('ＰＧ').slice(0,2), ['s:PG','s:AAPL']);
  assert.deepEqual(find('GG'), ['s:GOOG','s:GOOGL']);
  assert.equal(find('GGA')[0],'s:GOOGL');
  assert.equal(find('GGC')[0],'s:GOOG');
});

test('本地名称要求英文名、交易所和证券类型一致，代码复用后停用旧别名', async () => {
  const entry = {name:'Example Bank',exchange:'NYSE',category:'equity_candidate',labels:['示例银行','SLYH']};
  const dir = {'s:TEST':entry, 's:AAPL':entry};
  const {add,find,load} = search(async()=>({ok:true,json:async()=>({format:1, entries:dir})}));
  const data = await load();
  assert.equal(add('TEST','Example Bank','equity_candidate',data)[0],'示例银行');
  assert.deepEqual(find('SLYH'),['s:TEST']);
  assert.equal(add('AAPL','Replacement Corp','equity_candidate',data).length,0);
  assert.equal(add('TEST','Example Bank','unit',data).length,0);
  assert.equal(add('TEST','Example Bank','equity_candidate',{'s:TEST':{...entry,exchange:'Nasdaq'}}).length,0);
  assert.deepEqual(find('SLYH'),[]);
  assert.deepEqual(find('苹果'),[]);
  assert.equal(find('Replacement')[0],'s:AAPL');
});

test('没有本地扩展词表时仍可使用内置检索，无中文名时保留英文', async () => {
  for (const fetch of [async()=>({ok:false}),async()=>{throw Error('missing')},async()=>({ok:true,json:async()=>null})]) {
    const {add,find,load} = search(fetch);
    const directory=await load();
    add('MSFT','Microsoft','equity_candidate',directory);
    assert.equal(add('NEWCO','New Listing','equity_candidate',directory).length,0);
    assert.equal(find('wr')[0],'s:MSFT');
    assert.equal(find('new listing')[0],'s:NEWCO');
  }
});
