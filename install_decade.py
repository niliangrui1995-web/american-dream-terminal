"""Validate the extended daily snapshot, preview it and optionally install it.

The SQLite increment is never rewritten. A replacement is only attempted if
the staged snapshot can be read through the real application, and if both
writers are idle. Keep the original snapshots as ordinary backup files.
"""
import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile

import duckdb

import daily_store as store
from dataset_install import recover, replace_checked, sha
import security_master as identities
from market_sessions import sessions
from export_daily import catalog
from listing_history import install_boundaries, valid_identity
from screen_data import HOME, save_json
from market_paths import DATA, require_ready
from market_snapshot import Snapshot
from corporate_actions import read_table


HISTORY = DATA / "ten_year"
STOCKS = "美股日线.parquet"
INDICES = "指数日线.parquet"


def ensure(test, message):
    if not test:
        raise ValueError(message)


def prepare(base, stage):
    for name, group in [(STOCKS, "stocks"), (INDICES, "indices")]:
        shutil.copy2(base / group / name, stage / name)
    report = stage / "reports"
    report.mkdir(exist_ok=True)
    for group, names in (
            ("stocks", ("sessions", "stocks", "identity_exclusions")),
            ("indices", ("indices", "index_audit", "index_crosscheck", "index_gaps",
                         "index_non_xnys", "index_disagreements", "index_sources"))):
        for name in names:
            src = base / group / (name + ".csv")
            shutil.copy2(src, report / src.name)
    manifest = json.loads((base / "stocks/validation.json").read_bytes())
    ensure(sha(stage / STOCKS) == manifest["sha256"], "股票快照校验值不符")
    if "catalog_sha256" in manifest:
        ensure(sha(report / "stocks.csv") == manifest["catalog_sha256"], "股票快照与证券目录不一致")
    summary = base / "indices/summary.json"
    stamps = json.loads(summary.read_bytes()).get("sha256") if summary.is_file() else None
    if stamps is not None or any("sqlite_evidence" in r for r in read_table(report / "index_audit.csv")):
        for path in (stage / INDICES, report / "indices.csv", report / "index_audit.csv",
                     report / "index_gaps.csv", report / "index_non_xnys.csv"):
            ensure(isinstance(stamps, dict) and stamps.get(path.name) == sha(path),
                   f"指数快照与核验清单不一致 {path.name}")
    catalog(report, stage / "代码覆盖表.csv", raw=base.parent / "raw")


def _identity_checks(dbfile, target, names, end, additions):
    """Do not infer continuity from a matching ticker or an unchanged row count."""
    directory_day, current = identities.directory(dbfile)
    _, earlier = identities.directory(dbfile, end)
    previous = {r["symbol"]: r for r in read_table(target / "reports/stocks.csv")}
    dynamic = store.listings(dbfile)
    existing = (target / STOCKS).is_file()
    incremental = {key for key, _ in additions if key.startswith("s:")}
    checked = 0
    for symbol, row in names.items():
        key = "s:" + symbol
        issue, prior = current.get(key), earlier.get(key)
        old = previous.get(symbol)
        listing = dynamic.get(key)
        ensure(not identities.listing_conflict(listing, directory_day, issue, old),
               f"{symbol} {identities.CATALOG_CONFLICT}")
        if issue:
            # A documented name change may retain its ID. An earlier issue
            # under the same code, or an unresolved observation, may not.
            confirmed = (prior and not prior.status and prior.sid == issue.sid and prior.matches(row))
            ensure(not issue.status and (issue.matches(row) or confirmed)
                   and (not prior or prior.sid == issue.sid)
                   and row["first_day"] >= identities.effective_start(key, current),
                   f"{symbol} 证券身份、股类、市场或起日不符，拒绝合并")
        elif old or listing:
            ensure(identities.same_listing(old or listing, row),
                   f"{symbol} 与现有基础库证券身份不一致")
        else:
            ensure(not current and not existing and key not in incremental,
                   f"{symbol} 在目标目录中没有可核实的证券身份")
            continue
        checked += 1
    return checked


def _check_existing(db, file, names, *, index, expected):
    """Protect the installed base before replacing it. SQLite is never copied."""
    if not file.is_file():
        return
    previous = db.execute("SELECT symbol,max(date_et)::VARCHAR FROM read_parquet(?) GROUP BY symbol",
                          [str(file)]).fetchall()
    for symbol, last in previous:
        ensure(symbol in names, f"{symbol} 在待安装基础库中缺失")
        ensure(names[symbol]["last_day"] >= last, f"{symbol} 末日倒退，拒绝替换现有行情")
    # Known pre-listing bars and zero-trade placeholders may deliberately be
    # removed by the decade builder. Real trades must not silently disappear.
    if index:
        removed = db.execute("""
            SELECT p.symbol,p.date_et::VARCHAR FROM read_parquet(?) p
            JOIN days USING(date_et)
            ANTI JOIN bars b ON b.symbol=p.symbol AND b.date_et=p.date_et
            ORDER BY p.symbol,p.date_et
        """, [str(file)]).fetchall()
        for symbol, day in removed:
            launch = expected[symbol]["launch_in_window"]
            ensure(launch and day < launch, f"安装将丢失指数交易日 {symbol} {day}")
    else:
        missing = db.execute("""
            SELECT p.symbol,p.date_et FROM read_parquet(?) p
            LEFT JOIN listing_dates l ON l.symbol=p.symbol
            ANTI JOIN bars b ON b.symbol=p.symbol AND b.date_et=p.date_et
            WHERE p.volume>0 AND (l.start_et IS NULL OR p.date_et>=l.start_et) LIMIT 1
        """, [str(file)]).fetchone()
        ensure(not missing, f"安装将丢失已成交日线 {missing}")


