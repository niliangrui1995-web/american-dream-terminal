"""Read CTA fractional EOD summaries. Volume includes extended hours.

https://www.ctaplan.com/files
CTS Pillar Output §§6.6.4, 6.6.6. Only participants report an open price.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
import logging
from itertools import islice
import re

from market_sessions import ET, session_close


@dataclass(frozen=True)
class Summary:
    previous: str
    close: Decimal
    volume: Decimal
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    line: int
    # Optional witnesses for a NYSE history check, never a consolidated open.
    opening_witnesses: tuple[tuple[str, Decimal], ...] = ()
    # These candidates still require the NYSE quote and history to agree on volume.
    consolidated_volume: Decimal | None = None


_HEADER = ("Msg Cat/Type,TransTime,SeqNum,Symbol,instrumentType,partiId,prevClosePriceDate,"
           "lastClosePrice,highPrice,lowPrice,openPrice,totalVolume,shortSaleRestrictionInd,"
           "primaryListingMarketPartiId,financialStausInd,numberOfParticipants")
_CLOCK = r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"
_PRICE = r"\d{1,13}\.\d{6}"
_SUMMARY = "FractionalConsolidatedEODSummary"
_PART = "FractionalParticipantEODSummary"
# The CSV has a 17th column (participant tick) absent from the printed header.
_ROW = re.compile(
    rf"(?:{_SUMMARY}|{_PART}),_{_CLOCK}\.\d{{0,3}},_\d{{1,10}},"
    r"[A-Z][a-zA-Z0-9.]{0,10},[A-Za-z ]{1,16},[A-Z0-9_]{1,24},_(?:\d\d/\d\d/\d{4})?,"
    rf"{_PRICE},{_PRICE},{_PRICE},(?:{_PRICE})?,\d{{1,14}}\.\d{{6}},"
    r"(?:[ A-Z],[A-Z0-9_]{1,24},\d{1,3},[1-9]\d?,|,,,,(?:0?[+-]| ))"
)


def _read(stream):
    raw = stream.readline(513)
    if not raw or len(raw) > 512:
        raise ValueError("CTA 汇总缺行或行过长")
    return raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")


@lru_cache(maxsize=512)
def _previous(value):
    if value == "_":
        return ""
    return date(int(value[7:]), int(value[1:3]), int(value[4:6])).isoformat()


def _records(stream):
    for n in range(3, 1_000_004):
        text = _read(stream)
        if n > 3 and text == f"total {n-3}" and not stream.read(1):
            return
        if not _ROW.fullmatch(text):
            raise ValueError(f"CTA 第 {n} 行格式或总行数错误")
        row = text.split(",")
        row[6] = _previous(row[6])
        yield n, row
    raise ValueError("CTA 汇总行数过多")


def _units(row):
    # All sizes have six decimal places. Sum millionths independently of
    # the caller's Decimal precision, including for very large symbols.
    return int(row[11].replace(".", ""))


def _groups(stream):
    records = _records(stream)
    prior_symbol, prior_seq = "", 0
    for line, row in records:
        if row[0] != _SUMMARY or row[10]:
            raise ValueError(f"CTA 第 {line} 行汇总记录错误")
        participants = {}
        seq = int(row[2][1:])
        if not seq or (row[3] == prior_symbol and seq <= prior_seq):
            raise ValueError(f"CTA 第 {line} 行序号重复或倒置")
        for i in range(1, int(row[15]) + 1):
            entry = next(records, None)
            if not entry:
                raise ValueError("CTA 缺少参与市场记录")
            n, part = entry
            # Within a batch the timestamp can advance by milliseconds.
            if (part[0] != _PART or part[1][:6] != row[1][:6] or int(part[2][1:]) != seq + i
                    or part[3:5] != row[3:5] or part[5] in participants or not part[10] or part[13]):
                raise ValueError(f"CTA 第 {n} 行参与市场重复、缺失或错位")
            participants[part[5]] = part
        if sum(map(_units, participants.values())) != _units(row):
            raise ValueError(f"CTA 第 {line} 行场所成交量合计不符")
        prior_symbol, prior_seq = row[3], seq + len(participants)
        yield line, row, participants


def _opening_witnesses(batches, low, high):
    """A venue can corroborate an open, but cannot identify the first trade across venues."""
    result = []
    _, last, venues = batches[-1]
    for venue, part in sorted(venues.items()):
        if (venue == last[5] or part[6] or not _units(part)
                or any(venue not in group or group[venue][6:12] != part[6:12] for _, _, group in batches)):
            continue
        close, top, bottom, opening = map(Decimal, part[7:11])
        if low <= bottom <= min(opening, close) <= max(opening, close) <= top <= high:
            result.append((venue, opening))
    return tuple(result)


def _cross_market(batches, close, high, low, volume):
    """Only the two Dec 31 when-issued listings can use this additional evidence."""
    line, last, venues = batches[-1]
    if any(group.keys() != venues.keys() or any(group[v][6:12] != part[6:12] for v, part in venues.items())
           for _, _, group in batches):
        return None
    witnesses = dict(_opening_witnesses(batches, low, high))
    opening = witnesses.get("FINRA")
    if opening is None:
        return None
    # Truncating and rounding half up must agree. Preserve the original
    # millionths even for an integral total. Only FINRA reported a fraction.
    whole, fraction = divmod(_units(last), 1_000_000)
    if (not 0 < whole < 2**53 or fraction >= 500_000
            or any(_units(part) % 1_000_000 for v, part in venues.items() if v != "FINRA")):
        return None
    top, bottom, primary_open = map(Decimal, venues["NYSE"][8:11])
    if last[3] == "KBRw":
        # NYSE traded in a narrower range. Both consolidated extrema need
        # a current, stable participant that actually reported that price.
        if (fraction or not low < bottom <= close <= top == primary_open < opening <= high
                or Decimal(venues["FINRA"][8]) != high or "BATS_BYX" not in witnesses
                or Decimal(venues["BATS_BYX"][9]) != low):
            return None
    elif (last[3] != "TZICw" or not fraction
          or not opening == bottom == low < primary_open < top == high == close):
        return None
    return Summary("", close, Decimal(whole), None, high, low, line,
                   opening_witnesses=(("FINRA", opening),), consolidated_volume=volume)


def _qualify(day, batches, history_symbols, regular_symbols):
    line, last, venues = batches[-1]
    primary = venues.get(last[5])
    previous, volume = last[6], Decimal(last[11])
    close, high, low = map(Decimal, last[7:10])
    if (last[4] != "Equity" or close <= 0
            or any(row[6:10] != last[6:10] or not _units(row) for _, row, _ in batches)):
        return None
    if previous:
        if previous >= day or high or low:
            return None
        try:
            session_close(previous)
        except (ValueError, OverflowError):
            return None
        return Summary(previous, close, volume, None, None, None, line)
    # Regular-way cross-checks use the consolidated tape only. Extended
    # trading can increase the cumulative size without changing HLC.
    if last[3] in regular_symbols and re.fullmatch(r"[A-Z]{1,5}(?:\.[AB])?", last[3]):
        sizes = [_units(row) for _, row, _ in batches]
        if not 0 < low <= close <= high or sizes != sorted(sizes):
            return None
        return Summary("", close, volume, None, high, low, line)
    # A when-issued candidate needs four stable consolidated and listing
    # batches. Retain the strict primary-open path for existing callers.
    if (last[5] != "NYSE" or not last[3].endswith("w")
            or not 0 < low <= close <= high
            or not primary or primary[6:8] != last[6:8] or not _units(primary)
            or any(row[11] != last[11] or last[5] not in group or group[last[5]][6:12] != primary[6:12]
                   for _, row, group in batches)):
        return None
    if day == "2026-12-31" and last[3] in ("KBRw", "TZICw"):
        scope = (history_symbols,) if isinstance(history_symbols, str) else history_symbols
        if scope and last[3] in scope:
            return _cross_market(batches, close, high, low, volume)
    if volume != int(volume) or primary[8] != last[8]:
        return None
    opening = Decimal(primary[10])
    if primary[9] == last[9] and low <= opening <= high:
        return Summary("", close, volume, opening, high, low, line)
    # A listing venue can report a separate low at its open. Never mix
    # that price into the consolidated candle. The caller must verify the
    # actual open in both the dated history and the post-close quote.
    if last[3] in history_symbols and 0 < opening == Decimal(primary[9]) < low:
        witnesses = _opening_witnesses(batches, low, high)
        if witnesses:
            return Summary("", close, volume, None, high, low, line, witnesses)
    return None


def parse(data: bytes, day: str, symbols: dict[str, str], *,
          history_symbols=(), regular_symbols=()) -> dict[str, Summary]:
    """Verify exact CQS listings. Opt-in regular-way summaries never supply an open."""
    if not isinstance(data, bytes) or len(data) > 96 * 1024 * 1024:
        raise ValueError("CTA 汇总文件过大或非字节数据")
    if not isinstance(day, str):
        raise ValueError("CTA 日期格式错误")
    d = date.fromisoformat(day)
    if d.isoformat() != day or not 2000 <= d.year < 2100:
        raise ValueError("CTA 日期格式错误")
    close = session_close(day).astimezone(ET)
    end = close.strftime("%H:%M")
    # The last batch must cover the four-hour post-market session. Its
    # transmission can be later on both regular and early-close days.
    post_end = (close + timedelta(hours=4)).strftime("%H:%M")
    stream = BytesIO(data)
    stamp = _read(stream).split()
    weekday = "Mon Tue Wed Thu Fri Sat Sun".split()[d.weekday()]
    month = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[d.month-1]
    # CTA labels some winter editions EDT too. Compare the printed local date.
    if (len(stamp) != 7 or stamp[:2] != [weekday, month] or stamp[2] not in (str(d.day), f"{d.day:02d}")
            or not re.fullmatch(_CLOCK, stamp[3]) or stamp[4] not in ("EST", "EDT")
            or stamp[5:] != [str(d.year), "prod"] or _read(stream) != _HEADER):
        raise ValueError("CTA 汇总日期、生产标志或列名不符")

    regular_symbols = frozenset((regular_symbols,) if isinstance(regular_symbols, str) else regular_symbols)
    result, prior, schedule = {}, "", None
    groups = _groups(stream)
    for first in groups:
        batches = [first, *islice(groups, 3)]
        line, row, _ = first
        symbol = row[3]
        times = [r[1][1:6] for _, r, _ in batches]
        if (symbol <= prior or len(times) != 4 or times != sorted(set(times))
                or times[0] <= end or not post_end <= times[-1] <= stamp[3][:5]
                or (schedule and times != schedule)
                or any(r[3:5] != row[3:5] for _, r, _ in batches)):
            raise ValueError(f"CTA 第 {line} 行证券重复、批次缺失或顺序异常")
        prior, schedule = symbol, times
        # All four batches, sequences and participant totals must be intact.
        # A venue disagreement is local to the security (e.g. NTEST on
        # 2026-12-31). Never pick a venue or infer a close from other batches.
        if any(r[5] != row[5] or r[13] != row[5] for _, r, _ in batches):
            logging.getLogger("daily").info("CTA 第 %d 行起 %s 上市市场不一致，跳过该代码", line, symbol)
            continue
        if symbols.get(symbol) == row[5]:
            if record := _qualify(day, batches, history_symbols, regular_symbols):
                result[symbol] = record
    return result
