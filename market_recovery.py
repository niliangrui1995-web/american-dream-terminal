"""Recheck a dated market file without changing the original comparison set."""
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging

import duckdb

import close_review
import cta_review
import daily_sources
import daily_store
import market_cap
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
            | session_evidence.confirmed(db, day, book)
            | session_evidence.confirmed_empty(db, day, book)
            | close_review.conflicts(review, items=items).keys())


def _match(row, trade, reference, *, extension):
    if trade:
        try:
            exact = Decimal(str(row.close))
            if (row.volume != trade["volume"] or Decimal(str(trade["price"])) not in
                    (exact, exact.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))):
                return False
        except InvalidOperation:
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
            expanded = cache / "expansions" / f"{day}.{record['expanded']}.parquet"
            if (daily_sources._market_digest(cache / (day + ".parquet")) != record["base"]
                    or daily_sources._market_digest(expanded) != record["expanded"]):
                raise ValueError("市场日文件或补报原件发生变化")
        return (ids.stamp(owner.path), close_review.read(db, day).get("cta"),
                *(daily_store.file_hash(p) if p.is_file() else None for p in (cap, prints)))
    except OSError as exc:
        raise ValueError("无法核实市场补行凭据") from exc


def _nasdaq(owner, day, keys):
    """A symbol-only market row needs a dated, exact share-class witness."""
    if not keys:
        return {}
    try:
        payload = market_cap._stored_batch(owner.path.parent / "market_caps", day)
        if not payload:
            return {}
        directory = {k: {"name": owner.identities[k].name} for k in keys}
        return market_cap._listed_closes(payload, day, directory, exact=True)
    except _UNAVAILABLE:
        return {}


def _admit(plan, candidates, *, extension=False):
    owner, day, db = plan.owner, plan.day, plan.db
    edition, book = ids.directory(owner.path, day, exact=True)
    if edition != day:
        # Offline between two editions, with no prior closing review. Require the
        # same security and venue on both sides, never backdate today's directory.
        if extension or day >= owner.identity_day or close_review.read(db, day):
            return {}
        edition, book = ids.directory(owner.path, day)
        if not edition or edition >= day:
            return {}
    denied = _excluded(plan, book)
    aliases = Counter(k[2:].replace("$", ".") for k in book)
    rows = {}
    for row in candidates:
        k = row.ticker
        old, current = book.get(k), owner.identities.get(k)
        if (k in denied or k not in plan.missing or not old or not current or not old.sid
                or ids.blocked(book, k, day) or owner.blocked(k, day)
                or old.sid != current.sid or old.exchange_code != current.exchange_code
                or aliases[k[2:].replace("$", ".")] != 1 or k in cta_review.WI
                or row.day != day or row.source != "marketparquet" or not row.valid() or row.high > market_cap.MAX_USD
                or not 0 < row.volume < 2**53 or int(row.volume) != row.volume):
            continue
        rows[k] = row
    if not rows:
        return {}
    # This is also required on an ordinary cache hit. A retained contradiction
    # must not be deleted by appending an unchecked row after a rollover.
    checks = owner.past_checks(db, day, rows)
    exact = _nasdaq(owner, day, rows) if extension else {}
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
            elif not ref or tuple(ref) != exact.get(k):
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
    denied = _excluded(plan, plan.owner.identities)
    pending, first = [], []
    for row in rows:
        if row.ticker in denied:
            continue
        if (row.ticker, "history_close") in plan.checked:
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


def due(owner, db, client, day, review, stamp):
    """One final check and at most one later opportunity on an existing run."""
    if (not isinstance(client, daily_sources.Feeds) or day <= owner.baseline["s"]
            or owner.identity_day != day or owner.identity_missing or owner.directory_error
            or review.get("step", 0) < 3 or review.get("market") != "ready"
            or not (client.cache / (day + ".parquet")).is_file()):
        return 0
    receipt = db.execute("SELECT value FROM metadata WHERE name=?", ("market_expansion:" + day,)).fetchone()
    # Older archives used the receipt itself to remember the latest attempt.
    attempt = db.execute("SELECT value FROM metadata WHERE name=?", ("market_expansion_attempt:" + day,)).fetchone()
    if not (receipt or attempt):
        return 1
    try:
        saved = json.loads(receipt[0]) if receipt else {}
        last = json.loads(attempt[0]) if attempt else saved
        if (type(last["attempt"]) is int and last["attempt"] == 1 and not saved.get("accepted")
                and type(last["at"]) is int and stamp >= last["at"] + 3600):
            return 2
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        LOG.warning("%s 市场日文件补查回执不可读，保留原核验", day)
    return 0


def supplement(plan, client, review, attempt):
    """Only additive records for this exact, still-active edition can be admitted."""
    day, owner, db = plan.day, plan.owner, plan.db
    book = owner.identities
    keys = {k for k in plan.missing & book.keys() if k.startswith("s:") and k not in cta_review.WI
            and not owner.blocked(k, day) and plan.equity_candidate(k)}
    keys.difference_update(_excluded(plan, book))
    tape = {k for k in keys if cta_review.symbol(k, book[k], day)}
    keys = tape | _nasdaq(owner, day, keys - tape).keys()
    if not keys:
        return
    record = dict(at=plan.stamp, attempt=attempt)
    # Spend the retry before doing I/O. A timeout or interrupted write cannot
    # erase the last complete edition or give it a later verification time.
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                   ("market_expansion_attempt:" + day, json.dumps(record, sort_keys=True)))
    identity = ids.stamp(owner.path)
    try:
        base, expanded, rows = client.market_expansion(day, owner.universe["s"] | book.keys())
        targets = [row for row in rows if row.ticker in keys]
        if targets and any(book[row.ticker].exchange_code in cta_review.MARKETS for row in targets):
            # An upgrade may only have the previous-close and when-issued proofs.
            cta_review.check(plan, client, review, 4, dated_only=True, need_regular=True)
        if identity != ids.stamp(owner.path) or owner.identity_day != day:
            raise ValueError("市场补行期间原始文件或证券目录变化")
        record.update(base=base, expanded=expanded, candidates=len(targets))
        added = _commit(plan, targets, record) if targets else 0
        if not added:
            with db:
                _write(db, day, record)
        LOG.info("%s 市场日文件补查，新增候选 %d，核准 %d", day, len(targets), added)
    except _UNAVAILABLE as exc:
        LOG.warning("%s 市场补充文件暂不可核实 (%s)，保留已有凭据", day, type(exc).__name__)
