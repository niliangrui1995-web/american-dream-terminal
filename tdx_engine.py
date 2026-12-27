"""A small, non-executable subset of daily Tongdaxin expressions.

Series are float64 arrays of shape (securities, bars), newest on the right.
True / false / unavailable are 1, 0 and NaN. No evaluation of Python source.
"""
from dataclasses import dataclass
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


def compile_rules(text):
    """Compile assignments followed by one expression. Reject unsupported syntax."""
    if len(text) > 65536:
        raise RuleError("规则文件超过 64 KiB")
    text = re.sub(r"\{[^{}]*\}", " ", text.lstrip("\ufeff")).replace("\\", "")
    lines = [s.strip() for s in text.split(";") if s.strip()]
    if not 1 <= len(lines) <= 160:
        raise RuleError("需要 1 至 160 条表达式")
    known = set(INPUTS)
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
            tree = parser.expression()
            if parser.peek():
                raise RuleError("多余内容 " + parser.peek())
            rules.append(Rule(name, " ".join(line.split()), tree))
            known.add(name)
        except RuleError as exc:
            raise RuleError(f"第 {i} 项 · {exc}") from exc
    return rules


def truth(a):
    return np.where(np.isnan(a), np.nan, np.not_equal(a, 0).astype(float))


def binary(op, a, b):
    if op in ("AND", "OR"):
        x, y = truth(a), truth(b)
        # An available true branch settles OR, an available false settles AND.
        if op == "OR":
            return np.where((x == 1) | (y == 1), 1., np.maximum(x, y))
        return np.where((x == 0) | (y == 0), 0., np.minimum(x, y))
    if op in ("+", "-", "*", "/"):
        result = {"+": np.add, "-": np.subtract, "*": np.multiply, "/": np.divide}[op](a, b)
        return np.where(np.isfinite(result), result, np.nan)
    cmp = {"=": np.equal, "<>": np.not_equal, ">": np.greater, ">=": np.greater_equal,
           "<": np.less, "<=": np.less_equal}[op]
    return np.where(np.isnan(a) | np.isnan(b), np.nan, cmp(a, b).astype(float))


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


def reference(a, offset):
    k, valid = _period(offset, a.shape)
    pos = np.arange(a.shape[1], dtype=np.int32) - k
    return np.where(valid & (pos >= 0), _gather(a, np.maximum(0, pos)), np.nan)


def count_series(a, span, every):
    """Variable lookback. COUNT(x, 0) counts from the first available value."""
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
        affected = np.flatnonzero(peak > 1e6 * floor)
        if affected.size:
            result = result.copy()
        for row in affected:
            spans = np.lib.stride_tricks.sliding_window_view(a[row], n)
            result[row, n-1:] = spans.mean(axis=1)
    return result


def extreme_bars(a, span, high):
    """Rolling arg-extrema using overlapping power-of-two blocks. Ties use the latest bar."""
    n, valid = _period(span, a.shape)
    end = np.arange(a.shape[1], dtype=np.int32)
    width = np.where(n == 0, end + 1, np.minimum(n, end + 1))
    left = end + 1 - width
    price = np.where(np.isnan(a), -np.inf, a if high else -a)
    pos = np.broadcast_to(end, a.shape).copy()
    best = np.empty_like(pos)
    size = 1
    limit = int(width.max())
    # Each price / pos pair holds the best value and index in the block ending here.
    while size <= limit:
        use = (width >= size) & (width < size * 2)
        if np.any(use):
            other = np.minimum(left + size - 1, end)
            choose = _gather(price, other) > price
            np.copyto(best, np.where(choose, _gather(pos, other), pos), where=use)
        if 2 * size > limit:
            break
        take_left = price[:, :-size] > price[:, size:]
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
    bars = np.broadcast_to(np.arange(shape[1], dtype=np.int32), shape)
    valid = np.isfinite(high) & np.isfinite(low) & (high >= low) & (low > 0)
    # Each block holds indices of its highest and lowest prices, then its
    # worst drawdown and the two indices that actually produced that loss.
    single = (bars, bars, np.where(valid, 0., np.nan), bars, bars)

    def join(left, right):
        # Sliding blocks are adjacent and disjoint. A peak/trough pair is
        # entirely in one block or runs from the left high to the right low.
        a = shape[1] - left[0].shape[1] + 1
        b = shape[1] - right[0].shape[1] + 1
        lh, ll, ld, lp, lt = (x[:, :-b] for x in left)
        rh, rl, rd, rp, rt = (x[:, a:] for x in right)
        peak, trough = _gather(high, lh), _gather(low, rl)
        cross = (peak - trough) / peak
        loss = np.maximum(np.maximum(ld, rd), cross)
        # Use the latest pair on ties. NaNs invalidate the whole window.
        take_right = rd == loss
        take_cross = cross == loss
        return (np.where(peak > _gather(high, rh), lh, rh),
                np.where(_gather(low, ll) < trough, ll, rl),
                loss, np.where(take_right, rp, np.where(take_cross, lh, lp)),
                np.where(take_right, rt, np.where(take_cross, rl, lt)))

    # Build the exact window in O(log n) vectorized joins, without making
    # a (securities x history x window) copy or looking outside the window.
    block = single
    for digit in bin(n)[3:]:
        block = join(block, block)
        if digit == "1":
            block = join(block, single)
    _, _, loss, peak, trough = block
    end = bars[:, n-1:]
    def pad(values):
        result = np.full(shape, np.nan)
        result[:, n-1:] = np.where(np.isfinite(loss), values, np.nan)
        return result
    return pad(loss), pad(end - peak), pad(end - trough)


