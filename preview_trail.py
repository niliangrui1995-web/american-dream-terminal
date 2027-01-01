"""Rebuild only the unadjusted sessions between a frozen publication and today's preview."""
from collections import Counter
from decimal import Decimal
import hashlib
from itertools import chain
from json import loads
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import duckdb

import close_review
import cta_review
from daily_sources import market_file, market_rows
import daily_store as store
import market_cap
from market_sessions import DELAY, session_close
from screen_data import valid_print
from screen_inputs import quality
import security_master as ids
import session_evidence
import volume_review


_STOCK = ("tencent_close", "tencent", "marketparquet", "market_history", "cta_nyse")
_INDEX = ("cnyes", "cboe", "benjaminpo", "tencent")


class Inputs:
    """One preview's original observations. Never share a verdict or a mutable projection."""

    def __init__(self, snapshot, db=None):
        self.snapshot = snapshot
        self._identity = ids.stamp(snapshot.dbfile)
        self._revision = db.execute("PRAGMA data_version").fetchone()[0] if db else None
        self._directories = {}
        self._files = {}
        self._digests = {}
        self._market_versions = {}
        self._changed = False
        self._missing = set()
        self._reviews = {}
        self.anchors = {}

    def directory(self, day):
        if day not in self._directories:
            self._directories[day] = ids.directory(self.snapshot.dbfile, day, exact=True)
        return self._directories[day]

    def review(self, day, db=None):
        if day not in self._reviews:
            self._reviews[day] = (close_review.read(db, day) if db is not None
                                  else close_review.current(self.snapshot, day))
        return self._reviews[day]

    def available(self, path):
        if path.is_file():
            return True
        self._missing.add(path)
        return False

    def _original(self, path):
        # Bind the digest to the actual bytes parsed, never to a separate open.
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if self._digests.setdefault(path, digest) != digest:
            # A failed parse can be retried, but not with another edition.
            self._changed = True
        return raw

    def batch(self, path):
        """Freeze live and retained provider files, including an absent proposal."""
        if path not in self._files:
            self._files[path] = self._original(path) if self.available(path) else None
        return self._files[path]

    def remembered(self, path, raw):
        """A successful write by this preview advances its own retained copy."""
        self._missing.discard(path)
        self._files[path] = raw
        self._digests[path] = hashlib.sha256(raw).hexdigest()

    def market(self, path, day):
        key = path, day
        if key not in self._files:
            # DuckDB opens the file itself. Check its identity and change
            # clock across the read, including replacement followed by restore.
            identity = store.file_identity(path)
            if identity is None:
                with TemporaryDirectory() as folder:
                    copy = Path(folder) / path.name
                    copy.write_bytes(self._original(path))
                    rows = market_rows(copy, day)
            else:
                self._market_versions.setdefault(path, identity)
                self._digests.setdefault(path, store.file_hash(path))
                rows = market_rows(path, day)
            # A failed read remains retryable by an independent comparison.
            self._files[key] = rows
        return self._files[key]

    def late(self, root, day, receipts):
        path = close_review.late_path(root, day)
        if not self.available(path):
            return {}
        if path not in self._files:
            self._files[path] = close_review.read_late(path, raw=self._original(path))
        return close_review.late_entries(self._files[path], day, receipts)

    def quotes(self, root, day):
        path = root / "closing_quotes" / (day + ".json")
        if not self.available(path):
            return {}
        if path not in self._files:
            self._files[path] = loads(self._original(path))
        return self._files[path]

    def stable(self, db):
        # A directory change needs a new snapshot. A rolled evidence file or
        # a new SQLite commit can be re-read against the same frozen snapshot.
        if self._identity != ids.stamp(self.snapshot.dbfile):
            raise ValueError("预览期间证券目录发生变化")
        try:
            return (not self._changed and self._revision == db.execute("PRAGMA data_version").fetchone()[0]
                    and not any(path.is_file() for path in self._missing)
                    and all(store.file_identity(path) == identity for path, identity in self._market_versions.items())
                    and all(store.file_hash(path) == digest for path, digest in self._digests.items()))
        except OSError:
            return False


