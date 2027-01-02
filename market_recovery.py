"""Recheck a dated market file without changing the original comparison set."""
from contextlib import contextmanager
from datetime import datetime
import json
import logging
import sqlite3

import duckdb

import close_review
from closing_proof import tencent_price_matches
import cta_review
import daily_sources
import daily_store
import market_cap
from market_sessions import DELAY, session_close
import security_master as ids
import session_evidence


LOG = logging.getLogger("daily")
_UNAVAILABLE = (daily_sources.Unavailable, OSError, KeyError, ValueError, TypeError, IndexError, AttributeError,
                ArithmeticError, RecursionError, duckdb.Error)


def _excluded(plan, book):
    db, day = plan.db, plan.day
    review = close_review.read(db, day)
    touched = (review.get("conflicts", {}).keys() | review.get("zeroPending", {}).keys()
               | review.get("cta", {}).get("previous", {}).keys())
    items = {k: {"securityId": book[k].sid} for k in touched if k in book}
    return (plan.halted | plan.disputed_empty | plan.prior_only
            | session_evidence.unresolved_quotes(db, day, book)
            | session_evidence.confirmed(db, day, book)
            | session_evidence.confirmed_empty(db, day, book)
            | close_review.conflicts(review, items=items).keys())


def _match(row, trade, reference, *, extension):
    if trade:
        if row.volume != trade["volume"] or not tencent_price_matches(trade["price"], row.close):
            return False
        # Newly recognized thousandths require exact independent support.
        # A broad price tolerance or the absence of a dispute cannot admit
        # a new bar. Supplements additionally need their share-class witness.
        if (not tencent_price_matches(trade["price"], row.close, cents=True)
                and (not reference or tuple(reference) != (row.close, row.volume))):
            return False
    if reference == []:
        return False
    if extension and reference:
        return (row.close, row.volume) == tuple(reference)
    return not close_review.nasdaq_fields(row.close, row.volume, reference)


def _evidence(plan, record):
    """Bind the inputs before inspecting them and again under the write lock."""
    owner, db, day = plan.owner, plan.db, plan.day
    prints = owner.data_root / "screening" / "closing_quotes" / (day + ".json")
    cap = owner.path.parent / "market_caps" / "source.json"
    try:
        if record is not None:
            cache = owner.path.parent / "incoming"
            if daily_sources._market_digest(cache / (day + ".parquet")) != record["base"]:
                raise ValueError("市场日文件发生变化")
            for edition in (record, record.get("previous")):
                if edition:
                    expanded = cache / "expansions" / f"{day}.{edition['expanded']}.parquet"
                    if daily_sources._market_digest(expanded) != edition["expanded"]:
                        raise ValueError("市场补报原件发生变化")
        return (ids.stamp(owner.path), close_review.read(db, day).get("cta"),
                *(daily_store.file_hash(p) if p.is_file() else None for p in (cap, prints)))
    except OSError as exc:
        raise ValueError("无法核实市场补行凭据") from exc


def exact_closes(owner, day, keys, *, captured=None):
    """A symbol-only market row needs a dated, exact share-class witness."""
    if not keys:
        return {}
    try:
        batch = market_cap._source_record(owner.path.parent / "market_caps", day)
        if not batch or captured is not None and datetime.fromisoformat(batch[1]).timestamp() != captured:
            return {}
        directory = {k: {"name": owner.identities[k].name} for k in keys}
        return market_cap._listed_closes(batch[0], day, directory, exact=True)
    except _UNAVAILABLE:
        return {}


def _recovery_directory(plan, *, allow_skipped):
    """A prior directory cannot certify a review, an expansion or a current session."""
    owner, day = plan.owner, plan.day
    edition, book = ids.directory(owner.path, day, exact=not allow_skipped)
    if edition == day:
        return book, True
    if (not allow_skipped or not edition or not edition < day < owner.identity_day
            or close_review.read(plan.db, day)):
        return {}, False
    return book, False


