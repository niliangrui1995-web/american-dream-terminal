"""Create the personal daily research dataset. One vendor per symbol, no forward fills."""

from contextlib import chdir
from pathlib import Path
import shutil
import tempfile

import duckdb
from daily_store import writer_lock
from dataset_install import recover, replace_checked
from export_daily import catalog
from listing_history import install_boundaries
from market_paths import INSTALL_MARKER
from universe import DATA, START, END, TMP, REPORT, RAW

STOCK = DATA / "美股日线.parquet"
INDEX = DATA / "指数日线.parquet"
RULE = """isfinite(open) and isfinite(high) and isfinite(low) and isfinite(close)
            and high >= greatest(open,close) and low <= least(open,close)
            and low>0 and isfinite(volume) and volume>=0"""


def output(db, query, dest):
    tmp = dest.with_suffix(".writing")
    fmt = (
        "FORMAT PARQUET,COMPRESSION ZSTD, ROW_GROUP_SIZE 16384"
        if dest.suffix == ".parquet"
        else "FORMAT CSV, HEADER true"
    )
    db.execute(f"COPY ({query}) TO ? ({fmt})", [str(tmp)])
    tmp.replace(dest)


def equities(db, stage):
    report = stage / "reports"
    stock = stage / STOCK.name
    install_boundaries(db)
    db.execute("""create temp table listed as
        select * from read_csv('reports/listing.csv',all_varchar=true) where etf='N'""")
    db.execute("""create temp table ayush as
        select l.symbol, date_et, open,high,low,close,volume,source from
        'normalized/ayush_1d.parquet' a join listed l on a.symbol=l.source_symbol
        semi join sessions using(date_et)""")
    sql_secondary = f"""create temp table secondary as
        with raw as (
         select l.symbol, try_cast(report_date as date) date_et,
           open::double as open, high::double as high, low::double as low, close::double as close,
           volume::double as volume,'defeatbeta' as source
         from 'raw/extra/backup.parquet' b join listed l on b.symbol=l.source_symbol
         where try_cast(report_date as date) between '{START}' and '{END}')
        select * from raw semi join sessions using(date_et) where {RULE}
        qualify count(*) over(partition by symbol,date_et)=1"""
    if (RAW / "extra/backup.parquet").exists():
        db.execute(sql_secondary)
        (stage / "normalized").mkdir()
        output(db, "select * from secondary order by symbol,date_et", stage / "normalized/secondary_1d.parquet")
    else:
        db.execute("""create temp table secondary as from 'normalized/secondary_1d.parquet'""")
    db.execute("""create temp view candidate_inputs as
       select * from ayush union all select * from secondary""")
    if (TMP / "fallback.parquet").exists():
        db.execute("""create or replace temp view candidate_inputs as select * from ayush union all select * from secondary
                   union all select * from 'normalized/fallback.parquet'""")
    # Tickers can be reassigned. Rank vendors only on the current security's trading history.
    db.execute("""create temp view all_bars as
               select b.* from candidate_inputs b left join listing_dates d using(symbol)
               where d.start_et is null or b.date_et >= d.start_et""")
    db.execute("""create temp table excluded as
               select b.*, d.start_et, d.issuer, d.evidence
               from candidate_inputs b join listing_dates d using(symbol)
               where b.date_et < d.start_et""")
    folder = stage / "quarantine"
    folder.mkdir(exist_ok=True)
    output(db, "select * from excluded order by symbol,source,date_et", folder / "pre_listing.parquet")
    output(
        db,
        """select symbol,source,issuer,start_et,min(date_et) as first_excluded,
               max(date_et) as last_excluded,count(*) as excluded_rows,evidence
               from excluded group by all order by symbol,source""",
        report / "identity_exclusions.csv",
    )
    db.execute("""create temp table candidates as
       select symbol,source,count(*) as bars,min(date_et) as first_day,max(date_et) as last_day,
       countif(volume>0) as traded_days
       from all_bars group by symbol,source""")
    output(db, "select * from candidates order by symbol,source", report / "sources.csv")
    db.execute("""create temp table selected as
       select * from candidates
       qualify row_number() over(partition by symbol
           order by traded_days>0 desc, last_day=(select max(date_et) from sessions) desc,
              traded_days desc, bars desc, last_day desc, source='ayush' desc,source)=1""")
    output(
        db,
        """select b.symbol, b.date_et, b.open,b.high,b.low,b.close,b.volume,
              l.category as asset_type,b.source,'unknown' as adjustment, b.volume=0 as zero_volume
              from all_bars b join selected s using(symbol,source)
              join listed l using(symbol) order by b.symbol,b.date_et""",
        stock,
    )
    db.read_parquet(str(stock)).create_view("stocks")
    db.execute("""create temp table coverage as
         with c as (select date_et,row_number() over(order by date_et) as i from sessions)
         select l.symbol, l.category, l.name, l.exchange_code, l.source_symbol,s.source,
          s.first_day,s.last_day,coalesce(s.bars,0) as bars,s.traded_days, s.bars-s.traded_days as zero_volume,
          b.i-a.i+1-s.bars as missing_inside, (select count(*) from sessions)-b.i as missing_tail,
          case when s.symbol is null then 'missing' when s.bars=(select count(*) from sessions)
          then 'all_sessions' when s.last_day<(select max(date_et) from sessions) then 'ends_early'
          when b.i-a.i+1>s.bars then 'gaps' else 'starts_later' end as status
         from listed l left join selected s using(symbol)
          left join c a on a.date_et=s.first_day left join c b on b.date_et=s.last_day""")
    output(db, "select * from coverage order by symbol", report / "stocks.csv")
    output(
        db,
        "select * from coverage where status!='all_sessions' order by status,category,symbol",
        report / "incomplete.csv",
    )
    output(db, "select * from coverage where bars=0 order by category,symbol", report / "missing.csv")
    output(
        db,
        """select a.symbol,a.source,a.first_day,a.last_day,
                  b.source as other_source,b.first_day as other_start,b.last_day as other_end
                  from selected a join candidates b using(symbol)
                  where a.source<>b.source and (a.first_day>b.last_day or b.first_day>a.last_day)
                  order by a.symbol""",
        report / "disjoint.csv",
    )
    if (RAW / "stock_latest.parquet").exists():
        output(
            db,
            """select s.symbol, s.date_et, s.source, s.close, t.close as check_close,
               abs(s.close-t.close) as diff from stocks s join 'raw/stock_latest.parquet' t
               on s.date_et=t.date and s.symbol=t.symbol order by diff desc""",
            report / "price_check.csv",
        )
        print(db.execute("select count(*),max(diff) from read_csv_auto(?)",
                         [str(report / "price_check.csv")]).fetchall())
    print(
        db.sql("""select category,count(*) as universe,countif(bars>0) as covered,
        countif(status='all_sessions') as fully_covered,countif(missing_tail=0) as latest,
        sum(bars) as n from coverage group by 1 order by 1""")
        .fetchdf()
        .to_string(index=False)
    )
    print(db.sql("select status,count(*) as n from coverage group by 1").fetchall())