def _index_coverage(db, days, expected, names, updates, report):
    """Reconcile the base, the originating store and this restore target by date."""
    ensure(expected.keys() == names.keys(), "指数核验表与目录不符")
    base, required, restored = defaultdict(set), set(), set()
    for symbol, day in db.execute("SELECT symbol,date_et::varchar FROM bars").fetchall():
        base[symbol].add(day)
    missing, merged = [], []
    for symbol, info in sorted(expected.items()):
        launch = info["launch_in_window"] or days[0]
        active = {d for d in days if d >= launch}
        absent = active - base[symbol]
        try:
            count = int(info["sqlite_rows"])
            evidence = json.loads(info.get("sqlite_evidence") or "[]")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{symbol} 指数增量清单无法解析") from exc
        ensure(isinstance(evidence, list) and len(evidence) == count,
               f"{symbol} 指数增量缺少逐日凭据，请用原库重新构建指数快照")
        for entry in evidence:
            ensure(isinstance(entry, list) and len(entry) == 3 and all(isinstance(x, str) for x in entry),
                   f"{symbol} 指数增量凭据格式不符")
            day, source, digest = entry
            key = symbol, day
            ensure(day in absent and key not in required, f"{symbol} {day} 指数增量日期重复或无效")
            ensure(updates.get(key) == [source, digest], f"{symbol} {day} 指数增量缺失或行情与来源不符")
            required.add(key)
        ensure(len(absent) == int(names[symbol]["missing_sessions"]) + count,
               f"{symbol} 指数基础库交易日覆盖不符")
        for d in sorted(absent):
            missing.append([symbol, d])
            if (symbol, d) in updates:
                restored.add((symbol, d))
            else:
                merged.append([symbol, d])
    gaps = report / "index_gaps.csv"
    if gaps.is_file():
        recorded = [(r["symbol"], r["date_et"]) for r in read_table(gaps)]
        ensure(len(recorded) == len(set(recorded))
               and set(recorded) == {tuple(k) for k in missing} - required,
               "指数缺失清单与实际交易日期不符")
    return dict(required=len(required), restored=len(restored), baseMissing=missing, mergedMissing=merged)


