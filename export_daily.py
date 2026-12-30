"""ZIP with one CSV per instrument, plus a compact Chinese coverage table."""

import csv
import hashlib
import json
from itertools import groupby
from pathlib import Path
import re
import tempfile
import zipfile
from market_paths import require_ready
from universe import DATA, REPORT, INDEX as INDEX_NAMES
import duckdb
import numpy as np

STOCK = DATA / "美股日线.parquet"
INDEX = DATA / "指数日线.parquet"
CAT = {
    "equity_candidate": "普通股、存托股等（名称初筛）",
    "preferred": "优先股类",
    "unit": "单位证券",
    "warrant": "权证",
    "right": "权利",
    "other": "其他非 ETF",
    "debt": "债券类",
    "index": "指数",
}
ST = {
    "missing": "无可用日线",
    "all_sessions": "覆盖全部交易日",
    "starts_later": "起始较晚",
    "gaps": "区间内有缺日",
    "ends_early": "未到末日",
}


def catalog(report=REPORT, destination=DATA / "代码覆盖表.csv", *, raw=None):
    from init_data import INDEX as STARTER_NAMES

    if raw is None:
        raw = report.parent / "raw"
    labels = dict(STARTER_NAMES)
    # A restore target may have its coverage table but no raw Cboe directory.
    # Recover index labels only. Never inherit a stock name by ticker.
    previous = raw.parent / "代码覆盖表.csv"
    if previous.is_file():
        with previous.open(encoding="utf-8-sig", newline="") as f:
            labels.update({r["代码"]: r["证券名称"] for r in csv.DictReader(f)
                           if r.get("类型") == "指数" and r.get("代码") and r.get("证券名称")})
    directory = raw / "index_directory.csv"
    if directory.exists():
        with directory.open(encoding="utf-8-sig") as f:
            labels.update({row["Symbol"]: row["Description"] for row in csv.DictReader(f)
                           if row["Description"]})
    labels.update(dict(INDEX_NAMES.values()))
    labels.update(
        NDX="Nasdaq-100",
        NBI="Nasdaq Biotechnology Index",
        SOX="PHLX Semiconductor Sector Index",
        DJTA="Dow Jones Transportation Average",
        DJUA="Dow Jones Utility Average",
    )
    with (report / "sessions.csv").open(encoding="utf-8-sig") as f:
        sessions = sum(1 for _ in csv.DictReader(f))
    checked, required = {}, {}
    if (report / "index_audit.csv").exists():
        with (report / "index_audit.csv").open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                checked[row["symbol"]] = int(row.get("review_close") or 0)
                required[row["symbol"]] = int(row.get("sqlite_rows") or 0)
    tmp = destination.with_suffix(".part")
    with tmp.open("w", newline="", encoding="utf-8-sig") as out:
        w = csv.writer(out)
        w.writerow(
            [
                "代码",
                "类型",
                "证券名称",
                "首日",
                "末日",
                "日线条数",
                "零成交量条数",
                "交易日缺数（含上市前）",
                "覆盖情况",
                "行情来源",
            ]
        )
        for name in ["indices", "stocks"]:
            with (report / (name + ".csv")).open(encoding="utf-8-sig") as inp:
                for row in csv.DictReader(inp):
                    cat = row.get("category", "index")
                    n = int(row["bars"])
                    gaps = sessions - n
                    dependency = required.get(row["symbol"], 0) if cat == "index" else 0
                    if cat == "index":
                        # The archive contains base files only. Its coverage must
                        # not silently count rows held by the originating SQLite.
                        gaps = int(row["missing_sessions"]) + dependency
                    note = ST.get(row.get("status"), "期间有缺日" if gaps else "覆盖发布期交易日")
                    if dependency:
                        note += f"，其中 {dependency} 日依赖原库增量"
                    if cat != "index" and n and int(row["traded_days"]) == 0:
                        note = "只有零成交量记录"
                    if cat == "index" and checked.get(row["symbol"]):
                        note += "，个别收盘待复核"
                    w.writerow(
                        [
                            row["symbol"],
                            CAT[cat],
                            row.get("name", labels.get(row["symbol"], "")),
                            row["first_day"],
                            row["last_day"],
                            n,
                            row.get("zero_volume", ""),
                            gaps,
                            note,
                            row["source"],
                        ]
                    )
    tmp.replace(destination)
    return sessions


