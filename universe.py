"""Build the exchange reference table and the US broad-market index series."""

from pathlib import Path
import csv
import re
from zipfile import ZipFile
import io
import exchange_calendars as xc
import pandas as pd
import requests

DATA = Path(__file__).resolve().parent / "data"
RAW, TMP, REPORT = (DATA / f for f in ["raw", "normalized", "reports"])
START, END = "2021-12-25", "2026-12-24"
NASDAQ = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
# Match the issue description, never the ticker or the issuer's country.
# Keep the legacy catalogue fallback in web/valuation.js in sync.
US_DEPOSITARY = re.compile(
    r"\bAmerican\s+deposit[oa]ry\b|\bA\.?D\.?[RS]s?\b(?!-)", re.I
)
INDEX = {
    "GSPC": ("SPX", "S&P 500"),
    "DJI": ("DJI", "Dow Jones Industrial Average"),
    "IXIC": ("IXIC", "Nasdaq Composite"),
    "RUA": ("RUA", "Russell 3000"),
    "RUI": ("RUI", "Russell 1000"),
    "RUT": ("RUT", "Russell 2000"),
    "SP600": ("SP600", "S&P SmallCap 600"),
    "MID": ("MID", "S&P MidCap 400"),
}


def security_class(t, name, etf):
    # The source identifies ETFs, but not all remaining instrument classes.
    if etf == "Y":
        return "etf"

    def contains(pattern):
        return re.search(pattern, name, flags=re.I)

    if "$" in t or contains(r"\b(preferred|preference|pfd)\b"):
        return "preferred"
    if (
        t.endswith(".U")
        or contains(r"\bunits?\b.*\b(consist|warrant|right)")
        or contains(r"\bAcquisition.*\bUnits?\b| - Units?$")
    ):
        return "unit"
    if t.endswith(".W") or contains(r"\bwarrants?\b"):
        return "warrant"
    if t.endswith(".R") or contains(r"\brights\b| - Right\b"):
        return "right"
    if contains(r"\b(notes?|bonds?|debentures?|ETNs?|senior debt)\b"):
        return "debt"
    if contains(
        r"\b(common (stock|share|unit)|ordinary|deposit[oa]ry share|deposit[oa]ry receipt|ADR|ADS|capital stock|subordinate voting|beneficial interest|shares of beneficial|registry shares|limited voting shares)\w*\b"
    ):
        return "equity_candidate"
    return "other"


def source_symbol(t):
    if t == "NE.A":
        return "NE-WTA"  # CQS NE.WS.A, tranche 2 warrants
    if "$" in t:
        return t.replace("$", "-P")
    if "." in t:
        base, suffix = t.split(".", 1)
        return base + "-" + {"W": "WT", "U": "UN", "R": "RI"}.get(suffix, suffix)
    return t


def directory():
    p = RAW / "nasdaqtraded.txt"
    if not p.exists():
        r = requests.get(NASDAQ, timeout=45)
        r.raise_for_status()
        p.write_bytes(r.content)
    rows = []
    with p.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter="|"):
            if row["Test Issue"] != "N":
                continue
            t = row["Symbol"]
            name = row["Security Name"].strip()
            rows.append(
                (
                    t,
                    source_symbol(t),
                    security_class(t, name, row["ETF"]),
                    name,
                    row["Listing Exchange"],
                    row["ETF"],
                    row["Nasdaq Traded"],
                )
            )
    frame = pd.DataFrame(
        rows,
        columns=["symbol", "source_symbol", "category", "name", "exchange_code", "etf", "nasdaq_traded"],
    )
    assert len(frame) > 9000 and frame.symbol.is_unique and frame.source_symbol.is_unique
    frame.to_csv(REPORT / "listing.csv", index=False, encoding="utf-8-sig")
    print(frame.groupby("category").size())


def broad_indices():
    sessions = xc.get_calendar("XNYS", start=START, end=END).sessions.tz_localize(None)
    pd.DataFrame({"date_et": sessions}).to_csv(REPORT / "sessions.csv", index=False)
    frames = []
    rejected = []
    with ZipFile(RAW / "extra" / "indices.zip") as z:
        for name, (s, label) in INDEX.items():
            df = pd.read_csv(io.BytesIO(z.read(f"indices/1d/{name}.csv")))
            # These midnight UTC strings are trading date labels.
            df["date_et"] = pd.to_datetime(df.Datetime.str[:10])
            df = df[df.date_et.isin(sessions)].copy()
            df["symbol"] = s
            df.columns = [x.lower() for x in df.columns]
            df = df[["symbol", "date_et", "open", "high", "low", "close"]]
            assert df.date_et.is_unique and not df.isna().any().any(), s
            good = (
                (df.low > 0)
                & (df.low <= df[["open", "close"]].min(axis=1))
                & (df.high >= df[["open", "close"]].max(axis=1))
            )
            rejected.append(df[~good])
            frames.append(df[good])
            print(s, label, good.sum(), df.date_et.max())
    pd.concat(frames).to_csv(TMP / "broad.csv", index=False)
    pd.concat(rejected).to_csv(REPORT / "broad_excluded.csv", index=False)


if __name__ == "__main__":
    for folder in (TMP, REPORT, RAW):
        folder.mkdir(parents=True, exist_ok=True)
    directory()
    broad_indices()
