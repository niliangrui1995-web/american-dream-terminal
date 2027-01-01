"""A small, non-executable subset of daily Tongdaxin expressions.

Series are float64 arrays of shape (securities, bars), newest on the right.
True / false / unavailable are 1, 0 and NaN. No evaluation of Python source.
"""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
import math
import operator
import re

import numpy as np
import pandas as pd


INPUTS = frozenset(("O", "H", "L", "C", "VOL"))
DRAW_DOWN = ("MDD", "MDDPEAKBARS", "MDDTROUGHBARS")
FUNCTIONS = {"IF": 3, **dict.fromkeys(DRAW_DOWN, 3), **dict.fromkeys(
    "EXTDATA_USER REF MA HHV LLV HHVBARS LLVBARS EVERY COUNT".split(), 2
)}
LEVEL = {"OR": 1, "AND": 2, "=": 3, "<>": 3, ">": 3, "<": 3, ">=": 3, "<=": 3,
         "+": 4, "-": 4, "*": 5, "/": 5}
ARITHMETIC = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}
COMPARE = {"=": operator.eq, "<>": operator.ne, "<": operator.lt, "<=": operator.le,
           ">": operator.gt, ">=": operator.ge}
# A small binary interval selects candidates for decimal replay, never a
# tolerance for accepting a comparison. The original operator remains strict.
ROUND_OFF = 16 * np.finfo(float).eps
FLOAT32_MAX = float(np.finfo(np.float32).max)
TOKEN = re.compile(r"\s+|[^\W\d]\w*|(?:\d+(?:\.\d*)?|\.\d+)|:=|>=|<=|<>|[()+*/=,<>-]")


class RuleError(ValueError):
    pass


class Parser:
    def __init__(self, text, known):
        self.tokens = []
        self.known = known
        self.pos = 0
        offset = 0
        while offset < len(text):
            m = TOKEN.match(text, offset)
            if not m:
                raise RuleError(f"不支持的字符 {text[offset:offset+8]}")
            offset = m.end()
            if not m[0].isspace():
                self.tokens.append(m[0].upper())
        if len(self.tokens) > 256:
            raise RuleError("单条表达式过长")

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ""

    def take(self, expected=None):
        word = self.peek()
        if not word or (expected and word != expected):
            raise RuleError(f"需要 {expected or '数值或变量'}，遇到 {word or '结尾'}")
        self.pos += 1
        return word

    def expression(self, minimum=1):
        word = self.take()
        if word == "(":
            node = self.expression()
            self.take(")")
        elif word in ("-", "+"):
            node = ("neg" if word == "-" else "pos", self.expression(6))
        elif word[0].isdigit() or word[0] == ".":
            node = float(word)
            if not np.isfinite(node):
                raise RuleError("数值溢出")
        elif word in FUNCTIONS:
            self.take("(")
            args = [self.expression()]
            for _ in range(1, FUNCTIONS[word]):
                self.take(",")
                args.append(self.expression())
            self.take(")")
            if word == "EXTDATA_USER" and (args[0] not in (1, 2, 3) or args[1] != 0):
                raise RuleError("只支持扩展序列 1、2、3 和不平滑模式 0")
            node = (word, *args)
        elif word in self.known:
            node = word
        else:
            raise RuleError(f"未知函数或变量 {word}")
        while (level := LEVEL.get(self.peek(), 0)) >= minimum:
            op = self.take()
            node = (op, node, self.expression(level + 1))
        return node


@dataclass(frozen=True)
class Rule:
    name: str
    source: str
    tree: object


def _constant(node, known):
    if isinstance(node, float):
        return Decimal(str(node))
    if isinstance(node, str):
        return known.get(node)
    op, *args = node
    if op not in (*ARITHMETIC, *COMPARE, "neg", "pos", "IF", "AND", "OR"):
        return None
    values = [_constant(v, known) for v in args]
    if None in values:
        return None
    if op in ("neg", "pos"):
        return -values[0] if op == "neg" else values[0]
    if op == "IF":
        return values[1 if values[0] else 2]
    if op in ("AND", "OR"):
        return Decimal(int(all(values) if op == "AND" else any(values)))
    if op in COMPARE:
        return Decimal(int(COMPARE[op](*values)))
    if op == "/" and not values[1]:
        return None
    try:
        return ARITHMETIC[op](*values)
    except ArithmeticError:
        return None


