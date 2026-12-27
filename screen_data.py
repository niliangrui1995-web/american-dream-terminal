"""Dated US float and corporate-action inputs. Never impute float from total shares."""
import csv
from datetime import date, datetime
import hashlib
import json
from functools import lru_cache
from math import isclose, isfinite
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import threading
import time

from daily_sources import ET, Unavailable, qq_code
from daily_store import ROOT

HOME = ROOT / "data" / "screening"
FEED = "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/"
EVENT_FILES = ("stock_split_events", "stock_dividend_events")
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


def stocks(snapshot, root=HOME):
    # A verified fund filing is bound to this particular security name.
    # A new issuer reusing its symbol must not inherit an old exclusion.
    path = root / "sources" / "funds.csv"
    excluded = set()
    if path.is_file():
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            excluded = {(r["symbol"], r["name"]) for r in csv.DictReader(f) if r["evidence"]}
    from security_master import ABSENT
    return {t["symbol"]: t for t in snapshot.items.values() if t["id"].startswith("s:")
            and t.get("identityIssue") != ABSENT
            and t["category"] in ("equity_candidate", "other") and not OTHER.search(t["name"])
            and (t["symbol"], t["name"]) not in excluded}


@lru_cache(maxsize=16)
def market_close(day):
    from daily_update import sessions
    day = date.fromisoformat(day).isoformat()
    end = dict(sessions(day, int(day[:4]))).get(day)
    if end is None:
        raise ValueError(day + " 非美股交易日")
    return end.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")


