"""Review a screen using only the decisions actually archived at each close.

The old members table contains observations and some legacy verdicts, but no
verified branch labels. Never infer them by applying today's formula to them.
"""
from collections import Counter, defaultdict
from contextlib import closing
import json

import numpy as np

import point_in_time as history


def path_code(row):
    if row["status"] != "pass":
        return 0
    names = row["hits"]
    return (int("MRGC" in names) + 2 * int("SXHCG" in names)) or 4


def strategy_key(meta):
    # A layout can change branch membership without changing the expression.
    return history.checksum([meta["strategyId"], sorted(meta["branches"])])


def record(db, report):
    """Called in the verified publication transaction, never for imports or previews."""
    edition = report["history"]
    if (report.get("preliminary") is not False or report.get("step") != 4
            or not edition.get("membershipVerified") or not report.get("meta", {}).get("strategyId")):
        return
    picks = [[row["securityId"], row["symbol"], path_code(row), *history.pack_ranks(row)]
             for row in report["rows"] if row["status"] == "pass"]
    picks.sort()
    key = strategy_key(report["meta"])
    available = db.execute("SELECT available FROM editions WHERE id=?", (edition["edition"],)).fetchone()[0]
    proof = history.checksum([edition["edition"], report["day"], available,
                              edition["digest"], key, picks])
    db.execute("""CREATE TABLE IF NOT EXISTS review_editions(
        edition INTEGER PRIMARY KEY REFERENCES editions(id),
        strategy TEXT NOT NULL, picks TEXT NOT NULL, proof TEXT NOT NULL)""")
    # An identical rerun reuses the edition, including its original availability.
    db.execute("INSERT OR IGNORE INTO review_editions VALUES (?,?,?,?)",
               (edition["edition"], key, json.dumps(picks, separators=(",", ":")), proof))
    saved = db.execute("SELECT strategy,picks,proof FROM review_editions WHERE edition=?",
                       (edition["edition"],)).fetchone()
    if saved[0] != key or json.loads(saved[1]) != picks or saved[2] != proof:
        raise ValueError("同一批次的历史入选信号不一致")
    return key, picks, proof


def bind_availability(db, report, signal, available):
    """Bind the verified picks to the final timestamp within the same transaction."""
    if signal is None:
        return
    key, picks, provisional = signal
    edition = report["history"]
    number = edition["edition"]
    proof = history.checksum([number, report["day"], available, edition["digest"], key, picks])
    result = db.execute("UPDATE review_editions SET proof=? WHERE edition=? AND proof=?",
                        (proof, number, provisional))
    if result.rowcount != 1:
        raise ValueError("选股发布时间与入选信号无法绑定")


def _positions(values):
    """Competition ranks of the published one-decimal scores, preserving ties."""
    counts = Counter(v for v in values if v is not None)
    positions = {}
    rank = 1
    for value in sorted(counts, reverse=True):
        positions[value] = rank
        rank += counts[value]
    return positions


def _risks(x, start, stop):
    # Use the same already adjusted continuous data as the primary screen.
    # A daily low cannot reliably be ordered after the high of that same day.
    high, low, vol = (x[k][max(start, stop - 250):stop] for k in ("h", "l", "v"))
    result = {}
    if len(high) == 250 and np.all(vol > 0) and np.all(high > 0):
        result["highGap"] = float(x["c"][stop - 1] / high.max() - 1)
    if (len(high) >= 120 and np.all(vol[-120:] > 0) and np.all(low[-120:] > 0)
            and np.all(high[-120:] >= low[-120:])):
        peaks = np.maximum.accumulate(high[-120:-1])
        result["drawdown"] = max(0., float(np.max(1 - low[-119:] / peaks)))
    return result


def _read(db, report, dates, series):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_editions'").fetchone():
        return None, "missing"
    key = strategy_key(report["meta"])
    allowed = set(dates[:-1])
    prior, reason = None, "missing"
    seen = set()
    sql = """SELECT e.day,e.id,e.available,e.size,e.digest,r.strategy,r.picks,r.proof
        FROM editions e JOIN review_editions r ON e.id=r.edition
        WHERE e.day>=? AND e.day<? AND e.available<=? AND e.directory_day=e.day AND e.action_day>=e.day
        ORDER BY e.day DESC,e.available DESC,e.id DESC"""
    for day, number, available, size, digest, strategy, raw, proof in db.execute(
            sql, (str(dates[0]), report["day"], report["generated"])):
        if day not in allowed or day in seen:
            continue
        seen.add(day)
        picks = json.loads(raw)
        if history.checksum([number, day, available, digest, strategy, picks]) != proof:
            raise ValueError("历史入选信号校验失败")
        if strategy != key:
            if day == dates[-2]:
                reason = "strategy"
            continue
        for sid, symbol, path, *scores in picks:
            series[sid].append([day, path, *scores, available])
        if day == dates[-2]:
            members = history.verified_members(db, number, size, digest)
            old = {m[1]: m for m in members}
            paths = {p[0]: p[2] for p in picks}
            if (len(paths) != len(picks) or paths.keys() != {m[1] for m in members if m[4] == "pass"}
                    or any(old[p[0]][2] != p[1] or list(old[p[0]][7:10]) != p[3:] for p in picks)):
                raise ValueError("上次入选信号与已核验的股票池不一致")
            prior = old, paths
            reason = ""
    return prior, reason


def build(root, report, dates, x, cuts):
    """One comparison per adjacent exchange session, never across an archive gap."""
    series = defaultdict(list)
    prior, reason = None, "missing"
    if len(dates) >= 2 and history.path(root).is_file():
        with closing(history.read(root)) as db:
            db.execute("BEGIN")
            prior, reason = _read(db, report, dates, series)
    previous, paths = prior or ({}, {})
    rows = report["rows"]
    ranks = [_positions(r["rps" + str(n)] for r in rows) for n in history.PERIODS]
    old_ranks = [_positions(m[i] for m in previous.values()) for i in (7, 8, 9)]
    items, signals = {}, {}
    current = set()
    for j, row in enumerate(rows):
        sid = row["securityId"]
        current.add(sid)
        first = max(row["first"], row.get("continuityFrom") or "")
        usable = [point for point in series.get(sid, ()) if point[0] >= first]
        if usable and not row.get("identityIssue"):
            signals[sid] = usable
        if row["status"] != "pass" and sid not in paths:
            continue
        old = previous.get(sid)
        details = dict(previousPath=paths.get(sid, 0), previousStatus=old[4] if old else None,
                       ranks=[rank.get(row["rps" + str(n)]) for n, rank in zip(history.PERIODS, ranks)])
        if old:
            details["previousRps"] = list(old[7:10])
            details["previousRanks"] = [rank.get(value) for rank, value in zip(old_ranks, old[7:10])]
        if row["status"] == "pass":
            streak = 1
            # Count consecutive verified decisions for this identity even if
            # a break in the price series limits what the chart may display.
            for point, expected in zip(series.get(sid, ()), reversed(dates[:-1])):
                if point[0] != expected:
                    break
                streak += 1
            details["streak"] = streak
            missing = x.get("held_slots", {}).get(j)
            start = missing[-1][0] if missing else cuts[j]
            details.update(_risks(x, start, cuts[j+1]))
        items[sid] = details
    departed = [dict(securityId=sid, symbol=previous[sid][2], previousPath=kind)
                for sid, kind in paths.items() if sid not in current]
    return dict(priorDay=str(dates[-2]) if len(dates) >= 2 else None,
                comparable=bool(prior), reason=reason, departed=departed, items=items,
                series=signals, seriesDigest=history.checksum(signals) if signals else "")
