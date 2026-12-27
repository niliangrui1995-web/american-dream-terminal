"""Import one documented, full historical cross-section, including then-listed former stocks."""
import argparse
from bisect import bisect_left, bisect_right
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import io
import json
from pathlib import Path
import re
from types import SimpleNamespace

from daily_store import DB, ROOT, writer_lock
from daily_update import sessions
import point_in_time as history
import security_master as ids

HEADINGS = ["security_id", "symbol", "name", "close", "volume", "float_shares", "total_shares",
            "close_50", "close_120", "close_250"]


def number(field, *, integer=False, allow_zero=False):
    if not field:
        return None
    if not re.fullmatch(r"[0-9]{1,18}" + ("" if integer else r"(?:\.[0-9]{1,15})?"), field):
        raise ValueError("字段不是有效的正数")
    value = int(field) if integer else Decimal(field)
    if value == 0 and not allow_zero:
        raise ValueError("价格、股本和有效比较基准必须大于零")
    return value


def ranks(changes):
    values = sorted(changes.values())
    if len(values) < 2:
        return {}
    result = {}
    for sid, v in changes.items():
        total = bisect_left(values, v) + bisect_right(values, v) - 1
        grade = Decimal(total)*500/(len(values)-1)
        result[sid] = int(grade.to_integral_value(rounding=ROUND_HALF_UP))/10.
    return result


def load(root, source, manifest, *, dbfile=DB):
    data = source.read_bytes()
    spec = json.loads(manifest.read_bytes())
    digest = hashlib.sha256(data).hexdigest()
    if not (digest == spec["sha256"] and spec["universe"] == "us_equities_as_of"
            and spec["price_basis"] == "forward_to_day" and spec["float_unit"] == "shares_as_traded"
            and re.fullmatch(r"https://[^\s?#]+", spec["source_url"])):
        raise ValueError("历史文件、来源、股票池范围或单位与清单不符")
    day = date.fromisoformat(spec["date_et"])
    key = day.isoformat()
    stamp = datetime.fromisoformat(spec["available_at"])
    calendar = {d: end for d, end in sessions((day-timedelta(days=440)).isoformat(), day.year) if d <= key}
    if (key not in calendar or stamp.tzinfo is None or stamp < calendar[key]
            or stamp > datetime.now(timezone.utc)):
        raise ValueError("资料可用时间须有时区且介于当日收盘和现在之间")
    for n in history.PERIODS:
        if spec["dates"][str(n)] != list(calendar)[-n-1]:
            raise ValueError(f"{n} 日比较基准非对应交易日")
    records = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    if records.fieldnames != HEADINGS:
        raise ValueError("证券清单列名或列序不符")
    known = {r.sid:r for r in ids.directory(dbfile)[1].values()}
    same_day = ids.directory(dbfile,key,exact=True)[1]
    observed = {}
    samples = {n:{} for n in history.PERIODS}
    pool, quotes, result = {}, {}, []
    for nr, row in enumerate(records, 2):
        sym, sid, name = row["symbol"], row["security_id"], row["name"]
        if (None in row or None in row.values() or not name.strip() or sym in pool or sid in observed
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9.$-]{0,19}", sym)):
            raise ValueError(f"第 {nr} 行证券缺失或重复")
        ticker = "s:"+sym
        if sid in known:
            issue = known[sid]
            if issue.ticker != ticker or key < issue.start or ids.clean(issue.name) != ids.clean(name):
                raise ValueError(f"{sym} 证券身份或生效日与档案不符")
        elif not re.fullmatch(r"EXT-[A-Za-z0-9._-]{2,80}", sid):
            raise ValueError("未关联的历史证券须使用独立外部标识 EXT-…")
        if ticker in same_day and (same_day[ticker].sid != sid or same_day[ticker].status):
            raise ValueError(f"{sym} 与当日交易所身份记录冲突")
        observed[sid] = sym
        c, v = number(row["close"]), number(row["volume"],integer=True,allow_zero=True)
        shares, total = (number(row[col],integer=True) for col in ("float_shares","total_shares"))
        if (shares and (not total or shares > total)) or bool(c) != bool(v):
            raise ValueError(f"{sym} 股数、收盘价或成交量异常")
        for n in history.PERIODS:
            base = number(row[f"close_{n}"])
            if base:
                if not c:
                    raise ValueError("无当日成交却有跨期比较值")
                samples[n][sym] = c/base
        pool[sym] = dict(id=ticker,securityId=sid,name=name,category="equity_candidate")
        quotes[sym] = dict(asof=key,securityId=sid,shares=shares,total=total,time=spec["available_at"],
                           source=spec["source_url"])
        result.append(dict(symbol=sym, securityId=sid, last=key, volume=v or 0, close=float(c) if c else None,
                           shares=shares if v else None, status="observed", issues=[]))
    if (not result or len(result) != spec["count"] or not all(len(x) > 1 for x in samples.values())):
        raise ValueError("历史截面条数不符或比较样本不足")
    if same_day:
        prior = history.replay(root, key, known_at=int(datetime.now(timezone.utc).timestamp()))
        if prior and observed != {r["sid"]:r["symbol"] for r in prior["rows"]}:
            raise ValueError("导入股票池与同日已验证股票池不一致")
        if any("s:" + s not in same_day for s in pool):
            raise ValueError("导入清单包含当日交易所目录外的代码")
    scores = {n:ranks(values) for n,values in samples.items()}
    for r in result:
        for n in history.PERIODS:
            r["rps"+str(n)]=scores[n].get(r["symbol"])
    signature = hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    payload = dict(day=key,generated=int(stamp.timestamp()),eventsThrough=key,
                   signature="import:"+signature,rows=result)
    return history.publish(root, SimpleNamespace(directory_day=key), pool, quotes, payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv",type=Path)
    parser.add_argument("manifest",type=Path)
    args = parser.parse_args()
    home = ROOT/"data"/"screening"
    with writer_lock(home/"screen.sqlite3") as acquired:
        if not acquired:
            raise SystemExit("选股正在写入，请稍后再试")
        print(load(home,args.csv,args.manifest))
