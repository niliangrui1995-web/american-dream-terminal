"""Verified USD market caps for the latest closed US session, Nasdaq first.

The published amount is the vendor's for this exact listing. Do not combine
classes or apply ADR conversion factors. A missing match has no fallback value.
"""
from collections import Counter
from datetime import datetime, time
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import unicodedata

import duckdb
import requests

import close_review
import daily_store as store
from daily_sources import ET
from market_sessions import calendar, session_close
import screen_data
import security_master
import tencent_caps


URL = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&offset=0&download=true"
MAX_FEED_BYTES = 25_000_000
LOG = logging.getLogger("market_cap")
_LOCK = threading.Lock()
MIN_UNDATED_MATCHES = 1000
MAX_ATTEMPTS = 3  # Ordinary attempts. Reserve one more for the pre-open check.
RETRY_SECONDS = 30 * 60
SECOND_WINDOW = 2 * 3600  # Second market checkpoint after the exchange bell.
LATE_WINDOW = 5 * 3600    # Four extended hours, then an hour for the screener to roll.
MAX_USD = 2**53 - 1
LISTING_RULES = 3
# A review stays open for this issuer until a documented resolution. Set
# the exclusive end date only after verifying the new basis against filings.
REVIEW_BASIS = {
    "s:KLAR": (2003292, "2026-12-24", None, "普通股与无经济权益股类"),
    "s:ONON": (1858985, "2026-12-24", None, "A、B 类股的换算比例"),
    "s:SMDS": (2145470, "2026-12-24", None, "存托股与基础普通股的换算比例"),
    "s:XP": (1787425, "2026-12-24", None, "流通在外股份与库存股"),
}


def basis_review(item, day):
    issuer = item.get("issuerCik")
    record = (next((r for r in REVIEW_BASIS.values() if r[0] == issuer), None)
              if issuer else REVIEW_BASIS.get(item.get("id")))
    if not record:
        return None
    _, start, end, reason = record
    if (item.get("last") == day and start <= day
            and (not end or day < end) and item.get("securityId") and not item.get("identityIssue")):
        return f"{day} 市值待核 · {reason}口径存在分歧，自 {start} 起暂停用于市值筛选"


