"""Durable post-close checkpoints and a read-only comparison of independent daily bars."""
from collections import OrderedDict
from datetime import date, timedelta
import hashlib
import json
from math import isfinite, ulp
import threading

import duckdb

import daily_store as store
from daily_sources import MarketCacheError, market_file, unique_market_keys
from screen_data import valid_print
import security_master as ids

STEPS = ("收盘初选", "缺项补查", "日线交叉核验", "开盘前终核")


def timetable(close, next_open):
    """Both instants come from the exchange schedule, including half-days and DST."""
    return tuple(int(t.timestamp()) for t in (
        close + timedelta(minutes=30), close + timedelta(hours=2),
        close + timedelta(hours=9), next_open - timedelta(hours=1)))


def read(db, day):
    row = db.execute("SELECT value FROM metadata WHERE name=?", ("close:" + day,)).fetchone()
    review = json.loads(row[0]) if row else {}
    if "cta" in review and review["cta"].get("day") != day:
        raise ValueError("CTA 日结证据日期与核验交易日不符")
    return review


def current(snapshot, day):
    path = snapshot.dbfile
    if not path.is_file():
        return {}
    with store.connect(path) as db:
        return read(db, day)


def write(db, day, review):
    """Record evidence in the caller's transaction."""
    db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
               ("close:" + day, json.dumps(review, ensure_ascii=False, sort_keys=True)))


def save(db, day, review):
    with db:
        write(db, day, review)


def inputs(review):
    """Ignore clock and retry counters. A new verdict matters even without a new bar."""
    return (review.get("step", 0), review.get("market"), review.get("empty", []),
            review.get("conflicts", {}), sorted(review.get("zeroPending", {})),
            review.get("evidence"), review.get("conflictFields", {}), review.get("conflictIds", {}),
            evidence_digest(review.get("screenReceipts", {})), evidence_digest(review.get("cta", {})))


def late_path(root, day):
    return root / "closing_quotes" / "nasdaq" / (day + ".json")


def evidence_digest(data):
    """Receipt identities must survive a change of JSON member order."""
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def read_late(path, *, raw=None):
    try:
        proof = json.loads(path.read_bytes() if raw is None else raw)
    except ValueError as exc:
        raise ValueError(path.stem + " 补充收盘证据格式错误") from exc
    if not isinstance(proof, dict) or not proof:
        raise ValueError(path.stem + " 补充收盘证据格式错误")
    return proof


def late_entries(saved, day, receipts):
    """Only an acknowledgement for this exact dated issue and observation can retire it."""
    if not isinstance(saved, dict):
        raise ValueError(day + " 补充收盘证据格式错误")
    if not saved:
        return {}
    entries = saved.get("entries")
    if (saved.get("day") != day or not isinstance(entries, dict)
            or saved.get("digest") != evidence_digest([day, entries])):
        raise ValueError(day + " 补充收盘证据校验失败")

    def acknowledged(key, record):
        receipt = receipts.get(key)
        if not isinstance(record, dict) or not isinstance(receipt, dict):
            return False
        observed, checked = record.get("captured"), receipt.get("captured")
        return (record.get("securityId") and record["securityId"] == receipt.get("securityId")
                and all(type(t) in (int, float) and 0 < t < 2**53 and isfinite(t) for t in (observed, checked))
                and observed <= checked
                and receipt.get("proof") == evidence_digest([day, key, record]))

    return {key: record for key, record in entries.items() if not acknowledged(key, record)}


def retained_print(entries, key, sid, close, volume):
    """Recheck just the contested fields against the current unadjusted bar."""
    record = entries.get(key)
    if record and record["securityId"] == sid:
        return (record["c"][1] if "c" in record else close,
                record["v"][1] if "v" in record else volume)


