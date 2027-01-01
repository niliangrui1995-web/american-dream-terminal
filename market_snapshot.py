"""One consistent, read-only generation of the local market catalog and its daily bars."""
import csv
from functools import cached_property, lru_cache
import gzip
import json

import duckdb

import close_review
import daily_store as store
import intraday
from listing_history import install_boundaries
from market_paths import DATA, FILES, SERVICE, require_ready, updates_db
import security_master as identities


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def compressed(data):
    return gzip.compress(data, compresslevel=3) if len(data) > 1024 else None


class Snapshot:
    """Load the search index once. Use a separate DuckDB connection on each cache miss."""

    def __init__(self, dbfile=None, *, data_dir=None):
        self.dbfile = updates_db(data_dir, dbfile)
        self.data_dir = data_dir
        self.files = FILES if data_dir is None else {
            k: (data_dir / path.name, flag) for k, (path, flag) in FILES.items()
        }
        root = data_dir or DATA
        require_ready(root)
        with (root / "reports/stocks.csv").open(encoding="utf-8-sig", newline="") as f:
            stocks = {r["symbol"]: r for r in csv.DictReader(f)}
        with (root / "代码覆盖表.csv").open(encoding="utf-8-sig", newline="") as f:
            indices = {r["代码"]: r["证券名称"] for r in csv.DictReader(f) if r["类型"] == "指数"}
        self.items = {}
        self.issue_stamp = identities.stamp(self.dbfile)
        self.directory_day, self.issues = identities.directory(self.dbfile)
        self.static_stocks = {s: r for s, r in stocks.items() if "s:" + s not in self.issues}
        self.base_trades = {}
        self.sparks = {}
        self.tails = {}
        self.baseline = {}
        self.version, self.volume_revision = store.bar_versions(self.dbfile)
        _, updates = store.new_closes(self.dbfile, book=self.issues, through=self.version)
        self.repaired = store.replacement_keys(self.dbfile, self.version, self.issues, base=self.files["s"][0])
        with duckdb.connect(config={"threads": 4}) as db:
            install_boundaries(db)
            identities.install_windows(db, self.issues)
            for prefix, (file, _) in self.files.items():
                store.base_view(db, file, self.repaired if prefix == "s" else ())
                records = db.execute(
                    """
                    SELECT symbol, min(date_et), max(date_et), count(*), arg_max(close, date_et, 21),
                           arg_max(date_et, date_et, 2) FILTER (WHERE volume > 0),
                           arg_max(close, date_et, 2) FILTER (WHERE volume > 0),
                           arg_max(open, date_et, 2) FILTER (WHERE volume > 0)
                    FROM daily_base LEFT JOIN listing_dates USING (symbol)
                    WHERE ? = 'i' OR start_et IS NULL OR date_et>=start_et
                    GROUP BY symbol ORDER BY symbol
                """,
                    [prefix],
                ).fetchall()
                if not records and not (prefix == "s" and self.repaired):
                    raise ValueError(f"缺少日线数据 {file.name}")
                self.baseline[prefix] = max((r[2].isoformat() for r in records), default="")
                if prefix == "s" and self.repaired:
                    self.baseline[prefix] = max(self.baseline[prefix], max(d for _, d in self.repaired))
                for symbol, first, last, count, closes, dates, traded, opened in records:
                    key = f"{prefix}:{symbol}"
                    if prefix == "s":
                        self.base_trades[key] = [(d.isoformat(), c, o) for d, c, o in
                                                 zip(dates or (), traded or (), opened or (), strict=True)][::-1]
                        row = stocks[symbol]
                        name, category = row["name"], row["category"]
                        exchange = identities.EXCHANGES.get(row["exchange_code"], "")
                    else:
                        name, category, exchange = indices[symbol], "index", ""
                    self.sparks[key] = closes[::-1]
                    self.items[key] = dict(
                        id=key,
                        symbol=symbol,
                        name=name,
                        category=category,
                        exchange=exchange,
                        first=first.isoformat(),
                        last=last.isoformat(),
                        count=count,
                        close=closes[0],
                        prev=closes[1] if count > 1 else None,
                    )
        self.original = self.items.copy()
        self.base_closes = self.sparks.copy()
        self.trades = self.base_trades.copy()
        self._build(updates)

    def refreshed(self):
        seq, revision = store.bar_versions(self.dbfile)
        if (self.issue_stamp != identities.stamp(self.dbfile) or
                getattr(self, "volume_revision", 0) != revision):
            return Snapshot(self.dbfile, **({"data_dir": self.data_dir} if getattr(self, "data_dir", None) else {}))
        # Evidence can change in a transaction with no new bar (and no
        # volume correction). Do not reuse the old quote or action cache.
        if seq == self.version:
            if (self._prior_dates() == self.prior_dates
                    and self._missing_trade_dates() == self.missing_trade_dates):
                return self
            # A restored database can cover a previously missing date at the
            # same sequence. An empty append cannot refresh its count or tail.
            return Snapshot(self.dbfile, data_dir=self.data_dir)
        if seq < self.version or store.replacement_keys(self.dbfile, seq, self.issues) != self.repaired:
            return Snapshot(self.dbfile, data_dir=self.data_dir)
        _, updates = store.new_closes(self.dbfile, self.version, book=self.issues, through=seq)
        other = object.__new__(Snapshot)
        other.dbfile, other.version = self.dbfile, seq
        other.volume_revision = revision
        other.files, other.data_dir = self.files, self.data_dir
        other.repaired = self.repaired
        other.original, other.base_closes = self.original, self.base_closes
        other.base_trades = self.base_trades
        other.trades = self.trades.copy()
        other.issue_stamp, other.directory_day, other.issues = self.issue_stamp, self.directory_day, self.issues
        other.static_stocks = self.static_stocks
        other.baseline = self.baseline
        other.items, other.sparks = self.items.copy(), self.sparks.copy()
        other.tails = self.tails.copy()
        other._build(updates)
        return other

    def _prior_dates(self):
        return close_review.prior_dates(self.dbfile, self.issues, min(self.asof, self.directory_day or ""))

    def _missing_trade_dates(self):
        return close_review.missing_trade_dates(
            self.dbfile, (self.data_dir or DATA) / "screening", self.issues, self.baseline.get("s"),
            min(self.asof, self.directory_day or ""), self.prior_dates, version=self.version)

    def _build(self, updates):
        additions = store.listings(self.dbfile) if updates else {}
        for key, (added, rows, first) in updates.items():
            if key in additions and identities.listing_conflict(
                    additions[key], self.directory_day, self.issues.get(key), self.static_stocks.get(key[2:])):
                raise ValueError(f"{key} {identities.CATALOG_CONFLICT}")
            if key not in self.items:
                if key in self.issues:
                    issue = self.issues[key]
                    meta = dict(name=issue.name, category=issue.category, exchange_code=issue.exchange_code)
                elif key in additions:
                    meta = additions[key]
                else:
                    continue
                self.items[key] = dict(
                    id=key,
                    symbol=key[2:],
                    name=meta["name"],
                    category=meta["category"],
                    exchange=identities.EXCHANGES.get(meta["exchange_code"], ""),
                    first=first,
                    count=0,
                )
            tail = sorted(self.tails.get(key, []) + rows)[-21:]
            self.tails[key] = tail
            closes = (self.base_closes.get(key, []) + [price for day, price in tail])[-21:]
            self.sparks[key] = closes
            current = self.items[key]
            self.items[key] = dict(
                current,
                first=min(first, current["first"]),
                last=tail[-1][0],
                count=current["count"] + added,
                close=closes[-1],
                prev=closes[-2] if len(closes) > 1 else None,
            )
        # A directory or volume revision rebuilds the entire snapshot in refreshed().
        # An append only affects the tickers returned by new_closes.
        identities.identify(self.items, self.issues, day=self.directory_day)
        for key, day in self.repaired:
            if key in self.items:
                self.items[key] = dict(self.items[key], repairedZeroDay=day)
        for key, latest in store.traded_closes(self.dbfile, self.version, self.issues, keys=updates).items():
            self.trades[key] = sorted(self.base_trades.get(key, []) + latest)[-2:]
        self.asof = max(item["last"] for item in self.items.values())
        self.prior_dates = self._prior_dates()
        self.missing_trade_dates = self._missing_trade_dates()
        evidence = {
            k: [self.issues[k].sid, days] for k, days in self.prior_dates.items()
        }
        if self.missing_trade_dates:
            evidence["missingTradeDays"] = {
                k: [self.issues[k].sid, days] for k, days in self.missing_trade_dates.items()
            }
        self.prior_revision = close_review.evidence_digest(evidence) if evidence else ""
        # identify() copied every stock item. Retire old evidence on an
        # identity switch or correction without mutating previous snapshots.
        for key, item in self.items.items():
            if key.startswith("s:"):
                for field, dates in (("priorCloseDays", self.prior_dates),
                                     ("missingTradeDays", self.missing_trade_dates)):
                    if key in dates:
                        item[field] = dates[key]
                    else:
                        item.pop(field, None)
        payload = encode(dict(asof=self.asof, items=list(self.items.values()), version=self.version,
                              priorRevision=self.prior_revision,
                              volumeRevision=getattr(self, "volume_revision", 0),
                              marketHours=intraday.schedule(self.asof),
                              directoryDay=self.directory_day, identityRevision=str(self.issue_stamp)))
        self.catalog_bytes = payload
        self.health = encode(
            dict(service=SERVICE, asof=self.asof, count=len(self.items), version=self.version)
        )
        self.bars = lru_cache(maxsize=64)(self._bars)

    @cached_property
    def catalog(self):
        """Only local HTTP readers need this encoding. The publisher packs its own."""
        return self.catalog_bytes, compressed(self.catalog_bytes)

    def _bars(self, key):
        prefix, symbol = key.split(":", 1)
        file, flag = self.files[prefix]
        with duckdb.connect(config={"threads": 2}) as db:
            store.base_view(db, file, [(k, d) for k, d in self.repaired if key == k])
            # Only the fixed column name comes from FILES. Symbol is always a query parameter.
            rows = db.execute(
                f"""
                SELECT date_et::VARCHAR, open, high, low, close, volume, source, {flag}
                FROM daily_base WHERE symbol = ? AND date_et>=?::date ORDER BY date_et
            """,
                [symbol, self.items[key]["first"]],
            ).fetchall()
        for row in store.read_rows(key, path=self.dbfile, version=self.version, book=self.issues,
                                   volume_revision=getattr(self, "volume_revision", 0)):
            rows.append((*row, prefix == "s" and row[5] == 0))
        if (len(rows) != self.items[key]["count"] or not rows or
                rows[0][0] != self.items[key]["first"] or rows[-1][0] != self.items[key]["last"]
                or any(a[0] >= b[0] for a, b in zip(rows, rows[1:]))):
            raise ValueError("日线与当前证券档案不一致")
        payload = encode(dict(id=key, rows=rows, version=self.version,
                              volumeRevision=getattr(self, "volume_revision", 0),
                              securityId=self.items[key].get("securityId")))
        return payload, compressed(payload)