def price_objection(record, sid, close):
    """A different listing or two positive share counts do not dispute a closing price."""
    if not isinstance(record, dict):
        return True
    if record.get("securityId") and record["securityId"] != sid:
        return False
    try:
        if "c" in record and record["c"][1] != close:
            return True
        return ("v" in record and not record["v"][1] > 0) or not ("v" in record or "c" in record)
    except (KeyError, IndexError, TypeError):
        return True


def settled(receipt, close, volume):
    """Retain a previously cleared comparison when the provider file rotates."""
    if not isinstance(receipt, dict):
        return False
    stamp = receipt.get("captured")
    return (type(stamp) in (float, int) and isfinite(stamp) and stamp > 0
            and any(receipt.get("quote") == close_review.evidence_digest((float(close), v))
                    for v in (int(volume), int(volume) + 1)))


def _volume_price(review, key, sid, cutoff):
    """Return only the disputed observation's exact price, never its share count."""
    if (not sid or key in cta_review.WI or review.get("conflictIds", {}).get(key) != sid
            or review.get("conflictFields", {}).get(key) != ["v"]
            or review.get("sourceFields", {}).get(key) not in ({"nasdaq": ["v"]},
                                                              {"nasdaq": ["v"], "market": ["v"]})):
        return None
    dispute = review.get("nasdaqDisputes", {}).get(key)
    if (not isinstance(dispute, list) or len(dispute) != 2
            or not store.bar_number(dispute[0]) or dispute[0] <= 0
            or type(dispute[1]) is not int or not 0 < dispute[1] < 2**53):
        return None
    receipts = review.get("screenReceipts", {})
    if key in receipts:
        proof = receipts[key]
        stamp = proof.get("captured") if isinstance(proof, dict) else None
        if (type(stamp) not in (int, float) or not 0 < stamp <= cutoff
                or proof.get("securityId") != sid or proof.get("quote") != close_review.evidence_digest(dispute)):
            return None
    return dispute[0]


def tape_agrees(review, day, key, sid, price):
    """A dated CTA sale can refute a close even after a missing bar arrives."""
    try:
        tape = review.get("cta", {})
        if tape.get("day") != day:
            return True
        sale = tape.get("regular", {}).get(key)
        if sale is None or sale.get("securityId") != sid:
            return True
        size = Decimal(str(sale["volume"]))
        return size.is_finite() and size > 0 and Decimal(str(sale["close"])) == Decimal(str(price))
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return False


def _edition(db, snapshot, root, day, cutoff, *, base=False, price_only=False, market=None, frozen_prices=None,
             directory=None, inputs=None):
    inputs = inputs or Inputs(snapshot)
    dated, book = inputs.directory(day) if directory is None else directory
    if dated != day or not book:
        raise ValueError(day + " 缺少当日证券目录")
    review = inputs.review(day, db)
    if not base or "checked" in review:
        checked = review.get("checked")
        if type(checked) is not int or not (session_close(day) + DELAY).timestamp() <= checked <= cutoff:
            raise ValueError(day + " 历史核验时间不符")
    if not base:
        seq = review.get("seq")
        # Historical days no longer run review_day. A later append for one
        # symbol neither certifies itself nor invalidates all its neighbors.
        if (type(review.get("step")) is not int or review["step"] not in range(1, 5)
                or type(seq) is not int or not 0 <= seq <= snapshot.version
                or seq and not db.execute("SELECT 1 FROM bars WHERE seq=? AND day=? AND ticker LIKE 's:%'",
                                          (seq, day)).fetchone()):
            raise ValueError(day + " 缺少可核对的历史收盘记录")
    # A malformed per-issue receipt cannot clear a hold or affect other keys.
    veto = set(close_review.conflicts(dict(review, cta={}), items=snapshot.items)) | set(review.get("empty", ()))
    if price_only or frozen_prices is not None:
        for key in veto - set(review.get("empty", ())) - close_review.zero_pending(review, items=snapshot.items):
            if frozen_prices is not None:
                price = _volume_price(review, key, snapshot.items.get(key, {}).get("securityId"), cutoff)
                if price is not None:
                    # The frozen bar must independently reproduce this price.
                    # Retain all separate holds, including late objections below.
                    frozen_prices[key] = price
                    veto.discard(key)
                continue
            fields = review.get("conflictFields", {}).get(key)
            if isinstance(fields, list) and fields and all(f in ("o", "h", "l", "v") for f in fields):
                dispute = review.get("nasdaqDisputes", {}).get(key)
                # The separate market-price comparison must still reproduce
                # the saved Tencent value by exact decimal rounding.
                current = snapshot.items.get(key, {}).get("prev")
                exact = market[key].close if market and key in market else current
                if dispute is None or (isinstance(dispute, list) and len(dispute) == 2
                                       and dispute[0] in (current, exact)
                                       and type(dispute[1]) is int and dispute[1] > 0):
                    veto.discard(key)

    def block(observations):
        veto.update(k for k, v in observations.items() if not isinstance(v, dict) or not v.get("securityId")
                    or v["securityId"] == snapshot.items.get(k, {}).get("securityId"))

    block(review.get("cta", {}).get("previous", {}))
    path = close_review.late_path(root, day)
    if inputs.available(path):
        receipts = review.get("screenReceipts", {})
        valid = {k: r for k, r in receipts.items() if isinstance(r, dict)}
        veto.update(receipts.keys() - valid.keys())
        entries = inputs.late(root, day, valid)
        if price_only:
            for key, record in entries.items():
                item = snapshot.items.get(key, {})
                if price_objection(record, item.get("securityId"), item.get("prev")):
                    veto.add(key)
        else:
            block(entries)
    return book, review, veto


