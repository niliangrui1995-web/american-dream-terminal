"""Daily-only price adapters. Dates are US exchange dates, never PC-local dates."""

from contextlib import contextmanager, suppress
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import json
import logging
from math import isfinite
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from urllib.parse import quote

import duckdb
import requests

from closing_proof import SUFFIX, market_suffix
from daily_store import DailyBar
from listing_continuity import IPXX, LGCY, SLBT, SLGL
from market_sessions import ET, session_close
from market_symbols import CBOE_OHLC, CBOE_PREFIX, history_symbol, history_url
from security_master import SEC, clean, issue_id, listing_at, parse_listings, parse_sec

UTC = timezone.utc
LOG = logging.getLogger("feeds")
BAD_RESPONSE_LIMIT = 8
MARKET_LIMIT = 8_388_608
MARKET_URL = "https://marketparquet.com/api/data/download/stock_daily/{}.parquet"
CBOE = frozenset(CBOE_OHLC)
CNYES = {
    "SPX": "INX",
    "DJI": "DJI",
    "DJTA": "DJT",
    "DJUA": "DJU",
    "IXIC": "IXIC",
    "MID": "MID",
    "NBI": "NBI",
    "NDX": "NDX",
    "RUI": "RUI",
    "RUT": "RUT",
    "SOX": "SOX",
}
KAGGLE = {"SPX": "GSPC", **{s: s for s in ("RUA", "SP600", "RUI", "RUT", "MID", "DJI", "IXIC", "VIX")}}


class Paused(Exception):
    """Stop at a batch boundary, leaving committed bars in place."""


class Unavailable(Exception):
    pass


class BatchDeferred(Unavailable):
    """No request was sent after consecutive unusable replies in this pass."""


class MarketCacheError(ValueError):
    """A market file failed validation, independently of the requested symbols."""


class MarketAliasError(ValueError):
    """Different securities share a vendor symbol. Re-downloading cannot resolve it."""