# An LP common unit is an equity interest. Packaged units, preferred units
# and securities representing a basket of shares remain excluded.
LP_EQUITY = re.compile(
    r"\bL\.?P\.?\s+(?:-\s+)?Common Units?(?: representing limited partner(?:ship)? interests?)?$", re.I
)
NON_STOCK = re.compile(
    r"\b(?:warrants?|wts?|adw|units?|rights?(?!\s+to\s+receive)|preferred|preference|"
    r"debentures?|notes?|bonds?|etfs?|etns?|funds?|closed[- ]end|subscription receipts?|"
    r"exchange[- ]traded|structured products?|index[- ]linked)\b", re.I
)
CLASS = re.compile(r"\b(?:class|series)\s+(?:[A-Z](?:-?\d+)?|\d+)\b", re.I)
DESCRIPTION = re.compile(
    r"\s+(?:(?:common |ordinary |capital |registered |subordinate |voting |new common |"
    r"common subordinate voting |subordinate voting |non-voting |american ordinary |ord\.? )"
    r"(?:stock|shares?|shs?)|american deposit[oa]ry|adss?|adrs?|par value)\b", re.I
)
NUMBER = re.compile(r"\$?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
FIELDS = ("symbol", "name", "lastsale", "volume", "marketCap")


def _issuer(name):
    value = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    value = DESCRIPTION.split(CLASS.split(value, 1)[0], 1)[0]
    value = re.sub(r"\((?:de|ny|tx|va|nv|the|canada|bermuda)\)", "", value)
    value = re.sub(r"\b(?:the|and)\b|&", "", value)
    value = re.sub(r"\bcorporation\b", "corp", value)
    value = re.sub(r"\blimited\b", "ltd", value)
    return re.sub(r"\W+", "", value)


def _non_stock(name):
    return NON_STOCK.search(LP_EQUITY.sub("", name)) is not None


def _same_listing(local, remote):
    if not remote or _non_stock(remote) or _non_stock(local):
        return False
    if bool(LP_EQUITY.search(local)) != bool(LP_EQUITY.search(remote)):
        return False
    if bool(screen_data.US_DEPOSITARY.search(local)) != bool(screen_data.US_DEPOSITARY.search(remote)):
        return False
    a, b = CLASS.search(local), CLASS.search(remote)
    if a and b and a[0].casefold() != b[0].casefold():
        return False
    if " ".join(local.split()).casefold() == " ".join(remote.split()).casefold():
        return True
    name = _issuer(local)
    return bool(name) and name == _issuer(remote)


def _amount(value):
    raw = str(value).strip()
    if len(raw) > 36 or not NUMBER.fullmatch(raw):
        return None
    number = Decimal(raw.lstrip("$").replace(",", ""))
    return number if 0 < number <= MAX_USD else None


def _asof(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    value = str(value).strip()
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", value):
        return datetime.strptime(value, "%m/%d/%Y").date().isoformat()
    stamp = datetime.fromisoformat(value)
    return (stamp.astimezone(ET) if stamp.tzinfo else stamp).date().isoformat()


def _feed(payload, day):
    result = json.loads(payload)
    if result["status"]["rCode"] != 200:
        raise ValueError("Nasdaq 市值批次状态异常")
    data = result["data"]
    asof = _asof(data.get("asOf"))
    if asof and asof != day:
        raise ValueError("Nasdaq 市值日期与收盘交易日不一致")
    if not isinstance(data["rows"], list) or not 0 < len(data["rows"]) <= 50000:
        raise ValueError("Nasdaq 市值列表为空或格式变化")
    rows = {}
    for row in data["rows"]:
        code = row["symbol"]
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)?", code):
            continue
        symbol = code.replace("/", ".")
        # Even identical duplicates can mask a share-class mapping collision.
        rows[symbol] = None if symbol in rows else {k: row.get(k) for k in FIELDS}
    return asof, rows


def _day(snapshot):
    return max((item["last"] for key, item in snapshot.items.items() if key.startswith("s:")), default="")


def _folder(snapshot):
    return Path(snapshot.dbfile).parent / "market_caps"


def cache_path(snapshot, day):
    return _folder(snapshot) / f"{day}.json"


def backup_path(snapshot, day):
    return _folder(snapshot) / f"tencent-{day}.json"


def _root(snapshot):
    return Path(snapshot.files["s"][0]).parent / "screening"


def _now():
    return datetime.now(ET)


def _latest(moment):
    return calendar(moment.astimezone(ET).date().isoformat(), moment)[1]


def _fetch_window(moment, day):
    """Do not mistake an intraday screener for the preceding session's close."""
    local = moment.astimezone(ET)
    _, latest, next_ready = calendar(local.date().isoformat(), moment)
    in_session = (next_ready.astimezone(ET).date() == local.date() and local.time() >= time(9, 30))
    return latest == day and not in_session


def _current(snapshot, day):
    return (bool(day) and _latest(_now()) == day
            and getattr(snapshot, "asof", day) == day
            and getattr(snapshot, "directory_day", "") in ("", day)
            and snapshot.issue_stamp == security_master.stamp(snapshot.dbfile)
            and getattr(snapshot, "volume_revision", 0) == store.volume_cutoff(snapshot.dbfile))


def _stamp(snapshot):
    def tag(path):
        if not path.is_file():
            return None
        info = path.stat()
        return [info.st_size, info.st_mtime_ns]

    return [tag(Path(snapshot.files["s"][0])), tag(_root(snapshot) / "sources" / "funds.csv")]


def _eligible(item, day):
    return (item["id"] == "s:" + item["symbol"] and item["last"] == day
            and item["category"] in ("equity_candidate", "other")
            and "$" not in item["symbol"] and not item["symbol"].endswith((".U", ".W", ".R"))
            and item.get("securityId") and not item.get("identityIssue")
            and item.get("issueStart", "0001-01-01") <= day and not _non_stock(item["name"]))


def daily_observations(snapshot, day):
    """Use the same base and SQLite sequence cutoff as the quote API."""
    with duckdb.connect(config={"threads": 2, "memory_limit": "512MB"}) as db:
        path = str(snapshot.files["s"][0])
        store.base_view(db, path, getattr(snapshot, "repaired", ()))
        source = "source" if "source" in db.table("daily_base").columns else "NULL"
        rows = db.execute(f"""SELECT 's:' || symbol, close, volume, {source} FROM daily_base
                              WHERE date_et=?::DATE""", [day]).fetchall()
    if snapshot.version and Path(snapshot.dbfile).is_file():
        with store.connect(snapshot.dbfile) as db:
            table = store.snapshot_bars(db, snapshot)
            rows.extend(db.execute(f"""SELECT ticker,close,volume,NULL FROM {table}
                WHERE day=? AND ticker LIKE 's:%' AND seq<=?""", (day, snapshot.version)))
    unique = {}
    for key, close, volume, source in rows:
        unique[key] = None if key in unique else (close, volume, source)
    return unique


class PendingVolume(ValueError):
    """A well-formed response awaiting the independent end-of-day volume check."""


def _validate(snapshot, day, payload, *, captured=None):
    asof, quotes = _feed(payload, day)
    daily = daily_observations(snapshot, day)
    counts, skipped, values = Counter(), {}, {}
    volumes = {}
    for symbol, item in screen_data.stock_listings(snapshot, _root(snapshot)).items():
        key = item["id"]
        bar = daily.get(key)
        quote = quotes.get(symbol)
        if not _eligible(item, day):
            skipped[key] = "inactive_or_ineligible"
        elif (not bar or not all(v is not None and math.isfinite(v) and v > 0 for v in bar[:2])
              or item["close"] != bar[0]):
            skipped[key] = "missing_or_invalid_session"
        elif quote is None:
            skipped[key] = "duplicate" if symbol in quotes else "no_listing"
        elif not isinstance(quote["name"], str) or not _same_listing(item["name"], quote["name"]):
            skipped[key] = "identity"
        else:
            price, volume = _amount(quote["lastsale"]), _amount(quote["volume"])
            if (not str(quote["lastsale"]).strip().startswith("$") or not price
                    or abs(float(price) - bar[0]) > .0101):
                skipped[key] = "price"
            elif (not volume or volume != int(volume)
                  or abs(int(volume) - bar[1]) > max(50, .03 * bar[1])):
                skipped[key] = "volume"
            else:
                counts["matched"] += 1
                # The historical feed rounds share counts to hundreds. Only
                # restore precision on that feed and within the rounding bin.
                if (bar[2] == "ayush" and bar[1] % 100 == 0
                        and 0 < abs(int(volume) - bar[1]) <= 50):
                    volumes[key] = [item["securityId"], bar[0], int(bar[1]), int(volume)]
                cap = _amount(quote["marketCap"])
                amount = int(cap.to_integral_value(rounding=ROUND_HALF_UP)) if cap else 0
                if basis_review(item, day):
                    skipped[key] = "share_basis"
                elif not amount:
                    skipped[key] = "no_market_cap"
                else:
                    values[key] = [item["securityId"], item["close"], amount]
    counts.update(skipped.values())
    comparable = len(skipped) + len(values) - counts["inactive_or_ineligible"] - counts["missing_or_invalid_session"]
    if not values or (not asof and counts["matched"] < max(comparable * .9, MIN_UNDATED_MATCHES)):
        threshold = max(comparable * .9, MIN_UNDATED_MATCHES)
        error = (PendingVolume if not asof and values and counts["volume"]
                 and counts["matched"] + counts["volume"] >= threshold else ValueError)
        raise error(f"Nasdaq 同日价量匹配不足（匹配 {counts['matched']}/{comparable}，可用市值 {len(values)}，"
                    f"价格差异 {counts['price']}，成交量差异 {counts['volume']}，"
                    f"身份差异 {counts['identity']}），保留原有市值缓存")
    digest = hashlib.sha256(payload).hexdigest()
    # A response with quotes but almost no caps is an outage for screening,
    # even when it has a valid session date. Do not supersede a usable backup.
    if comparable >= 1000 and len(values) < comparable * tencent_caps.MIN_COVERAGE:
        raise ValueError(f"Nasdaq 当日可用市值不足（{len(values)}/{comparable}）")
    if not asof and captured is None:
        # Revalidating a stored response after late bars must use its original
        # acquisition time, never the current wall clock.
        batch = screen_data.read_json(_folder(snapshot) / "source.json", {})
        if batch.get("day") == day and batch.get("sha256") == digest:
            captured = batch["captured"]
    return dict(day=day, version=snapshot.version, identityRevision=str(snapshot.issue_stamp), listingRules=LISTING_RULES,
                volumeRevision=getattr(snapshot, "volume_revision", 0),
                files=_stamp(snapshot), source="Nasdaq", asOf=asof, sourceURL=URL,
                sourceSHA256=digest, counts=dict(counts), captured=captured, volumes=volumes,
                checked=comparable, skipped=skipped, entries=values)


class FeedUnavailable(ValueError):
    """A transient provider outage, distinct from a rejected data batch."""


def response_bytes(response):
    if response.status_code != 200:
        error = FeedUnavailable if response.status_code in (502, 503, 504) else ValueError
        raise error(f"Nasdaq 市值抓取失败，HTTP {response.status_code}")
    # Limit decoded bytes as they arrive. Never log a provider's response body.
    body = bytearray()
    for chunk in response.iter_content(65536):
        if len(body) + len(chunk) > MAX_FEED_BYTES:
            raise ValueError(f"Nasdaq 市值响应超过 {MAX_FEED_BYTES} 字节")
        body.extend(chunk)
    return bytes(body)


def _download():
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    with requests.get(URL, headers=headers, timeout=(5, 20), allow_redirects=False, stream=True) as response:
        return response_bytes(response)


def _session_matches(data, day):
    """An inferred date needs the same acquisition window and quorum on reuse."""
    if data.get("day") != day or data.get("source") != "Nasdaq":
        return False
    if data.get("asOf") is not None:
        return data["asOf"] == day
    try:
        stamp = datetime.fromisoformat(data["captured"])
        matched = data["counts"]["matched"]
        return (stamp.tzinfo is not None and _fetch_window(stamp, day)
                and max(MIN_UNDATED_MATCHES, data["checked"] * .9) <= matched <= data["checked"])
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def _cache_read(snapshot, day):
    try:
        data = screen_data.read_json(cache_path(snapshot, day))
    except (ValueError, OSError):
        return None
    if (isinstance(data, dict) and isinstance(data.get("entries"), dict) and data["entries"]
            and data.get("listingRules") == LISTING_RULES and _session_matches(data, day)
            and data.get("version") == snapshot.version and data.get("files") == _stamp(snapshot)
            and data.get("volumeRevision", 0) == getattr(snapshot, "volume_revision", 0)
            and data.get("identityRevision") == str(snapshot.issue_stamp)
            and all(_entry_valid(k, v) for k, v in data["entries"].items())):
        return data


def _entry_valid(key, entry):
    if not key.startswith("s:") or not isinstance(entry, list) or len(entry) != 3:
        return False
    sid, close, amount = entry
    return (isinstance(sid, str) and bool(sid.strip())
            and type(close) in (float, int) and 0 < close <= MAX_USD
            and type(amount) is int and 0 < amount <= MAX_USD)


def revision(snapshot):
    """Only notify a running terminal when the visible cap/volume inputs change."""
    day = _day(snapshot)
    baseline = getattr(snapshot, "baseline", {}).get("s")
    def digest(key):
        try:
            return store.file_hash(cache_path(snapshot, key)) if key else None
        except FileNotFoundError:
            return None
    state = (day, snapshot.version, getattr(snapshot, "volume_revision", 0), str(snapshot.issue_stamp), _current(snapshot, day),
             _stamp(snapshot), digest(day), digest(baseline) if day != baseline else None)
    return hashlib.sha256(json.dumps((*state, digest("tencent-" + day))).encode()).hexdigest()[:24]


def _stored_batch(folder, day):
    try:
        batch = screen_data.read_json(folder / "source.json", {})
        if batch.get("day") != day:
            return None
        payload = batch["payload"].encode("utf-8")
        if hashlib.sha256(payload).hexdigest() != batch["sha256"]:
            return None
        stamp = datetime.fromisoformat(batch["captured"])
        if stamp.tzinfo is None or not _fetch_window(stamp, day):
            return None
        # Older caches did not mark a batch verified. Only reuse one if a
        # validated publication exists for the very same response.
        if not batch.get("verified"):
            prior = screen_data.read_json(folder / f"{day}.json", {})
            if prior.get("sourceSHA256") != batch["sha256"]:
                return None
        return payload
    except (OSError, KeyError, ValueError, AttributeError, TypeError):
        return None


def cached_closes(folder, day, directory):
    """Read corroborating close and volume from an already validated Nasdaq response."""
    try:
        payload = _stored_batch(folder, day)
        if payload is None:
            return {}
        _, rows = _feed(payload, day)
        prices = {}
        for symbol, row in rows.items():
            key = "s:" + symbol
            name = directory.get(key, {}).get("name")
            if (not row or not name or not isinstance(row["name"], str)
                    or not _same_listing(name, row["name"])
                    or not str(row["lastsale"]).strip().startswith("$")):
                continue
            price, volume = _amount(row["lastsale"]), _amount(row["volume"])
            if price and volume and int(volume) == volume:
                prices[key] = (float(price), int(volume))
        return prices
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        return {}


def _retry_allowed(day, stamp, previous, count, retry_at, final):
    """Spread attempts across provider publication windows, including short days."""
    if previous.get("final"):
        return False
    if final:
        # A late failure never consumes the independent pre-open opportunity.
        return True
    if stamp < retry_at:
        return False
    close = session_close(day).timestamp()
    if stamp < close + SECOND_WINDOW:
        return count < 1
    if stamp < close + LATE_WINDOW:
        return count < 2
    if count < MAX_ATTEMPTS:
        return True
    # Older jobs could spend every attempt before the late window. Admit one
    # late check only with evidence that the last backoff already ended then.
    # Keep the original count. The next persisted attempt cannot qualify again.
    return (count == MAX_ATTEMPTS and "retryAfter" in previous
            and close < retry_at <= close + LATE_WINDOW)


def _recheck_pending(snapshot, day, folder):
    """An unverified response is never a cache hit. Re-run the full same-day validator."""
    revision = getattr(snapshot, "volume_revision", 0)
    if not revision:
        return None
    try:
        batch = screen_data.read_json(folder / "pending-volume.json", {})
        if (batch.get("day") != day or batch.get("verified") is not False
                or batch.get("transport") not in ("direct", "worker")
                or not 0 <= batch["volumeRevision"] < revision
                or batch["identityRevision"] != str(snapshot.issue_stamp)):
            return None
        stamp = datetime.fromisoformat(batch["captured"])
        if stamp.tzinfo is None or stamp > _now() or not _fetch_window(stamp, day):
            return None
        payload = batch["payload"].encode("utf-8")
        if len(payload) > MAX_FEED_BYTES or hashlib.sha256(payload).hexdigest() != batch["sha256"]:
            return None
        result = _validate(snapshot, day, payload, captured=batch["captured"])
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        return None
    if not _current(snapshot, day):
        return None
    screen_data.save_json(folder / "source.json", dict(batch, verified=True, volumeRevision=revision))
    return result


def _fetch_validated(snapshot, day, folder, secondary=None):
    """No timer or sleep. Retry only when the existing update loop calls us."""
    now = _now()
    if not _fetch_window(now, day):
        return None
    attempt = folder / "attempt.json"
    previous = screen_data.read_json(attempt, {})
    review = close_review.current(snapshot, day)
    final = review.get("step") == 4
    count = 0
    relay = False
    if previous.get("day") == day:
        count = previous.get("count", 1)
        retry_at = previous.get("retryAfter", attempt.stat().st_mtime + RETRY_SECONDS)
        if not _retry_allowed(day, now.timestamp(), previous, count, retry_at, final):
            # Old attempt records lacked an outcome. Only a completed legacy
            # catch-up can use the new path once. Never reset its counter.
            legacy = "relay" not in previous and count == MAX_ATTEMPTS + 1
            late = session_close(day).timestamp() + LATE_WINDOW
            if (not secondary or final or previous.get("final") or previous.get("relay")
                    or count < MAX_ATTEMPTS or now.timestamp() < max(late, retry_at)
                    or not previous.get("unavailable", legacy)):
                return None
            relay = True
    # Reuse the working transport for the single reserved final request if the
    # direct route failed and the dated market file now confirms changed volumes.
    via_worker = relay or bool(secondary and final and previous.get("day") == day
                              and previous.get("relay") and not previous.get("unavailable")
                              and review.get("market") == "ready" and review.get("volumeConfirmed"))
    record = dict(day=day, count=count + int(not relay), final=final, relay=via_worker,
                  retryAfter=now.timestamp() + RETRY_SECONDS)
    screen_data.save_json(attempt, record)
    try:
        try:
            payload = secondary() if via_worker else _download()
        except (requests.Timeout, requests.ConnectionError, FeedUnavailable):
            record["unavailable"] = True
            raise
        captured = _now()
        if not _fetch_window(captured, day):
            raise ValueError("Nasdaq 市值请求跨越可用收盘时段")
        transport = "worker" if via_worker else "direct"
        try:
            result = _validate(snapshot, day, payload, captured=captured.isoformat())
        except PendingVolume:
            if _current(snapshot, day):
                screen_data.save_json(folder / "pending-volume.json", dict(
                    day=day, captured=captured.isoformat(), sha256=hashlib.sha256(payload).hexdigest(),
                    identityRevision=str(snapshot.issue_stamp), volumeRevision=getattr(snapshot, "volume_revision", 0),
                    verified=False, transport=transport, payload=payload.decode("utf-8")))
            raise
        if not _current(snapshot, day):
            raise ValueError("证券目录或交易日已变更")
        screen_data.save_json(folder / "source.json", dict(
            day=day, captured=captured.isoformat(), sha256=result["sourceSHA256"],
            verified=True, transport=transport, payload=payload.decode("utf-8")))
        return result
    except Exception:
        record["retryAfter"] = _now().timestamp() + RETRY_SECONDS
        screen_data.save_json(attempt, record)
        raise


def revalidate_stored(snapshot, day):
    """After a late bar, rebind only the already verified batch for that session."""
    if day != _day(snapshot) or snapshot.directory_day != day:
        raise ValueError("缺少补核交易日的证券目录")
    folder = _folder(snapshot)
    with _LOCK, store.writer_lock(folder / "refresh") as locked:
        if not locked:
            raise RuntimeError("市值数据正在更新")
        if _cache_read(snapshot, day):
            return
        payload = _stored_batch(folder, day)
        if payload is not None:
            screen_data.save_json(cache_path(snapshot, day), _validate(snapshot, day, payload))


def _refresh(snapshot, day, secondary=None):
    folder = _folder(snapshot)
    with _LOCK, store.writer_lock(folder / "refresh") as locked:
        if not locked or not _current(snapshot, day):
            return
        cached = _cache_read(snapshot, day)
        if cached:
            return len(cached["entries"])
        payload = _stored_batch(folder, day)
        result = None
        if payload is not None:
            try:
                result = _validate(snapshot, day, payload)
            except ValueError:
                # Late bars can enlarge the quorum. The normal time and retry
                # limits still apply, and historical/offline runs never fetch.
                LOG.info("%s 已存市值批次未通过新行情复核，检查是否允许重新取数", day)
        if result is None and payload is None:
            result = _recheck_pending(snapshot, day, folder)
        if result is None:
            result = _fetch_validated(snapshot, day, folder, secondary if payload is None else None)
        if result and _current(snapshot, day):
            screen_data.save_json(cache_path(snapshot, day), result)
            return len(result["entries"])


def refresh(snapshot, *, progress=None, secondary=None):
    """Run from the existing post-close worker. Market caps must not block quote updates."""
    try:
        day = _day(snapshot)
        if progress:
            progress("核对 Nasdaq 美元市值")
        count = _refresh(snapshot, day, secondary)
        if count is not None:
            LOG.info("%s Nasdaq 市值已核对 %d 只", day, count)
        return count
    except Exception:
        LOG.warning("市值核对未完成，保留已验证的本地缓存", exc_info=True)
        return None


def _backup(snapshot, day, *, batches=None, stop=None):
    """Keep the independent Nasdaq price/volume proofs separate from backup caps."""
    if not getattr(snapshot, "issues", None) or snapshot.directory_day != day:
        return {}
    path = backup_path(snapshot, day)
    if batches is None and not path.is_file():
        return {}
    # A snapshot's ID, bars and cutoffs are immutable. Revalidate again after
    # a corrected close, a listing change or even a same-size source rewrite.
    rows = tencent_caps.read(path, day)
    conflicts = close_review.conflicts(close_review.current(snapshot, day))
    generation = (day, snapshot.version, snapshot.issue_stamp, getattr(snapshot, "volume_revision", 0),
                  _stamp(snapshot), frozenset(conflicts))
    digest = tencent_caps.fingerprint(rows)
    prior = getattr(snapshot, "_backup_caps", None)
    if batches is None and prior and prior[0] == (generation, digest):
        return prior[1].copy()
    if not rows and batches is None:
        return {}
    daily = daily_observations(snapshot, day)
    candidates = {}
    for item in screen_data.stock_listings(snapshot, _root(snapshot)).values():
        key = item["id"]
        bar = daily.get(key)
        if (_eligible(item, day) and not basis_review(item, day) and key not in conflicts
                and bar and item["close"] == bar[0]
                and all(v is not None and math.isfinite(v) and v > 0 for v in bar[:2])):
            candidates[key] = item
    mapping = tencent_caps.listings(snapshot, day, candidates)
    caps = tencent_caps.verified(rows, mapping, day, candidates, daily, _same_listing, _now())
    if batches is not None:
        saved = {key: rows[key] for key in caps}
        rows = tencent_caps.collect(path, day, mapping, batches, saved, _now(), stop)
        if not _current(snapshot, day) or not _fetch_window(_now(), day):
            return {}
        if rows != saved:
            caps = tencent_caps.verified(rows, mapping, day, candidates, daily, _same_listing, _now())
            accepted = {key: rows[key] for key in caps}
            if accepted != saved:
                digest = tencent_caps.fingerprint(accepted)
                screen_data.save_json(path, dict(source="Tencent", day=day, schema=1, sha256=digest, rows=accepted))
    # Dated rows still need broad coverage. Preserve good packets after an
    # interrupted fetch, without publishing a screen based on a tiny subset.
    if len(caps) < len(candidates) * tencent_caps.MIN_COVERAGE:
        caps = {}
    snapshot._backup_caps = ((generation, digest), caps.copy())
    return caps


def ensure_backup(snapshot, batches, *, stop=None):
    """Only after a primary attempt. Reuse this run's prints before requesting missing caps."""
    try:
        day = _day(snapshot)
        if not day or not getattr(snapshot, "issues", None) or not _fetch_window(_now(), day):
            return
        folder = _folder(snapshot)
        with _LOCK, store.writer_lock(folder / "refresh") as locked:
            if not locked or not _current(snapshot, day) or _cache_read(snapshot, day):
                return
            if screen_data.read_json(folder / "attempt.json", {}).get("day") != day:
                return
            caps = _backup(snapshot, day, batches=batches, stop=stop)
            if caps:
                LOG.info("%s Nasdaq 批次不可用，已核对腾讯美股备用市值 %d 只", day, len(caps))
            else:
                LOG.warning("%s 备用市值未通过核验，继续待核", day)
            return len(caps)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, OverflowError, sqlite3.Error, duckdb.Error):
        LOG.warning("备用市值不可用，保留待核状态", exc_info=True)