def _same_issue(owner, day, key, book, *, exact):
    old, current = book.get(key), owner.identities.get(key)
    if not old or not current or not old.sid:
        return False
    return (old.sid == current.sid
            and not ids.blocked(book, key, day) and not owner.blocked(key, day)
            and (exact or old.exchange_code == current.exchange_code)
            and ids.same_market(old, current, day))


def primary_references(plan, client, eligible, latest, *, download):
    """Only an unreviewed skipped session may use two matching dated editions."""
    owner, day = plan.owner, plan.day
    directory = None
    if day < latest and owner.full_directory and day < owner.identity_day:
        dotted = {k for k in eligible if "." in k or "$" in k}
        if dotted:
            directory, exact = _recovery_directory(plan, allow_skipped=True)
            if not exact:
                eligible = (eligible - dotted) | {
                    k for k in dotted if _same_issue(owner, day, k, directory, exact=False)
                }
                # A conflicting spelling may not itself be eligible on this day.
                directory = directory.keys() | owner.identities.keys()
    return close_review.references(owner, client, day, eligible, download=download, directory=directory)


def _admit(plan, candidates, *, extension=False):
    owner, day, db = plan.owner, plan.day, plan.db
    book, exact = _recovery_directory(plan, allow_skipped=not extension)
    if not book:
        return {}
    denied = _excluded(plan, book)
    catalog = daily_sources.unique_market_keys(book, () if exact else owner.identities)
    rows = {}
    for row in candidates:
        k = row.ticker
        if (k in denied or k not in plan.missing or k not in catalog or k in cta_review.WI
                or not _same_issue(owner, day, k, book, exact=exact)
                or row.day != day or row.source != "marketparquet" or not row.valid() or row.high > market_cap.MAX_USD
                or not 0 < row.volume < 2**53 or int(row.volume) != row.volume):
            continue
        rows[k] = row
    if not rows:
        return {}
    # This is also required on an ordinary cache hit. A retained contradiction
    # must not be deleted by appending an unchecked row after a rollover.
    checks = owner.past_checks(db, day, rows)
    prices = exact_closes(owner, day, rows) if extension else {}
    receipt = close_review.read(db, day).get("cta", {})
    accepted = {}
    for k, (trade, ref) in checks.items():
        row = rows[k]
        if not _match(row, trade, ref, extension=extension):
            continue
        if extension:
            if book[k].exchange_code in cta_review.MARKETS:
                if not cta_review.market_match(receipt, row, book[k]):
                    continue
            elif not ref or tuple(ref) != prices.get(k):
                continue
        accepted[k] = (row, list(ref) if ref else None)
    return accepted


def save_primary(plan, refs, latest, *, cached=False):
    """Initial bars retain the regular path. Recovered bars need the original SID."""
    day = plan.day
    rows = [r for r in refs if r.ticker in plan.missing and r.ticker not in plan.halted
            and r.high <= market_cap.MAX_USD]
    if not rows or not plan.owner.full_directory:
        return plan.save(rows)
    if cached or day != latest:
        return _commit(plan, rows)
    owner = plan.owner
    denied = _excluded(plan, owner.identities)
    # A print can predate the first publication of a session file. Apply
    # the same dated, SID-bound comparison as a replay of the cached file.
    keys = {row.ticker for row in rows} - denied
    if not keys:
        return 0
    archived = session_evidence.dated_prints(owner.data_root / "screening", day, owner.identities, keys)
    names = {k: {"name": owner.identities[k].name} for k in keys - archived.keys()
             if k in owner.identities and (k, "history_close") not in plan.checked}
    nasdaq = market_cap.cached_closes(owner.path.parent / "market_caps", day, names) if names else {}
    pending, first = [], []
    for row in rows:
        if row.ticker in denied:
            continue
        if row.ticker in archived or row.ticker in nasdaq or (row.ticker, "history_close") in plan.checked:
            pending.append(row)
        else:
            first.append(row)
    added = plan.save(first)
    if pending:
        added += _commit(plan, pending)
    return added