def export_actions(db, archive, folder, stock=STOCK, home=DATA / "screening"):
    """Store the compact chart ledger next to the original daily observations.

    These steps apply to strictly earlier rows of the exported base file.
    Do not attach an incomplete ledger to a more recent base snapshot.
    """
    from corporate_actions import Actions
    from price_basis import checked_plan

    if not (home / "sources/events.json").exists():
        return
    ledger = Actions(home)
    counts = db.execute("SELECT symbol,count(*),max(date_et)::varchar FROM read_parquet(?) "
                        "GROUP BY symbol ORDER BY symbol", [str(stock)]).fetchall()
    through = max(t[2] for t in counts)
    if ledger.through < through:
        raise ValueError("公司行动文件尚未覆盖完整基础行情")
    data = db.execute("""
        SELECT (date_et - DATE '1970-01-01')::INTEGER AS day,open,close,volume
        FROM read_parquet(?) ORDER BY symbol,date_et
    """, [str(stock)]).fetchnumpy()
    lo, hi = int(data["day"].min()), int(data["day"].max())
    dates = np.arange(lo, hi + 1).astype("datetime64[D]").astype(str).astype(object)
    actions, issues = folder / "company_actions.csv", folder / "action_review.csv"
    offset = 0
    with actions.open("w", encoding="utf-8-sig", newline="") as a, issues.open(
            "w", encoding="utf-8-sig", newline="") as b:
        events, notes = csv.writer(a), csv.writer(b)
        events.writerow(["symbol", "event_date", "effective_bar", "type", "price_multiplier",
                         "volume_multiplier", "cash_per_share", "split_price_ratio"])
        notes.writerow(["symbol", "date_et", "level", "reason"])
        for symbol, size, last in counts:
            section = slice(offset, offset+size)
            offset += size
            days = dates[data["day"][section] - lo].tolist()
            if days[-1] != last:
                raise ValueError(f"{symbol} 导出日期不一致")
            plan = checked_plan(ledger, symbol, days, data["open"][section],
                                data["close"][section], data["volume"][section], through)
            for i, p, v, kind, d, value in plan.events:
                events.writerow([symbol, d, days[i], kind, p, v, value if kind == "cash" else None,
                                 value if kind == "split" else None])
            for level, entries in (("review", plan.issues), ("note", plan.warnings)):
                notes.writerows([symbol, day, level, note] for day, note in entries)
    if offset != len(data["day"]):
        raise ValueError("公司行动与基础库行数不符")
    for path in (actions, issues):
        archive.write(path, path.name)
    archive.writestr("action_manifest.json", json.dumps(
        {"baseThrough": through, "events": ledger.info}, ensure_ascii=False, indent=2))
    archive.writestr("复权说明.txt", (
        "stocks 为来源行情，可能已含拆股，不代表逐笔成交原价。zero_volume 为真时不画交易蜡烛。\r\n"
        "company_actions 仅对应本压缩包。按代码，把 effective_bar 严格之前的 OHLC 乘 price_multiplier，"
        "成交股数乘 volume_multiplier，多条取乘积。先在完整历史上复权，再过滤零量和截取日期。\r\n"
        "split_price_ratio 为实际股数变化对应的价格倍率。已包含在源价格中的拆股，应用倍率为 1。"
        "cash_per_share 为折算后的每股美元。segment 为局部口径修正。切勿重复乘算。\r\n"
        "这样得到前复权。后复权价格再除以首行价格累计倍率。成交量仅统一至末日股数单位。\r\n"
        "action_review 记录争议日期及提示。指数没有成交量，_eod 来源只有收盘点位。\r\n"
    ).encode("utf-8-sig"))


