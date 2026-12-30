"""Tencent US regular-close market caps. No part of this feed is Nasdaq evidence."""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
import re
import threading

from daily_sources import ET, Feeds, SUFFIX, Unavailable, qq_code
from market_sessions import session_close
from screen_data import US_DEPOSITARY, read_json, save_json

URL = "https://qt.gtimg.cn/q="
# Keep only the listing, regular print and the evidence for *total* market cap.
# Never use free float (44), extended-hours prices or a second ADR conversion.
COLUMNS = (0, 2, 3, 6, 30, 35, 36, 45, 46, 53, 56, 62, 42)
PRICE = re.compile(r"[0-9]{1,10}\.[0-9]{2,6}")
CAP = re.compile(r"[0-9]{1,8}\.[0-9]{5}")
WHOLE = re.compile(r"[1-9][0-9]{0,15}")
MAX_USD = 2**53 - 1
BATCH = 75
MIN_COVERAGE = 0.75


def fingerprint(rows):
    body = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(body).hexdigest()


def read(path, day):
    if not path.is_file() or path.stat().st_size > 12_000_000:
        return {}
    try:
        batch = read_json(path)
        rows = batch["rows"]
        if (batch["source"] == "Tencent" and batch["day"] == day and batch["schema"] == 1
                and isinstance(rows, dict) and all(isinstance(v, list) and len(v) == len(COLUMNS) + 1
                                                  and all(isinstance(x, str) for x in v) for v in rows.values())
                and batch["sha256"] == fingerprint(rows)):
            return rows
    except (KeyError, TypeError, ValueError, OSError):
        pass
    return {}


def listings(snapshot, day, candidates):
    """Map codes against the entire dated directory, including excluded listings."""
    issues = snapshot.issues
    counts = Counter(qq_code(key) for key in issues if key.startswith("s:"))
    mapping = {}
    for key, item in candidates.items():
        issue = issues.get(key)
        code = qq_code(key)
        if (code and re.fullmatch(r"[A-Z0-9]+(?:[.-][A-Z0-9]+)?", code)
                and counts[code] == 1 and issue and issue.ticker == key and not issue.status
                and issue.sid == item["securityId"] and issue.start <= day
                and issue.exchange_code in SUFFIX and issue.name == item["name"]):
            mapping[code] = (key, issue.sid, SUFFIX[issue.exchange_code])
    return mapping


def _parse(bodies, mapping, day):
    result = {}
    for body in bodies:
        for line in body.decode("gb18030", errors="replace").splitlines():
            parts = line.split("~")
            code = parts[0].partition('="')[0].removeprefix("v_us")
            if code not in mapping or len(parts) <= max(COLUMNS) or parts[30][:10] != day:
                continue
            key, sid, _ = mapping[code]
            row = [sid, *[parts[i] for i in COLUMNS]]
            # Ambiguous codes in a batch must not be decided by response order.
            result[key] = None if key in result and result[key] != row else row
    return result


def _depositary_matches(name, ratio):
    if not US_DEPOSITARY.search(name) or not re.fullmatch(r"[1-9]\d{0,5}:[1-9]\d{0,5}", ratio):
        return False
    # Reject a contradiction when the official listing explicitly specifies
    # the number of ordinary shares. The vendor amount is never multiplied.
    match = re.search(r"\brepresenting\s+([a-z]+|\d+)(?:\s+\(\d+\))?\s+(?:class\s+\w+\s+)?ordinary\b",
                      name, re.I)
    if not match:
        return True
    words = "zero one two three four five six seven eight nine ten".split()
    amount = match[1].lower()
    units = words.index(amount) if amount in words else int(amount) if amount.isdecimal() else None
    receipts, shares = map(int, ratio.split(":"))
    return units is not None and units * receipts == shares


