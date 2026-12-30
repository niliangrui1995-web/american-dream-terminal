"""Shared snapshot boundaries and reproducible input manifest for both screen and audit."""
from datetime import datetime
import hashlib
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from corporate_actions import ledger_files
import close_review
import daily_store as store
import market_cap
from market_sessions import sessions
import point_in_time as history
from screen_data import HOME, market_close
import security_master as identities

INPUT = store.ROOT / "data" / "美股日线.parquet"
PERIODS = {1: 120, 2: 250, 3: 50}
SCHEMA = 8
MIN_MARKET_CAP_USD = 10_000_000_000


def stock_day(snapshot):
    return max(t["last"] for t in snapshot.items.values() if t["id"].startswith("s:"))


def check_cutoff(snapshot):
    day = stock_day(snapshot)
    if getattr(snapshot, "directory_day", "") not in ("", day):
        raise ValueError("交易所目录与选股交易日不一致，等待同日快照")
    if getattr(snapshot, "issue_stamp", 0) != identities.stamp(snapshot.dbfile):
        raise ValueError("证券身份已更新，等待重新载入")
    if snapshot.dbfile.is_file():
        with store.connect(snapshot.dbfile) as db:
            if db.execute("SELECT coalesce(max(seq),0) FROM bars").fetchone()[0] != snapshot.version:
                raise ValueError("增量日线版本已变化，等待新一轮计算")
            if store.volume_version(db) != getattr(snapshot, "volume_revision", 0):
                raise ValueError("成交量证据已变化，等待新一轮计算")


def fingerprint(snapshot, root=HOME, source=INPUT):
    day = stock_day(snapshot)
    files = [source, root / "strategy.tdx", root / "strategy.json", root / "closing_quotes" / (day + ".json"),
             root / "sources" / "funds.csv", *ledger_files(root), market_cap.cache_path(snapshot, day)]
    files.append(market_cap.backup_path(snapshot, day))
    base_day = getattr(snapshot, "baseline", {}).get("s")
    if base_day and base_day != day:
        files.append(market_cap.cache_path(snapshot, base_day))
    files += [Path(__file__).with_name(n + ".py") for n in (
        "screener", "screen_inputs", "daily_store", "tdx_engine", "listing_history", "corporate_actions", "screen_data", "market_cap",
        "tencent_caps",
        "security_master", "price_basis", "point_in_time", "close_review", "volume_review", "verify_screen", "universe",
        "market_sessions", "screen_publication", "screen_review", "zero_review", "strategy_modes", "quote_identity", "verify_rules")]
    # A Git checkout resets mtimes even on a UI-only release. Read editable
    # rules afresh, including equal-length edits that preserve their timestamps.
    data = [(f.name, store.file_hash(f) if f.suffix == ".parquet" else hashlib.sha256(f.read_bytes()).hexdigest())
            for f in files if f.is_file()]
    key = (SCHEMA, MIN_MARKET_CAP_USD, day, snapshot.version, getattr(snapshot, "issue_stamp", 0),
           getattr(snapshot, "directory_day", ""), getattr(snapshot, "volume_revision", 0),
           history.signature(root, day), close_review.inputs(close_review.current(snapshot, day)), data)
    return hashlib.sha256(str(key).encode()).hexdigest()


