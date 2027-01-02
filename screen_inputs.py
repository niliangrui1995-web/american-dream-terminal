"""Shared snapshot boundaries and reproducible input manifest for both screen and audit."""
from bisect import bisect_left
from contextlib import ExitStack
from datetime import datetime
from functools import lru_cache
import hashlib
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from corporate_actions import ledger_files
import close_review
from close_review import retained_print
import daily_store as store
import late_print
import market_cap
from screen_pool import MIN_LISTING_YEARS, MIN_MARKET_CAP_USD
from market_sessions import sessions
import point_in_time as history
from price_basis import held_days
from screen_data import HOME, closing_reference, market_close, read_closing_archive, save_json
import security_master as identities
import session_evidence
import volume_review

INPUT = store.ROOT / "data" / "美股日线.parquet"
PERIODS = {1: 120, 2: 250, 3: 50}
SCHEMA = 11
FIELDS = {"o": 1, "h": 2, "l": 4, "c": 8, "v": 16}
RANK_FIELDS = {n: 1 << (4+channel) for channel, n in PERIODS.items()}
ENDPOINT = FIELDS["c"] | FIELDS["v"]
ALL_FIELDS = sum(FIELDS.values())


def adjusted_prices(prices, factors):
    """Quote comparisons use 15 significant digits after a binary adjustment.

    A computed split product can contain an extra binary digit (10.05 × 0.1
    becomes 1.0050000000000001). Never round an unadjusted quote, a literal
    cutoff, a share count or an intermediate formula to this precision.
    """
    changed = factors != 1
    result = prices * factors
    if changed.any():
        values = result[changed]
        scale = 10. ** np.clip(14 - np.floor(np.log10(values)), -290, 290)
        result[changed] = np.rint(values * scale) / scale
    return result


def stock_day(snapshot):
    return max(t["last"] for t in snapshot.items.values() if t["id"].startswith("s:"))


def check_cutoff(snapshot):
    day = stock_day(snapshot)
    if getattr(snapshot, "directory_day", "") not in ("", day):
        raise ValueError("交易所目录与选股交易日不一致，等待同日快照")
    if getattr(snapshot, "issue_stamp", 0) != identities.stamp(snapshot.dbfile):
        raise ValueError("证券身份已更新，等待重新载入")
    if snapshot.dbfile.is_file():
        with store.connect(snapshot.dbfile) as db:
            if db.execute("SELECT coalesce(max(seq),0) FROM bars").fetchone()[0] != snapshot.version:
                raise ValueError("增量日线版本已变化，等待新一轮计算")
            if store.volume_version(db) != getattr(snapshot, "volume_revision", 0):
                raise ValueError("成交量证据已变化，等待新一轮计算")


def current_prints(snapshot, day, entries, receipts):
    """An older restored market batch cannot withdraw a newer observation."""
    fresh = market_cap.screen_closes(snapshot, day)
    captured = getattr(fresh, "captured", None)
    if not fresh or captured is None:
        return {}, None
    fresh = close_review.current_observations(
        fresh, captured, entries or {}, receipts or {}, lambda k: snapshot.items.get(k, {}).get("securityId"))
    return fresh, captured


def gap_volumes(snapshot, root, day, missing, secondary):
    """Explain unresolved gaps without using a close as a substitute for a daily bar."""
    if not missing or not secondary or getattr(snapshot, "directory_day", "") != day:
        return {}
    keys = {"s:" + s for s in missing} & secondary.keys()
    observations = session_evidence.dated_prints(root, day, snapshot.issues, keys)
    result = {}
    for key, record in observations.items():
        a, b = record["volume"], secondary[key][1]
        if type(b) is int and a > 0 and b > 0 and a != b:
            result[key[2:]] = {"tencent": a, "nasdaq": b}
    return result


