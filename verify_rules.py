"""Independent scalar replay for the last bar. No vector engine or ranking code."""
from functools import lru_cache
import math
import operator

import numpy as np


OPS = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv,
       "=": operator.eq, "<>": operator.ne, "<": operator.lt, "<=": operator.le,
       ">": operator.gt, ">=": operator.ge}


def adjusted_inputs(x, start, stop, events):
    """Reconstruct prior units by applying each action only to bars before its ex-date."""
    fields = {k: x[k.lower() if k != "VOL" else "v"][start:stop] for k in ("O","H","L","C","VOL")}
    pf, vf = np.ones(stop-start), np.ones(stop-start)
    for i, price, shares, *_ in sorted(events, key=lambda e: -e[0]):
        end = i-start
        if end > 0:
            pf[:end] *= price
            vf[:end] *= shares
    valid = fields["VOL"] > 0
    return {k: (v * (vf if k == "VOL" else pf))[valid].tolist() for k,v in fields.items()}, valid


def replay(rules, data, external):
    """Evaluate only requested lookbacks. None is an unknown, including in Boolean logic."""
    names = {r.name: r.tree for r in rules if r.name}
    last = len(data["C"]) - 1

    @lru_cache(maxsize=None)
    def drawdown(high, low, n, end):
        if n < 2 or n > end+1:
            return None, None, None
        highest = loss = 0.
        peak = trough = end
        for i in range(end+1-n, end+1):
            h, l = get(high, i), get(low, i)
            if h is None or l is None or h < l or l <= 0:
                return None, None, None
            if highest:
                decline = (highest - l) / highest
                if decline > 0 and decline >= loss:
                    loss, peak, trough = decline, pos, i
            if h >= highest:
                highest, pos = h, i
        return loss, end-peak, end-trough

    @lru_cache(maxsize=None)
    def get(expr, i):
        if i < 0:
            return None
        if isinstance(expr, float):
            return expr
        if isinstance(expr, str):
            return data[expr][i] if expr in data else get(names[expr], i)
        op, *args = expr
        if op == "EXTDATA_USER":
            return external(int(args[0]), i)
        a = get(args[0], i)
        if op in ("neg", "pos"):
            return -a if op == "neg" and a is not None else a
        if op == "IF":
            return None if a is None else get(args[1 if a else 2], i)
        b = get(args[1], i)
        if op in ("AND", "OR"):
            if op == "AND" and (a == 0 or b == 0):
                return 0.
            if op == "OR" and (a or b):
                return 1.
            return None if a is None or b is None else float(op == "AND")
        if op in OPS:
            if a is None or b is None or (op == "/" and b == 0):
                return None
            result = float(OPS[op](a,b))
            return result if math.isfinite(result) else None
        if op.startswith("MDD"):
            return drawdown(args[0], args[1], int(args[2]), i)[
                ("MDD", "MDDPEAKBARS", "MDDTROUGHBARS").index(op)]
        if b is None:
            return None
        n = int(b)
        if op == "REF":
            return get(args[0], i-n)
        first = max(0, i+1-n) if n > 0 else 0
        values = (data[args[0]][first:i+1] if isinstance(args[0],str) and args[0] in data
                  else [get(args[0], j) for j in range(first, i+1)])
        if op in ("MA", "EVERY"):
            if len(values) < n or None in values:
                return None
            return math.fsum(values)/n if op == "MA" else float(all(values))
        known = [v for v in values if v is not None]
        if not known:
            return None
        if op == "COUNT":
            return sum(v != 0 for v in known)
        if op not in ("HHV", "LLV", "HHVBARS", "LLVBARS"):
            raise ValueError("独立核验不支持该函数")
        extreme = (max if op.startswith("HHV") else min)(known)
        return values[::-1].index(extreme) if op.endswith("BARS") else extreme

    try:
        result = [get(rule.tree, last) for rule in rules]
        if result[-1] is not None:
            result[-1] = float(bool(result[-1]))
        return result
    finally:
        get.cache_clear()
        drawdown.cache_clear()


def compare(rules, expected, data, external, symbol):
    values = replay(rules, data, external)
    if len(values) != len(expected):
        raise ValueError(f"{symbol} 规则数量不一致")
    for rule, value, saved in zip(rules, values, expected, strict=True):
        if value != saved and (value is None or saved is None
                               or not math.isclose(value, saved, rel_tol=1e-10, abs_tol=1e-10)):
            raise ValueError(f"{symbol} 规则 {rule.name or '输出'} 独立复算不一致")
    return len(values)
