"""Private, disposable checkpoints for the publisher's per-issue action ledgers."""
from collections import defaultdict
import gzip
import hashlib
import json
import logging
import zlib

from market_snapshot import encode
from price_basis import checked_rows, held_days, last_pair
from screen_data import atomic
from universe import source_symbol

LOG = logging.getLogger("once")
MAX_BYTES = 64 * 1024 * 1024
REQUIRED_FIELDS = {"events", "issues", "blocked", "usableFrom", "pair", "earningsSplits", "earningsFrom"}
INDEX = "@signal-index-v1"


def _manifest(active, index):
    """Bind the private input index to the actual published price and directory slots."""
    slots = sorted((k, v) for k, v in active.items() if k.startswith(("h", "q", "d")))
    return hashlib.sha256(encode([slots, index.get("inputs"), index["signals"]])).hexdigest()


def _read(path, builder):
    try:
        with gzip.open(path, "rb") as source:
            expected = source.read(32)
            raw = source.read(MAX_BYTES + 1)
        if len(raw) <= MAX_BYTES and hashlib.sha256(raw).digest() == expected:
            revision, records = json.loads(raw)
            if revision == builder and isinstance(records, dict):
                return records
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, EOFError, zlib.error, TypeError, RecursionError):
        pass
    LOG.info("复权缓存失效，本次从历史日线重建")
    return {}


class LedgerCache:
    """A cache miss always selects the full, verified history path.

    Bind the prefix to the immutable history bucket, security identity, exact
    incremental rows and *effective* inputs of Actions.factors / checked_plan.
    A global file timestamp alone would invalidate all stocks every trading day.
    """

    def __init__(self, path, builder, snapshot, book):
        self.path, self.builder = path, builder
        self.snapshot, self.book = snapshot, book
        self.before = _read(path, builder) if book else {}
        self.index = self.before.pop(INDEX, None)
        self.next_index = None
        self.after = {}
        self.approved = defaultdict(list)
        if book:
            for symbol, day in sorted(book.approved):
                self.approved[symbol].append(day)

    def _stamp(self, key, mark, extra):
        item, book = self.snapshot.items[key], self.book
        symbol, end = key[2:], item["last"]
        name = source_symbol(symbol)
        splits = [(day, ratio, book.ratios.get((name, day)), (name, day) in book.manual,
                   (name, day) in book.adjusted)
                  for day, ratio in book.splits.get(name, {}).items() if day <= end]
        cash = [(day, amount) for day, amount in book.cash.get(name, {}).items() if day <= end]
        inputs = [key, mark, self.snapshot.baseline["s"], item["first"], item["securityId"],
                  item.get("issueStart"), item.get("identityIssue"), extra, splits, cash,
                  book.cash_units(name, end) if cash else 1,
                  book.segments.get(symbol), book.flags.get(symbol), self.approved.get(symbol)]
        if item.get("priorCloseDays"):
            inputs.append(item["priorCloseDays"])
        if item.get("missingTradeDays"):
            inputs.append({"missingTradeDays": item["missingTradeDays"]})
        # Include the unit boundary even when it predates the first chart bar.
        # Clean symbols keep exactly the same cache identity.
        for field in ("rejected_splits", "rejected_cash"):
            blocked = [(d, reason) for d, reason in getattr(book, field, {}).get(name, {}).items() if d <= end]
            if blocked:
                inputs.append({field: sorted(blocked)})
        return hashlib.sha256(encode(inputs)).hexdigest()

    def remember(self, key, mark, extra, tail, local):
        item = self.snapshot.items[key]
        if (self.book and self.book.through >= item["last"] and item.get("securityId")
                and key in self.snapshot.original and local.get("count") == item["count"]):
            self.after[key] = [self._stamp(key, mark, extra), len(extra), tail, local]

    def reuse(self, key, mark, extra):
        record = self.before.get(key)
        item = self.snapshot.items[key]
        if (not isinstance(record, list) or len(record) != 4 or not item.get("securityId")
                or self.book.through < item["last"]):
            return None
        stamp, n, tail, ledger = record
        original = self.snapshot.original[key]
        missing_days = item.get("missingTradeDays", ())
        if (type(n) is not int or not 0 <= n <= len(extra)
                or not isinstance(tail, list) or len(tail) != 8
                or tail[0] != (extra[n - 1][0] if n else original["last"])
                or not isinstance(ledger, dict) or ledger.get("id") != key
                or ledger.get("securityId") != item["securityId"] or ledger.get("first") != item["first"]
                or ledger.get("count") != original["count"] + n
                or ledger.get("priorCloseDays", ()) != item.get("priorCloseDays", ())
                or ledger.get("missingTradeDays", ()) != missing_days
                or not REQUIRED_FIELDS.issubset(ledger) or "reviewSignals" in ledger
                or stamp != self._stamp(key, mark, extra[:n])):
            return None
        if n == len(extra):
            self.after[key] = record
            return ledger

        # No historical factor can change here: the active split/cash inputs
        # match exactly. Re-evaluate the join and every new day with the normal
        # price engine. Any ambiguity, new event or price segment needs a replay.
        if (item.get("identityIssue") or self.book.segments.get(key[2:]) or ledger["issues"]
                or ledger["usableFrom"] or tail[5] is None or tail[5] <= 0
                or not any(r[5] is not None and r[5] > 0 for r in extra[n:])):
            return None
        rows = [tail, *extra[n:]]
        prior_days = held_days(item)
        plan = checked_rows(self.book, key[2:], rows, self.snapshot.baseline["s"],
                            issue_start=item.get("issueStart"), prior_days=prior_days, missing_days=missing_days)
        if plan.events or plan.issues or plan.warnings or plan.usable_from:
            return None
        pair = last_pair(rows, plan, prior_days=prior_days, missing_days=missing_days)
        updated = dict(ledger, count=item["count"], pair=pair)
        self.remember(key, mark, extra, rows[-1], updated)
        return updated

    def can_reuse(self, state, history, recent):
        """Staged, incomplete or unrelated online blocks cannot authorize a shortcut."""
        index, active = self.index, state["active"]
        if (not self.before or not isinstance(index, dict) or not isinstance(index.get("signals"), list)
                or len(index["signals"]) != recent
                or any(not isinstance(v, str) or len(v) != 64 for v in [index.get("inputs"), *index["signals"]])
                or any(f"d{i}" not in active for i in range(recent))
                or any(f"h{i}" not in active for i in range(history))
                or index.get("manifest") != _manifest(active, index)):
            return False
        available = {(row["slot"], row["digest"]) for row in state["inventory"]}
        return all((k, v) in available for k, v in active.items() if k.startswith(("h", "q", "d")))

    def save(self, active=None):
        """Replace the checkpoint only after the caller verified a complete publication."""
        index = (dict(self.next_index, manifest=_manifest(active, self.next_index))
                 if active and self.next_index else None)
        if not self.after or (self.after == self.before and index == self.index):
            return
        records = {**self.after, INDEX: index} if index else self.after
        raw = encode([self.builder, records])
        if len(raw) > MAX_BYTES:
            return
        try:
            atomic(self.path, gzip.compress(hashlib.sha256(raw).digest() + raw, compresslevel=2, mtime=0))
        except OSError:
            LOG.warning("未能保存复权缓存，下次按需重新核算")
