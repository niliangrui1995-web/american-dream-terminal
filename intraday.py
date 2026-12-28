"""Read-only minute quotes for one listed stock. Never writes daily bars or screening data."""
from datetime import date, timedelta
from functools import lru_cache

from market_sessions import session_hours
from quote_feed import QuoteFeed, get_json

FEEDS = {"nasdaq": 45, "yahoo": 45, "recent": 300}
AGENT = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)"


@lru_cache(maxsize=8)
def schedule(asof):
    """Publish exchange hours with the catalog, including early closes and DST changes."""
    anchor = date.fromisoformat(asof)
    first, last = anchor - timedelta(days=16), anchor + timedelta(days=90)
    return [(day, int(start.timestamp()), int(end.timestamp()))
            for day, start, end in session_hours(first.isoformat(), last.year)
            if first.isoformat() <= day <= last.isoformat()]


def url_for(key, feed):
    symbol = key[2:]
    if feed == "nasdaq":
        return f"https://api.nasdaq.com/api/quote/{symbol}/chart?assetclass=stocks"
    days = "5d" if feed == "recent" else "1d"
    return ("https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol.replace('.', '-')}?interval=1m&range={days}&includePrePost=true")


def project(data, key, feed):
    """Only pass chart columns. The same browser decoder handles both transports."""
    if feed == "nasdaq":
        d = data["data"]
        if d["symbol"] != key[2:] or not 0 < len(d["chart"]) <= 1600:
            raise ValueError("分时标的不符")
        return dict(symbol=d["symbol"], previous=d.get("previousClose"),
                    rows=[[p.get("x"), (p.get("z") or {}).get("dateTime"), p.get("y")] for p in d["chart"]])
    raw = data["chart"]["result"][0]
    m = raw["meta"]
    if (m["symbol"] != key[2:].replace(".", "-") or m["currency"] != "USD"
            or m["exchangeTimezoneName"] != "America/New_York" or m["instrumentType"] != "EQUITY"
            or m["dataGranularity"] != "1m" or not 0 < len(raw["timestamp"]) <= 8000):
        raise ValueError("分时标的、时区或周期不符")
    prices = raw["indicators"]["quote"][0]["close"]
    return dict(symbol=m["symbol"], previous=m.get("previousClose"), regular=m.get("regularMarketPrice"),
                regularTime=m.get("regularMarketTime"), rows=list(zip(raw["timestamp"], prices, strict=True)))


def fetch_chart(key, feed):
    agent = "Mozilla/5.0" if feed == "nasdaq" else AGENT
    return project(get_json(url_for(key, feed), agent=agent), key, feed)


class MinuteQuotes(QuoteFeed):
    def __init__(self):
        super().__init__(FEEDS, lambda key, feed: fetch_chart(key, feed))
