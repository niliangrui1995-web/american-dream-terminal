"""Local daily stock screen. Usage: python screener.py [--refresh] [--offline]."""
import argparse
from bisect import bisect_left
from collections import Counter
import csv
import io
import logging
from math import ceil
import threading
import time

import duckdb
import numpy as np
import pandas as pd

from corporate_actions import Actions
import close_review
import market_cap
import point_in_time as history
import quote_identity
import screen_publication
import screen_review
import screen_pool
import strategy_modes
import volume_review
from price_basis import checked_plan
import daily_store as store
from daily_sources import Feeds, Paused, Unavailable
from screen_data import EVENT_FILES, HOME, atomic, read_json, stock_listings, stocks, sync_closing_quotes, sync_events
from tdx_engine import evaluate
from strategy_modes import strategies

from screen_inputs import (ALL_FIELDS, ENDPOINT, FIELDS, INPUT, PERIODS, RANK_FIELDS,
                           MIN_MARKET_CAP_USD, adjusted_prices, calendar_index, check_cutoff, disputed_inputs,
                           current_prints, fingerprint, gap_volumes, market_rows, quality, retained_print, save_late,
                           screen_identity, stock_day, validate_rows)

LOG = logging.getLogger("screener")
RECHECK_QUOTES = {"两源收盘价不符", "两源成交量不符"}


def quote_gaps(result, day):
    """Only retry contradictory closing observations of today's active issues."""
    if not result or result.get("day") != day:
        return set()
    return {r["symbol"] for r in result.get("rows", ())
            if r["last"] == day and r["volume"] > 0 and not r.get("identityIssue")
            and RECHECK_QUOTES.intersection(r["issues"])}


def percentiles(returns):
    """Midranks scaled from 0 to 1000, half-up rounding. No rank for a singleton."""
    ranks = pd.DataFrame(returns).rank(method="average", axis=1, na_option="keep").to_numpy()
    size = np.isfinite(returns).sum(axis=1, keepdims=True)
    score = (ranks - 1.) * 1000 / np.maximum(1, size - 1)
    return np.where((size > 1) & np.isfinite(score), np.floor(score + .5), -1).astype(np.int16)


def strength(matrix, breaks, period, *, latest_only=False):
    """Exactly N exchange sessions, never a stale or future close.

    A split or issuer discontinuity invalidates every comparison straddling it.
    """
    start = max(0, len(matrix) - 1) if latest_only else 0
    output = np.full(matrix[start:].shape, -1, np.int16)
    for end in range(max(start, period), len(matrix), 100):
        upto = min(len(matrix), end + 100)
        change = matrix[end:upto] / matrix[end-period:upto-period] - 1
        change[breaks[end:upto] != breaks[end-period:upto-period]] = np.nan
        # Keep economically identical returns tied despite binary division noise.
        output[end-start:upto-start] = percentiles(np.round(change, 12))
    return output


def write_rps(root, names, dates, t, x, scores):
    # One short integer per period in storage. NULL denotes insufficient coverage.
    frame = pd.DataFrame({"slot": x["slot"], "t": t, **{
        f"x{n}": scores[n][t, x["slot"]] for n in PERIODS.values()
    }}, copy=False)
    refs = pd.DataFrame({"slot": np.arange(len(names)), "symbol": pd.Series(names, dtype="string")})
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


def _action_dependencies(plan, pending, volume, days, times, dates):
    """Hold derived prices and only the returns crossing a disputed step."""
    held = getattr(plan, "held_steps", ())
    if not held and (not plan.events or not np.any(pending & FIELDS["c"])):
        return None
    blocked = []
    for i, _, _, kind, *_ in plan.events:
        if kind != "cash":
            continue
        # checked_plan can accept an unchanged zero-volume placeholder if
        # the last traded close corroborates it. Both must be undisputed.
        trade = i-1
        while trade > 0 and volume[trade] == 0:
            trade -= 1
        if (pending[i-1] | pending[trade]) & FIELDS["c"]:
            blocked.append(i)
    if not blocked and not held:
        return None
    sources = sorted(set(held) | {days[i] for i in np.flatnonzero(pending & ALL_FIELDS)})
    if blocked:
        cutoff = max(blocked)
        prior = pending[:cutoff]
        prior[volume[:cutoff] > 0] |= ALL_FIELDS ^ FIELDS["v"]
    # checked_plan removed the held events and cut off earlier prices. Ranks
    # archived before the evidence arrived can still span those same steps.
    steps = [times[i] for i in blocked] + [bisect_left(dates, day) for day in held]
    for step in steps:
        start = np.searchsorted(times, step)
        for n, bit in RANK_FIELDS.items():
            end = np.searchsorted(times, step+n)
            pending[start:end] |= bit
    return sources


