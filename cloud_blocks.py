"""Build display snapshots without exporting the underlying price database."""
from __future__ import annotations

import collections
from functools import cached_property
import gzip
import hashlib
import heapq
import itertools
import json
import re
import struct
import sys
import zlib
from pathlib import Path

import duckdb

import daily_store as store
import quote_feed
from market_paths import WEB
from market_snapshot import encode
import security_master as identities

HISTORY_PARTS = 256
RECENT_PARTS = 16
BLOCK_LIMIT = 4 * 1024 * 1024
TAPE = ("i:SPX", "i:IXIC", "i:DJI", "i:NDX", "i:VIX")
SITE = (
    "app.css", "app.js", "chart.js", "company-names.local.json", "dream.ico",
    "dream.svg", "icons.js", "index.html", "names.js", "quotes.js",
    "screen.css", "screen.js", "watchlist.js", "sessions.js", "intraday.js", "intraday.css", "valuation.js",
    "clocks.js", "zone-map.js", "timezones.json", "profile.js", "market-sync.js", "updates.js",
    "review.js", "review.css", "live.js",
)


class Block(bytes):
    """An immutable frame owns its checksum only for its lifetime in the upload queue."""

    @cached_property
    def checksum(self):
        return hashlib.sha256(self).hexdigest()


def digest(data):
    if type(data) is Block:
        return data.checksum
    return hashlib.sha256(data).hexdigest()


def builder_revision():
    """Also cover direct runs outside the Git launcher and same-second commits."""
    root = Path(__file__).resolve().parent
    return digest(encode([
        (name, digest((root / (name + ".py")).read_bytes()))
        for name in ("cloud_blocks", "cloud_ledger", "market_paths", "market_snapshot", "intraday", "quote_feed", "market_sessions",
                     "daily_store", "daily_sources", "market_symbols", "volume_review", "closing_proof", "late_print",
                     "market_late", "close_review", "screen_data", "listing_history",
                     "security_master", "listing_continuity", "price_basis", "corporate_actions", "event_source", "universe")
    ]))


def pack(data):
    return gzip.compress(data, compresslevel=5, mtime=0)


def bucket(key, count):
    """Same stable partition as the edge. It is never used as a security check."""
    if not re.fullmatch(r"[si]:[A-Z0-9.$_^-]{1,25}", key):
        raise ValueError("不支持的证券代码")
    n = 0
    for c in key:
        n = (n * 31 + ord(c)) % count
    return n


def frame(items):
    """A block contains independently addressable, length-delimited resources."""
    offsets, body = {}, bytearray()
    for name, payload in sorted(items.items()):
        if not payload:
            raise ValueError("空的显示数据")
        offsets[name] = [len(body), len(payload)]
        body.extend(payload)
    head = encode(offsets)
    blob = struct.pack(">I", len(head)) + head + body
    if len(blob) > BLOCK_LIMIT or len(head) > 128 * 1024:
        raise ValueError("数据分块超出上限")
    return Block(blob)


def extract(blob, name):
    if not 4 <= len(blob) <= BLOCK_LIMIT:
        raise ValueError("显示数据长度无效")
    size, = struct.unpack(">I", blob[:4])
    if size > 128 * 1024 or 4 + size > len(blob):
        raise ValueError("显示数据索引无效")
    start, length = json.loads(blob[4:4 + size])[name]
    if type(start) is not int or type(length) is not int or start < 0 or length <= 0:
        raise ValueError("显示数据位置无效")
    start += 4 + size
    if start + length > len(blob):
        raise ValueError("显示数据不完整")
    return blob[start:start + length]


def history_keys(snapshot):
    # New listings without a Parquet history don't invalidate old history blocks.
    stamps = {}
    for prefix, (path, _) in snapshot.files.items():
        stamps[prefix] = store.file_hash(path)
    spans = [[] for _ in range(HISTORY_PARTS)]
    for key, item in sorted(snapshot.original.items()):
        spans[bucket(key, HISTORY_PARTS)].append([key, item["first"], item["last"], item["count"]])
    # Two corrected interior candles may have the same count and first/last dates.
    for key, day in sorted(getattr(snapshot, "repaired", ())):
        spans[bucket(key, HISTORY_PARTS)].append(["repair", key, day])
    return [digest(encode(["us-day-1", stamps, part])) for part in spans]


def _base_rows(snapshot, kind, wanted=None):
    path, flag = snapshot.files[kind]
    where, params = "", []
    if wanted is not None:
        names = sorted(k[2:] for k in wanted if k.startswith(kind + ":") and k in snapshot.original)
        if not names:
            return
        where, params = "WHERE symbol IN (SELECT unnest(?))", [names]
    with duckdb.connect(config={"threads": 2, "memory_limit": "640MB"}) as db:
        store.base_view(db, path, getattr(snapshot, "repaired", ()) if kind == "s" else ())
        query = db.execute(
            f"""SELECT symbol, date_et::VARCHAR, open, high, low, close, volume, source, {flag}
                FROM daily_base {where} ORDER BY symbol, date_et""", params)
        records = itertools.chain.from_iterable(iter(lambda: query.fetchmany(15000), []))
        for symbol, group in itertools.groupby(records, key=lambda row: row[0]):
            key = kind + ":" + symbol
            if key in snapshot.original:
                floor = snapshot.items[key]["first"]
                yield key, [row[1:] for row in group if row[1] >= floor]


