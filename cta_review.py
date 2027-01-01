"""Check US consolidated end-of-day receipts against the exact listing edition."""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import logging
import re
from typing import NamedTuple

import close_review
import cta_summary
from daily_sources import Unavailable, make_bar
from market_sessions import ET, session_close
import security_master as ids

LOG = logging.getLogger("daily")
MARKETS = {"N": "NYSE", "A": "NYSE_MKT", "P": "ARCA", "F": "TXSE"}
# Dated NYSE when-issued markets, not ordinary KBR or regular-way TZIC.
# https://www.sec.gov/Archives/edgar/data/1357615/000114036126048343/ef20087755_ex99-1.htm
# The 2026-12-29 Nasdaq Trader directory and NYSE XNYS quotes identify
# distinct CQS and eSignal symbols. Never strip a general .V suffix.
WI = {
    "s:KBR.V": ("KBR, Inc.", 1357615, "KBRw", "KBR/I", "48242W114"),
    "s:TZIC.V": ("Trinzic, Inc.", 2101664, "TZICw", "TZIC/I", "89668A103"),
}


def symbol(key, issue, day):
    if (not issue or issue.status or not issue.sid or issue.ticker != key or issue.start > day
            or issue.exchange_code not in MARKETS or issue.category not in ("equity_candidate", "other")):
        return None
    if key in WI:
        name, cik, cqs, _, _ = WI[key]
        if (issue.exchange_code == "N" and issue.category == "equity_candidate" and issue.cik in (None, cik)
                and issue.start == "2026-12-29" and day <= "2026-12-31"
                and ids.clean(issue.name) == ids.clean(name + " Common Stock When-Issued")
                and issue.sid == ids.issue_id(key, issue.name, issue.category, "N", issue.start)):
            return cqs
        return None
    if re.fullmatch(r"s:[A-Z]{1,5}(?:\.[AB])?", key):
        return key[2:]
    return None


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("NYSE 重复字段")
    return fields


def _price(row, field):
    value = row[field]
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,14}(?:\.\d{1,8})?", value):
        raise ValueError("NYSE 报价字段异常")
    return Decimal(value)


class VerifiedOpen(NamedTuple):
    price: Decimal
    basis: str
    participant: str


class VerifiedSession(NamedTuple):
    price: Decimal
    basis: str
    participant: str
    shares: int


def _cross_market_size(key, day, total, shares):
    """The two NYSE records supply whole shares. CTA can only corroborate them."""
    if (day != "2026-12-31" or key not in WI or type(shares) is not int or not 0 < shares < 10**14
            or type(total) is not Decimal or not total.is_finite() or not 0 < total < 10**14
            or total.as_tuple().exponent != -6):
        return False
    if key == "s:KBR.V":
        return total == shares
    return (key == "s:TZIC.V" and total > shares and int(total) == shares
            and total.to_integral_value(rounding=ROUND_HALF_UP) == shares)


