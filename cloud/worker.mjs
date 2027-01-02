import { DurableObject } from "cloudflare:workers";
import { minutes, validMinuteQuery } from "./intraday.mjs";
import { liveRequest, liveDirectory, validHours } from "./live.mjs";
import { indexSymbol, loadBytes } from "./quote-feed.mjs";
import { valuations, validValuationQuery } from "./valuation.mjs";
import { companyLogo } from "./logos.mjs";
import {profileRequest} from "./profile.mjs";
import {createSecurityLog} from "./security.mjs";
import {withinLimit, reportDenial} from "./limits.mjs";
import { ENTRY_SECONDS, SESSION_SECONDS, digest, matchesHash, sessionId, loginPage,
  signIn, signOut, signedOut, sameSite } from "./access.mjs";

const MAX_BLOCK = 4 * 1024 * 1024;
const enc = new TextEncoder(), dec = new TextDecoder("utf-8", { fatal: true });
const hashPattern = /^[a-f0-9]{64}$/;
const idPattern = /^[si]:[A-Z0-9.$_^-]{1,25}$/;
const paths = {
  "/api/health": "health", "/api/instruments": "instruments", "/api/quotes": "quotes",
  "/api/market-caps": "market-caps", "/api/screen": "screen", "/api/sparks": "sparks",
};
const types = {
  html: "text/html; charset=utf-8", js: "text/javascript; charset=utf-8",
  css: "text/css; charset=utf-8", json: "application/json; charset=utf-8",
  ico: "image/x-icon", svg: "image/svg+xml",
};
const baseResources = [
  "app.css", "app.js", "chart.js", "company-names.local.json", "dream.ico",
  "dream.svg", "icons.js", "index.html", "names.js", "quotes.js",
  "screen.css", "screen.js", "watchlist.js", "sessions.js", "intraday.js", "intraday.css",
];
// Sites published before the clocks or valuation panel remain readable.
const clockResources = ["clocks.js", "zone-map.js", "timezones.json"];
const updateResources = ["market-sync.js", "updates.js"];
const reviewResources = ["review.js", "review.css"];
const resources = new Set([...baseResources, "valuation.js", "profile.js", "live.js", ...clockResources, ...updateResources, ...reviewResources]);
const slots = ["site", "api", ...Array.from({length: 256}, (_, i) => "h"+i),
  ...Array.from({length: 16}, (_, i) => "d"+i)];
const allow = new Set(slots);
const periodPattern = /^20\d\d[1-4]$/;
const quarterSlot = /^q20\d\d[1-4]-(?:[0-9]|1[0-5])$/;
const allowedSlot = slot => slot==="closing" || allow.has(slot) || quarterSlot.test(slot);
const manifestKey = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const headers = {
  "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
  "Cross-Origin-Resource-Policy": "same-origin",
  "Cross-Origin-Opener-Policy": "same-origin",
  "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "X-Robots-Tag": "noindex, nofollow, noarchive",
  "Strict-Transport-Security": "max-age=31536000",
};
// Only the authenticated, top-level trading page may ask the browser for location.
const terminalHeaders = {...headers, "Permissions-Policy": "camera=(), microphone=(), geolocation=(self)"};

function networkZone(value) {
  if (typeof value!=="string" || value.length>80 ||
      !/^(?:UTC|GMT|[A-Za-z]+(?:\/[A-Za-z0-9_+-]+){1,2})$/.test(value)) return null;
  try {
    new Intl.DateTimeFormat("en",{timeZone:value});
    return value;
  } catch { return null; }
}

function bucket(s, count) {
  let n=0;
  for (const c of s) n=(n*31+c.charCodeAt(0))%count;
  return n;
}
function error(code) {
  return new Response(null,{status:code,headers});
}
function json(value, status=200, revision) {
  return Response.json(value,{status,headers:revision?{...headers,"X-Dream-Revision":revision}:headers});
}
function identifySlot(slot, key) {
  if (slot==="site") return resources.has(key);
  if (slot==="closing") return key==="bars";
  if (slot==="api") return Object.values(paths).includes(key) || (key.startsWith("l:s:") && idPattern.test(key.slice(2)));
  if (slot.startsWith("h")) return idPattern.test(key)&&"h"+bucket(key,256)===slot;
  if (slot.startsWith("q")) return idPattern.test(key)&&bucket(key,16)===Number(slot.slice(7));
  if (key==="@parts") return true;
  const ticker=key.slice(2);
  return /^(r:[si]:|a:s:)/.test(key)&&idPattern.test(ticker)&&"d"+bucket(ticker,16)===slot;
}
// Bind each directory to the exact quarter blobs it references. Older manifests
// still carry the global generation in their per-ticker records.
function directoryStamp(fields,bytes,offset) {
  function read(name) {
    const [start,size]=fields[name];
    return JSON.parse(dec.decode(new Uint8Array(bytes,offset+start,size)));
  }
  const linked=Object.hasOwn(fields,"@parts"), used=new Set();
  let generation;
  for (const name of Object.keys(fields)) {
    if (name.startsWith("a:")&&!fields["r:"+name.slice(2)]) throw Error("actions");
    if (!name.startsWith("r:")) continue;
    const data=read(name), id=name.slice(2);
    if (data.id!==id||!Number.isSafeInteger(data.base)||data.base<0) throw Error("symbol");
    if (!linked) {
      if (!Number.isSafeInteger(data.version)||!Array.isArray(data.rows)||
          (generation!==undefined&&generation!==data.version)) throw Error("version");
      generation=data.version;
      continue;
    }
    if (!Array.isArray(data.segments)||(!data.base&&!data.segments.length)||
        "rows" in data||"version" in data||(id.startsWith("s:")&&!fields["a:"+id])) throw Error("series");
    let prev="";
    for (const q of data.segments) {
      if (typeof q!=="string"||!periodPattern.test(q)||q<=prev) throw Error("period");
      used.add(q);
      prev=q;
    }
  }
  if (!linked) return "v1:"+generation;
  const parts=read("@parts");
  if (!parts||typeof parts!=="object"||Array.isArray(parts)||Object.keys(parts).length!==used.size||
      [...used].some(q=>!hashPattern.test(parts[q]))) throw Error("links");
  return JSON.stringify(parts);
}
function split(slot, bytes) {
  if (bytes.byteLength<6||bytes.byteLength>MAX_BLOCK) throw Error("block");
  const n=new DataView(bytes).getUint32(0);
  if (n>131072||n+4>bytes.byteLength) throw Error("index");
  const header=dec.decode(new Uint8Array(bytes,4,n)), fields=JSON.parse(header);
  if (!fields||Array.isArray(fields)||typeof fields!=="object") throw Error("header");
  let length=0;
  for (const [key,value] of Object.entries(fields)) {
    if (!identifySlot(slot,key)||!Array.isArray(value)||value.length!==2||
      value[0]!==length||!Number.isInteger(value[1])||value[1]<1) throw Error("field");
    length+=value[1];
  }
  if (length+n+4!==bytes.byteLength) throw Error("size");
  if (slot==="site" && baseResources.some(name=>!fields[name])) throw Error("site");
  if (slot==="site") for (const group of [clockResources,updateResources,reviewResources]) {
    if (group.some(name=>fields[name]) && group.some(name=>!fields[name]))throw Error("incomplete resources");
  }
  if (slot==="api" && Object.values(paths).some(name=>!fields[name])) throw Error("api");
  if (slot==="closing") {
    const body=new Uint8Array(bytes,n+4);
    if (!fields.bars||body.length<20||body[0]!==31||body[1]!==139||body[2]!==8) throw Error("closing");
  }
  const stamp=slot[0]==="d"?directoryStamp(fields,bytes,n+4):"";
  return {header,offset:n+4,stamp,keys:Object.keys(fields).filter(k=>!k.startsWith("a:")&&k!=="@parts").length};
}