def _retry_at(value):
    """Keep only a numeric lower bound from an upstream Retry-After header."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return 0
    try:
        if value.isascii() and value.isdigit():
            until = int(time.time()) + int(value) + 1
        else:
            stamp = parsedate_to_datetime(value)
            until = int(stamp.timestamp()) if stamp.tzinfo else 0
        return until if 0 < until < 253402300800 else 0
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return 0


def fetch_ciks(client):
    # One bounded public directory request, never a per-issuer crawl.
    try:
        blob, _ = client.get("SEC 发行人目录", SEC, limit=3_000_000, delay=1.1,
                             headers={"User-Agent": "AmericanDreamTerminal/1.0 "
                                      "(https://github.com/niliangrui1995-web/american-dream-terminal)"})
        values = parse_sec(blob)
        return values if len(values) > 3000 else {}
    except (Unavailable, ValueError, KeyError, TypeError):
        return {}


def make_bar(key, day, o, h, l, c, v, source):
    try:
        row = DailyBar(
            key, day, float(o), float(h), float(l), float(c), None if v is None else float(v), source
        )
        return row if row.valid() else None
    except (ValueError, TypeError, OverflowError):
        return None


def _market_codes(keys, *, strict=True):
    mapping = {}
    for key in keys:
        if key.startswith("s:"):
            symbol = key[2:].replace("$", ".")
            if symbol in mapping:
                if strict:
                    raise MarketAliasError("不同证券映射到相同报价代码")
                mapping[symbol] = None  # A third spelling must not resurrect an ambiguous code.
            else:
                mapping[symbol] = key
    return mapping


def unique_market_keys(keys, directory=()):
    """Count aliases across the dated directory before narrowing to requested stocks."""
    wanted = set(keys)
    mapping = _market_codes(wanted.union(directory), strict=False)
    return wanted.intersection(mapping.values())


def market_rows(path, day):
    """Read and validate the whole original before any security-specific selection."""
    with duckdb.connect(config={"threads": 2, "memory_limit": "256MB"}) as con:
        rows = con.execute(
            """
            SELECT symbol, "date"::VARCHAR, asset_type, open, high, low, close, volume
            FROM read_parquet(?) LIMIT 50001
        """,
            [str(path)],
        ).fetchall()
    if not rows or len(rows) > 50000 or any(d != day or kind != "Stock" for _, d, kind, *_ in rows):
        raise MarketCacheError("股票日文件交易日或类型不符")
    records = {r[0]: r[3:] for r in rows}
    if len(records) != len(rows):
        raise MarketCacheError("股票日文件有重复代码")
    return records


def market_file(path, day, keys, *, read=market_rows):
    mapping = _market_codes(keys)
    return [
        b
        for symbol, ohlcv in read(path, day).items()
        if symbol in mapping
        if (b := make_bar(mapping[symbol], day, *ohlcv, "marketparquet"))
    ]


@contextmanager
def _market_draft(folder, day, data):
    """Close before DuckDB reads the file and remove any uncommitted draft."""
    tmp = NamedTemporaryFile(dir=folder, prefix=day + ".", suffix=".part", delete=False)
    draft = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        yield draft
    finally:
        draft.unlink(missing_ok=True)


def _market_digest(path):
    if not path.is_file() or not 8 <= path.stat().st_size <= MARKET_LIMIT:
        raise ValueError("市场日文件缺失或大小异常")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _market_edition(path, day):
    """Keep every symbol and the original numeric values until the subset check."""
    fields = ("symbol", "date", "asset_type", "open", "high", "low", "close", "volume")
    try:
        with duckdb.connect(config={"threads": 2, "memory_limit": "256MB"}) as con:
            result = con.execute("SELECT * FROM read_parquet(?) LIMIT 50001", [str(path)])
            columns = [r[0] for r in result.description]
            if sorted(columns) != sorted(fields):
                raise ValueError("市场日文件字段不符")
            indices = [columns.index(name) for name in fields]
            types = [result.description[i][1].id for i in indices]
            numeric = {"integer", "bigint", "smallint", "tinyint", "float", "double", "decimal",
                       "uinteger", "ubigint", "usmallint", "utinyint", "hugeint", "uhugeint"}
            if types[:3] != ["varchar", "date", "varchar"] or not set(types[3:]) <= numeric:
                raise ValueError("市场日文件字段类型异常")
            rows = result.fetchall()
    except duckdb.Error as exc:
        raise ValueError("市场日文件无法读取") from exc
    if not 0 < len(rows) <= 50000:
        raise ValueError("市场日文件行数异常")
    edition = {}
    for row in rows:
        symbol, when, kind, *values = (row[i] for i in indices)
        if (when != day or kind != "Stock" or not symbol or symbol in edition
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", symbol)):
            raise ValueError("市场日文件日期、类型或证券代码异常")
        edition[symbol] = values
    return edition


def _market_trade(values):
    o, h, l, c, v = values
    return (all(x is not None and isfinite(x) for x in values) and 0 < l <= o <= h and l <= c <= h
            and 0 < v < 2**53 and int(v) == v)


def _market_additions(day, original, updated, mapping):
    for symbol, before in original.items():
        after = updated.get(symbol)
        if before == after:
            continue
        # A provider can change its Parquet column from DOUBLE to DECIMAL.
        # Compare the full decimal values, without a tick tolerance or rounding.
        if after is None or any(b is None or not isfinite(b) or Decimal(str(a)) != Decimal(str(b))
                                for a, b in zip(before, after, strict=True)):
            raise ValueError("市场日文件补报删除或修改了原记录")
    # A broken new row affects that security alone. Never replace a base row.
    added = (updated.keys() - original.keys()) & mapping.keys()
    return tuple(bar for k in sorted(added) if _market_trade(updated[k])
                 and (bar := make_bar(mapping[k], day, *updated[k], "marketparquet")))


def recorded_additions(folder, day, keys, record):
    """Read the recorded append-only edition, never an arbitrary newer file."""
    base, extra = record["base"], record["expanded"]
    if base == extra or not all(isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x) for x in (base, extra)):
        raise ValueError("市场日文件补报摘要无效")
    paths = (folder / (day + ".parquet"), folder / "expansions" / f"{day}.{extra}.parquet")
    # Old probes could log a distinct digest for a re-encoded table without
    # saving a supplement. This supplies no observations for either pass.
    if "observations" not in record and record.get("candidates") == 0 and not paths[1].exists():
        return ()
    if tuple(map(_market_digest, paths)) != (base, extra):
        raise ValueError("市场日文件补报摘要不符")
    when = date.fromisoformat(day)
    original, updated = (_market_edition(path, when) for path in paths)
    if not all(map(_market_trade, original.values())) or tuple(map(_market_digest, paths)) != (base, extra):
        raise ValueError("市场日文件补报原件无法复核")
    return _market_additions(day, original, updated, _market_codes(keys))


def qq_code(ticker):
    symbol = ticker[2:]
    if symbol == "NE.A":  # NE.WS.A tranche warrants, not class A common shares
        return None
    if symbol.endswith(".W"):
        return symbol[:-2] + "+"
    if symbol.endswith(".R"):
        return symbol[:-2] + ".RT"
    if symbol.endswith(".U"):
        return symbol[:-2] + ".U"
    return symbol.replace("$", "-")


def _issuer_name(value):
    # Only join this complete legal suffix. A dotted class, e.g. AKO.A, is significant.
    value = re.sub(r"(?<!\w)s\.\s*a\.(?!\w)", "sa", clean(value))
    return re.sub(r"[^\w]+", " ", value).strip()


_DESIGNATION = re.compile(r"\b(class|series) ([a-z]\d*|\d+)\b")
_QUOTE_CLASS = re.compile(r"\b(class|cl|series|ser)\.?(?: +['’]?|['’])([a-z]\d*(?:-\d+)?|\d+)\b")
_RECEIPT = re.compile(r"\b(?:[ag]d[rs]s?|deposit[oa]ry|dep sh[rs]?|(?:ea|each) (?:representing|repr|rep))\b")
_UNITS = r"units(?: representing limited (?:partner|liability company) interests)?"
_INSTRUMENT_END = re.compile(
    r"\b(?:(?P<share>common stock|common shares|ordinary shares)|(?P<warrant>warrants?|wts)|"
    rf"(?P<right>rights)|(?P<unit>unit|{_UNITS})|(?P<preferred>(?:preferred|preference) (?:stock|shares))|"
    r"(?P<debt>notes|bonds|debentures))$")
_GENERIC_WORDS = frozenset("the inc corp corporation ltd limited co company group plc sa common class "
                           "shares holding holdings stock acquisition acquisitions".split())
_SLBT_NAMES = (_issuer_name(SLBT.before), _issuer_name(SLBT.after))
_SLGL_NAMES = (_issuer_name(SLGL.before), _issuer_name(SLGL.after))
_UNQUALIFIED_SHARES = {*_SLGL_NAMES, _issuer_name(LGCY.before), _issuer_name(LGCY.after)}
_OTHER_ISSUE = re.compile(r"\b(?:class|series|warrants?|rights?|units?|preferred|ad[rs]s?|depositary)\b")


def listing_class_conflict(local, remote):
    name = _issuer_name(local)
    # A verified rename or venue transfer applies only to the actual class.
    if name in _UNQUALIFIED_SHARES:
        return bool(_OTHER_ISSUE.search(_issuer_name(remote)))
    # Before the conversion the local name had no class marker. In particular,
    # an explicit Class B must not pass on the issuer name alone.
    if name not in _SLBT_NAMES and name != _issuer_name(IPXX.after):
        return False
    # Preserve Class A-1 etc. as distinct designations after punctuation folding.
    label = re.sub(r"\bclass a\b(?! \d)", "", _issuer_name(remote))
    return bool(_OTHER_ISSUE.search(label))


def _slbt_label(issue, day, label):
    """Bridge only the two complete names on the two verified trading dates."""
    if listing_class_conflict(issue.name, label):
        return None
    value = _issuer_name(label)
    if value not in _SLBT_NAMES or value == _issuer_name(issue.name):
        return label
    if (day in (SLBT.observed, SLBT.effective) and issue.cik == SLBT.cik
            and issue.exchange_code == SLBT.venue and issue.category == "equity_candidate"
            and issue.start < SLBT.observed and issue.name in (SLBT.before, SLBT.after)
            and value == _issuer_name(getattr(issue, "quote_alias", ""))
            and issue.sid == issue_id(SLBT.ticker, SLBT.before, issue.category, SLBT.venue, issue.start)):
        return issue.name
    return None


def _instrument_conflict(issue, value):
    """A localized or truncated name cannot override a comparable issue description."""
    local, remote = _issuer_name(issue.name), _issuer_name(value)
    if not remote or local == remote:
        return False
    # A receipt may name the underlying shares or a basket of several series.
    if _RECEIPT.search(local) or _RECEIPT.search(remote):
        return False
    left, right = _INSTRUMENT_END.search(local), _INSTRUMENT_END.search(remote)
    if left and right and left.lastgroup != right.lastgroup and not local.startswith(remote + " "):
        return True
    # Preserve A-1 as distinct from A. A separate number may be a par value.
    for kind, code in _QUOTE_CLASS.findall(clean(value)):
        expected = {v for k, v in _QUOTE_CLASS.findall(clean(issue.name)) if k[:2] == kind[:2]}
        if (not expected and kind.startswith("cl") and issue.exchange_code == "N"
                and issue.ticker.endswith((".A", ".B"))):
            expected.add(issue.ticker[-1].lower())
        if len(expected) == 1 and code not in expected:
            return True
    return False


def _english_conflict(issue, label, english):
    """A second label can veto a close. It cannot authorize an unmatched display name."""
    if not english.strip() or english == label:
        return False
    local, remote = _issuer_name(issue.name), _issuer_name(english)
    if not remote:
        return True
    if (local + " ").startswith(remote + " "):
        return False
    if label.strip() and not re.search(r"[\u3400-\u9fff]", label):
        # A shortened display name may be followed by the full legal name.
        return not re.sub(r"\blimited\b", "ltd", local + " ").startswith(remote + " ")
    # NYSE may omit the class in both directory names (e.g. AKO.A and AKO.B).
    # Do not treat a generic .V, a warrant or a preferred suffix as a class.
    expected = dict(_DESIGNATION.findall(local))
    if issue.exchange_code == "N" and issue.ticker.endswith((".A", ".B")):
        expected.setdefault("class", issue.ticker[-1].lower())
    for kind, value in _DESIGNATION.findall(remote):
        if kind in expected and expected[kind] != value:
            return True
    # The English label can abbreviate an issuer or describe an ADR's
    # underlying shares. Reject unrelated names, even for localized displays.
    common = set(local.split()[:4]).intersection(remote.split()[:4]) - _GENERIC_WORDS
    return not common and not local.replace(" ", "").startswith(remote.replace(" ", ""))


_SHARE_END = re.compile(r" (?:class a )?(?:common stock|common shares|ordinary shares)$")
_UNIT_END = re.compile(r" common " + _UNITS + "$")
_AMBIGUOUS = re.compile(r"\b(class|series|warrants?|wts?|rights?|units?|preferred|preference|pfd|"
                        r"ad[rs]s?|depositary|certificates?|notes?|bonds?|debentures?)\b")


def _legal_name(name):
    value = re.sub(r"\bcorporation\b", "corp", _issuer_name(name))
    return re.sub(r"\blimited\b", "ltd", value)


def _issuer_pair(issue, label, english, *, txse=False):
    """Verify a short display against the separately supplied whole issuer.

    Require an unqualified, unique vendor code. Never accept a fragment of
    the English field or remove a class marker from either vendor label.
    """
    if (not english.strip() or not label.strip() or issue.category not in ("equity_candidate", "other")
            or not re.fullmatch(r"s:[A-Z0-9]+", issue.ticker)):
        return False
    local = _issuer_name(issue.name)
    if txse and (issue.category != "equity_candidate" or _DESIGNATION.search(local)
                 or not (local.endswith(" common stock") or _UNIT_END.search(local))):
        return False
    issuer = _SHARE_END.sub("", local)
    if txse or issuer == local:
        issuer = _UNIT_END.sub("", issuer)
    if issuer == local and not (issue.category == "other" and local.endswith(" inc")):
        return False
    if not issuer or _AMBIGUOUS.search(issuer) or _legal_name(english) not in (_legal_name(issuer), _legal_name(local)):
        return False
    shown = _legal_name(label)
    if txse and re.search(r"[\u3400-\u9fff]", label):
        return not _AMBIGUOUS.search(shown)
    if shown in (_legal_name(issuer), _legal_name(local)):
        return len(shown) >= 3 or shown == issue.ticker[2:].casefold()
    if not shown or shown in _GENERIC_WORDS or _AMBIGUOUS.search(shown):
        return False
    # Require a complete leading word (PayPal / PayPal Holdings, Inc.)
    # or the issuer's exact initials and matching symbol (IBM).
    full = _legal_name(issuer)
    if (len(shown) >= 2 and full.startswith(shown + " ")
            and re.fullmatch(r".+ (?:inc|corp|plc|ltd|sa|llc|lp)", full)):
        return True
    words = full.split()
    return (len(words) >= 4 and words[-1] in ("corp", "inc", "ltd")
            and shown == issue.ticker[2:].casefold() == "".join(w[0] for w in words[:-1]))


def quote_matches(issue, day, key, code, suffix, label, *, english=""):
    """A vendor symbol alone cannot identify a dated US listing."""
    issue = listing_at(issue, day)
    if (not issue or not issue.sid or issue.status or issue.start > day or issue.ticker != key
            or not key.startswith("s:") or qq_code(key) != code or issue.exchange_code not in SUFFIX
            or suffix != market_suffix(issue.exchange_code, day)):
        return False
    if issue.exchange_code == "F" and suffix == "AM":
        return _issuer_pair(issue, label, english, txse=True)
    if key == SLBT.ticker:
        label = _slbt_label(issue, day, label)
        english = _slbt_label(issue, day, english)
        if label is None or english is None:
            return False
    elif key in (IPXX.ticker, SLGL.ticker, LGCY.ticker) and any(
            listing_class_conflict(issue.name, value) for value in (label, english)):
        return False
    if any(_instrument_conflict(issue, s) for s in (label, english) if s.strip()):
        return False
    if _issuer_pair(issue, label, english):
        return True
    if _english_conflict(issue, label, english):
        return False
    # Tencent may supply a localized display label, not an English legal name.
    # Never infer an issuer from it. Reject contradictory English names / share
    # classes in addition to requiring the dated symbol and exact market above.
    if not label.strip() or re.search(r"[\u3400-\u9fff]", label):
        return True
    local, remote = (re.sub(r"[^\w]+", " ", clean(value)).strip() for value in (issue.name, label))
    if remote and (remote == local or (len(remote) >= 8 and local.startswith(remote + " "))):
        return True
    # Short names must match the full legal issuer. Never truncate a class,
    # series, warrant or other qualifier to make the name match.
    local, remote = _issuer_name(issue.name), _issuer_name(label)
    return (bool(re.fullmatch(r".+ (?:inc|ltd|corp|plc|sa)", remote))
            and local in (remote, remote + " common stock", remote + " common shares")
            and (not english.strip() or _issuer_name(english) in (local, remote)))


def quote_labels_match(issue, day, key, code, suffix, label, english):
    """Daily and second-pass checks require both names, or a verified pair."""
    if not isinstance(label, str) or not isinstance(english, str):
        return False
    if all(quote_matches(issue, day, key, code, suffix, s) for s in (label, english)):
        return True
    return (quote_matches(issue, day, key, code, suffix, label, english=english)
            and _issuer_pair(listing_at(issue, day), label, english,
                             txse=issue.exchange_code == "F" and suffix == "AM"))


def reports_positive_size(fields):
    """Either share field can contradict a zero. Neither can prove a complete print alone."""
    for i in (6, 36):
        try:
            value = float(fields[i])
        except (IndexError, ValueError, OverflowError):
            continue
        if isfinite(value) and value > 0:
            return True
    return False


def regular_pair(fields, *, allow_blank_zero=False):
    """Only comparable regular prints may create a price or size disagreement."""
    try:
        volume = float(fields[6])
        if (not 0 <= volume < 2**53 or not volume.is_integer()
                or not exact_value(fields[6], volume) or not exact_value(fields[36], volume)):
            return None
        if not volume and allow_blank_zero:
            return None, 0
        price = float(fields[3])
        if not 0 < price < 2**53 or not exact_value(fields[3], price):
            return None
        return price, int(volume)
    except (ValueError, OverflowError, IndexError):
        return None


def parse_quotes(data, close, mapping, *, issues=None, rejected=None, archived=None, unanswered=None,
                 veto_zero=None, refusals=None, differences=None):
    """Use only the regular close fields and its ET timestamp, never after-hours prices."""
    day = close.astimezone(ET).date().isoformat()
    bars, empty, observed, positive = [], set(), {}, set()
    rejected = set() if rejected is None else rejected

    def refuse(key, reason):
        rejected.add(key)
        if refusals is not None:
            refusals.setdefault(key, set()).add(reason)

    def disagree(key, where, previous, current):
        if not previous[1] or not current[1]:
            refuse(key, "zero_conflict")
            return
        refuse(key, "price_or_size")
        if differences is not None:
            fields = [f for i, f in enumerate(("close", "volume")) if previous[i] != current[i]]
            differences.setdefault(key, set()).update(where + "_" + f for f in fields)

    if unanswered is not None:
        unanswered.update(mapping.values())
    for line in data.decode("gb18030", errors="replace").splitlines():
        fields = line.split("~")
        label = fields[0].partition('="')[0]
        if not label.startswith("v_us"):
            continue
        code = label[4:]
        key = mapping.get(code)
        if not key:
            continue
        # A rolling quote endpoint can omit the symbol or already report a
        # different trading date. Neither is a correction of a prior receipt.
        # Count even a partial or malformed target-day row, in either order.
        try:
            stamp = datetime.strptime(fields[30], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        except (IndexError, ValueError):
            if unanswered is not None:
                unanswered.discard(key)
            continue
        if stamp.date().isoformat() != day:
            continue
        if unanswered is not None:
            unanswered.discard(key)
        if stamp < close or (len(fields) > 35 and fields[35] != "USD"):
            continue
        name, _, exchange = fields[2].rpartition(".")
        try:
            if name != code:
                refuse(key, "symbol")
                continue
            if exchange not in ("N", "OQ", "AM", "A", "P", "Z", "F", "OB", "B", "O"):
                refuse(key, "market")
                continue
            if len(fields) > 56 and fields[56] != "GP":
                refuse(key, "instrument")
                continue
            if issues is not None and not quote_matches(
                    issues.get(key), day, key, code, exchange, fields[1],
                    english=fields[46] if len(fields) > 46 else ""):
                issue = listing_at(issues.get(key), day)
                if not issue or not issue.sid or issue.status or issue.start > day or issue.ticker != key:
                    refuse(key, "identity")
                elif market_suffix(issue.exchange_code, day) != exchange:
                    refuse(key, "market")
                else:
                    refuse(key, "name_or_class")
                continue
            if reports_positive_size(fields):
                positive.add(key)
            if len(fields) < 37:
                continue
            pair = regular_pair(fields, allow_blank_zero=True)
            if pair is None:
                continue
            # A partial line still supplies a close and quantity. Compare
            # these before deciding whether the line has usable OHLC.
            volume = pair[1]
            prior = archived and archived.get(key)
            if prior:
                printed = stamp.replace(tzinfo=None).isoformat(" ")
                previous = (prior["price"] if prior["volume"] else None, prior["volume"])
                if ((prior["volume"] > 0 and volume == 0) or printed < prior["time"]
                        or (printed == prior["time"] and pair != previous)):
                    if printed < prior["time"] and not (prior["volume"] > 0 and volume == 0):
                        refuse(key, "older_print")
                    else:
                        disagree(key, "archive", previous, pair)
                    continue
            if observed.setdefault(key, pair) != pair:
                disagree(key, "batch", observed[key], pair)
                continue
            if volume == 0 and float(fields[5]) == float(fields[33]) == float(fields[34]) == 0:
                empty.add(key)
                continue
        except (ValueError, OverflowError):
            continue
        b = make_bar(key, day, fields[5], fields[33], fields[34], fields[3], fields[6], "tencent_close")
        if b:
            bars.append(b)
    # An unreadable price cannot erase positive quantity from this same
    # session. Preserve the conflict without constructing a replacement bar.
    for key in positive & empty:
        refuse(key, "zero_conflict")
    if veto_zero is not None:
        # Carry only an objection to absence across requests. An older
        # partial quantity is never a price or a comparable trade volume.
        for key in veto_zero & empty:
            refuse(key, "zero_conflict")
        veto_zero.update(positive)
    if archived:
        for key in positive - observed.keys():
            if key in archived and archived[key]["volume"] == 0:
                refuse(key, "zero_conflict")
    return [b for b in bars if b.ticker not in rejected], empty.difference(rejected, (b.ticker for b in bars))


def kline_url(code, day, *, raw, stock):
    route, mode = ("kline/kline", "") if raw else ("usfqkline/get", "qfq")
    end, count = day, 1
    if raw and stock:
        # A later publication or exclusive end date can hide the requested row.
        end, count = (date.fromisoformat(day) + timedelta(days=1)).isoformat(), 2
    return (f"https://web.ifzq.gtimg.cn/appstock/app/{route}?"
            f"param=us{quote(code)},day,{day},{end},{count},{mode}")


def _listing_quote(listing, key, code, day, issue):
    index = key.startswith("i:")
    if not isinstance(listing, dict) or not isinstance(listing.get("qt"), dict):
        return None
    qt = listing["qt"].get("us" + code)
    if not isinstance(qt, list) or len(qt) < 3 or qt[2] != ("." + code if index else code):
        return None
    if not index:
        symbol, _, suffix = code.rpartition(".")
        if (symbol != qq_code(key) or suffix not in SUFFIX.values()
                or len(qt) < 57 or qt[35] != "USD" or qt[56] != "GP"):
            return None
        # qt may describe a newer close. Use its listing metadata only.
        if issue is not None:
            names = qt[1], qt[46]
            if (not quote_labels_match(issue, day, key, symbol, suffix, *names)
                    or not any(s.strip() and not re.search(r"[\u3400-\u9fff]", s) for s in names)):
                return None
    return qt


def exact_value(value, expected):
    """Do not let floating-point conversion erase a fractional share or price difference."""
    text = str(value)
    return bool(len(text) <= 36 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text)
                and Decimal(text) == Decimal(str(expected)))


def parse_kline(data, key, code, day, *, issue=None, current=None, raw=False):
    listing = data["data"].get("us" + code)
    qt = _listing_quote(listing, key, code, day, issue)
    if current is not None:
        # Only the live recheck requires a same-session qt. The raw
        # endpoint can repeat the closing price in an otherwise empty
        # open/high/low triple. A real range would contradict a flat row.
        if (not qt or not issue or qt[30] != current["time"]
                or qt[6] != qt[36] or str(current["volume"]) != qt[6]
                or not exact_value(qt[3], current["price"])
                or not all(re.fullmatch(r"0(?:\.0+)?", qt[i]) for i in (33, 34))
                or not (re.fullmatch(r"0(?:\.0+)?", qt[5]) or raw and qt[5] == qt[3])):
            raise ValueError("日线附带报价与补报收盘凭据不一致")
    if not qt:
        return []
    index = key.startswith("i:")
    # day is the original series even when another, adjusted series is present.
    # Never substitute qfqday/hfqday, a neighbouring day or a duplicate row.
    series = listing.get("day")
    if not isinstance(series, list):
        return []
    rows = [r for r in series if isinstance(r, list) and r and r[0] == day]
    if len(rows) != 1 or len(rows[0]) < 6 or any(isinstance(v, bool) for v in rows[0][1:6]):
        return []
    d, o, c, h, l, v = rows[0][:6]
    if current is not None and (not exact_value(v, current["volume"])
                                or not all(exact_value(p, current["price"]) for p in (o, c, h, l))):
        raise ValueError("未复权日线与补报收盘价量不一致")
    bar = make_bar(key, d, o, h, l, c, None if index else v, "tencent")
    if not bar or (not index and (not bar.volume or not bar.volume.is_integer())):
        return []
    return [bar]


def _reported_trade(series, day):
    """An unusable positive original row is not evidence of an empty session."""
    if not isinstance(series, list):
        return False
    for row in series:
        if not isinstance(row, list) or len(row) < 6 or row[0] != day or isinstance(row[5], bool):
            continue
        try:
            volume = float(row[5])
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(volume) and volume > 0:
            return True
    return False


def parse_cnyes(data, key, day):
    raw = data.get("data") if isinstance(data, dict) else None
    if not isinstance(raw, dict) or data.get("statusCode", 200) != 200:
        raise Unavailable("指数源未返回有效数据")
    if raw.get("s") == "no_data":
        if any(raw.get(k) for k in "tohlc"):
            raise Unavailable("指数源查空标记与日线字段矛盾")
        return []
    if raw.get("s") != "ok" or not all(isinstance(raw.get(k), list) for k in "tohlc"):
        raise Unavailable("指数日线字段不完整")
    rows = []
    for stamp, o, h, l, c in zip(*(raw[k] for k in "tohlc"), strict=True):
        if type(stamp) not in (int, float):
            raise Unavailable("指数日线时间格式异常")
        try:
            d = datetime.fromtimestamp(stamp, UTC).date().isoformat()
        except (ValueError, OverflowError, OSError):
            # Large epoch values can raise OSError on Windows. Only the
            # remote timestamp is optional, never an on-disk write.
            raise Unavailable("指数日线时间越界") from None
        if d != day:
            continue
        bar = make_bar(key, d, o, h, l, c, None, "cnyes")
        if not bar or any(isinstance(v, bool) for v in (o, h, l, c)):
            raise Unavailable("指数日线价格无效")
        rows.append(bar)
    return rows


def parse_cboe(lines, key, days, *, partial=False):
    result = []
    if not partial and next(lines, "").lstrip("\ufeff").strip() != "DATE,OPEN,HIGH,LOW,CLOSE":
        raise ValueError("Cboe 列名不符")
    labels = {date.fromisoformat(d).strftime("%m/%d/%Y"): d for d in days}
    for line in lines:
        if line[:10] not in labels or line[10:11] != ",":
            continue
        values = line.strip().split(",")
        if len(values) == 5 and (bar := make_bar(key, labels[values[0]], *values[1:], None, "cboe")):
            result.append(bar)
    return result


def parse_index_tail(data, key, days):
    rows = []
    try:
        for row in csv.reader(data.decode("utf-8-sig").splitlines()):
            if (
                len(row) != 7
                or row[0][:10] not in days
                or not re.fullmatch(r"\d{4}-\d\d-\d\dT00:00:00(?:\+0000|Z|\+00:00)", row[0])
            ):
                continue
            if b := make_bar(key, row[0][:10], *row[1:5], None, "benjaminpo"):
                rows.append(b)
    except csv.Error:
        raise Unavailable("指数文件记录格式异常") from None
    return rows


def mh_code(ticker):
    return history_symbol(ticker[2:])


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("重复字段")
    return fields


def parse_mh(data, key, day, *, strict=False):
    """A one-day query can return an empty session or a single original daily bar."""
    try:
        lines = [line for line in data.splitlines() if line.strip()]
        if not lines:
            return []
        # Validate the whole reply before dropping gaps or invalid rows.
        if len(lines) != 1:
            raise ValueError("单日日线条数不符")
        row = json.loads(lines[0], object_pairs_hook=unique_fields, parse_float=Decimal)
        if not isinstance(row, dict) or row["symbol"] != mh_code(key):
            raise ValueError("证券代码不符")
        # The 1d timestamp labels midnight in New York, including over DST.
        stamp = row["timestamp"]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.0+)?(?:Z|[+-]\d\d:[0-5]\d)", stamp):
            raise ValueError("缺少明确的日线时间")
        local = datetime.fromisoformat(stamp).astimezone(ET)
        if local.replace(tzinfo=None).isoformat() != day + "T00:00:00":
            raise ValueError("交易日或日线时刻不符")
        gap, method = row["is_gap"], row.get("gap_fill_method", 0)
        if type(gap) is not bool or type(method) is not int or (not gap and method != 0):
            raise ValueError("非原始日线")
        volume = row.get("volume")
        if gap and volume is None:
            volume = 0
        if type(volume) not in (int, Decimal) or not 0 <= volume < 2**53 or volume != int(volume):
            raise ValueError("成交量不符")
        if "trade_count" in row:
            count = row["trade_count"]
            if type(count) is not int or count < 0 or bool(count) != bool(volume):
                raise ValueError("成交笔数与成交量不符")
        if gap:
            if volume:
                raise ValueError("缺口标记与成交量不符")
            return []
        # Check original decimal values before converting to the daily store's doubles.
        o, h, l, c = (row[k] for k in ("open", "high", "low", "close"))
        if (not all(type(v) in (int, Decimal) for v in (o, h, l, c))
                or not 0 < l <= min(o, c) or max(o, c) > h):
            raise ValueError("日线价格不符")
        bar = make_bar(key, day, o, h, l, c, volume, "market_history")
        if not bar:
            raise ValueError("日线价格不符")
        return [bar] if volume else []
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError, InvalidOperation):
        if strict:
            raise Unavailable("Market History 单日日线无法核验") from None
        return []


class Feeds:
    """One bounded, throttled HTTP client. No credentials required or stored."""

    # These three entry points use qt.gtimg.cn. The daily endpoint uses a
    # different host. Only an explicit Retry-After is shared across clients.
    _UPSTREAM = {"腾讯收盘": "quotes", "腾讯收盘复核": "quotes", "腾讯美股市值": "quotes",
                 "腾讯日线": "daily", "MarketParquet": "market"}
    _MARKER = b"AmericanDream Retry-After v1\n"

    def __init__(self, stop, cache):
        self.stop = stop
        self.cache = Path(cache)
        self.client = requests.Session()
        self.next_time = {}
        self.attempts = 0
        self.last_status = None
        self.retry_at = 0
        self._kind, self._sent = "skipped", False
        self._until = {}
        self._retry_dir = self._retry_folder(self.cache)
        self.failures = {}
        self.bad_responses = {}
        self.blocked = set()
        self.closing_batches = []
        self.rejected_quotes = set()
        self.refusals = {}
        self.quote_differences = {}
        self.refused_lines = {}
        self.unanswered_quotes = set()
        self.rejected_daily = set()

    def close(self):
        self.client.close()

    @staticmethod
    def _retry_folder(cache):
        # Only the three application cache layouts identify a shared data
        # root. A standalone client (including cache=".") stays in memory.
        if cache == Path("."):
            return None
        try:
            cache = cache.resolve()
        except (OSError, RuntimeError):
            return None
        if cache.name == "screening":
            root = cache.parent
        elif cache.name in ("incoming", "market_caps") and cache.parent.name == "updates":
            root = cache.parent.parent
        else:
            return None
        if root != Path(__file__).resolve().parent:
            return root / "updates" / "feed-retry"

    def _server_retry(self, name, until=0):
        group = self._UPSTREAM.get(name)
        if not group:
            return 0
        now = time.time()
        active = self._until.get(group, 0)
        if not now < until < 253402300800:  # Last representable UTC year is 9999.
            until = 0
        active = max(active, until)
        folder = self._retry_dir
        if folder is not None and (until or active <= now):
            # A separate marker for each deadline lets concurrent
            # writers extend the pause without overwriting a longer one.
            try:
                if until:
                    folder.mkdir(parents=True, exist_ok=True)
                    try:
                        with (folder / f"{group}-{until}").open("xb") as marker:
                            marker.write(self._MARKER)
                    except FileExistsError:
                        pass
                for path in folder.glob(group + "-*"):
                    stamp = path.name.partition("-")[2]
                    if not re.fullmatch(r"[0-9]{1,12}", stamp):
                        continue
                    # Another reader can retire an expired marker mid-scan.
                    with suppress(OSError):
                        if (path.is_symlink() or not path.is_file() or path.stat().st_size != len(self._MARKER)
                                or path.read_bytes() != self._MARKER):
                            continue
                        when = int(stamp)
                        if now < when < 253402300800:
                            active = max(active, when)
                        elif when <= now:
                            path.unlink(missing_ok=True)
            except OSError:
                if until:
                    LOG.warning("行情接口冷却时间未能保存，本轮仍遵守等待时间")
        self._until[group] = active if active > now else 0
        return self._until[group]

    def request_info(self, name=None):
        """Safe request outcome, or the reason an endpoint was skipped."""
        if name is not None:
            retry = self._server_retry(name)
            kind = "retry_after" if retry else "endpoint_limit" if name in self.blocked else "skipped"
            return dict(kind=kind, sent=False, http=None, retryAt=retry)
        status = self.last_status if type(self.last_status) is int and 100 <= self.last_status <= 599 else None
        return dict(kind=self._kind, sent=self._sent, http=status, retryAt=self.retry_at)

    def batch_deferred(self, name, venue):
        return (name in self.blocked or self.bad_responses.get((name, venue), 0) >= BAD_RESPONSE_LIMIT
                or bool(self._server_retry(name)))

    @contextmanager
    def _batch_response(self, name, venue, url):
        # A successful HTTP status can still be a denial page. Count only
        # failed requests or broken envelopes, never per-stock validation.
        if venue is None:
            # Index and bounded raw/correction lookups have their own limits.
            try:
                yield self.get(name, url)[0]
            except (RecursionError, InvalidOperation):
                raise Unavailable(name + "应答格式异常") from None
            return
        if self.batch_deferred(name, venue):
            info = self.request_info(name)
            self._sent, self.last_status, self.retry_at = False, None, info["retryAt"]
            self._kind = "venue_limit" if info["kind"] == "skipped" else info["kind"]
            raise BatchDeferred(name)
        key = name, venue
        try:
            data, _ = self.get(name, url)
            yield data
        except BatchDeferred:
            raise
        except (Unavailable, ValueError, RecursionError) as exc:
            if self._kind == "ok":
                self._kind = "envelope"
            self.bad_responses[key] = self.bad_responses.get(key, 0) + 1
            if isinstance(exc, Unavailable):
                raise
            raise Unavailable(name + "应答格式异常") from None
        else:
            self.bad_responses.pop(key, None)

    def get(
        self, name, url, *, headers=None, delay=0.42, limit=1_048_576, modified=None, require_range=False,
        expect_rss=False,
    ):
        self._kind, self._sent = "skipped", False
        self.last_status, self.retry_at = None, self._server_retry(name)
        if self.retry_at:
            self._kind = "retry_after"
            raise BatchDeferred(name)
        if name in self.blocked:
            self._kind = "endpoint_limit"
            if name in self._UPSTREAM:
                raise BatchDeferred(name)
            raise Unavailable(name)
        wait = self.next_time.get(name, 0) - time.monotonic()
        if self.stop.wait(max(wait, 0)):
            raise Paused()
        # A sibling client may have been rate-limited during normal pacing.
        if wait > 0 and (until := self._server_retry(name)):
            self._kind, self.retry_at = "retry_after", until
            raise BatchDeferred(name)
        self.attempts += 1
        self._kind, self._sent = "invalid", True
        try:
            with self.client.get(url, headers=headers, stream=True, timeout=(5, 14)) as res:
                self.last_status = res.status_code
                if res.status_code in (403, 429, 503):
                    value = res.headers.get("Retry-After")
                    self.retry_at = _retry_at(value.strip() if isinstance(value, str) else None)
                    if self.retry_at and name in self._UPSTREAM:
                        # Preserve the diagnostic time even when the HTTP
                        # date has passed. Only a future deadline blocks I/O.
                        self.retry_at = max(self.retry_at, self._server_retry(name, self.retry_at))
                if res.status_code in (403, 429):
                    self.blocked.add(name)
                if res.status_code in (304, 404, 416):
                    self._kind = "http"
                    return b"", res.headers
                res.raise_for_status()
                if require_range and res.status_code != 206:
                    raise Unavailable("服务不支持按区间读取")
                if headers and headers.get("If-None-Match") and headers["If-None-Match"] == res.headers.get("ETag"):
                    return b"", res.headers
                stamp = res.headers.get("Last-Modified")
                if modified and stamp and parsedate_to_datetime(stamp) < modified:
                    return b"", res.headers
                data = bytearray()
                for chunk in res.iter_content(65536):
                    if self.stop.is_set():
                        raise Paused()
                    if len(data) + len(chunk) > limit:
                        self._kind = "too_large"
                        raise Unavailable("超出单次下载上限")
                    data.extend(chunk)
                if expect_rss:
                    # The exchange can prepend a BOM, XML declaration or stylesheet.
                    # Only the dated halt parser can validate the RSS contents.
                    if not re.match(rb"(?:\xef\xbb\xbf)?\s*(?:<\?[^<>]*\?>\s*)*<rss(?=[\s>])", data):
                        raise Unavailable("停牌源未返回 RSS")
                elif re.match(rb"(?:\xef\xbb\xbf)?\s*<", data):
                    self._kind = "html"
                    raise Unavailable("数据源未返回行情")
                self.failures[name] = 0
                self._kind = "ok" if data else "empty"
                return bytes(data), res.headers
        except requests.RequestException as exc:
            self._kind = ("timeout" if isinstance(exc, requests.Timeout) else
                          "connection" if isinstance(exc, requests.ConnectionError) else
                          "http" if isinstance(exc, requests.HTTPError) else "transport")
            if self.last_status is None and exc.response is not None:
                self.last_status = exc.response.status_code
            self.failures[name] = self.failures.get(name, 0) + 1
            if self.failures[name] >= 3:
                self.blocked.add(name)
            status = exc.response.status_code if exc.response is not None else "网络异常"
            raise Unavailable(f"{name} {status}") from None
        finally:
            self.next_time[name] = time.monotonic() + delay

    def stocks(self, day, keys):
        """One immutable session file. Keep a successful transfer until the commit succeeds."""
        keys = unique_market_keys(keys)
        if not keys:
            return []
        self.cache.mkdir(parents=True, exist_ok=True)
        final = self.cache / (day + ".parquet")

        def cached():
            if not final.exists():
                return None
            try:
                return market_file(final, day, keys)
            except (MarketCacheError, duckdb.Error):
                # Replace a broken file only after validating the entire new download.
                return None

        existing = cached()
        if existing is not None:
            return existing
        data, _ = self.get("MarketParquet", MARKET_URL.format(day), limit=MARKET_LIMIT, delay=1.15)
        if not data:
            return []
        if data[:4] != b"PAR1" or data[-4:] != b"PAR1":
            raise Unavailable("日文件不完整")
        with _market_draft(self.cache, day, data) as draft:
            rows = market_file(draft, day, keys)
            if not rows:
                raise Unavailable("日文件无对应证券")
            # A restore may have completed while the network request was in flight.
            existing = cached()
            if existing is not None:
                return existing
            draft.replace(final)
            return rows

    def market_expansion(self, day, keys):
        """Check a later batch without replacing the first dated comparison file."""
        session_close(day)
        when = date.fromisoformat(day)
        mapping = _market_codes(keys)
        base = self.cache / (day + ".parquet")
        try:
            initial = _market_digest(base)
            original = _market_edition(base, when)
            if not all(_market_trade(row) for row in original.values()):
                raise ValueError("原市场日文件价量异常")
        except ValueError as exc:
            raise MarketCacheError(str(exc)) from exc
        data, _ = self.get("MarketParquet", MARKET_URL.format(day), limit=MARKET_LIMIT, delay=1.15)
        if not data or len(data) > MARKET_LIMIT or data[:4] != b"PAR1" or data[-4:] != b"PAR1":
            raise Unavailable("市场日文件补报不完整")
        digest = hashlib.sha256(data).hexdigest()
        if _market_digest(base) != initial:
            raise ValueError("补报期间原市场日文件发生变化")
        if digest == initial:
            return initial, digest, ()
        with _market_draft(self.cache, day, data) as draft:
            updated = _market_edition(draft, when)
            if _market_digest(draft) != digest or _market_digest(base) != initial:
                raise ValueError("补报核验期间文件发生变化")
            additions = _market_additions(day, original, updated, mapping)
            if additions:
                saved = self.cache / "expansions" / f"{day}.{digest}.parquet"
                saved.parent.mkdir(exist_ok=True)
                if saved.exists():
                    if _market_digest(saved) != digest:
                        raise ValueError("已有市场补报原件摘要不符")
                else:
                    draft.replace(saved)
            return initial, digest, additions

    def listings(self):
        raw, _ = self.get(
            "Nasdaq Trader",
            "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt",
            limit=6_291_456,
        )
        return parse_listings(raw)

    def consolidated(self, day):
        # https://www.ctaplan.com/files — one published file per trading day.
        stamp = date.fromisoformat(day).strftime("%Y%m%d")
        url = f"https://ftp.nyse.com/cts_summary_files/CTA.Summary.EODSUM.{stamp}.csv"
        return self.get("CTA", url, delay=61, limit=96 * 1024 * 1024)[0]

    def nyse_when_issued(self, symbol):
        if not re.fullmatch(r"[A-Z]{1,5}/I", symbol):
            raise ValueError("临时证券代码格式错误")
        url = "https://www.nyse.com/api/nyseservice/v1/quotes?symbol=" + symbol
        return self.get("NYSE", url, delay=3, limit=262144)[0]

    def halt_feed(self, day, *, deletions=False):
        url = "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts"
        if deletions:
            url += "&resumedate=" + date.fromisoformat(day).strftime("%m%d%Y")
        body, _ = self.get("Nasdaq 停牌", url, delay=61, expect_rss=True)
        return body

    def quotes(self, issues, close, *, archived=None, veto_zero=None):
        self.last_status, self.retry_at = None, 0
        self._kind, self._sent = "skipped", False
        self.unanswered_quotes.clear()
        mapping = {code: key for key in issues if (code := qq_code(key))}
        if len(mapping) != sum(bool(qq_code(key)) for key in issues):
            self._kind = "invalid"
            raise ValueError("不同证券映射到相同腾讯代码")
        if not mapping:
            return [], set()
        query = ",".join("us" + code for code in mapping)
        markets = {getattr(issues[key], "exchange_code", "") or "" for key in mapping.values()}
        venue = markets.pop() if len(markets) == 1 else "mixed"
        with self._batch_response("腾讯收盘", venue, "https://qt.gtimg.cn/q=" + query) as data:
            if not data.lstrip().startswith((b"v_us", b"v_pv_none_match")):
                raise Unavailable("收盘字段格式不符")
        result = parse_quotes(data, close, mapping, issues=issues, rejected=self.rejected_quotes,
                              archived=archived, unanswered=self.unanswered_quotes, veto_zero=veto_zero,
                              refusals=self.refusals, differences=self.quote_differences)
        # Never replace the archived counterexample with the rejected line.
        # Keep the rest of the batch and the per-key veto for this pass.
        refused = {("v_us" + code).encode(): key for code, key in mapping.items() if key in self.rejected_quotes}
        if refused:
            accepted = []
            for line in data.splitlines():
                key = refused.get(line.partition(b'="')[0])
                if key:
                    # Keep vetoes separate from the batches passed to the
                    # screener. A later cross-check must see every conflict.
                    self.refused_lines.setdefault(key, []).append(line)
                else:
                    accepted.append(line)
            data = b"\n".join(accepted)
        self.closing_batches.append(data)
        return result

    def kline(self, key, day, exchange=None, *, raw=False, issue=None, current=None):
        self.rejected_daily.clear()
        code = CNYES.get(key[2:]) if key.startswith("i:") else qq_code(key)
        if not code or "+" in code or code.endswith(".U"):
            return []
        if key.startswith("s:"):
            if exchange not in SUFFIX or (issue is not None and issue.exchange_code != exchange):
                return []
            code += "." + market_suffix(exchange, day)
        # A correction must not import an adjusted qfqday as the original trade.
        url = kline_url(code, day, raw=raw, stock=key.startswith("s:"))
        venue = exchange if key.startswith("s:") and not raw and current is None else None
        with self._batch_response("腾讯日线", venue, url) as data:
            if not data:
                if current is not None:
                    raise Unavailable("日线补报核对缺少当日应答")
                if key.startswith("s:") and not raw:
                    raise Unavailable("个股日线请求缺少应答")
                return []
            if current is not None:
                reply = json.loads(data, object_pairs_hook=unique_fields, parse_float=Decimal)
            else:
                reply = json.loads(data, object_pairs_hook=unique_fields if key.startswith("i:") else None)
            if (not isinstance(reply, dict) or not isinstance(reply.get("data"), dict)
                    or type(reply.get("code")) is not int or reply["code"] != 0):
                if current is not None:
                    raise Unavailable("日线补报核对应答不完整")
                if key.startswith("i:"):
                    raise Unavailable("备用指数请求失败或响应结构异常")
                if key.startswith("s:") and not raw:
                    raise Unavailable("个股日线请求失败或响应结构异常")
                return []
        if current is not None:
            bars = parse_kline(reply, key, code, day, issue=issue, current=current, raw=raw)
            listing = reply["data"]["us" + code]
            if not bars and listing.get("day", []) != []:
                raise ValueError("补报核对发现不可用的原始日线")
            return bars
        listing = reply["data"].get("us" + code)
        if not isinstance(listing, dict):
            if key.startswith("i:") and "us" + code in reply["data"]:
                raise Unavailable("备用指数数据格式异常")
            return []
        bars = parse_kline(reply, key, code, day, issue=issue)
        if not bars and key.startswith("i:"):
            series = listing.get("day", [])
            if not isinstance(series, list) or any(not isinstance(r, list) or not r or r[0] == day for r in series):
                raise Unavailable("备用指数日线未通过核验")
        if not bars and key.startswith("s:") and _reported_trade(listing.get("day"), day):
            self.rejected_daily.add((key, day))
        return bars

    def cnyes(self, key, day):
        code = CNYES[key[2:]]
        start = int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())
        url = (
            "https://ws.api.cnyes.com/ws/api/v1/charting/history?resolution=D"
            f"&symbol=GI:{code}&from={start + 86399}&to={start}"
        )
        data, _ = self.get("钜亨", url)
        if not data:
            return []
        try:
            reply = json.loads(data, object_pairs_hook=unique_fields)
        except RecursionError:
            raise Unavailable("指数响应层级异常") from None
        return parse_cnyes(reply, key, day)

    def kaggle(self, key, days, latest):
        """Read just the end of this index CSV, never a dataset ZIP."""
        code = KAGGLE[key[2:]]
        url = (
            "https://api.kaggle.com/v1/datasets/download/benjaminpo/finance-dataset-indices/"
            f"indices%2F1d%2F{code}.csv"
        )
        n = (date.fromisoformat(latest) - date.fromisoformat(min(days))).days + 1
        size = 128 * n
        data, _ = self.get(
            "Kaggle",
            url,
            headers={"Range": f"bytes=-{size}", "Accept-Encoding": "identity"},
            delay=1.05,
            limit=size,
            require_range=True,
            modified=datetime.fromisoformat(min(days)).replace(tzinfo=ET),
        )
        return parse_index_tail(data, key, days) if data else []

    def cboe(self, key, closes, latest, etag):
        """Ask for the tail conditionally. Never consume an unchanged file or save history."""
        symbol = key[2:]
        if symbol not in CBOE:
            raise ValueError("未知指数")
        url = f"{CBOE_PREFIX}{symbol}_History.csv"
        oldest = min(closes.values()).astimezone(UTC)
        span = (date.fromisoformat(latest) - date.fromisoformat(min(closes))).days + 1
        headers = {
            "Range": f"bytes=-{80 * span}",
            "If-Modified-Since": format_datetime(oldest, usegmt=True),
        }
        if etag:
            headers["If-None-Match"] = etag
        data, response = self.get(
            "Cboe", url, headers=headers, modified=oldest, limit=2_097_152, delay=0.65
        )
        if not data or (etag and etag == response.get("ETag")):
            return [], None
        lines = iter(data.decode("utf-8-sig").splitlines())
        rows = parse_cboe(lines, key, set(closes), partial="Content-Range" in response)
        return rows, response.get("ETag")

    def history(self, key, day):
        url = f"{history_url(mh_code(key))}?start={day}&end={day}"
        data, headers = self.get("Market History", url, delay=31, limit=32768)
        if not data.strip():
            return []
        if headers.get("x-hours") != "regular":
            raise Unavailable("Market History 未确认常规交易时段")
        return parse_mh(data, key, day, strict=True)