def _late_fields(item, price, volume, observations, late):
    secondary, captured = observations
    key, sid = item["id"], history.sid_of(item)
    observation = secondary.get(key) or retained_print(late or {}, key, sid, price, volume)
    fields = close_review.nasdaq_fields(price, volume, observation)
    if late is not None and observation:
        if fields:
            record = dict(securityId=sid, captured=captured if key in secondary else late[key]["captured"])
            if "c" in fields:
                record["c"] = [float(price), float(observation[0])]
            if "v" in fields:
                record["v"] = [float(volume), int(observation[1])]
            late[key] = record
        else:
            late.pop(key, None)
    return fields


def prepare(snapshot, pool, quotes, actions, meta, source, conflicts=None, *, root=HOME,
            late_prints=None, receipts=None, observations=None):
    x = market_rows(snapshot, pool, source)
    syms = list(pool)
    cuts = validate_rows(x, len(syms))
    day = stock_day(snapshot)
    if observations is None:
        observations = current_prints(snapshot, day, late_prints, receipts)
    dates, t = calendar_index(x["d"], day)
    prior_days = {}
    x["pending"] = disputed_inputs(snapshot, root, pool, dates, x, t, cuts, prior_days=prior_days)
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
        prior = prior_days.get(item["id"], ())
        plan = checked_plan(actions, sym, days, x["o"][lo:hi], c, v, snapshot.baseline["s"],
                            issue_start=item.get("issueStart"), prior_days=prior,
                            missing_days=item.get("missingTradeDays", ()))
        pending = x["pending"][lo:hi]
        action_sources = _action_dependencies(plan, pending, v, days, times, dates)
        if plan.events:
            pf, vf = plan.arrays(len(days))
            if not (np.isfinite(pf).all() and np.isfinite(vf).all() and pf.min() > 0
                    and vf.min() > 0 and pf[-1] == 1 and vf[-1] == 1):
                raise ValueError(f"{sym} 复权因子错误")
            for field in ("o", "h", "l", "c"):
                x[field][lo:hi] = adjusted_prices(x[field][lo:hi], pf)
            v *= vf
        reasons, notes = [], []
        floor = max([plan.usable_from, *(d for d, _ in plan.issues)])
        usable = int(np.searchsorted(days, floor)) if floor else 0
        # Only the formula calendar has these positions. Factor indices, row
        # counts, quote checks and the publication gate all use source bars.
        for when in sorted(prior):
            if when == day or max(dates[0], floor) <= when < day:
                pos = bisect_left(days, when)
                if pos == len(days) or days[pos] != when:
                    x.setdefault("held_slots", {}).setdefault(j, []).append((lo + pos, when))
        if usable:
            if len(days) - usable < meta["history"]:
                reasons.append("经核实的连续历史不足" if usable < len(days) else "证券或公司行动待核实")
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
            if pos >= len(dates) - meta["history"]:
                reasons.append(d + " " + msg)
            else:
                notes.append(d + " " + msg)
        if days[-1] != day:
            reasons.append("缺当日日线")
        if v[-1] <= 0:
            reasons.append("无有效成交量")
        ref = quotes.get(sym) if days[-1] == day else None
        bad = quality(ref, c[-1], v[-1], day)
        discrepancy = (conflicts or {}).get(item["id"]) if days[-1] == day or day in prior else None
        if days[-1] == day:
            fields = _late_fields(item, c[-1], v[-1], observations, late_prints)
            late = close_review.reason("Nasdaq ", fields)
            if late and late not in (discrepancy or ""):
                discrepancy = " / ".join(filter(None, (discrepancy, late)))
        identity_issue = item.get("identityIssue")
        if ref and ref.get("securityId") != history.sid_of(item):
            identity_issue = "收盘记录与当前证券身份不一致"
        if identity_issue:
            reasons.append(identity_issue)
        if bad:
            reasons.append(bad)
        if discrepancy:
            reasons.append(discrepancy)
        traded = int(np.count_nonzero(v[usable:] > 0))
        if traded < meta["history"]:
            reasons.append(f"有效成交历史不足 {meta['history']} 根")
        recent = min(hi - lo, meta["history"])
        missing = int(times[-1] - times[-recent] + 1 - recent)
        if missing:
            reasons.append(f"近 {recent} 根缺 {missing} 个交易日")
        if meta.get("requireAll") and np.any(v[-recent:-1] == 0):
            reasons.append(f"近 {recent} 根含零成交记录")
        prices[times, j] = np.where((v > 0) & ((pending & ENDPOINT) == 0), c, np.nan)
        if identity_issue:
            prices[times, j] = np.nan
        if usable:
            prices[times[:usable], j] = np.nan
        if bad or discrepancy:
            prices[times[-1], j] = np.nan
        if item.get("repairedZeroDay") == day:
            notes.append(day + " 零成交记录已由完整日线订正，Nasdaq 已核对收盘价和成交量")
        row = dict(symbol=sym, first=days[0], last=days[-1], bars=int(hi-lo),
                   securityId=history.sid_of(item), identityIssue=identity_issue or "",
                   continuityFrom=floor,
                   shareSteps=[[e[4], e[5]] for e in plan.events if e[3] == "split"],
                   historyRisk=bool(usable or plan.issues or j in x.get("held_slots", {}) or
                                    times[-1] - times[0] + 1 != len(days) or np.any(v <= 0)),
                   tradedBars=traded,
                   close=float(c[-1]), volume=float(v[-1]),
                   issues=list(dict.fromkeys(reasons)), notes=notes[-3:])
        if action_sources:
            row["_actionSources"] = action_sources
        rows.append(row)
    np.cumsum(gaps, axis=0, dtype=np.uint16, out=gaps)
    return x, t, cuts, dates, prices, gaps, rows, ledger


