"""Recheck the published RPS ranks, inputs, CSVs and positive outcomes offline."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import json
from math import floor
import time

import duckdb
import numpy as np

import close_review
import market_cap
from corporate_actions import Actions, read_table
from price_basis import checked_plan
from point_in_time import sid_of
from screen_data import HOME, read_json, save_json, stocks
from screen_inputs import (INPUT, MIN_MARKET_CAP_USD, PERIODS, calendar_index, fingerprint, market_rows, quality,
                           validate_rows)
from strategy_modes import strategies
import verify_rules
import volume_review


def check(flag, message):
    if not flag:
        raise ValueError(message)


def rank_by_sort(changes):
    # Count strictly lower and exactly equal returns. This does not use the
    # DataFrame ranking function, nor the calculation's historical rank cache.
    changes = dict(zip(changes, np.round(list(changes.values()), 12)))
    sorted_values = sorted(changes.values())
    if len(sorted_values) < 2:
        return {}
    result = {}
    for sym, value in changes.items():
        a = bisect_left(sorted_values, value)
        b = bisect_right(sorted_values, value)
        result[sym] = floor((a+b-1) * 500 / (len(sorted_values)-1) + .5) / 10
    return result


def verify(snapshot, *, root=HOME, source=INPUT, report=None, output=None):
    if report is None:
        report = read_json(root / "latest.json")
    check(report and report["signature"] == fingerprint(snapshot, root, source), "结果缺失或已经过期")
    day = report["day"]
    check(report["meta"].get("minMarketCap") == MIN_MARKET_CAP_USD, "最低市值条件不一致")
    check(report["meta"].get("excludeUSDepositary") is True, "未执行美国存托股排除规则")
    caps, asof, provider = market_cap.screen_data_source(snapshot, day)
    origin = {"capSource": provider} if provider == "Tencent" else {}
    check(report["meta"].get("capAsOf") == asof, "市值日期依据不一致")
    (rules, meta), alternate = strategies(root)
    check(report["meta"] == dict(meta, capAsOf=asof, **origin), "策略版本或规则定义不一致")
    comparison = report.get("comparison")
    check(bool(alternate) == bool(comparison), "缺少回撤对照或出现多余模式")
    if alternate:
        check(comparison["meta"] == dict(alternate[1], capAsOf=asof, **origin), "对照模式版本不一致")
    if output is None:
        output = root / "preview" if report.get("preliminary") else root
    review = close_review.current(snapshot, day)
    conflicts = close_review.conflicts(review)
    pool = dict(sorted(stocks(snapshot, root).items()))
    rows = {r["symbol"]: r for r in report["rows"]}
    check(len(rows) == len(pool) == len(report["rows"]) and set(rows) == set(pool), "股票池不一致")
    check(Counter(r["status"] for r in rows.values()) == report["counts"], "状态计数不一致")
    quotes = volume_review.confirmed_quotes(snapshot, day,
                                           read_json(root / "closing_quotes" / (day + ".json"), {}))
    book = Actions(root)
    x = market_rows(snapshot, pool, source)
    cuts = validate_rows(x, len(pool))
    dates, t = calendar_index(x["d"], day)
    check(dates[-1] == day <= book.through, "公司行动或交易日历未覆盖截点")
    returns = {n: {} for n in PERIODS.values()}
    selected = set()
    scalar_checks = 0
    other_status = {}
    for j, (sym, item) in enumerate(pool.items()):
        r = rows[sym]
        lo, hi = cuts[j:j+2]
        ts = dates[t[lo:hi]].tolist()
        prices = x["c"][lo:hi]
        volumes = x["v"][lo:hi]
        plan = checked_plan(book, sym, ts, x["o"][lo:hi], prices, volumes, snapshot.baseline["s"])
        check(sid_of(item) == r["securityId"], f"{sym} 证券身份有变更")
        cap = caps.get(item["id"])
        check(r["marketCap"] == cap, f"{sym} 市值与当日快照不一致")
        if r["values"][-1] == 1 and not r["issues"]:
            expected = "pass" if cap is not None and cap >= MIN_MARKET_CAP_USD else "fail"
            check(cap is not None and r["status"] == expected, f"{sym} 市值筛选结果不一致")
        check(item["last"] == r["last"] == ts[-1] and r["first"] == ts[0] and
              item["count"] == r["bars"] == len(ts) and r["close"] == prices[-1] and
              r["volume"] == volumes[-1], f"{sym} 原始行情不一致")
        ref = quotes.get(sym, {})
        bad = quality(ref, prices[-1], volumes[-1], day) or conflicts.get(item["id"])
        eligible = (not bad and ts[-1] == day and volumes[-1] > 0 and not item.get("identityIssue")
                    and (not ref or ref.get("securityId") == sid_of(item)))
        check((r["status"] == "review") == bool(r["issues"]), f"{sym} 待核状态不一致")
        check(r["status"] in ("pass","review","fail"), f"{sym} 状态无效")
        changed = comparison["changes"].get(sym, {}) if comparison else {}
        alt_status = changed.get("status", r["status"])
        if alternate:
            other_status[sym] = alt_status
        if not r["issues"] or alt_status == "pass":
            check(eligible, f"{sym} 不满足当日行情核验条件")
            floor_day = max([plan.usable_from, *(d for d, _ in plan.issues)])
            start = bisect_left(ts, floor_day)
            data, valid = verify_rules.adjusted_inputs(
                {k:v[lo:hi] for k,v in x.items()}, start, len(ts), plan.events)
            prior = None

            def external(channel, i):
                nonlocal prior
                n = PERIODS.get(channel)
                if not n:
                    return None
                if i == len(data["C"]) - 1:
                    value = r["rps"+str(n)]
                elif report["history"].get("priorDays"):
                    if prior is None:
                        with duckdb.connect() as db:
                            old = db.execute("""SELECT date_et::VARCHAR,rps50,rps120,rps250
                                FROM read_parquet(?) WHERE symbol=? AND date_et<?::DATE""",
                                [str(output/"rps.parquet"), sym, day]).fetchall()
                        by_day = {d: dict(zip((50,120,250), values)) for d, *values in old}
                        prior = [by_day.get(d,{}) for d, keep in zip(ts[start:],valid,strict=True) if keep]
                    value = prior[i].get(n)
                else:
                    return None
                return None if value is None else round(value*10)

            if not r["issues"]:
                scalar_checks += verify_rules.compare(rules,r["values"],data,external,sym)
                check(r["status"] == ("pass" if r["values"][-1] == 1 and cap is not None
                                       and cap >= MIN_MARKET_CAP_USD else "fail"), f"{sym} 选股状态不一致")
            if alternate and (alt_status == "pass" or r["status"] == "pass"):
                alt = r["values"].copy()
                for pos, value in changed.get("columns", ()):
                    alt[pos] = value
                scalar_checks += verify_rules.compare(alternate[0],alt,data,external,sym)
                check((alt_status == "pass") == (not changed.get("issues", r["issues"]) and alt[-1] == 1
                        and cap is not None and cap >= MIN_MARKET_CAP_USD), f"{sym} 对照模式信号不符")
        if r["status"] == "pass":
            floor = max([plan.usable_from, *(d for d, _ in plan.issues)])
            traded = int((volumes[bisect_left(ts, floor):] > 0).sum())
            check(ts[-1] == day and volumes[-1] > 0 and not bad and not r["issues"] and
                  r["values"][-1] == 1 and traded == r["tradedBars"] and traded >= report["meta"]["history"],
                  f"{sym} 不满足入选前提")
            check(eligible, f"{sym} 行情与证券身份不一致")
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
        if not eligible:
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
                          [str(output / "rps.parquet"), day]).fetchall()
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
    if alternate:
        other = {s for s,status in other_status.items() if status == "pass"}
        check(Counter(other_status.values()) == comparison["counts"] and
              sorted(other-selected) == comparison["added"] and sorted(selected-other) == comparison["removed"],
              "对照模式证券数量或差异不符")
    csv_rows = read_table(output / "selected.csv")
    check(len(selected) == len(csv_rows) and {r["代码"] for r in csv_rows} == selected,
          "入选 CSV 与终端名单不一致")
    check(all(r["美东日期"] == day == r["末日"] and
              r["批次"] == report["signature"] and r["策略版本"] == meta["strategyId"] and
              r["回撤模式"] == meta["drawdownMode"] and
              r["核验状态"] == ("初选" if report.get("preliminary") else "终核") and
              r["生成时间（UTC）"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(report["generated"])) and
              r["证券 ID"] == rows[r["代码"]]["securityId"] and
              float(r["成交股数"]) == rows[r["代码"]]["volume"] and
              r["市值日期依据"] == market_cap.cap_basis(report["meta"]) and
              r["市值（美元）"] == str(caps.get("s:" + r["代码"])) and
              r["最低市值（美元）"] == str(MIN_MARKET_CAP_USD) for r in csv_rows),
          "入选 CSV 日期、证券身份、成交量或市值与当日快照不一致")
    check(report["signature"] == fingerprint(snapshot, root, source), "校验时行情或公式发生变化")
    details = dict(day=day, symbols=len(rows), ranked=samples, checked=len(rows)*len(returns),
                   selected=len(selected), rules=len(rules), scalarChecks=scalar_checks,
                   strategyId=meta["strategyId"], signature=report["signature"])
    save_json(output / "audit" / "results.json", details)
    return details


if __name__ == "__main__":
    from market_snapshot import Snapshot
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(json.dumps(verify(Snapshot()), ensure_ascii=False, indent=2))