def _resolve_windows(node, constants):
    if not isinstance(node, tuple):
        return node
    op, *args = node
    if op in DRAW_DOWN:
        window = _constant(args[-1], constants)
        if window is None or not 2 <= window <= 1000000 or int(window) != window:
            raise RuleError(f"{op} 需要至少 2 个交易日的固定整数周期")
        args[-1] = float(window)
    return (op, *(_resolve_windows(arg, constants) for arg in args))


def compile_rules(text):
    """Compile assignments followed by one expression. Reject unsupported syntax."""
    if len(text) > 65536:
        raise RuleError("规则文件超过 64 KiB")
    text = re.sub(r"\{[^{}]*\}", " ", text.lstrip("\ufeff")).replace("\\", "")
    lines = [s.strip() for s in text.split(";") if s.strip()]
    if not 1 <= len(lines) <= 160:
        raise RuleError("需要 1 至 160 条表达式")
    known = set(INPUTS)
    constants = {}
    rules = []
    for i, line in enumerate(lines, 1):
        try:
            name = ""
            if ":=" in line:
                if i == len(lines):
                    raise RuleError("缺少最后一条选股输出")
                name, line = (s.strip() for s in line.split(":=", 1))
                name = name.upper()
                if (not re.fullmatch(r"[^\W\d]\w{0,63}", name) or name in known
                        or name in FUNCTIONS or name in LEVEL):
                    raise RuleError(f"重复或无效变量 {name}")
            elif i < len(lines):
                raise RuleError("中间变量需要 :=")
            parser = Parser(line, known)
            tree = _resolve_windows(parser.expression(), constants)
            if parser.peek():
                raise RuleError("多余内容 " + parser.peek())
            rules.append(Rule(name, " ".join(line.split()), tree))
            constants[name] = _constant(tree, constants)
            known.add(name)
        except RuleError as exc:
            raise RuleError(f"第 {i} 项 · {exc}") from exc
    return rules


def truth(a):
    return np.where(np.isnan(a), np.nan, np.not_equal(a, 0))


def _decimal(value):
    value = float(value)
    # A widened single-precision quote has at most 24 significant binary
    # digits. Independent shortest float64 strings can break a true 2:1
    # relationship. Keep its exact fraction, without rounding adjacent quotes.
    if (abs(value) <= FLOAT32_MAX and (math.frexp(value)[0]*(1 << 24)).is_integer()
            and value.as_integer_ratio()[1] <= 1 << 149):
        return Decimal.from_float(value)
    return Decimal(str(value))


def _decline(peak, trough):
    top = peak if isinstance(peak, Decimal) else _decimal(peak)
    bottom = trough if isinstance(trough, Decimal) else _decimal(trough)
    # When the inputs span hundreds of powers of ten, rounding the loss
    # to exactly one would turn distinct troughs into a spurious tie.
    gap = top.adjusted() - bottom.adjusted()
    if gap > 96:
        with localcontext() as ctx:
            ctx.prec += gap
            return (top - bottom) / top
    return (top - bottom) / top


def _near(a, b):
    if isinstance(a, np.ndarray) and a.ndim and a.dtype == np.float64:
        if isinstance(b, float) and abs(b) <= .5:
            # For |a| > 1, the gap is at least |a|/2, far outside the
            # relative bound. Preserve the original inf <= inf result.
            gap = np.abs(a) if b == 0. else np.abs(a-b)
            return (gap <= ROUND_OFF) | np.isinf(gap)
        # Only mutate temporaries. Inputs may be views shared with another rule.
        gap = a-b
        np.abs(gap, out=gap)
        scale = np.maximum(np.abs(a), np.abs(b))
        np.maximum(1., scale, out=scale)
        scale *= ROUND_OFF
        return gap <= scale
    return np.abs(a-b) <= ROUND_OFF*np.maximum(1., np.maximum(np.abs(a), np.abs(b)))