def run_rules(rules, rows, x, t, cuts, ranks, progress, stop, *, strict=False):
    size = len(rows)
    virtual = x.get("held_slots", {})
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
        if "pending" in x:
            present |= (x["v"][part] == 0) & ((x["pending"][part] & ALL_FIELDS) == ALL_FIELDS)
        tails = cuts[lo+1:hi+1]
        extras = [(j, i) for j in range(lo, hi) for i, _ in virtual.get(j, ())]
        if extras:
            # A held date after the final bar is itself the empty tail. A
            # preceding zero-volume placeholder must not become a trading day.
            keep = np.ones(hi-lo, dtype=bool)
            for j, i in extras:
                if i == cuts[j+1]:
                    keep[j-lo] = False
                    if rows[j].get("continuityFrom", "") > rows[j]["last"]:
                        present[i-1-cuts[lo]] = False
            tails = tails[keep]
        present[tails - 1 - cuts[lo]] = True
        part = part[present]
        slots = x["slot"][part]
        packed = slots
        holes = None
        if extras:
            # Expand only the index vector for this batch. Adjacent omitted
            # sessions can share an insertion point, even at a symbol boundary.
            added, offsets = zip(*extras)
            before = np.searchsorted(part, offsets)
            packed = np.insert(slots, before, added)
            inserted = before + np.arange(len(extras))
        lengths = np.bincount(packed-lo, minlength=hi-lo)
        width = int(max(lengths))
        shape = (hi-lo, width)
        target = packed - lo, width + np.arange(len(packed)) - np.cumsum(lengths)[packed-lo]
        if extras:
            holes = tuple(axis[inserted] for axis in target)
            target = tuple(np.delete(axis, inserted) for axis in target)
        available = x["v"][part] > 0
        if "pending" in x:
            available |= (x["pending"][part] & ALL_FIELDS) == ALL_FIELDS

        def pack(arr, *, shape=shape, target=target, available=available):
            a = np.full(shape, np.nan)
            a[target] = np.where(available, arr, np.nan)
            return a

        inputs = {k: pack(x[k.lower()][part]) for k in "OHLC"}
        inputs["VOL"] = pack(x["v"][part])
        pending = {}
        if "pending" in x and (np.any(flags := x["pending"][part]) or extras):
            fields = {k.upper() if k != "v" else "VOL": bit for k, bit in FIELDS.items()}
            fields.update({("EXTDATA_USER", ch, 0): RANK_FIELDS[n] for ch, n in PERIODS.items()})
            for key, bit in fields.items():
                if extras or np.any(flags & bit):
                    mask = np.zeros(shape, dtype=bool)
                    mask[target] = (flags & bit) != 0
                    if extras:
                        mask[holes] = True
                    pending[key] = mask
        ext = {}
        for channel, period in PERIODS.items():
            vals = ranks[period][t[part], slots]
            ext[channel] = pack(np.where(vals < 0, np.nan, vals))
        cumulative = np.zeros(hi-lo, dtype=bool)
        affected = np.zeros(hi-lo, dtype=bool)
        coverage = {}
        result = evaluate(rules, inputs, ext, cumulative=cumulative, pending=pending,
                          affected=affected, strict=strict, coverage=coverage, held=holes)
        numbers = np.array(list(result.values())).T
        for pos, row in enumerate(rows[lo:hi]):
            row["cumulativeCount"] = bool(cumulative[pos])
            row["values"] = [None if not np.isfinite(v) else float(v) for v in numbers[pos]]
            for k, n in PERIODS.items():
                v = ext[k][pos, -1]
                row["rps" + str(n)] = float(v / 10.) if np.isfinite(v) and not (
                    "缺当日日线" in row["issues"]) else None
            signal = row["values"][-1]
            sources = row.pop("_actionSources", None)
            if affected[pos]:
                if not sources:
                    first, last = cuts[lo+pos:lo+pos+2]
                    days = x["d"][first:last][(x["pending"][first:last] & ALL_FIELDS) != 0]
                    sources = days.astype("datetime64[D]").astype(str)
                if lo+pos in virtual:
                    sources = sorted(set(sources) | {d for _, d in virtual[lo+pos]})
                row["historyRisk"] = True
                row["issues"].append("规则依赖待核的历史价量，未结日期：" + "、".join(sources))
            if strict and pos in coverage and None in row["values"]:
                row["issues"].append(coverage[pos])
            if signal is None and not row["issues"]:
                row["issues"].append("规则所需数据不足")
            row["status"] = "review" if row["issues"] else "pass" if signal == 1 else "fail"


