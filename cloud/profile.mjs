// Personal data lives outside the published market snapshot. There is no
// account selector in the request. The session determines the storage key.
import {readAuthJson} from "./google.mjs";
import {sameSite,sessionId} from "./access.mjs";

const maxBytes=640*1024;
const uuid=/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
const periods=new Set([5,10,20,60,120,200,250]);
const cycles={day:1,week:3,month:6,quarter:12,year:36};
const object=x=>x!==null && typeof x==="object" && !Array.isArray(x);
const keys=(x,set)=>object(x) && Object.keys(x).every(k=>set.includes(k));
const unique=arr=>new Set(arr).size===arr.length;

function holdings(rows,limit) {
  // An index has no issuer. Stock IDs are always paired with their issue ID
  // so a reused ticker never silently becomes a different investment.
  return Array.isArray(rows) && rows.length<=limit &&
    rows.every(r=>Array.isArray(r) && r.length===2 && typeof r[0]==="string" &&
      /^[si]:[A-Z0-9.$_^-]{1,25}$/.test(r[0]) && typeof r[1]==="string" &&
      (r[0][0]==="i" ? r[1]==="" : /^US-[a-f0-9]{24}$/.test(r[1]))) &&
    unique(rows.map(r=>r[0]));
}
function prefs(x) {
  const flags=["grid","tooltip","extremes","volume"];
  return keys(x,[...flags,"ma","priceShare","upColor"]) &&
    flags.every(k=>typeof x[k]==="boolean") && ["red","green"].includes(x.upColor) &&
    Number.isInteger(x.priceShare) && x.priceShare>=60 && x.priceShare<=88 &&
    Array.isArray(x.ma) && x.ma.length<=periods.size && unique(x.ma) && x.ma.every(n=>periods.has(n));
}
function chartScale(x) {
  return keys(x,["cycle","ranges"]) && typeof x.cycle==="string" && Object.hasOwn(cycles,x.cycle) &&
    keys(x.ranges,Object.keys(cycles)) && Object.entries(cycles).every(([unit,min])=>
      [1,3,6,12,36,60,120].includes(x.ranges[unit]) && x.ranges[unit]>=min);
}
function capRange(x) {
  if(!Array.isArray(x)||x.length!==2||!x.every(v=>typeof v==="string" &&
    (v==="" || /^\d{1,8}(?:\.\d{1,8})?$/.test(v))))return false;
  const amount=x.map(v=>{
    const [whole,fraction=""]=v.split(".");
    return Number(whole+fraction.padEnd(8,"0"));
  });
  return amount.every(Number.isSafeInteger) && (!x[1] || amount[0]<=amount[1]);
}
function progress(x) {
  const issue=id=>typeof id==="string" && /^US-[0-9a-f]{24}$/.test(id);
  if(!keys(x,["day","signature","generated","seen","current"])||
     typeof x.day!=="string"||!/^20\d\d-\d\d-\d\d$/.test(x.day)||
     typeof x.signature!=="string"||!(/^[0-9a-f]{64}$/.test(x.signature))||
     !Number.isSafeInteger(x.generated)||x.generated<=0||
     !Array.isArray(x.seen)||x.seen.length>8192||!x.seen.every(issue)||!unique(x.seen)||
     !issue(x.current))return false;
  const date=new Date(x.day+"T00:00:00Z");
  return Number.isFinite(+date)&&date.toISOString().slice(0,10)===x.day;
}
const validators={
  watch:rows=>holdings(rows,8192),
  recent:rows=>holdings(rows,30),
  prefs, chartScale,
  priceMode:x=>["forward","source","backward"].includes(x),
  screenCapRange:capRange,
  reviewProgress:progress,
  showSignals:x=>typeof x==="boolean"
};
function valid(change) {
  return keys(change,["revision","request","fields"]) && Number.isSafeInteger(change.revision) &&
    change.revision>=0 && typeof change.request==="string" && uuid.test(change.request) &&
    keys(change.fields,Object.keys(validators)) && Object.keys(change.fields).length>0 &&
    Object.entries(change.fields).every(([k,v])=>validators[k](v));
}

export async function profileRequest(req,env,store,headers) {
  const fail=status=>new Response(null,{status,headers});
  const post=req.method==="POST";
  if(!post && req.method!=="GET")return fail(405);
  if(new URL(req.url).search)return fail(400);
  const session=await sessionId(req,env);
  if(!session || req.headers.get("Sec-Fetch-Mode")==="navigate")return fail(401);
  if(req.headers.get("X-Atlas-Request")!=="profile" ||
     (req.headers.has("Sec-Fetch-Site") && req.headers.get("Sec-Fetch-Site")!=="same-origin") ||
     (req.headers.has("Origin") && req.headers.get("Origin")!==new URL(req.url).origin))return fail(403);
  const tag=req.headers.get("X-Dream-Profile");
  if(!tag || !uuid.test(tag))return fail(403);
  let change=null;
  if(post) {
    if(!sameSite(req,"profile")||req.headers.has("Content-Encoding"))return fail(403);
    if(req.headers.get("Content-Type")?.split(";")[0].trim()!=="application/json")return fail(415);
    const length=Number(req.headers.get("Content-Length"));
    if(!Number.isSafeInteger(length)||length<1||length>maxBytes)return fail(413);
    try{change=await readAuthJson(req,length)}catch{return fail(400)}
    if(!valid(change))return fail(422);
  }
  const check=req.headers.get("X-Dream-Version");
  const result=await store.syncProfile(session,tag,change,check);
  if(!result.value)return fail(result.code);
  return Response.json(result.value,{status:result.code,headers});
}