def confirm_nyse(raw, key, day, record) -> VerifiedOpen | VerifiedSession | None:
    """Check the exchange page against the tape. A zero quote size is never the daily total."""
    if record.previous or record.high is None or record.low is None:
        return None
    name, _, _, ticker, cusip = WI[key]
    data = json.loads(raw, object_pairs_hook=_unique)
    quote, history = data["quote"], data["quoteHistory"]
    if (data.get("errorMessages") or quote["exchg"] != "NYSE" or quote["dispname"] != ticker
            or not isinstance(history, dict) or history.get("symbol") != ticker or quote["cusip"] != cusip
            or ids.clean(quote["desc"]) != ids.clean(name.replace(",", "").replace(".", ""))):
        return None
    rows = history.get("historyList")
    if not isinstance(rows, list):
        return None
    historical_open = None
    seen = set()
    for row in rows:
        stamp = row.get("date") if isinstance(row, dict) else None
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}([/-])[0-9]{2}\1[0-9]{2}", stamp):
            return None
        try:
            trading_day = date.fromisoformat(stamp.replace("/", "-")).isoformat()
        except ValueError:
            return None
        if trading_day > day or trading_day in seen:
            return None
        seen.add(trading_day)
        if trading_day == day:
            if (tuple(_price(row, f) for f in ("high", "low", "close", "volume"))
                    != (record.high, record.low, record.close, record.volume)):
                return None
            historical_open = _price(row, "open")
            if not record.low <= historical_open <= record.high:
                return None
    # The quote is an English US Eastern wall clock, independent of the OS locale.
    close = session_close(day).astimezone(ET)
    weekday = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")[close.weekday()]
    prefix = f"{weekday}, December {close.day}, {close.year} "
    if not quote["time"].startswith(prefix):
        return None
    match = re.fullmatch(r"(0?[1-9]|1[0-2]):([0-5]\d):([0-5]\d) PM ET", quote["time"][len(prefix):])
    if not match:
        return None
    hour, minute, second = map(int, match.groups())
    stamp = close.replace(hour=12 + hour % 12, minute=minute, second=second)
    if (stamp < close or _price(quote, "last") != record.close
            or _price(quote, "volume") not in (0, record.volume)):
        return None

    # Only the two reviewed final when-issued sessions can use an opening
    # witnessed outside the listing market with a separate volume receipt.
    total = getattr(record, "consolidated_volume", None)
    if total is not None:
        shares = _price(quote, "volume")
        if (record.open is not None or historical_open is None or shares != record.volume
                or shares != int(shares) or not _cross_market_size(key, day, total, int(shares))
                or record.opening_witnesses != (("FINRA", historical_open),)):
            return None

    # A page with three explicit nulls needs both the listing participant
    # and the exact historical bar. Do not combine the two exceptions.
    fields = ("open", "high", "low")
    if any(k not in quote for k in fields):
        return None
    if any(quote[k] is None for k in fields):
        if (all(quote[k] is None for k in fields) and quote["volume"] == "0"
                and historical_open is not None and historical_open == record.open):
            return VerifiedOpen(historical_open, "history", "NYSE")
        return None

    opening, high, low = (_price(quote, k) for k in fields)
    if ((high, low) != (record.high, record.low)
            or (historical_open is not None and opening != historical_open)):
        return None
    if record.open is not None:
        return VerifiedOpen(opening, "quote", "NYSE") if record.open == opening else None
    # A different venue only corroborates the open when both NYSE
    # sections give the same OHLC and the daily total matches the tape.
    for venue, witnessed in record.opening_witnesses:
        if total is not None:
            # Both the exchange quote and the unique dated history row
            # agreed on the complete OHLC and identical positive integer size.
            if venue != "FINRA" or witnessed != historical_open:
                return None
            return VerifiedSession(historical_open, "quote_and_history", venue, int(shares))
        if historical_open == witnessed:
            return VerifiedOpen(historical_open, "quote_and_history", venue)
    return None


def _targets(plan):
    # Limit the public full-file check to actual gaps and suspect flat bars.
    keys = plan.missing | {r[0] for r in plan.db.execute(
        "SELECT ticker FROM bars WHERE day=? AND open=high AND high=low AND low=close AND volume>0",
        (plan.day,))}
    book = plan.owner.identities
    return {code: key for key in keys if (code := symbol(key, book.get(key), plan.day))}


def confirmed_when_issued(receipt, day, key, issue, *, shares=None):
    """Check the evidence committed with one temporary listing's source bar."""
    code = symbol(key, issue, day) if key in WI else None
    if not code or not isinstance(receipt, dict) or receipt.get("day") != day:
        return False
    try:
        proof = receipt["whenIssued"][key]
        if (not isinstance(receipt["previous"], dict) or key in receipt["previous"]
                or proof["securityId"] != issue.sid or proof["symbol"] != code
                or type(proof["line"]) is not int or proof["line"] < 3
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"])
                or not re.fullmatch(r"[0-9a-f]{64}", proof["nyseSHA256"])):
            return False
        # On the first session only the primary NYSE opening was supported.
        if day == "2026-12-29" and "openingBasis" not in proof and "openingParticipant" not in proof:
            return True
        basis, venue = proof["openingBasis"], proof["openingParticipant"]
        volume = proof.get("volumeProof")
        if "volumeProof" in proof or (day == "2026-12-31" and basis == "quote_and_history"):
            if (basis != "quote_and_history" or venue != "FINRA" or not isinstance(volume, dict)
                    or volume.get("source") != "nyse_quote_and_history"
                    or not isinstance(volume.get("consolidated"), str)
                    or not re.fullmatch(r"[0-9]{1,14}\.\d{6}", volume["consolidated"])
                    or not _cross_market_size(key, day, Decimal(volume["consolidated"]), volume.get("shares"))
                    or shares is not None and (type(shares) not in (int, float) or volume["shares"] != shares)):
                return False
            stamp = dict(proof)
            stamp.pop("receiptDigest", None)
            return proof.get("receiptDigest") == close_review.evidence_digest([day, key, receipt["sha256"], stamp])
        if "receiptDigest" in proof:
            return False
        if basis in ("quote", "history"):
            return venue == "NYSE"
        return (basis == "quote_and_history" and venue != "NYSE"
                and bool(re.fullmatch(r"[A-Z0-9_]{1,24}", venue)))
    except (KeyError, TypeError):
        return False


