"""Recover a first daily row after an independently verified, same-time volume increase."""
from collections import Counter
from datetime import datetime
import hashlib
import json
import logging
import re

import close_review
from closing_proof import tencent_price_matches
import cta_review
from daily_sources import Feeds, Unavailable, exact_value, qq_code, quote_labels_match
import daily_store as store
import market_cap
from market_sessions import session_close
from screen_data import parse_closing_quotes, valid_print
import security_master as ids
import session_evidence

LOG = logging.getLogger("daily")
PREFIX = "late_print:"
UNAVAILABLE = (Unavailable, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
               OverflowError, RecursionError)


def _receipts(db, snapshot, start, through):
    # These observations are inserted only in the transaction adding their bar.
    # The ordinary sequence cutoff therefore also freezes this evidence.
    for name, raw in db.execute("""SELECT name,value FROM metadata
            WHERE name>=? AND name<? ORDER BY name""", (PREFIX + start + ":", PREFIX + through + ";")):
        seq = int(name.rpartition(":")[2])
        if seq <= snapshot.version:
            yield seq, name, raw


def signature(db, snapshot, day):
    return [(name, raw) for _, name, raw in _receipts(db, snapshot, "0001-01-01", day)]


def _validate_market(proof, db, day, seq):
    """A full raw day and the quote packaged with it agree on the actual bar."""
    key, sid = proof["ticker"], proof["securityId"]
    early, late, market = proof["initial"], proof["confirmed"], proof["file"]
    raw = proof["raw"]
    row = db.execute("SELECT ticker,day,source,open,high,low,close,volume FROM bars WHERE seq=?",
                     (seq,)).fetchone()
    if not (type(proof["version"]) is int and proof["version"] == 2 and proof["day"] == day
            and type(proof["seq"]) is int and proof["seq"] == seq and type(proof["checked"]) is int
            and proof["checked"] >= session_close(day).timestamp()
            and (proof["market"] in cta_review.MARKETS if proof["cta"] else proof["market"] == "Q")
            and (not proof["cta"] or re.fullmatch(r"[0-9a-f]{64}", proof["cta"]))
            and isinstance(sid, str) and sid and early["securityId"] == late["securityId"] == sid
            and valid_print(early, day) and valid_print(late, day)
            and dict(early, volume=late["volume"]) == late and 0 < early["volume"] < late["volume"]
            and proof["differences"] in (["archive_volume"], ["archive_volume", "unclassified"])
            and all(re.fullmatch("[a-f0-9]{64}", proof[field]) for field in
                    ("fileSHA256", "rawSHA256", "quoteSHA256"))
            and row and tuple(row[:3]) == (key, day, "tencent")
            and all(isinstance(v, list) and len(v) == 5 and all(store.bar_number(x) for x in v)
                    and store.DailyBar(key, day, *v, "tencent").valid() for v in (raw, market))
            and list(row[3:]) == raw and raw[3] == late["price"] and raw[4] == market[4] == late["volume"]
            and all(tencent_price_matches(x, y) for x, y in zip(raw[:4], market[:4]))
            and store.bar_number(proof["quoteHigh"])
            and (proof["quoteHigh"] == raw[1] or
                 raw[2] <= raw[3] <= proof["quoteHigh"] < raw[0] == raw[1] and market[0] == market[1])):
        raise ValueError("未复权日线与市场文件补报凭据不符")


