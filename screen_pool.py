"""Eligibility on the US trading date, before any returns or formulas."""
from datetime import date


MIN_MARKET_CAP_USD = 5_000_000_000
MAX_USD = 2**53 - 1
MIN_LISTING_YEARS = 1


def meets_cap(amount):
    return type(amount) is int and MIN_MARKET_CAP_USD <= amount <= MAX_USD


def history_start(item):
    """The first observed bar proves a lower bound on age, not an exact IPO date."""
    first = item.get("first")
    boundary = item.get("issueStart") or "0001-01-01"
    if not first or first == "0001-01-01":
        return None
    try:
        start = max(date.fromisoformat(first), date.fromisoformat(boundary))
    except (TypeError, ValueError):
        return None
    return start.isoformat()


def seasoned(start, day, years=MIN_LISTING_YEARS):
    """Include the anniversary. February 29 reaches its anniversary on February 28."""
    if not start:
        return False
    try:
        first = date.fromisoformat(start)
        close = date.fromisoformat(day)
        try:
            anniversary = first.replace(year=first.year + years)
        except ValueError:
            if (first.month, first.day) != (2, 29):
                return False
            anniversary = first.replace(year=first.year + years, day=28)
        return first > date.min and anniversary <= close
    except (ValueError, TypeError, OverflowError):
        return False


def eligible(item, amount, day):
    return meets_cap(amount) and seasoned(history_start(item), day)
