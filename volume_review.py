"""Confirm later closing volumes and ranges without rewriting timestamped prints."""
from collections import Counter
import json
import logging
from math import ceil
import re

import close_review
import closing_proof
import daily_store as store
from daily_sources import Unavailable, parse_quotes, qq_code
import late_print
import market_cap
from market_sessions import session_close
from quote_identity import valid_print
from screen_data import parse_closing_quotes, read_closing_archive, read_json
import security_master as identities


def _original(row):
    return [*(row[k] for k in closing_proof.PRICES), int(row["volume"])]


def _values(bar):
    return [bar.open, bar.high, bar.low, bar.close, int(bar.volume)]


def _near(row, ref):
    return all(abs(row[k] - getattr(ref, k)) <= .0101 for k in closing_proof.PRICES)


def _targets(owner, db, day, refs, *, ranges):
    mapped = Counter(qq_code(key) for key in set(owner.universe["s"]).union(owner.identities))
    planned = {}
    for ref in refs:
        if ref.day != day or not ref.valid() or ref.ticker in planned:
            raise ValueError("成交量复核文件含错日、重复或无效日线")
        planned[ref.ticker] = ref
    targets = {}
    for row in db.execute("""SELECT b.* FROM bars b LEFT JOIN volume_proofs v ON v.seq=b.seq
                             WHERE b.day=? AND b.source='tencent_close' AND b.volume>0
                               AND b.ticker LIKE 's:%' AND v.seq IS NULL""", (day,)):
        key = row["ticker"]
        issue = owner.identities.get(key)
        ref = planned.get(key)
        code = qq_code(key)
        if (not issue or not issue.sid or issue.ticker != key or owner.blocked(key, day)
                or not market_cap.needs_repair(owner, key)
                or not store.valid_identity(key, day) or identities.blocked(owner.identities, key, day)
                or not ref or ref.source != "marketparquet" or not code or mapped[code] != 1
                or not re.fullmatch(r"[A-Z0-9.-]+", code)
                or not all(store.bar_number(row[field]) for field in (*closing_proof.PRICES, "volume"))
                or not row["volume"] < ref.volume < 2**53
                or int(row["volume"]) != row["volume"] or int(ref.volume) != ref.volume):
            continue
        if _near(row, ref) or (ranges and closing_proof.wider(_original(row), _values(ref))):
            targets[code] = (row, issue, ref)
    return targets


def _range_candidates(owner, day, targets, review):
    """Preserve the timestamp, identity and exact quantity of a prior dated print."""
    prior = close_review.prior_only(review, book=owner.identities)
    wider = [(row, issue, ref) for row, issue, ref in targets.values()
             if issue.ticker not in prior and closing_proof.wider(_original(row), _values(ref))]
    if not wider:
        return {}
    try:
        archive = read_json(owner.data_root / "screening" / "closing_quotes" / (day + ".json"), {})
        if not isinstance(archive, dict):
            raise ValueError("收盘记录格式错误")
    except (OSError, ValueError, RecursionError):
        logging.getLogger("feeds").warning("%s 收盘记录不可读，暂不订正最高最低价", day)
        return {}
    eligible = {}
    for row, issue, ref in wider:
        key = issue.ticker
        record = archive.get(key[2:])
        if key[2:] in archive and (not valid_print(record, day) or record.get("securityId") != issue.sid
                                   or record["price"] != ref.close
                                   or record["volume"] not in (row["volume"], ref.volume)):
            continue
        eligible[key] = record["time"] if record else ""
    return eligible


