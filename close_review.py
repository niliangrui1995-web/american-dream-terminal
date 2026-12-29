"""Durable post-close checkpoints and a read-only comparison of independent daily bars."""
from datetime import timedelta
import json
from math import ulp

import duckdb

import daily_store as store
from daily_sources import market_file

STEPS = ("收盘初选", "缺项补查", "日线交叉核验", "开盘前终核")


def timetable(close, next_open):
    """Both instants come from the exchange schedule, including half-days and DST."""
    return tuple(int(t.timestamp()) for t in (
        close + timedelta(minutes=30), close + timedelta(hours=2),
        close + timedelta(hours=9), next_open - timedelta(hours=1)))


def read(db, day):
    row = db.execute("SELECT value FROM metadata WHERE name=?", ("close:" + day,)).fetchone()
    return json.loads(row[0]) if row else {}


def current(snapshot, day):
    path = snapshot.dbfile
    if not path.is_file():
        return {}
    with store.connect(path) as db:
        return read(db, day)


def save(db, day, review):
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                   ("close:" + day, json.dumps(review, ensure_ascii=False, sort_keys=True)))


def inputs(review):
    """Ignore clock and retry counters. A new verdict matters even without a new bar."""
    return (review.get("step", 0), review.get("market"), review.get("empty", []),
            review.get("conflicts", {}), sorted(review.get("zeroPending", {})))


def conflicts(review):
    return {**review.get("conflicts", {}), **{
        key: "零成交记录与同日成交证据不符，等待日线复核"
        for key in review.get("zeroPending", {})}}


def references(owner, client, day, keys, *, download):
    """Prefer a validated local daily file, including the original backfill's QC copy."""
    name = day + ".parquet"
    for path in (client.cache / name, owner.data_root / "ten_year/stocks/qa/volume" / name):
        if path.is_file():
            try:
                bars = market_file(path, day, keys)
                if bars:
                    return bars
            except (ValueError, duckdb.Error):
                # Feeds.stocks can replace its own broken download. Never edit the original.
                continue
    if download:
        return client.stocks(day, keys)
    return []


def local_day(owner, db, day):
    """The base and incremental tables have disjoint (security, day) keys."""
    rows = {}
    if day == owner.baseline["s"] and owner.base_file:
        with duckdb.connect(config={"threads": 2, "memory_limit": "384MB"}) as con:
            store.base_view(con, owner.base_file, store.replacements(db))
            base = con.execute("""SELECT 's:' || symbol,open,high,low,close,volume,source
                                  FROM daily_base WHERE date_et=?::DATE""", [day]).fetchall()
        rows.update((r[0], r[1:]) for r in base if r[0] in owner.covered["s"])
    table = store.observed_bars(db, getattr(owner, "identities", {}))
    for item in db.execute(f"""SELECT ticker,open,high,low,close,volume,source FROM {table}
                              WHERE day=? AND ticker LIKE 's:%'""", (day,)):
        if item[0] in rows:
            raise ValueError("核验发现重复股票日线")
        rows[item[0]] = tuple(item[1:])
    return rows


def price_conflict(price, other):
    """Exactly a cent or 0.5% (whichever is greater) is still within tolerance."""
    return abs(price - other) > max(.01, .005 * price) + ulp(price) + ulp(other)


def difference(bar, ref):
    reasons = []
    for label, a, b in zip(("开盘价", "最高价", "最低价", "收盘价"), bar[:4],
                           (ref.open, ref.high, ref.low, ref.close), strict=True):
        if price_conflict(a, b):
            reasons.append(label)
    if abs(bar[4] - ref.volume) > max(100, .03 * bar[4]):
        reasons.append("成交量")
    return "日文件与本地" + "、".join(reasons) + "不符" if reasons else ""


def compare(owner, db, day, refs, *, secondary=None):
    local = local_day(owner, db, day)
    conflicts = {}
    compared = primary = 0
    secondary = secondary or {}
    seen = set()
    for ref in refs:
        key = ref.ticker
        if key in seen or ref.day != day or not ref.valid():
            raise ValueError("全市场核验文件重复、日期或价格异常")
        seen.add(key)
        if key not in local or owner.blocked(key, day):
            continue
        bar = local[key]
        issue = difference(bar, ref)
        if bar[5] == ref.source:
            primary += 1
            # Never count a comparison against the source of the original bar.
            # The cached Nasdaq snapshot can independently verify close and volume.
            if key in secondary:
                price, volume = secondary[key]
                compared += 1
                if price_conflict(bar[3], price):
                    issue = "Nasdaq 与本地收盘价不符"
                elif abs(volume - bar[4]) > max(100, .03 * bar[4]):
                    issue = "Nasdaq 与本地成交量不符"
        else:
            compared += 1
        if issue:
            conflicts[key] = issue
    return dict(compared=compared, primary=primary, conflicts=conflicts)