def matches_carried(receipt, day, key, issue, price, volume):
    """Veto a contradictory raw record. CTA alone never supplies a candle or its volume."""
    code = symbol(key, issue, day)
    if not code or key in WI or receipt.get("day") != day:
        return False
    try:
        proof = receipt["previous"][key]
        previous = proof["previous"]
        if (proof["securityId"] != issue.sid or proof["symbol"] != code
                or proof["market"] != MARKETS[issue.exchange_code]
                or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])
                or type(proof["line"]) is not int or proof["line"] < 3
                or not issue.start <= previous < day or date.fromisoformat(previous).isoformat() != previous):
            return False
        session_close(previous)
        # Tencent and Nasdaq must already agree to the share. Do not infer
        # either vendor's rounding method. Both truncation and rounding the
        # exact consolidated total must give that same positive integer.
        if not all(re.fullmatch(r"\d{1,13}\.\d{6}", proof[f]) for f in ("volume", "last")):
            return False
        total = Decimal(proof["volume"])
        return (type(volume) in (int, float) and 0 < volume == int(volume)
                and int(total) == volume == total.to_integral_value(rounding=ROUND_HALF_UP)
                and Decimal(proof["last"]) == Decimal(str(price)) > 0)
    except (InvalidOperation, KeyError, ValueError, TypeError, OverflowError):
        return False


def market_match(receipt, bar, issue):
    """Corroborate a new market-file row. CTA never supplies the open."""
    key, day = bar.ticker, bar.day
    code = symbol(key, issue, day)
    if not code or key in WI or not isinstance(receipt, dict) or receipt.get("day") != day:
        return False
    try:
        proof = receipt["regular"][key]
        if (key in receipt["previous"] or proof["securityId"] != issue.sid or proof["symbol"] != code
                or proof["market"] != MARKETS[issue.exchange_code] or type(proof["line"]) is not int
                or proof["line"] < 3 or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])):
            return False
        for name in ("high", "low", "close", "volume"):
            if not re.fullmatch(r"\d{1,14}\.\d{6}", proof[name]):
                return False
        return (0 < bar.volume == int(Decimal(proof["volume"]))
                and all(Decimal(proof[f]) == Decimal(str(getattr(bar, f))) for f in ("high", "low", "close")))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


_FINAL_WI = "2026-12-31"
_UPGRADE_TAG = "cta_wi_cross:" + _FINAL_WI


def upgrade_due(db, day, review, step, stamp):
    """One retry of the superseded parser, without advancing the checkpoint."""
    if (day != _FINAL_WI or step != 3 or review.get("step") != 3
            or type(review.get("checked")) is not int or not 0 < review["checked"] <= stamp - 61):
        return False
    marks = dict(db.execute("SELECT name,value FROM metadata WHERE name IN (?,?)",
                            ("cta_attempt:" + day, _UPGRADE_TAG)))
    return marks == {"cta_attempt:" + day: "3"}


def _response_status(client):
    status = getattr(client, "last_status", None)
    return str(status) if type(status) is int and 100 <= status <= 599 else "未知"