def _agrees(quotes, day, key, sid, price, volume, *, price_only=False):
    if key[2:] not in quotes:
        return True
    quote = quotes[key[2:]]
    try:
        if price_only and key not in cta_review.WI and isinstance(quote, dict):
            if "securityId" in quote:
                owner = quote["securityId"]
                if not isinstance(owner, str) or not owner.strip() or owner != owner.strip():
                    return False
                if owner != sid:
                    return True
            return valid_print(quote, day) and quote["volume"] > 0 and quote["price"] == price
        return (valid_print(quote, day) and quote.get("securityId") == sid
                and not quality(quote, price, volume, day)
                and (key not in cta_review.WI or
                     quote["volume"] == volume and abs(quote["price"] - price) <= .0101))
    except (TypeError, ValueError, OverflowError):
        return False


def _installed(snapshot, day):
    # The chart uses exact Nasdaq shares only for a matching rounded base row.
    records = market_cap.daily_observations(snapshot, day)
    if day == snapshot.baseline.get("s"):
        for key, (sid, price, raw, exact) in market_cap.base_volumes(snapshot).items():
            if records.get(key) == (price, raw, "ayush") and snapshot.items[key].get("securityId") == sid:
                records[key] = price, exact, "ayush"
    return records


def _anchors(db, snapshot, before, days, rows, root, cutoff, *, inputs, price_only=False, history=None,
             frozen_prices=None):
    day, version = days[0], before["version"]
    book, review, veto = _edition(db, snapshot, root, day, cutoff, base=True, price_only=price_only,
                                  frozen_prices=frozen_prices, inputs=inputs)
    if history:
        history.observe(day, book)
    revision = before.get("volumeRevision", before.get("update", {}).get("volumeRevision", 0))
    current = getattr(snapshot, "volume_revision", 0)
    if type(revision) is not int or not 0 <= revision <= current:
        raise ValueError("正式行情的成交量核验版本不符")
    frozen = SimpleNamespace(dbfile=snapshot.dbfile, version=version, volume_revision=revision,
                             issues=book, items=snapshot.items)
    quotes = _quotes(db, frozen, root, day, veto, inputs=inputs)
    receipts = review.get("screenReceipts", {}) if price_only else {}
    # New observations must belong to the preview window. An amendment to
    # the published part of this symbol cannot be spliced into its old chart.
    veto.update(r[0] for r in db.execute("SELECT DISTINCT ticker FROM bars WHERE seq>? AND seq<=? AND day<=?",
                                        (version, snapshot.version, day)))
    if current > revision:
        # A verified amendment can also change an older bar without a new seq.
        observed = store.snapshot_bars(db, snapshot)
        amendments = db.execute(f"""
            SELECT b.ticker FROM volume_proofs v JOIN bars raw ON raw.seq=v.seq
            JOIN {observed} b ON b.seq=v.seq AND b.volume<>raw.volume
            WHERE v.revision>? AND v.revision<=? AND b.day<=? AND b.seq<=?""",
                                (revision, current, day, version))
        veto.update(r[0] for r in amendments)
    table = store.snapshot_bars(db, frozen)
    saved = {r[0]: store.DailyBar(*r) for r in db.execute(
        f"SELECT ticker,day,open,high,low,close,volume,source FROM {table} WHERE day=? AND seq<=?", (day, version))}
    disputed = ((frozen_prices or {}).keys() & rows.keys() & saved.keys()) - veto
    market = {k for k in disputed if "market" in review["sourceFields"][k]}
    references = _references(snapshot, day, book, market, inputs)
    base = None
    prices = {}
    earlier = history.headers if history else {}
    for key in chain(rows, earlier):
        item = snapshot.items.get(key)
        if (not item or key in veto or item.get("identityIssue") or item["first"] > day
                or not store.valid_identity(key, day)):
            continue
        sid = item.get("securityId")
        stock = key.startswith("s:")
        row = rows.get(key)
        if key not in earlier:
            if (not isinstance(row, list) or len(row) != 10 or type(row[2]) is not int or item["last"] != days[-1]
                    or row[:4] != [sid, item["first"], item["count"] - 1, item["prev"]]
                    or row[2] < len(days) - 1 or row[7] != item["close"]):
                continue
        elif key in cta_review.WI:
            continue
        end = days[-2] if key in earlier else days[-1]
        if stock:
            if (not sid or key not in snapshot.issues or ids.blocked(book, key, day) or book[key].sid != sid
                    or ids.blocked(snapshot.issues, key, days[-1]) or snapshot.issues[key].sid != sid
                    or not ids.same_market(book[key], snapshot.issues[key], day)
                    or item.get("exchange") != ids.EXCHANGES[snapshot.issues[key].exchange_code]
                    or any(day <= d <= end for f in ("priorCloseDays", "missingTradeDays")
                           for d in item.get(f, ()))):
                continue
        elif not key.startswith("i:") or item.get("category") != "index" or sid:
            continue
        bar = saved.get(key)
        if frozen_prices and key in frozen_prices:
            # Only the prior price links the first new candle to its frozen
            # chart. Never use this exception to supply a candle or shares.
            if (not stock or not row or not bar or not bar.valid() or bar.close != frozen_prices[key]
                    or bar.source not in _STOCK or bar.source == "cta_nyse"
                    or not 0 < bar.volume < 2**53 or int(bar.volume) != bar.volume
                    or not _agrees(quotes, day, key, sid, bar.close, bar.volume, price_only=True)):
                continue
            if key in market:
                ref = references.get(key)
                if (not ref or bar.source not in ("tencent", "tencent_close") or ref.close != bar.close
                        or not 0 < ref.volume < 2**53 or int(ref.volume) != ref.volume
                        or close_review.differing_fields((bar.open, bar.high, bar.low, bar.close, bar.volume),
                                                         ref) != ["v"]):
                    continue
        original = snapshot.original.get(key, {})
        receipt = receipts.get(key)
        check = key in receipts and (not isinstance(receipt, dict) or not receipt.get("securityId")
                                     or receipt["securityId"] == sid)
        if bar:
            if (not bar.valid() or stock and not bar.volume or original.get("last", "") >= day):
                continue
            if stock and not _agrees(quotes, day, key, sid, bar.close, bar.volume, price_only=price_only):
                continue
            if stock and check and not settled(receipt, bar.close, bar.volume):
                continue
            if key in cta_review.WI or bar.source == "cta_nyse":
                if (not stock or bar.source != "cta_nyse" or not row or row[-1] != "cta_nyse"
                        or review.get("step") not in (3, 4)
                        or not cta_review.confirmed_when_issued(review.get("cta"), day, key, book[key],
                                                               shares=bar.volume)):
                    continue
            prices[key] = bar.close
        elif original.get("last") == day and key not in cta_review.WI:
            # The immutable Parquet close may be a zero-volume placeholder.
            # base_trades is the positive tail before SQLite appends.
            if stock:
                trades = snapshot.base_trades.get(key)
                if not trades or trades[-1][:2] != (day, original["close"]):
                    continue
                if key[2:] in quotes or check:
                    # Only an installed-file anchor needs the dated volume lookup.
                    if base is None:
                        base = _installed(snapshot, day)
                    record = base.get(key)
                    if (not record or record[0] != original["close"] or not record[1]
                            or check and not settled(receipt, record[0], record[1])
                            or not _agrees(quotes, day, key, sid, record[0], record[1], price_only=price_only)):
                        continue
            prices[key] = original["close"]
    return prices