def save_late(root, day, review, entries, previous):
    """Persist only objections the daily updater has not already recorded."""
    for key, price_volume in review.get("nasdaqDisputes", {}).items():
        record = entries.get(key)
        receipt = review.get("screenReceipts", {}).get(key)
        known = review.get("sourceFields", {}).get(key, {}).get("nasdaq", ())
        if (record and receipt and receipt["captured"] >= record["captured"]
                and record["securityId"] == receipt["securityId"] == review.get("conflictIds", {}).get(key)
                and set(record) - {"securityId", "captured"} <= set(known)
                and all(record[f][1] == price_volume[i] for i, f in enumerate("cv") if f in record)):
            del entries[key]
    if not entries and not previous:
        return {}
    proof = dict(day=day, entries=entries, digest=close_review.evidence_digest([day, entries]))
    if previous != proof:
        save_json(close_review.late_path(root, day), proof)
    return proof


def _prior_late(root, day):
    folder = close_review.late_path(root, day).parent
    if folder.is_dir():
        yield from (p for p in sorted(folder.glob("????-??-??.json")) if p.stem < day)


@lru_cache(maxsize=4096)
def _late_digest(path, content_hash):
    # Cache only the canonical checksum, never a whole market batch.
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != content_hash:
        raise ValueError(path.stem + " 补充收盘证据已变化，等待重新核验")
    return close_review.evidence_digest(close_review.read_late(path, raw=raw))


def _dated_reviews(snapshot, day, acknowledgements, *, prior_days=None):
    """Keep only unresolved evidence for the same issue. Pre-ID records use the dated directory."""
    if not snapshot.dbfile.is_file():
        return
    with ExitStack() as stack:
        db = stack.enter_context(store.connect(snapshot.dbfile))
        directory = None
        path = identities.path_for(snapshot.dbfile)

        def relevant(when, key, sid, current):
            nonlocal directory
            if not sid and path.is_file():
                if directory is None:
                    directory = stack.enter_context(store.connect(path))
                row = directory.execute("SELECT sid FROM observations WHERE day=? AND ticker=?",
                                        (when, key)).fetchone()
                sid = row[0] if row else None
            return not sid or sid == current

        for name, raw in db.execute("""SELECT name,value FROM metadata
                WHERE name >= 'close:' AND name < ? ORDER BY name""", ("close:"+day,)):
            when, review = name[6:], json.loads(raw)
            if "cta" in review and review["cta"].get("day") != when:
                raise ValueError("CTA 日结证据日期与历史交易日不符")
            acknowledgements[when] = review.get("screenReceipts", {})
            prior = close_review.prior_only(review, items=snapshot.items)
            conflicts = review.get("conflicts", {})
            zeros = review.get("zeroPending", {})
            for key, reason in sorted(close_review.conflicts(review, items=snapshot.items).items()):
                item = snapshot.items.get(key)
                if not item or when < item.get("issueStart", ""):
                    continue
                # A first bar can arrive after a confirmed trading day.
                if when < item.get("first", "") and key not in prior:
                    continue
                if prior_days is not None and key in prior:
                    prior_days.setdefault(key, set()).add(when)
                current = history.sid_of(item)
                # Each source carries its own issuer binding. Only infer legacy
                # fields from the original reason, before combining the masks.
                flags = (ALL_FIELDS ^ FIELDS["v"]) if key in prior else 0
                if key in conflicts and relevant(when, key, review.get("conflictIds", {}).get(key), current):
                    fields = review.get("conflictFields", {}).get(key)
                    if not fields:
                        fields = [k for k, label in zip("ohlcv", ("开盘价", "最高价", "最低价", "收盘价", "成交量"))
                                  if label in conflicts[key]]
                    flags |= sum(FIELDS[k] for k in set(fields) if k in FIELDS) or ALL_FIELDS
                # A disputed zero can change whether this was a trading bar at all.
                zero = zeros.get(key)
                sid = zero.get("securityId") if isinstance(zero, dict) else None
                if key in zeros and relevant(when, key, sid, current):
                    flags = ALL_FIELDS
                if flags:
                    yield when, key, current, flags, reason