def indices(db, stage):
    report = stage / "reports"
    index = stage / INDEX.name
    query = """select * from 'normalized/cboe_1d.parquet'
        union all select symbol,date_et,open,high,low,close,NULL::double,'benjaminpo','index','index_level'
        from 'normalized/broad.csv'"""
    if (TMP / "extra_indices.csv").exists():
        query += """ union all select symbol,date_et,open,high,low,close,NULL::double,source,'index','index_level'
                     from 'normalized/extra_indices.csv'"""
    output(
        db,
        """select i.*, coalesce(abs(round(i.close,2)-round(c.value,2))>0.01001,false)
                as review_close from ("""
        + query
        + """) i
                left join 'reports/cboe_levels.csv' c using(symbol,date_et)
                order by i.symbol,i.date_et""",
        index,
    )
    db.read_parquet(str(index)).create_view("indices")
    output(
        db,
        """select symbol,string_agg(distinct source,'+' order by source) as source,min(date_et) as first_day,max(date_et) as last_day,count(*) as bars,
        count(s.date_et) as market_sessions,(select count(*) from sessions)-count(s.date_et) as missing_sessions,
        countif(high=low) as flat_bars from indices i left join sessions s using(date_et)
        group by symbol order by symbol""",
        report / "indices.csv",
    )
    output(
        db,
        """select i.symbol, count(*) as matches, max(abs(i.close-c.value)) as max_abs_diff,
        countif(abs(round(i.close,2)-round(c.value,2))>0.01001) as diff_over_001
        from indices i join 'reports/cboe_levels.csv' c using(symbol,date_et) group by 1""",
        report / "index_crosscheck.csv",
    )
    output(
        db,
        """select i.symbol, i.date_et, i.close as bar_close, c.value as cboe_value
        from indices i join 'reports/cboe_levels.csv' c using(symbol,date_et)
        where abs(round(i.close,2)-round(c.value,2))>0.01001 order by 1,2""",
        report / "index_disagreements.csv",
    )