def screen_data_source(snapshot, day, *, live=False):
    """Use only the verified batch matching the screen's session, data and issue IDs."""
    if not day or day != _day(snapshot) or getattr(snapshot, "directory_day", "") not in ("", day):
        return {}, None, None
    try:
        if live and not _current(snapshot, day):
            return {}, None, None
        cache = _cache_read(snapshot, day)
        if not cache:
            fallback = _backup(snapshot, day)
            return (fallback, day, "Tencent") if fallback else ({}, None, None)
        valid = {}
        for key, (sid, close, amount) in cache["entries"].items():
            item = snapshot.items.get(key)
            if (item and item["id"] == key and _eligible(item, day) and item["securityId"] == sid
                    and item["close"] == close and not basis_review(item, day)):
                valid[key] = amount
        return valid, cache.get("asOf") if valid else None, "Nasdaq" if valid else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error, duckdb.Error):
        LOG.warning("本地市值缓存不可用", exc_info=True)
        return {}, None, None


def screen_batch(snapshot, day, *, live=False):
    return screen_data_source(snapshot, day, live=live)[:2]


def cap_basis(meta):
    if meta.get("capSource") == "Tencent":
        return "腾讯美股收盘"
    return "Nasdaq 标注" if meta["capAsOf"] else "收盘价量匹配"


