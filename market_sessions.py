"""Trading sessions shared by the updater, bar writer, identity review and screen."""
from datetime import date, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DELAY = timedelta(minutes=30)


@lru_cache(maxsize=8)
def session_hours(first, year):
    import exchange_calendars as xc

    start = date.fromisoformat(first) - timedelta(days=21)
    end = date(year + 1, 2, 1)
    if start > end:
        raise ValueError("请检查电脑时间")
    market = xc.get_calendar("XNYS", start=start.isoformat(), end=end.isoformat())
    return tuple((day.date().isoformat(), opening.to_pydatetime(), closing.to_pydatetime())
                 for day, opening, closing in market.schedule[["open", "close"]].itertuples(name=None))


@lru_cache(maxsize=8)
def sessions(first, year):
    return tuple((day, close) for day, _, close in session_hours(first, year))


@lru_cache(maxsize=8)
def _year_closes(year):
    return dict(sessions(f"{year:04d}-01-01", year))


def session_close(day):
    end = _year_closes(date.fromisoformat(day).year).get(day)
    if end is None:
        raise ValueError(day + " 非美股交易日")
    return end


def calendar(first, now):
    """Use the exchange session close, including early closes, holidays and DST."""
    if not now.tzinfo:
        raise ValueError("时区缺失")
    schedule = sessions(first, now.astimezone(ET).year)
    eligible = {}
    latest = None
    for day, close in schedule:
        if close + DELAY > now:
            return eligible, latest, close + DELAY
        latest = day
        if day >= first:
            eligible[day] = close
    raise ValueError("交易日历范围不足")
