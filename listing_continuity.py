"""Dated exceptions for specific exchange notices and their exact directory observations."""
from dataclasses import dataclass, replace


@dataclass(frozen=True, slots=True)
class Change:
    ticker: str
    venue: str
    before: str
    after: str
    old_cik: int
    cik: int
    observed: str
    effective: str
    evidence: str
    review_through: str = "2026-12-30"
    destination: str = ""


# The original fund (CUSIP 00302L207) retains the same ticker and shares.
AWP = Change(
    "s:AWP", "N", "abrdn Global Premier Properties Fund Common Shares of Beneficial Interest",
    "Aberdeen World Property Fund Common Shares of Beneficial Interest",
    1390195, 1390195, "2026-12-28", "2026-12-28",
    "https://www.prnewswire.com/news-releases/abrdn-global-premier-properties-fund-awp-announces-"
    "name-change-to-aberdeen-world-property-fund-302954512.html",
)
# The 12/24 and 12/28 NYSE observations already describe the new Inc. Class A.
# Its SEC identifier caught up later. Do not join LP units, BEPC or preferreds.
# https://www.sec.gov/Archives/edgar/data/1533232/000110465926139875/tm2632063d4_posasr.htm
BEP = Change(
    "s:BEP", "N", "Brookfield Renewable Partners Inc. Class A Subordinate Voting Shares",
    "Brookfield Renewable Partners Inc. Class A Subordinate Voting Shares",
    1533232, 2154631, "2026-12-29", "2026-12-24",
    "https://www.sec.gov/Archives/edgar/data/2154631/000110465926140625/tm2632037d1_ex99-4.htm",
)
# All outstanding ordinary shares continue into Class A at the 12/30 open.
# The exchange file already showed the new label on 12/29. Prices and the
# 1-for-20 reverse split remain exclusively in the bar and action ledgers.
# https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-998
SLBT = Change(
    "s:SLBT", "Q", "SL Science Holding Limited - Ordinary Shares",
    "SL Science Holding Limited - Class A Ordinary Shares",
    2070534, 2070534, "2026-12-29", "2026-12-30",
    "https://www.sec.gov/Archives/edgar/data/2070534/000110465926140802/tm2632487d1_6k.htm",
)
# Nasdaq's 12/30 post-close edition already used the new name. A terminal
# that retained the regular-hours edition will first see it on 12/31.
# https://www.sec.gov/Archives/edgar/data/1684693/000117891326005937/zk2636739.htm
SLGL = Change(
    "s:SLGL", "Q", "Sol-Gel Technologies Ltd. - Ordinary Shares",
    "Sol-Gel Therapeutics Ltd. - Ordinary Shares",
    1684693, 1684693, "2026-12-30", "2026-12-31",
    "https://www.sec.gov/Archives/edgar/data/1684693/000117891326005937/exhibit_99-1.htm",
    review_through="2026-12-31",
)
# Same common stock, CUSIP 52474R207. The exchange explicitly directs
# distributors to retain prior history. The 8-K, item 3.01, binds the issuer
# even when the auxiliary SEC list has no entry for this venue.
# https://www.sec.gov/Archives/edgar/data/1836754/000149315226057455/form8-k.htm
LGCY = Change(
    "s:LGCY", "A", "Legacy Education Inc. Common Stock",
    "Legacy Education Inc. - Common Stock",
    1836754, 1836754, "2026-12-31", "2026-12-31",
    "https://www.nasdaqtrader.com/TraderNews.aspx?id=DTN2026-31",
    review_through="2026-12-31", destination="Q",
)
# A stale SEC ticker link pointed only the Class A at the previous issuer.
# IPXX was already the new issuer in every available exchange edition.
# The old issue has traded separately as USAR since 2025-03-14.
# https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2025-127
IPXX = Change(
    "s:IPXX", "Q", "Inflection Point Mach X Bleichroeder Corp - Class A Ordinary Shares",
    "Inflection Point Mach X Bleichroeder Corp - Class A Ordinary Shares",
    1970622, 2128045, "2026-12-31", "2026-12-22",
    "https://www.sec.gov/Archives/edgar/data/2128045/000121390026131940/ea0316181-8k_inflection.htm",
    review_through="2026-12-31",
)
CHANGES = (AWP, BEP, SLBT, SLGL, LGCY, IPXX)
FIRST = "2026-12-24"
_LEGACY_DATES = {FIRST, "2026-12-28", "2026-12-29", "2026-12-30"}