def export():
    require_ready(DATA)
    # Older starter installations have no trading calendar or index report.
    # Check before opening any output, including the existing coverage table.
    common = ("symbol", "first_day", "last_day", "bars", "source")
    missing = []
    for name, required in (("sessions.csv", ("date_et",)),
                           ("indices.csv", (*common, "missing_sessions")),
                           ("stocks.csv", (*common, "category", "traded_days", "zero_volume"))):
        path = REPORT / name
        if not path.is_file():
            missing.append(name)
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            fields = csv.DictReader(f).fieldnames or []
        absent = [key for key in required if key not in fields]
        if absent:
            missing.append(f"{name} 缺少字段 {', '.join(absent)}")
    if missing:
        raise ValueError("批量导出需要完整覆盖报表，缺少 " + "、".join(missing)
                         + "。旧版轻量库仍可用 read_daily.py 单股导出，或在独立空目录初始化新版。")
    sessions = catalog()
    span = "十年" if sessions >= 2400 else "五年" if 1200 <= sessions <= 1300 else "历史"
    archive = DATA / (span + "日线_按代码CSV.zip")
    with duckdb.connect() as db, tempfile.TemporaryDirectory(dir=DATA) as directory:
        db.execute("set threads=4")
        db.execute("set memory_limit='1800MB'")
        tmp = Path(directory)
        with zipfile.ZipFile(
            tmp / archive.name, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=5
        ) as z:
            for f, group in ((INDEX, "indices"), (STOCK, "stocks")):
                p = tmp / "rows.csv"
                fields = "*"
                if group == "indices":
                    fields += " REPLACE (" + ",".join(
                        f"if(ends_with(source,'_eod'),NULL,{col}) AS {col}" for col in ("open", "high", "low")
                    ) + ")"
                db.execute(
                    f"copy (select {fields} from read_parquet(?) order by symbol,date_et) to ? (format csv,header true)",
                    [str(f), str(p)],
                )
                total = count = 0
                with p.open("rb") as inp:
                    h = inp.readline()
                    for key, rows in groupby(inp, lambda row: row.split(b",", 1)[0]):
                        t = key.decode("ascii")
                        if not re.fullmatch(r"[A-Z0-9.$-]+", t):
                            raise ValueError(t)
                        lines = list(rows)
                        safe = "_" + t if re.fullmatch(r"(AUX|CON|PRN|NUL|COM\d|LPT\d)(\..*)?", t) else t
                        z.writestr(f"{group}/{safe}.csv", h + b"".join(lines))
                        total += len(lines)
                        count += 1
                expected = db.execute(
                    "select count(*),count(distinct symbol) from read_parquet(?)", [str(f)]
                ).fetchone()
                if (total, count) != expected:
                    raise ValueError(f"{group} 导出行数或代码数与基础行情不一致")
                print(group, count, total, flush=True)
            export_actions(db, z, tmp)
            z.write(DATA / "代码覆盖表.csv", "代码覆盖表.csv")
            for name in ("index_disagreements.csv", "index_gaps.csv", "index_audit.csv"):
                if (REPORT / name).exists():
                    z.write(REPORT / name, name)
        with zipfile.ZipFile(tmp / archive.name) as z:
            bad = z.testzip()
            if bad:
                raise ValueError(f"Corrupt output: {bad}")
            print("CSV verified", len(z.namelist()))
        (tmp / archive.name).replace(archive)
    manifest = REPORT / "sha256.part"
    with manifest.open("w", encoding="utf8") as out:
        for f in [archive, STOCK, INDEX, DATA / "代码覆盖表.csv"]:
            with f.open("rb") as src:
                print(hashlib.file_digest(src, "sha256").hexdigest(), f.name, file=out)
    manifest.replace(REPORT / "sha256.txt")


if __name__ == "__main__":
    export()