def decide(rules, meta, rows, x, t, cuts, ranks, progress, stop):
    run_rules(rules, rows, x, t, cuts, ranks, progress, stop, strict=meta["requireAll"])
    if meta["requireAll"]:
        for row in rows:
            if row["cumulativeCount"] and row["historyRisk"] and not row["issues"]:
                row["issues"].append("累计 COUNT 涉及更早的缺口或待核行情")
                row["status"] = "review"
            if None in row["values"] and not row["issues"]:
                row["issues"].append("规则中存在缺失指标")
                row["status"] = "review"
    branch_indices = {key: next(i for i, rule in enumerate(rules) if rule.name == key)
                      for key in meta["branches"]}
    for row in rows:
        row["hits"] = [key for key, i in branch_indices.items()
                       if row["values"][i] == 1 and row["status"] == "pass"]


def screening(snapshot, candidates, quotes, actions, root, source, progress, stop):
    check_cutoff(snapshot)
    base, saved = screen_identity(snapshot, root, source)
    signature = close_review.evidence_digest((base, saved))
    day = stock_day(snapshot)
    # Membership precedes all return matrices and both rule programs. The
    # broader directory remains available for quote matching and discovery.
    caps, cap_asof, cap_source = market_cap.screen_data_source(snapshot, day)
    pool = {sym: item for sym, item in candidates.items()
            if screen_pool.eligible(item, caps.get(item["id"]), day)}
    progress(f"{day} · 核对市值与上市年限达标的 {len(pool):,} 只股票的日线和复权")
    review = close_review.current(snapshot, day)
    late = close_review.late_entries(saved, day, review.get("screenReceipts", {}))
    missing = history.membership_gaps(snapshot, day, pool, root=root)
    observations = current_prints(snapshot, day, late, review.get("screenReceipts"))
    # A conflicting print can itself suppress the cap. Retain that day's
    # evidence for a later re-entry without computing any out-of-pool signal.
    excluded = [item for item in candidates.values() if item["last"] == day and item["id"] not in caps
                and (item["id"] in observations[0] or item["id"] in late)]
    if excluded:
        bars = market_cap.daily_observations(snapshot, day)
        for item in excluded:
            bar = bars.get(item["id"])
            if bar and bar[0] == item["close"] and store.bar_number(bar[1]):
                _late_fields(item, bar[0], bar[1], observations, late)
        del bars
    differences = gap_volumes(snapshot, root, day, missing, observations[0])
    prior = close_review.prior_only(review, book=getattr(snapshot, "issues", {}))
    # Pending name checks keep the same SID. Its prices are still held.
    prior.update(close_review.prior_only(review, items=snapshot.items))
    prior_symbols = sorted({k[2:] for k in prior} & pool.keys())
    pending_actions = review.get("step") == 4 and actions.info.get("finalCheck") != day
    waiting = []
    if getattr(snapshot, "directory_day", "") != day:
        waiting.append("等待当日证券目录")
    if missing:
        waiting.append(f"{len(missing)} 只股票待补日线")
    if review.get("step", 0) >= 3 and review.get("market") not in ("ready", "installed"):
        waiting.append("等待全市场日文件")
    if review.get("step") != 4:
        waiting.append("等待开盘前终核")
    elif pending_actions:
        waiting.append("公司行动清单终核中")
    (rules, meta), other = strategies(root)
    x, t, cuts, dates, prices, gaps, rows, ledger = prepare(
        snapshot, pool, quotes, actions, meta, source, close_review.conflicts(review, items=snapshot.items),
        root=root, late_prints=late, observations=observations)
    del observations
    if late != saved.get("entries", {}):
        check_cutoff(snapshot)
        if signature != fingerprint(snapshot, root, source):
            raise ValueError("补充收盘证据期间行情发生变化，请重新选股")
        signature = close_review.evidence_digest((base, save_late(root, day, review, late, saved)))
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
        progress(f"计算 {n} 日股票池 RPS")
        # Only the final cross-section belongs to today's universe. Prior
        # cross-sections must come from the security pool known on each date.
        ranks[n] = np.full(prices.shape, -1, dtype=np.int16)
        if count:
            ranks[n][-1] = strength(prices, gaps, n, latest_only=True)[0]
        samples[str(n)] = int((ranks[n][-1] >= 0).sum())
    del prices, gaps
    previous = history.load_inputs(root, pool, rows, dates, t, cuts, x, ranks,
                                   minimum=MIN_MARKET_CAP_USD)
    # A dated correction can invalidate a previously archived endpoint. Keep
    # the immutable archive intact and quarantine only dependent inputs here.
    for n, bit in RANK_FIELDS.items():
        indices = np.flatnonzero(x["pending"] & bit)
        ranks[n][t[indices], x["slot"][indices]] = -1
    for row in rows:
        row.pop("shareSteps")
        row["marketCap"] = caps[pool[row["symbol"]]["id"]]
    meta["capAsOf"] = cap_asof
    if cap_source == "Tencent":
        meta["capSource"] = cap_source
    if not caps:
        waiting.append("等待当日市值核验")
    preview = bool(waiting)
    inputs = x, t, cuts, ranks, progress, stop
    alternate = [dict(r, issues=r["issues"].copy()) for r in rows] if other else None
    decide(rules, meta, rows, *inputs)
    comparison = None
    if other:
        progress("同一批行情 · 对照回撤模式")
        alt_rules, alt_meta = other
        alt_meta["capAsOf"] = meta["capAsOf"]
        if cap_source == "Tencent":
            alt_meta["capSource"] = cap_source
        decide(alt_rules, alt_meta, alternate, *inputs)
        comparison = strategy_modes.differences(rows, alternate, alt_meta)
        del alternate
    del inputs
    progress("核对结果并写入本地")
    check_cutoff(snapshot)
    if signature != fingerprint(snapshot, root, source):
        raise ValueError("计算期间输入文件发生变化，请重新选股")
    # Never let an interim cross-section overwrite confirmed historical inputs or exports.
    output = root / ("preview" if preview else "pending_final")
    output.mkdir(parents=True, exist_ok=True)
    write_rps(output, list(pool), dates, t, x, ranks)
    counts = Counter(r["status"] for r in rows)
    if any(not screen_pool.eligible(pool[r["symbol"]], r["marketCap"], day) or
           r["status"] == "pass" and (r["last"] != day or r["volume"] <= 0
                                       or r["issues"] or r["values"][-1] != 1) for r in rows):
        raise ValueError("选股结果未通过完整性校验")
    payload = dict(day=day, version=snapshot.version, generated=int(time.time()), meta=meta,
                   counts=dict(counts), samples=samples, covered=covered, total=count,
                   eventsThrough=actions.through,
                   preliminary=preview, step=review.get("step"), waitingFor=waiting,
                   pendingActions=pending_actions,
                   signature=signature, rows=rows)
    check_cutoff(snapshot)
    history.check_membership(snapshot, day, pool, preview=preview, root=root, expected=missing)
    if signature != fingerprint(snapshot, root, source):
        raise ValueError("发布前输入文件发生变化，请重新选股")
    if comparison:
        payload["comparison"] = comparison
    payload["history"] = {**previous, "membershipVerified": False,
                          "pendingListings": [], "missingDaily": missing,
                          "priorCloseOnly": prior_symbols, "gapVolumes": differences}
    for field in ("h", "l", "v"):
        x[field][(x["pending"] & FIELDS[field]) != 0] = np.nan
    payload["review"] = screen_review.build(root, payload, dates, x, cuts)
    for previous_pick in payload["review"]["departed"]:
        item = candidates.get(previous_pick["symbol"])
        if item and item.get("securityId") == previous_pick["securityId"]:
            amount = caps.get(item["id"])
            previous_pick["leftFor"] = ("noCap" if amount is None else
                                        "belowMinimum" if not screen_pool.meets_cap(amount) else "history")
    exports(output, payload, ledger)
    if preview:
        screen_publication.save_report(root, payload)
    else:
        # Verify by independently sorting the adjusted returns before publishing.
        from verify_screen import verify
        progress("开盘前终核 · 复查股票池 RPS、复权及入选名单")
        del x, t, cuts, ranks
        payload["audit"] = verify(snapshot, root=root, source=source, report=payload, output=output)
        check_cutoff(snapshot)
        history.check_membership(snapshot, day, pool, root=root)
        if stop.is_set():
            raise Paused()
        if signature != fingerprint(snapshot, root, source):
            raise ValueError("终核期间输入发生变化，保留上一版")
        payload["verifiedAt"] = ceil(time.time())
        screen_publication.install(root, snapshot, pool, quotes, payload, clock=time.time)
    market_cap.remember_recovery(snapshot, day, caps)
    return payload