def verify(db):
    if db.execute("""select count(*) from stocks join listing_dates using(symbol)
                     where date_et<start_et""").fetchone()[0]:
        raise ValueError("股票日线越过证券生效日")
    for t in ["stocks", "indices"]:
        row = db.execute(f"""select count(*), count(distinct symbol),min(date_et),max(date_et),
            count(*) - count(distinct (symbol,date_et)), countif(high<greatest(open,close)
            or low>least(open,close) or low>high or not isfinite(open) or not isfinite(high)
            or not isfinite(low) or not isfinite(close) or open is null or high is null or
            low is null or close is null or date_et is null or symbol is null)
            from {t}""").fetchone()
        print(t, *row)
        if not row[0] or row[-2:] != (0, 0) or str(row[2]) < START or str(row[3]) > END:
            raise ValueError(f"{t} 为空、重复、价格异常或日期超出窗口")
    if db.execute("select count(*) from stocks anti join sessions using(date_et)").fetchone()[0]:
        raise ValueError("股票日线含非交易日")
    if db.execute("select count(*) from indices where volume is not null").fetchone()[0]:
        raise ValueError("指数日线包含成交量")
    if db.execute("select count(*) from stocks where not (" + RULE + ") or volume is null").fetchone()[0]:
        raise ValueError("股票日线价格或成交量异常")
    if db.execute("select count(*) from stocks").fetchone() != db.execute("select sum(bars) from coverage").fetchone():
        raise ValueError("股票日线与覆盖表条数不符")


def main():
    with writer_lock(DATA / "updates/daily.sqlite3") as market, writer_lock(DATA / "screening/screen.sqlite3") as screen:
        if not market or not screen:
            raise ValueError("行情更新或选股正在运行")
        recover(DATA)
        if (DATA / "ten_year/installed.json").exists():
            raise ValueError("已安装十年库，请在独立目录构建五年快照")
        with tempfile.TemporaryDirectory(prefix=".five-year-", dir=DATA) as folder, chdir(DATA):
            stage = Path(folder)
            report = stage / "reports"
            report.mkdir()
            shutil.copy2(REPORT / "sessions.csv", report / "sessions.csv")
            with duckdb.connect(config={"threads": 6, "memory_limit": "5GB"}) as db:
                db.execute("create temp table sessions as select * from read_csv_auto(?)",
                           [str(report / "sessions.csv")])
                equities(db, stage)
                indices(db, stage)
                verify(db)
            catalog(report, stage / "代码覆盖表.csv", raw=RAW)
            backup = Path(tempfile.mkdtemp(prefix=".before-five-year-", dir=DATA))
            try:
                replace_checked(stage, DATA, backup)
            finally:
                # Do not discard the recovery copy if rollback itself failed.
                if not (DATA / INSTALL_MARKER).exists():
                    shutil.rmtree(backup)


if __name__ == "__main__":
    main()
