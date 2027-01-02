"""Resolve missing regular sessions without inventing a bar from a previous price."""
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
from pathlib import Path
import re
import time as clock
from xml.etree import ElementTree

import close_review
import cta_review
import daily_store as store
from daily_sources import (BatchDeferred, Feeds, Unavailable, market_suffix, parse_quotes, qq_code,
                           quote_labels_match, quote_matches)
from market_sessions import DELAY, ET as ET, calendar, session_close
import market_cap
from quote_identity import valid_print
import screen_data
import security_master as ids

LOG = logging.getLogger("daily")
NS = "{http://www.nasdaqtrader.com/}"
RAW_LIMIT = 32

# Dated T12 label pairs in the Nasdaq Trader halt RSS and nasdaqtraded.txt.
# These labels omit or change an issuer/class term. Never reuse the exception
# for a different event, market, registry entry, or security type.
HALT_LABELS = {
    # The former Class A shares converted to common stock under the same symbol.
    # https://www.sec.gov/Archives/edgar/data/2058349/000121390026110502/ea0308323-8k12b_etoiles.htm
    "s:EFTY": ("2025-10-03", "19:50:00", "equity_candidate", 2058349,
               "Etoiles Capital Group Co., Ltd. - Common Stock", "Etoiles Capital Group Cl A OS"),
    # HCHL is the listed Class A. Nasdaq's halt announcement uses the issuer alone.
    # https://www.sec.gov/Archives/edgar/data/2046656/000121390025097727/ea0252074-02.htm
    # https://ir.nasdaq.com/news-releases/news-release-details/nasdaq-halts-happy-city-holdings-ltd
    "s:HCHL": ("2026-06-11", "19:50:00", "equity_candidate", 2046656,
               "Happy City Holdings Limited - Class A Ordinary shares", "Happy City Holdings Limited"),
    # https://www.sec.gov/Archives/edgar/data/1998056/000149315224038276/form424b5.htm
    "s:PC": ("2025-10-16", "19:50:00", "equity_candidate", 1998056,
             "Premium Catering (Holdings) Limited - Ordinary Shares", "Premium Catering Hold Ltd OS"),
    # https://www.sec.gov/Archives/edgar/data/1084201/000119312526194394/sva-20241231.htm
    "s:SVA": ("2019-02-22", "16:02:01", "equity_candidate", 1084201,
              "Sinovac Biotech, Ltd. - Ordinary Shares (Antigua/Barbudo)", "Sinovac Biotech, Ltd Ord Shrs"),
    # https://www.sec.gov/Archives/edgar/data/1901203/000121390026116411/ea0311046-10q_cnhealthy.htm
    "s:UCFIW": ("2025-10-01", "11:28:10", "warrant", 1901203,
                "CN Healthy Food Tech Group Corp. - Warrant", "CN Healthy Food Tech Warrant"),
}


def same_issuer(local, short):
    # Abbreviations in Nasdaq's halt feed are common. An identical opening
    # phrase (e.g. "Bank of") does not identify the rest of the issuer.
    aliases = {"hldgs": "holdings", "grp": "group", "tech": "technology",
               "ltd": "limited", "incorporated": "inc", "corporation": "corp",
               "intl": "international", "finl": "financial", "co": "company"}
    classes = re.compile(r"\b(cl|class|series)\.?\s+([a-z0-9]+(?:-[a-z0-9]+)?)\b")
    local, short = ids.clean(local), ids.clean(short)
    # Interpret abbreviations only against the directory's explicit instrument
    # type. Preserve the class letter, including when it follows the type.
    if re.search(r"\bordinary shares$", local):
        if not classes.search(short):
            short = re.sub(r"\b([a-z]) ord sh(?:rs|s)?$", r"class \1 ordinary shares", short)
            short = re.sub(r"\bord ([a-z])$", r"class \1 ordinary shares", short)
        short = re.sub(r"\bord (?=cl [a-z] ord$)", "", short)
        short = re.sub(r"\b(?:os|ord(?: sh(?:rs|s)?)?)$", "ordinary shares", short)
        if re.search(r"\bcommon (?:stock|shares?)$", short):
            return False
    elif re.search(r"\bcommon (?:stock|shares)$", local):
        short = re.sub(r"\bcmn ([a-z]) shares$", r"class \1 common shares", short)
        short = re.sub(r"\b(?:cs|common stk)$", "common stock", short)
        if re.search(r"\bordinary shares?$", short):
            return False
    elif ads := re.search(r"\bamerican deposit[oa]ry shares?$", local):
        short = re.sub(r"\bads$", ads.group(), short)

    def words(name):
        series = [(kind == "series", value) for kind, value in classes.findall(name)]
        name = re.sub(r"['’]", "", classes.sub(" ", name))
        tokens = [aliases.get(w, w) for w in re.findall(r"[^\W_]+", name) if w not in {"the", "and", "of"}]
        while tokens and tokens[-1] in {"stock", "common", "ordinary", "sh", "shs", "share", "shares",
                                        "limited", "inc", "corp", "company", "plc"}:
            tokens.pop()
        return tokens, series

    a, x = words(local)
    b, y = words(short)
    generic = {"bank", "bancorp", "holdings", "group", "financial", "national", "international"}
    return a == b and x == y and len("".join(w for w in a if w not in generic)) >= 3