function validSchedule(update,day) {
  // Already published snapshots predate the forward schedule.
  if(update?.deadlines===undefined)return true;
  const list=update.deadlines;
  return Array.isArray(list)&&list.length>0&&list.length<=100&&
    (!update.next||update.next===list[0]?.[1])&&
    list.every((r,i)=>Array.isArray(r)&&r.length===2&&/^\d{4}-\d\d-\d\d$/.test(r[0])&&
      r[0]>(i?list[i-1][0]:day)&&Number.isSafeInteger(r[1])&&r[1]>0&&
      new Date(r[1]*1000).toJSON()?.slice(0,10)===r[0]);
}

function currentStatus(m) {
  const now=Math.floor(Date.now()/1000),{asof,update:stored}=m.info;
  const {deadlines=[],...fields}=stored;
  const cloud={saved:m.saved,revision:m.revision,source:m.info.source||""};
  // A new market snapshot may reuse the exact same website. Only the site
  // block tells an open tab whether its document belongs to another build.
  if(m.active?.site)cloud.site=m.active.site;
  const screen={...m.info.screen,cloud,running:false,retryIn:null};
  const update={...fields,cloud,screening:screen,queued:false,running:false};
  // US regular close + 30 min is always on the same UTC calendar day.
  const due=deadlines.filter(r=>r[1]<=now).at(-1);
  const next=deadlines.find(r=>r[1]>now);
  const legacy=!deadlines.length&&Number.isSafeInteger(fields.next)&&fields.next>0&&fields.next<=now;
  const day=due?.[0]||(legacy?new Date(fields.next*1000).toJSON()?.slice(0,10):null);
  const stages=Array.isArray(fields.stages)?fields.stages:[];
  const step=screen.step??fields.step??0;
  const missed=stages.slice(step).filter(s=>s.at+900<=now).at(-1);
  const lateFinal=screen.preliminary&&step<4&&stages[3]?.at+900<=now;
  const overdue=day>asof;
  if(overdue||missed) {
    const preview=overdue&&m.info.closing?.day===day ? m.info.closing : null;
    const message=preview?day+' 已有收盘预览，复权清单截至 '+preview.ledgerThrough+'，选股等待核验':
      overdue?'云端日线未更新，仍为 '+asof+'，应至少更新至 '+day:
      '云端未收到 '+asof+' '+missed.name+' 的核验结果';
    update.phase='error';
    update.overdue=overdue?'market':lateFinal?'final':'review';
    update.error=[message,fields.error].filter(Boolean).join(' · ');
    update.message='请检查云端更新任务或发布记录';
    if(preview) {
      const {day,stocks,indices,step,version,ledgerThrough,stages,checked}=preview;
      update.preview={day,stocks,indices,step,version,ledgerThrough,stages,checked};
      update.message='预览仅含源行情，复权和当日选股尚未就绪';
      update.error=message;
    }
    update.retry=null;
    if(overdue)update.next=next?.[1]||null;
    screen.notice=message;
    if(overdue||lateFinal)Object.assign(screen,{
      ready:false,stale:true,waiting:overdue,expectedDay:overdue?day:asof,error:message
    });
  }
  return update;
}

