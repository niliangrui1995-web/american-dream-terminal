"""Daily-only price adapters. Dates are US exchange dates, never PC-local dates."""

import csv
from datetime import date, datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
import json
import logging
from pathlib import Path
import re
import time
from urllib.parse import quote

import duckdb
import requests

from daily_store import DailyBar
from market_sessions import ET
from security_master import SEC, clean, parse_listings, parse_sec

UTC = timezone.utc
LOG = logging.getLogger("feeds")
CBOE = set(
    (
        "XSP VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXAZN VXIBM VXGS VXGOG "
        "VXSMH SPOTVOL COR1M COR3M COR6M COR9M COR1Y COR10D COR30D COR70D COR90D"
    ).split()
)
CNYES = {
    "SPX": "INX",
    "DJI": "DJI",
    "DJTA": "DJT",
    "DJUA": "DJU",
    "IXIC": "IXIC",
    "MID": "MID",
    "NBI": "NBI",
    "NDX": "NDX",
    "RUI": "RUI",
    "RUT": "RUT",
    "SOX": "SOX",
}
KAGGLE = {"SPX": "GSPC", **{s: s for s in ("RUA", "SP600", "RUI", "RUT", "MID", "DJI", "IXIC", "VIX")}}
SUFFIX = {"Q": "OQ", "N": "N", "A": "AM", "P": "AM", "Z": "AM", "F": "N"}


class Paused(Exception):
    """Stop at a batch boundary, leaving committed bars in place."""


class Unavailable(Exception):
    pass


def fetch_ciks(client):
    # One bounded public directory request, never a per-issuer crawl.
    try:
        blob, _ = client.get("SEC 发行人目录", SEC, limit=3_000_000, delay=1.1,
                             headers={"User-Agent": "AmericanDreamTerminal/1.0 "
                                      "(https://github.com/niliangrui1995-web/american-dream-terminal)"})
        values = parse_sec(blob)
        return values if len(values) > 3000 else {}
    except (Unavailable, ValueError, KeyError, TypeError):
        return {}


def make_bar(key, day, o, h, l, c, v, source):
    try:
        row = DailyBar(
            key, day, float(o), float(h), float(l), float(c), None if v is None else float(v), source
        )
        return row if row.valid() else None
    except (ValueError, TypeError, OverflowError):
        return None


def market_file(path, day, keys):
    mapping = {key[2:].replace("$", "."): key for key in keys if key.startswith("s:")}
    if len(mapping) != sum(key.startswith("s:") for key in keys):
        raise ValueError("不同证券映射到相同报价代码")
    with duckdb.connect(config={"threads": 2, "memory_limit": "256MB"}) as con:
        rows = con.execute(
            """
            SELECT symbol, "date"::VARCHAR, asset_type, open, high, low, close, volume
            FROM read_parquet(?) LIMIT 50001
        """,
            [str(path)],
        ).fetchall()
    if not rows or len(rows) > 50000 or any(d != day or kind != "Stock" for _, d, kind, *_ in rows):
        raise ValueError("股票日文件交易日或类型不符")
    if len({r[0] for r in rows}) != len(rows):
        raise ValueError("股票日文件有重复代码")
    return [
        b
        for symbol, _, _, *ohlcv in rows
        if symbol in mapping
        if (b := make_bar(mapping[symbol], day, *ohlcv, "marketparquet"))
    ]


def qq_code(ticker):
    symbol = ticker[2:]
    if symbol == "NE.A":  # NE.WS.A tranche warrants, not class A common shares
        return None
    if symbol.endswith(".W"):
        return symbol[:-2] + "+"
    if symbol.endswith(".R"):
        return symbol[:-2] + ".RT"
    if symbol.endswith(".U"):
        return symbol[:-2] + ".U"
    return symbol.replace("$", "-")


def quote_matches(issue, day, key, code, suffix, label):
    """A vendor symbol alone cannot identify a dated US listing."""
    if (not issue or not issue.sid or issue.status or issue.start > day or issue.ticker != key
            or not key.startswith("s:") or qq_code(key) != code or suffix != SUFFIX.get(issue.exchange_code)):
        return False
    # Tencent may supply a localized display label, not an English legal name.
    # Never infer an issuer from it. Reject contradictory English names / share
    # classes in addition to requiring the dated symbol and exact market above.
    if not label.strip() or re.search(r"[\u3400-\u9fff]", label):
        return True
    local, remote = (re.sub(r"[^\w]+", " ", clean(value)).strip() for value in (issue.name, label))
    return bool(remote) and (remote == local or (len(remote) >= 8 and local.startswith(remote + " ")))


