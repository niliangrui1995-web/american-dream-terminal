import {listed,loadJSON,quoteFeed} from "./quote-feed.mjs";

const ttl={nasdaq:45,yahoo:45,recent:300};
const agent = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)";
export const validMinuteQuery = (key,feed) => listed(key) && Object.hasOwn(ttl,feed);

async function chart(key,feed) {
  const symbol=key.slice(2);
  if (feed==="nasdaq") {
    const {data:d}=await loadJSON("https://api.nasdaq.com/api/quote/"+symbol+"/chart?assetclass=stocks");
    if (d?.symbol!==symbol || !d.chart?.length || d.chart.length>1600) throw Error("quote");
    return {symbol, previous:d.previousClose, rows:d.chart.map(p=>[p.x,p.z?.dateTime,p.y])};
  }
  const alias=symbol.replace(".","-");
  const value=await loadJSON("https://query1.finance.yahoo.com/v8/finance/chart/"+alias+
    "?interval=1m&range="+(feed==="recent"?"5d":"1d")+"&includePrePost=true",agent);
  const raw=value.chart.result[0], m=raw.meta;
  const prices=raw.indicators.quote[0].close;
  if (m.symbol!==alias || m.currency!=="USD" || m.exchangeTimezoneName!=="America/New_York" ||
      m.instrumentType!=="EQUITY" || m.dataGranularity!=="1m" || !raw.timestamp.length ||
      raw.timestamp.length>8000 || prices.length!==raw.timestamp.length) throw Error("quote");
  return {symbol:alias, previous:m.previousClose, regular:m.regularMarketPrice,
    regularTime:m.regularMarketTime, rows:raw.timestamp.map((v,i)=>[v,prices[i]])};
}

export const minutes=quoteFeed(validMinuteQuery,chart,ttl);