def _value(row, code, sid, venue, close, observed, name, same_listing, now):
    if not isinstance(row, list) or len(row) != len(COLUMNS) + 1 or not all(isinstance(x, str) for x in row):
        return None
    identity, label, symbol, price, volume, stamp, currency, volume2, cap, issuer, cap2, kind, shares, ratio = row
    if (identity != sid or label != f'v_us{code}="200' or symbol != f"{code}.{venue}"
            or currency != "USD" or kind != "GP" or not issuer or len(issuer) > 256
            or not PRICE.fullmatch(price) or not WHOLE.fullmatch(volume) or volume != volume2
            or not CAP.fullmatch(cap) or cap != cap2 or not WHOLE.fullmatch(shares)):
        return None
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
    except ValueError:
        return None
    if moment > now or not close <= moment < close + timedelta(hours=1):
        return None
    # Match the exchange and issuer as well as the exact vendor symbol. Different
    # classes of the same issuer are separate listings and must never be summed.
    if ratio and not _depositary_matches(name, ratio):
        return None
    if not (same_listing(name, issuer) or name.casefold() == (issuer + " Common Stock").casefold()
            or ratio and same_listing(name, issuer + " American Depositary Shares")):
        return None
    px, count = Decimal(price), int(shares)
    if (not px or abs(float(px) - observed[0]) > .0101
            or abs(int(volume) - observed[1]) > max(50, .03 * observed[1])):
        return None
    # 45 and 53 report USD 100M with five decimal places. The last price may
    # itself be rounded, so use its displayed precision when checking the unit.
    dollars = int(Decimal(cap) * 100_000_000)
    tolerance = Decimal(500) + Decimal("0.5").scaleb(px.as_tuple().exponent) * count
    if (not 0 < dollars <= MAX_USD or abs(px * count - dollars) > tolerance
            or abs(px * count - dollars) > max(500, dollars // 100)):
        return None
    return dollars


def verified(rows, mapping, day, candidates, daily, same_listing, now):
    close = session_close(day).astimezone(ET)
    caps = {}
    for code, (key, sid, venue) in mapping.items():
        item = candidates[key]
        value = _value(rows.get(key), code, sid, venue, close, daily[key], item["name"], same_listing, now)
        if value:
            caps[key] = value
    return caps


def collect(path, day, mapping, batches, saved, now, stop=None):
    """Reuse the updater's prints. Only missing evidence may make a network call."""
    rows = dict(saved)
    incoming = _parse(batches, mapping, day)
    moment = int(now.timestamp())
    attempt = path.with_name("tencent-attempt.json")
    last = read_json(attempt, {})
    tried = last.get("securities", {}) if last.get("day") == day else {}
    # A later first print (or volume correction) must have its own budget.
    # Retrying a set of difficult listings must not lock out the whole market.
    def reserve(sid):
        count, _ = tried.get(sid, (0, 0))
        tried[sid] = [count + 1, moment + 1800]

    for key, row in incoming.items():
        old = rows.get(key)
        if row is None or (old and (old[8], old[12]) != (row[8], row[12])):
            # Conflicting total or share count. Do not keep the first result.
            rows.pop(key, None)
        elif not old:
            rows[key] = row
    todo = []
    for code, (key, sid, _) in sorted(mapping.items()):
        if key in incoming:
            if key not in saved or key not in rows:
                reserve(sid)
            continue
        count, retry_at = tried.get(sid, (0, 0))
        if key not in rows and count < 4 and moment >= retry_at:
            todo.append(code)
    if todo:
        feeds = Feeds(stop or threading.Event(), path.parent)
        try:
            for start in range(0, len(todo), BATCH):
                codes = todo[start:start + BATCH]
                for code in codes:
                    reserve(mapping[code][1])
                try:
                    data, _ = feeds.get("腾讯美股市值", URL + ",".join("us" + c for c in codes), delay=.55)
                except Unavailable:
                    if feeds.blocked:
                        break
                    continue
                found = _parse((data,), {c: mapping[c] for c in codes}, day)
                rows.update({key: row for key, row in found.items() if row})
        finally:
            feeds.close()
    if todo or incoming:
        save_json(attempt, dict(day=day, securities=tried))
    return rows