class PendingRanges:
    """Hold price changes until this checkpoint's independent close has arrived."""

    def __init__(self, review):
        self.review = review
        self.before = None
        self.rows = []
        self.resume_from = ""
        self.interrupted = ""

    def confirm(self, owner, db, day):
        if not self.rows:
            return 0
        path = close_review.late_path(owner.data_root / "screening", day)
        receipts = self.review.get("screenReceipts", {})
        try:
            entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
            # secondary_closes has removed older and conflicting equal-time batches.
            fresh, batch = owner.secondary_closes(day, self.review)
            secondary = close_review.retain_disputes(owner, self.review, fresh)
            pending = {} if batch else market_cap.pending_objections(
                owner.path.parent / "market_caps", day, owner.directory, self.before, store.volume_version(db))
            proofs = []
            for issue, ref, proof, printed in self.rows:
                key = issue.ticker
                expected = (float(ref.close), int(ref.volume))
                if key in pending and pending[key] != expected:
                    continue
                if key not in fresh:
                    previous = close_review.retained_print(entries, key, issue.sid, *expected)
                    if previous and previous != expected:
                        continue
                    receipt = receipts.get(key)
                    if (receipt and receipt["securityId"] == issue.sid
                            and receipt["quote"] != close_review.evidence_digest(expected)):
                        continue
                if key in secondary:
                    if not secondary[key] or tuple(secondary[key]) != expected:
                        continue
                elif close_review.unresolved(self.review, key, issue).get("nasdaq"):
                    continue
                proofs.append((proof, printed))
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError, RecursionError):
            logging.getLogger("feeds").warning("%s 补充收盘凭据不可读，暂不订正最高最低价", day)
            return 0
        return _save(owner, db, self.before, _ordered_volumes(owner, day, proofs))


def _receipt(row, issue, ref, bar, result, candidates):
    evidence = dict(time=result["time"], exchange=result["suffix"], source=ref.source)
    initial, late, reference = _original(row), _values(bar), _values(ref)
    if initial[:4] == late[:4]:
        # Retain the volume-only path and its historical reference-price tolerance.
        return json.dumps(dict(evidence, ohlc=reference[:4])) if _near(row, ref) else None
    key = issue.ticker
    if key not in candidates or result["time"] < candidates[key]:
        return None
    evidence["range"] = dict(version=1, seq=row["seq"], ticker=key, day=bar.day,
                             securityId=issue.sid, market=issue.exchange_code,
                             original=initial, late=late, reference=reference)
    raw = json.dumps(evidence, allow_nan=False)
    if closing_proof.valid_range(raw, row["seq"], key, bar.day, issue, initial, bar.volume):
        return raw
    return None


def checkpoint(owner, db, day, refs, client, stamp, ranges, step, scheduled):
    """Resume an interrupted third-stage sweep once on a normal later run."""
    tag = "volume_tail:" + day
    row = db.execute("SELECT value FROM metadata WHERE name=?", (tag,)).fetchone()
    if not scheduled:
        if step != 3 or not row:
            return None
        match = re.fullmatch(r"([0-9]{1,12}) ([A-Z0-9.-]{1,32})", row[0])
        if (not match or stamp < int(match[1]) or owner.identity_day != day or owner.directory_error
                or owner.identity_missing or not owner.identities or day <= owner.baseline["s"]
                or "腾讯收盘" in client.blocked or "腾讯收盘复核" in client.blocked):
            return None
        ranges.resume_from = match[2]
    if row:
        # Consume before I/O so a restart cannot create an endless retry.
        # The pre-open check always uses its full, freshly computed target set.
        with db:
            db.execute("DELETE FROM metadata WHERE name=?", (tag,))
    count = reconcile(owner, db, day, refs, client, stamp, ranges=ranges)
    if scheduled and step == 3 and ranges.interrupted:
        not_before = stamp + 3600
        until = getattr(client, "retry_at", None)
        if type(until) in (int, float) and not_before < until < 10**12:
            not_before = ceil(until)
        with db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                       (tag, f"{not_before} {ranges.interrupted}"))
        logging.getLogger("feeds").info("%s 成交量复核请求中断，保留已核结果，下次从中断批次续查", day)
    return count