def evaluate(rules, inputs, external, *, cumulative=None):
    """Evaluate a batch and return the final observation of every assignment.

    Missing history stays unavailable, including a missing EXTDATA_USER value in
    an IF condition. Intermediate time series live only for this batch.
    """
    shape = inputs["C"].shape
    if len(shape) != 2 or not all(shape):
        raise RuleError("日线必须为非空二维数组")
    mask = np.isnan(inputs["C"])
    values = dict(inputs)
    cache = {}
    drawdowns = {}
    cumulative_at = {}

    def series(v):
        # Even constants and external values have no bars before listing.
        # Keep the period argument itself scalar for fixed-window functions.
        return np.where(mask, np.nan, np.broadcast_to(v, shape))

    def trace_count(node, op, args, result):
        """Trace only bars that consume a COUNT from the start of history."""
        if cumulative is None:
            return
        deps = [cumulative_at.get(arg) for arg in args]
        if op != "COUNT" and all(d is None for d in deps):
            return
        a = deps[0]
        if op == "IF":
            condition = compute(args[0])
            used = np.where(condition != 0, deps[1] if deps[1] is not None else False,
                            deps[2] if deps[2] is not None else False)
            if a is not None:
                used |= a
        elif op == "REF":
            used = reference(a, compute(args[1])) == 1 if a is not None else np.zeros(shape, bool)
            if deps[1] is not None:
                used |= deps[1]
        elif op in ("MA", "HHV", "LLV", "COUNT", "EVERY", "HHVBARS", "LLVBARS", *DRAW_DOWN):
            span = compute(args[-1])
            used = np.zeros(shape, bool)
            if op == "COUNT":
                used |= np.asarray(span) <= 0
            for flags in deps[:-1]:
                if flags is not None:
                    used |= count_series(flags, span, False) > 0
            if deps[-1] is not None:
                used |= deps[-1]
        else:
            used = np.logical_or.reduce([d for d in deps if d is not None])
        used = used & ~mask & np.isfinite(result)
        if used.any():
            cumulative_at[node] = used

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
            if op in LEVEL:
                v = binary(op, a, b)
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
                v = moving(series(a), b, op)
            elif op in ("COUNT", "EVERY"):
                v = count_series(series(a), b, op == "EVERY")
            elif op in ("HHVBARS", "LLVBARS"):
                v = extreme_bars(series(a), b, op == "HHVBARS")
            else:
                raise RuleError(f"不支持 {op}")
        if np.ndim(v) != 0 and op not in ("EXTDATA_USER",):
            v = np.where(mask, np.nan, v)
        trace_count(node, op, args, v)
        cache[node] = v
        return v

    latest = {}
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        for rule in rules:
            v = compute(rule.tree)
            if not rule.name:
                v = truth(v)
            values[rule.name] = v
            if rule.tree in cumulative_at:
                used = cumulative_at[rule.name] = cumulative_at[rule.tree]
                cumulative[:] |= used[:, -1]
            latest[rule.name] = np.where(mask[:, -1], np.nan, np.broadcast_to(v, shape)[:, -1])
    return latest
