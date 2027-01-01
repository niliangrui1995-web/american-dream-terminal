"""One checked action plan for charts, daily returns and ranking.

Prices in the immutable store are never rewritten. Public quote values refer
to the last two *traded* dates. Stock splits and dividends apply strictly
before the effective date. Never reconstruct a split from a price gap alone.
"""
import hashlib
import json
import math
from pathlib import Path
import threading
from collections import defaultdict

import duckdb
import numpy as np

from universe import source_symbol
import daily_store as store
from listing_history import first_trade


def held_days(item):
    """Both kinds of evidence break a price reference, even without a stored bar."""
    prior, missing = item.get("priorCloseDays", ()), item.get("missingTradeDays", ())
    return tuple(sorted(set(prior).union(missing))) if prior or missing else ()


def _held_reason(start, end, prior_days, missing_days, *, include_end=False):
    # prior_days may already include missing_days. Prefer the more specific
    # reason and also honour callers supplying only missing_days.
    for dates, reason in ((missing_days, "缺失日线"), (prior_days, " CTA 仅有前收的交易日")):
        if dates and any(start <= d < end or (include_end and d == end) for d in dates):
            return reason
    return ""


def checked_plan(actions, symbol, days, opens, closes, volumes, baseline, *, issue_start="", prior_days=(),
                 missing_days=()):
    if not days or len({len(days), len(opens), len(closes), len(volumes)}) != 1:
        raise ValueError("日线与复权日历长度不符")
    plan = actions.factors(symbol, days, opens, closes, baseline)
    # A dividend without an ex-date row produces an issue but no factor.
    # A confirmed trade on that missing date still breaks archived returns.
    held_steps = set(getattr(plan, "held_steps", ()))
    if plan.issues and (prior_days or missing_days):
        cash = getattr(actions, "cash", {}).get(source_symbol(symbol), ())
        held_steps.update(d for d, _ in plan.issues if d in cash and days[0] < d < days[-1]
                          and (d in prior_days or d in missing_days) and d not in days)
    # Truncating a chart or exporting a short base cannot release an active
    # hold. Earlier issuers and holds that already ended are independent.
    for flag in getattr(actions, "flags", {}).get(symbol, ()):
        if (flag.get("severity") == "hold" and
                max(issue_start or "", first_trade(symbol)) <= flag["day"] < days[0]):
            bound = flag.get("first_safe_date") or "9999-12-31"
            if bound > days[0]:
                plan.usable_from = max(plan.usable_from, bound)
                plan.issues.append([flag["day"], flag["reason"]])
    failures = []
    uncertain_split = 0
    seen = set()
    valid = []
    for event in plan.events:
        i, p, v, kind, day, amount = event
        if (kind not in {"split", "cash", "segment"} or not isinstance(i, (int, np.integer))
                or not 0 < i < len(days)
                or not all(math.isfinite(x) and x > 0 for x in (p, v, amount))
                or (kind == "cash" and (p >= 1 or v != 1))
                or (kind == "split" and not math.isclose(p*v, 1., rel_tol=1e-9))):
            raise ValueError(symbol + " 公司行动不合法")
        if kind != "segment" and (kind, day) in seen:
            raise ValueError(symbol + " 同一公司行动重复")
        seen.add((kind, day))
        # A cash factor consumes the preceding close. A split also compares the
        # ex-date open. Check the interval, including missing and zero-volume rows.
        if kind == "cash" or (kind == "split" and (prior_days or missing_days)):
            previous = i - 1
            while previous >= 0 and volumes[previous] <= 0:
                previous -= 1
            reason = _held_reason(days[max(0, previous)], days[i] if kind == "split" else day,
                                  prior_days, missing_days, include_end=kind == "split")
            if reason:
                held_steps.add(day)
                if kind == "split":
                    uncertain_split = max(uncertain_split, i)
                failures.append([day, f"复权依赖{reason}，价格待核"])
                continue
        if kind != "segment" and days[i] != day:
            # A missing row alone does not contradict a prior observation.
            # Dated evidence of an actual trade was handled above.
            failures.append([day, "除权日与日线不匹配，禁止跨日套用"])
            continue
        if kind == "cash" and volumes[i-1] <= 0:
            # An unchanged placeholder is redundant if the last actual print
            # independently gives the very same reference and units.
            if (previous < 0 or not math.isclose(closes[previous], closes[i-1], rel_tol=1e-10)
                    or any(previous < step[0] < i for step in plan.events)):
                held_steps.add(day)
                failures.append([day, "除息日前收缺少真实成交"])
                continue
        if kind == "split" and day > baseline and p != 1.:
            # Delayed data may arrive pre-adjusted. A gap alone cannot prove
            # pre-adjustment, so quarantine contradictory observations.
            key = (source_symbol(symbol), day)
            if key not in getattr(actions, "manual", ()):
                gap = float(opens[i] / closes[i-1])
                if abs(math.log(p)) > .18 and abs(math.log(gap)) + .06 < abs(math.log(gap/p)):
                    held_steps.add(day)
                    uncertain_split = max(uncertain_split, i)
                    failures.append([day, "增量拆股疑似已调整，暂停重复复权"])
                    continue
        valid.append(event)
    plan.events = valid
    if held_steps:
        plan.held_steps = tuple(sorted(held_steps))
    if failures:
        # Actions.factors converts earlier cash references through the cumulative
        # split multiplier, including every later split up to the chart cutoff.
        invalid = {d for d, _ in failures}
        plan.events = [e for e in valid if e[4] not in invalid and not (e[3] == "cash" and e[0] <= uncertain_split)]
        plan.issues = sorted(plan.issues + failures)
    return plan