def _references(snapshot, day, book, keys, inputs):
    if not keys:
        return {}
    aliases = Counter(k[2:].replace("$", ".") for k in book)
    unique = [k for k in keys if aliases[k[2:].replace("$", ".")] == 1]
    path = snapshot.dbfile.parent / "incoming" / (day + ".parquet")
    try:
        if not inputs.available(path):
            return {}
        return {r.ticker: r for r in market_file(path, day, unique, read=inputs.market)}
    except (OSError, ValueError, duckdb.Error):
        return {}


def _corroborated(bar, quote, ref):
    # A Tencent daily record and its own closing print are not independent.
    if quote and (quote["price"] != bar.close or quote["volume"] != bar.volume):
        return False
    if ref:
        if (bar.open, bar.high, bar.low, bar.close, bar.volume) != (
                ref.open, ref.high, ref.low, ref.close, ref.volume):
            return False
        if ref.source != bar.source:
            return True
    return quote is not None and bar.source in ("market_history", "marketparquet")


def _quotes(db, snapshot, root, day, veto, *, inputs=None):
    quotes = (inputs or Inputs(snapshot)).quotes(root, day)
    if not isinstance(quotes, dict):
        raise ValueError(day + " 历史收盘凭据格式错误")
    # Corrections may remove rows. Each version needs its own projection.
    quotes = quotes.copy()
    corrected = set()
    if getattr(snapshot, "volume_revision", 0):
        # Older volume proofs use a separate timestamp when rebinding the
        # original observation. A broken proof must not invalidate its peers.
        for key, sid, stamp in db.execute("""
                SELECT ticker,sid,CASE WHEN json_valid(proof) THEN json_extract(proof,'$.time') END
                FROM volume_proofs WHERE day=? AND revision<=? AND seq<=?""",
                (day, snapshot.volume_revision, snapshot.version)):
            if sid != snapshot.items.get(key, {}).get("securityId"):
                continue
            corrected.add(key)
            original = quotes.get(key[2:])
            if isinstance(original, dict) and not valid_print(dict(original, time=stamp), day):
                veto.add(key)
                del quotes[key[2:]]
    try:
        return volume_review.confirmed_quotes(snapshot, day, quotes)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        # Projecting a damaged proof can fail before returning any corrected
        # entries. Keep ordinary rows, never borrow an unprojected correction.
        veto.update(corrected)
        veto.update(r[0] for r in db.execute("""
            SELECT ticker FROM bars JOIN metadata ON name='late_print:'||day||':'||seq
            WHERE day=? AND seq<=?""", (day, snapshot.version)))
        return quotes