def parse_capital(body, day, wanted):
    """Validate symbol, date, currency, unit, float vs total and both implied market caps.

    US quote fields 62 and 63 are share counts. The feed's field 38 can have
    a different denominator. Do not use that rounded turnover value.
    """
    result = {}
    for line in body.decode("gb18030", errors="replace").splitlines():
        x = line.split("~")
        if len(x) < 64 or x[35] != "USD" or x[56] != "GP":
            continue
        label = x[0].partition('="')[0]
        code, _, suffix = x[2].rpartition(".")
        if label != "v_us" + code or code not in wanted or suffix not in {
                "N", "OQ", "AM", "A", "P", "Z", "F", "B", "O"}:
            continue
        try:
            stamp = datetime.strptime(x[30], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
            if stamp.date().isoformat() != day:
                continue
            price, volume = float(x[3]), int(x[6])
            if not isfinite(price) or price <= 0 or volume < 0 or volume != int(x[36]):
                continue
            total, free = int(x[62] or 0), int(x[63] or 0)
            total_cap, free_cap = float(x[45] or 0) * 1e8, float(x[44] or 0) * 1e8
        except (ValueError, OverflowError):
            continue
        note = ""
        if x[30] < market_close(day):
            note = "股本快照早于当日收盘"
        elif min(free, total) <= 0:
            note = "缺流通股本"
        elif free > total:
            note = "流通股本超过总股本"
        elif (not all(isfinite(v) and v > 0 for v in (total_cap, free_cap))
              or not isclose(free_cap, free / total * total_cap, rel_tol=0.001, abs_tol=1200)
              or not isclose(price, free_cap / free, rel_tol=0.003, abs_tol=0.006 + 600 / free)):
            note = "市值与股本不符"
        row = dict(asof=day, time=x[30], price=price, volume=volume, total=total or None,
                   shares=free if not note else None, note=note, source="tencent_us")
        symbol = wanted[code]
        if symbol in result and result[symbol] != row:
            row.update(shares=None, note="股本来源重复且不一致")
        result[symbol] = row
    return result


def sync_capital(root, day, names, feeds, progress, batches=(), *, retry=False, recheck=()):
    path = root / "capital" / (day + ".json")
    # Never resolve a vendor-code collision by whichever instrument came last.
    mapping, ambiguous = {}, set()
    for s in names:
        k = qq_code("s:" + s)
        if k and re.fullmatch(r"[A-Z0-9.-]+", k):
            if k in mapping and mapping[k] != s:
                ambiguous.add(k)
            mapping[k] = s
    for k in ambiguous:
        mapping.pop(k)
    def bind(data):
        if isinstance(names, dict):
            for symbol, record in data.items():
                issue = names.get(symbol, {}).get("securityId")
                if issue:
                    record["securityId"] = issue
        return data
    records = {s: r for s, r in read_json(path, {}).items() if r.get("asof") == day}
    def merge(incoming):
        # Fallback quotes can finish out of order. An older print for the same
        # security must never overwrite a newer closing observation.
        for symbol, entry in bind(incoming).items():
            prior = records.get(symbol, {})
            if (prior.get("securityId") == entry.get("securityId") and
                    prior.get("time", "") > entry.get("time", "")):
                continue
            records[symbol] = entry
    # A cached value can predate a collision at the vendor. Never reuse it
    # after the exchange starts listing a second possible owner of that code.
    for symbol in names:
        if qq_code("s:" + symbol) in ambiguous:
            records.pop(symbol, None)
    for body in batches:
        merge(parse_capital(body, day, mapping))
    if batches:
        save_json(path, records)
    todo = sorted(k for k, s in mapping.items() if s not in records or s in recheck or
                  (isinstance(names, dict) and records[s].get("securityId")
                   and names[s].get("securityId") != records[s]["securityId"]) or
                  (records[s].get("time") and records[s]["time"] < market_close(day)) or
                  (retry and not records[s].get("shares")))
    if feeds:
        for start in range(0, len(todo), 75):
            request = todo[start:start + 75]
            progress(f"补充流通股本 · {start + 1}–{start + len(request)} / {len(todo)}")
            url = "https://qt.gtimg.cn/q=" + ",".join("us" + s for s in request)
            try:
                raw, _ = feeds.get("腾讯股本", url, delay=0.55)
            except Unavailable:
                if "腾讯股本" in feeds.blocked:
                    break
                continue
            incoming = parse_capital(raw, day, {k: mapping[k] for k in request})
            if incoming:
                merge(incoming)
                save_json(path, records)
    return records


def sync_events(root, day, feeds):
    """Only replace complete files verified against the supplier manifest."""
    source = root / "sources"
    info = read_json(source / "events.json", {})
    if not feeds:
        return info
    existing = {key: source / (key + ".parquet") for key in EVENT_FILES}
    hashes_now = {key: hashlib.sha256(path.read_bytes()).hexdigest()
                  for key, path in existing.items() if path.is_file()}
    if info.get("through", "") >= day and len(hashes_now) == len(EVENT_FILES) and (
            hashes_now == info.get("hashes")):
        return info
    manifest = json.loads(feeds.get("公司行动清单", FEED + "spec.json")[0])
    dates, hashes, changes = {}, {}, {}
    for key in EVENT_FILES:
        rel = "US/" + key + ".parquet"
        path = source / (key + ".parquet")
        checksum = manifest["hashes"][rel]
        dates[key] = date.fromisoformat(manifest["files"][rel][:10]).isoformat()
        if dates[key] < info.get("files", {}).get(key, ""):
            raise Unavailable("公司行动数据源版本回退")
        hashes[key] = checksum
        if hashes_now.get(key) == checksum:
            continue
        blob, _ = feeds.get("公司行动", FEED + "data/" + rel, limit=16000000)
        if not (blob.startswith(b"PAR1") and blob.endswith(b"PAR1")) or hashlib.sha256(blob).hexdigest() != checksum:
            raise Unavailable("公司行动文件校验失败")
        changes[path] = blob
    through = min(dates.values())
    info = dict(through=through, files=dates, hashes=hashes)
    # Do not publish the first file of a pair when the other download failed.
    with EVENT_LOCK:
        originals = {path: path.read_bytes() if path.is_file() else None for path in changes}
        try:
            for path, blob in changes.items():
                atomic(path, blob)
            save_json(source / "events.json", info)
        except OSError:
            for path, old in originals.items():
                if old is not None:
                    atomic(path, old)
                else:
                    path.unlink(missing_ok=True)
            raise
    return info
