"""Recover a missing raw day after a same-time, same-price closing volume increase."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
import hashlib
import json
import logging
import re
from types import SimpleNamespace

import close_review
from closing_proof import PRICES, tencent_price_matches
import cta_review
import daily_sources as src
import daily_store as store
import late_print
import market_cap
from market_sessions import sessions
import screen_data
import security_master as ids
import session_evidence

LOG = logging.getLogger("daily")
_BAD = late_print.UNAVAILABLE + (ArithmeticError,)
_MARK = "market_raw_check"


def _due_keys(db, day, step, stamp):
    return {key for key, in db.execute("""SELECT q.ticker FROM checked q
        JOIN checked d ON d.day=q.day AND d.ticker=q.ticker AND d.source='daily'
        JOIN checked r ON r.day=q.day AND r.ticker=q.ticker AND r.source='quote_difference'
        LEFT JOIN checked m ON m.day=q.day AND m.ticker=q.ticker AND m.source=?
        WHERE q.day=? AND q.source='quote' AND q.result='mismatch' AND d.result='close_conflict'
          AND (m.result IS NULL OR m.result<? OR (m.result=? AND m.retry>0 AND m.retry<=?))""",
        (_MARK, day, str(step), str(step), stamp))}


def due(db, day, step, stamp=0):
    return bool(_due_keys(db, day, step, stamp))


def _checked(db, day, keys):
    rows = defaultdict(dict)
    for key, source, result in db.execute("SELECT ticker,source,result FROM checked WHERE day=?", (day,)):
        if key in keys:
            rows[key][source] = result
    return rows


def _differences(row, sid):
    # Older flags do not certify what was different. Never take a price
    # from these flags, and never erase any affirmative price objection.
    if (row.get("daily") != "close_conflict" or "daily_difference" in row
            or row.get("quote") != "mismatch" or row.get("quote_positive") != sid):
        return None
    try:
        if json.loads(row["quote_rejection"]) != [sid, ["price_or_size"]]:
            return None
    except (KeyError, TypeError, ValueError, RecursionError):
        return None
    fields = session_evidence.quote_differences(row.get("quote_difference"), sid)
    if fields in ({"archive_volume"}, {"archive_volume", "unclassified"}):
        return sorted(fields)
    return None


def _retained_conflict(row, sid, target):
    # A verified receipt can have an older price than history_close. Only a
    # strictly newer observation of this issue can supersede a disagreement.
    if "history_exact" not in row:
        return False
    try:
        issuer, at, pair = json.loads(row["history_exact"])
        if issuer != sid or pair == list(target):
            return False
        current, newer, values = json.loads(row["history_close"])
        return not (current == sid and values == list(target) and type(at) in (int, float)
                    and 0 < at < newer)
    except _BAD:
        return True


def _objects(plan, refs):
    """Read-only checks, including from inside the append transaction."""
    # Imported here because preview readers also consume the saved receipts.
    import preview_nasdaq

    owner, day, db = plan.owner, plan.day, plan.db
    book = owner.identities
    root = owner.data_root / "screening"
    folder = owner.path.parent / "market_caps"
    review = close_review.read(db, day)
    keys = set(refs)
    # no_trade suppresses contested halts for display. The exchange's
    # original receipt still vetoes automatic creation of a new daily bar.
    halted = session_evidence.confirmed(db, day, book)
    disputed = {k for k in review.get("nasdaqDisputes", {})
                if close_review._relevant(k, review.get("conflictIds", {}).get(k), book, None)}
    denied = (halted | plan.halted | plan.disputed_empty | plan.prior_only | disputed
              | close_review.prior_only(review, book=book) | close_review.conflicts(review, book=book).keys())
    keys.difference_update(denied)
    prints = session_evidence.dated_prints(root, day, book, keys)
    if not prints:
        return {}
    identity, revision = ids.stamp(owner.path), store.volume_version(db)
    base = max(d for d, _ in sessions(day, int(day[:4])) if d < day)
    snapshot = SimpleNamespace(dbfile=owner.path, issue_stamp=identity, volume_revision=revision)
    observations = [rows for rows, _ in preview_nasdaq.retained_objections(snapshot, day, base, identity, 0)]
    # Use the original responses, not cap entries filtered to accepted
    # prices. A duplicate for one class is an objection to that class.
    for pending, name in ((False, "source.json"), (True, "pending-volume.json")):
        path = folder / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        meta = json.loads(raw, object_pairs_hook=src.unique_fields)
        if meta["day"] != day:
            continue
        if pending:
            batch = market_cap._pending_batch(folder, day, identity, revision + 1, batch=meta)
            if not batch:
                continue
            payload = batch[1]
        else:
            payload = market_cap._stored_batch(folder, day, raw=raw)
            if not payload:
                raise ValueError("原始收盘批次核验失败")
        observations.append(preview_nasdaq._quotes(payload, day))
    path = close_review.late_path(root, day)
    receipts = review.get("screenReceipts", {})
    objections = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
    tape = review.get("cta", {})
    checks = _checked(db, day, keys)
    qualified = {}
    for k, early in prints.items():
        issue, ref, sid = book[k], refs[k], book[k].sid
        fields = _differences(checks[k], sid)
        if (not fields or not 0 < early["volume"] < ref.volume
                or not tencent_price_matches(early["price"], ref.close)):
            continue
        if issue.exchange_code != "Q" and not cta_review.market_match(tape, ref, issue):
            continue
        target = (ref.close, int(ref.volume))
        history = owner._history_close(db, day, k, sid, None, None)
        if (history is not None and tuple(history) != target
                or _retained_conflict(checks[k], sid, target)):
            continue
        try:
            saved = receipts.get(k)
            if (saved and saved["securityId"] == sid and saved["quote"] != close_review.evidence_digest(target)
                    or close_review.retained_print(objections, k, sid, *target) not in (None, target)):
                continue
            # A retained or tied batch can only veto. Do not treat a later
            # missing publication as a reason to drop an earlier objection.
            if any(k in rows and (not rows[k] or market_cap._amount(rows[k]["lastsale"]) != Decimal(str(ref.close))
                                  or market_cap._shares(rows[k]["volume"]) != ref.volume) for rows in observations):
                continue
        except _BAD:
            continue
        qualified[k] = dict(version=2, day=day, ticker=k, securityId=sid, market=issue.exchange_code,
                            initial=early, confirmed=dict(early, volume=target[1]), differences=fields,
                            file=[ref.open, ref.high, ref.low, ref.close, target[1]],
                            cta=tape["sha256"] if issue.exchange_code != "Q" else "", checked=plan.stamp)
    return qualified


def _targets(plan, refs, step):
    owner, day, db = plan.owner, plan.day, plan.db
    eligible = plan.missing & _due_keys(db, day, step, plan.stamp)
    seen = _checked(db, day, eligible)
    names = owner.universe["s"] | owner.identities.keys()
    codes = Counter(src.qq_code(k) for k in names)
    aliases = Counter(k[2:].replace("$", ".") for k in names)
    mapping = Counter(r.ticker for r in refs)
    targets = {}
    for ref in refs:
        key = ref.ticker
        issue = owner.identities.get(key)
        if (key not in eligible or key in cta_review.WI or not issue or not issue.sid
                or issue.category != "equity_candidate" or issue.status or issue.ticker != key
                or issue.start > day or owner.blocked(key, day) or issue.exchange_code not in ("N", "P", "A", "Q", "F")
                or not _differences(seen[key], issue.sid)):
            continue
        code = src.qq_code(key)
        if (not code or not re.fullmatch(r"[A-Z0-9.-]{1,20}", code) or codes[code] != 1
                or aliases[key[2:].replace("$", ".")] != 1 or mapping[key] != 1
                or ref.source != "marketparquet" or ref.day != day or not ref.valid()
                or not store.valid_identity(key, day) or not 0 < ref.volume < 2**53
                or ref.volume != int(ref.volume) or ref.high > market_cap.MAX_USD):
            continue
        targets[key] = ref
    if not targets:
        return {}
    when, book = ids.directory(owner.path, day, exact=True)
    if when != day:
        return {}
    return {k: v for k, v in targets.items() if book.get(k) == owner.identities[k]}


def _original(path, day, targets):
    # Only an unchanged original file can confirm the volume. An expansion,
    # QA copy, or float-rounded fractional share must not pass this check.
    digest = src._market_digest(path)
    edition = src._market_edition(path, date.fromisoformat(day))
    if src._market_digest(path) != digest:
        raise ValueError("补报复查期间原市场文件发生变化")
    eligible = {}
    for key, ref in targets.items():
        raw = edition.get(key[2:].replace("$", "."))
        if (raw and src._market_trade(raw) and all(
                src.exact_value(v, getattr(ref, f)) for v, f in zip(raw, (*PRICES, "volume"), strict=True))):
            eligible[key] = ref
    return digest, eligible


def _quote(line, issue, proof):
    """A separate same-session quote must agree with the day response's sale."""
    key, day, late = issue.ticker, proof["day"], proof["confirmed"]
    code = src.qq_code(key)
    if (not line.startswith(b"v_us" + code.encode() + b'="200~') or not line.endswith(b'";')
            or line.count(b'"') != 2 or line.count(b";") != 1):
        return None
    row = screen_data.parse_closing_quotes(line, day, {code: key}, with_listing=True, with_english=True).get(key)
    if not row:
        return None
    labels = row.pop("name"), row.pop("english")
    suffix = row.pop("suffix")
    if (dict(row, securityId=issue.sid) != late
            or not src.quote_labels_match(issue, day, key, code, suffix, *labels)
            or not any(v.strip() and not re.search(r"[\u3400-\u9fff]", v) for v in labels)):
        return None
    fields = line.decode("gb18030", errors="replace").split("~")
    nums = [fields[i] for i in (5, 33, 34, 3, 6)]
    if (fields[6] != fields[36] or fields[6] != str(late["volume"])
            or not src.exact_value(fields[3], late["price"])
            or not all(src.exact_value(n, float(n)) for n in nums)):
        return None
    return list(map(float, nums))