def _session(db, table, snapshot, root, day, version, rows, prior, remaining, cutoff, history, inputs):
    book, review, veto = _edition(db, snapshot, root, day, cutoff, inputs=inputs)
    if history:
        history.observe(day, book)
    quotes = _quotes(db, snapshot, root, day, veto, inputs=inputs)
    bars = [(r[0], store.DailyBar(*r[1:])) for r in db.execute(
        f"""SELECT seq,ticker,day,open,high,low,close,volume,source FROM {table}
            WHERE day=? AND seq>? AND seq<=? ORDER BY ticker""", (day, version, snapshot.version))
        if r[1] in prior and r[1] not in veto]
    late = {b.ticker for seq, b in bars if b.ticker.startswith("s:") and seq > review["seq"]}
    refs = _references(snapshot, day, book, late, inputs)
    result = {}
    for seq, bar in bars:
        key, volume = bar.ticker, bar.volume
        sid, first, count = (rows[key] if key in rows else history.headers[key])[:3]
        if not bar.valid():
            continue
        if key.startswith("s:"):
            if (ids.blocked(book, key, day) or book[key].sid != sid or bar.source not in _STOCK
                    or not ids.same_market(book[key], snapshot.issues[key], day)
                    or not 0 < volume < 2**53 or int(volume) != volume):
                continue
            volume = int(volume)
            quote = quotes.get(key[2:])
            if not _agrees(quotes, day, key, sid, bar.close, volume):
                continue
            if key in cta_review.WI or bar.source == "cta_nyse":
                if (bar.source != "cta_nyse" or review["step"] not in (3, 4)
                        or not cta_review.confirmed_when_issued(review.get("cta"), day, key, book[key],
                                                               shares=volume)):
                    continue
            if key in late and not _corroborated(bar, quote, refs.get(key)):
                continue
        elif bar.source not in _INDEX:
            continue
        result[key] = [sid, first, count - remaining, prior[key], bar.open, bar.high, bar.low,
                       bar.close, volume, bar.source]
    return result