function validInfo(info) {
  return info&&Number.isSafeInteger(info.count)&&info.count>0&&
    Number.isSafeInteger(info.version)&&info.version>=0&&/^\d{4}-\d\d-\d\d$/.test(info.asof)&&
    typeof info.identity==="string"&&typeof info.basis==="string"&&
    info.update?.version===info.version&&info.screen?.version===info.version&&
    info.update.identityRevision===info.identity&&info.update.basisRevision===info.basis&&
    info.screen.ready&&!info.screen.stale&&Number.isSafeInteger(info.screen.generated)&&
    (info.layout===undefined||(info.layout===2&&info.screen.day===info.asof&&info.update.day===info.asof&&
      info.screen.reportVersion===info.version&&typeof info.screen.preliminary==="boolean"&&
      (info.screen.preliminary||info.screen.step===4&&info.hasCaps===true)&&
      /^\d{4}-\d\d-\d\d$/.test(info.ledgerThrough)&&info.ledgerThrough>=info.asof))&&
    validSchedule(info.update,info.asof)&&validHours(info)&&!info.update.running&&!info.screen.running;
}

// A transport retry can reorder JSON object keys, but cannot replace content
// under an already acknowledged revision. Array order remains significant.
function sameJSON(a,b) {
  if (a===b) return true;
  if (!a || !b || typeof a!=="object" || typeof b!=="object" || Array.isArray(a)!==Array.isArray(b))
    return false;
  const keys=Object.keys(a);
  return keys.length===Object.keys(b).length &&
    keys.every(k=>Object.hasOwn(b,k) && sameJSON(a[k],b[k]));
}

// A delayed ledger can leave several raw sessions over an immutable market.
// The exact intervening calendar is fixed by the existing published schedule.
function validClosing(old,info,active) {
  const p=info.closing, prior=old?.info.closing;
  if (!Object.hasOwn(info,"closing"))
    return !Object.hasOwn(active,"closing")&&(!prior||info.asof>=prior.day&&info.version>=prior.version);
  if (!p||!old||info.layout!==2||!hashPattern.test(p.digest)||p.digest!==active.closing||
      !/^[a-f0-9]{40}$/.test(info.source)||!/^[a-f0-9]{40}$/.test(p.baseSource)||
      p.baseSource!==(prior?.baseSource||old.info.source)) return false;
  const now=Math.floor(Date.now()/1000);
  const elapsed=(old.info.update.deadlines||[]).filter(([,time])=>time<=now);
  const due=elapsed.at(-1),trail=Object.hasOwn(p,"trail")?p.trail:[];
  if (!due||p.day!==due[0]||p.baseDay!==info.asof||
      !Array.isArray(trail)||trail.length!==elapsed.length-1||trail.some((day,i)=>day!==elapsed[i][0])||
      !/^\d{4}-\d\d-\d\d$/.test(p.ledgerThrough)||p.ledgerThrough<info.asof||p.ledgerThrough>=p.day||
      !Number.isSafeInteger(p.step)||p.step<1||p.step>4||!Number.isSafeInteger(p.version)||
      p.version<=info.version||!Number.isSafeInteger(p.stocks)||p.stocks<1||
      !Number.isSafeInteger(p.indices)||p.indices<0||p.stocks+p.indices>info.count||
      !Number.isSafeInteger(p.checked)||p.checked<due[1]||p.checked>now+60||
      !Array.isArray(p.stages)||p.stages.length!==4||p.stages[0]?.at!==due[1]||
      !p.stages.every((s,i)=>typeof s?.name==="string"&&Number.isSafeInteger(s.at)&&
        (!i||s.at>p.stages[i-1].at)&&(i>=p.step||s.at<=p.checked))||
      (prior&&(p.day<prior.day||p.version<prior.version||p.checked<prior.checked||
        p.ledgerThrough<prior.ledgerThrough||
        (p.day===prior.day?p.step<prior.step:p.version===prior.version||p.digest===prior.digest)))) return false;
  const baseInfo=({closing,source,...rest})=>rest;
  const baseBlocks=({closing,site,...rest})=>rest;
  return sameJSON(baseInfo(info),baseInfo(old.info))&&sameJSON(baseBlocks(active),baseBlocks(old.active));
}

// One SQLite object per private terminal. All related rows and the active pointer
// are switched in one transaction. No external calls inside that transaction.
export class TerminalStore extends DurableObject {
  #market;
  #audit;