def binary(op, a, b):
    if op in ("AND", "OR"):
        # A known true settles OR. A known false settles AND. Work on
        # boolean masks without materializing two floating-point series.
        left, right = np.isnan(a), np.isnan(b)
        if op == "OR":
            any_true = (~left & (a != 0)) | (~right & (b != 0))
            return np.where(any_true, 1., np.where(left | right, np.nan, 0.))
        return np.where((a == 0) | (b == 0), 0., np.where(left | right, np.nan, 1.))
    if op in ("+", "-", "*", "/"):
        result = {"+": np.add, "-": np.subtract, "*": np.multiply, "/": np.divide}[op](a, b)
        valid = np.isfinite(result)
        if op in ("*", "/"):
            # Underflow of two nonzero terms is unavailable, just like overflow.
            valid &= (result != 0) | (a == 0) | (b == 0)
        return np.where(valid, result, np.nan)
    cmp = {"=": np.equal, "<>": np.not_equal, ">": np.greater, ">=": np.greater_equal,
           "<": np.less, "<=": np.less_equal}[op]
    return np.where(np.isnan(a) | np.isnan(b), np.nan, cmp(a, b))


def _gather(a, index):
    return np.take_along_axis(a, index, axis=1)


def _period(value, shape, *, positive=False, allow_negative=False):
    n = np.broadcast_to(value, shape)
    valid = np.isfinite(n)
    if np.any(valid & ((n != np.trunc(n)) | (n > 1000000) | (n < -1000000))):
        raise RuleError("周期须为合理范围内的整数")
    if not allow_negative and np.any(valid & (n < int(positive))):
        raise RuleError("均线和 EVERY 周期须为正，其他周期不能为负")
    return np.where(valid, n, 0).astype(np.int32), valid


def _fixed_period(value, minimum=0):
    """Fast path for literal periods. All other inputs use full period validation."""
    if np.ndim(value) == 0 and minimum <= value <= 1000000 and value == int(value):
        return int(value)


def _fixed_count(mask, n):
    """Difference of cumulative counts for a fixed positive width, or the full prefix."""
    counts = np.cumsum(mask, axis=1, dtype=np.int32)
    if 0 < n < mask.shape[1]:
        counts[:, n:] = counts[:, n:] - counts[:, :-n]
    return counts


def reference(a, offset):
    fixed = _fixed_period(offset)
    if fixed is not None:
        result = np.full(a.shape, np.nan, dtype=np.result_type(a, np.nan))
        if fixed < a.shape[1]:
            result[:, fixed:] = a[:, :a.shape[1] - fixed]
        return result
    k, valid = _period(offset, a.shape)
    pos = np.arange(a.shape[1], dtype=np.int32) - k
    return np.where(valid & (pos >= 0), _gather(a, np.maximum(0, pos)), np.nan)


def count_series(a, span, every):
    """Variable lookback. COUNT(x, 0) counts from the first available value."""
    fixed = _fixed_period(span, 1 if every else -1000000)
    if fixed is not None:
        known = ~np.isnan(a)
        seen = _fixed_count(known, fixed)
        hits = _fixed_count(known & (a != 0), fixed)
        if every:
            return np.where(seen == fixed, hits == fixed, np.nan)
        return np.where(seen > 0, hits, np.nan)
    n, valid = _period(span, a.shape, positive=every, allow_negative=not every)
    end = np.arange(1, a.shape[1] + 1, dtype=np.int32)
    left = np.where(n <= 0, 0, np.maximum(end - n, 0))

    def total(mask):
        accum = np.zeros((a.shape[0], a.shape[1] + 1), dtype=np.int32)
        np.cumsum(mask, axis=1, out=accum[:, 1:])
        return accum[:, 1:] - _gather(accum, left)

    seen = total(~np.isnan(a))
    hits = total((a != 0) & ~np.isnan(a))
    if every:
        return np.where(valid & (seen == n), (hits == n).astype(float), np.nan)
    return np.where(valid & (seen > 0), hits.astype(float), np.nan)