def _prior_quotes(root, day):
    folder = root / "closing_quotes"
    if folder.is_dir():
        for path in sorted(folder.glob("????-??-??.json")):
            if path.stem < day:
                yield path


def _evidence_signature(snapshot, root, day):
    quotes = [(p.stem, store.file_hash(p)) for p in _prior_quotes(root, day)]
    receipts = None
    corrections = []
    if snapshot.dbfile.is_file():
        with store.connect(snapshot.dbfile) as db:
            db.execute("BEGIN")
            corrections = late_print.signature(db, snapshot, day)
            if getattr(snapshot, "directory_day", "") == day:
                receipts = (session_evidence.empty_receipts(db, day),
                            sorted(session_evidence.confirmed(db, day, snapshot.issues)))
                candidates = set(receipts[0]).union(receipts[1])
                if candidates:
                    objections = session_evidence.retained_trades(db, day, snapshot.issues, candidates)
                    objections.update(session_evidence.quantity_objections(db, day, snapshot.issues, candidates))
                    if objections:
                        receipts += (("positive", sorted(objections)),)
                # Only listings still awaiting their first bar require the
                # stronger proof for recording the remaining members' ranks.
                unbound = {k for k in receipts[1] if k not in snapshot.items}
                if unbound:
                    unbound -= session_evidence.confirmed(db, day, snapshot.issues, strict=True)
                    if unbound:
                        receipts += (("legacyHalts", sorted(unbound)),)
    acknowledgements = {}
    reviews = list(_dated_reviews(snapshot, day, acknowledgements))
    late = [(p.stem, _late_digest(p, store.file_hash(p)), close_review.evidence_digest(acknowledgements.get(p.stem, {})))
            for p in _prior_late(root, day)]
    inputs = [reviews, quotes, receipts, late]
    if corrections:
        inputs.append(close_review.evidence_digest(corrections))
    return history.checksum(inputs)