def parse_halts(payload, day, stamp, *, deletions):
    """Require positive exchange evidence spanning the entire trading session."""
    if not payload or len(payload) > 1_048_576 or b"<!" in payload.replace(b"<![CDATA[", b""):
        raise ValueError("交易暂停文件格式异常")
    root = ElementTree.fromstring(payload.decode("utf-8-sig"))
    channel = root.find("channel")
    if (root.tag != "rss" or len(root.findall("channel")) != 1
            or channel.findtext("title") != "NASDAQTrader.com"
            or channel.findtext("description") != "NASDAQ Trade Halts"):
        raise ValueError("交易暂停文件来源不匹配")
    asof = parsedate_to_datetime(channel.findtext("pubDate", ""))
    rows = channel.findall("item")
    if (asof.tzinfo is None or asof < session_close(day) or not -900 <= stamp - asof.timestamp() <= 3600
            or int(channel.findtext(NS + "numItems", "-1")) != len(rows) or len(rows) > 5000):
        raise ValueError("交易暂停文件时间或条数不匹配")
    session = date.fromisoformat(day)
    seen = Counter(node.findtext(NS + "IssueSymbol") for node in rows)
    digest = hashlib.sha256(payload).hexdigest()
    result = {}
    for row in rows:
        fields = {child.tag.removeprefix(NS): (child.text or "").strip()
                  for child in row if child.tag.startswith(NS)}
        symbol = fields.get("IssueSymbol", "")
        if (not re.fullmatch(r"[A-Z][A-Z0-9]{0,6}", symbol) or seen[symbol] != 1
                or row.findtext("title") != symbol or not fields.get("IssueName")
                or len(fields) != sum(c.tag.startswith(NS) for c in row)):
            continue
        try:
            start = datetime.strptime(fields["HaltDate"], "%m/%d/%Y").date()
            at = time.fromisoformat(re.sub(r"\s+\.", ".", fields["HaltTime"]))
            resume = (fields["ResumptionDate"], fields["ResumptionQuoteTime"], fields["ResumptionTradeTime"])
        except (KeyError, ValueError):
            continue
        if at.tzinfo or start > session or (start == session and at >= time(9, 30)):
            continue
        if deletions:
            # D is a deletion, not a resumption. Accept only the pre-open
            # deletion marker following a halt that started on an earlier date.
            if (fields.get("Mkt") != "Q" or fields.get("ReasonCode") != "D" or start >= session
                    or resume != (session.strftime("%m/%d/%Y"), "00:00:01", "00:00:01")):
                continue
        elif (fields.get("Market") != "NASDAQ" or fields.get("ReasonCode") != "T12"
              or resume != ("", "", "")):
            continue
        result["s:" + symbol] = dict(day=day, start=start.isoformat(), at=at.isoformat(),
                                     symbol=symbol, name=fields["IssueName"], code=fields["ReasonCode"],
                                     published=int(asof.timestamp()), sha256=digest)
    return result


def _state(db, day):
    row = db.execute("SELECT value FROM metadata WHERE name=?", ("halts:" + day,)).fetchone()
    return json.loads(row[0]) if row else {"proofs": {}}


