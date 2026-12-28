// Only a reference in the active, signed-in terminal's market-cap batch can
// reach this module. Browser-provided URLs, cookies and keys never go upstream.
const hosts = new Set([
  "logoapi.sh", "icon.horse", "www.spacex.com", "www.anthropic.com", "www.netskope.com",
  "www.gsk.com", "www.morganstanley.com", "about.roblox.com", "shop.deere.com",
  "sustainability.wm.com", "news.skhynix.com",
  "janusreit.com", "www.innio.com", "wise.com", "ir.fedexfreight.com",
  "ir.paypay.ne.jp", "investors.madisonair.com", "www.vylor.com",
  "ir.sunbeltrentals.com", "cdn.prod.website-files.com", "d1io3yog0oux5.cloudfront.net",
  "d2f6h2rm95zg9t.cloudfront.net",
  "cdn.phenompeople.com", "churchdwight.com", "ensigngroup.net", "ftaiglobal.com", "gf.com",
  "global.honda", "images.publicstorage.com", "ir.kraftheinzcompany.com", "s23.q4cdn.com",
  "tkogrp.com", "www.crh.com", "www.eni.com", "www.expandenergy.com", "www.firstenergycorp.com",
  "www.hii.com", "www.idexx.com", "www.latticesemi.com", "www.williams.com",
  "www.cheniere.com", "www.plains.com",
]);
const mimeTypes = new Set(["image/png","image/webp","image/x-icon","image/jpeg","image/gif"]);
const cache = new Map();
const limit = 196608;
function base64(bytes) {
  let text="";
  for (let i=0; i<bytes.length; i+=8192) text+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return btoa(text);
}
async function download(url,tag,type){
  const aborter = new AbortController();
  const timer = setTimeout(()=>aborter.abort(),5500);
  try {
    const r=await fetch(url.href,{signal:aborter.signal,redirect:"error",headers:{
      "Accept":"image/png,image/x-icon,image/webp,image/*",
      "User-Agent":"AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)"
    }});
    if (!r.ok || r.status!==200 || Number(r.headers.get("Content-Length"))>limit) {
      await r.body?.cancel();
      return null;
    }
    const reader=r.body.getReader(),chunks=[];
    let size=0;
    for (;;) {
      const {value,done}=await reader.read();
      if (done) break;
      size+=value.byteLength;
      if(size>limit){await reader.cancel();return null}
      chunks.push(value);
    }
    if(!size)return null;
    const bytes=new Uint8Array(await new Blob(chunks).arrayBuffer());
    const hash=base64(new Uint8Array(await crypto.subtle.digest("SHA-256",bytes)))
      .replaceAll("+","-").replaceAll("/","_").replace(/=+$/,"");
    // Pin the reviewed bitmap. Never render a remote substitute, tile or SVG.
    return tag===hash?"data:"+type+";base64,"+base64(bytes):null;
  } finally { clearTimeout(timer); }
}
export async function companyLogo(record) {
  if(!Array.isArray(record) || record.length!==3 || !record.every(x=>typeof x==="string")) return null;
  const [src,tag,type]=record;
  let url;
  try { url=new URL(src); } catch { return null; }
  if(url.protocol!=="https:" || !hosts.has(url.host) || url.username || url.password ||
     !mimeTypes.has(type) || !/^[A-Za-z0-9_-]{43}$/.test(tag))return null;
  const hit=cache.get(tag);
  if(hit && hit.until>Date.now())return hit.image;
  let image=null;
  try { image=await download(url,tag,type); } catch {}
  cache.delete(tag);
  if(cache.size>=128)cache.delete(cache.keys().next().value);
  cache.set(tag,{image,until:Date.now()+(image?3600000:90000)});
  return image;
}