  constructor(ctx, env) {
    super(ctx,env);
    this.db=ctx.storage.sql;
    this.#audit=createSecurityLog(this.db);
    ctx.blockConcurrencyWhile(async()=>{
      this.db.exec("CREATE TABLE IF NOT EXISTS google_sessions (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)");
      this.db.exec("CREATE TABLE IF NOT EXISTS profile_sessions (digest TEXT PRIMARY KEY, account TEXT NOT NULL, original INTEGER NOT NULL)");
      this.db.exec("CREATE TABLE IF NOT EXISTS terminal_entries (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL, animate INTEGER NOT NULL)");
      this.db.exec("CREATE TABLE IF NOT EXISTS used_challenges (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)");
      this.db.exec("CREATE TABLE IF NOT EXISTS control (k TEXT PRIMARY KEY, v TEXT NOT NULL)");
      this.db.exec("CREATE TABLE IF NOT EXISTS blocks (slot TEXT NOT NULL, digest TEXT NOT NULL, stamp TEXT NOT NULL, entries INTEGER NOT NULL, idx TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(slot,digest))");
    });
  }
  #value(key) {
    const row=this.db.exec("SELECT v FROM control WHERE k=?",key).toArray()[0];
    return row ? JSON.parse(row.v) : null;
  }
  #write(key,value) {
    this.db.exec("INSERT INTO control(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",key,JSON.stringify(value));
  }
  recordDenial(kind) {
    if (["login_failed","login_limited","api_limited","publish_denied","publish_failed"].includes(kind))
      this.#audit.record(kind);
  }
  openSession(nonce, session, animate, account, original, previous="") {
    if (!hashPattern.test(session) || !hashPattern.test(nonce) || !hashPattern.test(account)) return false;
    const now = Math.floor(Date.now() / 1000);
    const opened=this.ctx.storage.transactionSync(() => {
      this.db.exec("DELETE FROM used_challenges WHERE expires<=?", now);
      if (this.db.exec("SELECT 1 FROM used_challenges WHERE digest=?", nonce).toArray().length) return false;
      // A Google ID token is valid for at most one hour. Never store it.
      this.db.exec("INSERT INTO used_challenges VALUES (?,?)", nonce, now+3601);
      // This browser is replacing its cookie, including on an account switch.
      // Retire the old session only inside a successful exchange.
      if (hashPattern.test(previous)) this.#forgetSession(previous);
      this.db.exec("DELETE FROM google_sessions WHERE expires<=?", now);
      this.db.exec("DELETE FROM profile_sessions WHERE digest NOT IN (SELECT digest FROM google_sessions)");
      this.db.exec("INSERT INTO google_sessions VALUES (?,?)", session, now+SESSION_SECONDS);
      this.db.exec("INSERT INTO profile_sessions VALUES (?,?,?)", session,account,original?1:0);
      if (!this.#value("profile:"+account)) {
        this.#write("profile:"+account,{tag:crypto.randomUUID(),revision:0,fields:{},seen:[]});
      }
      this.db.exec("DELETE FROM terminal_entries WHERE expires<=?", now);
      this.db.exec("INSERT INTO terminal_entries VALUES (?,?,?)", session, now+ENTRY_SECONDS, animate ? 1 : 0);
      return true;
    });
    if (opened) this.#audit.record("login_ok");
    return opened;
  }
  signedIn(session) {
    return this.#sessionExpiry(session)>0;
  }
  #sessionExpiry(session) {
    if (!hashPattern.test(session)) return 0;
    return this.db.exec("SELECT expires FROM google_sessions WHERE digest=? AND expires>?",
      session, Math.floor(Date.now()/1000)).toArray()[0]?.expires ?? 0;
  }
  enter(session) {
    if (!hashPattern.test(session)) return null;
    const now = Math.floor(Date.now()/1000);
    const entry=this.ctx.storage.transactionSync(() => {
      // A session can load data, but never grant a second document, even when
      // two navigations arrive together or the browser restores its cookies.
      const row=this.db.exec(`SELECT e.animate,p.account,p.original FROM terminal_entries e
        JOIN google_sessions s ON e.digest=s.digest
        JOIN profile_sessions p ON p.digest=s.digest
        WHERE e.digest=? AND e.expires>? AND s.expires>?`,session,now,now).toArray()[0];
      if (!row) return null;
      this.db.exec("DELETE FROM terminal_entries WHERE digest=?", session);
      const {tag,revision,fields}=this.#value("profile:"+row.account);
      return {animate:row.animate===1,profile:{tag,revision,fields,legacy:row.original===1}};
    });
    return entry && {...entry,reply:this.#read("/", "index.html")};
  }
  syncProfile(session,tag,change,check) {
    if(!change){
      // A normal poll needs a single SQLite statement. Check the account
      // before the version, and leave unchanged profile JSON inside SQLite.
      const row=this.db.exec(`SELECT CASE
          WHEN json_extract(c.v,'$.tag') IS NOT ? THEN 412
          WHEN CAST(json_extract(c.v,'$.revision') AS TEXT)=? THEN 204
          ELSE c.v END AS result
        FROM profile_sessions p JOIN google_sessions s ON p.digest=s.digest
        JOIN control c ON c.k='profile:'||p.account
        WHERE p.digest=? AND s.expires>?`,tag,check??null,session,Math.floor(Date.now()/1000)).toArray()[0];
      if(!row)return {code:401};
      if(typeof row.result==="number")return {code:row.result};
      const {revision,fields}=JSON.parse(row.result);
      return {code:200,value:{tag,revision,fields}};
    }
    return this.ctx.storage.transactionSync(()=>{
      const link=this.db.exec(`SELECT p.account FROM profile_sessions p
        JOIN google_sessions s ON s.digest=p.digest
        WHERE p.digest=? AND s.expires>?`,session,Math.floor(Date.now()/1000)).toArray()[0];
      if(!link)return {code:401};
      const key="profile:"+link.account, profile=this.#value(key);
      // An older tab can now have the cookie of a different account. Never
      // return the new account's data or accept the old document's changes.
      if(profile.tag!==tag)return {code:412};
      let code=200;
      if(!profile.seen.includes(change.request)){
        if(change.revision!==profile.revision)code=409;
        else {
          Object.assign(profile.fields,change.fields);
          profile.revision++;
          profile.seen=[change.request,...profile.seen.slice(0,63)];
          this.#write(key,profile);
        }
      }
      return {code,value:{tag,revision:profile.revision,fields:profile.fields}};
    });
  }
  #forgetSession(session) {
    this.db.exec("DELETE FROM terminal_entries WHERE digest=?", session);
    this.db.exec("DELETE FROM profile_sessions WHERE digest=?", session);
    this.db.exec("DELETE FROM google_sessions WHERE digest=?", session);
  }
  closeSession(session, tag) {
    if (!hashPattern.test(session)) return false;
    return this.ctx.storage.transactionSync(() => {
      if(tag){
        const link=this.db.exec("SELECT account FROM profile_sessions WHERE digest=?",session).toArray()[0];
        if(link&&this.#value("profile:"+link.account)?.tag!==tag)return false;
      }
      this.#forgetSession(session);
      return true;
    });
  }
  security(session, tag, revoke) {
    if (!hashPattern.test(session)) return {code:401};
    const now=Math.floor(Date.now()/1000);
    let owner=false;
    const result=this.ctx.storage.transactionSync(()=>{
      const p=this.db.exec(`SELECT p.account,p.original,json_extract(c.v,'$.tag') AS tag
        FROM profile_sessions p JOIN google_sessions s ON s.digest=p.digest
        JOIN control c ON c.k='profile:'||p.account
        WHERE p.digest=? AND s.expires>?`,session,now).toArray()[0];
      if (!p) return {code:401};
      if (p.tag!==tag) return {code:412};
      if (revoke!==null) {
        if (revoke!=="others" && revoke!=="all") return {code:400};
        // Keep the mapping until both session and one-use entry are gone.
        const filter=" WHERE account=? AND (?=1 OR digest<>?)";
        const targets=" WHERE digest IN (SELECT digest FROM profile_sessions"+filter+")";
        const args=[p.account,revoke==="all"?1:0,session];
        this.db.exec("DELETE FROM terminal_entries"+targets,...args);
        this.db.exec("DELETE FROM google_sessions"+targets,...args);
        this.db.exec("DELETE FROM profile_sessions"+filter,...args);
        return {code:204};
      }
      const rows=this.db.exec(`SELECT s.digest=? AS current,s.expires,COUNT(*) OVER () AS total
        FROM profile_sessions p JOIN google_sessions s ON s.digest=p.digest
        WHERE p.account=? AND s.expires>?
        ORDER BY current DESC,s.expires DESC,s.digest LIMIT 20`,session,p.account,now).toArray();
      // Sessions have a fixed lifetime. Existing rows need no schema change.
      const sessions=rows.map(({current,expires})=>({current:current===1,created:expires-SESSION_SECONDS,expires}));
      owner=p.original===1;
      return {code:200,value:{count:rows[0].total,sessions,audit:null}};
    });
    // The log is advisory. Do not join its writes to the revocation transaction.
    if (result.code===204) this.#audit.record(revoke==="all"?"revoke_all":"revoke_others");
    if (owner) result.value.audit=this.#audit.summary();
    return result;
  }
  state() {
    // Reuse the publisher's normal inventory checks, including no-change days.
    this.#audit.review();
    // Publication receipts are checked against storage, independent of any warm reader.
    const m=this.#value("snapshot");
    const inventory=this.db.exec("SELECT slot,digest,stamp,length(body) as bytes FROM blocks").toArray();
    return {revision:m?.revision||"",info:m?.info||null,active:m?.active||{},inventory,
      size:this.db.databaseSize};
  }
  store(slot, sum, stamp, bytes) {
    if (!allowedSlot(slot)||!hashPattern.test(sum)||(slot[0]==="h"?!hashPattern.test(stamp):stamp!==""))
      return 400;
    let parts;
    try { parts=split(slot, bytes); } catch { return 422; }
    const current=this.#currentMarket()?.snapshot.active[slot]||"";
    this.ctx.storage.transactionSync(()=>{
      // An active digest can outlive its row. Restore only that row on retry,
      // leaving any independently staged replacement in this slot intact.
      if (current!==sum) this.db.exec("DELETE FROM blocks WHERE slot=? AND digest<>?",slot,current);
      this.db.exec("INSERT INTO blocks VALUES(?,?,?,?,?,?) ON CONFLICT(slot,digest) DO NOTHING",
        slot,sum,parts.stamp||stamp,parts.keys,parts.header,bytes.slice(parts.offset));
    });
    return 200;
  }
  #storedBlocks(active) {
    const inventory=this.db.exec("SELECT slot,digest,entries,stamp FROM blocks").toArray();
    const found=inventory.filter(row=>active[row.slot]===row.digest);
    return found.length===Object.keys(active).length ? {inventory,found} : null;
  }
  publish(payload) {
    const {previous,revision,active,info}=payload;
    const old=this.#value("snapshot");
    if (old && old.revision===revision) {
      if (!sameJSON(old.active,active)||!sameJSON(old.info,info)) return 409;
      return this.#storedBlocks(active) ? 200 : 422;
    }
    if (!validInfo(info)||!active||!manifestKey.test(revision)||
        Object.keys(active).some(k=>!allowedSlot(k)||!hashPattern.test(active[k])))
      return 422;
    if (previous!==(old?.revision||"")) return 409;
    if (!validClosing(old,info,active)) return 409;
    if (old && info.asof===old.info.asof && old.info.hasCaps && !info.hasCaps) return 409;
    if (old && old.info.layout===2 && info.layout!==2) return 409;
    if (old && info.asof===old.info.asof && old.info.screen.preliminary===false &&
        info.screen.preliminary!==false) return 409;
    if (old&&(info.asof<old.info.asof||info.version<old.info.version||
        info.screen.generated<old.info.screen.generated)) return 409;
    const stored=this.#storedBlocks(active);
    if (!stored||slots.some(key=>!hashPattern.test(active[key]))) return 422;
    const {inventory,found}=stored;
    if (found.reduce((n,row)=>n+(row.slot[0]==="d"?row.entries:0),0)!==info.count) return 422;
    let linked=0;
    for (const row of found) if (row.slot[0]==="d") {
      if (info.layout!==2) {
        if (row.stamp!=="v1:"+info.version) return 422;
        continue;
      }
      if (!row.stamp.startsWith("{")) return 422;
      for (const [period,sum] of Object.entries(JSON.parse(row.stamp))) {
        if (active["q"+period+"-"+row.slot.slice(1)]!==sum) return 422;
        linked++;
      }
    }
    if (found.length!==slots.length+linked+(info.closing?1:0)) return 422;
    this.ctx.storage.transactionSync(()=>{
      this.#write("snapshot",{revision,info,active,saved:Date.now()});
      for (const row of inventory) {
        if (active[row.slot]!==row.digest)
          this.db.exec("DELETE FROM blocks WHERE slot=? AND digest=?",row.slot,row.digest);
      }
    });
    // Only a committed publication changes the active manifest. Staging and
    // failed or conflicting publishes must leave the current reader intact.
    this.#market=undefined;
    if (old?.info?.source!==info.source || old?.active?.site!==active.site)
      this.#audit.record("publish_changed",info.source);
    return 200;
  }
  read(session,route,key) {
    // Authentication and the subsequent read share one synchronous RPC.
    const expires=this.#sessionExpiry(session);
    if (!expires) return {code:401};
    const result=this.#read(route,key);
    if (route==="/api/live" && !result.code) result.expires=expires;
    return result;
  }
  #currentMarket() {
    // null is a known empty store while staging the first release.
    if (this.#market===undefined) {
      const snapshot=this.#value("snapshot");
      this.#market=snapshot ? new PublishedMarket(this.db,snapshot) : null;
    }
    return this.#market;
  }
  #read(route,key) {
    return this.#currentMarket()?.read(route,key) ?? {code:503};
  }
}

