"""Offline reconciliation of every chart with its listing and quote basis."""
from collections import Counter
import hashlib
import json
from math import isclose, prod
from pathlib import Path

import duckdb
import numpy as np

import daily_store as store
from price_basis import QuoteBasis, checked_plan, held_days, version
from security_master import effective_start, stamp


def require(ok, message):
    if not ok:
        raise ValueError(message)


def audit(snapshot, root, source):
    from screen_inputs import calendar_index, market_rows, stock_day, validate_rows
    pool = {item["symbol"]: item for item in snapshot.items.values() if item["id"].startswith("s:")}
    sids = {t["securityId"] for t in pool.values()}
    require(len(sids) == len(pool), "证券 ID 重复")
    day = stock_day(snapshot)
    pricing = QuoteBasis(root)
    result = pricing.quotes(snapshot)
    book = pricing.book
    require(book and book.through >= day, "公司行动清单缺失或滞后")
    x = market_rows(snapshot, pool, source)
    cuts = validate_rows(x, len(pool))
    days, t = calendar_index(x["d"], day)
    issues, events, totals = {}, Counter(), Counter()
    fatals, blocked_symbols, insufficient = [], [], []
    for j, (symbol, item) in enumerate(pool.items()):
        key = item["id"]
        lo, hi = cuts[j:j+2]
        dates = days[t[lo:hi]].tolist()
        raw = x["c"][lo:hi]
        vol = x["v"][lo:hi]
        require(dates[0] >= effective_start(key, snapshot.issues), symbol + " 越过证券生效日")
        require((dates[0], dates[-1], len(dates), raw[-1]) ==
                (item["first"], item["last"], item["count"], item["close"]), symbol + " 目录与行情不一致")
        prior_days = held_days(item)
        missing_days = item.get("missingTradeDays", ())
        if missing_days:
            missing = set(missing_days)
            require(list(missing_days) == sorted(missing)
                    and all(snapshot.baseline["s"] < d < snapshot.asof for d in missing)
                    and missing.isdisjoint(dates) and missing.isdisjoint(item.get("priorCloseDays", ())),
                    symbol + " 缺失日线标记与日期、源行情或 CTA 证据不符")
        plan = checked_plan(book, symbol, dates, x["o"][lo:hi], raw, vol, snapshot.baseline["s"],
                            issue_start=item.get("issueStart"), prior_days=prior_days, missing_days=missing_days)
        if plan.issues or item.get("identityIssue"):
            issues[symbol] = dict(identity=item.get("identityIssue"), action=plan.issues)
        events.update(e[3] for e in plan.events)
        pf, vf = plan.arrays(len(dates))
        for factors in (pf, vf):
            require(np.isfinite(factors).all() and factors.min() > 0 and factors[-1] == 1.,
                    symbol + " 前复权因子非正或末日错误")
        for field in "ohlc":
            adjusted = x[field][lo:hi] * pf
            require(np.isfinite(adjusted).all() and adjusted.min() > 0, symbol + " 复权价格非法")
        traded = np.flatnonzero(vol > 0)
        totals["omittedZero"] += len(vol)-len(traded)
        totals["traded"] += len(traded)
        last, close, prev, adjusted, warning = result["quotes"][key]
        if not len(traded):
            require(last is None and close is None and prev is None and adjusted is None, symbol + " 无成交仍显示报价")
            totals["noTrades"] += 1
            insufficient.append(symbol)
            continue
        b = int(traded[-1])
        require(dates[b] == last, symbol + " 实际成交日期不匹配")
        if last in item.get("priorCloseDays", ()):
            require(close is None and prev is None and adjusted is None and warning,
                    symbol + " CTA 仅有前收仍显示当日价格或涨跌")
            totals["priorCloseOnly"] += 1
        else:
            require(raw[b] == close, symbol + " 实际收盘不匹配")
        floor = max([plan.usable_from, *(d for d, _ in plan.issues)])
        start = next((int(i) for i in traded if dates[i] >= floor), None)
        if start is not None:
            anchored = pf / pf[start]
            expected = prod(e[1] for e in plan.events if start < e[0] <= b)
            require(anchored[start] == 1. and np.isfinite(anchored[start:]).all()
                    and isclose(anchored[b] * expected, 1., rel_tol=1e-10),
                    symbol + " 后复权首尾基准错误")
            totals["backwardAnchors"] += 1
        if len(traded) < 2 or item.get("identityIssue"):
            require(adjusted is None, symbol + " 不足两个有效成交日")
            insufficient.append(symbol)
            continue
        a = int(traded[-2])
        if any(dates[a] <= d <= last for d in prior_days):
            require(prev is None and adjusted is None and warning, symbol + " 缺失日线或 CTA 仅有前收仍进行跨日比较")
            if close is not None and any(dates[a] <= d < last for d in missing_days):
                require("缺失日线" in warning, symbol + " 缺失日线未正确标注")
            totals["blockedReturns"] += 1
            blocked_symbols.append(symbol)
            continue
        blocked = (plan.usable_from > dates[a] or any(dates[a] < d <= last for d, _ in plan.issues))
        if blocked:
            totals["blockedReturns"] += 1
            blocked_symbols.append(symbol)
            if adjusted is not None:
                fatals.append(symbol + " 待核期间显示了复权日涨跌")
            continue
        # Independent multiplication only over the two actual trade endpoints.
        ratio = prod(e[1] for e in plan.events if a < e[0] <= b)
        expected = raw[a] * ratio
        if (prev != raw[a] or adjusted is None or not isclose(adjusted, expected, rel_tol=1e-11)
                or not isclose(close / adjusted, raw[b]*pf[b] / (raw[a]*pf[a]), rel_tol=1e-11)):
            fatals.append(symbol + " 日涨跌基准与复权日线不符")
        else:
            totals["verifiedReturns"] += 1
            totals["adjustedReturns"] += int(not isclose(prev, adjusted, rel_tol=1e-12))
    require(not fatals, f"{len(fatals)} 个报价有分歧，示例 {fatals[:10]}")
    with duckdb.connect(config={"threads": 2}) as db:
        import pandas as pd
        limits = pd.DataFrame({"symbol": list(pool), "since_day": [r["first"] for r in pool.values()]})
        db.register("limits", limits)
        pre = db.execute("""SELECT count(*) FROM read_parquet(?) JOIN limits USING(symbol)
                          WHERE date_et < since_day::date""", [str(source)]).fetchone()[0]
    require(version(root) == result["revision"] and snapshot.issue_stamp == stamp(snapshot.dbfile),
            "核对过程中基准变更")
    require(result["priorRevision"] == snapshot.prior_revision and snapshot._prior_dates() == snapshot.prior_dates,
            "核对过程中 CTA 前收证据已变化，等待新快照")
    require(snapshot._missing_trade_dates() == snapshot.missing_trade_dates,
            "核对过程中缺失日线证据已变化，等待新快照")
    return dict(asof=day, securities=len(pool), first=days[0], sessions=len(days),
                dataset=dict(asof=snapshot.asof, version=snapshot.version,
                             directoryDay=snapshot.directory_day, volumeRevision=snapshot.volume_revision,
                             catalogSHA256=hashlib.sha256(snapshot.catalog_bytes).hexdigest(),
                             files={kind: store.file_hash(path) for kind, (path, _) in snapshot.files.items()}),
                bars=len(x["d"]), priorRowsExcluded=pre, counts=dict(totals), actions=dict(events),
                issues=issues, blockedSymbols=blocked_symbols, insufficientHistory=insufficient,
                identityRevision=result["identityRevision"], priorRevision=result["priorRevision"],
                actionRevision=result["revision"])


if __name__ == "__main__":
    import argparse
    from market_paths import DATA
    from market_snapshot import Snapshot
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not (Path(__file__).with_name("corporate_actions.py").exists()
            and Path(__file__).with_name("screener.py").exists()):
        parser.error("全市场复权核验需要公司行动与选股模块及其本机数据")
    snap = Snapshot(data_dir=args.data)
    summary = audit(snap, args.data/"screening", snap.files["s"][0])
    if args.output:
        from screen_data import save_json
        save_json(args.output, summary)
    summary["issues"] = len(summary["issues"])
    print(json.dumps(summary, ensure_ascii=False))