def _recent_rows(snapshot, wanted=None):
    if snapshot.version and snapshot.dbfile.is_file():
        where, params = "", [snapshot.version]
        if wanted is not None:
            where = "AND ticker IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(wanted)))
        with store.connect(snapshot.dbfile) as db:
            table = store.snapshot_bars(db, snapshot)
            query = db.execute(f"""SELECT ticker, day, open, high, low, close, volume, source
                                   FROM {table} WHERE seq<=? {where} ORDER BY ticker, day""", params)
            for key, group in itertools.groupby(query, key=lambda row: row[0]):
                if key not in snapshot.items:
                    continue
                floor = snapshot.items[key]["first"]
                if key.startswith("s:"):
                    floor = max(floor, identities.effective_start(key, snapshot.issues))
                yield key, [(*r[1:], key.startswith("s:") and r[6] == 0) for r in group if r[1] >= floor]


def histories(snapshot, *, wanted=None):
    """Merge the two ordered cursors with the terminal's existing identity filters."""
    seen = set()
    subset = {"wanted": wanted} if wanted is not None else {}
    base = itertools.chain(_base_rows(snapshot, "i", **subset), _base_rows(snapshot, "s", **subset))
    ordered = heapq.merge(((k, 0, v) for k, v in base),
                          ((k, 1, v) for k, v in _recent_rows(snapshot, **subset)))
    for key, group in itertools.groupby(ordered, key=lambda row: row[0]):
        if key in seen:
            raise ValueError("证券代码排序异常")
        seen.add(key)
        portions = {ind: rows for _, ind, rows in group}
        old, new = portions.get(0, []), portions.get(1, [])
        meta = snapshot.items[key]
        rows = old + new
        if (not rows or len(rows) != meta["count"] or rows[0][0] != meta["first"]
                or rows[-1][0] != meta["last"] or any(a[0] >= b[0] for a, b in zip(rows, rows[1:]))):
            raise ValueError(f"{key} 的日线与证券目录不一致")
        yield key, old, new
    if seen != (snapshot.items.keys() if wanted is None else wanted):
        raise ValueError("缺少证券或指数的日线")


def _increments(snapshot):
    """Include instruments without incremental rows, retaining only their keys."""
    unseen = set(snapshot.items)
    for key, extra in _recent_rows(snapshot):
        unseen.remove(key)
        yield key, extra
    for key in sorted(unseen):
        yield key, []


def _publication_rows(snapshot, baseline, marks, cache):
    """Stream the incremental cursor first. Fetch full histories only for misses."""
    if not cache or not cache.before or len(baseline) == HISTORY_PARTS:
        yield from ((k, old, extra, None) for k, old, extra in histories(snapshot))
        return

    pending = set(snapshot.items)
    for key, extra in _increments(snapshot):
        index = bucket(key, HISTORY_PARTS)
        original = snapshot.original.get(key)
        if index in baseline or not original:
            continue
        item = snapshot.items[key]
        if (original["first"] != item["first"] or original["count"] + len(extra) != item["count"]
                or (extra[-1][0] if extra else original["last"]) != item["last"]
                or (extra and original["last"] >= extra[0][0])
                or any(a[0] >= b[0] for a, b in zip(extra, extra[1:]))):
            continue
        ledger = None
        if key.startswith("s:"):
            ledger = cache.reuse(key, marks[index], extra)
            if ledger is None:
                continue
        pending.remove(key)
        yield key, None, extra, ledger
    if pending:
        yield from ((k, old, extra, None) for k, old, extra in histories(snapshot, wanted=pending))


class _RebuildRequired(Exception):
    """A signal-only change could not be proven. Nothing has been uploaded yet."""


def signal_changes(snapshot, pricing, marks, cache, signals, state):
    """Return only changed directory frames, or None to rebuild the regular market."""
    try:
        if not cache.can_reuse(state, HISTORY_PARTS, RECENT_PARTS):
            raise _RebuildRequired
        return list(market_blocks(snapshot, pricing, marks, marks=marks, cache=cache,
                                  signals=signals, _reuse=state["active"]))
    except _RebuildRequired:
        # Discard any probes, including a readable but inconsistent cached ledger.
        cache.before.clear()
        cache.after.clear()
        cache.next_index = None
        return None


