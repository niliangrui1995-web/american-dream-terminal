"""Validate the extended daily snapshot, preview it and optionally install it.

The SQLite increment is never rewritten. A replacement is only attempted if
the staged snapshot can be read through the real application, and if both
writers are idle. Keep the original snapshots as ordinary backup files.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import duckdb

import daily_store as store
from market_sessions import sessions
from export_daily import catalog
from listing_history import install_boundaries, valid_identity
from screen_data import HOME, save_json
from market_paths import DATA
from market_snapshot import Snapshot
from corporate_actions import read_table


HISTORY = DATA / "ten_year"
STOCKS = "美股日线.parquet"
INDICES = "指数日线.parquet"


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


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
    ensure(sha(stage / STOCKS) == json.loads((base / "stocks/validation.json").read_bytes())["sha256"],
           "股票快照校验值不符")
    catalog(report, stage / "代码覆盖表.csv")


def validate(stage, dbfile=store.DB):
    days = [r["date_et"] for r in read_table(stage / "reports/sessions.csv")]
    ensure(2400 <= len(days) <= 2550 and days == [d for d, _ in sessions(days[0], int(days[-1][:4]))
           if days[0] <= d <= days[-1]], "交易日历不一致")
    expected = {r["symbol"]: r for r in read_table(stage / "reports/index_audit.csv")}
    off_market = {(r["symbol"], r["date_et"]) for r in read_table(stage / "reports/index_non_xnys.csv")}
    additions, replacements = [], set()
    if dbfile.is_file():
        with store.connect(dbfile) as extra:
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
    return result


def replace_checked(stage, target, backup):
    """Pre-copy originals including symlink targets, then rename on the same volume."""
    names = [p.relative_to(stage) for p in stage.rglob("*") if p.is_file()]
    for name in names:
        dst, old = target / name, backup / name
        if dst.exists():
            old.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, old)
            ensure(sha(old) == sha(dst), "备份校验失败 " + str(name))
    changed = []
    try:
        for name in names:
            dst = target / name
            dst.parent.mkdir(exist_ok=True, parents=True)
            (stage / name).replace(dst)
            changed.append(name)
    except BaseException:
        for name in reversed(changed):
            old, dst = backup / name, target / name
            if old.exists():
                shutil.copy2(old, stage / name)
                (stage / name).replace(dst)
            else:
                dst.replace(stage / name)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="备份并替换已验证的基础库")
    args = parser.parse_args()
    with store.writer_lock() as market, store.writer_lock(HOME / "screen.sqlite3") as screen:
        ensure(market and screen, "行情更新或选股正在运行")
        with tempfile.TemporaryDirectory(dir=HISTORY) as tmp:
            stage = Path(tmp)
            prepare(HISTORY, stage)
            result = validate(stage)
            print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            save_json(HISTORY / "preflight.json", result)
            if args.install:
                backup = HISTORY / ("before-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
                backup.mkdir()
                for name in ("sha256.txt",):
                    old = DATA / "reports" / name
                    if old.is_file():
                        (backup / "reports").mkdir(exist_ok=True)
                        shutil.copy2(old, backup / "reports" / name)
                replace_checked(stage, DATA, backup)
                result["backup"] = backup.name
                save_json(HISTORY / "installed.json", result)
                print("安装完成，原文件备份在", backup)


if __name__ == "__main__":
    main()
