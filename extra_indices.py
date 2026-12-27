r"""US equity index daily OHLC. Keep only complete bars checked against FRED.

Run from this project with .venv\Scripts\python.exe extra_indices.py.
No ETFs, no volume substitution, no synthetic returns, no intraday data.
"""

import csv
import io
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


DATA = Path(__file__).resolve().parent / "data"
START, END = "2021-12-25", "2026-12-24"
FRED = {"NDX": "NASDAQ100", "NBI": "NASDAQNBI", "SOX": "NASDAQSOX", "DJTA": "DJTA", "DJUA": "DJUA"}
TICKER = {"SOX": "SOX", "DJTA": "DJT", "DJUA": "DJU"}
FIELDS = ["symbol", "date_et", "open", "high", "low", "close", "source"]
CENT = Decimal("0.01")


def number(x):
    n = Decimal(str(x).replace(",", ""))
    if not n.is_finite() or n <= 0:
        raise ValueError(f"Invalid price {x!r}")
    return n


class Daily:
    def __init__(self):
        self.session = requests.Session()
        self.session.mount(
            "https://",
            HTTPAdapter(
                max_retries=Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
            ),
        )
        self.urls = []
        self.issues = []
        self.stats = []
        self.accepted = {}
        self.symbol = ""
        self.reference = {}

    def get(self, source, url):
        time.sleep(0.22)
        r = self.session.get(url, timeout=(10, 25))
        r.raise_for_status()
        self.urls.append([self.symbol, source, r.url])
        return r

    def closes(self):
        series = FRED[self.symbol]
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
        rows = csv.DictReader(io.StringIO(self.get("fred", url).content.decode("utf-8-sig")))
        return {
            r["observation_date"]: number(r[series])
            for r in rows
            if START <= r["observation_date"] <= END and r[series] not in ("", ".")
        }

    def consider(self, source, day, values):
        if not START <= day <= END:
            return
        date.fromisoformat(day)
        ref = self.reference.get(day)
        key = self.symbol, day
        if key in self.accepted:
            return
        try:
            o, h, l, c = map(number, values)
        except (ValueError, ArithmeticError):
            problem = "invalid_price"
        else:
            if ref is None:
                problem = "no_reference_close"
            elif not l <= min(o, c) <= max(o, c) <= h:
                problem = "invalid_ohlc"
            elif abs(c - ref) > CENT:
                problem = "close_diff_gt_0.01"
            else:
                self.accepted[key] = [self.symbol, day, o, h, l, c, source]
                return
        self.issues.append([self.symbol, day, *values, source, ref, problem])

    def tencent(self):
        code = "us" + self.symbol
        for end in ("2023-12-24", "2025-12-24", END):
            url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,,{end},600,qfq"
            item = self.get("tencent", url).json()["data"][code]
            if item["qt"][code][2] != "." + self.symbol:
                raise ValueError(f"Unexpected ticker for {self.symbol}")
            for d, o, c, h, l, *_ in item["day"]:
                self.consider("tencent", d, (o, h, l, c))

    def naver(self):
        # Naver serves up to 60 records per page, newest first.
        code = "." + TICKER[self.symbol]
        for page in range(1, 40):
            url = f"https://api.stock.naver.com/index/{code}/price?pageSize=60&page={page}"
            rows = self.get("naver", url).json()
            if not rows:
                break
            for r in rows:
                if r["worldIndexSymbol"] != code:
                    raise ValueError(f"Unexpected index {r['worldIndexSymbol']}")
                self.consider(
                    "naver",
                    r["localTradedAt"][:10],
                    [r[k + "Price"] for k in ("open", "high", "low", "close")],
                )
            if len(rows) < 60 or rows[-1]["localTradedAt"][:10] <= START:
                break

    def cnyes(self):
        # Daily labels are UTC midnight of the session date. This endpoint
        # takes the latest timestamp first. Don't shift labels to prior ET dates.
        code = TICKER[self.symbol]
        begin = int(datetime.fromisoformat(START).replace(tzinfo=timezone.utc).timestamp())
        finish = int(datetime.fromisoformat(END).replace(tzinfo=timezone.utc).timestamp()) + 86399
        url = (
            "https://ws.api.cnyes.com/ws/api/v1/charting/history?"
            f"resolution=D&symbol=GI:{code}&from={finish}&to={begin}"
        )
        data = self.get("cnyes", url).json()["data"]
        for t, o, h, l, c in zip(*(data[k] for k in "tohlc"), strict=True):
            d = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
            self.consider("cnyes", d, (o, h, l, c))

    def run(self):
        for self.symbol in FRED:
            self.reference = self.closes()
            if len(self.reference) != 1255 or max(self.reference) != END:
                raise ValueError(f"Unexpected number of FRED dates for {self.symbol}")
            if self.symbol in ("NDX", "NBI"):
                self.tencent()
            else:
                if self.symbol in ("SOX", "DJTA"):
                    self.naver()
                self.cnyes()
            kept = {d for s, d in self.accepted if self.symbol == s}
            for d in sorted(self.reference.keys() - kept):
                self.issues.append(
                    [self.symbol, d, "", "", "", "", "", self.reference[d], "no_verified_bar"]
                )
            if not kept:
                raise ValueError(f"No verified data for {self.symbol}")
            summary = [
                self.symbol,
                FRED[self.symbol],
                len(self.reference),
                len(kept),
                len(self.reference) - len(kept),
                min(kept),
                max(kept),
            ]
            print(summary, flush=True)
            self.stats.append(summary)
        write("reports/extra_indices_sources.csv", ["symbol", "source", "url"], self.urls)
        write("reports/extra_indices_checks.csv", FIELDS + ["fred_close", "issue"], self.issues)
        write(
            "reports/extra_indices_counts.csv",
            [
                "symbol",
                "fred_series",
                "fred_days",
                "accepted",
                "days_without_verified_ohlc",
                "first_et",
                "last_et",
            ],
            self.stats,
        )
        write("normalized/extra_indices.csv", FIELDS, sorted(self.accepted.values()))


def write(filename, headers, rows):
    path = DATA / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(headers)
        out.writerows(rows)


if __name__ == "__main__":
    Daily().run()
