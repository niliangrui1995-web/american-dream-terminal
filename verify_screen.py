"""Recheck the published RPS ranks, inputs, CSVs and positive outcomes offline."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import csv
from itertools import zip_longest
import json
from math import floor
import time

import duckdb
import numpy as np

import close_review
import market_cap
from corporate_actions import Actions
from price_basis import checked_plan
from point_in_time import check_membership, sid_of, unrepresented
from screen_data import HOME, closing_reference, read_closing_archive, read_json, save_json, stocks
from screen_publication import CSV_RUN, csv_header
from screen_inputs import (ALL_FIELDS, ENDPOINT, FIELDS, INPUT, MIN_MARKET_CAP_USD, PERIODS, RANK_FIELDS,
                           adjusted_prices, calendar_index,
                           current_prints, disputed_inputs, fingerprint, gap_volumes, market_rows, quality, retained_print,
                           screen_identity, validate_rows)
from strategy_modes import strategies
import verify_rules
import volume_review


def check(flag, message):
    if not flag:
        raise ValueError(message)


def _verify_csv(path, header, expected):
    # DictReader would hide duplicated headings. Require the raw dimensions,
    # order, exact serialized numbers, empty fields and row count instead.
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as source:
            rows = csv.reader(source, strict=True)
            check(next(rows, None) == header and len(set(header)) == len(header),
                  f"CSV {path.name} 列名或列序不符")
            for i, (actual, record) in enumerate(zip_longest(rows, expected), 2):
                check(actual is not None and record is not None and len(actual) == len(header) == len(record),
                      f"CSV {path.name} 第 {i} 行缺失、重复或列数不符")
                for column, value, saved in zip(header, record, actual, strict=True):
                    if saved != ("" if value is None else str(value)):
                        raise ValueError(f"CSV {path.name} 第 {i} 行「{column}」与核验结果不一致")
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ValueError(f"CSV {path.name} 缺失或无法解析") from exc


def verify_exports(output, report, ledger=None):
    meta = report["meta"]
    header = csv_header(meta)
    prior = set(report.get("history", {}).get("priorCloseOnly", ()))
    missing = set(report.get("history", {}).get("missingDaily", ())) | prior
    status = {"pass":"入选", "fail":"未入选", "review":"待核查"}
    batch = [meta["strategyId"], meta["drawdownMode"], "初选" if report["preliminary"] else "终核",
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(report["generated"])), report["signature"]]

    def expected(row):
        basis = market_cap.cap_basis(meta) if row["marketCap"] else ""
        carried = row["symbol"] in prior
        stale = row["symbol"] in missing and row["last"] != report["day"]
        return [report["day"], row["symbol"], status[row["status"]], " + ".join(row["hits"]),
                None if carried or stale else row["close"], None if stale else row["volume"],
                *(row["rps"+str(n)] for n in (50, 120, 250)),
                row["first"], row["last"], row["bars"], row["tradedBars"],
                " / ".join(row["issues"]), " / ".join(row["notes"]), row["securityId"],
                row["marketCap"], MIN_MARKET_CAP_USD, *row["values"], basis, *batch]

    for name, state in (("screen.csv", None), ("selected.csv", "pass"), ("review.csv", "review")):
        rows = (expected(r) for r in report["rows"] if not state or r["status"] == state)
        _verify_csv(output/name, header, rows)
    if ledger is not None:
        _verify_csv(output/"price_review.csv", ["代码", "日期", "提示", *CSV_RUN],
                    ([*entry, *batch] for entry in ledger))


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


def _prior_ranks(path, day, symbols):
    """Read a bounded range from the symbol-sorted export only on a historical lookup."""
    result = {}
    with duckdb.connect(config={"threads": 3, "memory_limit": "192MB"}) as db:
        cursor = db.execute("""SELECT symbol,date_et::VARCHAR,rps50,rps120,rps250
            FROM read_parquet(?) WHERE symbol BETWEEN ? AND ? AND date_et<?::DATE
            AND (rps50 IS NOT NULL OR rps120 IS NOT NULL OR rps250 IS NOT NULL)""",
                            [str(path), symbols[0], symbols[-1], day])
        while records := cursor.fetchmany(4096):
            for symbol, when, short, medium, long in records:
                by_day = result.setdefault(symbol, {})
                check(when not in by_day, f"{symbol} {when} 历史排名重复")
                # EXTDATA_USER channel order is 120, 250, 50.
                by_day[when] = (medium, long, short)
    return result


def verify(snapshot, *, root=HOME, source=INPUT, report=None, output=None):
    if report is None:
        report = read_json(root / "latest.json")
    identity = screen_identity(snapshot, root, source)
    check(report and report["signature"] == close_review.evidence_digest(identity), "结果缺失或已经过期")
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
    pool = dict(sorted(stocks(snapshot, root).items()))
    conflicts = close_review.conflicts(review, items=snapshot.items)
    late = close_review.late_entries(identity[1], day, review.get("screenReceipts", {}))
    pending_listings = unrepresented(snapshot, root)
    check_membership(snapshot, day, pool, preview=report["preliminary"],
                     pending=pending_listings, root=root,
                     expected=report.get("history", {}).get("missingDaily"))
    prior = close_review.prior_only(review, book=getattr(snapshot, "issues", {}))
    prior.update(close_review.prior_only(review, items=snapshot.items))
    check(report.get("history", {}).get("priorCloseOnly", []) ==
          sorted(k[2:] for k in prior if k[2:] in pool or k[2:] in pending_listings),
          "CTA 仅前收证券明细与核验记录不一致")
    secondary, _ = current_prints(snapshot, day, late, review.get("screenReceipts"))
    history = report.get("history", {})
    if "gapVolumes" in history:
        check(history["gapVolumes"] == gap_volumes(snapshot, root, day, history["missingDaily"], secondary),
              "待补成交量明细与同日收盘凭据不一致")
    rows = {r["symbol"]: r for r in report["rows"]}
    check(len(rows) == len(pool) == len(report["rows"]) and set(rows) == set(pool), "股票池不一致")
    check(Counter(r["status"] for r in rows.values()) == report["counts"], "状态计数不一致")
    archive = read_closing_archive(root / "closing_quotes" / (day + ".json"))
    quotes = volume_review.confirmed_quotes(snapshot, day,
                                           {s: r for s, r in archive.items() if closing_reference(r, day)})
    book = Actions(root)
    x = market_rows(snapshot, pool, source)
    cuts = validate_rows(x, len(pool))
    dates, t = calendar_index(x["d"], day)
    prior_days = {}
    disputed = disputed_inputs(snapshot, root, pool, dates, x, t, cuts, prior_days=prior_days)
    check(dates[-1] == day <= book.through, "公司行动或交易日历未覆盖截点")
    returns = {n: {} for n in PERIODS.values()}
    selected = set()
    scalar_checks = 0
    other_status = {}
    ledger = []
    branches = {r.name:i for i,r in enumerate(rules) if r.name in meta["branches"]}
    symbols = tuple(pool)
    batch_size = 64
    prior_start, prior_rows = -1, {}
    for j, (sym, item) in enumerate(pool.items()):
        r = rows[sym]
        lo, hi = cuts[j:j+2]
        ts = dates[t[lo:hi]].tolist()
        prices = x["c"][lo:hi]
        volumes = x["v"][lo:hi]
        pending = disputed[lo:hi]
        held = prior_days.get(item["id"], ())
        plan = checked_plan(book, sym, ts, x["o"][lo:hi], prices, volumes, snapshot.baseline["s"],
                            issue_start=item.get("issueStart"), prior_days=held,
                            missing_days=item.get("missingTradeDays", ()))
        # Reconstruct uncertain dividend steps from the original observations,
        # independently of the batch's adjusted-price and rank masks.
        cash_steps = []
        for idx, _, _, kind, *_ in plan.events:
            if kind != "cash":
                continue
            trade = next((i for i in range(idx-1, -1, -1) if volumes[i] > 0), idx-1)
            if (pending[trade] | pending[idx-1]) & FIELDS["c"]:
                cash_steps.append(idx)
        ledger.extend((sym, d, msg) for d, msg in (*plan.warnings, *plan.issues))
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
        if ts[-1] == day:
            observed = secondary.get(item["id"]) or retained_print(
                late, item["id"], sid_of(item), prices[-1], volumes[-1])
            bad = bad or close_review.nasdaq_fields(prices[-1], volumes[-1], observed)
        eligible = (not bad and ts[-1] == day and volumes[-1] > 0 and not item.get("identityIssue")
                    and (not ref or ref.get("securityId") == sid_of(item)))
        check((r["status"] == "review") == bool(r["issues"]), f"{sym} 待核状态不一致")
        check(r["status"] in ("pass","review","fail"), f"{sym} 状态无效")
        check(r["hits"] == [name for name in meta["branches"]
                            if r["status"] == "pass" and r["values"][branches[name]] == 1],
              f"{sym} 入选路径与公式不一致")
        changed = comparison["changes"].get(sym, {}) if comparison else {}
        alt_status = changed.get("status", r["status"])
        if alternate:
            other_status[sym] = alt_status
        must_check = not r["issues"] or alt_status == "pass"
        if must_check:
            check(eligible, f"{sym} 不满足当日行情核验条件")
        floor_day = max([plan.usable_from, *(d for d, _ in plan.issues)])
        missing = [d for d in sorted(held) if (d == day or max(dates[0], floor_day) <= d < day) and d not in ts]
        held_steps = getattr(plan, "held_steps", ())
        if (missing and ts[-1] > missing[-1] and volumes[-1] == 0
                and pending[-1] & ALL_FIELDS != ALL_FIELDS):
            # A newer ordinary zero-volume tail has no formula output. The
            # scalar trade-only sequence would otherwise end on an earlier day.
            check(all(v is None for v in r["values"]) and all(v is None for _, v in changed.get("columns", ())),
                  f"{sym} 无成交尾日不能使用更早公式输出")
            missing = []
        # Check the held row even in an interim report. Reconstruct on dated
        # scalar sequences, independently of the batch's padded coordinates.
        replay_hold = missing or (held_steps and ts[-1] >= floor_day and volumes[-1] > 0)
        if must_check or replay_hold:
            start = bisect_left(ts, floor_day)
            data, valid = verify_rules.adjusted_inputs(
                {k:v[lo:hi] for k,v in x.items()}, start, len(ts), plan.events,
                pending[start:] if pending.any() else None)
            rank_flags = pending[start:][valid]
            if cash_steps:
                before = int(valid[:max(0, max(cash_steps)-start)].sum())
                for field in "OHLC":
                    data[field][:before] = [verify_rules.DISPUTED]*before
            sessions = t[lo+start:hi][valid]
            if missing:
                sessions = sessions.tolist()
                rank_flags = rank_flags.tolist()
                for when in missing:
                    index = bisect_left(dates, when)
                    check(index < len(dates) and dates[index] == when, f"{sym} 待核成交日不在交易日历内")
                    pos = bisect_left(sessions, index)
                    sessions.insert(pos, index)
                    rank_flags.insert(pos, sum(RANK_FIELDS.values()))
                    for series in data.values():
                        series.insert(pos, verify_rules.DISPUTED)
            prior = None

            def external(channel, i, *, sessions=sessions, held_steps=held_steps):
                nonlocal prior, prior_start, prior_rows
                n = PERIODS.get(channel)
                if not n:
                    return None
                if rank_flags[i] & RANK_FIELDS[n]:
                    return verify_rules.DISPUTED
                if cash_steps and any(sessions[i]-n < t[lo+step] <= sessions[i] for step in cash_steps):
                    return verify_rules.DISPUTED
                if held_steps and any((sessions[i] < n or dates[sessions[i]-n] < d)
                                      and d <= dates[sessions[i]] for d in held_steps):
                    return verify_rules.DISPUTED
                if i == len(data["C"]) - 1:
                    value = r["rps"+str(n)]
                elif report["history"].get("priorDays"):
                    if prior is None:
                        first = j // batch_size * batch_size
                        if first != prior_start:
                            prior_rows.clear()
                            prior_start = first
                            prior_rows = _prior_ranks(output/"rps.parquet", day, symbols[first:first+batch_size])
                        by_day = prior_rows.pop(sym, {})
                        prior = [by_day.get(dates[index]) for index in sessions]
                    value = prior[i][channel-1] if prior[i] is not None else None
                else:
                    return None
                return None if value is None else round(value*10)

            if not r["issues"] or replay_hold:
                scalar_checks += verify_rules.compare(rules,r["values"],data,external,sym,
                                                      strict=meta["requireAll"])
            if not r["issues"]:
                check(r["status"] == ("pass" if r["values"][-1] == 1 and cap is not None
                                       and cap >= MIN_MARKET_CAP_USD else "fail"), f"{sym} 选股状态不一致")
            if alternate and (alt_status == "pass" or r["status"] == "pass" or replay_hold):
                alt = r["values"].copy()
                for pos, value in changed.get("columns", ()):
                    alt[pos] = value
                scalar_checks += verify_rules.compare(alternate[0],alt,data,external,sym,
                                                      strict=alternate[1]["requireAll"])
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
            if (ts[k] != start or not volumes[k] or pending[k] & ENDPOINT or plan.usable_from > start or
                    any(k < step for step in cash_steps) or
                    any(start < d <= day for d, _ in plan.issues)):
                continue
            factor = 1.
            for index in sorted(multipliers, reverse=True):
                if index > k:
                    factor *= multipliers[index]
            anchor = adjusted_prices(prices[k:k+1], np.array([factor]))[0] if factor != 1 else prices[k]
            returns[n][sym] = float(prices[-1] / anchor - 1)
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
    verify_exports(output, report, ledger)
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
