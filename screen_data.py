"""Dated closing quotes and corporate actions for the US market."""
from contextlib import suppress
import csv
from datetime import datetime, timezone
import hashlib
import json
from functools import lru_cache
from math import isfinite
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import threading
import time

from daily_sources import (BatchDeferred, ET, Unavailable, qq_code, quote_matches, regular_pair,
                           reports_positive_size, unique_fields)
from event_source import EVENT_FILES, validate_pair
from market_paths import ROOT
from market_sessions import session_close, sessions
import security_master as identities
from universe import US_DEPOSITARY

HOME = ROOT / "data" / "screening"
FEED = "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/"
EVENT_LOCK = threading.RLock()
OTHER = re.compile(
    r"\bfunds?\b|\bclosed[- ]end\b|\b(?:corporate|equity|tangible equity) units?\b|"
    r"\b(?:STRATS|CorTS|ZONES|synthetic fixed.income|backed tr certs|PPlus Tr|"
    r"capital trust [IVX]+|structured products|Tennessee Valley Authority)\b|"
    r" - Depositary Shares$|GraniteShares Gold Trust|"
    r"\b(?:BlackRock|Nuveen|Eaton Vance|Invesco|Gabelli)\b.*\btrust\b",
    re.I,
)


def atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Windows can deny replacement while a reader has the previous file open.
    f = NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".part", delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(payload)
        for attempt in range(6):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(.1 * 2 ** attempt)
    finally:
        tmp.unlink(missing_ok=True)


def save_json(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())