def reconcile(owner, db, day, refs, client, stamp, *, ranges=None):
    """Only request rechecks for disputed, unconfirmed volumes on this session."""
    if (day <= owner.baseline["s"] or owner.identity_day != day or not owner.identities
            or owner.directory_error or owner.identity_missing
            or "腾讯收盘" in client.blocked or "腾讯收盘复核" in client.blocked):
        return 0
    before = identities.stamp(owner.path)
    targets = _targets(owner, db, day, refs, ranges=ranges is not None)
    if not targets:
        return 0
    dated, book = identities.directory(owner.path, day, exact=True)
    if dated != day or any(book.get(issue.ticker) != issue for _, issue, _ in targets.values()):
        raise ValueError("复核成交量时缺少对应交易日的证券身份")
    candidates = _range_candidates(owner, day, targets, ranges.review) if ranges is not None else {}
    lower = ranges.resume_from if ranges is not None else ""
    codes = sorted(code for code, (row, issue, ref) in targets.items()
                   if code >= lower and (_near(row, ref) or issue.ticker in candidates))
    close = session_close(day)
    proofs = []
    for start in range(0, len(codes), 75):
        batch = {c: targets[c][1].ticker for c in codes[start:start + 75]}
        try:
            body, _ = client.get("腾讯收盘复核", "https://qt.gtimg.cn/q=" +
                                 ",".join("us" + c for c in batch), delay=.55)
        except Unavailable:
            if ranges is not None:
                ranges.interrupted = codes[start]
            break
        prints = parse_closing_quotes(body, day, batch, with_listing=True)
        rows, empty = parse_quotes(body, close, batch, issues=book)
        counts = Counter(r.ticker for r in rows)
        for bar in rows:
            key = bar.ticker
            row, issue, ref = targets[qq_code(key)]
            result = prints.get(key)
            if (counts[key] != 1 or key in empty or not result
                    or result["suffix"] != closing_proof.market_suffix(issue.exchange_code, day)
                    or result["volume"] != bar.volume or bar.volume != ref.volume
                    or result["price"] != bar.close or bar.day != day):
                continue
            proof = _receipt(row, issue, ref, bar, result, candidates)
            if not proof:
                continue
            entry = (row["seq"], key, day, issue.sid, bar.close, int(row["volume"]),
                     int(bar.volume), int(ref.volume), stamp, proof)
            if row["high"] != bar.high or row["low"] != bar.low:
                ranges.before = before
                ranges.rows.append((issue, ref, entry, result["time"]))
            else:
                proofs.append((entry, result["time"]))
    return _save(owner, db, before, _ordered_volumes(owner, day, proofs))


def _ordered_volumes(owner, day, proofs):
    """A later fetch can carry an older print. Same-time size corrections are valid."""
    if not proofs:
        return []
    # Read once after all network calls. Compare the vendor's regular-session
    # timestamps, never the time the response reached this machine.
    try:
        archive = read_closing_archive(owner.data_root / "screening/closing_quotes" / (day + ".json"))
    except (OSError, ValueError, RecursionError):
        logging.getLogger("feeds").warning("%s 收盘记录不可读，成交量仅按双源核验", day)
        archive = {}
    accepted = []
    for entry, printed in proofs:
        _, key, _, sid, _, _, shares, *_ = entry
        prior = archive.get(key[2:])
        if (valid_print(prior, day) and prior.get("securityId") == sid
                and prior["time"] > printed and prior["volume"] != shares):
            continue
        accepted.append(entry)
    return accepted


def _save(owner, db, before, proofs):
    if proofs:
        if identities.stamp(owner.path) != before:
            raise ValueError("成交量复核期间证券身份已发生变化")
        with db:
            db.executemany("""INSERT INTO volume_proofs
                (seq,ticker,day,sid,price,original,confirmed,reference,checked,proof)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", proofs)
    return len(proofs)


def confirmed_quotes(snapshot, day, quotes):
    """Rebind only the exact early observation. An unrelated price or print still vetoes."""
    path = getattr(snapshot, "dbfile", None)
    if not path or not path.is_file() or not getattr(snapshot, "version", 0):
        return quotes
    revision = getattr(snapshot, "volume_revision", 0)
    with store.connect(path) as db:
        # A delayed first bar is bound to its append sequence, even if the
        # separate volume-only correction counter has never advanced.
        quotes = late_print.project(db, snapshot, day, quotes)
        if not revision or not quotes:
            return quotes
        result = quotes.copy()
        table = store.observed_bars(db, snapshot.issues, revision)
        for key, sid, price, initial, final, proof in db.execute(f"""
                SELECT v.ticker,v.sid,v.price,v.original,v.confirmed,v.proof
                FROM volume_proofs v JOIN {table} b ON b.seq=v.seq AND b.volume=v.confirmed
                JOIN bars raw ON raw.seq=v.seq AND raw.volume=v.original
                WHERE v.day=? AND v.revision<=? AND v.seq<=?""", (day, revision, snapshot.version)):
            entry = quotes.get(key[2:])
            if (entry and valid_print(entry, day) and entry.get("securityId") == sid
                    and entry["price"] == price and entry["volume"] == initial):
                evidence = json.loads(proof)
                if entry["time"] <= evidence["time"]:
                    result[key[2:]] = dict(entry, time=evidence["time"], volume=final)
    return result