def _commit(plan, candidates, record=None):
    evidence = _evidence(plan, record)
    accepted = _admit(plan, candidates, extension=record is not None)
    if not accepted:
        return 0
    keys = accepted.keys()
    owner, day = plan.owner, plan.day

    def confirm(db, count):
        # past_checks may have saved a newer dated Nasdaq receipt. Check the
        # exact decision it used without starting or committing a transaction.
        if (count != len(keys) or evidence != _evidence(plan, record)
                or keys & _excluded(plan, owner.identities)
                or any(owner._history_close(db, day, k, owner.identities[k].sid, None, None) != ref
                       for k, (_, ref) in accepted.items())):
            raise ValueError("市场补行期间证券身份、缺项或收盘依据发生变化")
        if record is not None:
            _write(db, day, dict(record, accepted={k: owner.identities[k].sid for k in sorted(keys)}))

    return plan.save((row for row, _ in accepted.values()), before_commit=confirm)


def _write(db, day, record):
    db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
               ("market_expansion:" + day, json.dumps(record, sort_keys=True)))


def _receipt(db, day):
    row = db.execute("SELECT value FROM metadata WHERE name=?", ("market_expansion:" + day,)).fetchone()
    if not row:
        return {}
    record = json.loads(row[0], object_pairs_hook=daily_sources.unique_fields)
    if not isinstance(record, dict) or not record:
        raise ValueError("市场日文件补查回执格式不符")
    return record


def _attempt(db, day):
    row = db.execute("SELECT value FROM metadata WHERE name=?", ("market_expansion_attempt:" + day,)).fetchone()
    if not row:
        return {}
    last = json.loads(row[0], object_pairs_hook=daily_sources.unique_fields)
    if type(last["at"]) is not int or type(last["attempt"]) is not int or last["attempt"] not in (1, 2):
        raise ValueError("市场补报尝试标记格式不符")
    return last


def _first(record, day, stamp):
    return (type(record.get("attempt")) is int and record["attempt"] == 1
            and not record.get("accepted") and "previous" not in record
            and type(record.get("at")) is int
            and (session_close(day) + DELAY).timestamp() <= record["at"] <= stamp - 3600)


def _earlier(folder, day, keys, previous, base, stamp):
    """A mismatched first receipt must never become an absence of objections."""
    if not _first(previous, day, stamp):
        raise ValueError("市场补报首批时间或次数异常")
    if previous.keys() == {"at", "attempt"}:  # Legacy failed request.
        return {}
    if previous["base"] != base:
        raise ValueError("市场补报原始文件不一致")
    empty = ("observations" not in previous and type(previous.get("candidates")) is int
             and previous["candidates"] == 0)
    if empty and previous["expanded"] == base:  # Legacy unchanged file.
        return {}
    rows = daily_sources.recorded_additions(folder, day, keys, previous)
    if not rows and not empty:
        raise ValueError("市场补报首批原件缺少已登记的记录")
    return {r.ticker: r for r in rows}


def later_prices(owner, db, day, last, stamp):
    """A verified edition may add independent prices without changing a single candle."""
    try:
        record = _receipt(db, day)
        if (type(last) is not int or type(record.get("at")) is not int or not last < record["at"] <= stamp
                or type(record.get("attempt")) is not int or record["attempt"] not in (1, 2)
                or record["at"] < (session_close(day) + DELAY).timestamp()
                or owner.identity_day != day or close_review.read(db, day).get("step") != 4):
            return False
        marker = _attempt(db, day)
        # Only an unsuccessful later probe may have left an older receipt.
        if (marker and (marker["at"], marker["attempt"]) != (record["at"], record["attempt"])
                and (marker["at"] > stamp or marker["attempt"] != 2 or not _first(record, day, marker["at"]))):
            return False
        edition, book = ids.directory(owner.path, day, exact=True)
        if edition != day or not book:
            return False
        folder = owner.path.parent / "incoming"
        if "previous" in record and (record["attempt"] != 2 or not _earlier(
                folder, day, book, record["previous"], record["base"], record["at"])):
            return False
        # Old receipts have no observations count. Even zero candidates for
        # insertion can include a new price for an already covered security.
        return bool(daily_sources.recorded_additions(folder, day, book, record))
    except _UNAVAILABLE + (sqlite3.Error,):
        return False


