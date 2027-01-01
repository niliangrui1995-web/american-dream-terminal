"""Check two independent daily market files behind rounded preview closes."""
from collections import Counter
from decimal import Decimal
import json
import sqlite3

import duckdb

import close_review
from closing_proof import tencent_price_matches
from daily_sources import _market_digest, market_file, recorded_additions, unique_fields
import daily_store as store
from listing_continuity import SLBT
from market_sessions import DELAY, session_close, session_hours
import preview_trail
import security_master as ids


def _unique(book, keys):
    counts = Counter(key[2:].replace("$", ".") for key in book)
    return {key for key in keys if counts[key[2:].replace("$", ".")] == 1}


def _supported(local, exact, source, *, subdollars=False, original_pricing=False, legacy_cents=False):
    if any(type(n) not in (int, float, Decimal) for n in (local, exact)):
        return False
    observed, value = Decimal(str(local)), Decimal(str(exact))
    if (not observed.is_finite() or observed <= 0 or not value.is_finite() or value <= 0
            or value != value.quantize(Decimal("0.000001"))):
        return False
    # Database prices are floats, the screener returns Decimals. Compare the
    # quoted decimals, never their binary representation. The old comparison
    # is needed only to reproduce an already published offline digest.
    same = local == exact if original_pricing else observed == value
    if same:
        return True
    if source not in ("tencent_close", "tencent"):
        return False
    # Keep the original share-confirmed path a subset of its old approvals.
    # Thousandths alone require the separate price-only evidence and checks.
    if not subdollars and not tencent_price_matches(observed, value, cents=True):
        return False
    return (legacy_cents and not subdollars) or tencent_price_matches(observed, value)


_SUPPLEMENT_ERRORS = (ValueError, ArithmeticError, OSError, KeyError, AttributeError, TypeError,
                      RecursionError, sqlite3.Error, duckdb.Error)


def _add_missing(db, folder, day, keys, market, cutoff, *, observations=None):
    """Optionally retain each authenticated close for vetoes, independently of confirmation."""
    missing = keys - market.keys()
    if not missing or type(cutoff) is not int:
        return
    try:
        saved = db.execute("SELECT value FROM metadata WHERE name=?", ("market_expansion:" + day,)).fetchone()
        if not saved:
            return
        record = json.loads(saved[0], object_pairs_hook=unique_fields)
        at = record["at"]
        earliest = (session_close(day) + DELAY).timestamp()
        if (type(at) is not int or at < earliest
                or type(record["attempt"]) is not int or record["attempt"] not in (1, 2)):
            return
        editions = []
        if "previous" in record:
            prior = record["previous"]
            if (record["attempt"] != 2 or type(prior["attempt"]) is not int or prior["attempt"] != 1
                    or type(prior["at"]) is not int or not earliest <= prior["at"] <= at - 3600
                    or prior["base"] != record["base"] or "previous" in prior):
                return
            if prior["at"] <= cutoff:
                editions.append(prior)
        if at <= cutoff:
            editions.append(record)
        selected = {}
        complete = True
        for edition in editions:
            try:
                additions = recorded_additions(folder, day, missing, edition)
            except _SUPPLEMENT_ERRORS:
                # A damaged file cannot grant a new comparison or erase a
                # separately authenticated price from the other edition.
                if observations is None:
                    return
                complete = False
                continue
            for bar in additions:
                if observations is not None:
                    observations.setdefault(bar.ticker, set()).add(bar.close)
                # A different high/low is not a different closing print.
                # Never choose between two distinct, authenticated closes.
                if bar.ticker in selected and bar.close != selected[bar.ticker].close:
                    del selected[bar.ticker]
                else:
                    selected[bar.ticker] = bar
        # Only supply an independent price observation. It must still pass
        # the same issue, volume, tape, receipt and Nasdaq tests as an original.
        if complete:
            market.update(selected)
    except _SUPPLEMENT_ERRORS:
        # An unusable supplement has no bearing on the original comparison set.
        return


