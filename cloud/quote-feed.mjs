// Fixed destinations are chosen by the individual provider. Credentials never leave the terminal.
export const listed=(id)=>typeof id==="string" && /^s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?$/.test(id);

export async function loadJSON(url, agent="Mozilla/5.0", byteLimit=600000) {
  const control = new AbortController();
  const timer = setTimeout(()=>control.abort(),6500);
  try {
    const response = await fetch(url, {redirect:"error", signal:control.signal,
      headers:{"Accept":"application/json","User-Agent":agent}});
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
    const bytesIn=await new Blob(chunks).arrayBuffer();
    return JSON.parse(new TextDecoder("utf-8",{fatal:true}).decode(bytesIn));
  } finally { clearTimeout(timer); }
}

export function quoteFeed(valid,fetchSeries,ttl,errorTtl=15) {
  const cache=new Map();
  return async function read(identity,feed) {
    const {id,securityId,version,revision}=identity;
    if (!valid(id,feed) || !securityId) return {code:404};
    const key=JSON.stringify([revision,version,id,securityId,feed]);
    const last=cache.get(key);
    if (last && last.expires>Date.now()) return last.reply;
    let reply,seconds;
    try {
      const series=await fetchSeries(id,feed);
      reply={value:{id,securityId,version,feed,received:Math.floor(Date.now()/1000),series},revision};
      seconds=ttl[feed];
    } catch {
      reply={code:502};
      seconds=errorTtl;
    }
    cache.delete(key);
    if (cache.size>=48) cache.delete(cache.keys().next().value);
    cache.set(key,{expires:Date.now()+seconds*1000,reply});
    return reply;
  };
}