def parse_quotes(data, close, mapping, *, issues=None, rejected=None):
    """Use only the regular close fields and its ET timestamp, never after-hours prices."""
    day = close.astimezone(ET).date().isoformat()
    bars, empty = [], set()
    rejected = set() if rejected is None else rejected
    for line in data.decode("gb18030", errors="replace").splitlines():
        fields = line.split("~")
        if len(fields) < 37 or fields[35] != "USD":
            continue
        label = fields[0].partition('="')[0]
        if not label.startswith("v_us"):
            continue
        code = label[4:]
        key = mapping.get(code)
        name, _, exchange = fields[2].rpartition(".")
        if not key:
            continue
        try:
            stamp = datetime.strptime(fields[30], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
            if stamp.date().isoformat() != day or stamp < close or float(fields[6]) != float(fields[36]):
                continue
            if (name != code or exchange not in ("N", "OQ", "AM", "A", "P", "Z", "F", "OB", "B", "O")
                    or (len(fields) > 56 and fields[56] != "GP")
                    or (issues is not None and not quote_matches(
                        issues.get(key), day, key, code, exchange, fields[1]))):
                rejected.add(key)
                continue
            if float(fields[6]) == 0 and float(fields[5]) == float(fields[33]) == float(fields[34]) == 0:
                empty.add(key)
                continue
        except (ValueError, OverflowError):
            continue
        b = make_bar(key, day, fields[5], fields[33], fields[34], fields[3], fields[6], "tencent_close")
        if b:
            bars.append(b)
    return [b for b in bars if b.ticker not in rejected], empty.difference(rejected, (b.ticker for b in bars))


def parse_kline(data, key, code, day):
    listing = data["data"]["us" + code]
    expected = "." + code if key.startswith("i:") else code
    qt = listing.get("qt", {}).get("us" + code, [])
    if len(qt) < 3 or qt[2] != expected:
        return []
    bars = []
    for row in listing.get("day", []):
        if len(row) < 6 or row[0] != day:
            continue
        d, o, c, h, l, v = row[:6]
        if b := make_bar(key, d, o, h, l, c, None if key[0] == "i" else v, "tencent"):
            bars.append(b)
    return bars


def parse_cnyes(data, key, day):
    raw = data["data"]
    rows = []
    if raw.get("s") != "ok":
        return []
    for stamp, o, h, l, c in zip(*(raw[k] for k in "tohlc"), strict=True):
        d = datetime.fromtimestamp(stamp, UTC).date().isoformat()
        if d == day and (b := make_bar(key, d, o, h, l, c, None, "cnyes")):
            rows.append(b)
    return rows


def parse_cboe(lines, key, days, *, partial=False):
    result = []
    if not partial and next(lines, "").lstrip("\ufeff").strip() != "DATE,OPEN,HIGH,LOW,CLOSE":
        raise ValueError("Cboe 列名不符")
    labels = {date.fromisoformat(d).strftime("%m/%d/%Y"): d for d in days}
    for line in lines:
        if line[:10] not in labels or line[10:11] != ",":
            continue
        values = line.strip().split(",")
        if len(values) == 5 and (bar := make_bar(key, labels[values[0]], *values[1:], None, "cboe")):
            result.append(bar)
    return result


def parse_index_tail(data, key, days):
    rows = []
    for row in csv.reader(data.decode("utf-8-sig").splitlines()):
        if (
            len(row) != 7
            or row[0][:10] not in days
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT00:00:00(?:\+0000|Z|\+00:00)", row[0])
        ):
            continue
        if b := make_bar(key, row[0][:10], *row[1:5], None, "benjaminpo"):
            rows.append(b)
    return rows


def mh_code(ticker):
    symbol = ticker[2:]
    if symbol == "NE.A":
        return "NE.WSA"
    for suffix, name in ((".W", ".WS"), (".U", ".U"), (".R", ".RT")):
        if symbol.endswith(suffix):
            return symbol[:-2] + name
    return symbol.replace("$", ".PR")


def parse_mh(data, key, day):
    rows = []
    for line in data.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("symbol") != mh_code(key) or row.get("is_gap") is not False:
            continue
        t = datetime.fromisoformat(row["timestamp"])
        if not t.tzinfo or t.astimezone(ET).date().isoformat() != day:
            continue
        b = make_bar(
            key, day, *(row[x] for x in ("open", "high", "low", "close", "volume")), "market_history"
        )
        if b and b.volume > 0:
            rows.append(b)
    return rows


class Feeds:
    """One bounded, throttled HTTP client. No credentials required or stored."""

    def __init__(self, stop, cache):
        self.stop = stop
        self.cache = Path(cache)
        self.client = requests.Session()
        self.next_time = {}
        self.attempts = 0
        self.failures = {}
        self.blocked = set()
        self.closing_batches = []
        self.rejected_quotes = set()

    def close(self):
        self.client.close()

    def get(
        self, name, url, *, headers=None, delay=0.42, limit=1_048_576, modified=None, require_range=False
    ):
        if name in self.blocked:
            raise Unavailable(name)
        wait = self.next_time.get(name, 0) - time.monotonic()
        if self.stop.wait(max(wait, 0)):
            raise Paused()
        self.attempts += 1
        try:
            with self.client.get(url, headers=headers, stream=True, timeout=(5, 14)) as res:
                if res.status_code in (403, 429):
                    self.blocked.add(name)
                if res.status_code in (304, 404, 416):
                    return b"", res.headers
                res.raise_for_status()
                if require_range and res.status_code != 206:
                    raise Unavailable("服务不支持按区间读取")
                if headers and headers.get("If-None-Match") and headers["If-None-Match"] == res.headers.get("ETag"):
                    return b"", res.headers
                stamp = res.headers.get("Last-Modified")
                if modified and stamp and parsedate_to_datetime(stamp) < modified:
                    return b"", res.headers
                data = bytearray()
                for chunk in res.iter_content(65536):
                    if self.stop.is_set():
                        raise Paused()
                    if len(data) + len(chunk) > limit:
                        raise Unavailable("超出单次下载上限")
                    data.extend(chunk)
                if data.lstrip().startswith(b"<"):
                    raise Unavailable("数据源未返回行情")
                self.failures[name] = 0
                return bytes(data), res.headers
        except requests.RequestException as exc:
            self.failures[name] = self.failures.get(name, 0) + 1
            if self.failures[name] >= 3:
                self.blocked.add(name)
            status = exc.response.status_code if exc.response is not None else "网络异常"
            raise Unavailable(f"{name} {status}") from None
        finally:
            self.next_time[name] = time.monotonic() + delay

    def stocks(self, day, keys):
        """One immutable session file. Keep a successful transfer until the commit succeeds."""
        self.cache.mkdir(parents=True, exist_ok=True)
        final = self.cache / (day + ".parquet")
        if final.exists():
            try:
                return market_file(final, day, keys)
            except (ValueError, duckdb.Error):
                final.unlink()
        url = f"https://marketparquet.com/api/data/download/stock_daily/{day}.parquet"
        data, _ = self.get("MarketParquet", url, limit=8_388_608, delay=1.15)
        if not data:
            return []
        if data[:4] != b"PAR1" or data[-4:] != b"PAR1":
            raise Unavailable("日文件不完整")
        draft = final.with_suffix(".part")
        try:
            draft.write_bytes(data)
            rows = market_file(draft, day, keys)
            if not rows:
                raise Unavailable("日文件无对应证券")
            draft.replace(final)
            return rows
        finally:
            draft.unlink(missing_ok=True)

    def listings(self):
        raw, _ = self.get(
            "Nasdaq Trader",
            "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt",
            limit=6_291_456,
        )
        return parse_listings(raw)

    def halt_feed(self, day, *, deletions=False):
        url = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
        if deletions:
            url += "&resumedate=" + date.fromisoformat(day).strftime("%m%d%Y")
        body, _ = self.get("Nasdaq 停牌", url, delay=61)
        return body

    def quotes(self, issues, close):
        mapping = {code: key for key in issues if (code := qq_code(key))}
        if len(mapping) != sum(bool(qq_code(key)) for key in issues):
            raise ValueError("不同证券映射到相同腾讯代码")
        if not mapping:
            return [], set()
        query = ",".join("us" + code for code in mapping)
        data, _ = self.get("腾讯收盘", "https://qt.gtimg.cn/q=" + query)
        if not data.lstrip().startswith((b"v_us", b"v_pv_none_match")):
            raise Unavailable("收盘字段格式不符")
        # Retain the in-memory US quote for the post-close price and volume checks.
        self.closing_batches.append(data)
        return parse_quotes(data, close, mapping, issues=issues, rejected=self.rejected_quotes)

    def kline(self, key, day, exchange=None, *, raw=False):
        code = CNYES.get(key[2:]) if key.startswith("i:") else qq_code(key)
        if not code or "+" in code or code.endswith(".U"):
            return []
        if exchange:
            code += "." + SUFFIX[exchange]
        # A correction must not import an adjusted qfqday as the original trade.
        route, mode = ("kline/kline", "") if raw else ("usfqkline/get", "qfq")
        url = (f"https://web.ifzq.gtimg.cn/appstock/app/{route}?"
               f"param=us{quote(code)},day,{day},{day},1,{mode}")
        data, _ = self.get("腾讯日线", url)
        if not data:
            return []
        reply = json.loads(data)
        if (
            reply.get("code") != 0
            or not isinstance(reply.get("data"), dict)
            or "us" + code not in reply["data"]
        ):
            return []
        return parse_kline(reply, key, code, day)

    def cnyes(self, key, day):
        code = CNYES[key[2:]]
        start = int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())
        url = (
            "https://ws.api.cnyes.com/ws/api/v1/charting/history?resolution=D"
            f"&symbol=GI:{code}&from={start + 86399}&to={start}"
        )
        data, _ = self.get("钜亨", url)
        return parse_cnyes(json.loads(data), key, day) if data else []

    def kaggle(self, key, days, latest):
        """Read just the end of this index CSV, never a dataset ZIP."""
        code = KAGGLE[key[2:]]
        url = (
            "https://api.kaggle.com/v1/datasets/download/benjaminpo/finance-dataset-indices/"
            f"indices%2F1d%2F{code}.csv"
        )
        n = (date.fromisoformat(latest) - date.fromisoformat(min(days))).days + 1
        size = 128 * n
        data, _ = self.get(
            "Kaggle",
            url,
            headers={"Range": f"bytes=-{size}", "Accept-Encoding": "identity"},
            delay=1.05,
            limit=size,
            require_range=True,
            modified=datetime.fromisoformat(min(days)).replace(tzinfo=ET),
        )
        return parse_index_tail(data, key, days) if data else []

    def cboe(self, key, closes, latest, etag):
        """Ask for the tail conditionally. Never consume an unchanged file or save history."""
        symbol = key[2:]
        if symbol not in CBOE:
            raise ValueError("未知指数")
        url = f"https://cdn-api.cboe.com/api/global/us_indices/daily_prices/{symbol}_History.csv"
        oldest = min(closes.values()).astimezone(UTC)
        span = (date.fromisoformat(latest) - date.fromisoformat(min(closes))).days + 1
        headers = {
            "Range": f"bytes=-{80 * span}",
            "If-Modified-Since": format_datetime(oldest, usegmt=True),
        }
        if etag:
            headers["If-None-Match"] = etag
        data, response = self.get(
            "Cboe", url, headers=headers, modified=oldest, limit=2_097_152, delay=0.65
        )
        if not data or (etag and etag == response.get("ETag")):
            return [], None
        lines = iter(data.decode("utf-8-sig").splitlines())
        rows = parse_cboe(lines, key, set(closes), partial="Content-Range" in response)
        return rows, response.get("ETag")

    def history(self, key, day):
        code = quote(mh_code(key), safe="")
        url = f"https://getmarkethistory.com/api/v1/bars/stocks/us/{code}/1d?start={day}&end={day}"
        data, headers = self.get("Market History", url, delay=31, limit=32768)
        return parse_mh(data, key, day) if data and headers.get("x-hours") == "regular" else []