def checked_rows(book, symbol, rows, baseline, *, issue_start="", prior_days=(), missing_days=()):
    """Apply the same event and gap checks to a series or a verified continuation."""
    return checked_plan(book, symbol, [r[0] for r in rows], np.asarray([r[1] for r in rows]),
                        np.asarray([r[4] for r in rows]), np.asarray([r[5] for r in rows]), baseline,
                        issue_start=issue_start, prior_days=prior_days, missing_days=missing_days)


def _prior_pair(last, close, previous, prior_days, missing_days):
    if last in prior_days and last not in missing_days:
        return [last, None, None, None, "有成交量，CTA 仅有前收，不能当作当日成交价"]
    if previous and (reason := _held_reason(previous, last, prior_days, missing_days)):
        return [last, close, None, None, f"比较区间含{reason}，涨跌待核"]


def last_pair(rows, plan=None, *, prior_days=(), missing_days=()):
    indices = [i for i, row in enumerate(rows) if row[5] is None or row[5] > 0]
    if not indices:
        return [None, None, None, None, "暂无有效成交记录"]
    i = indices[-1]
    last = rows[i][0]
    close = rows[i][4]
    if prior_days or missing_days:
        held = _prior_pair(last, close, rows[indices[-2]][0] if len(indices) > 1 else None,
                           prior_days, missing_days)
        if held:
            return held
    if plan and plan.usable_from and last < plan.usable_from:
        return [last, close, None, None, "复权或证券身份待核实"]
    if len(indices) == 1:
        return [last, close, None, None, ""]
    j = indices[-2]
    prev = rows[j][4]
    if plan is None:
        return [last, close, prev, prev, ""]
    if plan.usable_from and rows[j][0] < plan.usable_from:
        return [last, close, None, None, "前一次成交早于可核实的证券区间"]
    if any(rows[j][0] < day <= last for day, _ in plan.issues):
        return [last, close, prev, None, "跨期比较待核实"]
    pf, _ = plan.arrays(len(rows))
    return [last, close, prev, float(prev*pf[j]/pf[i]), ""]


def version(root):
    try:
        from corporate_actions import ledger_files
    except ModuleNotFoundError as exc:
        if exc.name != "corporate_actions":
            raise
        return "source"
    files = []
    for path in ledger_files(root):
        try:
            # A restored file can keep both size and mtime. Reuse the digest
            # only while the underlying file identity remains trustworthy.
            fingerprint = store.file_hash(path)
        except FileNotFoundError:
            continue
        files.append((path.name, fingerprint))
    return hashlib.sha256(repr(files).encode()).hexdigest()[:24]