def _ipxx_siblings(db, issue_id):
    """Require the independent old issuer and both instruments of the new one."""
    for ticker, name, kind, cik in (
            ("s:USAR", "USA Rare Earth, Inc. - Common Stock", "equity_candidate", IPXX.old_cik),
            ("s:IPXXU", "Inflection Point Mach X Bleichroeder Corp - Units", "unit", IPXX.cik),
            ("s:IPXXW", "Inflection Point Mach X Bleichroeder Corp - Warrant", "warrant", IPXX.cik)):
        rows = db.execute("""
            SELECT o.day,o.sid,f.start,o.observed_cik FROM observations o JOIN firms f ON f.sid=o.sid
            WHERE o.ticker=? AND f.ticker=o.ticker AND o.day BETWEEN ? AND ? AND o.status=''
              AND o.observed_exchange='Q' AND o.observed_name=? AND o.observed_category=?
              AND f.name=o.observed_name AND f.exchange_code='Q' AND f.category=? AND f.cik=?
        """, (ticker, FIRST, IPXX.observed, name, kind, kind, cik)).fetchall()
        if ({r[0] for r in rows} != _LEGACY_DATES | {IPXX.observed} or len({r[1] for r in rows}) != 1
                or any(start > FIRST or sid != issue_id(ticker, name, kind, "Q", start)
                       or seen != (None if day < "2026-12-29" and cik == IPXX.cik else cik)
                       for day, sid, start, seen in rows)):
            return False
    return True


def decisions(db, rule, latest, source, issue_id, *, pending_reason=""):
    """Prove a held transition or recheck its exact, already recorded decisions."""
    key = rule.ticker
    if latest < rule.observed or pending_reason and latest > rule.review_through:
        return ()
    if not db.execute(
            "SELECT 1 FROM observations WHERE day=? AND ticker=? AND status=?",
            (latest, key, pending_reason)).fetchone():
        return ()
    saved = db.execute("""SELECT day,ticker,previous_id,new_id,effective,evidence
                          FROM decisions WHERE ticker=? ORDER BY day""", (key,)).fetchall()
    # Only a historical read may look past a later reuse of the ticker.
    # A backdated decision or overlapping issue still invalidates the proof.
    # Release and retry checks always inspect the entire decision history.
    historical_transfer = (rule.destination and not pending_reason and db.execute(
        "SELECT 1 FROM editions WHERE day>? LIMIT 1", (latest,)).fetchone())
    if historical_transfer:
        saved = [r for r in saved if r[0] <= latest or r[4] <= latest]
    if (pending_reason and saved) or (not pending_reason and not saved):
        return ()
    firms = db.execute("SELECT sid,name,category,exchange_code,cik,start FROM firms WHERE ticker=?",
                       (key,)).fetchall()
    if historical_transfer:
        firms = [r for r in firms if r[5] <= latest]
    if len(firms) != 1:
        return ()
    sid, name, category, venue, cik, start = firms[0]

    def issuer_matches(value, expected, day=""):
        if rule is IPXX and day and day < "2026-12-29":
            return value is None
        return value == expected or (rule is LGCY and value is None)

    if ((name, category, venue) != (rule.before, "equity_candidate", rule.venue)
            or not issuer_matches(cik, rule.old_cik)
            or start >= rule.observed or sid != issue_id(key, name, category, venue, start)):
        return ()
    rows = db.execute("""
        SELECT e.day,e.source,o.sid,o.status,o.observed_name,o.observed_category,
               o.observed_exchange,o.observed_cik
        FROM editions e LEFT JOIN observations o ON o.day=e.day AND o.ticker=?
        WHERE e.day BETWEEN ? AND ? OR e.day=? ORDER BY e.day
    """, (key, FIRST, rule.review_through, latest))
    prior, holds = set(), []
    for day, origin, observed_id, reason, seen, kind, market, issuer in rows:
        if (origin, observed_id, kind) != (source, sid, category) or day < start:
            return ()
        regular_hours = rule is SLGL and day == rule.observed and seen == rule.before
        if day < rule.observed or regular_hours:
            if (reason, seen, market) != ("", rule.before, venue) or not issuer_matches(issuer, rule.old_cik, day):
                return ()
            prior.add(day)
        else:
            if ((reason, seen, market) != (pending_reason, rule.after, rule.destination or venue)
                    or not issuer_matches(issuer, rule.cik)):
                return ()
            if day <= rule.review_through:
                holds.append((day, key, sid, sid, rule.effective, rule.evidence))
    if rule in (LGCY, IPXX) and prior != _LEGACY_DATES:
        return ()
    if rule is IPXX and not _ipxx_siblings(db, issue_id):
        return ()
    # A future instance of the same name must never match a historical notice.
    if not prior or not holds or holds[0][0] not in (rule.observed, rule.effective):
        return ()
    if pending_reason:
        return holds
    # Only decisions actually recorded on this database can trigger a retry.
    # Later normally observed sessions share the SID but never need a replay.
    return saved if saved == holds[:len(saved)] else ()