def screen_caps(snapshot, day):
    return screen_batch(snapshot, day)[0]


def previous_logo_ids(snapshot, day, minimum):
    """Return identity approvals only. Never supply old amounts to a quote or screen."""
    if not day or getattr(snapshot, "directory_day", None) != day or snapshot.asof != day:
        return None, {}
    try:
        if cache_path(snapshot, day).exists():
            return None, {}
        # The current close is not eligible until the exchange's 30-minute delay.
        previous = _latest(session_close(day))
        folder = _folder(snapshot)
        old = screen_data.read_json(cache_path(snapshot, previous), {})
        if (not _session_matches(old, previous) or old.get("listingRules") != LISTING_RULES
                or old.get("sourceURL") != URL or old.get("files") != _stamp(snapshot)
                or not isinstance(old.get("entries"), dict)):
            return None, {}
        raw = _stored_batch(folder, previous)
        if not raw or hashlib.sha256(raw).hexdigest() != old.get("sourceSHA256"):
            return None, {}
        dated, issues = security_master.directory(snapshot.dbfile, previous, exact=True)
        if dated != previous or not issues:
            return None, {}
        asof, rows = _feed(raw, previous)
        if asof != old.get("asOf"):
            return None, {}
        ids = {}
        for key, entry in old["entries"].items():
            if not _entry_valid(key, entry) or entry[2] < minimum:
                continue
            item = snapshot.items.get(key)
            if (not item or not _eligible(item, day) or basis_review(item, day)
                    or item.get("issueStart", "") > previous or item.get("first", "") > previous
                    or security_master.blocked(issues, key, previous)
                    or issues[key].sid != entry[0] or item["securityId"] != entry[0]):
                continue
            row = rows.get(key[2:])
            amount = _amount(row["marketCap"]) if row else None
            if (amount and int(amount.to_integral_value(rounding=ROUND_HALF_UP)) == entry[2]
                    and isinstance(row["name"], str) and _same_listing(item["name"], row["name"])):
                ids[key] = entry[0]
        return previous, ids
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error):
        # Optional artwork must never block a market update.
        return None, {}


