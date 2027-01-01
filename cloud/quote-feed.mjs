// Fixed destinations are chosen by the individual provider. Credentials never leave the terminal.
export const listed=(id)=>typeof id==="string" && /^s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?$/.test(id);

export async function loadBytes(url, agent, byteLimit, timeout=6500, accept="application/json") {
  const control = new AbortController();
  const timer = setTimeout(()=>control.abort(),timeout);
  try {
    const response = await fetch(url, {redirect:"error", signal:control.signal,
      headers:{"Accept":accept,"User-Agent":agent}});
    if (response.status!==200 || Number(response.headers.get("Content-Length"))>byteLimit) {
      await response.body?.cancel();
      throw Error("feed");
    }
    const reader=response.body.getReader(), chunks=[];
    let bytes=0;
    for (;;) {
      const {done,value}=await reader.read();
      if (done) break;
      bytes+=value.byteLength;
      if (bytes>byteLimit) {
        await reader.cancel();
        throw Error("size");
      }
      chunks.push(value);
    }
    return await new Blob(chunks).arrayBuffer();
  } finally { clearTimeout(timer); }
}

export async function loadJSON(url, agent="Mozilla/5.0", byteLimit=600000) {
  const bytesIn=await loadBytes(url,agent,byteLimit);
  return JSON.parse(new TextDecoder("utf-8",{fatal:true}).decode(bytesIn));
}

// Only completed public values belong here. Each request owns its own I/O.
export function valueCache(limit) {
  const cache=new Map();
  let sequence=0;
  return async (key,ttlMs,errorMs,load)=>{
    const hit=cache.get(key);
    if (hit?.expires>Date.now()) return hit.value;
    const order=++sequence;
    let value=null;
    try { value=await load(); } catch { /* Provider unavailable. */ }
    const now=Date.now(),current=cache.get(key);
    // Concurrent requests may start in the same millisecond. Keep the newer
    // successful request and its original expiry. A success can replace a miss.
    if (current?.expires>now && (value===null || (current.value!==null && current.order>order)))
      return current.value;
    cache.delete(key);
    if (cache.size>=limit) cache.delete(cache.keys().next().value);
    cache.set(key,{expires:now+(value===null?errorMs:ttlMs),value,order});
    return value;
  };
}

export function quoteFeed(valid,fetchSeries,ttl,errorTtl=15) {
  const cached=valueCache(48);
  return async function read(identity,feed) {
    const {id,securityId,version,revision}=identity;
    if (!valid(id,feed) || !securityId) return {code:404};
    const key=JSON.stringify([revision,version,id,securityId,feed]);
    const reply=await cached(key,ttl[feed]*1000,errorTtl*1000,async()=>{
      const series=await fetchSeries(id,feed);
      return {value:{id,securityId,version,feed,received:Math.floor(Date.now()/1000),series},revision};
    });
    return reply??{code:502};
  };
}