def project(db, day, book, *, exchange_names, source, issue_id):
    """Keep the observed labels in the database and expose the effective listing."""
    for rule in CHANGES:
        issue = book.get(rule.ticker)
        if not issue or day < rule.observed:
            continue
        if rule.destination and not issue.status:
            # Read-time provenance, never an edit to the observed SEC value.
            if decisions(db, rule, day, source, issue_id):
                book[rule.ticker] = replace(issue, cik=rule.cik, market_transfer=rule)
            continue
        # A current directory can be used to check a late bar for the transition.
        if not issue.status and day >= rule.effective and (rule is not SLBT or exchange_names):
            continue
        approved = db.execute("""
            SELECT 1 FROM decisions WHERE ticker=? AND previous_id=? AND new_id=?
               AND day<=? AND effective=? AND evidence=?""",
            (rule.ticker, issue.sid, issue.sid, day, rule.effective, rule.evidence)).fetchone()
        if not approved:
            continue
        # A later hold must refer to the last confirmed issuer, even though
        # firms still preserves the original name and SEC identifier.
        if issue.status:
            prior = db.execute("""
                SELECT observed_name,observed_category,observed_exchange,observed_cik,day
                FROM observations WHERE ticker=? AND sid=? AND day<? AND status=''
                ORDER BY day DESC LIMIT 1""", (rule.ticker, issue.sid, day)).fetchone()
            if prior:
                name, category, exchange, cik, prior_day = prior
                # The approved transfer can be the only source of the issuer
                # ID on that date. Keep it when checking a later conflict.
                if rule.destination and cik is None and decisions(db, rule, prior_day, source, issue_id):
                    cik = rule.cik
                issue = replace(issue, name=name, category=category, exchange_code=exchange, cik=cik)
        if (rule is SLBT and not exchange_names and not issue.status and issue.name == rule.after
                and issue.cik == rule.cik and issue.exchange_code == rule.venue
                and issue.category == "equity_candidate"):
            alias = rule.after if day < rule.effective else rule.before
            issue = replace(issue, quote_alias=alias)
        if not exchange_names and day < rule.effective and issue.name == rule.after:
            issue = replace(issue, name=rule.before)
        book[rule.ticker] = issue