def needed(book, symbol, previous, last):
    key = source_symbol(symbol)
    return (symbol in book.flags or
            any(previous < d <= last for table in ("rejected_splits", "rejected_cash")
                for d in getattr(book, table, {}).get(key, ())) or
            any(a <= last and b >= previous for a, b, *_ in book.segments.get(symbol, ())) or
            any(previous < d <= last for d in book.splits.get(key, ())) or
            any(previous < d <= last for d in book.cash.get(key, ())))


def histories(snapshot, keys):
    """Read event-bearing symbols in a single Parquet scan, not a scan per quote."""
    rows = defaultdict(list)
    if not keys:
        return rows
    from market_paths import FILES
    path = getattr(snapshot, "files", FILES)["s"][0]
    names = [k[2:] for k in keys]
    first = [snapshot.items[k]["first"] for k in keys]
    with duckdb.connect(config={"threads": 3}) as db:
        store.base_view(db, path, getattr(snapshot, "repaired", ()))
        bars = db.execute("""
            WITH wanted AS (SELECT unnest(?) AS symbol, unnest(?)::DATE AS floor_day)
            SELECT symbol,date_et::VARCHAR,open,close,volume FROM daily_base
            INNER JOIN wanted USING(symbol) WHERE date_et >= floor_day
            ORDER BY symbol,date_et""", [names, first]).fetchall()
    for sym, day, o, c, v in bars:
        rows["s:"+sym].append((day, o, None, None, c, v))
    if snapshot.version and snapshot.dbfile.is_file():
        with store.connect(snapshot.dbfile) as db:
            for key, day, o, c, v in db.execute(f"""
                SELECT ticker,day,open,close,volume FROM {store.snapshot_bars(db, snapshot)}
                WHERE seq<=? AND ticker IN (SELECT value FROM json_each(?))
                ORDER BY ticker,day""", (snapshot.version, json.dumps(keys))):
                if day >= snapshot.items[key]["first"]:
                    rows[key].append((day, o, None, None, c, v))
    return rows


