"""Independent scalar replay for the last bar. No vector engine or ranking code."""
from decimal import Decimal, localcontext
from functools import lru_cache
import math
import operator

import numpy as np
from screen_inputs import ALL_FIELDS, FIELDS, adjusted_prices


OPS = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv,
       "=": operator.eq, "<>": operator.ne, "<": operator.lt, "<=": operator.le,
       ">": operator.gt, ">=": operator.ge}
# Missing history may be skipped by an expanding extreme. A disputed
# observation is a separate state and poisons the window that consumes it.
DISPUTED = object()
FLOAT32_MAX = float(np.finfo(np.float32).max)


def _number(value):
    if isinstance(value, Decimal):
        return value
    # Preserve all bits of prices stored as float32 and read as float64.
    if isinstance(value, float) and abs(value) <= FLOAT32_MAX and float(np.float32(value)) == value:
        return Decimal.from_float(float(value))
    return Decimal(int(value)) if isinstance(value, bool) else Decimal(str(value))


def adjusted_inputs(x, start, stop, events, pending=None):
    """Reconstruct prior units by applying each action only to bars before its ex-date."""
    fields = {k: x[k.lower() if k != "VOL" else "v"][start:stop] for k in ("O","H","L","C","VOL")}
    pf, vf = np.ones(stop-start), np.ones(stop-start)
    for i, price, shares, *_ in sorted(events, key=lambda e: -e[0]):
        end = i-start
        if end > 0:
            pf[:end] *= price
            vf[:end] *= shares
    valid = fields["VOL"] > 0
    if pending is not None:
        valid |= (pending & ALL_FIELDS) == ALL_FIELDS
    output = {k: (v * vf if k == "VOL" else adjusted_prices(v, pf))[valid].tolist()
              for k, v in fields.items()}
    if pending is not None:
        masks = pending[valid]
        for name, series in output.items():
            for i in np.flatnonzero(masks & FIELDS[name[0].lower()]):
                series[i] = DISPUTED
    return output, valid


def replay(rules, data, external, *, strict=False):
    """Evaluate only requested lookbacks. None is an unknown, including in Boolean logic."""
    names = {r.name: r.tree for r in rules if r.name}
    last = len(data["C"]) - 1
    number = lru_cache(maxsize=2048, typed=True)(_number)

    @lru_cache(maxsize=None)
    def needs_rank(node):
        if isinstance(node, tuple):
            return node[0] == "EXTDATA_USER" or any(map(needs_rank, node[1:]))
        return node in names and needs_rank(names[node])

    @lru_cache(maxsize=None)
    def drawdown(high, low, n, end):
        if n < 2 or n > end+1:
            return None, None, None
        highest = loss = 0.
        peak = trough = pos = end

        def fraction(p, t):
            top = number(get(high, p))
            bottom = number(get(low, t))
            gap = top.adjusted() - bottom.adjusted()
            if gap > 96:
                with localcontext() as ctx:
                    ctx.prec += gap
                    return (top - bottom) / top
            return (top - bottom) / top

        for i in range(end+1-n, end+1):
            h, l = get(high, i), get(low, i)
            if h is DISPUTED or l is DISPUTED:
                return (DISPUTED,)*3
            if h is None or l is None or h < l or float(l) <= 0:
                return None, None, None
            if highest:
                decline = (float(highest) - float(l)) / float(highest)
                better = decline >= loss
                if loss and abs(decline-loss) <= 16*math.ulp(1.):
                    better = fraction(pos, i) >= fraction(peak, trough)
                if decline > 0 and better:
                    loss, peak, trough = decline, pos, i
            if h >= highest:
                highest, pos = h, i
        return (fraction(peak, trough) if loss else Decimal(0)), end-peak, end-trough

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
        if op.startswith("MDD"):
            return drawdown(args[0], args[1], int(args[2]), i)[
                ("MDD", "MDDPEAKBARS", "MDDTROUGHBARS").index(op)]
        a = get(args[0], i) if op in OPS or op in ("neg", "pos", "IF", "AND", "OR") else None
        if a is DISPUTED and op not in ("AND", "OR"):
            return DISPUTED
        if op in ("neg", "pos"):
            return -a if op == "neg" and a is not None else a
        if op == "IF":
            return None if a is None else get(args[1 if a else 2], i)
        b = get(args[1], i)
        if op in ("AND", "OR"):
            if op == "AND" and (a == 0 or b == 0):
                return 0.
            if op == "OR" and ((a is not DISPUTED and a) or (b is not DISPUTED and b)):
                return 1.
            if a is DISPUTED or b is DISPUTED:
                return DISPUTED
            return None if a is None or b is None else float(op == "AND")
        if b is DISPUTED:
            return DISPUTED
        if op in OPS:
            if a is None or b is None or (op == "/" and b == 0):
                return None
            # Scalar arithmetic stays on the reported decimal basis. Decisions
            # are never relaxed by the output-only tolerance in compare().
            result = OPS[op](number(a), number(b))
            if op in ("*", "/") and result and not float(result):
                return None
            return result if math.isfinite(result) else None
        if b is None:
            return None
        n = int(b)
        if op == "REF":
            return get(args[0], i-n)
        first = max(0, i+1-n) if n > 0 else 0
        values = (data[args[0]][first:i+1] if isinstance(args[0],str) and args[0] in data
                  else [get(args[0], j) for j in range(first, i+1)])
        if DISPUTED in values:
            return DISPUTED
        if op in ("MA", "EVERY"):
            if len(values) < n or None in values:
                return None
            return sum(map(number, values))/n if op == "MA" else float(all(values))
        known = [v for v in values if v is not None]
        if not known:
            return None
        if strict:
            # An unbounded technical statistic can start after warm-up, but
            # missing archived cross-sections cannot shorten the lookback.
            required = n if n > 0 else len(values) if needs_rank(args[0]) else len(values)-values.index(known[0])
            if len(known) != required:
                return None
        if op == "COUNT":
            return sum(v != 0 for v in known)
        if op not in ("HHV", "LLV", "HHVBARS", "LLVBARS"):
            raise ValueError("独立核验不支持该函数")
        extreme = (max if op.startswith("HHV") else min)(known)
        return values[::-1].index(extreme) if op.endswith("BARS") else extreme

    try:
        with localcontext() as precision:
            precision.prec = 160  # Include exact binary32 fractions even for sub-cent prices.
            result = [None if (v := get(rule.tree, last)) in (DISPUTED, None) else float(v) for rule in rules]
        if result[-1] is not None:
            result[-1] = float(bool(result[-1]))
        return result
    finally:
        get.cache_clear()
        drawdown.cache_clear()
        needs_rank.cache_clear()
        get = drawdown = needs_rank = None


def compare(rules, expected, data, external, symbol, *, strict=False):
    values = replay(rules, data, external, strict=strict)
    if len(values) != len(expected):
        raise ValueError(f"{symbol} 规则数量不一致")
    for rule, value, saved in zip(rules, values, expected, strict=True):
        if value != saved and (value is None or saved is None
                               or not math.isclose(value, saved, rel_tol=1e-10, abs_tol=1e-10)):
            raise ValueError(f"{symbol} 规则 {rule.name or '输出'} 独立复算不一致")
    return len(values)