def current_observations(prices, captured, entries, receipts, security_id):
    """Reject restored batches. Equal timestamps may only repeat the same evidence."""
    if not entries and not receipts:
        return prices
    accepted = prices.copy()
    for key in prices.keys() & (entries.keys() | receipts.keys()):
        sid, observed = security_id(key), prices[key]
        entry = entries.get(key)
        if entry and sid == entry["securityId"]:
            if captured < entry["captured"] or (captured == entry["captured"] and
                    any(entry[f][1] != observed[i] for i, f in enumerate("cv") if f in entry)):
                del accepted[key]
                continue
        receipt = receipts.get(key)
        if receipt and sid == receipt["securityId"]:
            if captured < receipt["captured"] or (captured == receipt["captured"] and
                    receipt["quote"] != evidence_digest(observed)):
                del accepted[key]
    return accepted


def _prior_date(proof, day):
    """A broken per-symbol receipt cannot certify the date of the last sale."""
    previous = proof.get("previous") if isinstance(proof, dict) else None
    if not isinstance(previous, str) or not isinstance(day, str) or previous >= day:
        return None
    try:
        return previous if date.fromisoformat(previous).isoformat() == previous else None
    except ValueError:
        return None


def prior_only(review, *, book=None, items=None, confirmed=False):
    """Withhold a questioned price, but label it as a prior sale only with a date."""
    result = set()
    tape = review.get("cta", {})
    for key, proof in tape.get("previous", {}).items():
        sid = proof.get("securityId") if isinstance(proof, dict) else None
        if confirmed and not _prior_date(proof, tape.get("day")):
            continue
        if book is not None and (key not in book or book[key].status or sid and book[key].sid != sid):
            continue
        if items is not None and sid and items.get(key, {}).get("securityId") != sid:
            continue
        result.add(key)
    return result