// One immutable publication per reader. Cache only its parsed indexes, never
// account data, authorization decisions, computed deadlines or payload bytes.
const INDEX_BUDGET = 512 * 1024; // encoded index characters, not JS heap bytes
class PublishedMarket {
  #indexes=new Map();
  #size=0;

  constructor(db,snapshot) {
    this.db=db;
    this.snapshot=snapshot;
  }
  #part(slot,key) {
    const sum=this.snapshot.active[slot];
    if (!sum) return null;
    let entry=this.#indexes.get(slot);
    if (entry) this.#indexes.delete(slot);
    else {
      const row=this.db.exec("SELECT idx FROM blocks WHERE slot=? AND digest=?",slot,sum).toArray()[0];
      if (!row) return null;
      entry={index:JSON.parse(row.idx),size:row.idx.length};
      // A validated block has at most 128 KiB of index. Evict least recently used first.
      while (this.#size+entry.size>INDEX_BUDGET && this.#indexes.size) {
        const oldest=this.#indexes.keys().next().value;
        this.#size-=this.#indexes.get(oldest).size;
        this.#indexes.delete(oldest);
      }
      this.#size+=entry.size;
    }
    this.#indexes.set(slot,entry);
    const {index}=entry;
    if (!Object.hasOwn(index,key)) return null;
    const [offset,length]=index[key];
    return this.db.exec("SELECT substr(body,?,?) AS part FROM blocks WHERE slot=? AND digest=?",
      offset+1,length,slot,sum).toArray()[0]?.part ?? null;
  }
  read(route, key) {
    const m=this.snapshot;
    if (route==="/api/live") return liveDirectory(m,key,id=>{
      const bytes=this.#part("d"+bucket(id,16),"r:"+id);
      return bytes && JSON.parse(dec.decode(bytes));
    });
    if (route==="/api/update/status"||route==="/api/screen/status") {
      const update=currentStatus(m);
      return {value:route==="/api/screen/status"?update.screening:update,revision:m.revision};
    }
    if(route==="/api/screen"&&currentStatus(m).screening.stale)return {code:409};
    if (route==="/api/logo") {
      const logo=this.#part("api","l:"+key);
      return logo ? {asset:JSON.parse(dec.decode(logo)),revision:m.revision} : {code:404};
    }
    if (route==="/api/bars" || route==="/api/intraday" || route==="/api/valuation") {
      const fields=this.#part("d"+bucket(key,16),"r:"+key);
      if (!fields) return {code:404};
      const meta=JSON.parse(dec.decode(fields));
      if (route!=="/api/bars") {
        // Published index headers have a null securityId and no stock eligibility flag.
        const allowed=indexSymbol(key) ? route==="/api/intraday" && meta.securityId===null :
          key.startsWith("s:") && meta.securityId && meta.intraday===true;
        if (meta.id!==key || !allowed) return {code:404};
        return {id:key,securityId:meta.securityId,version:m.info.version,revision:m.revision};
      }
      const segments=[];
      if (m.info.layout===2) {
        meta.version=m.info.version;
        for (const period of meta.segments) {
          const slice=this.#part("q"+period+"-"+bucket(key,16),key);
          if (!slice) return {code:503};
          segments.push(slice);
        }
      }
      if (meta.id!==key||meta.version!==m.info.version) return {code:503};
      const base=meta.base ? this.#part("h"+bucket(key,256),key) : null;
      if (meta.base&&!base) return {code:503};
      return {meta,base,segments,revision:m.revision};
    }
    let bytes;
    if (route==="/api/actions") {
      bytes=this.#part("d"+bucket(key,16),"a:"+key);
      if (m.info.layout===2 && bytes) {
        return {ledger:bytes,revision:m.revision,fields:{version:m.info.version,revision:m.info.basis,
          identityRevision:m.info.identity,through:m.info.ledgerThrough}};
      }
    }
    else if (route==="/api/close-preview") {
      if (!currentStatus(m).preview) return {code:404};
      bytes=this.#part("closing","bars");
    }
    else if (Object.hasOwn(paths,route)) bytes=this.#part("api",paths[route]);
    else bytes=this.#part("site",key);
    if (bytes&&route==="/"&&key==="index.html")
      return {bytes,revision:m.revision,site:m.active.site};
    if (bytes&&route==="/api/instruments"&&m.info.closing&&currentStatus(m).preview)
      return {bytes,revision:m.revision,preview:m.info.closing.day};
    return bytes?{bytes,revision:m.revision}:{code:404};
  }
}