def _bar(payload, issue, proof, quoted):
    """Use only a real unadjusted row, never construct a high from the open."""
    key, day, late = issue.ticker, proof["day"], proof["confirmed"]
    suffix = src.market_suffix(issue.exchange_code, day)
    code = src.qq_code(key) + "." + suffix
    obj = json.loads(payload, parse_float=Decimal, object_pairs_hook=src.unique_fields)
    if type(obj["code"]) is not int or obj["code"] != 0 or list(obj["data"]) != ["us" + code]:
        return None
    listing = obj["data"]["us" + code]
    qt = src._listing_quote(listing, key, code, day, issue)
    if not qt or qt[30] != late["time"] or qt[6] != qt[36] or qt[6] != str(late["volume"]):
        return None
    # parse_kline checks both the trading date and uniqueness of the raw day.
    bars = src.parse_kline(obj, key, code, day, issue=issue, raw=True)
    if len(bars) != 1:
        return None
    bar = bars[0]
    raw = next(r for r in listing["day"] if isinstance(r, list) and r and r[0] == day)
    values = [bar.open, bar.high, bar.low, bar.close, int(bar.volume)]
    if (bar.close != late["price"] or bar.volume != late["volume"]
            or not all(src.exact_value(raw[i], v) and src.exact_value(qt[j], v)
                       for i, j, v in zip((1, 3, 4, 2, 5), (5, 33, 34, 3, 6), values, strict=True))
            or not all(tencent_price_matches(x, y) for x, y in zip(values[:4], proof["file"][:4]))
            or any(quoted[i] != values[i] for i in (0, 2, 3, 4))):
        return None
    # One endpoint can omit the opening high. Disregard its impossible
    # range only when two valid original candles independently confirm it.
    if quoted[1] != bar.high and not (
            bar.low <= bar.close <= quoted[1] < bar.open == bar.high and proof["file"][0] == proof["file"][1]):
        return None
    return bar, dict(proof, raw=values, rawSHA256=hashlib.sha256(payload).hexdigest(), quoteHigh=quoted[1])


