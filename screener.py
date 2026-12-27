"""Local daily stock screen. Usage: python screener.py [--refresh] [--offline]."""
import argparse
from collections import Counter
import csv
from datetime import datetime
import hashlib
import io
import json
import logging
from pathlib import Path
import threading
import time

import duckdb
import numpy as np
import pandas as pd

from corporate_actions import Actions, ledger_files, read_table
import point_in_time as history
import security_master as identities
from price_basis import checked_plan
import daily_store as store
from daily_sources import Feeds, Paused, Unavailable
from daily_update import sessions
from screen_data import HOME, atomic, market_close, read_json, save_json, stocks, sync_capital, sync_events
from tdx_engine import compile_rules, evaluate, RuleError

LOG = logging.getLogger("screener")
INPUT = store.ROOT / "data" / "美股日线.parquet"
PERIODS = {1: 120, 2: 250, 3: 50}
DEMO = "强度:=EXTDATA_USER(3,0)/10; 趋势:=C>MA(C,30); 趋势 AND 强度>=90;"
SCHEMA = 3
RECHECK_QUOTES = {"缺当日流通股本", "股本快照早于当日收盘", "股本快照与收盘价不符",
                  "两源成交量不符", "股本时间戳无效", "股本时间戳与交易日不一致",
                  "缺流通股本", "股本来源重复且不一致", "市值与股本不符"}


def quote_gaps(result, day):
    """Only retry missing or contradictory observations of today's active issues."""
    if not result or result.get("day") != day:
        return set()
    return {r["symbol"] for r in result.get("rows", ())
            if r["last"] == day and r["volume"] > 0 and not r.get("identityIssue")
            and RECHECK_QUOTES.intersection(r["issues"])}


def strategy(root):
    source = root / "strategy.tdx"
    layout = read_json(root / "strategy.json", {})
    rules = compile_rules(source.read_text(encoding="utf-8-sig") if source.is_file() else DEMO)
    names = [r.name for r in rules[:-1]]
    branches = layout.get("branches", {})
    if not isinstance(branches, dict) or not all(k in names and isinstance(v, list) and
           all(i in names for i in v) for k, v in branches.items()):
        raise RuleError("请核对 strategy.json 中的分组和变量名")
    labels = layout.get("labels", {})
    meta = dict(title=layout.get("title", "本地策略" if source.exists() else "示例 · 价格与强度"),
                branches=branches, percent=layout.get("percent", []),
                rules=[dict(name=r.name, expr=r.source, label=labels.get(r.name, "")) for r in rules],
                history=int(layout.get("history", 1)), requireAll=bool(layout.get("requireAll", False)),
                requireLocalFloat=bool(layout.get("requireLocalFloat", False)))
    if not 1 <= meta["history"] <= 10000:
        raise RuleError("最少日线数不正确")
    return rules, meta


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