function inflate(blob) {
  return new Response(new Blob([blob]).stream().pipeThrough(new DecompressionStream("gzip")));
}
async function serveBars({meta,base,segments,revision}) {
  const {id,securityId,version,rows}=meta;
  const prefix=JSON.stringify({id,securityId,version}).slice(0,-1)+',"rows":[';
  const result=[prefix];
  if (base) result.push(await inflate(base).arrayBuffer());
  for (const segment of segments) {
    if (result.length>1) result.push(",");
    result.push(await inflate(segment).arrayBuffer());
  }
  if (rows?.length) {
    if (base) result.push(",");
    result.push(JSON.stringify(rows).slice(1,-1));
  }
  result.push("]}");
  return new Response(new Blob(result),{headers:{...headers,"Content-Type":types.json,"X-Dream-Revision":revision}});
}

async function bridge(request, env, path, stub) {
  if (request.method!=="POST"||request.headers.get("Origin")||
      request.headers.get("Content-Encoding")) return error(403);
  const auth=/^Bearer ([a-zA-Z0-9_-]{43})$/.exec(request.headers.get("Authorization")||"");
  if (!auth) return error(401);
  const sig=await digest(enc.encode(auth[1]));
  if (!matchesHash(sig, env.PUBLISH_HASH)) return error(401);
  const length=request.headers.get("Content-Length");
  if (!length||!/^\d+$/.test(length)||Number(length)>MAX_BLOCK) return error(413);
  if (path==="/bridge/nasdaq-close") {
    // One fixed, public provider request. No URL, input, cookies, publisher
    // credentials or session data are passed to Nasdaq. Validation stays in Dot.
    if (new URL(request.url).search||length!=="2"||await request.text()!=="{}") return error(400);
    const url="https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&offset=0&download=true";
    try {
      const bytes=await loadBytes(url,"Mozilla/5.0",8*1024*1024,20000);
      return new Response(bytes,{headers:{...headers,"Content-Type":"application/octet-stream"}});
    } catch { return error(502); }
  }
  if (path==="/bridge/state") return json(await stub.state());
  if (path==="/bridge/block") {
    const slot=request.headers.get("X-Block"), expected=request.headers.get("X-Digest");
    if (!allowedSlot(slot)) return error(403);
    const data=await request.arrayBuffer();
    if (!hashPattern.test(expected)||await digest(data)!==expected) return error(422);
    const code=await stub.store(slot,expected,request.headers.get("X-History")||"",data);
    return code===200?json({digest:expected}):error(code);
  }
  if (Number(length)>160000) return error(413);
  let msg;
  try { msg=await request.json(); } catch { return error(400); }
  if (!msg||typeof msg!=="object"||Array.isArray(msg)) return error(400);
  if (path==="/bridge/publish") {
    const code=await stub.publish(msg);
    return code===200?json({revision:msg.revision}):error(code);
  }
  return error(404);
}