def _validate(proof, db, day, seq):
    if proof.get("version") == 2:
        return _validate_market(proof, db, day, seq)
    key, sid = proof["ticker"], proof["securityId"]
    initial, late, other = proof["initial"], proof["confirmed"], proof["nasdaq"]
    row = db.execute("SELECT * FROM bars WHERE seq=?", (seq,)).fetchone()
    price, volume = late["price"], late["volume"]
    captured = datetime.fromisoformat(other["captured"])
    if not (type(proof["version"]) is int and proof["version"] == 1 and proof["day"] == day
            and type(proof["seq"]) is int and proof["seq"] == seq and type(proof["checked"]) is int
            and proof["checked"] >= session_close(day).timestamp()
            and (proof["market"] in cta_review.MARKETS if proof["cta"] else proof["market"] == "Q")
            and isinstance(sid, str) and sid and initial["securityId"] == late["securityId"] == sid
            and valid_print(initial, day) and valid_print(late, day)
            and initial["time"] == late["time"] and initial["price"] == price == other["price"]
            and 0 < initial["volume"] < volume == other["volume"] < 2**53
            and type(other["price"]) in (int, float) and type(other["volume"]) is int
            and captured.tzinfo and market_cap._fetch_window(captured, day)
            and re.fullmatch("[a-f0-9]{64}", other["sha256"])
            and row and row["ticker"] == key and row["day"] == day and row["source"] == "tencent"
            and row["open"] == row["high"] == row["low"] == row["close"] == price and row["volume"] == volume):
        raise ValueError("补报凭据与原始日线不符")


def project(db, snapshot, day, quotes):
    """Use only the still-matching original print, without changing its archive."""
    result = quotes
    for seq, name, raw in _receipts(db, snapshot, day, day):
        proof = json.loads(raw)
        if (name != f"{PREFIX}{day}:{seq}" or not isinstance(proof, dict)
                or json.dumps(proof, allow_nan=False) != raw
                or proof.pop("digest", None) != close_review.evidence_digest(proof)):
            raise ValueError("补报收盘凭据损坏")
        _validate(proof, db, day, seq)
        key = proof["ticker"]
        issue = getattr(snapshot, "issues", {}).get(key)
        entry = quotes.get(key[2:]) if quotes else None
        if (not issue or issue.status or issue.sid != proof["securityId"] or issue.start > day
                or issue.ticker != key or not valid_print(entry, day) or entry != proof["initial"]):
            continue
        if issue.exchange_code != proof["market"]:
            # A verified exchange transfer can retain its security ID.
            issue = ids.directory(snapshot.dbfile, day, exact=True)[1].get(key)
            if (not issue or issue.status or issue.sid != proof["securityId"]
                    or issue.exchange_code != proof["market"]):
                continue
        late = proof["confirmed"]
        if proof["cta"]:
            tape = close_review.read(db, day).get("cta", {})
            if proof["version"] == 2:
                ref = store.DailyBar(key, day, *proof["file"], "marketparquet")
                if tape.get("sha256") != proof["cta"] or not cta_review.market_match(tape, ref, issue):
                    raise ValueError("补报日线已失去对应的 CTA 综合行情凭据")
            elif (tape.get("sha256") != proof["cta"]
                  or not cta_review.matches_carried(tape, day, key, issue, late["price"], late["volume"])):
                raise ValueError("补报日线已失去对应的 CTA 前收凭据")
        if result is quotes:
            result = quotes.copy()
        result[key[2:]] = late
    return result


def write(conn, proof):
    day, key = proof["day"], proof["ticker"]
    seq, = conn.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (day, key)).fetchone()
    proof = dict(proof, seq=seq)
    _validate(proof, conn, day, seq)
    proof["digest"] = close_review.evidence_digest(proof)
    conn.execute("INSERT INTO metadata VALUES(?,?)", (f"{PREFIX}{day}:{seq}", json.dumps(proof)))


def _print(lines, issue, late):
    """One partial close. A second line, missing label or real range is a veto."""
    if len(lines) != 1:
        return False
    raw = lines[0]
    day, key = late["asof"], issue.ticker
    code = qq_code(key)
    parsed = parse_closing_quotes(raw, day, {code: key}, with_listing=True, with_english=True)
    if key not in parsed or not raw.endswith(b'";') or raw.count(b'"') != 2 or raw.count(b";") != 1:
        return False
    row = parsed[key]
    suffix = row.pop("suffix")
    labels = row.pop("name"), row.pop("english")
    fields = raw.split(b"~")
    return (dict(row, securityId=issue.sid) == late and fields[0] == b"v_us" + code.encode() + b'="200'
            and exact_value(fields[3].decode("ascii", errors="replace"), late["price"])
            and fields[6] == fields[36] == str(late["volume"]).encode()
            and all(re.fullmatch(rb"0(?:\.0+)?", fields[n]) for n in (5, 33, 34))
            and quote_labels_match(issue, day, key, code, suffix, *labels)
            and any(name.strip() and not re.search(r"[\u3400-\u9fff]", name) for name in labels))