def _matches(key, issue, proof, day):
    # A current Nasdaq listing cannot certify a pre-transfer Nasdaq halt.
    issue = ids.listing_at(issue, day)
    if (not isinstance(proof, dict)
            or not all(isinstance(proof.get(f), str) and proof[f] for f in ("name", "symbol", "day", "start"))
            or not issue or issue.status or issue.exchange_code != "Q" or issue.ticker != key
            or not issue.sid or proof.get("sid", issue.sid) != issue.sid
            or not issue.start <= proof["start"] <= day or proof["day"] != day
            or key != "s:" + proof["symbol"]):
        return False
    if same_issuer(issue.name, proof["name"]):
        return True
    if proof.get("code") != "T12" or key not in HALT_LABELS:
        return False
    start, at, category, cik, full, label = HALT_LABELS[key]
    return (proof["start"] == start and proof.get("at") == at and issue.category == category
            and issue.cik in (None, cik)
            and ids.clean(issue.name) == ids.clean(full) and ids.clean(proof["name"]) == ids.clean(label))


def _complete_halt(proof, day):
    """Recheck the fields retained from a full-session T12 or pre-open deletion."""
    try:
        start, code, published = proof["start"], proof["code"], proof["published"]
        at = time.fromisoformat(proof["at"])
        close = session_close(day)
        # A dated RSS check can run overnight until the next session rolls.
        # Its download-time freshness check cannot be repeated on an archive.
        _, _, rollover = calendar(day[:4] + "-01-01", close + DELAY)
        return (code in ("T12", "D") and date.fromisoformat(start).isoformat() == start
                and not at.tzinfo and at.isoformat() == proof["at"]
                and (start < day or (code == "T12" and start == day and at < time(9, 30)))
                and type(published) is int and close.timestamp() <= published < rollover.timestamp() + 900
                and re.fullmatch(r"[A-Z][A-Z0-9]{0,6}", proof["symbol"])
                and re.fullmatch(r"[a-f0-9]{64}", proof["sha256"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def confirmed(db, day, book, *, strict=False):
    """Only attest to the observed identity on this date. Never create a price."""
    proofs = _state(db, day)["proofs"]
    return {k for k, proof in proofs.items() if _matches(k, book.get(k), proof, day)
            and book[k].sid == proof.get("sid") and (not strict or _complete_halt(proof, day))}


def empty_receipts(db, day):
    """An absent binding is a legacy receipt. A broken pair cannot authorize a release."""
    return dict(db.execute("""
        SELECT q.ticker,CASE WHEN i.retry<>q.retry THEN '' ELSE i.result END
        FROM checked q LEFT JOIN checked i
          ON q.day=i.day AND q.ticker=i.ticker AND i.source='quote_sid'
        WHERE q.day=? AND q.source='quote' AND q.result='empty' ORDER BY q.ticker""", (day,)))


def confirmed_empty(db, day, book):
    """Keep unbound legacy receipts only when the master shows no other issuer."""
    receipts = empty_receipts(db, day)
    if not book:
        return {key for key, sid in receipts.items() if not sid}
    valid, legacy = set(), set()
    for key, sid in receipts.items():
        issue = book.get(key)
        if (not issue or issue.status or not issue.sid or getattr(issue, "ticker", key) != key
                or getattr(issue, "start", "") > day):
            continue
        if sid is None:
            legacy.add(key)
        elif sid == issue.sid:
            valid.add(key)
    if legacy:
        # A reviewed rename keeps its ID. A reissue has two distinct firms,
        # even when the prior catalog was restored without dated observations.
        filename = db.execute("PRAGMA database_list").fetchone()[2]
        if filename and (path := ids.path_for(filename)).is_file():
            with store.connect(path) as master:
                legacy.difference_update(k for k, in master.execute("""
                    SELECT ticker FROM firms WHERE start<=? GROUP BY ticker HAVING count(*)>1""", (day,)))
    return valid | legacy


def dated_prints(root, day, book, keys):
    """The archive filename alone does not date the vendor's last transaction."""
    records = screen_data.read_closing_archive(Path(root) / "closing_quotes" / (day + ".json"))
    return {k: records[k[2:]] for k in keys if k.startswith("s:") and k in book and book[k].sid
            and not book[k].status and getattr(book[k], "start", "") <= day
            and getattr(book[k], "ticker", k) == k
            and valid_print(records.get(k[2:]), day) and records[k[2:]].get("securityId") == book[k].sid}


def retained_trade(key, day, issue, raw):
    """Positive evidence can veto a no-trade label. It cannot supply a missing bar."""
    if not raw or not issue:
        return None
    try:
        sid, captured, pair = json.loads(raw)
        if (issue.status or issue.ticker != key or issue.start > day or not sid or sid != issue.sid
                or type(captured) not in (int, float)
                or not isinstance(pair, list) or len(pair) != 2
                or any(type(v) not in (int, float) or not 0 < v <= market_cap.MAX_USD for v in pair)
                or not float(pair[1]).is_integer()):
            return None
        moment = datetime.fromtimestamp(captured, tz=timezone.utc)
        if market_cap._fetch_window(moment, day):
            return pair
    except (ValueError, TypeError, ArithmeticError, RecursionError, OSError, AttributeError):
        return None


def retained_trades(db, day, book, keys):
    """Do not forget the last verified print when the one-slot cache rolls."""
    if not keys:
        return set()
    return {key for key, raw in db.execute(
        "SELECT ticker,result FROM checked WHERE day=? AND source='history_close'", (day,))
        if key in keys and retained_trade(key, day, book.get(key), raw)}


def same_issue_quantity(key, day, issue, sid):
    return bool(sid and issue and not issue.status and issue.sid == sid
                and issue.ticker == key and issue.start <= day)


def quantity_objections(db, day, book, keys):
    """A partial positive quote can veto absence, never supply a trade or its value."""
    return {key for key, sid in db.execute(
        "SELECT ticker,result FROM checked WHERE day=? AND source='quote_positive'", (day,))
        if key in keys and same_issue_quantity(key, day, book.get(key), sid)}


def rejected_conflicts(raw, sid):
    """A real same-listing contradiction differs from an unmatched vendor name."""
    try:
        saved, reasons = json.loads(raw)
        if saved == sid and isinstance(reasons, list):
            return {"zero_conflict", "price_or_size"}.intersection(reasons)
    except (TypeError, ValueError, RecursionError):
        pass
    return set()


def _differences(raw, sid, allowed):
    """Field-level evidence belongs only to its original security and day."""
    try:
        saved, fields = json.loads(raw)
        if sid and saved == sid and isinstance(fields, list) and set(fields) <= allowed:
            return set(fields)
    except (TypeError, ValueError, RecursionError):
        pass
    return set()


def quote_differences(raw, sid):
    return _differences(raw, sid, {"archive_close", "archive_volume", "batch_close", "batch_volume", "unclassified"})


def daily_differences(raw, sid):
    """Diagnostic field names only. A receipt cannot authorize a price or trade."""
    return _differences(raw, sid, {"open", "high", "low", "close", "volume", "unclassified"})


def compare_daily(bar, trade, limits):
    fields = set()
    if trade:
        if bar.close != trade["price"]:
            fields.add("close")
        if bar.volume != trade["volume"]:
            fields.add("volume")
    if limits is not None:
        for field, value in zip(("open", "high", "low"), limits, strict=True):
            if getattr(bar, field) != value:
                fields.add(field)
    return fields


def unresolved_quotes(db, day, book):
    """Bind saved trade disagreements to the security observed on this day."""
    conflicts = {key for key, raw in db.execute("""
        SELECT ticker,result FROM checked WHERE day=? AND source='quote_rejection'""", (day,))
        if key in book and book[key].sid and rejected_conflicts(raw, book[key].sid)}
    # A daily candle may already have contradicted an in-flight positive
    # print when a run stops before the screening archive is written.
    mismatched = {key for key, in db.execute("""
        SELECT ticker FROM checked WHERE day=? AND source='daily' AND result='mismatch'""", (day,))}
    if mismatched:
        conflicts.update(quantity_objections(db, day, book, mismatched))
    return conflicts


def independent_history(owner, db, day, keys):
    """Revalidate exact, dated Nasdaq receipts for a separate history source."""
    if not keys or day <= owner.baseline["s"] or owner.identity_missing or owner.directory_error:
        return {}
    try:
        return _independent_history(owner, db, day, keys)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
        LOG.warning("%s 独立补查的收盘依据不可读，保留原缺项", day)
        return {}


def _independent_history(owner, db, day, keys):
    pairs, captured = {}, {}
    for key, raw, rejection in db.execute("""
            SELECT x.ticker,h.result,r.result FROM checked x
            JOIN checked h ON h.day=x.day AND h.ticker=x.ticker AND h.source='history_close' AND h.result=x.result
            JOIN checked q ON q.day=x.day AND q.ticker=x.ticker AND q.source='quote'
            JOIN checked d ON d.day=x.day AND d.ticker=x.ticker AND d.source='daily'
            LEFT JOIN checked r ON r.day=x.day AND r.ticker=x.ticker AND r.source='quote_rejection'
            WHERE x.day=? AND x.source='history_exact' AND q.result='mismatch'
              AND d.result IN ('absent','close_conflict')""", (day,)):
        if key not in keys or key in cta_review.WI:
            continue
        issue = owner.identities.get(key)
        pair = retained_trade(key, day, issue, raw)
        if pair and not rejected_conflicts(rejection, issue.sid):
            pairs[key] = tuple(pair)
            captured[key] = json.loads(raw)[1]
    if not pairs:
        return {}
    dated, book = ids.directory(owner.path, day, exact=True)
    if dated != day:
        return {}
    review = close_review.read(db, day)
    denied = (close_review.conflicts(review, book=book).keys() | set(review.get("empty", ()))
              | confirmed(db, day, book) | quantity_objections(db, day, book, pairs))
    root = owner.data_root / "screening"
    prints = dated_prints(root, day, book, pairs)
    receipts = review.get("screenReceipts", {})
    path = close_review.late_path(root, day)
    entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
    batches, objections = {}, {}
    for key, when in captured.items():
        if key in book:
            batches.setdefault(when, {})[key] = {"name": book[key].name}
    for when, directory in batches.items():
        objections.update(market_cap.pending_objections(
            owner.path.parent / "market_caps", day, directory,
            ids.stamp(owner.path), store.volume_version(db), since=when))
    available = {}
    for key, pair in pairs.items():
        old, current, trade = book.get(key), owner.identities[key], prints.get(key)
        if (key in denied or not old or old.status or old.sid != current.sid or old.start > day
                or not ids.same_market(old, current, day)
                or objections.get(key, pair) != pair
                or not close_review.current_observations({key: pair}, captured[key], entries, receipts,
                                                         lambda _, sid=old.sid: sid)
                or trade and (trade["price"], trade["volume"]) != pair):
            continue
        available[key] = pair
    return available


@dataclass(frozen=True)
class Absences:
    bound_empty: set
    empty: set
    halted: set
    prior_only: set


def absences(db, day, book, review=None, *, root=None):
    """Keep the original receipts for audit and retry, but never certify a disputed absence."""
    if review is None:
        review = close_review.read(db, day)
    disputed = close_review.zero_pending(review, book=book)
    prior_only = close_review.prior_only(review, book=book)
    disputed.update(prior_only)
    empty = confirmed_empty(db, day, book)
    halted = confirmed(db, day, book)
    if (empty or halted) and book:
        disputed.update(retained_trades(db, day, book, empty | halted))
        disputed.update(quantity_objections(db, day, book, empty | halted))
        # A matching trade may arrive in the independent screen after the
        # updater finished. Keep the receipt but never certify that absence.
        if root is None:
            filename = db.execute("PRAGMA database_list").fetchone()[2]
            if filename:
                folder = Path(filename).parent
                root = folder.parent / "screening" if folder.name == "updates" else folder
        if root is not None:
            prints = dated_prints(root, day, book, empty | halted)
            disputed.update(k for k, r in prints.items() if r["volume"] > 0)
    return Absences(empty, empty - disputed, halted - disputed, prior_only)


def no_trade(db, day, book, review=None, *, root=None):
    result = absences(db, day, book, review, root=root)
    return result.empty, result.halted


def refused_prints(client, key, issue, day):
    """Only an empty list proves every rejected line belongs to another venue."""
    code = qq_code(key)
    venue = market_suffix(issue.exchange_code, day)
    lines = getattr(client, "refused_lines", {}).get(key)
    if not lines or not code or not venue or not issue.sid or issue.status or issue.start > day or issue.ticker != key:
        return None
    result = []
    for line in lines:
        row = screen_data.parse_closing_quotes(
            line, day, {code: key}, with_listing=True, with_english=True).get(key)
        if not row:
            return None
        if row["suffix"] == venue:
            result.append((line, row))
    return result


def _uncontested_day(client, key, code, issue, day, prior, daily_ranges):
    """A rejected quote never supplies a price or clears a previous disagreement."""
    refused = refused_prints(client, key, issue, day)
    if refused is None:
        return False
    for line, row in refused:
        if (not prior or not prior["volume"] or row["time"] >= prior["time"]
                or (row["price"], row["volume"]) != (prior["price"], prior["volume"])
                or not quote_matches(issue, day, key, code, row["suffix"], row["name"], english=row["english"])):
            return False
        # Use only a complete earlier range as a veto on the separate day.
        # The archived print itself contains just the close and share count.
        bars, _ = parse_quotes(line, session_close(day), {code: key}, issues={key: issue})
        if bars:
            candle = bars[0]
            limits = candle.open, candle.high, candle.low
            if daily_ranges.setdefault(key, limits) != limits:
                return False
    return True


def _check_batches(client, day, book, mapping, prints, positive, *, daily_ranges=None, independent=False):
    """Check this pass's closing prints in memory, before the screen archives them."""
    conflicts = set(client.rejected_quotes) if isinstance(client, Feeds) else set()
    if independent:
        for code, key in mapping.items():
            if key not in conflicts:
                continue
            rejected = refused_prints(client, key, book[key], day)
            if rejected is not None and not any(quote_matches(
                    book[key], day, key, code, row["suffix"], row["name"], english=row["english"])
                    for _, row in rejected):
                conflicts.remove(key)
    if daily_ranges is not None and conflicts:
        # A separate, dated day response carries its own listing identity.
        # Keep stricter checks for raw, third-party and no-trade decisions.
        for code, key in mapping.items():
            if key in conflicts and _uncontested_day(client, key, code, book[key], day, prints.get(key), daily_ranges):
                conflicts.remove(key)
    observed = {k: (r["price"], r["volume"]) for k, r in prints.items()}
    for batch in client.closing_batches:
        fresh = screen_data.parse_closing_quotes(batch, day, mapping, with_listing=True,
                                                  with_english=True, conflicts=conflicts)
        for key, value in fresh.items():
            issue = book[key]
            labels = value["name"], value["english"]
            if not quote_labels_match(issue, day, key, qq_code(key), value["suffix"], *labels):
                conflicts.add(key)
                continue
            if value["volume"] > 0:
                positive.add(key)
            pair = value["price"], value["volume"]
            if observed.setdefault(key, pair) != pair:
                conflicts.add(key)
            elif key not in prints and any(s.strip() and not re.search(r"[\u3400-\u9fff]", s) for s in labels):
                # A fresh substitute for an archived print requires an actual
                # issuer label, plus a unique dated code and the exact market.
                prints[key] = dict(value, securityId=issue.sid)
    # No ordering of the same batches may rescue contradictory receipts.
    positive.update(conflicts)
    for key in conflicts:
        prints.pop(key, None)


def recovery_prints(owner, client, day, book, keys, *, refreshed=None, daily_ranges=None, independent=False):
    """Apply the in-flight close as well as previously archived evidence."""
    prints = dated_prints(owner.data_root / "screening", day, book, keys)
    if day != owner.identity_day or not book or not getattr(client, "closing_batches", ()):
        return prints, set()
    codes = Counter(qq_code(k) for k in book.keys() | owner.universe["s"])
    mapping = {qq_code(k): k for k in keys if k in book and qq_code(k) and codes[qq_code(k)] == 1}
    positive = set()
    archived = set(prints)
    _check_batches(client, day, book, mapping, prints, positive, daily_ranges=daily_ranges, independent=independent)
    if refreshed is not None:
        # Only a positive new print agreeing with the dated, SID-bound archive
        # can resolve a previous conflict. _check_batches removes rejected rows.
        refreshed.update(archived & positive & prints.keys())
    # Rejected or contradictory rows were removed from prints. Never mistake
    # that removal for a session without contrary evidence.
    return prints, positive - prints.keys()


def _check_feed(plan, client, missing, targets, excluded):
    db, day, book = plan.db, plan.day, plan.owner.identities
    state = _state(db, day)
    proofs = state["proofs"]
    candidates = state.get("candidates", {})
    for key in excluded:
        proofs.pop(key, None)
        candidates.pop(key, None)

    def promote():
        # A successful feed is fetched only once. Another ticker can become
        # eligible later, even after restart, but only for the same issue.
        for key in targets & candidates.keys():
            proof = candidates.pop(key)
            if proof.get("sid") == book[key].sid and _matches(key, book[key], proof, day):
                proofs[key] = proof

    promote()
    now = int(clock.time())
    # One request at most per pass and at least a minute between RSS requests,
    # including across process restarts. Never re-download a completed query.
    last = db.execute("SELECT value FROM metadata WHERE name='halt_fetch'").fetchone()
    unresolved = any(book[k].exchange_code == "Q" for k in targets - excluded - proofs.keys())
    if unresolved and "candidates" not in state:
        # Older successful downloads kept only the then-eligible tickers.
        # Recheck the feed once for an actual gap without losing prior proofs.
        state.pop("current", None)
        state.pop("deletions", None)
        state["candidates"] = candidates
    mode = next((name for name in ("current", "deletions") if not state.get(name)), None)
    if mode and unresolved and (not last or int(last[0]) + 61 <= now):
        with db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('halt_fetch',?)", (str(now),))
        try:
            body = client.halt_feed(day, deletions=mode == "deletions")
            data = parse_halts(body, day, int(clock.time()), deletions=mode == "deletions")
        except (Unavailable, ValueError, TypeError, OverflowError, ElementTree.ParseError):
            LOG.info("%s Nasdaq 停牌资料暂不可核验，保留缺项", day)
        else:
            state[mode] = True
            for key in (missing & data.keys()) - excluded - proofs.keys():
                if _matches(key, book[key], data[key], day):
                    candidates[key] = dict(data[key], sid=book[key].sid)
            promote()
    return state


def recovery_closes(owner, db, day, book, directory, *, require_current=False, strict=False):
    """Use one validated Nasdaq batch and the newest receipt for this day and SID.

    An empty entry blocks recovery but still contradicts a no-trade claim.
    The raw fallback also requires a matching observation in the current file.
    """
    folder = owner.path.parent / "market_caps"
    try:
        raw = (folder / "source.json").read_bytes()
        if strict and not raw:
            raise ValueError("原始收盘批次为空")
    except FileNotFoundError:
        raw = b""
    except OSError:
        if strict:
            raise
        raw = b""
    fresh = market_cap.cached_closes(folder, day, directory, raw=raw, strict=strict)
    captured = getattr(fresh, "captured", None)
    refs = {}
    with db:
        for key in directory:
            issue = book.get(key)
            quote = current = fresh.get(key)
            if issue and issue.sid:
                quote = owner._history_close(db, day, key, issue.sid, current, captured if current else None)
            if quote is not None:
                if require_current and (not current or tuple(quote) != tuple(current)):
                    quote = []
                refs[key] = quote
    return refs


def reconcile(plan, client, *, raw_only=False):
    """Check only unresolved absences, after the dated market file has arrived."""
    owner, day, db = plan.owner, plan.day, plan.db
    if ((not raw_only and not hasattr(client, "halt_feed")) or day <= owner.baseline["s"] or owner.identity_day != day
            or owner.identity_missing or owner.directory_error or not owner.identities):
        return
    book = owner.identities
    missing = {key for key in plan.missing if key.startswith("s:") and key in book
               and not owner.blocked(key, day) and market_cap.needs_repair(owner, key)}
    targets = {key for key in missing
               if all(plan.checked.get((key, source), ("",))[0] == "absent" for source in ("quote", "daily"))}
    carried = targets & plan.prior_only
    # Normal quote, day and third-party recovery must remain blocked. Only
    # a separately verified unadjusted source row may retain its volume.
    due = {k for k in carried - plan.halted - plan.disputed_empty
           if plan.checked.get((k, "raw"), ("", 0))[1] <= plan.stamp}
    if raw_only:
        # During a session roll only consult due requests and dated receipts.
        missing = targets & (plan.want("raw") | due)
        if not missing:
            return
    elif not targets:
        # A late trade can invalidate an earlier proof or an unpromoted
        # candidate even while one endpoint is unavailable this pass.
        state = _state(db, day)
        if not missing & (state["proofs"].keys() | state.get("candidates", {}).keys()):
            return
    identity = ids.stamp(owner.path)
    dated, original = ids.directory(owner.path, day, exact=True)
    if dated != day or any(original.get(k) != book[k] for k in missing):
        raise ValueError("补查日线时的交易日证券目录不一致")
    # review_day binds rejected quotes to the independent batch. Processing
    # a different ticker's raw fallback must not create a receipt for them.
    names = {k: {"name": book[k].name} for k in missing
             if not (plan.checked.get((k, "quote"), ("",))[0] == "mismatch"
                     and plan.checked.get((k, "daily"), ("",))[0] in ("absent", "close_conflict"))}
    references = recovery_closes(owner, db, day, book, names, require_current=True)
    prints = dated_prints(owner.data_root / "screening", day, book, missing)
    # A batch for unrelated symbols cannot substitute for the issue-bound
    # archive when the tape already established a price hold.
    due.intersection_update(prints)
    codes = Counter(qq_code(k) for k in book.keys() | owner.universe["s"])
    mapping = {qq_code(k): k for k in missing if qq_code(k) and codes[qq_code(k)] == 1}
    state = None
    if not raw_only:
        positive = {k for k, r in prints.items() if r["volume"] > 0} | references.keys()
        _check_batches(client, day, book, mapping, prints, positive)
        positive.update(quantity_objections(db, day, book, missing))
        state = _check_feed(plan, client, missing, targets - carried, positive | plan.prior_only)
    if identity != ids.stamp(owner.path):
        raise ValueError("交易暂停复核期间证券身份已变化")
    if state is not None:
        with db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("halts:" + day, json.dumps(state)))
        _, halted = no_trade(db, day, book, root=owner.data_root / "screening")
        plan.halted = halted & plan.missing

    # Some adjusted endpoints omit thin sessions. Only use a complete raw
    # candle when both dated closing records agree down to the share.
    eligible = {k for k in targets & references.keys() & prints.keys() if k not in plan.halted and references[k]
                and mapping.get(qq_code(k)) == k and prints[k]["volume"] == references[k][1] > 0
                and abs(prints[k]["price"] - references[k][0]) <= .0101}
    receipt = close_review.read(db, day).get("cta", {}) if eligible & due else {}
    approved = {k for k in eligible & due if prints[k]["price"] == references[k][0]
                and cta_review.matches_carried(receipt, day, k, book[k], *references[k])}
    attempts = 0
    for key in sorted((eligible & plan.want("raw")) | approved)[:RAW_LIMIT]:
        if "腾讯日线" in client.blocked:
            break
        try:
            options = {"issue": book[key]} if isinstance(client, Feeds) else {}
            rows = client.kline(key, day, book[key].exchange_code, raw=True, **options)
        except BatchDeferred:
            break
        except (Unavailable, ValueError, KeyError, TypeError, IndexError, OverflowError):
            attempts += 1
            plan.record([key], "raw", "failed", 3600)
            continue
        attempts += 1
        ref = prints[key]
        if (not rows or len(rows) != 1 or rows[0].ticker != key or rows[0].day != day
                or rows[0].source != "tencent" or not rows[0].valid()
                or (key in carried and not rows[0].open == rows[0].high == rows[0].low == rows[0].close)
                or rows[0].volume != ref["volume"] or rows[0].close != ref["price"]):
            plan.record([key], "raw", "unconfirmed", 21600)
            continue
        if identity != ids.stamp(owner.path):
            raise ValueError("未复权日线复核期间证券身份已变化")
        # Do not let a newer countercheck received during the request be
        # deleted by a successful append of an older observation.
        latest = owner._history_close(db, day, key, book[key].sid, references[key], None)
        if not latest or tuple(latest) != tuple(references[key]):
            continue
        if key in approved:
            # The price hold and the incoming vendor row must coexist in
            # the same committed snapshot, independent of arrival order.
            def check_hold(conn, count):
                if (count != 1 or identity != ids.stamp(owner.path)
                        or close_review.read(conn, day).get("cta") != receipt):
                    raise ValueError("待核价格的日线与 CTA 证据不一致")

            plan._append(rows, check_hold)
        else:
            plan.save(rows)
    return attempts