def _restored_holds(db, snapshot, days, frozen_prices, trail, current, inputs):
    """Recheck independent stop-trading and price observations on every recovered date."""
    issues = {k: snapshot.issues[k] for k in frozen_prices.keys() & current.keys()}
    held = set()
    if issues:
        for day, rows in zip(days, [None, *(part["rows"] for part in trail), current], strict=True):
            held.update(session_evidence.confirmed(db, day, issues, strict=True))
            review = inputs.review(day, db)
            for key, issue in issues.items():
                price = frozen_prices[key] if rows is None else rows[key][7]
                if not tape_agrees(review, day, key, issue.sid, price):
                    held.add(key)
    return held


def reconstruct(snapshot, before, days, rows, *, root, history=None, strict_anchor_volume=False, inactive=(),
                inputs=None):
    """Only return complete per-security chains. The caller checks the calendar and latest session."""
    if (len(days) < 3 or days[0] != before["asof"] or days[-1] != snapshot.asof
            or days[-1] != snapshot.directory_day or any(a >= b for a, b in zip(days, days[1:]))
            or not 0 <= before["version"] < snapshot.version):
        raise ValueError("收盘预览的历史交易日与行情版本不符")
    inputs = inputs or Inputs(snapshot)
    trail = []
    with store.connect(snapshot.dbfile) as db:
        db.execute("BEGIN")
        cutoff = inputs.review(days[-1], db).get("checked")
        if type(cutoff) is not int:
            raise ValueError("预览缺少本轮核验时间")
        frozen_prices = {} if not strict_anchor_volume else None
        prior = _anchors(db, snapshot, before, days, rows, root, cutoff, history=history, frozen_prices=frozen_prices,
                         inputs=inputs)
        table = store.snapshot_bars(db, snapshot)
        for i, day in enumerate(days[1:-1], 1):
            session = _session(db, table, snapshot, root, day, before["version"], rows, prior,
                               len(days) - 1 - i, cutoff, history, inputs)
            trail.append(dict(day=day, rows=session))
            prior = {key: record[7] for key, record in session.items()}
        current = {key: row for key, row in rows.items() if key in prior and row[3] == prior[key]}
        if frozen_prices:
            held = _restored_holds(db, snapshot, days, frozen_prices, trail, current, inputs)
            for key in held | (frozen_prices.keys() & inactive):
                current.pop(key, None)
    if not any(k.startswith("s:") for k in current):
        raise ValueError("没有连续通过历史收盘核验的股票")
    if history and history.headers:
        # The earlier action evidence is private to the builder. Only complete
        # chains through today are copied into the public trail below.
        verified = {k for k, header in history.headers.items() if k in prior and prior[k] == header[3]}
        history.packets = [{k: part["rows"][k] for k in verified} for part in trail]
    for packet in trail:
        packet["rows"] = {key: packet["rows"][key] for key in current}
    return current, trail
