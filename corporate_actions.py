"""Corporate-action ledger shared by screening and K lines.

The original US base feed normally already reflects splits (including in
volumes), and does not include cash return. Never apply a split twice.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
from dataclasses import dataclass, field
from datetime import date
from math import isclose, isfinite, log, prod

import numpy as np

from event_source import EVENT_FILES, read_pair
from screen_data import HOME, cash_version_day, event_info
from universe import source_symbol


@dataclass
class Factors:
    # Each list entry applies to the rows strictly before its index.
    events: list
    issues: list
    warnings: list = field(default_factory=list)
    usable_from: str = ""
    # An archived return spanning one of these unverified steps is unusable
    # even when the endpoints are outside the original price hold.
    held_steps: tuple = ()

    def arrays(self, size):
        price = np.ones(size)
        volume = np.ones(size)
        for i, multiplier, vol, *_ in self.events:
            if not 0 < i < size:
                raise ValueError("复权区间超出日线范围")
            price[i - 1] *= multiplier
            volume[i - 1] *= vol
        return np.cumprod(price[::-1])[::-1], np.cumprod(volume[::-1])[::-1]

    def response(self):
        return dict(events=self.events, issues=sorted(self.issues + self.warnings))


def ledger_files(root=HOME):
    return [root / "sources" / name for name in
            ("events.json", "stock_dividend_events.parquet", "stock_split_events.parquet",
             "event_aliases.csv", "split_overrides.csv", "cash_overrides.csv", "cash_exclusions.csv",
             "cash_confirmed.csv",
             "price_segments.csv",
             "approved_jumps.csv", "event_corrections.csv", "review.csv", "event_review.csv")]


def read_table(path):
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class Actions:
    def __init__(self, root=HOME, *, before_cash_audit=False):
        folder = root / "sources"
        self.splits, self.cash = defaultdict(dict), defaultdict(dict)
        self.rejected_splits, self.rejected_cash = defaultdict(dict), defaultdict(dict)
        self.flags, self.segments = defaultdict(list), defaultdict(list)
        self.approved = set()
        self.manual, self.adjusted = set(), set()
        self.ratios = {}
        self.info = event_info(folder)
        self.through = self.info.get("through", "")
        self.uncertain_cash = set()
        if not self.through:
            return
        paths = {key: folder / (key + ".parquet") for key in EVENT_FILES}
        self.splits, self.cash, rejected = read_pair(paths, self.info)
        for symbol, day, kind, reason in rejected:
            dest = self.rejected_splits if kind == "split" else self.rejected_cash
            dest[symbol][day] = reason
        self._translate_aliases(folder)
        self._apply_corrections(folder, before_cash_audit)
        self._reconcile_cash(folder)
        self._load_reviews(folder)
        self._check_cash_units()

    def _translate_aliases(self, folder):
        # Freeze the original dictionaries before translating issuer histories.
        # A previous symbol may itself have been reused by another issuer.
        aliases = read_table(folder / "event_aliases.csv")
        if len({source_symbol(r["symbol"]) for r in aliases}) != len(aliases):
            raise ValueError("同一证券存在多条承接记录")
        for dest in (self.splits, self.cash, self.rejected_splits, self.rejected_cash):
            original = dest.copy()
            for r in aliases:
                if not r["evidence"] or not r["symbol"]:
                    raise ValueError("代码承接记录缺少依据")
                key = source_symbol(r["symbol"])
                cut = date.fromisoformat(r["until"]).isoformat()
                before = original.get(r["prior"], {})
                dest[key] = {d: v for d, v in original.get(key, {}).items() if d >= cut}
                end = r.get("prior_until") or cut
                dest[key].update((d, v) for d, v in before.items() if d < min(end, cut))

    def _apply_corrections(self, folder, before_cash_audit):
        """Split changes precede cash overrides and share a duplicate check."""
        adjusted_dates = set()
        for r in read_table(folder / "event_corrections.csv"):
            key = source_symbol(r["symbol"])
            day = date.fromisoformat(r["day"]).isoformat()
            if (key, day) in adjusted_dates:
                raise ValueError(f"{key} {day} 拆股订正重复")
            adjusted_dates.add((key, day))
            if not r["evidence"] or r["action"] not in ("remove", "replace", "add"):
                raise ValueError("公司行动订正项缺少依据或操作错误")
            self.rejected_splits.get(key, {}).pop(day, None)
            if r["action"] == "remove":
                self.splits[key].pop(day, None)
            else:
                ratio = float(r["price_ratio"])
                if not isfinite(ratio) or ratio <= 0:
                    raise ValueError("拆股订正倍率无效")
                self.splits[key][day] = ratio
                self.adjusted.add((key, day))
        for file, dest, column in (("split_overrides", self.splits, "price_ratio"),
                                   ("cash_overrides", self.cash, "amount")):
            if before_cash_audit and dest is self.cash:
                continue
            seen = adjusted_dates if dest is self.splits else set()
            for r in read_table(folder / (file + ".csv")):
                if not r["evidence"] or not r["symbol"]:
                    raise ValueError("人工校验项缺少依据")
                symbol = source_symbol(r["symbol"])
                val = float(r[column])
                day = date.fromisoformat(r["day"]).isoformat()
                if (symbol, day) in seen:
                    raise ValueError(f"{symbol} {day} 公司行动订正重复或冲突")
                seen.add((symbol, day))
                if not isfinite(val) or val <= 0:
                    raise ValueError("公司行动倍率或金额无效")
                if dest is self.splits:
                    self.rejected_splits.get(symbol, {}).pop(day, None)
                    if r.get("actual_ratio"):
                        actual = float(r["actual_ratio"])
                        if not isfinite(actual) or actual <= 0:
                            raise ValueError("实际拆股倍率无效")
                        self.ratios[symbol, day] = actual
                    if r.get("replace_day"):
                        dest[symbol].pop(r["replace_day"], None)
                        self.rejected_splits.get(symbol, {}).pop(r["replace_day"], None)
                    if r.get("adjusted") != "1":
                        self.manual.add((symbol, day))
                    else:
                        self.adjusted.add((symbol, day))
                elif r.get("asof"):
                    # The correction uses the share basis on its audit date.
                    # Rebase it only for later splits, and respect upstream revisions.
                    ratio = prod(self.ratios.get((symbol, d), f) for d, f in self.splits.get(symbol, {}).items()
                                 if r["asof"] < d <= self.through)
                    stored = self.cash[symbol].get(day)
                    old = r.get("original")
                    if stored is not None and (not old or not (
                            isclose(stored, float(old), abs_tol=.000051) or
                            isclose(stored, float(old) * ratio, abs_tol=.000051))):
                        continue
                    val *= ratio
                if dest is self.cash:
                    self.rejected_cash.get(symbol, {}).pop(day, None)
                dest[symbol][day] = val

    def _reconcile_cash(self, folder):
        # Issuer-confirmed gross cash per pre-event share. On a simultaneous
        # stock dividend the declared amount is per *old* share, so include
        # the distribution on the ex-date when converting to chart units.
        confirmed = set()
        for r in read_table(folder / "cash_confirmed.csv"):
            key = source_symbol(r["symbol"])
            day = date.fromisoformat(r["day"]).isoformat()
            val = float(r["declared"])
            if ((key, day) in confirmed or not r["evidence"] or not 0 < val < float("inf")
                    or r["share_basis"] not in ("before", "after")):
                raise ValueError("公告股息缺少依据、口径、金额或存在重复记录")
            confirmed.add((key, day))
            self.rejected_cash.get(key, {}).pop(day, None)
            val *= prod(self.ratios.get((key, d), f) for d, f in self.splits.get(key, {}).items()
                        if d <= self.through and (day < d or (d == day and r["share_basis"] == "before")))
            self.cash[key][day] = val
        for r in read_table(folder / "cash_exclusions.csv"):
            day = date.fromisoformat(r["day"]).isoformat()
            if not r["evidence"] or not r["reason"]:
                raise ValueError("股息排除缺少依据")
            key = source_symbol(r["symbol"])
            if (key, day) in confirmed:
                raise ValueError("同一笔股息同时确认和排除")
            self.cash[key].pop(day, None)
            self.rejected_cash.get(key, {}).pop(day, None)

    def _load_reviews(self, folder):
        for r in read_table(folder / "price_segments.csv"):
            p, v = float(r["price_ratio"]), float(r["volume_ratio"])
            start, end = (date.fromisoformat(r[k]).isoformat() for k in ("start_et", "end_et"))
            spans = self.segments[r["symbol"]]
            if (not r["evidence"] or not r["symbol"] or not (0 < p < float("inf") and 0 < v < float("inf"))
                    or end < start or any(a <= end and b >= start for a, b, *_ in spans)):
                raise ValueError("区间修正重叠、缺少依据或倍率无效")
            spans.append((start, end, p, v))
        conflict = {source_symbol(s) for s in self.segments} & {s for s, _ in self.manual}
        if conflict:
            raise ValueError(f"{sorted(conflict)[0]} 不可同时套用手工拆股和分段修正")
        self.approved = {(r["symbol"], r["day"]) for r in read_table(folder / "approved_jumps.csv")
                         if r["evidence"]}
        for file in ("review.csv", "event_review.csv"):
            for r in read_table(folder / file):
                self.flags[r["symbol"]].append(r)

    def _check_cash_units(self):
        # A legacy UTC date or a dividend file ahead of the split file can
        # straddle a change in share units. Do not guess the cash multiplier.
        cash_day = cash_version_day(self.info)
        if cash_day > self.through:
            self.uncertain_cash = {key for table in (self.splits, self.rejected_splits)
                                   for key, changes in table.items()
                                   if any(self.through < d <= cash_day for d in changes)}

    def cash_units(self, key, last):
        """Convert per-share cash at the ledger horizon to the final bar's units.

        An export or an inactive instrument can end before the next split.
        This conversion uses the actual share ratio, not a correction made
        to an already partially adjusted series. Never project a future event.
        """
        if key in self.uncertain_cash or any(last < d <= self.through for d in self.rejected_splits.get(key, ())):
            return 0.  # factors() holds only dividends that depend on these units.
        return prod(self.ratios.get((key, day), ratio)
                    for day, ratio in self.splits.get(key, {}).items()
                    if last < day <= self.through)

    def factors(self, symbol, days, opens, closes, baseline):
        """Calculate forward factors. Keep the actual calculation dates in the ledger."""
        first, last = days[0], days[-1]
        key = source_symbol(symbol)
        events, issues, warnings = [], [], []
        usable_from = ""
        if not self.through:
            return Factors([], [[last, "尚无公司行动清单"]])
        if last > self.through:
            issues.append([last, "公司行动清单尚未覆盖当日"])
        # A bad vendor row is evidence against a comparison across that date,
        # never a confirmed split or dividend. Do not invent a multiplier.
        held = set()
        split_limit = ""
        for table, label in ((self.rejected_splits, "拆合股"), (self.rejected_cash, "股息")):
            for when, reason in table.get(key, {}).items():
                if first < when <= last:
                    held.add(when)
                    if table is self.rejected_splits:
                        split_limit = max(split_limit, when)
                    issues.append([when, label + ("记录重复" if reason == "duplicate" else "数值无效")])
        for r in self.flags.get(symbol, ()):
            when = r["day"]
            if not first <= when <= last:
                continue
            if r.get("severity") == "hold":
                usable_from = max(usable_from, r.get("first_safe_date") or "9999-12-31")
                issues.append([when, r["reason"]])
            elif r.get("severity") == "warn":
                warnings.append([when, r["reason"]])
            else:
                issues.append([when, r["reason"]])
        split_step = np.ones(len(days))
        spans = self.segments.get(symbol, ())
        for start, end, pf, vf in spans:
            left, right = bisect_left(days, start), bisect_right(days, end)
            if left == right:
                continue
            if right == len(days):
                issues.append([last, "区间修正缺少后续价格基准"])
                continue
            # Paired steps leave both sides of a bounded interval untouched.
            split_step[right - 1] *= pf
            events.append([right, pf, vf, "segment", days[right], pf])
            if left:
                split_step[left - 1] /= pf
                events.append([left, 1. / pf, 1. / vf, "segment", days[left], 1. / pf])
        for when, ratio in self.splits.get(key, {}).items():
            if not (first < when <= last):
                continue
            i = bisect_left(days, when)
            gap = float(opens[i] / closes[i - 1] / split_step[i - 1])
            before, after = abs(log(gap)), abs(log(gap / ratio))
            expected = abs(log(ratio))
            # A live bar is in the then-current share unit, whereas most archived
            # bars are already on the share basis at the end of the base file.
            manual = (key, when) in self.manual
            live = when > baseline
            actual = self.ratios.get((key, when), ratio)
            if (spans and not live and not manual) or (key, when) in self.adjusted:
                events.append([i, 1., 1., "split", when, actual])
                continue
            apply = live or manual or (expected > .32 and after < min(.29, .40 * expected))
            if apply and expected > .32 and after > before and not manual:
                issues.append([when, "拆合股前后口径矛盾"])
                apply = False
                if days[i] == when:
                    held.add(when)
                    split_limit = max(split_limit, when)
            elif not apply and before > .40 and after < before:
                issues.append([when, "拆合股倍率待核对"])
                if days[i] == when:
                    held.add(when)
                    split_limit = max(split_limit, when)
            mult = ratio if apply else 1.
            split_step[i - 1] *= mult
            events.append([i, mult, 1. / mult, "split", when, actual])
        split = np.cumprod(split_step[::-1])[::-1]
        cash_step = np.ones(len(days))
        units = self.cash_units(key, last)
        for when, amount in self.cash.get(key, {}).items():
            if not (first < when <= last):
                continue
            if when <= split_limit or not isfinite(units) or units <= 0:
                issues.append([when, "无法核实股息与前收的股数口径"])
                if when in days:
                    held.add(when)
                continue
            amount /= units
            i = bisect_left(days, when)
            prev = closes[i - 1] * split[i - 1]
            if days[i] != when:
                issues.append([when, "除息日无有效日线"])
                continue
            factor = 1. - amount / prev if 0 < amount < prev else 0.
            if not 0 < factor < 1:
                issues.append([when, "股息金额或精度异常"])
                held.add(when)
                continue
            cash_step[i - 1] *= factor
            events.append([i, float(factor), 1., "cash", when, amount])
        # Do not guess a multiplier from a price change alone. Suspect intervals
        # remain visible with a warning but can't generate a clean signal.
        gap = opens[1:] / closes[:-1] / split_step[:-1] / cash_step[:-1]
        for j in np.flatnonzero((gap > 4) | (gap < .25)):
            if (symbol, days[j + 1]) in self.approved:
                continue
            issues.append([days[j + 1], "开盘与前收相差超过四倍，需核实证券或复权"])
        return Factors(sorted(events), sorted(issues), sorted(warnings), usable_from, tuple(sorted(held)))