def validate(stage, dbfile=store.DB, *, target=None):
    target = target or (dbfile.parent.parent if dbfile.parent.name == "updates" else dbfile.parent)
    identity_stamp = identities.stamp(dbfile)
    days = [r["date_et"] for r in read_table(stage / "reports/sessions.csv")]
    ensure(2400 <= len(days) <= 2550 and days == [d for d, _ in sessions(days[0], int(days[-1][:4]))
           if days[0] <= d <= days[-1]], "交易日历不一致")
    audits = read_table(stage / "reports/index_audit.csv")
    expected = {r["symbol"]: r for r in audits}
    ensure(len(audits) == len(expected), "指数核验表存在重复条目")
    off_market = {(r["symbol"], r["date_et"]) for r in read_table(stage / "reports/index_non_xnys.csv")}
    additions, replacements, updates = [], set(), {}
    if dbfile.is_file():
        with store.connect(dbfile) as extra:
            updates = store.index_evidence(extra, days[0], days[-1])
            replacements = set(store.replacements(extra))
            additions = [(key, d) for key, d in extra.execute("SELECT ticker,day FROM bars")
                         if valid_identity(key, d)]
    result = dict(start=days[0], end=days[-1], sessions=len(days), increments=len(additions))
    with duckdb.connect(config={"threads": 4, "memory_limit": "1800MB"}) as db:
        install_boundaries(db)
        db.execute("CREATE TEMP TABLE days AS FROM read_csv_auto(?)", [str(stage / "reports/sessions.csv")])
        for prefix, file, report in (("s", STOCKS, "stocks"), ("i", INDICES, "indices")):
            index = prefix == "i"
            db.read_parquet(str(stage / file)).create_view("bars", replace=True)
            rule = ("volume IS NOT NULL OR (low<=0 AND NOT starts_with(symbol,'COR')) "
                    "OR asset_type<>'index' OR review_close IS NULL" if index else
                    "volume IS NULL OR NOT isfinite(volume) OR volume<0 OR low<=0 "
                    "OR zero_volume IS NULL OR zero_volume<>(volume=0)")
            nulls, invalid = db.execute(f"""
                SELECT countif(symbol IS NULL OR date_et IS NULL OR source IS NULL OR source=''
                          OR open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL),
                       countif(NOT (isfinite(open) AND isfinite(high) AND isfinite(low) AND isfinite(close))
                          OR high<greatest(open,close) OR low>least(open,close) OR {rule})
                FROM bars""").fetchone()
            ensure(not (nulls or invalid), f"{file} 数据字段异常，空行 {nulls}，非法行 {invalid}")
            stray = {(s, str(d)) for s, d in db.execute(
                "SELECT symbol,date_et FROM bars ANTI JOIN days USING(date_et)").fetchall()}
            ensure(stray == (off_market if index else set()), f"{file} 存在未核实的非交易日")
            if not index:
                before = db.execute("SELECT count(*) FROM bars JOIN listing_dates USING(symbol) "
                                    "WHERE date_et < start_et").fetchone()[0]
                ensure(not before, f"有 {before} 根早于当前证券起日的日线")
            totals = db.execute("""
                SELECT symbol, min(date_et)::varchar, max(date_et)::varchar,
                       count(*), count(distinct date_et), countif(volume=0)
                FROM bars GROUP BY 1""").fetchall()
            rows = read_table(stage / "reports" / (report + ".csv"))
            names = {r["symbol"]: r for r in rows}
            ensure(len(names) == len(totals) == len(rows), f"{file} 目录数不符")
            if index:
                result["indexCoverage"] = _index_coverage(db, days, expected, names, updates, stage / "reports")
            else:
                result["identityChecks"] = _identity_checks(dbfile, target, names, days[-1], additions)
                result["catalogSha256"] = sha(stage / "reports/stocks.csv")
            _check_existing(db, target / file, names, index=index, expected=expected)
            for symbol, first, last, count, distinct, zero in totals:
                r = names[symbol]
                ensure((first, last, count) == (r["first_day"], r["last_day"], int(r["bars"]))
                       and distinct == count and days[0] <= first <= last <= days[-1],
                       f"{symbol} 重复日线或覆盖表不符")
                if index:
                    ensure((expected[symbol]["launch_in_window"] or first) <= first,
                           f"{symbol} 早于正式发布日")
                else:
                    ensure(int(r["zero_volume"]) == zero, f"{symbol} 零成交记录数不符")
            for key, day in additions:
                if key.startswith(prefix + ":") and key[2:] in names:
                    end = names[key[2:]]["last_day"]
                    if (key, day) in replacements:
                        ensure(not index and day == end == days[-1], f"零成交订正日期错误 {key} {day}")
                    else:
                        ensure(day > end, f"增量库与基础库重叠 {key} {day}")
            result[report] = dict(symbols=len(names), rows=sum(r[3] for r in totals), sha256=sha(stage / file))
    catalog_rows = read_table(stage / "代码覆盖表.csv")
    ensure(all(r["证券名称"] for r in catalog_rows), "存在缺少名称的证券")
    snapshot = Snapshot(dbfile, data_dir=stage)
    ensure(snapshot.repaired == replacements, "订正日线与当前证券身份不一致")
    total = sum(t["count"] for t in snapshot.items.values())
    result["replacedZeroes"] = len(replacements)
    ensure(total == sum(result[k]["rows"] for k in ("stocks", "indices")) + len(additions) - len(replacements),
           "终端合并条数与基础库、增量库数量总和不符")
    for key in ("s:SPCX", "s:AAPL", "s:NVDA", "s:BRK.B", "s:SUPN", "s:STRR", "i:SPX", "i:VIX"):
        if key in snapshot.items:
            rows = json.loads(snapshot.bars(key)[0])["rows"]
            item = snapshot.items[key]
            ensure([r[0] for r in rows] == sorted({r[0] for r in rows}) and
                   len(rows) == item["count"] and rows[0][0] == item["first"] and
                   rows[-1][0] == item["last"] and rows[-1][4] == item["close"], f"{key} 图表快照不一致")
    result.update(total=total, version=snapshot.version, instruments=len(snapshot.items))
    ensure(identity_stamp == identities.stamp(dbfile), "预检期间证券身份目录已变更，请重新预检")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="备份并替换已验证的基础库")
    args = parser.parse_args()
    with store.writer_lock() as market, store.writer_lock(HOME / "screen.sqlite3") as screen:
        ensure(market and screen, "行情更新或选股正在运行")
        if args.install:
            recover(DATA)
        require_ready(DATA)
        with tempfile.TemporaryDirectory(dir=HISTORY) as tmp:
            stage = Path(tmp)
            prepare(HISTORY, stage)
            result = validate(stage)
            print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            save_json(HISTORY / "preflight.json", result)
            if args.install:
                backup = HISTORY / ("before-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
                backup.mkdir()
                result["backup"] = backup.name
                save_json(stage / "ten_year/installed.json", result)
                replace_checked(stage, DATA, backup)
                print("安装完成，原文件备份在", backup)


if __name__ == "__main__":
    main()