def exports(root, payload, ledger):
    def csvfile(name, headings, records):
        buf = io.StringIO(newline="")
        w = csv.writer(buf)
        w.writerow(headings)
        w.writerows(records)
        atomic(root / name, buf.getvalue().encode("utf-8-sig"))

    rows = payload["rows"]
    prior = set(payload.get("history", {}).get("priorCloseOnly", ()))
    gaps = set(payload.get("history", {}).get("missingDaily", ()))
    header = screen_publication.csv_header(payload["meta"])
    run = [payload["meta"]["strategyId"], payload["meta"]["drawdownMode"],
           "初选" if payload["preliminary"] else "终核",
           time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(payload["generated"])), payload["signature"]]

    def fields(r):
        # Keep the raw observation in the audit record. A carried price is
        # not today's close, even when the volume for today is available.
        price, volume = r["close"], r["volume"]
        if r["last"] != payload["day"] and (r["symbol"] in gaps or r["symbol"] in prior):
            price = volume = None
        elif r["symbol"] in prior:
            price = None
        return [payload["day"], r["symbol"],
                {"pass": "入选", "fail": "未入选", "review": "待核查"}[r["status"]],
                " + ".join(r["hits"]), price, volume,
                r["rps50"], r["rps120"], r["rps250"], r["first"], r["last"], r["bars"],
                r["tradedBars"], " / ".join(r["issues"]), " / ".join(r["notes"]), r["securityId"],
                r["marketCap"], payload["meta"]["minMarketCap"], *r["values"],
                market_cap.cap_basis(payload["meta"]) if r["marketCap"] else "", *run]

    csvfile("screen.csv", header, map(fields, rows))
    csvfile("selected.csv", header, (fields(r) for r in rows if r["status"] == "pass"))
    csvfile("review.csv", header, (fields(r) for r in rows if r["status"] == "review"))
    csvfile("price_review.csv", ["代码", "日期", "提示", *screen_publication.CSV_RUN], (r + run for r in ledger))