def final_window(day, stamp):
    """The last check starts an hour before the next session, including holidays."""
    year = int(day[:4])
    for when, opening, close in session_hours(day[:4] + "-01-01", year):
        if when > day:
            final = close_review.timetable(session_close(day), opening)[-1]
            return final <= stamp < (close + DELAY).timestamp()
    return False


def _prior_observations(db, folder, base, day, review, rows, keys, market):
    """Read an extra comparison file only for the adjacent session that requested it."""
    if "previousPrices" not in review or review.get("step") != 4:
        return
    try:
        record = review["previousPrices"]
        stamp = record["at"]
        if (record["day"] != day or record["anchor"] != base or type(stamp) is not int
                or not final_window(day, stamp) or stamp > review["checked"]
                or _market_digest(folder / (day + ".parquet")) != record["current"]
                or not isinstance(record["issues"], dict)):
            return
        attempted = db.execute("SELECT value FROM metadata WHERE name=?",
                               ("preview_price_attempt:" + day,)).fetchone()
        if (not attempted or attempted[0] != str(stamp) or db.execute(
                "SELECT 1 FROM metadata WHERE name IN (?,?)",
                ("market_expansion:" + base, "market_expansion_attempt:" + base)).fetchone()):
            return
        missing = {k for k in keys - market.keys() if rows[k][0] and record["issues"].get(k) == rows[k][0]}
        if missing:
            market.update((b.ticker, b) for b in recorded_additions(folder, base, missing, record))
    except (ValueError, ArithmeticError, OSError, KeyError, AttributeError, TypeError, IndexError,
            RecursionError, sqlite3.Error, duckdb.Error):
        return


def _eligible(row, raw, previous, current, quote, *, price_only=False, legacy_cents=False):
    if not raw or not previous or not current:
        return False
    prior_price, prior_volume, prior_source = raw
    if (prior_price != row[3] or (prior_price, row[7]) == (previous.close, current.close)
            or not _supported(prior_price, previous.close, prior_source, subdollars=price_only,
                              legacy_cents=legacy_cents)
            or not _supported(row[7], current.close, row[9], subdollars=price_only, legacy_cents=legacy_cents)):
        return False
    # Each source must describe a trade. On the latest day Nasdaq must
    # independently corroborate the market file's share count in both paths.
    if any(type(v) not in (float, int) or not (0 < v < 2**53) or int(v) != v
           for v in (prior_volume, previous.volume, current.volume, row[8])):
        return False
    return ((price_only or abs(previous.volume - prior_volume) <= 1)
            and current.volume <= int(quote["volume"]) <= current.volume + 1)


def _prior_price(key, row, raw, exact, review, prints):
    # The feed may have acknowledged the unrounded price even when its
    # original daily bar was saved to fewer decimals. Only a dated same-issue
    # receipt for the actual observation is allowed to settle that check.
    sid = row[0]
    close, volume, source = raw
    sources = ("tencent", "tencent_close", "marketparquet", "market_history")
    if source not in sources or row[9] not in sources:
        return False
    if not any(preview_trail._agrees(prints, exact.day, key, sid, price, volume, price_only=True)
               for price in (close, exact.close)):
        return False
    receipts = review.get("screenReceipts", {})
    if key not in receipts:
        return True
    proof = receipts[key]
    if not isinstance(proof, dict) or not proof.get("securityId"):
        return False
    if proof["securityId"] != sid or preview_trail.settled(proof, close, volume):
        return True
    if preview_trail.settled(proof, exact.close, exact.volume):
        return True
    dispute = review.get("nasdaqDisputes", {}).get(key)
    return (review.get("conflictIds", {}).get(key) == sid
            and isinstance(dispute, list) and len(dispute) == 2 and dispute[0] in (close, exact.close)
            and type(dispute[1]) is int and dispute[1] > 0
            and preview_trail.settled(proof, *dispute)
            and proof.get("quote") == close_review.evidence_digest(dispute))