// Parse at the edge. Only validated keys cross the RPC boundary, and even
// errors for private resources require a current session before disclosure.
function resource(url) {
  const {pathname:path,searchParams:params}=url;
  let key=path.slice(1), type=types.json;
  if (path==="/api/logo") {
    const id=params.get("id"), tag=params.get("v");
    if (params.size!==2 || !id?.startsWith("s:") || !idPattern.test(id) ||
        !/^[A-Za-z0-9_-]{43}$/.test(tag)) return {code:400};
    return {key:id,tag};
  }
  if (path==="/api/intraday" || path==="/api/valuation") {
    const id=params.get("id"), feed=params.get("feed");
    const [valid,serve]=path==="/api/valuation"?[validValuationQuery,valuations]:[validMinuteQuery,minutes];
    if (params.size!==2||!valid(id,feed)) return {code:400};
    return {key:id,feed,serve};
  }
  if (path==="/api/bars"||path==="/api/actions") {
    key=params.get("id");
    if (params.size!==1||!idPattern.test(key)||(path.endsWith("actions")&&key[0]!=="s"))
      return {code:400};
  } else if (path==="/api/sparks") {
    if (params.size!==1||params.get("ids")!=="i:SPX,i:IXIC,i:DJI,i:NDX,i:VIX")
      return {code:400};
  } else if (url.search) return {code:400};
  else if (path==="/api/timezone") return {timeZone:true};
  else if (resources.has(key)) type=types[key.split(".").pop()];
  else if (!Object.hasOwn(paths,path)&&path!=="/api/update/status"&&path!=="/api/screen/status"&&path!=="/api/close-preview")
    return {code:404};
  return {key,type};
}

async function securityRequest(req,env,store,url) {
  const post=req.method==="POST", h=req.headers;
  if (!post && req.method!=="GET") return error(405);
  if (req.url.includes("?")) return error(400);
  const session=await sessionId(req,env);
  if (!session || h.get("Sec-Fetch-Mode")==="navigate") return error(401);
  const tag=h.get("X-Dream-Profile"), revoke=h.get("X-Dream-Revoke");
  if (!manifestKey.test(tag) || h.has("Content-Encoding") ||
      (post ? !sameSite(req,"update") :
        (h.has("Sec-Fetch-Site") && h.get("Sec-Fetch-Site")!=="same-origin") ||
        (h.has("Origin") && h.get("Origin")!==url.origin))) return error(403);
  if (post ? revoke!=="others" && revoke!=="all" : revoke!==null) return error(400);
  if ((h.has("Content-Length") && h.get("Content-Length")!=="0") || h.has("Transfer-Encoding")) return error(400);
  if (req.body) {
    const reader=req.body.getReader();
    try {
      if (!(await reader.read()).done) { await reader.cancel(); return error(400); }
    } catch { return error(400); }
    finally { reader.releaseLock(); }
  }
  const result=await store.security(session,tag,revoke);
  if (result.code===200) return json(result.value);
  if (result.code===204 && revoke==="all") return signedOut(req,headers);
  return new Response(null,{status:result.code,headers});
}