def read_json(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def _closing_decimal(text):
    # Leave a damaged number visible as text. It cannot pass the numeric
    # checks or break the next strict JSON write of unrelated securities.
    value = float(text)
    return value if isfinite(value) else text


def read_closing_archive(path):
    """Keep raw entries for individual vetoes. An invalid file cannot be replaced."""
    try:
        saved = json.loads(path.read_bytes(), parse_float=_closing_decimal, parse_constant=str)
    except FileNotFoundError:
        return {}
    if not isinstance(saved, dict):
        raise ValueError(path.stem + " 收盘凭据格式错误")
    return saved


def save_closing_archive(path, records):
    # An escaped, unpaired surrogate in an unusable legacy row must stay
    # escaped when an unrelated symbol updates. Store no non-finite numbers.
    atomic(path, json.dumps(records, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode())


def stock_listings(snapshot, root=HOME, *, include_pending=False):
    """Listings eligible for quote checks, including US depositary securities."""
    # A verified fund filing is bound to this particular security name.
    # A new issuer reusing its symbol must not inherit an old exclusion.
    path = root / "sources" / "funds.csv"
    excluded = set()
    if path.is_file():
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            excluded = {(r["symbol"], r["name"]) for r in csv.DictReader(f) if r["evidence"]}
    items = snapshot.items
    if include_pending and (book := getattr(snapshot, "issues", {})):
        pending = {k: dict(id=k, symbol=k[2:]) for k, issue in book.items()
                   if k.startswith("s:") and k not in items and not issue.status}
        identities.identify(pending, book, day=getattr(snapshot, "directory_day", ""))
        items = {**items, **pending}
    return {t["symbol"]: t for t in items.values() if t["id"].startswith("s:")
            and t.get("identityIssue") != identities.ABSENT
            and t["category"] in ("equity_candidate", "other") and not OTHER.search(t["name"])
            and (t["symbol"], t["name"]) not in excluded}


def stocks(snapshot, root=HOME):
    """Exclude ADS/ADR before calculating returns, ranks and pending listings."""
    book = getattr(snapshot, "issues", {})
    day = getattr(snapshot, "directory_day", "")
    return {symbol: item for symbol, item in stock_listings(snapshot, root).items()
            if not US_DEPOSITARY.search(item["name"])
            and not identities.verified_ads(item["id"], book.get(item["id"]), day)}


@lru_cache(maxsize=16)
def market_close(day):
    return session_close(day).astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")


def valid_print(record, day):
    """Only an authenticated listing may bind this dated close to a security."""
    if not isinstance(record, dict):
        return False
    try:
        stamp = datetime.strptime(record["time"], "%Y-%m-%d %H:%M:%S")
        return (record["source"] == "tencent_us" and record["asof"] == day
                and stamp.date().isoformat() == day and record["time"] == stamp.isoformat(" ")
                and record["time"] >= market_close(day)
                and type(record["price"]) in (int, float) and isfinite(record["price"])
                and 0 < record["price"] < 2**53 and type(record["volume"]) is int and 0 <= record["volume"] < 2**53)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def closing_reference(record, day):
    """Allow dated legacy comparisons without promoting them to timed trades."""
    if not isinstance(record, dict) or record.get("asof") != day:
        return False
    if "source" in record or "time" in record:
        return valid_print(record, day)
    price, volume = record.get("price"), record.get("volume")
    return (type(price) in (int, float) and 0 < price < 2**53
            and type(volume) is int and 0 <= volume < 2**53)


def parse_closing_quotes(body, day, wanted, *, with_listing=False, with_english=False, conflicts=None):
    """Keep just the closing trade and volume used for independent bar checks."""
    close = market_close(day)
    conflicted, positive, zeros = set(), set(), set()
    result = {}
    for line in body.decode("gb18030", errors="replace").splitlines():
        x = line.split("~")
        if len(x) < 31 or (len(x) > 35 and x[35] != "USD") or (len(x) > 56 and x[56] != "GP"):
            continue
        label = x[0].partition('="')[0]
        code, _, suffix = x[2].rpartition(".")
        if label != "v_us" + code or code not in wanted or suffix not in {
                "N", "OQ", "AM", "A", "P", "Z", "F", "B", "O"}:
            continue
        try:
            stamp = datetime.strptime(x[30], "%Y-%m-%d %H:%M:%S")
            if stamp.date().isoformat() != day or x[30] != stamp.isoformat(" ") or x[30] < close:
                continue
            if reports_positive_size(x):
                positive.add((code, suffix))
            if len(x) < 57:
                continue
            pair = regular_pair(x)
            if pair is None:
                continue
            price, volume = pair
        except (ValueError, OverflowError):
            continue
        row = dict(asof=day, time=x[30], price=price, volume=volume, source="tencent_us")
        if with_listing:
            row.update(name=x[1], suffix=suffix)
        if with_english:
            row["english"] = x[46]
        symbol = wanted[code]
        if not volume:
            zeros.add((code, suffix))
        if symbol in result and result[symbol] != row:
            conflicted.add(symbol)
        result[symbol] = row
    conflicted.update(wanted[code] for code, _ in positive & zeros)
    if conflicts is not None:
        conflicts.update(conflicted)
    return {s: v for s, v in result.items() if s not in conflicted}


def sync_closing_quotes(root, day, names, feeds, progress, batches=(), *, recheck=(), snapshot=None,
                        retry_state=None, withheld=None):
    """Reuse closing prints. Only request symbols with actual cross-source conflicts."""
    path = root / "closing_quotes" / (day + ".json")
    # Never resolve a vendor-code collision by whichever instrument came last.
    mapping, ambiguous = {}, set()
    book = getattr(snapshot, "issues", {})
    symbols = set(names)
    for s in symbols | {key[2:] for key in book}:
        k = qq_code("s:" + s)
        if k and re.fullmatch(r"[A-Z0-9.-]+", k):
            if k in mapping and mapping[k] != s:
                ambiguous.add(k)
            mapping[k] = s
    mapping = {k: s for k, s in mapping.items() if k not in ambiguous and s in symbols}
    exchanges = {label: code for code, label in identities.EXCHANGES.items()}

    def bind(data):
        if not isinstance(names, dict):
            return data
        if getattr(snapshot, "directory_day", day) != day:
            return {}
        if snapshot and getattr(snapshot, "issue_stamp", 0) != identities.stamp(snapshot.dbfile):
            raise ValueError("收盘回执与当前证券目录不一致")
        bound = {}
        for symbol, record in data.items():
            item = names[symbol]
            key = "s:" + symbol
            sid = item.get("securityId")
            if (item.get("id") != key or not sid or not item.get("name") or not item.get("category")
                    or item.get("identityIssue")
                    or item.get("issueStart", "") > day):
                continue
            issue = book.get(key)
            venue = item.get("exchange_code") or exchanges.get(item.get("exchange"))
            if not book:
                issue = identities.Security(key, sid, item["name"], item["category"], venue,
                                            item.get("issuerCik"), item.get("issueStart", ""), "")
            if (not issue or issue.sid != sid or not venue or getattr(issue, "exchange_code", None) != venue
                    or not quote_matches(issue, day, key, qq_code(key), record["suffix"], record["name"],
                                         english=record["english"])):
                continue
            # Do not persist vendor labels. Store the validated local identity.
            record.pop("name")
            record.pop("suffix")
            record.pop("english")
            bound[symbol] = dict(record, securityId=sid)
        return bound
    saved = read_closing_archive(path)
    records = {s: r for s, r in saved.items() if closing_reference(r, day)}
    # An unusable entry cannot supply a trade. Retain it across unrelated
    # rewrites until a newly validated print for this symbol replaces it.
    retained = {s: r for s, r in saved.items() if s not in records}
    initial = records.copy()
    def merge(incoming):
        # Do not rewrite the first bound trade with an equal-time correction.
        # A positive print can supersede a zero, never the reverse.
        for symbol, entry in bind(incoming).items():
            prior = records.get(symbol, {})
            if prior.get("securityId") == entry.get("securityId"):
                stamp = prior.get("time")
                if isinstance(stamp, str) and stamp > entry["time"]:
                    continue
                if entry.get("securityId") and valid_print(prior, day):
                    if prior["volume"] > 0 and entry["volume"] == 0:
                        continue
                    if stamp == entry["time"] and not (prior["volume"] == 0 < entry["volume"]):
                        continue
            records[symbol] = entry
    # A cached value can predate a collision at the vendor. Never reuse it
    # after the exchange starts listing a second possible owner of that code.
    for symbol in names:
        if qq_code("s:" + symbol) in ambiguous:
            records.pop(symbol, None)
    bind_names = isinstance(names, dict)
    for body in batches:
        merge(parse_closing_quotes(body, day, mapping, with_listing=bind_names, with_english=bind_names))
    if batches and records != initial:
        save_closing_archive(path, retained | records)
    todo = sorted(k for k, s in mapping.items() if s in recheck)
    if feeds:
        for start in range(0, len(todo), 75):
            request = todo[start:start + 75]
            progress(f"复核收盘价量 · {start + 1}–{start + len(request)} / {len(todo)}")
            url = "https://qt.gtimg.cn/q=" + ",".join("us" + s for s in request)
            try:
                raw, _ = feeds.get("腾讯收盘复核", url, delay=0.55)
            except BatchDeferred:
                break
            except Unavailable:
                raw = None
            if retry_state is not None:
                retry_state["sent"] = True
            if raw is None:
                if "腾讯收盘复核" in feeds.blocked:
                    break
                continue
            incoming = parse_closing_quotes(raw, day, {k: mapping[k] for k in request},
                                            with_listing=bind_names, with_english=bind_names)
            if incoming:
                prior = records.copy()
                merge(incoming)
                if records != prior:
                    save_closing_archive(path, retained | records)
    if withheld is not None:
        withheld.update((s, r) for s, r in retained.items() if s not in records)
    return records


def _event_time(stamp):
    """Old manifests kept just the UTC date. Only midnight is guaranteed."""
    if not isinstance(stamp, str):
        raise ValueError("公司行动文件时间无效")
    if re.fullmatch(r"\d{4}-\d\d-\d\d", stamp):
        return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?"
                        r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", stamp):
        raise ValueError("公司行动文件缺少有效时区或时间")
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)


@lru_cache(maxsize=32)
def _event_close(stamp):
    instant = _event_time(stamp)
    # sessions() includes the end of the preceding year. Use the actual
    # exchange close here, not the extra delay for requesting daily bars.
    for day, close in reversed(sessions(f"{instant.year:04d}-01-01", instant.year)):
        if close <= instant:
            return day
    raise ValueError("公司行动时间超出交易日历")


def _event_coverage(files, hashes):
    # Only this exact, separately audited historical pair is known to cover
    # the early close on Dec 24 even though the split file changed earlier.
    if hashes == {
        "stock_split_events": "ba55df05229508a282f610c8aa141c4070a799d84fd10027f2def79721446ea5",
        "stock_dividend_events": "7cb5c05ffcd3df4be305482165acb044ff7dd14fb103c37c3d16e8bc7feef2cd",
    } and all(files[k][:10] == d for k, d in zip(EVENT_FILES, ("2026-12-24", "2026-12-27"))):
        return "2026-12-24"
    return min(_event_close(files[key]) for key in EVENT_FILES)


def event_info(folder):
    """Apply the same coverage ceiling to live, cached and offline readers."""
    info = read_json(folder / "events.json", {})
    if "files" not in info:  # Independent ledgers specify their own audited through day.
        return info
    limit = _event_coverage(info["files"], info["hashes"])
    info["through"] = min(info["through"], limit)
    if info.get("finalCheck", "") > info["through"]:
        info.pop("finalCheck")
    return info


def cash_version_day(info):
    """Latest possible share basis of the dividend data, including old date-only files."""
    if "files" not in info:
        return info["through"]
    stamp = info["files"]["stock_dividend_events"]
    # A split may already be effective before that day's ledger is complete.
    # This is an upper bound for withholding ambiguous cash, never for coverage.
    return stamp if len(stamp) == 10 else _event_time(stamp).astimezone(ET).date().isoformat()


def _event_release(manifest, previous, received):
    """Check both publication times before fetching or staging either file."""
    if not isinstance(manifest, dict) or not all(isinstance(manifest.get(k), dict) for k in ("hashes", "files")):
        raise ValueError("公司行动清单结构不完整")
    stamps, hashes = {}, {}
    for key in EVENT_FILES:
        rel = "US/" + key + ".parquet"
        checksum = manifest["hashes"].get(rel)
        if not isinstance(checksum, str) or not re.fullmatch("[a-f0-9]{64}", checksum):
            raise ValueError("公司行动文件缺少有效摘要")
        stamp = manifest["files"].get(rel)
        instant = _event_time(stamp)
        if instant > received:
            raise Unavailable("公司行动发布时间晚于清单接收时刻")
        old = previous.get(key)
        if old and instant < _event_time(old):
            raise Unavailable("公司行动数据源版本回退")
        stamps[key] = stamp if len(stamp) == 10 else instant.isoformat().replace("+00:00", "Z")
        hashes[key] = checksum
    return dict(through=_event_coverage(stamps, hashes), files=stamps, hashes=hashes)


def sync_events(root, day, feeds, *, final=False):
    """Only replace complete files verified against the supplier manifest."""
    source = root / "sources"
    if not feeds:
        return event_info(source)
    try:
        return _sync_events(source, day, feeds, final)
    except OSError as exc:
        raise Unavailable("公司行动文件暂不可读写") from exc


def _sync_events(source, day, feeds, final):
    info = event_info(source)
    existing = {key: source / (key + ".parquet") for key in EVENT_FILES}
    if (info.get("through", "") >= day and isinstance(info.get("hashes"), dict)
            and (not final or info.get("finalCheck") == day)):
        # Older caches may have been promoted after checking only the hashes.
        # A rejected event also warrants a fresh manifest on the next run.
        try:
            rejected = validate_pair(existing, info["hashes"], market_history="files" in info)
        except (ValueError, OSError):
            pass
        else:
            if not rejected and rejected == info.get("rejectedEvents", []):
                return info
    raw, _ = feeds.get("公司行动清单", FEED + "spec.json")
    received = datetime.now(timezone.utc)
    try:
        verified = _event_release(json.loads(raw, object_pairs_hook=unique_fields), info.get("files", {}), received)
    except RecursionError as exc:
        raise ValueError("公司行动清单层级异常") from exc
    except OverflowError as exc:
        raise ValueError("公司行动发布时间超出可核验范围") from exc
    changes, candidates = {}, existing.copy()
    for key, path in existing.items():
        checksum = verified["hashes"][key]
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == checksum:
            continue
        # A verified first file survives a failed second transfer. The running
        # chart and the screener still see the previous complete pair.
        cached = source / "incoming" / path.name
        blob = cached.read_bytes() if cached.is_file() else b""
        reuse = hashlib.sha256(blob).hexdigest() == checksum
        if not reuse:
            blob, _ = feeds.get("公司行动", FEED + "data/US/" + path.name, limit=16000000)
        if not (blob.startswith(b"PAR1") and blob.endswith(b"PAR1")) or hashlib.sha256(blob).hexdigest() != checksum:
            raise Unavailable("公司行动文件校验失败")
        if not reuse:
            atomic(cached, blob)
        changes[path] = blob
        candidates[key] = cached
    # Do not publish the first file of a pair when the other download failed.
    with EVENT_LOCK:
        try:
            rejected = validate_pair(candidates, verified["hashes"], market_history=True)
        except (ValueError, OSError) as exc:
            raise Unavailable("公司行动文件无法完整核验") from exc
        if rejected:
            verified["rejectedEvents"] = rejected
        if final and verified["through"] >= day:
            verified["finalCheck"] = day
        if not changes and (verified == info or not final and dict(verified, finalCheck=day) == info):
            return info
        originals = {path: path.read_bytes() if path.is_file() else None for path in changes}
        try:
            for path, blob in changes.items():
                atomic(path, blob)
            save_json(source / "events.json", verified)
        except OSError:
            for path, old in originals.items():
                if old is not None:
                    atomic(path, old)
                else:
                    path.unlink(missing_ok=True)
            raise
    for path in changes:
        # The pair is live. A busy staging copy is harmless and is always
        # checked against the next manifest before it can be reused.
        with suppress(OSError):
            (source / "incoming" / path.name).unlink(missing_ok=True)
    return verified