def fingerprint(snapshot, root=HOME, source=INPUT):
    day = stock_day(snapshot)
    files = [source, root / "strategy.tdx", root / "strategy.json", root / "capital" / (day + ".json"),
             Path(__file__), Path(__file__).with_name("tdx_engine.py"), Path(__file__).with_name("listing_history.py"),
             Path(__file__).with_name("corporate_actions.py"), Path(__file__).with_name("screen_data.py"),
             root / "sources" / "funds.csv", root / "sources" / "float_review.csv",
             root / "sources" / "adr_scope.csv", *ledger_files(root)]
    files += [Path(__file__).with_name(n) for n in ("security_master.py", "price_basis.py", "point_in_time.py")]
    data = [(f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files if f.is_file()]
    key = (SCHEMA, day, snapshot.version, getattr(snapshot, "issue_stamp", 0),
           history.signature(root, day), data)
    return hashlib.sha256(str(key).encode()).hexdigest()


def market_rows(snapshot, pool, source=INPUT):
    """Read one consistent snapshot, excluding pre-listing bars and future SQLite rows."""
    lookup = pd.DataFrame(dict(symbol=list(pool), slot=np.arange(len(pool), dtype=np.int32),
                               start_et=[v["first"] for v in pool.values()]))
    extra = []
    if snapshot.dbfile.is_file() and snapshot.version:
        with store.connect(snapshot.dbfile) as updates:
            extra = [tuple(row) for row in updates.execute(
                "SELECT substr(ticker,3),day,open,high,low,close,volume FROM bars "
                "WHERE ticker LIKE 's:%' AND seq<=?", (snapshot.version,))]
    with duckdb.connect(config={"threads": 4, "memory_limit": "1300MB"}) as db:
        db.register("pool", lookup)
        db.execute("CREATE TEMP TABLE extra(symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE,"
                   "low DOUBLE, close DOUBLE, volume DOUBLE)")
        if extra:
            additions = pd.DataFrame(extra, columns=["symbol", "day", "o", "h", "l", "c", "v"])
            db.register("additions", additions)
            db.execute("INSERT INTO extra SELECT * FROM additions")
        found = db.execute("""
            WITH bars AS (SELECT symbol,date_et,open,high,low,close,volume FROM read_parquet(?)
                          UNION ALL SELECT * FROM extra)
            SELECT slot, (date_et-DATE '1970-01-01')::INTEGER AS d,
                   open AS o,high AS h,low AS l,close AS c,volume AS v
            FROM bars JOIN pool USING(symbol)
            WHERE date_et >= CAST(start_et AS DATE)
            ORDER BY slot,date_et
        """, [str(source)]).fetchnumpy()
    if not len(found["d"]):
        raise ValueError("没有可用的股票日线")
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


def percentiles(returns):
    """Midranks scaled from 0 to 1000, half-up rounding. No rank for a singleton."""
    ranks = pd.DataFrame(returns).rank(method="average", axis=1, na_option="keep").to_numpy()
    size = np.isfinite(returns).sum(axis=1, keepdims=True)
    score = (ranks - 1.) * 1000 / np.maximum(1, size - 1)
    return np.where((size > 1) & np.isfinite(score), np.floor(score + .5), -1).astype(np.int16)


def strength(matrix, breaks, period):
    """Exactly N exchange sessions, never a stale or future close.

    A split or issuer discontinuity invalidates every comparison straddling it.
    """
    output = np.full(matrix.shape, -1, np.int16)
    for end in range(period, len(matrix), 100):
        upto = min(len(matrix), end + 100)
        change = matrix[end:upto] / matrix[end-period:upto-period] - 1
        change[breaks[end:upto] != breaks[end-period:upto-period]] = np.nan
        output[end:upto] = percentiles(change)
    return output


def write_rps(root, names, dates, t, x, scores):
    # One short integer per period in storage. NULL denotes insufficient coverage.
    frame = pd.DataFrame({"slot": x["slot"], "t": t, **{
        f"x{n}": scores[n][t, x["slot"]] for n in PERIODS.values()
    }}, copy=False)
    refs = pd.DataFrame({"slot": np.arange(len(names)), "symbol": names})
    labels = pd.DataFrame({"t": np.arange(len(dates)), "day": dates})
    target = root / "rps.parquet"
    tmp = target.with_suffix(".part")
    with duckdb.connect(config={"threads": 3, "memory_limit": "800MB"}) as db:
        db.register("scores", frame)
        db.register("refs", refs)
        db.register("labels", labels)
        db.execute("""COPY (
          SELECT symbol, day::date AS date_et, nullif(x50,-1)/10 AS rps50,
             nullif(x120,-1)/10 AS rps120, nullif(x250,-1)/10 AS rps250
          FROM scores JOIN refs USING(slot) JOIN labels USING(t)
          ORDER BY slot,t) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""", [str(tmp)])
    tmp.replace(target)


def quality(record, price, vol, day):
    if not record or record.get("asof") != day:
        return "缺当日流通股本"
    if (type(record.get("price")) not in (float, int) or not np.isfinite(record["price"])
            or record["price"] <= 0):
        return "股本快照与收盘价不符"
    if type(record.get("volume")) not in (int, float) or not np.isfinite(record["volume"]) or record["volume"] < 0:
        return "两源成交量不符"
    # A share-class issue must not hide a price or volume conflict. The
    # latter also disqualifies the close as an endpoint for ranking.
    if abs(record["price"] - price) > max(.01, .005 * price):
        return "股本快照与收盘价不符"
    if abs(record["volume"] - vol) > max(100, .03 * vol):
        return "两源成交量不符"
    stamp = record.get("time")
    if stamp or record.get("source") == "tencent_us":
        try:
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return "股本时间戳无效"
        if when.date().isoformat() != day:
            return "股本时间戳与交易日不一致"
        if stamp < market_close(day):
            return "股本快照早于当日收盘"
    if record.get("note"):
        return record["note"]
    if not record.get("shares") or not 0 < record["shares"] <= (record.get("total") or 0):
        return "股本缺失或异常"
    return ""


def prepare(snapshot, pool, quotes, actions, meta, source, progress):
    x = market_rows(snapshot, pool, source)
    syms = list(pool)
    cuts = validate_rows(x, len(syms))
    day = stock_day(snapshot)
    dates, t = calendar_index(x["d"], day)
    n = len(syms)
    prices = np.full((len(dates), n), np.nan)
    gaps = np.zeros(prices.shape, dtype=np.uint16)
    rows, ledger = [], []
    for j, sym in enumerate(syms):
        lo, hi = cuts[j:j + 2]
        times = t[lo:hi]
        days = dates[times].tolist()
        item = pool[sym]
        c = x["c"][lo:hi]
        v = x["v"][lo:hi]
        if len(days) != item["count"] or days[-1] != item["last"] or c[-1] != item["close"]:
            raise ValueError(f"{sym} 行情快照发生变化")
        plan = checked_plan(actions, sym, days, x["o"][lo:hi], c, v, snapshot.baseline["s"])
        if plan.events:
            pf, vf = plan.arrays(len(days))
            if not (np.isfinite(pf).all() and np.isfinite(vf).all() and pf.min() > 0
                    and vf.min() > 0 and pf[-1] == 1 and vf[-1] == 1):
                raise ValueError(f"{sym} 复权因子错误")
            for field in ("o", "h", "l", "c"):
                x[field][lo:hi] *= pf
            v *= vf
        reasons, notes = [], []
        floor = max([plan.usable_from, *(d for d, _ in plan.issues)])
        usable = int(np.searchsorted(days, floor)) if floor else 0
        if usable:
            if len(days) - usable < meta["history"]:
                reasons.append("经核实的连续历史不足" if usable < len(days) else "证券或股本变更待核实")
            # Use precisely the same continuous adjusted interval as the chart.
            # Earlier raw observations remain available for investigation.
            for field in ("o", "h", "l", "c", "v"):
                x[field][lo:lo + min(usable, len(days)-1)] = np.nan
        for d, msg in plan.warnings:
            ledger.append([sym, d, msg])
            notes.append(d + " " + msg)
        for d, msg in plan.issues:
            ledger.append([sym, d, msg])
            pos = int(np.searchsorted(dates, d))
            if pos < len(dates):
                gaps[pos, j] = 1
            if pos >= len(dates) - max(250, meta["history"]):
                reasons.append(d + " " + msg)
            else:
                notes.append(d + " " + msg)
        if days[-1] != day:
            reasons.append("缺当日日线")
        if v[-1] <= 0:
            reasons.append("无有效成交量")
        ref = quotes.get(sym)
        bad = quality(ref, c[-1], v[-1], day)
        identity_issue = item.get("identityIssue")
        if ref and ref.get("securityId", history.sid_of(item)) != history.sid_of(item):
            identity_issue = "股本与当前证券身份不一致"
        if identity_issue:
            reasons.append(identity_issue)
        if bad:
            reasons.append(bad)
            if ref and ref.get("note") and bad != ref["note"]:
                reasons.append(ref["note"])
        shares = None if bad or identity_issue or days[-1] != day or v[-1] <= 0 else ref["shares"]
        if hi - lo < meta["history"]:
            reasons.append(f"历史不足 {meta['history']} 根")
        recent = min(hi - lo, max(meta["history"], 279))
        missing = int(times[-1] - times[-recent] + 1 - recent)
        if missing:
            reasons.append(f"近 {recent} 根缺 {missing} 个交易日")
        if meta.get("requireAll") and np.any(v[-recent:-1] == 0):
            reasons.append(f"近 {recent} 根含零成交记录")
        prices[times, j] = np.where(v > 0, c, np.nan)
        if identity_issue:
            prices[times, j] = np.nan
        if usable:
            prices[times[:usable], j] = np.nan
        if days[-1] == day and bad in ("股本快照与收盘价不符", "两源成交量不符"):
            prices[times[-1], j] = np.nan
        row = dict(symbol=sym, first=days[0], last=days[-1], bars=int(hi-lo),
                   securityId=history.sid_of(item), identityIssue=identity_issue or "",
                   continuityFrom=floor, capitalTime=(ref or {}).get("time") if shares else None,
                   capitalSource=(ref or {}).get("source") if shares else None,
                   shareSteps=[[e[4], e[5]] for e in plan.events if e[3] == "split"],
                   historyRisk=bool(usable or plan.issues or plan.warnings or
                                    times[-1] - times[0] + 1 != len(days) or np.any(v <= 0)),
                   tradedBars=int(np.count_nonzero(v[usable:] > 0)),
                   close=float(c[-1]), volume=float(v[-1]), shares=shares,
                   turnover=float(v[-1]) / shares * 100 if shares and v[-1] > 0 and days[-1] == day else None,
                   issues=list(dict.fromkeys(reasons)), notes=notes[-3:])
        rows.append(row)
    np.cumsum(gaps, axis=0, dtype=np.uint16, out=gaps)
    return x, t, cuts, dates, prices, gaps, rows, ledger


def run_rules(rules, rows, x, t, cuts, ranks, progress, stop):
    size = len(rows)
    # Left padding keeps every instrument's own bar offsets independent.
    for lo in range(0, size, 96):
        if stop.is_set():
            raise Paused()
        hi = min(size, lo + 96)
        progress(f"计算规则 · {hi:,} / {size:,}")
        part = np.arange(cuts[lo], cuts[hi])
        # Do not let a vendor's zero-volume flat placeholder enter a variable
        # COUNT window. Keep an empty current position for non-trading names.
        present = x["v"][part] > 0
        present[cuts[lo+1:hi+1] - 1 - cuts[lo]] = True
        part = part[present]
        slots = x["slot"][part]
        lengths = np.bincount(slots-lo, minlength=hi-lo)
        width = int(max(lengths))
        shape = (hi-lo, width)
        target = slots - lo, width + np.arange(len(slots)) - np.cumsum(lengths)[slots-lo]

        def pack(arr):
            a = np.full(shape, np.nan)
            a[target] = np.where(x["v"][part] > 0, arr, np.nan)
            return a

        inputs = {k: pack(x[k.lower()][part]) for k in "OHLC"}
        inputs["VOL"] = pack(x["v"][part])
        inputs["CAPITAL"] = pack(x["capital"][part])
        ext = {}
        for channel, period in PERIODS.items():
            vals = ranks[period][t[part], slots]
            ext[channel] = pack(np.where(vals < 0, np.nan, vals))
        cumulative = np.zeros(hi-lo, dtype=bool)
        result = evaluate(rules, inputs, ext, cumulative=cumulative)
        numbers = np.array(list(result.values())).T
        for pos, row in enumerate(rows[lo:hi]):
            row["cumulativeCount"] = bool(cumulative[pos])
            row["values"] = [None if not np.isfinite(v) else float(v) for v in numbers[pos]]
            for k, n in PERIODS.items():
                v = ext[k][pos, -1]
                row["rps" + str(n)] = float(v / 10.) if np.isfinite(v) and not (
                    "缺当日日线" in row["issues"]) else None
            signal = row["values"][-1]
            if signal is None and not row["issues"]:
                row["issues"].append("规则所需数据不足")
            row["status"] = "review" if row["issues"] else "pass" if signal == 1 else "fail"


def screening(snapshot, pool, quotes, actions, root, source, progress, stop):
    check_cutoff(snapshot)
    history.check_membership(snapshot, stock_day(snapshot), pool)
    signature = fingerprint(snapshot, root, source)
    rules, meta = strategy(root)
    received = sum(bool(quotes.get(sym, {}).get("shares")) for sym in pool)
    quotes = verified_capital(root, stock_day(snapshot), pool, quotes, meta)
    x, t, cuts, dates, prices, gaps, rows, ledger = prepare(
        snapshot, pool, quotes, actions, meta, source, progress)
    day = dates[-1]
    count = len(rows)
    covered = sum(r["last"] == day and r["volume"] > 0 for r in rows)
    if covered < .85 * count:
        raise ValueError(f"{day} 有效日线仅 {covered:,} / {count:,}，等待收盘补齐后再排名")
    ranks = {}
    samples = {}
    for n in PERIODS.values():
        if stop.is_set():
            raise Paused()
        progress(f"计算 {n} 日全市场 RPS")
        # Only the final cross-section belongs to today's universe. Prior
        # cross-sections must come from the security pool known on each date.
        ranks[n] = np.full(prices.shape, -1, dtype=np.int16)
        ranks[n][-1] = strength(prices[-n-1:], gaps[-n-1:], n)[-1]
        samples[str(n)] = int((ranks[n][-1] >= 0).sum())
    del prices, gaps
    previous = history.load_inputs(root, pool, rows, dates, t, cuts, x, ranks)
    for row in rows:
        row.pop("shareSteps")
    run_rules(rules, rows, x, t, cuts, ranks, progress, stop)
    if meta["requireAll"]:
        for row in rows:
            if row["cumulativeCount"] and row["historyRisk"] and not row["issues"]:
                row["issues"].append("累计 COUNT 涉及更早的缺口或待核行情")
                row["status"] = "review"
            if None in row["values"] and not row["issues"]:
                row["issues"].append("规则中存在缺失指标")
                row["status"] = "review"
    progress("核对结果并写入本地")
    check_cutoff(snapshot)
    if signature != fingerprint(snapshot, root, source):
        raise ValueError("计算期间输入文件发生变化，请重新选股")
    write_rps(root, list(pool), dates, t, x, ranks)
    branch_indices = {key: next(i for i, rule in enumerate(rules) if rule.name == key)
                      for key in meta["branches"]}
    for row in rows:
        row["hits"] = [key for key, i in branch_indices.items()
                       if row["values"][i] == 1 and row["status"] == "pass"]
    counts = Counter(r["status"] for r in rows)
    if any(r["status"] == "pass" and (r["last"] != day or r["volume"] <= 0 or not r["shares"]
                                       or r["issues"] or r["values"][-1] != 1) for r in rows):
        raise ValueError("选股结果未通过完整性校验")
    payload = dict(day=day, version=snapshot.version, generated=int(time.time()), meta=meta,
                   counts=dict(counts), samples=samples, covered=covered, total=count,
                   availableFloat=received, classChecked=sum(bool(quotes.get(sym, {}).get("shares")) for sym in pool),
                   validFloat=sum(bool(r["shares"]) for r in rows), eventsThrough=actions.through,
                   signature=signature, rows=rows)
    check_cutoff(snapshot)
    history.check_membership(snapshot, day, pool)
    if signature != fingerprint(snapshot, root, source):
        raise ValueError("发布前输入文件发生变化，请重新选股")
    payload["history"] = {**previous, **history.publish(root, snapshot, pool, quotes, payload)}
    exports(root, payload, ledger)
    save_json(root / "latest.json", payload)
    return payload


def exports(root, payload, ledger):
    def csvfile(name, headings, records):
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(headings)
        w.writerows(records)
        atomic(root / name, buf.getvalue().encode("utf-8-sig"))

    rows = payload["rows"]
    header = ["美东日期", "代码", "结果", "路径", "收盘价", "成交股数", "流通股数", "换手率%",
              "RPS50", "RPS120", "RPS250", "首根日线", "末日", "日线数", "参与计算的成交日", "待核查", "历史提示"]
    header.append("证券 ID")
    header.extend(x["name"] or "最终输出" for x in payload["meta"]["rules"])

    def fields(r):
        return [payload["day"], r["symbol"],
                {"pass": "入选", "fail": "未入选", "review": "待核查"}[r["status"]],
                " + ".join(r["hits"]), r["close"], r["volume"], r["shares"], r["turnover"],
                r["rps50"], r["rps120"], r["rps250"], r["first"], r["last"], r["bars"],
                r["tradedBars"], " / ".join(r["issues"]), " / ".join(r["notes"]), r["securityId"], *r["values"]]

    csvfile("screen.csv", header, map(fields, rows))
    csvfile("selected.csv", header, (fields(r) for r in rows if r["status"] == "pass"))
    csvfile("review.csv", header, (fields(r) for r in rows if r["status"] == "review"))
    csvfile("price_review.csv", ["代码", "日期", "提示"], ledger)


def verified_capital(root, day, pool, quotes, meta):
    result = quotes.copy()
    if meta["requireLocalFloat"]:
        for adr in read_table(root / "sources" / "adr_scope.csv"):
            symbol = adr["symbol"]
            if (symbol in result and symbol in pool and adr["name"] == pool[symbol]["name"]
                    and adr["scope"] in ("cross_listed", "unknown") and not result[symbol].get("note")):
                result[symbol] = dict(result[symbol], shares=None, note="待核对在美流通 ADS 与全球股数口径")
    for flag in read_table(root / "sources" / "float_review.csv"):
        symbol = flag["symbol"]
        name = flag.get("name")
        # A continuing hold requires the exact security name. A legacy
        # symbol-only observation is valid for that date only.
        until = flag.get("until") or ("9999-12-31" if name else flag["day"])
        if (symbol in quotes and symbol in pool and (not name or name == pool[symbol]["name"])
                and flag["day"] <= day <= until
                and flag["evidence"] and flag["reason"]):
            result[symbol] = dict(quotes[symbol], shares=None, note=flag["reason"])
    return history.guard_classes(day, pool, result)


def execute(snapshot, *, root=HOME, source=INPUT, online=True, retry=False, batches=(),
            progress=print, stop=None):
    root.mkdir(parents=True, exist_ok=True)
    stop = stop or threading.Event()
    pool = dict(sorted(stocks(snapshot, root).items()))
    day = stock_day(snapshot)
    progress(f"{day} · 核对拆合股和现金分红")
    feeds = Feeds(stop, root) if online else None
    try:
        try:
            sync_events(root, day, feeds)
        except (Unavailable, KeyError, ValueError, TypeError):
            LOG.warning("未取得完整的公司行动文件")
        # Persist the closing quotes even when the action manifest is delayed.
        # Tomorrow's share counts cannot stand in for today's observation.
        recheck = quote_gaps(read_json(root / "latest.json"), day) if retry else set()
        quotes = sync_capital(root, day, pool, feeds, progress, batches, retry=retry, recheck=recheck)
        actions = Actions(root)
        if actions.through < day:
            raise ValueError("公司行动清单尚未覆盖 " + day + "，等待数据源发布")
    finally:
        if feeds:
            feeds.close()
    if not quotes:
        raise ValueError("缺少 " + day + " 当日的流通股本快照")
    progress(f"核对 {len(pool):,} 个代码的日线、日期和复权")
    return screening(snapshot, pool, quotes, actions, root, source, progress, stop)


def main():
    from terminal import Snapshot
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="只使用本地数据")
    parser.add_argument("--refresh", action="store_true", help="重试缺失、异常的流通股数")
    args = parser.parse_args()
    with store.writer_lock(HOME / "screen.sqlite3") as acquired:
        if not acquired:
            raise SystemExit("选股任务已在运行")
        payload = execute(Snapshot(), online=not args.offline, retry=args.refresh,
                          progress=lambda s: print(s, flush=True))
        print(payload["day"], payload["counts"], payload["samples"], HOME / "selected.csv")


if __name__ == "__main__":
    main()