def _targets(plan, refs):
    owner, day = plan.owner, plan.day
    book = owner.identities
    blocked = (plan.halted | plan.disputed_empty | session_evidence.confirmed(plan.db, day, book)
               | cta_review.WI.keys() | {row.ticker for row in refs})
    codes = Counter(qq_code(k) for k in book.keys() | owner.universe["s"])
    return {k for k in plan.missing - blocked if k in book and not owner.blocked(k, day)
            and market_cap.needs_repair(owner, k)
            and book[k].category in ("equity_candidate", "other")
            and (code := qq_code(k)) and re.fullmatch(r"[A-Z0-9.-]+", code) and codes[code] == 1
            and plan.checked.get((k, "daily"), ("",))[0] in ("absent", "close_conflict", "mismatch")
            and plan.checked.get((k, "quote"), ("",))[0] in ("absent", "mismatch")
            and plan.checked.get((k, "raw"), ("", 0))[1] <= plan.stamp}


def _evidence(plan, keys):
    """Bind both original files and any newer objections to this directory edition."""
    owner, db, day = plan.owner, plan.db, plan.day
    root = owner.data_root / "screening"
    book = owner.identities
    prints = session_evidence.dated_prints(root, day, book, keys)
    if not prints:
        return {}
    folder = owner.path.parent / "market_caps"
    batch = market_cap._source_record(folder, day)
    if not batch:
        return {}
    payload, stamp = batch
    captured = datetime.fromisoformat(stamp).timestamp()
    digest = hashlib.sha256(payload).hexdigest()
    review = close_review.read(db, day)
    tape = review.get("cta", {})
    receipts = review.get("screenReceipts", {})
    path = close_review.late_path(root, day)
    entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
    directory = {k: {"name": book[k].name} for k in prints}
    prices = market_cap._listed_closes(payload, day, directory, exact=True)
    fresh = close_review.current_observations(prices, captured, entries, receipts, lambda k: book[k].sid)
    # A newer, still-unverified batch can contradict a proposed revision.
    # It must never be the independent observation that authorizes one.
    objections = market_cap.pending_objections(folder, day, directory, ids.stamp(owner.path),
                                                store.volume_version(db), since=captured)
    held = close_review.prior_only(review, book=book)
    evidence = {}
    for key in sorted(fresh.keys() & prints.keys()):
        issue, initial = book[key], prints[key]
        price, volume = fresh[key]
        if (key in review.get("zeroPending", {}) or key in review.get("conflicts", {})
                or (key in objections and objections[key] != fresh[key])
                or price != initial["price"] or not 0 < initial["volume"] < volume < 2**53
                or (key in held) != (key in plan.prior_only)):
            continue
        # For CTA listings only a certified carry is eligible here. A
        # missing tape cannot make a carried value a fresh transaction.
        if issue.exchange_code != "Q" or key in held:
            if key not in held or not cta_review.matches_carried(tape, day, key, issue, price, volume):
                continue
        evidence[key] = dict(version=1, ticker=key, day=day, securityId=issue.sid, market=issue.exchange_code,
                             initial=initial, confirmed=dict(initial, volume=volume),
                             nasdaq=dict(price=price, volume=volume, captured=stamp, sha256=digest),
                             cta=tape["sha256"] if key in held else "", checked=plan.stamp)
    return evidence


