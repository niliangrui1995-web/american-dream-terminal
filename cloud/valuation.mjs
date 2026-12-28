import {listed,loadJSON,quoteFeed} from "./quote-feed.mjs";

const ttl={reported:21600,forecast:3600};
const eps="摊薄每股收益-普通股", profit="归属于普通股股东净利润";
const columns="ORG_CODE,SECUCODE,SECURITY_CODE,REPORT_DATE,DATE_TYPE_CODE,START_DATE,";
export const validValuationQuery=(id,feed)=>listed(id) && Object.hasOwn(ttl,feed);

async function reports(code,table,fields,size,condition="") {
  const where='(SECURITY_CODE="'+code+'")'+condition;
  const url="https://datacenter.eastmoney.com/securities/api/data/v1/get?"+
    "reportName=RPT_USF10_FN_"+table+"&columns="+columns+fields+"&pageNumber=1&pageSize="+size+
    "&sortTypes=-1&sortColumns=REPORT_DATE&source=SECURITIES&client=PC&filter="+encodeURIComponent(where);
  const body=await loadJSON(url,undefined,65536);
  if (body?.code===9201 && body.result==null) return [];
  const rows=body?.result?.data;
  if (body?.success!==true || !Array.isArray(rows) || !rows.length || rows.length>size) throw Error("report");
  if (rows.some(r=>r.SECURITY_CODE!==code || !r.SECUCODE?.startsWith(code+"."))) throw Error("issuer");
  return rows;
}

async function reported(symbol) {
  const code=symbol.replace(".","_");
  const brk=symbol==="BRK.A" || symbol==="BRK.B";
  const fields="REPORT_TYPE,NOTICE_DATE,"+(brk?"CURRENCY,BASIC_EPS_CS":
    "CURRENCY_ABBR,DILUTED_EPS,PARENT_HOLDER_NETPROFIT");
  const rows=await reports(code,brk?"IMAININDICATOR":"GMAININDICATOR",fields,12);
  if (rows.length) return rows.map(r=>[
    r.ORG_CODE,r.SECUCODE,brk?r.CURRENCY:r.CURRENCY_ABBR,r.REPORT_TYPE,r.DATE_TYPE_CODE,
    r.START_DATE,r.REPORT_DATE,brk?r.BASIC_EPS_CS:r.DILUTED_EPS,r.PARENT_HOLDER_NETPROFIT,r.NOTICE_DATE
  ]);
  if (brk) throw Error("class");
  // Financial-sector fallback. An undated EPS cannot be corrected across a later split.
  const income=await reports(code,"INCOME","REPORT,ITEM_NAME,AMOUNT,CURRENCY_ABBR",24,
    '(ITEM_NAME in ("'+eps+'","'+profit+'"))');
  const periods=new Map();
  for (const r of income) {
    const key=JSON.stringify([r.ORG_CODE,r.SECUCODE,r.CURRENCY_ABBR,r.REPORT,r.DATE_TYPE_CODE,
      r.START_DATE,r.REPORT_DATE]);
    const data=periods.get(key)??new Map();
    const name=r.ITEM_NAME;
    if ((name!==eps && name!==profit) || data.has(name)) throw Error("income");
    data.set(name,r.AMOUNT);
    periods.set(key,data);
  }
  if (!periods.size) throw Error("income");
  return Array.from(periods,([key,data])=>[...JSON.parse(key),data.get(eps),data.get(profit),null]);
}

async function statement(id,feed) {
  const symbol=id.slice(2);
  if (feed==="reported") return {symbol,rows:await reported(symbol)};
  const url="https://api.nasdaq.com/api/analyst/"+symbol+"/earnings-forecast";
  const {data}=await loadJSON(url,undefined,65536);
  const rows=data?.quarterlyForecast?.rows;
  if (data?.symbol?.toUpperCase()!==symbol || !Array.isArray(rows) || !rows.length || rows.length>12)
    throw Error("consensus");
  return {symbol,rows:rows.map(r=>[r.fiscalEnd,r.consensusEPSForecast,r.noOfEstimates])};
}
export const valuations=quoteFeed(validValuationQuery,statement,ttl,90);