def market_blocks(snapshot, pricing, old_keys=(), *, marks=None, check=None, cache=None, signals=None,
                  _reuse=None):
    """Only rebuild history buckets whose sources or identity boundaries changed."""
    if marks is None:
        marks = history_keys(snapshot)
    baseline = {i: {} for i, mark in enumerate(marks) if i >= len(old_keys) or old_keys[i] != mark}
    recent = collections.defaultdict(dict)
    quarters = collections.defaultdict(dict)
    inputs = {}
    reviews = [dict() for _ in range(RECENT_PARTS)]
    # Audits always receive complete rows directly from the original sources.
    if check is not None:
        cache = None
    basis = pricing.publication_basis() if pricing is not None else None
    if basis and cache and cache.book is not basis[1]:
        raise ValueError("复权缓存与本轮公司行动清单不一致")
    for key, old, extra, ledger in _publication_rows(snapshot, baseline, marks, cache):
        index = bucket(key, HISTORY_PARTS)
        if old and index in baseline:
            # The edge prepends these unrounded JSON rows when serving /api/bars.
            baseline[index][key] = pack(encode(old)[1:-1])
        partition = bucket(key, RECENT_PARTS)
        dest = recent[partition]
        parts = {period: encode(list(group))[1:-1] for period, group in itertools.groupby(extra, key=_quarter)}
        for period, raw in parts.items():
            target = quarters[period, partition]
            if _reuse is None:
                target[key] = pack(raw)
        header = dict(id=key, securityId=snapshot.items[key].get("securityId"),
                      base=snapshot.original[key]["count"] if old is None else len(old), segments=list(parts))
        if quote_feed.eligible(snapshot.items[key]):
            header["intraday"] = True
        dest["r:" + key] = encode(header)
        base_ledger = b""
        if key.startswith("s:"):
            local = ledger
            if old is not None:
                ledger = pricing.ledger(snapshot, key, rows=old + extra, publication=basis)
                # The global version belongs to the atomic manifest. A correction
                # to one symbol must not invalidate all other action blocks.
                local = {k: v for k, v in ledger.items()
                         if k not in ("version", "revision", "identityRevision", "through")}
                if cache:
                    cache.remember(key, marks[index], extra, (extra or old)[-1], local)
            # Attach only this issue's dated signals, outside the reusable
            # corporate-action cache and the immutable daily price buckets.
            points = signals.get(header["securityId"]) if signals else None
            base_ledger = encode(local)
            if points:
                reviews[partition][key] = points
            raw = encode(dict(local, reviewSignals=points)) if points else base_ledger
            dest["a:" + key] = pack(raw) if _reuse is None else raw
        if cache:
            # Fingerprint the exact pre-compression bytes, independent of cache-hit order.
            # JSON escapes embedded NULs, so the component boundaries are unambiguous.
            inputs[key] = digest(b"\0".join((dest["r:" + key], *parts.values(), base_ledger)))
        if check:
            check(key, old, extra, ledger)
    if basis:
        generation, book = pricing.publication_basis()
        if generation != basis[0] or book is not basis[1]:
            raise ValueError("发布期间公司行动清单发生变化")
    if len(recent) != RECENT_PARTS:
        raise ValueError("缺少必要的行情分块")
    if cache:
        cache.next_index = dict(
            inputs=digest(encode([sys.version, zlib.ZLIB_RUNTIME_VERSION, marks, sorted(inputs.items())])),
            signals=[digest(encode(sorted(group.items()))) for group in reviews])
    if _reuse is not None:
        if (cache.next_index["inputs"] != cache.index.get("inputs")
                or {f"q{p}-{i}" for p, i in quarters} != {k for k in _reuse if k.startswith("q")}):
            raise _RebuildRequired
    for index, values in baseline.items():
        yield f"h{index}", frame(values), marks[index]
    # A completed period is immutable until its data or identity boundary
    # changes. Bind the exact content of each referenced block to its directory.
    links = collections.defaultdict(dict)
    for period, index in sorted(quarters):
        if _reuse is not None:
            links[index][period] = _reuse[f"q{period}-{index}"]
            continue
        body = frame(quarters.pop((period, index)))
        links[index][period] = body.checksum
        yield f"q{period}-{index}", body, ""
    for index, values in recent.items():
        if _reuse is not None:
            if cache.next_index["signals"][index] == cache.index["signals"][index]:
                continue
            for name in values:
                if name.startswith("a:"):
                    values[name] = pack(values[name])
        values["@parts"] = encode(links[index])
        yield f"d{index}", frame(values), ""


def _quarter(row):
    day = row[0]
    return day[:4] + str((int(day[5:7]) - 1) // 3 + 1)


def site_block(directory=WEB):
    result = {}
    for name in SITE:
        path = Path(directory) / name
        if name == "company-names.local.json" and not path.exists():
            # Keep the same site manifest when the optional translation file is missing.
            content = b'{"format":1,"entries":{}}'
        else:
            content = path.read_bytes()
        if name == "index.html":
            content = content.replace(b"<html ", b"<html data-published ", 1)
        result[name] = pack(content)
    return frame(result)