def _candidates(client, book, proofs):
    codes = {src.qq_code(k): k for k in proofs}
    data, _ = client.get("腾讯收盘复核", "https://qt.gtimg.cn/q=" + ",".join("us" + c for c in codes), delay=.55)
    labels = {("v_us" + c).encode(): k for c, k in codes.items()}
    lines = defaultdict(list)
    for line in data.splitlines():
        key = labels.get(line.partition(b"=")[0])
        if key:
            lines[key].append(line)
    # A second line within a batch, or a different quote earlier in this
    # pass, cannot be outvoted by a new matching response.
    extra = defaultdict(list)
    for batch in client.closing_batches:
        for line in batch.splitlines():
            key = labels.get(line.partition(b"=")[0])
            if key:
                extra[key].append(line)
    for key, proof in proofs.items():
        earlier = client.refused_lines.get(key, []) + extra[key]
        if len(lines[key]) != 1 or len(earlier) > 1 or key in client.rejected_quotes and not earlier:
            continue
        line = lines[key][0]
        try:
            quote = _quote(line, book[key], proof)
            if quote and (not earlier or _quote(earlier[0], book[key], proof) == quote):
                yield key, dict(proof, quoteSHA256=hashlib.sha256(line).hexdigest()), quote
        except _BAD:
            continue