def _tape_agrees(review, bar, sid):
    return preview_trail.tape_agrees(review, bar.day, bar.ticker, sid, bar.close)


def _anchors(db, snapshot, base, frozen, *, inputs=None):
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
        key = base, version, cutoff
        if inputs and key in inputs.anchors:
            return inputs.anchors[key]
        table = store.observed_bars(db, snapshot.issues, cutoff)
        result = {k: (c, v, source) for k, c, v, source in db.execute(
            f"SELECT ticker,close,volume,source FROM {table} WHERE day=? AND seq<=?", (base, version))}
        if inputs:
            inputs.anchors[key] = result
        return result

    rows = at(revision)
    if revision == current:
        return rows
    latest = at(current)
    return {k: row for k, row in rows.items() if latest.get(k) == row}


def matched(snapshot, day, base, rows, review, quotes, keys, *, root, frozen, price_only=False,
            supplements=False, legacy_cents=False, inputs=None):
    """Return exact prices for independent final validation. Never edit a bar."""
    if review.get("step") not in (3, 4) or review.get("market") != "ready" or not keys:
        return {}
    try:
        folder = snapshot.dbfile.parent / "incoming"
        paths = [folder / (d + ".parquet") for d in (base, day)]
        inputs = inputs or preview_trail.Inputs(snapshot)
        if not all(inputs.available(path) for path in paths):
            return {}
        candidates = _unique(snapshot.issues, keys)
        if not candidates:
            return {}
        previous = {b.ticker: b for b in market_file(paths[0], base, candidates, read=inputs.market)}
        with store.connect(snapshot.dbfile) as db:
            if price_only and supplements:
                _add_missing(db, folder, base, candidates, previous, review.get("checked"))
                _prior_observations(db, folder, base, day, review, rows, candidates, previous)
            # The single-day path needs the same dated objections as a trail,
            # including those received after the preceding session's review.
            prior, checked, denied = preview_trail._edition(db, snapshot, root, base, review.get("checked", 0),
                                                          base=True, price_only=price_only,
                                                          market=previous if price_only else None, inputs=inputs)
            if price_only or not legacy_cents:
                prints = preview_trail._quotes(db, snapshot, root, base, denied, inputs=inputs)
            raw = _anchors(db, snapshot, base, frozen, inputs=inputs)
            selected = _unique(prior, (previous.keys() - denied) & raw.keys())
            if not selected:
                return {}
            current = {b.ticker: b for b in market_file(paths[1], day, selected, read=inputs.market)}
            if price_only and supplements and review["step"] == 4:
                _add_missing(db, folder, day, selected, current, review.get("checked"))
        result = {}
        for key in sorted(selected):
            try:
                if (key == SLBT.ticker and day == SLBT.effective or key not in prior
                        or ids.blocked(prior, key, base) or prior[key].sid != rows[key][0]
                        or not _eligible(rows[key], raw.get(key), previous.get(key),
                                         current.get(key), quotes[key], price_only=price_only,
                                         legacy_cents=legacy_cents)):
                    continue
                prices = previous[key].close, current[key].close
                if price_only or not legacy_cents:
                    sid = rows[key][0]
                    if (not _prior_price(key, rows[key], raw[key], previous[key], checked, prints)
                            or not _tape_agrees(checked, previous[key], sid)
                            or not _tape_agrees(review, current[key], sid)):
                        continue
                if price_only:
                    result[key] = (*prices, current[key].volume, raw[key][2])
                else:
                    result[key] = prices
            except (ValueError, ArithmeticError, KeyError, IndexError, AttributeError, TypeError):
                continue
        return result
    except (ValueError, ArithmeticError, OSError, KeyError, AttributeError, TypeError, RecursionError,
            sqlite3.Error, duckdb.Error):
        return {}
