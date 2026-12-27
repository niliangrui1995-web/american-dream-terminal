"""Recheck the published RPS ranks, inputs, CSVs and positive outcomes offline."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import json
from math import floor, isclose

import duckdb

from corporate_actions import Actions, read_table
from price_basis import checked_plan
from point_in_time import sid_of
from screen_data import HOME, read_json, save_json, stocks
from screener import (INPUT, PERIODS, calendar_index, fingerprint, market_rows, quality,
                      validate_rows, verified_capital)


def check(flag, message):
    if not flag:
        raise ValueError(message)


def rank_by_sort(changes):
    # Count strictly lower and exactly equal returns. This does not use the
    # DataFrame ranking function, nor the calculation's historical rank cache.
    sorted_values = sorted(changes.values())
    if len(sorted_values) < 2:
        return {}
    result = {}
    for sym, value in changes.items():
        a = bisect_left(sorted_values, value)
        b = bisect_right(sorted_values, value)
        result[sym] = floor((a+b-1) * 500 / (len(sorted_values)-1) + .5) / 10
    return result


def verify(snapshot, *, root=HOME, source=INPUT):
    report = read_json(root / "latest.json")
    check(report and report["signature"] == fingerprint(snapshot, root, source), "结果缺失或已经过期")
    day = report["day"]
    pool = dict(sorted(stocks(snapshot, root).items()))
    rows = {r["symbol"]: r for r in report["rows"]}
    check(len(rows) == len(pool) == len(report["rows"]) and set(rows) == set(pool), "股票池不一致")
    check(Counter(r["status"] for r in rows.values()) == report["counts"], "状态计数不一致")
    raw = read_json(root / "capital" / (day + ".json"))
    quotes = verified_capital(root, day, pool, raw, report["meta"])
    book = Actions(root)
    x = market_rows(snapshot, pool, source)
    cuts = validate_rows(x, len(pool))
    dates, t = calendar_index(x["d"], day)
    check(dates[-1] == day <= book.through, "公司行动或交易日历未覆盖截点")
    returns = {n: {} for n in PERIODS.values()}
    selected = set()
    for j, (sym, item) in enumerate(pool.items()):
        r = rows[sym]
        lo, hi = cuts[j:j+2]
        ts = dates[t[lo:hi]].tolist()
        prices = x["c"][lo:hi]
        volumes = x["v"][lo:hi]
        plan = checked_plan(book, sym, ts, x["o"][lo:hi], prices, volumes, snapshot.baseline["s"])
        check(sid_of(item) == r["securityId"], f"{sym} 证券身份有变更")
        check(item["last"] == r["last"] == ts[-1] and r["first"] == ts[0] and
              item["count"] == r["bars"] == len(ts) and r["close"] == prices[-1] and
              r["volume"] == volumes[-1], f"{sym} 原始行情不一致")
        bad = quality(quotes.get(sym), prices[-1], volumes[-1], day)
        if r["status"] == "pass":
            check(ts[-1] == day and volumes[-1] > 0 and not bad and not r["issues"] and
                  r["values"][-1] == 1 and len(ts) >= report["meta"]["history"],
                  f"{sym} 不满足入选前提")
            check(r["shares"] == quotes[sym]["shares"] and
                  isclose(r["turnover"], volumes[-1] * 100 / r["shares"], rel_tol=1e-12),
                  f"{sym} 换手率分母或精度异常")
            if report["meta"].get("requireAll"):
                check(None not in r["values"], f"{sym} 入选指标有空值")
                start = len(ts) - report["meta"]["history"]
                if r.get("cumulativeCount"):
                    start = 0
                    check(not plan.warnings, f"{sym} 累计窗口有未确认的旧记录")
                check(all(volumes[start:] > 0) and ts[start:] == dates[start-len(ts):].tolist()
                      and plan.usable_from <= ts[start] and all(d < ts[start] for d, _ in plan.issues),
                      f"{sym} 入选窗口存在缺口、零成交或公司行动疑点")
            selected.add(sym)
        if r.get("identityIssue") or ts[-1] != day or not volumes[-1] or bad in ("股本快照与收盘价不符", "两源成交量不符"):
            continue
        # Only the four endpoints and action steps between them are needed.
        # Reconstruct price multipliers independently, in reverse date order.
        multipliers = {}
        for i, p, *_ in plan.events:
            multipliers[i] = multipliers.get(i, 1.) * p
        for n in returns:
            if len(dates) <= n:
                continue
            start = dates[-n-1]
            k = bisect_left(ts, start)
            if (ts[k] != start or not volumes[k] or plan.usable_from > start or
                    any(start < d <= day for d, _ in plan.issues)):
                continue
            factor = 1.
            for index in sorted(multipliers, reverse=True):
                if index > k:
                    factor *= multipliers[index]
            returns[n][sym] = float(prices[-1] / (prices[k] * factor) - 1)
    with duckdb.connect(config={"threads": 3}) as db:
        data = db.execute("SELECT symbol,rps50,rps120,rps250 FROM read_parquet(?) WHERE date_et=?::date",
                          [str(root / "rps.parquet"), day]).fetchall()
    cache = {s: dict(zip((50, 120, 250), v, strict=True)) for s, *v in data}
    check(len(cache) == len(data) == sum(r["last"] == day for r in rows.values()), "排名缓存末日条数不符")
    samples = {}
    for n, values in returns.items():
        ranks = rank_by_sort(values)
        mismatch = [s for s, r in rows.items() if
                    r["rps"+str(n)] != ranks.get(s) or cache.get(s, {}).get(n) != ranks.get(s)]
        check(not mismatch, f"{n}日排名不一致 {len(mismatch)} 个，示例 {mismatch[:8]}")
        samples[str(n)] = len(ranks)
    check(samples == report["samples"], "排名样本数不一致")
    csv_rows = read_table(root / "selected.csv")
    check(len(selected) == len(csv_rows) and {r["代码"] for r in csv_rows} == selected,
          "入选 CSV 与终端名单不一致")
    check(report["signature"] == fingerprint(snapshot, root, source), "校验时行情或公式发生变化")
    details = dict(day=day, symbols=len(rows), ranked=samples, checked=len(rows)*len(returns),
                   selected=len(selected), rules=len(report["meta"]["rules"]), signature=report["signature"])
    save_json(root / "audit" / "results.json", details)
    return details


if __name__ == "__main__":
    from terminal import Snapshot
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(verify(Snapshot()), ensure_ascii=False, indent=2))