def _record(plan, keys, step, *, unavailable=False):
    # Allow one later ordinary sweep after an outage. Actual requests still
    # obey the shared provider's (possibly longer) Retry-After deadline.
    retry = plan.stamp + 3600 if unavailable else 0
    with plan.db:
        plan.db.executemany("""INSERT INTO checked VALUES(?,?,?,?,?)
            ON CONFLICT(day,ticker,source) DO UPDATE SET result=excluded.result,
            retry=CASE WHEN checked.result=excluded.result THEN 0 ELSE excluded.retry END""",
            [(plan.day, key, _MARK, str(step), retry) for key in keys])


def reconcile(plan, client, refs, step, limit):
    """Bounded recovery at an online checkpoint. No new timers or changes to ordinary cooldowns."""
    owner, day, db = plan.owner, plan.day, plan.db
    if (step not in (3, 4) or limit < 2 or not isinstance(client, src.Feeds)
            or owner.identity_day != day or day <= owner.baseline["s"]
            or owner.identity_missing or owner.directory_error
            or {"腾讯收盘", "腾讯收盘复核", "腾讯日线"} & client.blocked):
        return 0
    identity = ids.stamp(owner.path)
    path = client.cache / (day + ".parquet")
    book = owner.identities
    results = {}
    try:
        targets = _targets(plan, refs, step)
        if not targets or not path.is_file():
            return 0
        digest, targets = _original(path, day, targets)
        proofs = _objects(plan, targets) if targets else {}
        # One shared quote request, then at most one raw request per key.
        proofs = {k: proofs[k] for k in sorted(proofs)[:limit - 1]}
        if not proofs:
            return 0
        # Deferred endpoints leave the budget for the next regular pass.
        if client.batch_deferred("腾讯日线", None) or client.batch_deferred("腾讯收盘复核", None):
            return 0
        try:
            candidates = list(_candidates(client, book, proofs))
        except src.BatchDeferred:
            return 0
        except _BAD:
            _record(plan, proofs, step, unavailable=True)
            raise
        _record(plan, proofs.keys() - {entry[0] for entry in candidates}, step)
        for key, proof, quote in candidates:
            if client.batch_deferred("腾讯日线", None):
                break
            issue = book[key]
            code = src.qq_code(key) + "." + src.market_suffix(issue.exchange_code, day)
            try:
                payload, _ = client.get("腾讯日线", src.kline_url(code, day, raw=True, stock=True))
            except src.BatchDeferred:
                break
            except _BAD:
                _record(plan, [key], step, unavailable=True)
                continue
            try:
                verified = _bar(payload, issue, proof, quote)
            except _BAD:
                _record(plan, [key], step, unavailable=True)
                continue
            # Do not mark successful requests as finished before their bar
            # and proof commit. An interrupted batch must be resumable.
            if verified:
                results[key] = verified
            else:
                _record(plan, [key], step)
        if not results:
            return 0
        refreshed = _objects(plan, {k: targets[k] for k in results})
        changed = {k for k in results if refreshed.get(k) != proofs[k]}
        _record(plan, changed, step)
        results = {k: result for k, result in results.items() if k not in changed}
        if not results:
            return 0
    except _BAD:
        LOG.info("%s 日文件补报核验暂不可用，保留原缺项", day)
        return 0

    def commit(conn, count):
        # No helper that opens a nested transaction may run inside this hook.
        if (count != len(results) or ids.stamp(owner.path) != identity or src._market_digest(path) != digest
                or _objects(plan, {k: targets[k] for k in results}) != {k: proofs[k] for k in results}):
            raise ValueError("补报期间证券目录、日文件或原始收盘凭据发生变化")
        for _, proof in results.values():
            late_print.write(conn, dict(proof, fileSHA256=digest))

    try:
        count = plan.save((bar for bar, _ in results.values()), before_commit=commit)
    except _BAD:
        if not results.keys() <= plan.missing:
            raise  # A refresh failed after the atomic commit.
        _record(plan, results.keys(), step, unavailable=True)
        LOG.warning("%s 补报依据发生变化或不可读，保留原日线和缺项", day)
        return 0
    LOG.info("%s 经原日文件和未复权行情核实 %d 条同刻成交量补报，原始报价已保留", day, count)
    return count
