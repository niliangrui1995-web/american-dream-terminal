import {indexSymbol,listed,loadJSON,quoteFeed} from "./quote-feed.mjs";

const ttl={nasdaq:45,yahoo:45,recent:300};
const agent = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)";
export const validMinuteQuery = (key,feed) => Object.hasOwn(ttl,feed) &&
  (listed(key) || (feed!=="nasdaq" && !!indexSymbol(key)));

async function chart(key,feed) {
  const symbol=key.slice(2);
  if (feed==="nasdaq") {
    const {data:d}=await loadJSON("https://api.nasdaq.com/api/quote/"+symbol+"/chart?assetclass=stocks");
    if (d?.symbol!==symbol || !d.chart?.length || d.chart.length>1600) throw Error("quote");
    return {symbol, previous:d.previousClose, rows:d.chart.map(p=>[p.x,p.z?.dateTime,p.y])};
  }
  const index=indexSymbol(key),alias=index||symbol.replace(".","-");
  // VIX can include empty holiday sessions in a five-day window.
  const range=feed==="recent"?(key==="i:VIX"?"7d":"5d"):"1d";
  const url="https://query1.finance.yahoo.com/v8/finance/chart/"+encodeURIComponent(alias)+
    "?interval=1m&range="+range+"&includePrePost="+!index;
  let value;
  try { value=await loadJSON(url,agent); }
  catch(error) {
    if (index && error.status===404) return {symbol:alias,rows:[]};
    throw error;
  }
  const {chart}=value;
  if (chart.error || !Array.isArray(chart.result) || chart.result.length!==1) throw Error("quote");
  const raw=chart.result[0],m=raw.meta,columns=raw.indicators.quote;
  if (m.symbol!==alias || m.currency!=="USD" ||
      !(m.exchangeTimezoneName==="America/New_York" || (key==="i:VIX" && m.exchangeTimezoneName==="America/Chicago")) ||
      m.instrumentType!==(index?"INDEX":"EQUITY") || m.dataGranularity!=="1m" ||
      !Array.isArray(columns) || columns.length!==1) throw Error("quote");
  const prices=columns[0].close;
  const empty=list=>list==null||(Array.isArray(list)&&list.length===0);
  if (index && empty(raw.timestamp) && empty(prices)) return {symbol:alias,rows:[]};
  if (!Array.isArray(prices) || !Array.isArray(raw.timestamp) || !raw.timestamp.length ||
      raw.timestamp.length>8000 || prices.length!==raw.timestamp.length) throw Error("quote");
  return {symbol:alias, previous:m.previousClose, regular:m.regularMarketPrice,
    regularTime:m.regularMarketTime, rows:raw.timestamp.map((v,i)=>[v,prices[i]])};
}

export const minutes=quoteFeed(validMinuteQuery,chart,ttl);