def disputed_inputs(snapshot, root, pool, dates, x, t, cuts, *, prior_days=None):
    """One field mask per bar, computed on unadjusted, identity-bound observations.

    Never remove a disputed bar and shift REF offsets. A rank depends on two
    close/volume endpoints, not on every price between those endpoints.
    """
    flags = np.zeros(len(t), dtype=np.uint8)
    positions = {d: i for i, d in enumerate(dates)}
    slots = {symbol: i for i, symbol in enumerate(pool)}

    def locate(symbol, when):
        slot = slots.get(symbol)
        if slot is None or when not in positions:
            return None
        lo, hi = cuts[slot:slot+2]
        target = positions[when]
        index = bisect_left(t, target, lo, hi)
        return index if index < hi and t[index] == target else None

    baseline = getattr(snapshot, "baseline", {}).get("s")
    for key in market_cap.base_volume_batch(snapshot)[1]:
        index = locate(key[2:], baseline)
        if index is not None:
            flags[index] |= FIELDS["v"]
    # A positive tape volume can accompany a previous session's last sale.
    # Retain the bar and volume, but never evaluate today's OHLC from that sale.
    if prior_days is None:
        prior_days = {}
    current = close_review.current(snapshot, dates[-1])
    for key in close_review.prior_only(current, items=snapshot.items):
        prior_days.setdefault(key, set()).add(dates[-1])
    # Today's archive is written by the screen after the snapshot is loaded.
    # Reserve its own position when a second consecutive trade has no bar.
    # The quote is evidence of a trade, never a replacement OHLC or volume.
    if getattr(snapshot, "directory_day", "") == dates[-1]:
        missing = {item["id"] for item in pool.values() if item["last"] < dates[-1]}
        if missing:
            trades = session_evidence.dated_prints(root, dates[-1], getattr(snapshot, "issues", {}), missing)
            for key, record in trades.items():
                if record["volume"] > 0 and record["securityId"] == history.sid_of(pool[key[2:]]):
                    prior_days.setdefault(key, set()).add(dates[-1])
    acknowledgements = {}
    for when, key, _, mask, _ in _dated_reviews(snapshot, dates[-1], acknowledgements, prior_days=prior_days):
        index = locate(key[2:], when)
        if index is not None:
            flags[index] |= mask

    def block_ranks(start, end, anchor):
        for n, field in RANK_FIELDS.items():
            target = anchor + n
            i = bisect_left(t, target, start, end)
            if i < end and t[i] == target:
                flags[i] |= field

    # A missing source row still invalidates archived ranks whose N-session
    # anchor is this date. Only the snapshot's dated, same-issue evidence can
    # reserve a non-CTA position. An absent quote alone is not a traded day.
    for symbol, item in pool.items():
        key = item["id"]
        if held := held_days(item):
            prior_days.setdefault(key, set()).update(
                d for d in held if item.get("issueStart", "") <= d <= dates[-1])
        for when in prior_days.get(key, ()):
            if when not in positions:
                continue
            index = locate(symbol, when)
            if index is None:
                slot = slots[symbol]
                block_ranks(cuts[slot], cuts[slot+1], positions[when])
            elif when in item.get("missingTradeDays", ()):
                raise ValueError(f"{symbol} {when} 已有日线，等待重新载入行情")
            else:
                flags[index] |= (ALL_FIELDS ^ FIELDS["v"]) if x["v"][index] else ALL_FIELDS
    for path in _prior_late(root, dates[-1]):
        when = path.stem
        if when not in positions:
            continue
        entries = close_review.late_entries(close_review.read_late(path), when, acknowledgements.get(when, {}))
        for key in entries:
            item = pool.get(key[2:])
            if not item or when < item.get("issueStart", ""):
                continue
            index = locate(key[2:], when)
            if index is None:
                continue
            c, v = x["c"][index], x["v"][index]
            ref = retained_print(entries, key, history.sid_of(item), c, v)
            fields = close_review.nasdaq_fields(c, v, ref)
            if fields:
                flags[index] |= ALL_FIELDS if not v else sum(FIELDS[f] for f in fields)
    for path in _prior_quotes(root, dates[-1]):
        when = path.stem
        if when not in positions:
            continue
        quotes = volume_review.confirmed_quotes(snapshot, when, read_closing_archive(path))
        for symbol, record in quotes.items():
            item = pool.get(symbol)
            if (not item or not isinstance(record, dict) or record.get("securityId") != history.sid_of(item)
                    or when < item.get("issueStart", "")):
                continue
            index = locate(symbol, when)
            if index is None:
                continue
            c, v = x["c"][index], x["v"][index]
            if ((record.get("price") != float(c) or record.get("volume") != float(v))
                    and closing_reference(record, when)):
                flags[index] |= quote_conflicts(record, c, v, when)
    # A zero contradicted by any positive print might be an entire missing
    # trading day. Preserve its slot so REF cannot skip across the dispute.
    flags[(x["v"] == 0) & ((flags & FIELDS["v"]) != 0)] |= ALL_FIELDS
    for index in np.flatnonzero(flags & ENDPOINT):
        flags[index] |= sum(RANK_FIELDS.values())
        block_ranks(index, cuts[x["slot"][index]+1], t[index])
    return flags