def moving(a, span, fn):
    if np.ndim(span) != 0 or not (0 <= span <= 1000000 and int(span) == span):
        raise RuleError(f"{fn} 需要固定的整数周期")
    n = int(span)
    if fn == "MA" and not n:
        raise RuleError("MA 周期须为正")
    window = pd.DataFrame(a.T).rolling(n or a.shape[1], min_periods=n if fn == "MA" else 1)
    result = getattr(window, {"MA": "mean", "HHV": "max", "LLV": "min"}[fn])().to_numpy().T
    if fn == "MA" and 1 < n <= a.shape[1]:
        # Removing a very large, expired value can swamp the rolling sum.
        # Recompute just the affected series using independent windows.
        scale = np.abs(a)
        peak = np.fmax.reduce(scale, axis=1, initial=0.)
        floor = np.fmin.reduce(scale, axis=1, where=scale > 0, initial=np.inf)
        overflow_risk = peak >= np.finfo(float).max / n
        affected = np.flatnonzero((peak > 1e6 * floor) | overflow_risk)
        if affected.size:
            result = result.copy()
        for row in affected:
            spans = np.lib.stride_tricks.sliding_window_view(a[row], n)
            means = spans.mean(axis=1)
            if overflow_risk[row]:
                # The sum can exceed float64 although the mean is in range.
                for i in np.flatnonzero(~np.isfinite(means)):
                    if np.isfinite(spans[i]).all():
                        means[i] = float(sum(map(_decimal, spans[i])) / n)
            result[row, n-1:] = means
    return result


def extreme_bars(a, span, high, *, resolve=None):
    """Rolling arg-extrema using overlapping power-of-two blocks. Ties use the latest bar."""
    n, valid = _period(span, a.shape)
    end = np.arange(a.shape[1], dtype=np.int32)
    width = np.where(n == 0, end + 1, np.minimum(n, end + 1))
    left = end + 1 - width
    price = np.where(np.isnan(a), -np.inf, a if high else -a)
    pos = np.broadcast_to(end, a.shape).copy()
    best = np.empty_like(pos)

    def prefer_left(x, y, left_pos, right_pos, active=True):
        choose = x > y
        if resolve is not None:
            # Two overlapping means can tie exactly even if their running
            # sums differ by a bit. On exact ties retain the rightmost bar.
            near = active & (left_pos != right_pos) & np.isfinite(x) & np.isfinite(y) & _near(x, y)
            for row, col in zip(*np.nonzero(near)):
                l = resolve(row, left_pos[row,col])
                r = resolve(row, right_pos[row,col])
                choose[row,col] = l > r if high else l < r
        return choose

    size = 1
    limit = int(width.max())
    # Each price / pos pair holds the best value and index in the block ending here.
    while size <= limit:
        use = (width >= size) & (width < size * 2)
        if np.any(use):
            other = np.minimum(left + size - 1, end)
            other_pos = _gather(pos, other)
            choose = prefer_left(_gather(price, other), price, other_pos, pos, use)
            np.copyto(best, np.where(choose, other_pos, pos), where=use)
        if 2 * size > limit:
            break
        take_left = prefer_left(price[:, :-size], price[:, size:], pos[:, :-size], pos[:, size:])
        pos[:, size:] = np.where(take_left, pos[:, :-size], pos[:, size:])
        price[:, size:] = np.maximum(price[:, :-size], price[:, size:])
        size *= 2
    return np.where(valid & np.isfinite(_gather(a, best)), (end - best).astype(float), np.nan)