def base_volumes(snapshot):
    """Keep the baseline correction when new sessions arrive. Never edit raw bars."""
    day = getattr(snapshot, "baseline", {}).get("s")
    if not day:
        return {}
    try:
        # The base file remains fixed while the incremental sequence advances.
        data = screen_data.read_json(cache_path(snapshot, day), {})
        if (not _session_matches(data, day) or not data.get("volumes")
                or data["files"][0] != _stamp(snapshot)[0]):
            return {}
        conflicts = close_review.conflicts(close_review.current(snapshot, day))
        result = {}
        for key, entry in data["volumes"].items():
            sid, _, original, exact = entry
            item = snapshot.items.get(key)
            if (item and key not in conflicts and sid and item.get("securityId") == sid
                    and not item.get("identityIssue") and item["first"] <= day <= item["last"]
                    and type(original) is int and original > 0 and original % 100 == 0
                    and type(exact) is int and 0 < exact <= MAX_USD and 0 < abs(original - exact) <= 50):
                result[key] = entry
        return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        LOG.warning("成交量校验记录不可用，保留源行情", exc_info=True)
        return {}


def catalog(snapshot):
    """The live quote page additionally requires the latest closed session."""
    day = _day(snapshot)
    caps, asof, provider = screen_data_source(snapshot, day, live=True)
    result = dict(day=day, version=snapshot.version, identityRevision=str(snapshot.issue_stamp),
                  source=provider or "Nasdaq", caps=caps)
    if caps:
        result["asOf"] = asof
        notes = {}
        for key, item in snapshot.items.items():
            if key not in caps and (note := basis_review(item, day)):
                notes[key] = [item["securityId"], note]
        if notes:
            result["capReview"] = notes
    volumes = base_volumes(snapshot)
    if volumes:
        if provider == "Tencent":
            result["volumeSource"] = "Nasdaq"
        result.update(volumeDay=snapshot.baseline["s"], volumes=volumes)
    return result
