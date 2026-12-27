"""Read-only minute quotes for one listed stock. Never writes daily bars or screening data."""
from collections import OrderedDict
from datetime import date, timedelta
from functools import lru_cache
import json
import re
import threading
import time

import requests

from market_sessions import session_hours

FEEDS = ("nasdaq", "yahoo", "recent")
MAX_BYTES = 600_000
AGENT = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)"


@lru_cache(maxsize=8)
def schedule(asof):
    """Publish exchange hours with the catalog, including early closes and DST changes."""
    anchor = date.fromisoformat(asof)
    first, last = anchor - timedelta(days=16), anchor + timedelta(days=90)
    return [(day, int(start.timestamp()), int(end.timestamp()))
            for day, start, end in session_hours(first.isoformat(), last.year)
            if first.isoformat() <= day <= last.isoformat()]


def eligible(item):
    return bool(item and item.get("category") in ("equity_candidate", "other")
                and item.get("securityId") and not item.get("identityIssue")
                and re.fullmatch(r"s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?", item.get("id", "")))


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
    headers = {"User-Agent": "Mozilla/5.0" if feed == "nasdaq" else AGENT, "Accept": "application/json"}
    with requests.get(url_for(key, feed), headers=headers, stream=True, timeout=(3, 6),
                      allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError("暂未取得分钟报价")
        buf = bytearray()
        for chunk in response.iter_content(32768):
            if len(buf) + len(chunk) > MAX_BYTES:
                raise ValueError("分时报价超限")
            buf.extend(chunk)
    return project(json.loads(buf), key, feed)


class MinuteQuotes:
    """A small, per-server cache, isolated by security identity. No background polling."""

    def __init__(self):
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)
        self.cache = OrderedDict()
        self.pending = set()

    def read(self, snapshot, key, feed):
        item = snapshot.items.get(key)
        if feed not in FEEDS or not eligible(item) or key != item["id"]:
            return 404, None
        tag = (key, item["securityId"], snapshot.version, feed)
        with self.lock:
            saved = self.cache.get(tag)
            if saved and time.monotonic() < saved[0]:
                self.cache.move_to_end(tag)
                return saved[1:]
            if tag in self.pending or not self.slots.acquire(blocking=False):
                return 429, None
            self.pending.add(tag)
        try:
            code, payload = 502, None
            try:
                series = fetch_chart(key, feed)
                result = dict(id=key, securityId=tag[1], version=tag[2], feed=feed,
                              received=int(time.time()), series=series)
                payload = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
                code = 200
            except (requests.RequestException, ValueError, KeyError, IndexError, AttributeError, TypeError):
                pass
            lifetime = (300 if feed == "recent" else 45) if code == 200 else 15
            with self.lock:
                self.cache[tag] = (time.monotonic() + lifetime, code, payload)
                self.cache.move_to_end(tag)
                while len(self.cache) > 64:
                    self.cache.popitem(last=False)
            return code, payload
        finally:
            with self.lock:
                self.pending.discard(tag)
                self.slots.release()
