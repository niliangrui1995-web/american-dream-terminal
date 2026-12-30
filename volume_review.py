"""Confirm later closing volumes without rewriting early, timestamped prints."""
from collections import Counter
import json
import re

import daily_store as store
from daily_sources import SUFFIX, Unavailable, parse_quotes, qq_code
from market_sessions import session_close
from quote_identity import valid_print
from screen_data import parse_closing_quotes
import security_master as identities


def _targets(owner, db, day, refs):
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
                or not store.valid_identity(key, day) or identities.blocked(owner.identities, key, day)
                or not ref or ref.source != "marketparquet" or not code or mapped[code] != 1
                or not re.fullmatch(r"[A-Z0-9.-]+", code)
                or not row["volume"] < ref.volume < 2**53
                or int(row["volume"]) != row["volume"] or int(ref.volume) != ref.volume):
            continue
        if all(abs(row[k] - getattr(ref, k)) <= .0101 for k in ("open", "high", "low", "close")):
            targets[code] = (row, issue, ref)
    return targets


def reconcile(owner, db, day, refs, client, stamp):
    """Only request rechecks for disputed, unconfirmed volumes on this session."""
    if (day <= owner.baseline["s"] or owner.identity_day != day or not owner.identities
            or owner.directory_error or owner.identity_missing
            or "腾讯收盘" in client.blocked or "腾讯收盘复核" in client.blocked):
        return 0
    before = identities.stamp(owner.path)
    targets = _targets(owner, db, day, refs)
    if not targets:
        return 0
    dated, book = identities.directory(owner.path, day, exact=True)
    if dated != day or any(book.get(issue.ticker) != issue for _, issue, _ in targets.values()):
        raise ValueError("复核成交量时缺少对应交易日的证券身份")
    codes = sorted(targets)
    close = session_close(day)
    proofs = []
    for start in range(0, len(codes), 75):
        batch = {c: targets[c][1].ticker for c in codes[start:start + 75]}
        try:
            body, _ = client.get("腾讯收盘复核", "https://qt.gtimg.cn/q=" +
                                 ",".join("us" + c for c in batch), delay=.55)
        except Unavailable:
            break
        prints = parse_closing_quotes(body, day, batch, with_listing=True)
        rows, empty = parse_quotes(body, close, batch, issues=book)
        counts = Counter(r.ticker for r in rows)
        for bar in rows:
            key = bar.ticker
            row, issue, ref = targets[qq_code(key)]
            result = prints.get(key)
            if (counts[key] != 1 or key in empty or not result
                    or result["suffix"] != SUFFIX.get(issue.exchange_code)
                    or result["volume"] != bar.volume or bar.volume != ref.volume
                    or result["price"] != bar.close or bar.day != day
                    or any(row[k] != getattr(bar, k) for k in ("open", "high", "low", "close"))):
                continue
            evidence = dict(time=result["time"], exchange=result["suffix"],
                            source=ref.source, ohlc=[ref.open, ref.high, ref.low, ref.close])
            proofs.append((row["seq"], key, day, issue.sid, bar.close, int(row["volume"]),
                           int(bar.volume), int(ref.volume), stamp, json.dumps(evidence)))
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
    revision = getattr(snapshot, "volume_revision", 0)
    if not revision or not quotes:
        return quotes
    result = quotes.copy()
    with store.connect(snapshot.dbfile) as db:
        table = store.observed_bars(db, snapshot.issues, revision)
        for key, sid, price, initial, final, proof in db.execute(f"""
                SELECT v.ticker,v.sid,v.price,v.original,v.confirmed,v.proof
                FROM volume_proofs v JOIN {table} b ON b.seq=v.seq AND b.volume=v.confirmed
                WHERE v.day=? AND v.revision<=? AND v.seq<=?""", (day, revision, snapshot.version)):
            entry = quotes.get(key[2:])
            if (entry and valid_print(entry, day) and entry.get("securityId") == sid
                    and entry["price"] == price and entry["volume"] == initial):
                evidence = json.loads(proof)
                if entry["time"] <= evidence["time"]:
                    result[key[2:]] = dict(entry, time=evidence["time"], volume=final)
    return result
