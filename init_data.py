"""Create a small real-data starter snapshot only on a fresh installation."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading

import duckdb

import daily_store as store
import security_master
from listing_history import valid_identity
from market_sessions import session_close, sessions
from daily_sources import CBOE, CNYES, KAGGLE, Feeds, Unavailable
from daily_update import calendar, ISSUES

INDEX = {
    "SPX": "S&P 500",
    "DJI": "Dow Jones Industrial Average",
    "DJTA": "Dow Jones Transportation Average",
    "DJUA": "Dow Jones Utility Average",
    "IXIC": "Nasdaq Composite",
    "NDX": "Nasdaq-100",
    "NBI": "Nasdaq Biotechnology Index",
    "MID": "S&P MidCap 400",
    "SP600": "S&P SmallCap 600",
    "RUA": "Russell 3000",
    "RUI": "Russell 1000",
    "RUT": "Russell 2000",
    "SOX": "PHLX Semiconductor Sector Index",
    **{s: "Cboe " + s + " Index" for s in CBOE},
}


def _reports(path, directory, grouped, session_days):
    """Retain the requested window, including sessions missing from every feed."""
    observed = {day for rows in grouped.values() for day in rows}
    if session_days is None:
        first, last = min(observed), max(observed)
        session_days = [d for d, _ in sessions(first, int(last[:4])) if first <= d <= last]
    days = sorted(set(session_days))
    if not observed.issubset(days):
        raise ValueError("初装行情超出请求的交易日范围")
    with (path / "sessions.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date_et"])
        writer.writerows((day,) for day in days)
    common = ["symbol", "name", "source", "first_day", "last_day", "bars", "status"]
    with (path / "stocks.csv").open("w", encoding="utf-8-sig", newline="") as stocks, \
         (path / "indices.csv").open("w", encoding="utf-8-sig", newline="") as indices:
        stock, index = csv.writer(stocks), csv.writer(indices)
        stock.writerow(common + ["category", "exchange_code", "traded_days", "zero_volume"])
        index.writerow(common + ["market_sessions", "missing_sessions"])
        for key in sorted(directory):
            item, rows = directory[key], grouped.get(key, {})
            first, last = min(rows, default=""), max(rows, default="")
            if not rows:
                status = "missing"
            elif len(rows) == len(days):
                status = "all_sessions"
            elif last < days[-1]:
                status = "ends_early"
            else:
                status = "gaps" if len(rows) < len(days) - days.index(first) else "starts_later"
            sources = "+".join(sorted({b.source for b in rows.values()}))
            record = [key[2:], item["name"], sources, first, last, len(rows), status]
            if key.startswith("i:"):
                index.writerow(record + [len(rows), len(days) - len(rows)])
            else:
                traded = sum(b.volume > 0 for b in rows.values())
                stock.writerow(record + [item["category"], item["exchange_code"], traded, len(rows) - traded])


def save(folder, directory, quotes, *, session_days=None):
    """Write checked snapshots and register unpriced tickers for future targeted updates."""
    if not quotes:
        raise ValueError("没有可用行情")
    grouped = {}
    for b in quotes:
        if b.valid() and b.ticker in directory and valid_identity(b.ticker, b.day):
            session_close(b.day)
            rows = grouped.setdefault(b.ticker, {})
            if b.day in rows and rows[b.day] != b:
                raise ValueError(f"{b.ticker} 在 {b.day} 存在冲突行情")
            rows[b.day] = b
    if not any(k.startswith("s:") for k in grouped) or not any(k.startswith("i:") for k in grouped):
        raise ValueError("缺少股票或指数数据，请稍后重试")
    path = folder / "reports"
    path.mkdir(parents=True, exist_ok=True)
    _reports(path, directory, grouped, session_days)
    with (folder / "代码覆盖表.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["代码", "类型", "证券名称", "首日", "末日", "日线条数"])
        for k in sorted(directory):
            days = grouped.get(k, {})
            r = directory[k]
            writer.writerow(
                [
                    k[2:],
                    "指数" if k.startswith("i:") else "证券",
                    r["name"],
                    min(days, default=""),
                    max(days, default=""),
                    len(days),
                ]
            )
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE prices(symbol VARCHAR,date_et DATE,open DOUBLE,high DOUBLE,
                   low DOUBLE,close DOUBLE,volume DOUBLE,source VARCHAR,asset_type VARCHAR,
                   adjustment VARCHAR)""")
        data = []
        for k, rows in grouped.items():
            for b in rows.values():
                data.append(
                    (
                        k[2:],
                        b.day,
                        b.open,
                        b.high,
                        b.low,
                        b.close,
                        b.volume,
                        b.source,
                        directory[k]["category"],
                        "index_level"
                        if k[0] == "i"
                        else "split"
                        if b.source == "marketparquet"
                        else "unknown",
                    )
                )
        import pandas as pd

        frame = pd.DataFrame(data)
        db.register("src", frame)
        db.execute("INSERT INTO prices SELECT * FROM src")
        db.execute(
            """COPY (SELECT *,volume=0 AS zero_volume FROM prices WHERE asset_type!='index'
                    ORDER BY symbol,date_et) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""",
            [str(folder / "美股日线.parquet")],
        )
        db.execute(
            """COPY (SELECT *,false AS review_close FROM prices WHERE asset_type='index'
                    ORDER BY symbol,date_et) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""",
            [str(folder / "指数日线.parquet")],
        )
    with store.connect(folder / "updates/daily.sqlite3", write=True) as db:
        last = {
            kind: max(b.day for k in grouped if k[0] == kind for b in grouped[k].values())
            for kind in ("i", "s")
        }
        with db:
            db.executemany(
                "INSERT INTO listings VALUES (?,?,?,?,?)",
                [
                    (
                        k,
                        last[k[0]],
                        directory[k]["name"],
                        directory[k]["category"],
                        directory[k]["exchange_code"],
                    )
                    for k in directory.keys() - grouped.keys()
                ],
            )
    return len(grouped), len(data)