def market_rows(snapshot, pool, source=INPUT):
    """Read one consistent snapshot, excluding pre-listing bars and future SQLite rows."""
    lookup = pd.DataFrame(dict(symbol=list(pool), slot=np.arange(len(pool), dtype=np.int32),
                               start_et=[v["first"] for v in pool.values()]))
    extra = []
    if snapshot.dbfile.is_file() and snapshot.version:
        with store.connect(snapshot.dbfile) as updates:
            table = store.snapshot_bars(updates, snapshot)
            extra = [tuple(row) for row in updates.execute(
                f"SELECT substr(ticker,3),day,open,high,low,close,volume FROM {table} "
                "WHERE ticker LIKE 's:%' AND seq<=?", (snapshot.version,))]
    with duckdb.connect(config={"threads": 4, "memory_limit": "1300MB"}) as db:
        store.base_view(db, source, getattr(snapshot, "repaired", ()))
        db.register("pool", lookup)
        db.execute("CREATE TEMP TABLE extra(symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE,"
                   "low DOUBLE, close DOUBLE, volume DOUBLE)")
        if extra:
            additions = pd.DataFrame(extra, columns=["symbol", "day", "o", "h", "l", "c", "v"])
            db.register("additions", additions)
            db.execute("INSERT INTO extra SELECT * FROM additions")
        found = db.execute("""
            WITH bars AS (SELECT symbol,date_et,open,high,low,close,volume FROM daily_base
                          UNION ALL SELECT * FROM extra)
            SELECT slot, (date_et-DATE '1970-01-01')::INTEGER AS d,
                   open AS o,high AS h,low AS l,close AS c,volume AS v
            FROM bars JOIN pool USING(symbol)
            WHERE date_et >= CAST(start_et AS DATE)
            ORDER BY slot,date_et
        """).fetchnumpy()
    if not len(found["d"]):
        raise ValueError("没有可用的股票日线")
    # Overlay the same verified share counts as the chart before calculating
    # volume indicators. Match the actual base bar, not the latest row by slot.
    corrections = market_cap.base_volumes(snapshot)
    if corrections:
        keys = [v["id"] for v in pool.values()]
        for pos in np.flatnonzero(found["d"] == np.datetime64(snapshot.baseline["s"], "D").astype(int)):
            entry = corrections.get(keys[found["slot"][pos]])
            if entry and entry[1] == found["c"][pos] and entry[2] == found["v"][pos]:
                found["v"][pos] = entry[3]
    return found


def validate_rows(x, count):
    if (any(np.ma.is_masked(a) or not np.isfinite(a).all() for a in x.values())
            or np.any(x["l"] <= 0) or np.any(x["v"] < 0)
            or np.any(x["l"] > np.minimum(x["o"], x["c"]))
            or np.any(x["h"] < np.maximum(x["o"], x["c"]))):
        raise ValueError("日线字段无效，已停止计算")
    if np.any((np.diff(x["d"]) <= 0) & (np.diff(x["slot"]) == 0)):
        raise ValueError("同一代码存在重复或乱序日期")
    cuts = np.r_[0, np.cumsum(np.bincount(x["slot"], minlength=count))]
    if np.any(np.diff(cuts) <= 0):
        raise ValueError("目录和日线不一致")
    return cuts


def calendar_index(dates, day):
    lo = str(np.datetime64(int(dates.min()), "D"))
    days = np.array([d for d, _ in sessions(lo, int(day[:4])) if lo <= d <= day], dtype=object)
    code = days.astype("datetime64[D]").astype(np.int32)
    positions = np.searchsorted(code, dates).astype(np.int32)
    if positions.max() >= len(code) or not np.array_equal(code[positions], dates):
        raise ValueError("发现非交易日或错误日期")
    return days, positions


def quality(record, price, vol, day):
    """Only an independent print from the same close can invalidate a bar."""
    if not record or record.get("asof") != day:
        return ""
    stamp = record.get("time")
    if stamp or record.get("source") == "tencent_us":
        try:
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return ""
        if when.date().isoformat() != day or stamp < market_close(day):
            return ""
    if (type(record.get("price")) not in (float, int) or not np.isfinite(record["price"])
            or record["price"] <= 0 or close_review.price_conflict(price, record["price"])):
        return "两源收盘价不符"
    if (type(record.get("volume")) not in (int, float) or not np.isfinite(record["volume"])
            or record["volume"] < 0 or abs(record["volume"] - vol) > max(100, .03 * vol)):
        return "两源成交量不符"
    return ""