@contextmanager
def reserve(db, client, records):
    """Persist before I/O. Only an explicit no-send can release the reservation."""
    if client.batch_deferred("MarketParquet", None):
        raise daily_sources.BatchDeferred("MarketParquet")
    previous = {}
    with db:
        for name, value in records.items():
            previous[name] = db.execute("SELECT value FROM metadata WHERE name=?", (name,)).fetchone()
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (name, value))
    before = client.attempts
    try:
        yield
    except (daily_sources.BatchDeferred, daily_sources.MarketCacheError, daily_sources.MarketAliasError, OSError) as exc:
        # A sibling worker can receive Retry-After during request spacing.
        # Never erase the first attempt when rolling back a deferred second.
        if client.attempts == before:
            with db:
                for name, value in records.items():
                    old = previous[name]
                    if old:
                        db.execute("UPDATE metadata SET value=? WHERE name=? AND value=?", (old[0], name, value))
                    else:
                        db.execute("DELETE FROM metadata WHERE name=? AND value=?", (name, value))
            if not isinstance(exc, daily_sources.BatchDeferred):
                # Local preflight failed before contacting the provider.
                raise daily_sources.BatchDeferred("MarketParquet") from exc
        raise


def historical_slot(db, day, close, stamp):
    """A missing first file, never a replacement or another expansion."""
    review = close_review.read(db, day)
    retry = review.get("retry")
    if (type(review.get("step")) is not int or review["step"] not in (3, 4) or review.get("market") != "waiting"
            or type(retry) is not int or not (close + DELAY).timestamp() <= retry <= stamp):
        return
    # Expansion and price receipts attest to a previously installed file.
    # A lost original cannot be replaced with a newly downloaded version.
    if db.execute("SELECT 1 FROM metadata WHERE name IN (?,?,?)",
                  ("market_expansion:" + day, "market_expansion_attempt:" + day,
                   "preview_price_attempt:" + day)).fetchone():
        return
    mark = "historical_market:" + day
    row = db.execute("SELECT value FROM metadata WHERE name=?", (mark,)).fetchone()
    if not row:
        return 0, retry, day, mark, review
    last = json.loads(row[0], object_pairs_hook=daily_sources.unique_fields)
    if (set(last) == {"at", "attempt"} and type(last["attempt"]) is int and last["attempt"] in (1, 2)
            and type(last["at"]) is int and retry <= last["at"] <= stamp):
        return last["attempt"], last["at"] + 3600, day, mark, review


def historical_file(plan, client, latest, slot):
    """Only fill missing rows. Do not certify a past screen or amend its review."""
    owner, db = plan.owner, plan.db
    attempts, due, day, mark, review = slot
    # Recover a completed transfer after an interruption even if both
    # reservations were already spent. A local read never makes a request.
    name = day + ".parquet"
    cached = ((client.cache / name).exists() or (owner.data_root / "ten_year/stocks/qa/volume" / name).exists())
    if not cached and (attempts >= 2 or due > plan.stamp or client.failures.get("MarketParquet")):
        return
    identity = ids.stamp(owner.path)
    dated, book = ids.directory(owner.path, day, exact=True)
    if dated != day or not book:
        return
    catalog = daily_sources.unique_market_keys(book)
    pending = (plan.missing & catalog & owner.universe["s"]) - _excluded(plan, book)
    targets = {k for k in pending.difference(review.get("empty", ()), cta_review.WI)
               if not ids.blocked(book, k, day) and not owner.blocked(k, day)
               and owner.first_seen.get(k, "") <= day and k in owner.identities
               and book[k].sid and book[k].sid == owner.identities[k].sid
               and ids.same_market(book[k], owner.identities[k], day)}
    if not targets:
        return
    # A broken local file is not authority to replace it or charge a download.
    if cached:
        refs = close_review.references(owner, client, day, catalog, download=False, directory=book)
    else:
        attempts += 1
        record = json.dumps(dict(at=plan.stamp, attempt=attempts))
        with reserve(db, client, {mark: record}):
            refs = client.stocks(day, catalog)
    if not refs or identity != ids.stamp(owner.path) or close_review.read(db, day) != review:
        return
    rows = [row for row in refs if row.ticker in targets]
    added = save_primary(plan, rows, latest, cached=True)
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                   (mark, json.dumps(dict(at=plan.stamp, attempt=attempts, cached=True))))
    LOG.info("%s 历史市场日文件已核对，补入 %d 条", day, added)


