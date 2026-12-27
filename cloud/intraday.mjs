// Read-through only. No quote, outbound credential or live response enters a daily block.
const sources = new Set(["nasdaq","yahoo","recent"]);
const cache = new Map();
const byteLimit = 600000;
const agent = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)";
export const validMinuteQuery = (key,feed) => /^s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?$/.test(key) && sources.has(feed);

async function loadJSON(url, nasdaq) {
  const control = new AbortController();
  const timer = setTimeout(()=>control.abort(),6500);
  try {
    const response = await fetch(url, {redirect:"error", signal:control.signal,
      headers:{"Accept":"application/json","User-Agent":nasdaq?"Mozilla/5.0":agent}});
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
    return await new Response(new Blob(chunks)).json();
  } finally { clearTimeout(timer); }
}

async function chart(key,feed) {
  const symbol=key.slice(2);
  if (feed==="nasdaq") {
    const {data:d}=await loadJSON("https://api.nasdaq.com/api/quote/"+symbol+"/chart?assetclass=stocks", true);
    if (d?.symbol!==symbol || !d.chart?.length || d.chart.length>1600) throw Error("quote");
    return {symbol, previous:d.previousClose, rows:d.chart.map(p=>[p.x,p.z?.dateTime,p.y])};
  }
  const alias=symbol.replace(".","-");
  const value=await loadJSON("https://query1.finance.yahoo.com/v8/finance/chart/"+alias+
    "?interval=1m&range="+(feed==="recent"?"5d":"1d")+"&includePrePost=true",false);
  const raw=value.chart.result[0], m=raw.meta;
  const prices=raw.indicators.quote[0].close;
  if (m.symbol!==alias || m.currency!=="USD" || m.exchangeTimezoneName!=="America/New_York" ||
      m.instrumentType!=="EQUITY" || m.dataGranularity!=="1m" || !raw.timestamp.length ||
      raw.timestamp.length>8000 || prices.length!==raw.timestamp.length) throw Error("quote");
  return {symbol:alias, previous:m.previousClose, regular:m.regularMarketPrice,
    regularTime:m.regularMarketTime, rows:raw.timestamp.map((v,i)=>[v,prices[i]])};
}

export async function minutes(identity,feed) {
  const {id,securityId,version,revision}=identity;
  if (!validMinuteQuery(id,feed) || !securityId) return {code:404};
  const key=JSON.stringify([revision,id,securityId,feed]);
  const last=cache.get(key);
  if (last && last.expires>Date.now()) return last.reply;
  let reply,seconds;
  try {
    const series=await chart(id,feed);
    reply={value:{id,securityId,version,feed,received:Math.floor(Date.now()/1000),series},revision};
    seconds=feed==="recent"?300:45;
  } catch {
    reply={code:502};
    seconds=15;
  }
  cache.delete(key);
  if (cache.size>=48) cache.delete(cache.keys().next().value);
  cache.set(key,{expires:Date.now()+seconds*1000,reply});
  return reply;
}
