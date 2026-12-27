"""ZIP with one CSV per instrument, plus a compact Chinese coverage table."""

import csv
import hashlib
from itertools import groupby
from pathlib import Path
import re
import tempfile
import zipfile
from build import STOCK, INDEX, DATA, REPORT
from universe import INDEX as INDEX_NAMES
import duckdb

ZIP = DATA / "五年日线_按代码CSV.zip"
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


def catalog():
    from init_data import INDEX as STARTER_NAMES

    labels = dict(STARTER_NAMES)
    directory = DATA / "raw/index_directory.csv"
    if directory.exists():
        with directory.open(encoding="utf-8-sig") as f:
            labels.update({row["Symbol"]: row["Description"] for row in csv.DictReader(f)})
    labels.update(dict(INDEX_NAMES.values()))
    labels.update(
        NDX="Nasdaq-100",
        NBI="Nasdaq Biotechnology Index",
        SOX="PHLX Semiconductor Sector Index",
        DJTA="Dow Jones Transportation Average",
        DJUA="Dow Jones Utility Average",
    )
    with (DATA / "代码覆盖表.csv").open("w", newline="", encoding="utf-8-sig") as out:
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
            with (REPORT / (name + ".csv")).open(encoding="utf-8-sig") as inp:
                for row in csv.DictReader(inp):
                    cat = row.get("category", "index")
                    n = int(row["bars"])
                    gaps = 1255 - int(row.get("market_sessions", n))
                    note = ST.get(row.get("status"), "有缺日" if gaps else "覆盖全部交易日")
                    if cat != "index" and n and int(row["traded_days"]) == 0:
                        note = "只有零成交量记录"
                    if cat == "index" and row["symbol"] in ("RUT", "RUI"):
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


def export():
    catalog()
    with duckdb.connect() as db, tempfile.TemporaryDirectory(dir=DATA) as directory:
        db.execute("set threads=4")
        tmp = Path(directory)
        with zipfile.ZipFile(
            tmp / ZIP.name, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=5
        ) as z:
            for f, group in ((INDEX, "indices"), (STOCK, "stocks")):
                p = tmp / "rows.csv"
                db.execute(
                    "copy (select * from read_parquet(?) order by symbol,date_et) to ? (format csv,header true)",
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
                assert (total, count) == expected
                print(group, count, total, flush=True)
            z.write(DATA / "代码覆盖表.csv", "代码覆盖表.csv")
            z.write(REPORT / "index_disagreements.csv", "index_disagreements.csv")
        with zipfile.ZipFile(tmp / ZIP.name) as z:
            bad = z.testzip()
            if bad:
                raise ValueError(f"Corrupt output: {bad}")
            print("CSV verified", len(z.namelist()))
        (tmp / ZIP.name).replace(ZIP)
    with (REPORT / "sha256.txt").open("w", encoding="utf8") as out:
        for f in [ZIP, STOCK, INDEX, DATA / "代码覆盖表.csv"]:
            with f.open("rb") as src:
                print(hashlib.file_digest(src, "sha256").hexdigest(), f.name, file=out)


if __name__ == "__main__":
    export()
