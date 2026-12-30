"""Resolve missing regular sessions without inventing a bar from a previous price."""
from collections import Counter
from datetime import date, datetime, time
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import re
import time as clock
from xml.etree import ElementTree

import close_review
import daily_store as store
from daily_sources import SUFFIX, Unavailable, qq_code
from market_sessions import ET as ET, session_close
import market_cap
from quote_identity import valid_print
import screen_data
import security_master as ids

LOG = logging.getLogger("daily")
NS = "{http://www.nasdaqtrader.com/}"


def same_issuer(local, short):
    # Abbreviations in Nasdaq's halt feed are common. An identical opening
    # phrase (e.g. "Bank of") does not identify the rest of the issuer.
    aliases = {"hldgs": "holdings", "grp": "group", "tech": "technology",
               "ltd": "limited", "incorporated": "inc", "corporation": "corp",
               "intl": "international", "finl": "financial", "co": "company"}
    classes = re.compile(r"\b(cl|class|series)\.?\s+([a-z0-9]+(?:-[a-z0-9]+)?)\b")

    def words(name):
        name = ids.clean(name)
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
    return (issue and not issue.status and issue.exchange_code == "Q" and issue.ticker == key
            and issue.sid and issue.start <= proof["start"] <= day and proof["day"] == day
            and key == "s:" + proof["symbol"] and same_issuer(issue.name, proof["name"]))


def confirmed(db, day, book):
    """Only attest to the observed identity on this date. Never create a price."""
    proofs = _state(db, day)["proofs"]
    return {k for k, proof in proofs.items() if _matches(k, book.get(k), proof, day)
            and book[k].sid == proof["sid"]}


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


def no_trade(db, day, book, review=None):
    """Keep the original receipts for audit and retry, but never certify a disputed absence."""
    if review is None:
        review = close_review.read(db, day)
    disputed = {k for k, item in review.get("zeroPending", {}).items()
                if not item.get("securityId") or k not in book or item["securityId"] == book[k].sid}
    empty = confirmed_empty(db, day, book)
    return empty - disputed, confirmed(db, day, book) - disputed


def _check_feed(plan, client, targets, excluded):
    db, day, book = plan.db, plan.day, plan.owner.identities
    state = _state(db, day)
    proofs = state["proofs"]
    for key in excluded.intersection(proofs):
        del proofs[key]
    now = int(clock.time())
    # One request at most per pass and at least a minute between RSS requests,
    # including across process restarts. Never re-download a completed query.
    last = db.execute("SELECT value FROM metadata WHERE name='halt_fetch'").fetchone()
    mode = next((name for name in ("current", "deletions") if not state.get(name)), None)
    if (mode and any(book[k].exchange_code == "Q" for k in targets - excluded - proofs.keys())
            and (not last or int(last[0]) + 61 <= now)):
        with db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('halt_fetch',?)", (str(now),))
        try:
            body = client.halt_feed(day, deletions=mode == "deletions")
            data = parse_halts(body, day, plan.stamp, deletions=mode == "deletions")
        except (Unavailable, ValueError, TypeError, OverflowError, ElementTree.ParseError):
            LOG.info("%s Nasdaq 停牌资料暂不可核验，保留缺项", day)
        else:
            state[mode] = True
            for key in (targets & data.keys()) - excluded:
                if _matches(key, book[key], data[key], day):
                    proofs[key] = dict(data[key], sid=book[key].sid)
    return state


def reconcile(plan, client):
    """Check only unresolved absences, after the dated market file has arrived."""
    owner, day, db = plan.owner, plan.day, plan.db
    if (not hasattr(client, "halt_feed") or day <= owner.baseline["s"] or owner.identity_day != day
            or owner.identity_missing or owner.directory_error or not owner.identities):
        return
    book = owner.identities
    targets = {key for key in plan.missing if key.startswith("s:") and key in book
               and not owner.blocked(key, day)
               and all(plan.checked.get((key, source), ("",))[0] == "absent" for source in ("quote", "daily"))}
    if not targets:
        return
    identity = ids.stamp(owner.path)
    dated, original = ids.directory(owner.path, day, exact=True)
    if dated != day or any(original.get(k) != book[k] for k in targets):
        raise ValueError("补查日线时的交易日证券目录不一致")
    quotes = screen_data.read_json(owner.data_root / "screening/closing_quotes" / (day + ".json"), {})
    references = market_cap.cached_closes(owner.path.parent / "market_caps", day,
                                           {k: {"name": book[k].name} for k in targets})
    prints = {k: quotes[k[2:]] for k in targets
              if valid_print(quotes.get(k[2:]), day) and quotes[k[2:]].get("securityId") == book[k].sid}
    positive = {k for k, r in prints.items() if r["volume"] > 0} | references.keys()
    codes = Counter(qq_code(k) for k in book)
    mapping = {qq_code(k): k for k in targets if qq_code(k) and codes[qq_code(k)] == 1}
    for batch in client.closing_batches:
        fresh = screen_data.parse_closing_quotes(batch, day, mapping, with_listing=True)
        positive.update(k for k, p in fresh.items() if p["volume"] > 0)
        for key, value in fresh.items():
            old = prints.get(key)
            if (old and (value["suffix"] != SUFFIX.get(book[key].exchange_code)
                         or old["price"] != value["price"] or old["volume"] != value["volume"])):
                del prints[key]
    state = _check_feed(plan, client, targets, positive)
    if identity != ids.stamp(owner.path):
        raise ValueError("交易暂停复核期间证券身份已变化")
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("halts:" + day, json.dumps(state)))
    plan.halted = confirmed(db, day, book) & plan.missing

    # Some adjusted endpoints omit thin sessions. Only use a complete raw
    # candle when both dated closing records agree down to the share.
    eligible = {k for k in references.keys() & prints.keys() if k not in plan.halted
                and mapping.get(qq_code(k)) == k and prints[k]["volume"] == references[k][1]
                and abs(prints[k]["price"] - references[k][0]) <= .0101}
    for key in sorted(eligible & plan.want("raw"))[:32]:
        if "腾讯日线" in client.blocked:
            break
        try:
            rows = client.kline(key, day, book[key].exchange_code, raw=True)
        except (Unavailable, ValueError, KeyError, TypeError, IndexError, OverflowError):
            plan.record([key], "raw", "failed", 3600)
            continue
        ref = prints[key]
        if (not rows or len(rows) != 1 or rows[0].ticker != key or rows[0].day != day
                or rows[0].source != "tencent" or not rows[0].valid()
                or rows[0].volume != ref["volume"] or rows[0].close != ref["price"]):
            plan.record([key], "raw", "unconfirmed", 21600)
            continue
        if identity != ids.stamp(owner.path):
            raise ValueError("未复权日线复核期间证券身份已变化")
        plan.save(rows)