def prior_dates(path, book, through):
    """Index dated CTA decisions by the current security, including days without a bar."""
    if not book or not through or not path.is_file():
        return {}
    days = {}
    with store.connect(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
            return days
        for name, raw in db.execute("""
                SELECT name, json_extract(value, '$.cta') FROM metadata
                WHERE name BETWEEN 'close:' AND ? AND name GLOB 'close:????-??-??'
                  AND instr(value, '"cta"')>0 ORDER BY name""", ("close:" + through,)):
            if raw is None:
                continue
            day = name[6:]
            receipt = json.loads(raw)
            if date.fromisoformat(day).isoformat() != day or receipt.get("day") != day:
                raise ValueError("CTA 日结证据日期与核验交易日不符")
            # Pending name changes retain the historical SID until resolved.
            # A hold today must not clear an earlier hold on that same issue.
            for key, proof in receipt.get("previous", {}).items():
                issue = book.get(key)
                if (issue and issue.sid and _prior_date(proof, day) and issue.sid == proof.get("securityId")
                        and issue.ticker == key and issue.start <= day):
                    days.setdefault(key, []).append(day)
    return days


# Only the latest digest and unmatched results for each archive are useful.
# Keep coverage out of the key storage: the full daily roster can be large.
_print_cache = OrderedDict()
_print_lock = threading.Lock()


def _missing_prints(archive, digest, covered):
    """Cache only unmatched, dated prints. A late bar changes the coverage key."""
    signature = digest, hashlib.sha256(covered.encode()).digest()
    with _print_lock:
        cached = _print_cache.get(archive)
        if cached and cached[0] == signature:
            _print_cache.move_to_end(archive)
            return cached[1]
    payload = archive.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("核验期间历史收盘记录发生变化")
    records = json.loads(payload)
    if not isinstance(records, dict):
        raise ValueError("历史收盘记录格式错误")
    missing = records.keys() - set(json.loads(covered))
    result = tuple(("s:" + symbol, row["securityId"]) for symbol in sorted(missing)
                   if valid_print(row := records[symbol], archive.stem)
                   and row["volume"] > 0 and isinstance(row.get("securityId"), str) and row["securityId"])
    with _print_lock:
        _print_cache[archive] = signature, result
        _print_cache.move_to_end(archive)
        if len(_print_cache) > 4096:
            _print_cache.popitem(last=False)
    return result


def missing_trade_dates(path, root, book, baseline, through, prior, *, version=None):
    """Past positive prints without a bar interrupt comparisons, never create a candle.

    The current session has a separate live review. Only inspect the incremental
    period, where SQLite can prove a source row is absent. The immutable base
    and zero-volume replacements have their own checks.
    """
    folder = root / "closing_quotes"
    directory = ids.path_for(path)
    if (not book or not baseline or not through or baseline >= through or not folder.is_dir()
            or not path.is_file() or not directory.is_file()):
        return {}
    days = {}
    cutoff = version if version is not None else 2**63 - 1
    with store.connect(path) as db, store.connect(directory) as master:
        for archive in sorted(folder.glob("????-??-??.json")):
            day = archive.stem
            if not baseline < day < through:
                continue
            # The key covers the actual set of bars, even after a database
            # restore with an identical maximum sequence. Never cache SID joins.
            covered = db.execute("""
                SELECT json_group_array(symbol) FROM (
                    SELECT substr(ticker,3) AS symbol FROM bars
                    WHERE day=? AND seq<=? AND ticker LIKE 's:%' ORDER BY ticker)
                """, (day, cutoff)).fetchone()[0]
            for key, sid in _missing_prints(archive, store.file_hash(archive), covered):
                issue = book.get(key)
                if (not issue or key != issue.ticker or issue.sid != sid or issue.start > day
                        or not store.valid_identity(key, day) or day in prior.get(key, ())):
                    continue
                dated = master.execute("""
                    SELECT o.ticker,o.sid,o.observed_name,o.observed_category,
                           coalesce(o.observed_exchange,f.exchange_code),o.observed_cik,f.start,f.evidence
                    FROM observations o JOIN firms f USING(sid) JOIN editions e ON e.day=o.day
                    WHERE o.day=? AND o.ticker=? AND o.sid=? AND o.status=''
                      AND f.ticker=o.ticker AND f.start<=o.day
                      AND (o.observed_exchange IS NOT NULL OR f.exchange_code=?)
                    """, (day, key, sid, issue.exchange_code)).fetchone()
                if dated and ids.same_market(ids.Security(*dated), issue, day):
                    days.setdefault(key, []).append(day)
    return days


def _relevant(key, sid, book, items):
    """Discard a finding only when both issuer IDs prove it belongs to another listing."""
    current = (getattr(book.get(key), "sid", None) if book is not None
               else items.get(key, {}).get("securityId") if items is not None else None)
    return not (isinstance(sid, str) and sid and isinstance(current, str) and current) or sid == current


def zero_pending(review, *, book=None, items=None):
    return {key for key, proof in review.get("zeroPending", {}).items()
            if not isinstance(proof, dict) or _relevant(key, proof.get("securityId"), book, items)}


def conflicts(review, *, items=None, book=None):
    ids = review.get("conflictIds", {})
    result = {key: reason for key, reason in review.get("conflicts", {}).items()
              if _relevant(key, ids.get(key), book, items)}
    for key in sorted(zero_pending(review, book=book, items=items)):
        result[key] = "零成交记录与同日成交证据不符，等待日线复核"
    for key in prior_only(review, book=book, items=items, confirmed=True):
        prior = review["cta"]["previous"][key]["previous"]
        warning = f"CTA 有成交量，综合收盘价沿用 {prior}，无当日综合高低价"
        result[key] = " / ".join(filter(None, (result.get(key), warning)))
    return result


def references(owner, client, day, keys, *, download, directory=None):
    """Prefer a validated local daily file, including the original backfill's QC copy."""
    if directory is None:
        current = getattr(owner, "identity_day", "")
        directory = ()
        if current == day:
            directory = owner.identities
        elif current:
            # Only a dotted vendor symbol can have a second, dollar-sign spelling.
            # Today's unique match cannot certify that symbol for a missing edition.
            keys = set(keys)
            dotted = {k for k in keys if "." in k or "$" in k}
            if dotted:
                path = getattr(owner, "path", None)
                dated, directory = ids.directory(path, day, exact=True) if path else ("", {})
                if dated != day or not directory:
                    keys -= dotted
    keys = unique_market_keys(keys, directory)
    if not keys:
        return []
    name = day + ".parquet"
    for path in (client.cache / name, owner.data_root / "ten_year/stocks/qa/volume" / name):
        if path.is_file():
            try:
                bars = market_file(path, day, keys)
                if bars:
                    return bars
            except (MarketCacheError, duckdb.Error):
                # Feeds.stocks can replace its own broken download. Never edit the original.
                continue
    if download:
        return client.stocks(day, keys)
    return []


def local_day(owner, db, day):
    """The base and incremental tables have disjoint (security, day) keys."""
    rows = {}
    if day == owner.baseline["s"] and owner.base_file:
        with duckdb.connect(config={"threads": 2, "memory_limit": "384MB"}) as con:
            store.base_view(con, owner.base_file, store.replacements(db))
            base = con.execute("""SELECT 's:' || symbol,open,high,low,close,volume,source
                                  FROM daily_base WHERE date_et=?::DATE""", [day]).fetchall()
        rows.update((r[0], r[1:]) for r in base if r[0] in owner.covered["s"])
    table = store.observed_bars(db, getattr(owner, "identities", {}))
    for item in db.execute(f"""SELECT ticker,open,high,low,close,volume,source FROM {table}
                              WHERE day=? AND ticker LIKE 's:%'""", (day,)):
        if item[0] in rows:
            raise ValueError("核验发现重复股票日线")
        rows[item[0]] = tuple(item[1:])
    return rows


def price_conflict(price, other):
    """Exactly a cent or 0.5% (whichever is greater) is still within tolerance."""
    return abs(price - other) > max(.01, .005 * price) + ulp(price) + ulp(other)


LABELS = dict(o="开盘价", h="最高价", l="最低价", c="收盘价", v="成交量")


def volume_conflict(volume, other):
    # A tolerance for late prints cannot turn no trading into a trading day.
    return (volume == 0) != (other == 0) or abs(other - volume) > max(100, .03 * volume)


def differing_fields(bar, ref):
    fields = []
    for key, a, b in zip("ohlc", bar[:4], (ref.open, ref.high, ref.low, ref.close), strict=True):
        if price_conflict(a, b):
            fields.append(key)
    if volume_conflict(bar[4], ref.volume):
        fields.append("v")
    return fields


def nasdaq_fields(close, volume, observation):
    """Apply the same close and share tolerances to both early and late observations."""
    if not observation:
        return []
    fields = []
    if price_conflict(close, observation[0]):
        fields.append("c")
    if volume_conflict(volume, observation[1]):
        fields.append("v")
    return fields


def reason(source, fields):
    return source + "与本地" + "、".join(LABELS[k] for k in fields) + "不符" if fields else ""


def difference(bar, ref):
    return reason("日文件", differing_fields(bar, ref))


def evidence_version(refs, secondary, volume_revision):
    """Version the actual dated price/volume inputs, independently of fetch times."""
    primary = sorted((r.ticker, r.day, r.source, r.open, r.high, r.low, r.close, r.volume) for r in refs)
    inputs = "source-fields-v2", primary, sorted(secondary.items()), volume_revision
    return hashlib.sha256(json.dumps(inputs, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def retain_disputes(owner, review, secondary):
    """The rolling Nasdaq cache may lose yesterday's response, not its unresolved objections."""
    result = secondary.copy()
    for key, observation in review.get("nasdaqDisputes", {}).items():
        issue = owner.identities.get(key)
        if (issue and not issue.status and issue.sid == review.get("conflictIds", {}).get(key)):
            result.setdefault(key, observation)
    return result


def unresolved(review, key, security):
    """A missing source cannot retract a field-specific objection made by that source."""
    sid = review.get("conflictIds", {}).get(key)
    if sid and (not security or sid != security.sid):
        return {}
    previous = review.get("sourceFields", {}).get(key)
    if previous:
        return previous.copy()
    # Earlier editions only retained the source label and field names.
    previous = {}
    for section in review.get("conflicts", {}).get(key, "").split(" / "):
        if not section:
            continue
        source = "nasdaq" if section.startswith("Nasdaq") else "market"
        names = [k for k, name in LABELS.items() if name in section]
        previous[source] = names or review.get("conflictFields", {}).get(key) or list(LABELS)
    return previous


def compare(owner, db, day, refs, *, secondary=None, prior=None, fresh_late=None):
    local = local_day(owner, db, day)
    conflicts, fields, issues, disputes, sources = {}, {}, {}, {}, {}
    compared = primary = 0
    secondary = secondary or {}
    prior = prior or {}
    receipts = prior.get("screenReceipts", {}).copy()
    fresh, captured, entries = fresh_late or ({}, None, {})
    by_key = {}
    for ref in refs:
        key = ref.ticker
        if key in by_key or ref.day != day or not ref.valid():
            raise ValueError("全市场核验文件重复、日期或价格异常")
        by_key[key] = ref
    # A restore can retain the audit while omitting a candle. A hold may
    # likewise prevent comparison for a single pass. Neither is a correction.
    # Preserve the original attribution without signing a new observation.
    prior_conflicts = prior.get("conflicts", {})
    checks = (local.keys() & (by_key.keys() | secondary.keys())) | prior_conflicts.keys()
    for key in sorted(checks):
        if (key not in local or owner.blocked(key, day)
                or not all(store.bar_number(v) for v in local[key][:5])):
            if key in prior_conflicts and _relevant(key, prior.get("conflictIds", {}).get(key),
                                                    owner.identities, None):
                conflicts[key] = prior_conflicts[key]
                for name, dest in (("conflictFields", fields), ("conflictIds", issues),
                                   ("sourceFields", sources), ("nasdaqDisputes", disputes)):
                    if key in prior.get(name, {}):
                        dest[key] = prior[name][key]
            continue
        bar = local[key]
        security = owner.identities.get(key)
        previous = unresolved(prior, key, security)
        ref = by_key.get(key)
        if ref:
            primary += int(bar[5] == ref.source)
            previous["market"] = differing_fields(bar, ref)
        if key in secondary:
            disagreement = nasdaq_fields(bar[3], bar[4], secondary[key])
            previous["nasdaq"] = disagreement
            if disagreement:
                disputes[key] = list(secondary[key])
            # A genuine new quote has now been compared with the local bar.
            # Any remaining objection is in this official, source-specific result.
            if key in fresh and security and not security.status:
                entry, receipt = entries.get(key), receipts.get(key)
                if entry and entry["securityId"] != security.sid:
                    entry = None
                if receipt and receipt["securityId"] != security.sid:
                    receipt = None
                if entry or receipt or disagreement or key in prior.get("nasdaqDisputes", {}):
                    proof = evidence_digest([day, key, entry]) if entry else (receipt or {}).get("proof")
                    receipts[key] = dict(securityId=security.sid, captured=captured, proof=proof,
                                         quote=evidence_digest(secondary[key]))
        # Count securities once and never count a comparison to the original feed.
        compared += int(key in secondary or (ref is not None and bar[5] != ref.source))
        issue = " / ".join(filter(None, (reason("日文件", previous.get("market")),
                                         reason("Nasdaq ", previous.get("nasdaq")))))
        if issue:
            conflicts[key] = issue
            sources[key] = {k: v for k, v in previous.items() if v}
            fields[key] = [k for k in LABELS if any(k in v for v in sources[key].values())]
            if security:
                issues[key] = security.sid
    result = dict(compared=compared, primary=primary, conflicts=conflicts,
                  comparison="compared" if compared else "unavailable",
                  conflictFields=fields, conflictIds=issues, nasdaqDisputes=disputes, sourceFields=sources)
    if receipts:
        result["screenReceipts"] = receipts
    return result
