"""One listed issue's financials and consensus. No financials are written to daily data."""
from urllib.parse import quote

from quote_feed import QuoteFeed, get_json

FEEDS = {"reported": 21600, "forecast": 3600}
EPS = "摊薄每股收益-普通股"
PROFIT = "归属于普通股股东净利润"
COLUMNS = "ORG_CODE,SECUCODE,SECURITY_CODE,REPORT_DATE,DATE_TYPE_CODE,START_DATE,"
ENDPOINT = "https://datacenter.eastmoney.com/securities/api/data/v1/get?"


def _reports(code, table, fields, size, condition=""):
    where = f'(SECURITY_CODE="{code}")' + condition
    url = (ENDPOINT + f"reportName=RPT_USF10_FN_{table}&columns={COLUMNS}{fields}"
           f"&pageNumber=1&pageSize={size}&sortTypes=-1&sortColumns=REPORT_DATE"
           "&source=SECURITIES&client=PC&filter=" + quote(where))
    body = get_json(url, limit=65536)
    if body.get("code") == 9201 and body.get("result") is None:
        return []
    rows = body["result"]["data"]
    if body["success"] is not True or not isinstance(rows, list) or not 0 < len(rows) <= size:
        raise ValueError("没有匹配的财报")
    if any(r["SECURITY_CODE"] != code or not r["SECUCODE"].startswith(code + ".") for r in rows):
        raise ValueError("财报与证券不符")
    return rows


def _reported(symbol):
    code = symbol.replace(".", "_")
    # Only Berkshire's own statements use the equivalent Class A unit here.
    # The browser also checks the issuer CIK and the provider's identifier.
    brk = symbol in ("BRK.A", "BRK.B")
    fields = "REPORT_TYPE,NOTICE_DATE," + ("CURRENCY,BASIC_EPS_CS" if brk else
                                          "CURRENCY_ABBR,DILUTED_EPS,PARENT_HOLDER_NETPROFIT")
    rows = _reports(code, "IMAININDICATOR" if brk else "GMAININDICATOR", fields, 12)
    if rows:
        return [
            [r["ORG_CODE"], r["SECUCODE"], r["CURRENCY" if brk else "CURRENCY_ABBR"],
             r["REPORT_TYPE"], r["DATE_TYPE_CODE"], r["START_DATE"], r["REPORT_DATE"],
             r.get("BASIC_EPS_CS" if brk else "DILUTED_EPS"), r.get("PARENT_HOLDER_NETPROFIT"),
             r.get("NOTICE_DATE")] for r in rows
        ]
    if brk:
        raise ValueError("缺少分股类财报")
    # Banks and insurers have no general-industry indicators. Their income
    # statements use a common item name but don't supply a restatement date.
    rows = _reports(code, "INCOME", "REPORT,ITEM_NAME,AMOUNT,CURRENCY_ABBR", 24,
                    f'(ITEM_NAME in ("{EPS}","{PROFIT}"))')
    reports = {}
    for r in rows:
        key = (r["ORG_CODE"], r["SECUCODE"], r["CURRENCY_ABBR"], r["REPORT"],
               r["DATE_TYPE_CODE"], r["START_DATE"], r["REPORT_DATE"])
        field = r["ITEM_NAME"]
        data = reports.setdefault(key, {})
        if field not in (EPS, PROFIT) or field in data:
            raise ValueError("损益表字段重复或不匹配")
        data[field] = r.get("AMOUNT")
    if not reports:
        raise ValueError("没有损益表")
    return [[*k, data.get(EPS), data.get(PROFIT), None] for k, data in reports.items()]


def fetch_valuation(key, feed):
    symbol = key[2:]
    if feed == "reported":
        return dict(symbol=symbol, rows=_reported(symbol))
    if feed != "forecast":
        raise ValueError("不支持的估值来源")
    path = "https://api.nasdaq.com/api/analyst/" + symbol + "/earnings-forecast"
    data = get_json(path, limit=65536)["data"]
    rows = data["quarterlyForecast"]["rows"]
    if (data["symbol"].upper() != symbol or not isinstance(rows, list)
            or not 0 < len(rows) <= 12):
        raise ValueError("没有相符的分析师预测")
    return dict(symbol=symbol, rows=[
        [r["fiscalEnd"], r.get("consensusEPSForecast"), r.get("noOfEstimates")] for r in rows
    ])


class Valuations(QuoteFeed):
    def __init__(self):
        super().__init__(FEEDS, lambda key, feed: fetch_valuation(key, feed), failure_ttl=90)
