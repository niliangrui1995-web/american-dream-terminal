"""One unadjusted session over a frozen, authenticated market publication."""
import re

import close_review
import cloud_blocks as blocks
import cta_review
import daily_store as store
from market_sessions import calendar, DELAY
from market_snapshot import encode
from quote_identity import valid_print
from screen_inputs import quality
import security_master as ids


def _when_issued(db, snapshot, prior, base, version, day, review):
    # Both sessions must have an approved receipt for this exact listing.
    if review.get("step") not in (3, 4):
        return set()
    keys = {key for key in cta_review.WI.keys() & prior.keys() & snapshot.issues.keys()
            if cta_review.confirmed_when_issued(review.get("cta"), day, key, snapshot.issues[key])}
    if not keys:
        return set()
    anchor = close_review.read(db, base)
    if anchor.get("step") not in (3, 4):
        return set()
    keys.difference_update(close_review.conflicts(anchor), anchor.get("empty", ()))
    return {key for key in keys
            if cta_review.confirmed_when_issued(anchor.get("cta"), base, key, prior[key])
            and db.execute("""SELECT 1 FROM bars WHERE day=? AND ticker=? AND seq<=?
                              AND source='cta_nyse' AND volume>0 AND close=?""",
                           (base, key, version, snapshot.items.get(key, {}).get("prev"))).fetchone()}


def _row(snapshot, bar, prior, base, quotes, when_issued):
    key, day = bar.ticker, bar.day
    item = snapshot.items.get(key)
    if (not item or item["last"] != day or not item.get("prev") or item["count"] < 2
            or item["close"] != bar.close or item.get("identityIssue")
            or not store.valid_identity(key, base) or not bar.valid()):
        return None
    sid, volume = item.get("securityId"), bar.volume
    if key.startswith("s:"):
        if (not sid or key not in snapshot.issues or key not in prior
                or any(base <= d <= day for d in item.get("priorCloseDays", ()))
                or any(base <= d <= day for d in item.get("missingTradeDays", ()))
                or prior[key].sid != sid or snapshot.issues[key].sid != sid
                or ids.blocked(prior, key, base) or ids.blocked(snapshot.issues, key, day)
                or not 0 < volume < 2**53 or int(volume) != volume):
            return None
        if bar.source == "cta_nyse":
            if key not in when_issued:
                return None
        elif bar.source not in ("tencent_close", "tencent", "marketparquet", "market_history"):
            return None
        trades = snapshot.trades.get(key, ())
        if [(d, c) for d, c, _ in trades] != [(base, item["prev"]), (day, bar.close)]:
            return None
        # A print, when present, may veto a full daily bar, never create one.
        symbol = key[2:]
        if symbol in quotes:
            ref = quotes[symbol]
            if (not valid_print(ref, day) or ref.get("securityId") != sid
                    or quality(ref, bar.close, volume, day)):
                return None
            if bar.source == "cta_nyse" and (ref["volume"] != volume or abs(ref["price"] - bar.close) > .0101):
                return None
        volume = int(volume)
    else:
        previous = snapshot.tails.get(key, ())[:-1]
        last = previous[-1][0] if previous else snapshot.original.get(key, {}).get("last")
        if (last != base or item["category"] != "index" or sid
                or bar.source not in ("cnyes", "cboe", "benjaminpo", "tencent")):
            return None
    # The client must independently match this anchor to its published catalog.
    return [sid, item["first"], item["count"] - 1, item["prev"],
            bar.open, bar.high, bar.low, bar.close, volume, bar.source]


def build(snapshot, status, pending, before, now):
    """No bridging missed days or silently moving the official as-of date."""
    base, day = before.get("asof"), pending.day
    previous = before.get("closing", {})
    original = previous.get("baseSource", before.get("source", ""))
    if (not base or before.get("layout") != 2 or not re.fullmatch("[a-f0-9]{40}", original)
            or not base <= pending.through < day or not day == snapshot.asof == status["day"]
            or snapshot.directory_day != day or snapshot.version <= before["version"]
            or previous.get("version", 0) > snapshot.version
            or previous.get("step", 0) > status["step"] or status["step"] not in range(1, 5)):
        raise ValueError("无法将收盘预览与正式行情匹配")
    sessions, latest, _ = calendar(base, now)
    deadlines = before["update"].get("deadlines")
    if (latest != day or list(sessions) != [base, day] or not deadlines
            or deadlines[0] != [day, int((sessions[day] + DELAY).timestamp())]):
        raise ValueError("预览只允许紧邻正式行情且已经到期的交易日")
    prior_day, prior = ids.directory(snapshot.dbfile, base, exact=True)
    review = close_review.current(snapshot, day)
    if (prior_day != base or review.get("step") != status["step"]
            or review.get("identity") != snapshot.issue_stamp):
        raise ValueError("预览缺少相邻交易日证券目录或当日核验记录")
    excluded = set(close_review.conflicts(review)) | set(review.get("empty", ()))
    rows = {}
    with store.connect(snapshot.dbfile) as db:
        checked = db.execute("SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (day,)).fetchone()[0]
        if checked != review.get("seq"):
            raise ValueError("当日日线已变化，等待重新核验")
        when_issued = _when_issued(db, snapshot, prior, base, before["version"], day, review)
        table = store.snapshot_bars(db, snapshot)
        for row in db.execute(f"""SELECT ticker,day,open,high,low,close,volume,source FROM {table} AS b
                                WHERE day=? AND seq>? AND seq<=? AND NOT EXISTS (
                                  SELECT 1 FROM bars AS late WHERE late.ticker=b.ticker
                                  AND late.day<b.day AND late.seq>?) ORDER BY ticker""",
                              (day, before["version"], snapshot.version, before["version"])):
            if row[0] not in excluded:
                record = _row(snapshot, store.DailyBar(*row), prior, base, pending.quotes, when_issued)
                if record:
                    rows[row[0]] = record
    stocks = sum(key.startswith("s:") for key in rows)
    if not stocks:
        raise ValueError("没有可核实身份并连续成交的股票日线")
    packet = dict(day=day, baseDay=base, baseVersion=before["version"], baseIdentity=before["identity"],
                  version=snapshot.version, rows=rows)
    payload = blocks.frame({"bars": blocks.pack(encode(packet))})
    summary = dict(day=day, baseDay=base, baseSource=original, step=status["step"],
                   version=snapshot.version, stocks=stocks, indices=len(rows) - stocks,
                   stages=status["stages"], checked=review["checked"],
                   ledgerThrough=pending.through, digest=blocks.digest(payload))
    return summary, payload, review