def bootstrap(root, days=3, now=None, provider=Feeds):
    dest = root / "data"
    if dest.exists():
        raise FileExistsError("data 已存在。请直接启动终端，或在空白项目目录初始化。")
    now = now or datetime.now(timezone.utc)
    first = (now.date() - timedelta(days=18)).isoformat()
    schedule, latest, _ = calendar(first, now)
    targets = dict(list(schedule.items())[-days:])
    with tempfile.TemporaryDirectory(prefix=".init-", dir=root) as temp:
        folder = Path(temp) / "snapshot"
        feed = provider(threading.Event(), root / ".init-cache")
        rows = []
        try:
            asof, directory = feed.listings()
            if asof != latest:
                raise ValueError("初装证券目录与最近收盘日不一致，请等待同日目录后重试")
            symbols = set(directory)
            security_master.observe(folder / "updates/daily.sqlite3", asof, directory)
            for s, name in INDEX.items():
                directory["i:" + s] = dict(name=name, category="index", exchange_code="")
            for day in targets:
                try:
                    daily = feed.stocks(day, symbols)
                    rows.extend(daily)
                    print(day, "股票记录", len(daily), flush=True)
                except ISSUES:
                    print(day, "股票文件尚不可用，跳过", flush=True)
            if not any(b.ticker == "s:AAPL" for b in rows):
                raise ValueError("未取得有效市场日文件，请在数据发布后重试")
            for symbol in sorted(INDEX):
                key = "i:" + symbol
                series = []
                try:
                    if symbol in CBOE:
                        series, _ = feed.cboe(key, targets, latest, "")
                    elif symbol in CNYES:
                        for day in targets:
                            series.extend(feed.cnyes(key, day))
                except ISSUES:
                    pass
                if symbol in KAGGLE:
                    need = targets.keys() - {b.day for b in series}
                    if need:
                        try:
                            series.extend(feed.kaggle(key, need, latest))
                        except ISSUES:
                            pass
                if not series:
                    print(symbol, "等待日线", flush=True)
                rows.extend(series)
        finally:
            feed.close()
        stats = save(folder, directory, rows, session_days=targets)
        if dest.exists():
            raise FileExistsError("为防止覆盖，已停止初始化")
        folder.rename(dest)
        for day in targets:
            (feed.cache / (day + ".parquet")).unlink(missing_ok=True)
        if feed.cache.is_dir() and not any(feed.cache.iterdir()):
            feed.cache.rmdir()
        return stats


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days", type=int, choices=range(1, 6), default=3)
    try:
        count, rows = bootstrap(store.ROOT, p.parse_args().days)
    except (ValueError, OSError, Unavailable) as problem:
        p.error(str(problem))
    print(f"行情初始化完成，{count:,} 个标的，{rows:,} 条日线。")
