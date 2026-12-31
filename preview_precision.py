"""Check exact exchange closes behind the cent-rounded preview bars."""
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import sqlite3

import duckdb

from daily_sources import market_file
import daily_store as store
from listing_continuity import SLBT
import preview_trail
import security_master as ids


def _unique(book, keys):
    counts = Counter(key[2:].replace("$", ".") for key in book)
    return {key for key in keys if counts[key[2:].replace("$", ".")] == 1}


def _supported(local, exact, source):
    value = Decimal(str(exact))
    if value <= 0 or value != value.quantize(Decimal("0.000001")):
        return False
    if local == exact:
        return True
    return (source in ("tencent_close", "tencent") and
            Decimal(str(local)) == value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _eligible(key, row, raw, previous, current, quote):
    if not raw or not previous or not current:
        return False
    prior_price, prior_volume, prior_source = raw
    if (prior_price != row[3] or (prior_price, row[7]) == (previous.close, current.close)
            or not _supported(prior_price, previous.close, prior_source)
            or not _supported(row[7], current.close, row[9])):
        return False
    # A zero or fractional share count cannot corroborate a traded close.
    # Keep both the existing Nasdaq/local share test and an independent
    # Nasdaq/market-file comparison, in the same direction, on the latest day.
    if any(type(v) not in (float, int) or not (0 < v < 2**53) or int(v) != v
           for v in (prior_volume, previous.volume, current.volume)):
        return False
    return (abs(previous.volume - prior_volume) <= 1
            and current.volume <= int(quote["volume"]) <= current.volume + 1)


def _anchors(db, snapshot, base, frozen):
    """An amendment outside the publication cannot certify its original shares."""
    version = snapshot.version
    revision = current = getattr(snapshot, "volume_revision", 0)
    if frozen is not None:
        version = frozen["version"]
        revision = frozen.get("volumeRevision", frozen.get("update", {}).get("volumeRevision", 0))
        if (frozen["asof"] != base or type(version) is not int or not 0 <= version <= snapshot.version
                or type(revision) is not int or not 0 <= revision <= current):
            return {}

    def at(cutoff):
        table = store.observed_bars(db, snapshot.issues, cutoff)
        return {k: (c, v, source) for k, c, v, source in db.execute(
            f"SELECT ticker,close,volume,source FROM {table} WHERE day=? AND seq<=?", (base, version))}

    rows = at(revision)
    if revision == current:
        return rows
    latest = at(current)
    return {k: row for k, row in rows.items() if latest.get(k) == row}


def matched(snapshot, day, base, rows, review, quotes, keys, *, root, frozen):
    """Return exact prices for independent final validation. Never edit a bar."""
    if review.get("step") not in (3, 4) or review.get("market") != "ready" or not keys:
        return {}
    try:
        folder = snapshot.dbfile.parent / "incoming"
        paths = [folder / (d + ".parquet") for d in (base, day)]
        if not all(path.is_file() for path in paths):
            return {}
        with store.connect(snapshot.dbfile) as db:
            # The single-day path needs the same dated objections as a trail,
            # including those received after the preceding session's review.
            prior, _, denied = preview_trail._edition(db, snapshot, root, base, review.get("checked", 0), base=True)
            raw = _anchors(db, snapshot, base, frozen)
        selected = _unique(snapshot.issues, _unique(prior, (keys - denied) & raw.keys()))
        if not selected:
            return {}
        previous, current = ({b.ticker: b for b in market_file(path, d, selected)}
                             for path, d in zip(paths, (base, day), strict=True))
        result = {}
        for key in sorted(selected):
            try:
                if (key == SLBT.ticker and day == SLBT.effective or key not in prior
                        or ids.blocked(prior, key, base) or prior[key].sid != rows[key][0]
                        or not _eligible(key, rows[key], raw.get(key), previous.get(key),
                                         current.get(key), quotes[key])):
                    continue
                result[key] = previous[key].close, current[key].close
            except (ValueError, ArithmeticError, KeyError, IndexError, AttributeError, TypeError):
                continue
        return result
    except (ValueError, ArithmeticError, OSError, KeyError, AttributeError, TypeError, RecursionError,
            sqlite3.Error, duckdb.Error):
        return {}
