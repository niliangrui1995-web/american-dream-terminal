'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const {gzipSync}=require('node:zlib');
const raw=fs.readFileSync(path.join(__dirname,'web/timezones.json'));
const data=JSON.parse(raw);
const script=new vm.Script(fs.readFileSync(path.join(__dirname,'web/zone-map.js'),'utf8'));
function browser(fetch){
  const window={};
  script.runInNewContext({window,fetch,setTimeout,clearTimeout,AbortController});
  return window.dreamTimeZoneAt;
}
const ok=async()=>({ok:true,json:async()=>data});

test('the browser loads one global file only after receiving valid coordinates',async()=>{
  let requests=0;
  const zone=browser(async(url,opts)=>{
    requests++;
    assert.equal(url,'/timezones.json');
    assert.deepEqual(Object.keys(opts).sort(),['cache','credentials','mode','redirect','signal']);
    assert.equal(opts.redirect,'error');
    assert.equal(opts.mode,'same-origin');
    assert.equal(opts.credentials,'same-origin');
    return ok();
  });
  for(const pair of [[-91,0],[0,181],[91,0],[0,-181],[NaN,0],[0,Infinity],['0',2],[null,3]]){
    assert.equal(await zone(...pair),null);
  }
  assert.equal(requests,0);
  const [a,b]=await Promise.all([zone(39.904,116.407),zone(40.71,-74)]);
  assert.equal(a,'Asia/Shanghai');
  assert.equal(b,'America/New_York');
  assert.equal(await zone(0,-145),null);
  assert.equal(requests,1);
});

test('positions can cross islands, date lines, state borders and seasonal clock rules',async()=>{
  const zone=browser(ok);
  const cities=[
    [31.23,121.47,'Asia/Shanghai'],[43.83,87.62,'Asia/Shanghai'],
    [22.54,114.05,'Asia/Shanghai'],[22.30,114.16,'Asia/Hong_Kong'],
    [-6.2088,106.8456,'Asia/Jakarta'],[-3.989,122.512,'Asia/Makassar'],
    [-2.541,140.718,'Asia/Jayapura'],[-8.67,115.21,'Asia/Makassar'],
    [1.29,103.85,'Asia/Singapore'],[35.68,139.69,'Asia/Tokyo'],
    [27.717,85.324,'Asia/Kathmandu'],[28.61,77.20,'Asia/Kolkata'],
    [33.45,-112.07,'America/Phoenix'],[35.68,-109.04,'America/Denver'],
    [36.07,-111.24,'America/Phoenix'],[37.77,-122.40,'America/Los_Angeles'],
    [51.51,-0.13,'Europe/London'],[-36.84,174.76,'Pacific/Auckland'],
    [-13.83,-171.75,'Pacific/Apia'],[21.31,-157.85,'Pacific/Honolulu'],
    [-33.86,151.21,'Australia/Sydney'],[25.20,55.27,'Asia/Dubai'],
    [-23.55,-46.63,'America/Sao_Paulo'],[-1.29,36.82,'Africa/Nairobi'],
  ];
  for(const [lat,lon,name] of cities)assert.equal(await zone(lat,lon),name);
  assert.ok(Object.keys(data.zones).length>=400);
  assert.match(data.license,/opendatacommons/);
  assert.match(data.attribution,/OpenStreetMap/);
  assert.ok(gzipSync(raw,{level:5}).length<2*1024*1024);
});

test('a browser accuracy circle that straddles a border does not claim a precise zone',async()=>{
  const zone=browser(ok);
  assert.equal(await zone(-3.99,122.51,500),'Asia/Makassar');
  for(const point of [[-21,129.001,500],[-8.155,114.435,8000],[36.999,-111.5,600]]){
    assert.ok(await zone(point[0],point[1]));
    assert.equal(await zone(...point),null);
  }
  for(const accuracy of [NaN,Infinity,-1,'0',null])assert.equal(await zone(40.7,-74,accuracy),null);
});
test('an unavailable or obsolete map falls back and a later request can recover',async()=>{
  let seen=0;
  const zone=browser(async()=>{
    if(++seen===1)throw new TypeError('offline');
    if(seen===2)return {ok:false,status:401};
    if(seen===3)return {ok:true,json:async()=>({...data,format:0})};
    return ok();
  });
  for(let n=0;n<3;n++)assert.equal(await zone(40.7,-74),null);
  assert.equal(await zone(40.7,-74),'America/New_York');
  assert.equal(seen,4);
});