def rolling_drawdown(high, low, span):
    """Largest decline from a high to a strictly later low in each full window.

    Return fractional loss and offsets of the associated peak and trough.
    Daily bars cannot establish the order of a high and low on the same day.
    """
    if np.ndim(span) != 0 or not (2 <= span <= 1000000 and int(span) == span):
        raise RuleError("最大回撤需要至少 2 个交易日的固定整数周期")
    n = int(span)
    shape = high.shape
    if n > shape[1]:
        return tuple(np.full(shape, np.nan) for _ in range(3))
    # Securities are independent. Keep the working arrays for a merge
    # bounded by grouping rows. Each group fits in one call (no deeper split).
    step = max(1, 16_384 // shape[1])
    if shape[0] > step:
        result = tuple(np.empty(shape) for _ in range(3))
        for start in range(0, shape[0], step):
            part = slice(start, start + step)
            for target, data in zip(result, rolling_drawdown(high[part], low[part], n), strict=True):
                target[part] = data
        return result
    bars = np.broadcast_to(np.arange(shape[1], dtype=np.int32), shape)
    valid = np.isfinite(high) & np.isfinite(low) & (high >= low) & (low > 0)
    # Each block holds indices of its highest and lowest prices, then its
    # worst drawdown and the two indices that actually produced that loss.
    # Carry the extreme prices too, avoiding four indexed reads per merge.
    single = (bars, bars, np.where(valid, 0., np.nan), bars, bars, high, low)

    def join(left, right):
        # Sliding blocks are adjacent and disjoint. A peak/trough pair is
        # entirely in one block or runs from the left high to the right low.
        a = shape[1] - left[0].shape[1] + 1
        b = shape[1] - right[0].shape[1] + 1
        lh, ll, ld, lp, lt, peak, left_low = (x[:, :-b] for x in left)
        rh, rl, rd, rp, rt, right_high, trough = (x[:, a:] for x in right)
        cross = (peak - trough) / peak
        loss = np.maximum(np.maximum(ld, rd), cross)
        # Use the latest pair on ties. NaNs invalidate the whole window.
        take_right = rd == loss
        take_cross = cross == loss
        peaks = np.where(take_right, rp, np.where(take_cross, lh, lp))
        troughs = np.where(take_right, rt, np.where(take_cross, rl, lt))
        # Equivalent drawdowns can differ by a few bits when their prices
        # have different decimal scales. Resolve only ambiguous winning pairs.
        close = (loss > 0) & (((loss != ld) & (loss-ld <= ROUND_OFF)) |
                              ((loss != rd) & (loss-rd <= ROUND_OFF)) |
                              ((loss != cross) & (loss-cross <= ROUND_OFF)))
        # Equal binary quotients need the same check if the underlying
        # prices differ. Skip repeated highs/lows with identical prices.
        tied = (loss > 0) & (((loss == ld) & (take_right | take_cross)) | (take_right & take_cross))
        if tied.any():
            row, col = np.nonzero(tied)
            top = high[row, peaks[row,col]]
            bottom = low[row, troughs[row,col]]
            close[row,col] |= (((ld[row,col] == loss[row,col]) &
                                ((top != high[row, lp[row,col]]) | (bottom != low[row, lt[row,col]]))) |
                               (take_cross[row,col] & ((top != peak[row,col]) | (bottom != trough[row,col]))))
        if close.any():
            for row, col in zip(*np.nonzero(close)):
                candidates = [(rp[row,col], rt[row,col]), (lh[row,col], rl[row,col]),
                              (lp[row,col], lt[row,col])]
                best, p, q = max(((_decline(high[row,p], low[row,q]), p, q)
                                  for p, q in candidates if p < q), key=lambda pair: pair[0])
                loss[row,col], peaks[row,col], troughs[row,col] = float(best), p, q
        return (np.where(peak > right_high, lh, rh),
                np.where(left_low < trough, ll, rl),
                loss, peaks, troughs, np.maximum(peak, right_high), np.minimum(left_low, trough))

    # Build the exact window in O(log n) vectorized joins, without making
    # a (securities x history x window) copy or looking outside the window.
    block = single
    for digit in bin(n)[3:]:
        block = join(block, block)
        if digit == "1":
            block = join(block, single)
    _, _, loss, peak, trough, _, _ = block
    end = bars[:, n-1:]
    def pad(values):
        result = np.full(shape, np.nan)
        result[:, n-1:] = np.where(np.isfinite(loss), values, np.nan)
        return result
    return pad(loss), pad(end - peak), pad(end - trough)


def uses_external(node, external_names):
    if not isinstance(node, tuple):
        return node in external_names
    return node[0] == "EXTDATA_USER" or any(uses_external(arg, external_names) for arg in node[1:])


def _coverage(a, span, mask, external):
    """Full positive lookback. Expanding indicators start after structural warm-up.

    An absent archive is never warm-up: an external rank is required for every
    trading bar consumed, including before the first archived cross-section.
    """
    known = np.isfinite(a)
    fixed = _fixed_period(span, 1)
    if fixed is not None:
        width = np.asarray(fixed, dtype=np.result_type(np.asarray(span).dtype, np.intp))
        return _fixed_count(known, fixed), np.broadcast_to(width, a.shape)
    n = np.broadcast_to(span, a.shape)
    end = np.arange(1, a.shape[1]+1, dtype=np.int32)
    first = np.argmax(~mask if external else known, axis=1)[:, None]
    expected = np.where(n > 0, n, np.maximum(0, end-first))
    seen = np.zeros((len(a), a.shape[1]+1), dtype=np.int32)
    np.cumsum(known, axis=1, out=seen[:,1:])
    left = np.maximum(0, end-expected).astype(np.int32)
    return seen[:,1:] - _gather(seen, left), expected


class _DecimalChecks:
    """Resolve ambiguous comparisons from the observations of one batch."""

    def __init__(self, inputs, values, definitions, drawdowns, compute):
        self.inputs = inputs
        self.shape = inputs["C"].shape
        self.values = values
        self.definitions = definitions
        self.drawdowns = drawdowns
        self.compute = compute
        # Bound both caches to this batch, including overlapping averages.
        self.number = lru_cache(maxsize=8192)(_decimal)
        self.exact = lru_cache(maxsize=2048)(self._exact)

    def close(self):
        # Break callbacks and the cached bound method even on an invalid rule.
        self.exact.cache_clear()
        del self.compute, self.exact

    def _at(self, node, row, col):
        value = self.compute(node)
        # Comparisons of constants produce zero-dimensional arrays. Convert
        # them to scalars before looking up the cached decimal observation.
        return float(value) if np.ndim(value) == 0 else value[row, col]

    def _exact(self, node, row, col):
        """Recompute an ambiguous expression from the original decimal observations."""
        if isinstance(node, str) and node in self.definitions:
            return self.exact(self.definitions[node], row, col)
        if isinstance(node, tuple):
            op, *args = node
            if op in ARITHMETIC:
                a, b = (self.exact(arg, row, col) for arg in args)
                return ARITHMETIC[op](a, b) if op != "/" or b else _decimal(self._at(node, row, col))
            if op in ("neg", "pos"):
                return self.exact(args[0], row, col) * (-1 if op == "neg" else 1)
            if op == "REF":
                return self.exact(args[0], row, col-int(self._at(args[1], row, col)))
            if op == "IF":
                return self.exact(args[1 if self._at(args[0], row, col) else 2], row, col)
            if op == "MA":
                n = int(self.compute(args[1]))
                start = col+1-n
                if args[0] in self.inputs:
                    return sum(map(self.number, self.inputs[args[0]][row,start:col+1])) / n
                return sum(self.exact(args[0], row, i) for i in range(start, col+1)) / n
            if op in ("HHV", "LLV") and self.derived(args[0]):
                n = int(self.compute(args[1]))
                start = max(0, col+1-n) if n else 0
                window = np.broadcast_to(self.compute(args[0]), self.shape)[row, start:col+1]
                candidates = np.flatnonzero(_near(window, self._at(node, row, col)))
                choose = max if op == "HHV" else min
                return choose(self.exact(args[0], row, start+i) for i in candidates)
            if op == "MDD":
                loss, peak, trough = self.drawdowns[tuple(args)]
                if loss[row,col] == 0:
                    return Decimal(0)
                h = self.exact(args[0], row, col-int(peak[row,col]))
                l = self.exact(args[1], row, col-int(trough[row,col]))
                return _decline(h, l) if h > 0 and l > 0 else Decimal("NaN")
        return self.number(self._at(node, row, col))

    def derived(self, node):
        if isinstance(node, str) and node in self.definitions:
            return self.derived(self.definitions[node])
        if not isinstance(node, tuple):
            return False
        if node[0] in ("IF", "REF", "neg", "pos", "HHV", "LLV"):
            return any(self.derived(arg) for arg in node[1:])
        return node[0] in ARITHMETIC or node[0] in ("MA", "MDD")

    def compare(self, op, args, a, b):
        for side, mean in enumerate(args):
            if (isinstance(mean, tuple) and mean[0] == "MA" and mean[1] in self.inputs
                    and args[1-side] == ("REF", mean, 1.)):
                # Adjacent equal-length averages share n-1 terms. Compare the
                # exact incoming and expired observations, preserving warm-up.
                n = int(self.compute(mean[2]))
                source = self.values[mean[1]]
                current, expired = source[:, n:], source[:, :-n]
                x, y = (expired, current) if side else (current, expired)
                result = np.full(self.shape, np.nan)
                valid = np.isfinite(a[:, n:]) & np.isfinite(b[:, n:])
                result[:, n:] = np.where(valid, COMPARE[op](x, y), np.nan)
                return result
        value = binary(op, a, b)
        if not any(self.derived(arg) for arg in args):
            return value
        near = np.isfinite(value) & _near(a, b)
        if not np.any(near):
            return value

        def decide(row, col):
            left, right = (self.exact(arg, row, col) for arg in args)
            if not left.is_finite() or not right.is_finite():
                return np.nan
            return float(COMPARE[op](left, right))

        if np.ndim(value) == 0:
            return decide(0, 0)
        for row, col in zip(*np.nonzero(near)):
            value[row,col] = decide(row, col)
        return value


def _trace(flags, node, op, args, result, mask, compute, *, expanding=False):
    """Propagate a dependency through exactly the bars consumed by this operation."""
    deps = [flags.get(arg) for arg in args]
    if not (expanding and op == "COUNT") and all(d is None for d in deps):
        return flags.get(node)
    a = deps[0]
    if op == "IF":
        condition = compute(args[0])
        used = np.where(condition != 0, deps[1] if deps[1] is not None else False,
                        deps[2] if deps[2] is not None else False)
        if a is not None:
            used |= a
    elif op == "REF":
        used = reference(a, compute(args[1])) == 1 if a is not None else np.zeros(mask.shape, bool)
        if deps[1] is not None:
            used |= deps[1]
    elif op in ("MA", "HHV", "LLV", "COUNT", "EVERY", "HHVBARS", "LLVBARS", *DRAW_DOWN):
        span = compute(args[-1])
        used = np.zeros(mask.shape, bool)
        if expanding and op == "COUNT":
            used |= np.asarray(span) <= 0
        for dependency in deps[:-1]:
            if dependency is not None:
                used |= count_series(dependency, span, False) > 0
        if deps[-1] is not None:
            used |= deps[-1]
    else:
        used = np.logical_or.reduce([d for d in deps if d is not None])
    used = used & ~mask
    if expanding:
        used &= np.isfinite(result)
    elif op in ("AND", "OR"):
        # False AND unknown, or true OR unknown, is independently settled.
        used &= np.isnan(result)
    if used.any():
        flags[node] = used
        return used


def evaluate(rules, inputs, external, *, cumulative=None, pending=None, affected=None, strict=False,
             coverage=None, held=None):
    """Evaluate a batch and return the final observation of every assignment.

    Missing history stays unavailable, including a missing EXTDATA_USER value in
    an IF condition. Intermediate time series live only for this batch.
    """
    shape = inputs["C"].shape
    if len(shape) != 2 or not all(shape):
        raise RuleError("日线必须为非空二维数组")
    mask = np.isnan(inputs["C"])
    if held is not None:
        # Explicitly dated missing inputs are inside the listed history.
        # They retain REF offsets and carry disputes through nested windows.
        mask[held] = False
    values = dict(inputs)
    cache = {}
    drawdowns = {}
    cumulative_at = {}
    disputed = dict(pending or {})
    definitions = {r.name: r.tree for r in rules if r.name}
    external_names = set()
    for field in inputs.keys() & disputed.keys():
        values[field] = np.where(disputed[field], np.nan, inputs[field])

    def series(v):
        # Even constants and external values have no bars before listing.
        # Keep the period argument itself scalar for fixed-window functions.
        return np.where(mask, np.nan, np.broadcast_to(v, shape))

    def compute(node):
        if isinstance(node, float):
            return node
        if isinstance(node, str):
            if node not in values:
                raise RuleError(f"缺少输入 {node}")
            return values[node]
        if node in cache:
            return cache[node]
        op, *args = node
        if op == "EXTDATA_USER":
            v = external.get(int(args[0]), np.nan)
        elif op in ("pos", "neg"):
            v = compute(args[0])
            if op == "neg":
                v = -v
        else:
            a, b = compute(args[0]), compute(args[1])
            if op in COMPARE:
                v = checks.compare(op, args, a, b)
            elif op in LEVEL:
                v = binary(op, a, b)
                if (op in ("+", "-") and (op != "-" or args[0] != args[1])
                        and any(checks.derived(arg) for arg in args)):
                    # A cancelled sum can feed a divisor, a period or the
                    # positive-price test in MDD before any comparison runs.
                    near = np.isfinite(v) & ((a != 0) | (b != 0)) & _near(a, -b if op == "+" else b)
                    if np.ndim(v) == 0:
                        if near:
                            v = float(checks.exact(node, 0, 0))
                    else:
                        for row, col in zip(*np.nonzero(near)):
                            v[row,col] = float(checks.exact(node, row, col))
            elif op == "IF":
                v = np.where(np.isnan(a), np.nan, np.where(a != 0, b, compute(args[2])))
            elif op == "REF":
                v = reference(series(a), b)
            elif op in DRAW_DOWN:
                key = tuple(args)
                if key not in drawdowns:
                    drawdowns[key] = rolling_drawdown(series(a), series(b), compute(args[2]))
                v = drawdowns[key][DRAW_DOWN.index(op)]
            elif op in ("MA", "HHV", "LLV"):
                observed = series(a)
                v = moving(observed, b, op)
                if op == "MA" and args[0] not in inputs and np.any(observed < 0):
                    # Signed indicators can cancel inside an average, including
                    # when used directly as an IF or COUNT condition.
                    peak = np.fmax.reduce(observed, axis=1, initial=0.)
                    trough = np.fmin.reduce(observed, axis=1, initial=0.)
                    tolerance = ROUND_OFF * np.maximum(peak, -trough)
                    near = ((peak > 0) & (trough < 0))[:, None] & (np.abs(v) <= tolerance[:, None])
                    if near.any():
                        v = v.copy()
                        for row, col in zip(*np.nonzero(near)):
                            v[row,col] = float(checks.exact(node, row, col))
            elif op in ("COUNT", "EVERY"):
                v = count_series(series(a), b, op == "EVERY")
            elif op in ("HHVBARS", "LLVBARS"):
                resolve = None
                if checks.derived(args[0]):
                    resolve = lru_cache(maxsize=2048)(lambda row, col: checks.exact(args[0], row, col))
                v = extreme_bars(series(a), b, op == "HHVBARS", resolve=resolve)
            else:
                raise RuleError(f"不支持 {op}")
            if strict and op in ("COUNT", "HHV", "LLV", "HHVBARS", "LLVBARS"):
                seen, required = _coverage(series(a), b, mask, uses_external(args[0], external_names))
                v = np.where(seen == required, v, np.nan)
                if coverage is not None:
                    for row in np.flatnonzero(seen[:, -1] < required[:, -1]):
                        coverage[row] = f"{op} 窗口有效观测 {seen[row,-1]}/{int(required[row,-1])}"
        if np.ndim(v) != 0 and op not in ("EXTDATA_USER",):
            v = np.where(mask, np.nan, v)
        if disputed:
            used = _trace(disputed, node, op, args, v, mask, compute)
            if used is not None:
                # COUNT and extrema normally skip absent values. A quarantined
                # observation is different: the result of that window is unknown.
                v = np.where(used, np.nan, v)
        if cumulative is not None:
            _trace(cumulative_at, node, op, args, v, mask, compute, expanding=True)
        cache[node] = v
        return v

    checks = _DecimalChecks(inputs, values, definitions, drawdowns, compute)
    latest = {}
    try:
        with localcontext() as precision, np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            # The smallest binary32 values need over 100 decimal digits.
            precision.prec = 160
            for rule in rules:
                v = compute(rule.tree)
                if not rule.name:
                    v = truth(v)
                values[rule.name] = v
                if strict and uses_external(rule.tree, external_names):
                    external_names.add(rule.name)
                if rule.tree in cumulative_at:
                    used = cumulative_at[rule.name] = cumulative_at[rule.tree]
                    cumulative[:] |= used[:, -1]
                if rule.tree in disputed:
                    used = disputed[rule.name] = disputed[rule.tree]
                    if affected is not None and (strict or not rule.name):
                        affected[:] |= used[:, -1]
                latest[rule.name] = np.where(mask[:, -1], np.nan, np.broadcast_to(v, shape)[:, -1])
                if rule.name and isinstance(rule.tree, tuple) and rule.tree[0] in ("MA", "MDD"):
                    for row in np.flatnonzero(np.isfinite(latest[rule.name])):
                        latest[rule.name][row] = float(checks.exact(rule.tree, row, shape[1]-1))
        return latest
    finally:
        # Recursive closures otherwise retain all matrices until cyclic GC.
        # Outputs above are independent one-column copies, even on early exit.
        checks.close()
        compute = None