def due(owner, db, client, day, review, stamp):
    """One final check and at most one later opportunity on an existing run."""
    if (not isinstance(client, daily_sources.Feeds) or day <= owner.baseline["s"]
            or owner.identity_day != day or owner.identity_missing or owner.directory_error
            or review.get("step", 0) < 3 or review.get("market") != "ready"
            or not (client.cache / (day + ".parquet")).is_file()
            or client.batch_deferred("MarketParquet", None)):
        return 0
    # Older archives used the receipt itself to remember the latest attempt.
    try:
        saved = _receipt(db, day)
        last = _attempt(db, day) or saved
        if not last:
            return 1
        if (_first(last, day, stamp)
                and (not saved or (_first(saved, day, stamp) and saved["at"] == last["at"]))):
            return 2
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        LOG.warning("%s 市场日文件补查回执不可读，保留原核验", day)
    return 0


def supplement(plan, client, review, attempt):
    """Only additive records for this exact, still-active edition can be admitted."""
    day, owner, db = plan.day, plan.owner, plan.db
    book = owner.identities
    keys = {k for k in plan.missing & book.keys() if k.startswith("s:") and k not in cta_review.WI
            and not owner.blocked(k, day) and plan.equity_candidate(k) and market_cap.needs_repair(owner, k)}
    keys.difference_update(_excluded(plan, book))
    tape = {k for k in keys if cta_review.symbol(k, book[k], day)}
    keys = tape | exact_closes(owner, day, keys - tape).keys()
    if not keys:
        return
    record = dict(at=plan.stamp, attempt=attempt)
    # Spend the retry before doing I/O. A timeout or interrupted write cannot
    # erase the last complete edition or give it a later verification time.
    reservation = {"market_expansion_attempt:" + day: json.dumps(record, sort_keys=True)}
    identity = ids.stamp(owner.path)
    try:
        universe = owner.universe["s"] | book.keys()
        with reserve(db, client, reservation):
            base, expanded, rows = client.market_expansion(day, universe)
        if not rows:
            return  # The retry was spent. An empty batch cannot erase a dated observation.
        previous = _receipt(db, day) if attempt == 2 else {}
        earlier = {}
        if previous:
            earlier = _earlier(client.cache, day, universe, previous, base, plan.stamp)
            if earlier:
                record["previous"] = {k: previous[k] for k in ("at", "attempt", "base", "expanded")}
        # A later response can omit an addition. A different candle, however,
        # is contradictory evidence for that instrument alone.
        targets = [row for row in rows if row.ticker in keys and earlier.get(row.ticker, row) == row]
        if targets and any(book[row.ticker].exchange_code in cta_review.MARKETS for row in targets):
            # An upgrade may only have the previous-close and when-issued proofs.
            cta_review.check(plan, client, review, 4, dated_only=True, need_regular=True)
        if identity != ids.stamp(owner.path) or owner.identity_day != day:
            raise ValueError("市场补行期间原始文件或证券目录变化")
        record.update(base=base, expanded=expanded, candidates=len(targets), observations=len(rows))
        added = _commit(plan, targets, record) if targets else 0
        if not added and any(earlier.get(row.ticker) != row for row in rows):
            with db:
                _write(db, day, record)
        LOG.info("%s 市场日文件补查，新增候选 %d，核准 %d", day, len(targets), added)
    except _UNAVAILABLE as exc:
        LOG.warning("%s 市场补充文件暂不可核实 (%s)，保留已有凭据", day, type(exc).__name__)
