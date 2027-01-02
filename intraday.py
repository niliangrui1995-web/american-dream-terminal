"""Read-only minute quotes for a listed stock or a catalog index."""
from datetime import date, timedelta
from functools import lru_cache
from urllib.parse import quote

from market_sessions import session_hours
from market_symbols import CBOE_OHLC
from quote_feed import MissingQuote, QuoteFeed, get_json

FEEDS = {"nasdaq": 45, "yahoo": 45, "recent": 300}
AGENT = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)"
INDEX_ALIASES = {
    **{"i:" + code: "^" + code for code in (*CBOE_OHLC, *"DJI IXIC NBI NDX SOX RUA RUI RUT MID SP600".split())},
    "i:SPX": "^GSPC", "i:DJTA": "^DJT", "i:DJUA": "^DJU",
}


@lru_cache(maxsize=8)
def schedule(asof):
    """Publish exchange hours with the catalog, including early closes and DST changes."""
    anchor = date.fromisoformat(asof)
    first, last = anchor - timedelta(days=16), anchor + timedelta(days=90)
    return [(day, int(start.timestamp()), int(end.timestamp()))
            for day, start, end in session_hours(first.isoformat(), last.year)
            if first.isoformat() <= day <= last.isoformat()]


def index_symbol(key, feed):
    if not key.startswith("i:"):
        return None
    if key not in INDEX_ALIASES or feed not in ("yahoo", "recent"):
        raise ValueError("指数分时来源不符")
    return INDEX_ALIASES[key]


def url_for(key, feed):
    symbol = key[2:]
    index = index_symbol(key, feed)
    if feed == "nasdaq":
        return f"https://api.nasdaq.com/api/quote/{symbol}/chart?assetclass=stocks"
    # VIX can include empty holiday sessions in a five-day window.
    days = ("7d" if key == "i:VIX" else "5d") if feed == "recent" else "1d"
    alias = index or symbol.replace(".", "-")
    return ("https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{quote(alias, safe='')}?interval=1m&range={days}&includePrePost={'false' if index else 'true'}")


def project(data, key, feed):
    """Only pass chart columns. The same browser decoder handles both transports."""
    index = index_symbol(key, feed)
    if feed == "nasdaq":
        d = data["data"]
        if d["symbol"] != key[2:] or not 0 < len(d["chart"]) <= 1600:
            raise ValueError("分时标的不符")
        return dict(symbol=d["symbol"], previous=d.get("previousClose"),
                    rows=[[p.get("x"), (p.get("z") or {}).get("dateTime"), p.get("y")] for p in d["chart"]])
    alias = index or key[2:].replace(".", "-")
    raw, = data["chart"]["result"]
    m = raw["meta"]
    if (data["chart"].get("error") or m["symbol"] != alias or m["currency"] != "USD"
            or not (m["exchangeTimezoneName"] == "America/New_York"
                    or key == "i:VIX" and m["exchangeTimezoneName"] == "America/Chicago")
            or m["instrumentType"] != ("INDEX" if index else "EQUITY") or m["dataGranularity"] != "1m"):
        raise ValueError("分时标的、时区或周期不符")
    column, = raw["indicators"]["quote"]
    if index and raw.get("timestamp") in (None, []) and column.get("close") in (None, []):
        return dict(symbol=alias, rows=[])
    prices = column["close"]
    if not isinstance(prices, list) or not isinstance(raw["timestamp"], list) or not 0 < len(raw["timestamp"]) <= 8000:
        raise ValueError("分时数据列异常")
    return dict(symbol=m["symbol"], previous=m.get("previousClose"), regular=m.get("regularMarketPrice"),
                regularTime=m.get("regularMarketTime"), rows=list(zip(raw["timestamp"], prices, strict=True)))


def fetch_chart(key, feed):
    agent = "Mozilla/5.0" if feed == "nasdaq" else AGENT
    try:
        data = get_json(url_for(key, feed), agent=agent)
    except MissingQuote:
        if key not in INDEX_ALIASES:
            raise
        return dict(symbol=INDEX_ALIASES[key], rows=[])
    return project(data, key, feed)


class MinuteQuotes(QuoteFeed):
    def __init__(self):
        super().__init__(FEEDS, lambda key, feed: fetch_chart(key, feed))

    def accepts(self, item, feed):
        if not item or item.get("category") != "index":
            return super().accepts(item, feed)
        return (feed in ("yahoo", "recent") and item.get("id") in INDEX_ALIASES
                and item.get("symbol") == item["id"][2:] and item.get("securityId") is None
                and not item.get("identityIssue"))
