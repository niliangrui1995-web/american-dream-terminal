"""Import one documented, full historical cross-section, including then-listed former stocks."""
import argparse
from bisect import bisect_left, bisect_right
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import io
import json
import math
from pathlib import Path
import re
from types import SimpleNamespace

from daily_store import DB, ROOT, writer_lock
import screen_pool
from market_sessions import sessions
import point_in_time as history
from screen_data import stocks
import security_master as ids
from universe import security_class

HEADINGS = ["security_id", "symbol", "name", "close", "volume",
            "close_50", "close_120", "close_250", "market_cap_usd", "first_trade_et"]


def number(field, *, integer=False, allow_zero=False):
    if not field:
        return None
    if not re.fullmatch(r"[0-9]{1,18}" + ("" if integer else r"(?:\.[0-9]{1,15})?"), field):
        raise ValueError("字段不是有效的正数")
    value = int(field) if integer else Decimal(field)
    if value == 0 and not allow_zero:
        raise ValueError("价格和有效比较基准必须大于零")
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
            and spec["price_basis"] == "forward_to_day"
            and re.fullmatch(r"https://[^\s?#]+", spec["source_url"])):
        raise ValueError("历史文件、来源、股票池范围或价格口径与清单不符")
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
    same_day = ids.directory(dbfile,key,exact=True)[1]
    known = {} if same_day else {r.sid:r for r in ids.directory(dbfile)[1].values()}
    if same_day:
        listed = {k: dict(id=k, symbol=k[2:], name=r.name, category=ids.trading_category(r))
                  for k, r in same_day.items() if not r.status}
        expected = stocks(SimpleNamespace(items=listed, issues=same_day, directory_day=key), root)
    observed = {}
    samples = {n:{} for n in history.PERIODS}
    endpoints = dict.fromkeys(history.PERIODS, 0)
    pool, quotes, result = {}, {}, []
    for nr, row in enumerate(records, 2):
        sym, sid, name = row["symbol"], row["security_id"], row["name"]
        if (None in row or None in row.values() or not name.strip() or sym in pool or sid in observed
                or not re.fullmatch(r"[A-Z0-9][A-Z0-9.$-]{0,19}", sym)):
            raise ValueError(f"第 {nr} 行证券缺失或重复")
        ticker = "s:"+sym
        issue = same_day.get(ticker) if same_day else known.get(sid)
        if same_day and sym not in expected:
            raise ValueError(f"{sym} 不在当日已确认普通股票池中")
        if issue:
            if (issue.sid != sid or issue.ticker != ticker or key < issue.start
                    or ids.clean(issue.name) != ids.clean(name)):
                raise ValueError(f"{sym} 证券身份或生效日与档案不符")
        elif not re.fullmatch(r"EXT-[A-Za-z0-9._-]{2,80}", sid):
            raise ValueError("未关联的历史证券须使用独立外部标识 EXT-…")
        observed[sid] = sym
        amount = number(row["market_cap_usd"], integer=True, allow_zero=True)
        if amount and amount > screen_pool.MAX_USD:
            raise ValueError(f"{sym} 历史市值超出美元金额范围")
        first = row["first_trade_et"]
        if first and (date.fromisoformat(first).isoformat() != first or first > key or (issue and first < issue.start)):
            raise ValueError(f"{sym} 的上市起始日期不符合证券档案")
        included = screen_pool.meets_cap(amount) and screen_pool.seasoned(first, key)
        c, v = number(row["close"]), number(row["volume"],integer=True,allow_zero=True)
        if bool(c) != bool(v):
            raise ValueError(f"{sym} 收盘价或成交量异常")
        for n in history.PERIODS:
            base = number(row[f"close_{n}"])
            if base:
                if spec["dates"][str(n)] < max(first, issue.start if issue else ""):
                    raise ValueError(f"{sym} 的 {n} 日比较价格早于本次证券生效日")
                if not c:
                    raise ValueError("无当日成交却有跨期比较值")
                endpoints[n] += 1
                if included:
                    samples[n][sym] = c/base
        pool[sym] = dict(id=ticker, symbol=sym, securityId=sid, name=name, first=first,
                         category=ids.trading_category(issue) if issue else security_class(sym, name, "N"))
        if not included:
            continue
        quotes[sym] = dict(asof=key,securityId=sid,time=spec["available_at"],
                           source=spec["source_url"])
        result.append(dict(symbol=sym, securityId=sid, first=first, last=key, volume=v or 0, close=float(c) if c else None,
                           marketCap=amount, status="observed", issues=[]))
    if not result or len(pool) != spec["count"] or min(endpoints.values()) < 2:
        raise ValueError("历史截面条数不符或比较样本不足")
    qualified = stocks(SimpleNamespace(items=pool, issues=same_day, directory_day=key), root)
    if pool.keys() != qualified.keys():
        rejected = "、".join(sorted(pool.keys()-qualified.keys())[:5])
        raise ValueError(f"{rejected} 不符合历史普通股票池要求")
    history.ensure_current(root)
    if same_day:
        if pool.keys() != expected.keys():
            raise ValueError("导入清单与当日交易所已确认普通股票池不一致")
        prior = history.replay(root, key, known_at=int(datetime.now(timezone.utc).timestamp()),
                               minimum=screen_pool.MIN_MARKET_CAP_USD)
        if prior and prior["membershipVerified"] and (
                {r["securityId"]: r["symbol"] for r in result} != {r["sid"]: r["symbol"] for r in prior["rows"]}):
            raise ValueError("导入股票池与同日已验证股票池不一致")
    pool = {r["symbol"]: pool[r["symbol"]] for r in result}
    scores = {n:ranks(values) for n,values in samples.items()}
    for r in result:
        for n in history.PERIODS:
            r["rps"+str(n)]=scores[n].get(r["symbol"])
    policy = dict(capUniverse=True, minMarketCap=screen_pool.MIN_MARKET_CAP_USD,
                  minListingYears=screen_pool.MIN_LISTING_YEARS)
    signature = hashlib.sha256(json.dumps([spec, policy], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    basis = "directory" if same_day else "external"
    # The archive has one-second resolution, so never round a later observation down.
    payload = dict(day=key,generated=math.ceil(stamp.timestamp()),eventsThrough=key,
                   signature=f"import:{basis}:"+signature,rows=result,meta=policy)
    return history.publish(root, SimpleNamespace(directory_day=key if same_day else ""), pool, quotes, payload)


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
