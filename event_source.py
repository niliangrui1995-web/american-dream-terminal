"""Read the two supplier tables without promoting an unreadable release.

Keep the source bytes intact. A row that can be attributed to one symbol and
day can be isolated. Without both coordinates we cannot tell what it affects.
"""
import hashlib
from collections import defaultdict
from datetime import date
from functools import lru_cache
from math import isfinite

import duckdb

EVENT_FILES = ("stock_split_events", "stock_dividend_events")


@lru_cache(maxsize=16384)
def _day(value):
    if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
        raise ValueError("公司行动日期无效")
    return value


def _value(kind, raw):
    if kind == "cash":
        # Zero and negative amounts already have a dated, per-issue check
        # against the actual price and any issuer-confirmed correction.
        amount = float(raw)
        if isfinite(amount):
            return amount
    else:
        x, y = map(float, raw.split(":"))
        if all(isfinite(v) and v > 0 for v in (x, y, y / x, x / y)):
            return y / x
    raise ValueError("公司行动数值无效")


def _identities(paths, hashes):
    files = []
    for key in EVENT_FILES:
        path = paths[key]
        digest = hashes.get(key)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("公司行动文件与清单不一致")
        files.append((path, digest))
    return tuple(files)


def _read(files, *, market_history):
    splits, cash, rejected = defaultdict(dict), defaultdict(dict), {}
    with duckdb.connect(config={"threads": 2}) as db:
        for (path, digest), table, kind, column in zip(
                files, (splits, cash), ("split", "cash"), ("split_factor", "amount"), strict=True):
            try:
                rows = db.execute(f"SELECT symbol,report_date,{column} FROM read_parquet(?) "
                                  "ORDER BY 1,2", [str(path)]).fetchall()
            except duckdb.Error as exc:
                raise ValueError("公司行动文件无法读取或缺少所需字段") from exc
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("核验期间公司行动文件发生变化")
            # The supplier sends two full US histories. No events for a
            # symbol or session is normal, an empty entire history is not.
            if market_history and not rows:
                raise ValueError("全市场公司行动历史文件为空")
            prior = None
            for symbol, stamp, raw in rows:
                if not isinstance(symbol, str) or not symbol or symbol.strip() != symbol:
                    raise ValueError("公司行动缺少可定位的证券代码")
                day = _day(str(stamp))
                if prior == (symbol, day):
                    # Neither adding identical payments nor choosing one of
                    # two ratios is justified by a repeated source record.
                    table[symbol].pop(day, None)
                    rejected[symbol, day, kind] = "duplicate"
                    continue
                prior = symbol, day
                try:
                    value = _value(kind, raw)
                except (ArithmeticError, AttributeError, TypeError, ValueError):
                    rejected[symbol, day, kind] = "invalid"
                    continue
                if kind != "split" or value != 1:
                    table[symbol][day] = value
    return splits, cash, tuple((*key, reason) for key, reason in sorted(rejected.items()))


@lru_cache(maxsize=4)
def _validated(files, market_history):
    # Only the small receipt is cached, never mutable data or a failed parse.
    return _read(files, market_history=market_history)[2]


def validate_pair(paths, hashes, *, market_history=False):
    """Return deterministic row rejections only after reading both files."""
    return [list(r) for r in _validated(_identities(paths, hashes), market_history)]


def read_pair(paths, info):
    """Replay row isolation only if it agrees exactly with the installed receipt."""
    files = _identities(paths, info.get("hashes", {}))
    splits, cash, rejected = _read(files, market_history="files" in info)
    if [list(r) for r in rejected] != info.get("rejectedEvents", []):
        if any(r[3] == "duplicate" for r in rejected):
            raise ValueError("同类公司行动重复，缺少匹配的隔离记录")
        raise ValueError("公司行动数值与隔离记录不一致")
    return splits, cash, rejected