def _candles(plan, client, candidates):
    day, book = plan.day, plan.owner.identities
    codes = {qq_code(k): k for k in candidates}
    body, _ = client.get("腾讯收盘复核", "https://qt.gtimg.cn/q=" +
                         ",".join("us" + c for c in codes), delay=.55)
    lines = {("v_us" + code).encode(): [] for code in codes}
    for line in body.splitlines():
        label = line.partition(b'="')[0]
        if label in lines:
            lines[label].append(line)
    rows = {}
    for code, key in codes.items():
        issue, late = book[key], candidates[key]["confirmed"]
        if "腾讯日线" in client.blocked:
            break
        if not _print(lines[("v_us" + code).encode()], issue, late):
            continue
        try:
            normal = client.kline(key, day, issue.exchange_code, issue=issue, current=late)
            if not normal and plan.checked[key, "daily"][0] == "mismatch":
                continue
            raw = client.kline(key, day, issue.exchange_code, issue=issue, raw=True, current=late)
        except UNAVAILABLE:
            continue
        if len(raw) != 1 or (normal and raw != normal):
            continue
        bar = raw[0]
        if (bar.source == "tencent" and bar.ticker == key and bar.day == day and bar.valid()
                and bar.open == bar.high == bar.low == bar.close == late["price"]
                and bar.volume == late["volume"]):
            rows[key] = bar
    return rows


def reconcile(plan, client, refs, limit):
    """An independent exception for thin closes, only at a live market-file checkpoint."""
    owner, day, db = plan.owner, plan.day, plan.db
    if (not isinstance(client, Feeds) or not refs or limit <= 0 or owner.identity_day != day
            or day <= owner.baseline["s"] or owner.identity_missing or owner.directory_error
            or {"腾讯收盘", "腾讯收盘复核", "腾讯日线"} & client.blocked):
        return
    before = ids.stamp(owner.path)
    keys = _targets(plan, refs) & (client.refused_lines.keys() | plan.prior_only)
    if not keys:
        return
    dated, book = ids.directory(owner.path, day, exact=True)
    if dated != day or any(book.get(k) != owner.identities[k] for k in keys):
        raise ValueError("补报复核的原日证券目录不一致")
    try:
        evidence = _evidence(plan, keys)
        candidates = {}
        with db:
            for key, proof in evidence.items():
                # Normal sessions must explain the entire rejected sample.
                # A prior-only listing never enters the regular quote batch.
                refused = client.refused_lines.get(key, [])
                if (refused or key not in plan.prior_only) and not _print(refused, book[key], proof["confirmed"]):
                    continue
                nasdaq = proof["nasdaq"]
                expected = nasdaq["price"], nasdaq["volume"]
                captured = datetime.fromisoformat(nasdaq["captured"]).timestamp()
                current = owner._history_close(db, day, key, book[key].sid, expected, captured)
                if current and tuple(current) == expected:
                    candidates[key] = proof
                    if len(candidates) >= limit:
                        break
        if not candidates:
            return
        rows = _candles(plan, client, candidates)
        if not rows:
            return
        latest = _evidence(plan, rows)
        for key in list(rows):
            proof = candidates[key]
            current = owner._history_close(db, day, key, book[key].sid, None, None)
            if (latest.get(key) != proof or not current
                    or tuple(current) != (proof["confirmed"]["price"], proof["confirmed"]["volume"])):
                del rows[key]
    except UNAVAILABLE:
        LOG.info("%s 补报收盘凭据暂不可核实，保留缺项", day)
        return
    if not rows:
        return

    def commit(conn, count):
        if (count != len(rows) or before != ids.stamp(owner.path)
                or _evidence(plan, rows) != {key: candidates[key] for key in rows}):
            raise ValueError("补报复核期间证券身份或收盘依据已变化")
        for key in rows:
            proof = candidates[key]
            current = owner._history_close(conn, day, key, book[key].sid, None, None)
            if not current or tuple(current) != (proof["confirmed"]["price"], proof["confirmed"]["volume"]):
                raise ValueError("补报复核期间收盘记录已变化")
            write(conn, proof)

    plan._append(rows.values(), commit)
    LOG.info("%s 同时刻补报复核新增 %d 条未复权日线，保留首报", day, len(rows))