def check(plan, client, review, step, *, dated_only=False, need_regular=False):
    """Keep one dated decision. A network miss never certifies a price or an absence."""
    owner, db, day = plan.owner, plan.db, plan.day
    if (step < 3 or owner.identity_day != day or owner.identity_missing or owner.directory_error
            or day <= owner.baseline["s"] or not hasattr(client, "consolidated")):
        return
    done = review.get("cta")
    upgrade = not dated_only and upgrade_due(db, day, review, step, plan.stamp)
    if done and not upgrade and not done.get("retry"):
        # Early receipts were sufficient to withhold a price, but did not
        # store the market. Revalidate the identical file once at the final
        # checkpoint before accepting an independently supplied raw row.
        legacy = any(k in plan.missing and (not isinstance(p, dict) or not p.get("market"))
                     for k, p in done["previous"].items())
        # A previous parser could discard a differing primary low before
        # checking the exchange page, leaving neither a decision nor a retry.
        unresolved = not dated_only and any(
            k not in done["whenIssued"] and k not in done["previous"]
            and symbol(k, owner.identities.get(k), day) for k in plan.missing & WI.keys())
        if step < 4 or not (legacy or unresolved or (need_regular and "regular" not in done)):
            return
    targets = _targets(plan)
    if upgrade and done:
        # Existing receipts are immutable. Without a receipt the old parser
        # may have rejected the entire file, so recheck all normal targets.
        targets = {s: k for s, k in targets.items() if k in WI and k in plan.missing
                   and k not in done["whenIssued"] and k not in done["previous"]}
    if not targets:
        return
    # At most one transfer per checkpoint, including across restarts.
    tag = "cta_attempt:" + day
    last = db.execute("SELECT value FROM metadata WHERE name=?", (tag,)).fetchone()
    if last and int(last[0]) >= step and not upgrade:
        return
    identity = ids.stamp(owner.path)
    edition, book = ids.directory(owner.path, day, exact=True)
    if edition != day or any(book.get(k) != owner.identities[k] for k in targets.values()):
        raise ValueError("CTA 复核前证券目录不一致")
    with db:
        if not upgrade:
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (tag, str(step)))
        if day == _FINAL_WI and step == 3:
            # Mark both fresh runs and upgrades, even if the transfer fails.
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (_UPGRADE_TAG, str(step)))
    symbols = {s: MARKETS[book[k].exchange_code] for s, k in targets.items()}
    try:
        payload = client.consolidated(day)
    except (Unavailable, ValueError, InvalidOperation):
        LOG.info("%s CTA 日结获取失败，响应状态 %s", day, _response_status(client))
        return
    if not payload:
        LOG.info("%s CTA 日结未返回文件，响应状态 %s", day, _response_status(client))
        return
    try:
        history_symbols = {s for s, k in targets.items() if not dated_only and k in WI and k in plan.missing}
        regular = {s for s, k in targets.items() if k in plan.missing and k not in WI}
        results = cta_summary.parse(payload, day, symbols, history_symbols=history_symbols,
                                    regular_symbols=regular)
    except (ValueError, InvalidOperation) as exc:
        # Log only the parser's own diagnostic, never arbitrary response text.
        reason = str(exc)
        if not re.fullmatch(r"CTA [\u4e00-\u9fff0-9 、]{1,64}", reason):
            reason = "格式或数值异常"
        size = len(payload) if isinstance(payload, bytes) else 0
        LOG.info("%s CTA 日结解析失败，%d 字节，%s", day, size, reason)
        return
    digest = hashlib.sha256(payload).hexdigest()
    del payload
    if done and done["sha256"] != digest:
        LOG.warning("%s CTA 日结版本发生变化，保留原核验", day)
        return
    previous = dict(done["previous"]) if done else {}
    accepted = dict(done["whenIssued"]) if done else {}
    regular = dict(done.get("regular", {})) if done else {}
    retry = bool(upgrade and done and done.get("retry"))
    bars = []
    for cqs, record in results.items():
        key = targets[cqs]
        issue = book[key]
        proof = dict(securityId=issue.sid, line=record.line, symbol=cqs)
        if record.previous:
            if record.previous >= issue.start:
                previous[key] = dict(proof, market=symbols[cqs], previous=record.previous,
                                     last=str(record.close), volume=str(record.volume))
            continue
        if key not in WI:
            regular[key] = dict(proof, market=symbols[cqs], high=str(record.high), low=str(record.low),
                                close=str(record.close), volume=str(record.volume))
            continue
        if (dated_only or key not in WI or key not in plan.missing or key in plan.halted or key in plan.disputed_empty
                or plan.checked.get((key, "quote"), ("",))[0] == "empty" or owner.blocked(key, day)):
            continue
        try:
            raw = client.nyse_when_issued(WI[key][3])
            opening = confirm_nyse(raw, key, day, record) if raw else None
            if not opening:
                retry = True
                continue
            shares = opening.shares if isinstance(opening, VerifiedSession) else record.volume
            bar = make_bar(key, day, opening.price, record.high, record.low, record.close, shares, "cta_nyse")
            if not bar or not owner.history_matches(db, client, key, day, [bar]):
                retry = True
                continue
        except (Unavailable, KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError,
                InvalidOperation):
            retry = True
            continue
        bars.append(bar)
        accepted[key] = dict(proof, nyseSHA256=hashlib.sha256(raw).hexdigest(),
                             openingBasis=opening.basis, openingParticipant=opening.participant)
        if isinstance(opening, VerifiedSession):
            entry = accepted[key]
            entry["volumeProof"] = dict(source="nyse_quote_and_history", shares=opening.shares,
                                        consolidated=str(record.consolidated_volume))
            entry["receiptDigest"] = close_review.evidence_digest([day, key, digest, entry])
    receipt = dict(day=day, sha256=digest, previous=previous, whenIssued=accepted, retry=retry, regular=regular)
    if upgrade and done:
        # An old receipt lacking regular-market proofs still needs the full
        # file at the final checkpoint. Do not turn missing into an empty set.
        receipt = dict(done, whenIssued=accepted, retry=retry)

    def commit(conn, count):
        if identity != ids.stamp(owner.path):
            raise ValueError("CTA 复核期间证券目录发生变化")
        if count != len(bars):
            raise ValueError("临时证券日线与已核对的缺项不符")
        close_review.write(conn, day, dict(review, cta=receipt))

    plan.save(bars, before_commit=commit)
    review["cta"] = receipt
    plan.prior_only = close_review.prior_only(review, book=book)