class ActionsPending(ValueError):
    """A verified, complete vendor pair whose two dates still lag the close."""

    def __init__(self, day, through, quotes):
        super().__init__("公司行动清单尚未覆盖 " + day + "，等待数据源发布")
        self.day, self.through, self.quotes = day, through, quotes


def has_rejected_events(root):
    """A successful screen can still have individually disputed source rows."""
    info = read_json(root / "sources" / "events.json", {})
    return isinstance(info, dict) and bool(info.get("rejectedEvents"))


def _event_update(root, day, feeds, review):
    try:
        return sync_events(root, day, feeds, final=review.get("step") == 4)
    except (Unavailable, KeyError, ValueError, TypeError):
        LOG.warning("未取得完整的公司行动文件")
        return None


def execute(snapshot, *, root=HOME, source=INPUT, online=True, retry=False, batches=(),
            progress=print, stop=None, unchanged=None, retry_state=None):
    root.mkdir(parents=True, exist_ok=True)
    history.ensure_current(root)
    screen_publication.recover(root)
    stop = stop or threading.Event()
    day = stock_day(snapshot)
    manifest = None
    if unchanged is not None and online and unchanged["signature"] == fingerprint(snapshot, root, source):
        # Called only on an existing post-close run. Recheck the supplier's
        # small manifest, without reopening normal quote or screening work.
        previous = read_json(root / "sources" / "events.json", {})
        if not previous.get("rejectedEvents"):
            return unchanged
        progress(f"{day} · 复查公司行动清单")
        feeds = Feeds(stop, root)
        try:
            manifest = _event_update(root, day, feeds, close_review.current(snapshot, day))
        finally:
            feeds.close()
        if not manifest or manifest == previous:
            return unchanged
    pool = dict(sorted(stocks(snapshot, root).items()))
    # A validated fallback still allows an eligible primary retry. refresh()
    # owns the session window, backoff and final-attempt budget.
    if online and market_cap.screen_data_source(snapshot, day)[2] != "Nasdaq":
        market_cap.refresh(snapshot, progress=progress)
        market_cap.ensure_backup(snapshot, batches, stop=stop)
    progress(f"{day} · 核对拆合股和现金分红")
    feeds = Feeds(stop, root) if online else None
    review = close_review.current(snapshot, day)
    try:
        if manifest is None:
            manifest = _event_update(root, day, feeds, review)
        # Closing prints are optional corroboration. A delayed manifest must
        # never cause a second download of the whole market.
        recheck = quote_gaps(read_json(root / "latest.json"), day) if retry else set()
        if recheck:
            caps = market_cap.screen_data_source(snapshot, day)[0]
            recheck = {s for s in recheck if s in pool and screen_pool.eligible(pool[s], caps.get("s:" + s), day)}
        quote_identity.migrate(snapshot, root, day, feeds)
        # Reuse the existing batch even for ADS and issues without a first
        # candle. They still need dated trade evidence for daily recovery.
        listings = stock_listings(snapshot, root, include_pending=True) if batches else pool
        withheld = {}
        quotes = sync_closing_quotes(root, day, listings, feeds, progress, batches,
                                     recheck=recheck & pool.keys(), snapshot=snapshot, retry_state=retry_state,
                                     withheld=withheld)
        quotes = volume_review.confirmed_quotes(snapshot, day, quotes)
        actions = Actions(root)
        if actions.through < day:
            # A failed network refresh can leave a complete previous pair.
            # Actions has checked BOTH file digests and parsed their contents.
            # Only use this to display unadjusted bars on the frozen base.
            cached = (manifest is None and set(actions.info.get("files", ())) == set(EVENT_FILES)
                      and set(actions.info.get("hashes", ())) == set(EVENT_FILES))
            if online and actions.through and (cached or manifest and manifest == actions.info):
                # A damaged print may still veto its own preview. Preserve
                # the same view that an offline replay sees in the archive.
                raise ActionsPending(day, actions.through, withheld | quotes if withheld else quotes)
            raise ValueError("公司行动清单尚未覆盖 " + day + "，等待数据源发布")
    finally:
        if feeds:
            feeds.close()
    return screening(snapshot, pool, quotes, actions, root, source, progress, stop)


def main():
    from market_snapshot import Snapshot
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="只使用本地数据")
    parser.add_argument("--refresh", action="store_true", help="重试收盘价或成交量有分歧的记录")
    args = parser.parse_args()
    with store.writer_lock(HOME / "screen.sqlite3") as acquired:
        if not acquired:
            raise SystemExit("选股任务已在运行")
        payload = execute(Snapshot(), online=not args.offline, retry=args.refresh,
                          progress=lambda s: print(s, flush=True))
        output = HOME / "preview" if payload["preliminary"] else HOME
        print(payload["day"], payload["counts"], payload["samples"], output / "selected.csv")


if __name__ == "__main__":
    main()