class QuoteBasis:
    """An action ledger and quote cache scoped to one server, never shared across roots."""
    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.book = None
        self.generation = None
        self.error = ""
        self.snapshot = None
        self.reference = None

    def _current(self):
        rev = version(self.root)
        if rev != self.generation:
            self.snapshot = self.book = self.reference = None
            self.error = ""
            if rev != "source":
                from corporate_actions import Actions
                from screen_data import EVENT_LOCK
                with EVENT_LOCK:
                    try:
                        self.book = Actions(self.root)
                    except (OSError, ValueError, KeyError, TypeError):
                        self.error = "公司行动数据校验失败"
                    if version(self.root) != rev:
                        raise ValueError("公司行动清单已更新，请重试")
            self.generation = rev
        return self.book

    def _plan(self, snapshot, key, rows=None):
        if rows is None:
            rows = json.loads(snapshot.bars(key)[0])["rows"]
        if (not rows or len(rows) != snapshot.items[key]["count"]
                or rows[-1][0] != snapshot.items[key]["last"]):
            raise ValueError("报价与当前日线不一致")
        item = snapshot.items[key]
        return rows, checked_rows(self.book, key[2:], rows, snapshot.baseline["s"],
                                  issue_start=item.get("issueStart"), prior_days=held_days(item),
                                  missing_days=item.get("missingTradeDays", ()))

    def publication_basis(self):
        """Check the fixed book at both ends of a batch, including full cache hits."""
        with self.lock:
            if self.generation is None:
                self._current()
            if self.error or self.generation != version(self.root):
                raise ValueError("发布期间公司行动清单发生变化或不可用")
            return self.generation, self.book

    def ledger(self, snapshot, key, *, rows=None, publication=None):
        with self.lock:
            if publication is None:
                book = self._current()
            else:
                generation, book = publication
                if self.generation != generation or self.book is not book:
                    raise ValueError("发布期间公司行动清单发生变化")
            item = snapshot.items[key]
            fields = dict(version=snapshot.version, id=key, securityId=item.get("securityId"),
                          revision=self.generation, through=book.through if book else "",
                          identityRevision=str(snapshot.issue_stamp))
            for name in ("priorCloseDays", "missingTradeDays"):
                if item.get(name):
                    fields[name] = list(item[name])
            if not book:
                return dict(**fields, events=[], issues=[[item["last"], self.error or "缺少公司行动"]])
            rows, plan = self._plan(snapshot, key, rows)
            result = plan.response()
            # The chart deliberately drops events on or before its first bar.
            # EPS can predate that bar. Use the complete, hash-checked action
            # file for the current issue, independent of the chart window.
            symbol = key[2:]
            name = source_symbol(symbol)
            since = max("2000-01-01", first_trade(symbol), item.get("issueStart") or "")
            result["earningsSplits"] = sorted(
                [d, book.ratios.get((name, d), ratio)]
                for d, ratio in book.splits.get(name, {}).items()
                if since <= d <= min(item["last"], book.through))
            safe = max(since, plan.usable_from)
            # The latest unverified share-unit change is also a hard boundary
            # for EPS denominators dated before the start of this chart.
            for when in book.rejected_splits.get(name, ()):
                if since <= when <= item["last"]:
                    safe = max(safe, when)
            for flag in book.flags.get(symbol, ()):
                if not since <= flag["day"] < rows[0][0] or flag.get("severity") == "warn":
                    continue
                bound = flag["day"]
                if flag.get("severity") == "hold":
                    bound = flag.get("first_safe_date") or "9999-12-31"
                safe = max(safe, bound)
            result["earningsFrom"] = safe
            if item.get("identityIssue"):
                result["issues"].append([item["last"], item["identityIssue"]])
            pair = last_pair(rows, plan, prior_days=held_days(item), missing_days=item.get("missingTradeDays", ()))
            return dict(**fields, **result, usableFrom=plan.usable_from, blocked=plan.issues,
                        pair=pair, first=rows[0][0], count=len(rows))

    def quotes(self, snapshot):
        with self.lock:
            book = self._current()
            prior_revision = getattr(snapshot, "prior_revision", "")
            if (self.snapshot is snapshot and self.reference is not None
                    and self.reference["priorRevision"] == prior_revision):
                return self.reference
            quotes = {}
            pending = []
            for key, item in snapshot.items.items():
                if not key.startswith("s:"):
                    continue
                trades = snapshot.trades.get(key, ())
                if not trades:
                    quotes[key] = [None, None, None, None, "暂无有效成交记录"]
                    continue
                last, close, opening = trades[-1]
                old, prev, _ = trades[-2] if len(trades) > 1 else (last, None, None)
                if prior_days := held_days(item):
                    held = _prior_pair(last, close, old, prior_days, item.get("missingTradeDays", ()))
                    if held:
                        quotes[key] = held
                        continue
                problem = item.get("identityIssue") or self.error
                if problem:
                    quotes[key] = [last, close, None, None, problem]
                elif not book or book.through < item["last"]:
                    quotes[key] = [last, close, prev, None, "公司行动未就绪"]
                elif (needed(book, key[2:], old, item["last"]) or
                      (prev and (opening / prev > 4 or opening / prev < .25 or
                                 close / prev > 3 or close / prev < 1/3))):
                    quotes[key] = [last, close, prev, None, "复权数据待核实"]
                    pending.append(key)
                else:
                    quotes[key] = [last, close, prev, prev, ""]
            bars = histories(snapshot, pending)
            for key in pending:
                try:
                    item = snapshot.items[key]
                    quotes[key] = last_pair(*self._plan(snapshot, key, bars[key]), prior_days=held_days(item),
                                            missing_days=item.get("missingTradeDays", ()))
                except ValueError:
                    continue
            if version(self.root) != self.generation:
                raise ValueError("公司行动清单已更新，请重试")
            self.snapshot = snapshot
            self.reference = dict(version=snapshot.version, revision=self.generation,
                                  identityRevision=str(snapshot.issue_stamp), priorRevision=prior_revision,
                                  through=book.through if book else "", quotes=quotes)
            return self.reference