def screen_identity(snapshot, root=HOME, source=INPUT):
    day = stock_day(snapshot)
    if hasattr(snapshot, "prior_dates"):
        cutoff = min(snapshot.asof, snapshot.directory_day or "")
        prior = close_review.prior_dates(snapshot.dbfile, snapshot.issues, cutoff)
        if prior != snapshot.prior_dates or any(
                item.get("priorCloseDays", []) != prior.get(key, []) for key, item in snapshot.items.items()):
            raise ValueError("CTA 仅前收证据已变化，等待重新载入行情")
    if hasattr(snapshot, "missing_trade_dates"):
        missing = snapshot._missing_trade_dates()
        if missing != snapshot.missing_trade_dates or any(
                item.get("missingTradeDays", []) != missing.get(key, []) for key, item in snapshot.items.items()):
            raise ValueError("历史成交缺口证据已变化，等待重新载入行情")
    caps = market_cap.cache_path(snapshot, day)
    files = [source, root / "strategy.tdx", root / "strategy.json", root / "closing_quotes" / (day + ".json"),
             root / "sources" / "funds.csv", *ledger_files(root), caps,
             caps.with_name("source.json"), caps.with_name("base-source.json")]
    files.append(market_cap.backup_path(snapshot, day))
    base_day = getattr(snapshot, "baseline", {}).get("s")
    if base_day and base_day != day:
        files.append(market_cap.cache_path(snapshot, base_day))
    files += [Path(__file__).with_name(n + ".py") for n in (
        "screener", "screen_inputs", "screen_pool", "daily_store", "tdx_engine", "listing_history", "corporate_actions", "screen_data", "market_cap",
        "tencent_caps", "daily_sources", "market_symbols", "event_source",
        "security_master", "listing_continuity", "price_basis", "point_in_time", "close_review", "volume_review", "closing_proof",
        "late_print", "market_late", "verify_screen", "universe",
        "market_sessions", "session_evidence", "cta_review", "cta_summary", "screen_publication", "screen_review",
        "zero_review", "strategy_modes",
        "quote_identity", "verify_rules")]
    # Reuse code and base-file digests by file identity, never by mtime alone.
    # Always read editable rules and current market evidence afresh.
    data = [(f.name, store.file_hash(f) if f.suffix in (".parquet", ".py")
             else hashlib.sha256(f.read_bytes()).hexdigest())
            for f in files if f.is_file()]
    key = (SCHEMA, MIN_MARKET_CAP_USD, MIN_LISTING_YEARS, day, snapshot.version, getattr(snapshot, "issue_stamp", 0),
           getattr(snapshot, "directory_day", ""), getattr(snapshot, "volume_revision", 0),
         history.signature(root, day, minimum=MIN_MARKET_CAP_USD), close_review.inputs(close_review.current(snapshot, day)),
         _evidence_signature(snapshot, root, day), data)
    if getattr(snapshot, "prior_revision", ""):
        key += (snapshot.prior_revision,)
    # A screen can add evidence for today. Keep the other inputs frozen
    # across that atomic write instead of accepting a new market generation.
    path = close_review.late_path(root, day)
    return hashlib.sha256(str(key).encode()).hexdigest(), close_review.read_late(path) if path.is_file() else {}


def fingerprint(snapshot, root=HOME, source=INPUT):
    return close_review.evidence_digest(screen_identity(snapshot, root, source))