async function handle(request,env,ctx) {
  const url=new URL(request.url), path=url.pathname;
  if (url.protocol!=="https:" || url.host!==env.HOST || !env.WORKSPACE) return error(404);
  if (/^(?:SSLv|TLSv1(?:\.[01])?$)/.test(request.cf?.tlsVersion)) return error(403);
  const stub=env.STATE.getByName(env.WORKSPACE);
  // The publisher has independent authentication. Keep uploads and inventory
  // reads entirely outside interactive browser limits, even on a shared IP.
  if (path.startsWith("/bridge/")) {
    let reply;
    try { reply=await bridge(request,env,path,stub); }
    catch { reply=error(503); }
    if (reply.status===401 || reply.status===403)
      await reportDenial(env,stub,"publish_denied",ctx);
    else if (!reply.ok && (path==="/bridge/publish" || path==="/bridge/block"))
      await reportDenial(env,stub,"publish_failed",ctx);
    return reply;
  }
  if (!await withinLimit(request,env,path)) {
    await reportDenial(env,stub,path==="/auth/google"?"login_limited":"api_limited",ctx);
    return new Response(null,{status:429,headers:{...headers,"Retry-After":"60"}});
  }
  if (path==="/api/security") return securityRequest(request,env,stub,url);
  if (path==="/api/profile") return profileRequest(request,env,stub,headers);
  if (path==="/api/live") return liveRequest(request,await sessionId(request,env),stub,headers);
  if (path==="/auth/google" || path==="/logout") {
    if (request.method!=="POST" || url.search) return error(405);
    if (path==="/logout") return signOut(request,env,stub,headers);
    const reply=await signIn(request,env,stub,headers);
    // A stale challenge, a browser closing the popup or a Google outage
    // does not, by itself, indicate repeated verification failures.
    if (reply.status===403 && sameSite(request,"google") && !request.headers.has("Content-Encoding"))
      await reportDenial(env,stub,"login_failed",ctx);
    return reply;
  }
  // Login can update its own time zone without renewing the Google challenge.
  // The authenticated time-zone API and all site assets remain private.
  if (path==="/login" && request.method==="HEAD" && !url.search) {
    const zone=networkZone(request.cf?.timezone);
    return new Response(null,{status:204,headers:zone?{...headers,"X-Dream-Time-Zone":zone}:headers});
  }
  if (request.method!=="GET") return error(405);
  if (path==="/" || path==="/login" || path==="/index.html")
    return loginPage(request,env,headers,networkZone(request.cf?.timezone));
  const session=await sessionId(request,env);
  if (path==="/market") {
    const site=request.headers.get("Sec-Fetch-Site"), mode=request.headers.get("Sec-Fetch-Mode");
    const entry=session && !url.search && (!site || site==="same-origin") &&
      (!mode || mode==="navigate") && await stub.enter(session);
    // The redirect preserves a stock fragment without sending it to the server.
    if (!entry) return new Response(null,{status:303,headers:{...headers,Location:"/"}});
    const {reply}=entry;
    if (reply.code) return error(reply.code);
    let html=await inflate(reply.bytes).text();
    const placeholder='<meta name="dream-profile" content="">';
    // An older snapshot only knows this browser's original, unscoped settings.
    if(!entry.profile.legacy&&!html.includes(placeholder))return error(503);
    html=html.replace(placeholder,
      '<meta name="dream-profile" content="'+encodeURIComponent(JSON.stringify(entry.profile))+'">');
    if (typeof reply.site==="string"&&hashPattern.test(reply.site))
      html=html.replace('<meta name="dream-site" content="">','<meta name="dream-site" content="'+reply.site+'">');
    const zone=networkZone(request.cf?.timezone);
    if (zone) html=html.replace('src="clocks.js" data-zone=""','src="clocks.js" data-zone="'+zone+'"');
    if (entry.animate) html=html.replace("<html data-published ", '<html data-published data-arriving="true" ');
    let policy=terminalHeaders["Content-Security-Policy"];
    if (html.includes('src="live.js"')) {
      // Some browsers exclude wss: from 'self'. Permit only this private endpoint.
      const origin="connect-src 'self'", rule=origin+" wss://"+url.host+"/api/live";
      html=html.replace(origin,rule);
      policy=policy.replace(origin,rule);
    }
    return new Response(html,{headers:{...terminalHeaders,"Content-Security-Policy":policy,"Content-Type":types.html,
      "X-Dream-Revision":reply.revision}});
  }
  // Pasting a resource URL into the address bar must not open a data feed.
  if (!session || request.headers.get("Sec-Fetch-Mode")==="navigate") return error(401);
  const query=resource(url);
  if (query.code || query.timeZone) {
    if (!await stub.signedIn(session)) return error(401);
    if (query.code) return error(query.code);
    // Use this request's Cloudflare metadata only. No forwarding headers, IP
    // address, exact coordinates or location history enter the response/store.
    return json({timeZone:networkZone(request.cf?.timezone)});
  }
  const {key,type}=query;
  const reply=await stub.read(session,path,key);
  if (reply.code) return error(reply.code);
  if (path==="/api/logo") {
    if (!Array.isArray(reply.asset) || reply.asset[1]!==query.tag) return error(404);
    const image=await companyLogo(reply.asset);
    return image?json({image},200,reply.revision):error(404);
  }
  if (query.serve) {
    const result=await query.serve(reply,query.feed);
    return result.code?error(result.code):json(result.value,200,result.revision);
  }
  if (reply.meta) return serveBars(reply);
  if (reply.ledger) {
    const local=await inflate(reply.ledger).json();
    if (local.id!==key) return error(503);
    return json({...local,...reply.fields},200,reply.revision);
  }
  if (reply.value) {
    if (reply.value.cloud) reply.value.cloud.signedIn=true;
    if (reply.value.screening?.cloud) reply.value.screening.cloud.signedIn=true;
    return json(reply.value,200,reply.revision);
  }
  return new Response(reply.bytes,{headers:{...headers,"Content-Type":type,"Content-Encoding":"gzip",
      "X-Dream-Revision":reply.revision,...(reply.preview?{"X-Dream-Preview":reply.preview}:{})},
    encodeBody:"manual"});
}

export default {
  async fetch(request,env,ctx) {
    try { return await handle(request,env,ctx); } catch { return error(503); }
  },
};