def market_rows(snapshot, pool, source=INPUT):
    """Read one consistent snapshot, excluding pre-listing bars and future SQLite rows."""
    if not pool:
        # A missing cap batch is a pending screen, never a full-market fallback.
        return {k: np.empty(0, np.int32 if k in ("slot", "d") else float)
                for k in ("slot", "d", *FIELDS)}
    lookup = pd.DataFrame(dict(symbol=list(pool), slot=np.arange(len(pool), dtype=np.int32),
                               start_et=[v["first"] for v in pool.values()]))
    extra = []
    if snapshot.dbfile.is_file() and snapshot.version:
        with store.connect(snapshot.dbfile) as updates:
            table = store.snapshot_bars(updates, snapshot)
            extra = [tuple(row) for row in updates.execute(
                f"SELECT substr(ticker,3),day,open,high,low,close,volume FROM {table} "
                "WHERE ticker LIKE 's:%' AND seq<=?", (snapshot.version,))]
    with duckdb.connect(config={"threads": 4, "memory_limit": "1300MB"}) as db:
        store.base_view(db, source, getattr(snapshot, "repaired", ()))
        db.register("pool", lookup)
        db.execute("CREATE TEMP TABLE extra(symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE,"
                   "low DOUBLE, close DOUBLE, volume DOUBLE)")
        if extra:
            additions = pd.DataFrame(extra, columns=["symbol", "day", "o", "h", "l", "c", "v"])
            db.register("additions", additions)
            db.execute("INSERT INTO extra SELECT * FROM additions")
        found = db.execute("""
            WITH bars AS (SELECT symbol,date_et,open,high,low,close,volume FROM daily_base
                          UNION ALL SELECT * FROM extra)
            SELECT slot, (date_et-DATE '1970-01-01')::INTEGER AS d,
                   open AS o,high AS h,low AS l,close AS c,volume AS v
            FROM bars JOIN pool USING(symbol)
            WHERE date_et >= CAST(start_et AS DATE)
            ORDER BY slot,date_et
        """).fetchnumpy()
    if not len(found["d"]):
        raise ValueError("没有可用的股票日线")
    # Overlay the same verified share counts as the chart before calculating
    # volume indicators. Match the actual base bar, not the latest row by slot.
    corrections = market_cap.base_volumes(snapshot)
    if corrections:
        keys = [v["id"] for v in pool.values()]
        for pos in np.flatnonzero(found["d"] == np.datetime64(snapshot.baseline["s"], "D").astype(int)):
            entry = corrections.get(keys[found["slot"][pos]])
            if entry and entry[1] == found["c"][pos] and entry[2] == found["v"][pos]:
                found["v"][pos] = entry[3]
    return found


def validate_rows(x, count):
    if (any(np.ma.is_masked(a) or not np.isfinite(a).all() for a in x.values())
            or np.any(x["l"] <= 0) or np.any(x["v"] < 0)
            or np.any(x["l"] > np.minimum(x["o"], x["c"]))
            or np.any(x["h"] < np.maximum(x["o"], x["c"]))):
        raise ValueError("日线字段无效，已停止计算")
    if np.any((np.diff(x["d"]) <= 0) & (np.diff(x["slot"]) == 0)):
        raise ValueError("同一代码存在重复或乱序日期")
    cuts = np.r_[0, np.cumsum(np.bincount(x["slot"], minlength=count))]
    if np.any(np.diff(cuts) <= 0):
        raise ValueError("目录和日线不一致")
    return cuts


def calendar_index(dates, day):
    if not len(dates):
        return np.array([day], dtype=object), np.empty(0, np.int32)
    lo = str(np.datetime64(int(dates.min()), "D"))
    days = np.array([d for d, _ in sessions(lo, int(day[:4])) if lo <= d <= day], dtype=object)
    code = days.astype("datetime64[D]").astype(np.int32)
    positions = np.searchsorted(code, dates).astype(np.int32)
    if positions.max() >= len(code) or not np.array_equal(code[positions], dates):
        raise ValueError("发现非交易日或错误日期")
    return days, positions


def quote_conflicts(record, price, vol, day):
    """Only an independent print from the same close can invalidate a bar."""
    if not record or record.get("asof") != day:
        return 0
    stamp = record.get("time")
    if stamp or record.get("source") == "tencent_us":
        try:
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return 0
        if when.date().isoformat() != day or stamp < market_close(day):
            return 0
    fields = 0
    if (type(record.get("price")) not in (float, int) or not np.isfinite(record["price"])
            or record["price"] <= 0 or close_review.price_conflict(price, record["price"])):
        fields |= FIELDS["c"]
    if (type(record.get("volume")) not in (int, float) or not np.isfinite(record["volume"])
            or record["volume"] < 0 or close_review.volume_conflict(vol, record["volume"])):
        fields |= FIELDS["v"]
    return fields


def quality(record, price, vol, day):
    fields = quote_conflicts(record, price, vol, day)
    return "两源收盘价不符" if fields & FIELDS["c"] else "两源成交量不符" if fields else ""
