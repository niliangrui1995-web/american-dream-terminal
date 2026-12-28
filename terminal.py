"""Local US daily terminal with an incremental, post-close price feed."""

import argparse
import csv
from functools import lru_cache
import gzip
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import socket
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

import duckdb
import company_logos
import daily_store as store
import intraday
import market_cap
from listing_history import install_boundaries
from price_basis import QuoteBasis, version as basis_version
import security_master as identities
import valuation


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
WEB = ROOT / "web"
HOST = "127.0.0.1"
SERVICE = "us-daily-terminal-v1"
FILES = {
    "s": (DATA / "美股日线.parquet", "zero_volume"),
    "i": (DATA / "指数日线.parquet", "review_close"),
}
EXCHANGES = {
    "Q": "Nasdaq",
    "N": "NYSE",
    "A": "NYSE American",
    "P": "NYSE Arca",
    "Z": "Cboe BZX",
    "F": "TXSE",
}
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
}
JSON = "application/json; charset=utf-8"
LOG = logging.getLogger("terminal")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def compressed(data):
    return gzip.compress(data, compresslevel=3) if len(data) > 1024 else None


class Snapshot:
    """Load the search index once. Use a separate DuckDB connection on each cache miss."""

    def __init__(self, dbfile=store.DB, *, data_dir=None):
        self.dbfile = dbfile
        self.data_dir = data_dir
        self.files = FILES if data_dir is None else {
            k: (data_dir / path.name, flag) for k, (path, flag) in FILES.items()
        }
        root = data_dir or DATA
        with (root / "reports/stocks.csv").open(encoding="utf-8-sig", newline="") as f:
            stocks = {r["symbol"]: r for r in csv.DictReader(f)}
        with (root / "代码覆盖表.csv").open(encoding="utf-8-sig", newline="") as f:
            indices = {r["代码"]: r["证券名称"] for r in csv.DictReader(f) if r["类型"] == "指数"}
        self.items = {}
        self.issue_stamp = identities.stamp(dbfile)
        self.directory_day, self.issues = identities.directory(dbfile)
        self.base_trades = {}
        self.sparks = {}
        self.tails = {}
        self.baseline = {}
        with duckdb.connect(config={"threads": 4}) as db:
            install_boundaries(db)
            identities.install_windows(db, self.issues)
            for prefix, (file, _) in self.files.items():
                records = db.execute(
                    """
                    SELECT symbol, min(date_et), max(date_et), count(*), arg_max(close, date_et, 21),
                           arg_max(date_et, date_et, 2) FILTER (WHERE volume > 0),
                           arg_max(close, date_et, 2) FILTER (WHERE volume > 0),
                           arg_max(open, date_et, 2) FILTER (WHERE volume > 0)
                    FROM read_parquet(?) LEFT JOIN listing_dates USING (symbol)
                    WHERE ? = 'i' OR start_et IS NULL OR date_et>=start_et
                    GROUP BY symbol ORDER BY symbol
                """,
                    [str(file), prefix],
                ).fetchall()
                if not records:
                    raise ValueError(f"缺少日线数据 {file.name}")
                self.baseline[prefix] = max(r[2] for r in records).isoformat()
                for symbol, first, last, count, closes, dates, traded, opened in records:
                    key = f"{prefix}:{symbol}"
                    if prefix == "s":
                        self.base_trades[key] = [(d.isoformat(), c, o) for d, c, o in
                                                 zip(dates or (), traded or (), opened or (), strict=True)][::-1]
                        row = stocks[symbol]
                        name, category = row["name"], row["category"]
                        exchange = EXCHANGES.get(row["exchange_code"], "")
                    else:
                        name, category, exchange = indices[symbol], "index", ""
                    self.sparks[key] = closes[::-1]
                    self.items[key] = dict(
                        id=key,
                        symbol=symbol,
                        name=name,
                        category=category,
                        exchange=exchange,
                        first=first.isoformat(),
                        last=last.isoformat(),
                        count=count,
                        close=closes[0],
                        prev=closes[1] if count > 1 else None,
                    )
        self.original = self.items.copy()
        self.base_closes = self.sparks.copy()
        self.version, updates = store.new_closes(self.dbfile, book=self.issues)
        self._build(updates)

    def refreshed(self):
        if self.issue_stamp != identities.stamp(self.dbfile):
            return Snapshot(self.dbfile, **({"data_dir": self.data_dir} if getattr(self, "data_dir", None) else {}))
        seq, updates = store.new_closes(self.dbfile, self.version, book=self.issues)
        if seq == self.version:
            return self
        if seq < self.version:
            return Snapshot(self.dbfile, data_dir=self.data_dir)
        other = object.__new__(Snapshot)
        other.dbfile, other.version = self.dbfile, seq
        other.files, other.data_dir = self.files, self.data_dir
        other.original, other.base_closes = self.original, self.base_closes
        other.base_trades = self.base_trades
        other.issue_stamp, other.directory_day, other.issues = self.issue_stamp, self.directory_day, self.issues
        other.baseline = self.baseline
        other.items, other.sparks = self.items.copy(), self.sparks.copy()
        other.tails = self.tails.copy()
        other._build(updates)
        return other

    def _build(self, updates):
        additions = store.listings(self.dbfile) if updates.keys() - self.items.keys() else {}
        for key, (added, rows, first) in updates.items():
            if key not in self.items:
                if key in self.issues:
                    issue = self.issues[key]
                    meta = dict(name=issue.name, category=issue.category, exchange_code=issue.exchange_code)
                elif key in additions:
                    meta = additions[key]
                else:
                    continue
                self.items[key] = dict(
                    id=key,
                    symbol=key[2:],
                    name=meta["name"],
                    category=meta["category"],
                    exchange=EXCHANGES.get(meta["exchange_code"], ""),
                    first=first,
                    count=0,
                )
            tail = sorted(self.tails.get(key, []) + rows)[-21:]
            self.tails[key] = tail
            closes = (self.base_closes.get(key, []) + [price for day, price in tail])[-21:]
            self.sparks[key] = closes
            current = self.items[key]
            self.items[key] = dict(
                current,
                first=min(first, current["first"]),
                last=tail[-1][0],
                count=current["count"] + added,
                close=closes[-1],
                prev=closes[-2] if len(closes) > 1 else None,
            )
        identities.identify(self.items, self.issues)
        self.trades = self.base_trades.copy()
        for key, latest in store.traded_closes(self.dbfile, self.version, self.issues).items():
            self.trades[key] = sorted(self.trades.get(key, []) + latest)[-2:]
        self.asof = max(item["last"] for item in self.items.values())
        payload = encode(dict(asof=self.asof, items=list(self.items.values()), version=self.version,
                              marketHours=intraday.schedule(self.asof),
                              directoryDay=self.directory_day, identityRevision=str(self.issue_stamp)))
        self.catalog = payload, compressed(payload)
        self.health = encode(
            dict(service=SERVICE, asof=self.asof, count=len(self.items), version=self.version)
        )
        self.bars = lru_cache(maxsize=64)(self._bars)

    def _bars(self, key):
        prefix, symbol = key.split(":", 1)
        file, flag = self.files[prefix]
        with duckdb.connect(config={"threads": 2}) as db:
            # Only the fixed column name comes from FILES. Symbol is always a query parameter.
            rows = db.execute(
                f"""
                SELECT date_et::VARCHAR, open, high, low, close, volume, source, {flag}
                FROM read_parquet(?) WHERE symbol = ? AND date_et>=?::date ORDER BY date_et
            """,
                [str(file), symbol, self.items[key]["first"]],
            ).fetchall()
        for row in store.read_rows(key, path=self.dbfile, version=self.version, book=self.issues):
            rows.append((*row, prefix == "s" and row[5] == 0))
        if (len(rows) != self.items[key]["count"] or not rows or
                rows[0][0] != self.items[key]["first"] or rows[-1][0] != self.items[key]["last"]
                or any(a[0] >= b[0] for a, b in zip(rows, rows[1:]))):
            raise ValueError("日线与当前证券档案不一致")
        payload = encode(dict(id=key, rows=rows, version=self.version,
                              securityId=self.items[key].get("securityId")))
        return payload, compressed(payload)


class LocalServer(ThreadingHTTPServer):
    # On Windows, SO_REUSEADDR could allow a second listener on the same socket.
    allow_reuse_address = os.name != "nt"

    def __init__(self, port, snapshot, web=WEB):
        from screen_service import ScreenService

        self.snapshot = snapshot
        self.minutes = intraday.MinuteQuotes()
        self.valuations = valuation.Valuations()
        self.logos = company_logos.CompanyLogos((getattr(snapshot, "data_dir", None) or DATA) / "company-logos")
        self.pricing = QuoteBasis((getattr(snapshot, "data_dir", None) or DATA) / "screening")
        self.updater = None
        self.screen = ScreenService(self.pricing.root)
        self.web = web.resolve()
        super().__init__((HOST, port), Handler)
        self.authorities = {f"{host}:{self.server_port}" for host in (HOST, "localhost")}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = SERVICE
    sys_version = ""
    timeout = 20

    def log_message(self, fmt, *args):
        LOG.debug(fmt, *args)

    def respond(self, data, zipped=None, *, kind=JSON, status=200):
        accepted = self.headers.get("Accept-Encoding", "").lower()
        use_gzip = zipped is not None and any(value.strip() == "gzip" for value in accepted.split(","))
        body = zipped if use_gzip else data
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if zipped is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def problem(self, status, message):
        self.respond(encode({"error": message}), status=status)

    def api(self, route, query):
        data = self.server.snapshot
        if route == "/api/health":
            return self.respond(data.health)
        if route == "/api/market-caps":
            if query:
                return self.problem(400, "市值不接受查询参数")
            revision = market_cap.revision(data)
            batch = market_cap.catalog(data)
            self.server.logos.install(data, batch, revision)
            payload = encode(dict(batch, revision=revision))
            return self.respond(payload, compressed(payload))
        if route == "/api/logo":
            if set(query) != {"id", "v"} or any(len(v) != 1 for v in query.values()):
                return self.problem(400, "请选择一只股票和图标版本")
            asset = self.server.logos.read(data, market_cap.revision(data), query["id"][0], query["v"][0])
            if not asset:
                return self.problem(404, "无可核实的公司图标")
            return self.respond(encode(asset))
        if route == "/api/quotes":
            if query:
                return self.problem(400, "报价不接受查询参数")
            payload = encode(self.server.pricing.quotes(data))
            return self.respond(payload, compressed(payload))
        if route in ("/api/screen", "/api/screen/status"):
            if query:
                return self.problem(400, "选股结果不接受查询参数")
            if route.endswith("/status"):
                target = self.server.updater.status().get("day") if self.server.updater else None
                return self.respond(encode(self.server.screen.state(data, target)))
            result = self.server.screen.result
            if not result:
                return self.problem(503, "选股结果尚未生成")
            payload = encode(result)
            return self.respond(payload, compressed(payload))
        if route == "/api/actions":
            if set(query) != {"id"} or len(query["id"]) != 1:
                return self.problem(400, "请选择一个股票代码")
            key = query["id"][0]
            if not key.startswith("s:") or key not in data.items:
                return self.problem(404, "该标的不提供股票复权")
            return self.respond(encode(self.server.pricing.ledger(data, key)))
        if route == "/api/update/status":
            if self.server.updater is None:
                return self.problem(503, "自动更新未启用")
            update = self.server.updater.status()
            state = self.server.screen.state(data, update.get("day"))
            return self.respond(encode(dict(update, version=data.version, screening=state,
                                    identityRevision=str(data.issue_stamp),
                                    capRevision=market_cap.revision(data),
                                    basisRevision=basis_version(self.server.pricing.root))))
        if route == "/api/instruments":
            return self.respond(*data.catalog)
        if route in ("/api/intraday", "/api/valuation"):
            prices = route == "/api/intraday"
            service = self.server.minutes if prices else self.server.valuations
            kind = "分时" if prices else "估值"
            if (set(query) != {"id", "feed"} or any(len(v) != 1 for v in query.values())
                    or query["feed"][0] not in service.feeds):
                return self.problem(400, f"请选择一只股票和{kind}来源")
            status, body = service.read(data, query["id"][0], query["feed"][0])
            if status != 200:
                return self.problem(status, f"暂时没有可核实的{kind}数据")
            return self.respond(body, compressed(body))
        if route not in ("/api/bars", "/api/sparks"):
            return self.problem(404, "接口不存在")
        param = "id" if route == "/api/bars" else "ids"
        if set(query) != {param} or len(query[param]) != 1 or not query[param][0]:
            return self.problem(400, f"请提供一个有效的 {param} 参数")
        ids = query[param][0].split(",")
        if len(ids) > (1 if param == "id" else 256):
            return self.problem(400, "请求代码数量超限")
        if any(key not in data.sparks for key in ids):
            return self.problem(404, "未找到对应的证券或指数")
        if param == "id":
            return self.respond(*data.bars(ids[0]))
        body = encode({key: data.sparks[key] for key in ids})
        return self.respond(body, compressed(body))

    def static(self, path):
        path = "/index.html" if path == "/" else path
        # Avoid directory listings, alternate data streams and symlinks out of web/.
        parts = path[1:].split("/")
        if not path.startswith("/") or any(
            not part
            or part.startswith(".")
            or part.endswith((" ", "."))
            or re.search(r"[\\:\x00-\x1f]", part)
            for part in parts
        ):
            return self.problem(404, "文件不存在")
        target = self.server.web.joinpath(*parts).resolve()
        kind = STATIC_TYPES.get(target.suffix.lower())
        if not kind or not target.is_relative_to(self.server.web) or not target.is_file():
            return self.problem(404, "文件不存在")
        return self.respond(target.read_bytes(), kind=kind)

    def do_GET(self):
        try:
            if self.headers.get("Host", "").lower() not in self.server.authorities:
                return self.problem(403, "仅允许通过本机地址访问")
            url = urlsplit(self.path)
            if url.scheme or url.netloc:
                return self.problem(400, "无效的访问路径")
            path = unquote(url.path)
            if path.startswith("/api/"):
                return self.api(path, parse_qs(url.query, keep_blank_values=True, max_num_fields=8))
            return self.static(path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            return
        except ValueError:
            return self.problem(400, "请求参数格式不正确")
        except Exception:
            LOG.exception("读取本地行情失败")
            self.problem(500, "本地数据读取失败，请检查日线文件并重启终端")

    def do_POST(self):
        self.close_connection = True
        host = self.headers.get("Host", "").lower()
        if (
            host not in self.server.authorities
            or self.headers.get("Origin") != "http://" + host
            or self.headers.get("X-Atlas-Request") != "update"
            or "Transfer-Encoding" in self.headers
            or self.headers.get("Content-Length", "0") != "0"
        ):
            return self.problem(403, "仅允许从本机终端检查更新")
        if self.path == "/api/screen/run":
            # An in-flight daily update already queues a screen on its new snapshot.
            busy = self.server.updater and self.server.updater.status()["running"]
            queued = not busy and self.server.screen.request(self.server.snapshot, force=True)
            return self.respond(encode({"queued": queued}), status=202)
        if self.path != "/api/update/check":
            return self.problem(404, "接口不存在")
        updater = self.server.updater
        if updater is None:
            return self.problem(503, "自动更新未启用")
        return self.respond(encode({"queued": updater.request()}), status=202)

    do_HEAD = do_GET


def already_serving(port):
    connection = HTTPConnection(HOST, port, timeout=1)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1024)).get("service") == SERVICE
    except (OSError, HTTPException, ValueError, AttributeError):
        return False
    finally:
        connection.close()


def open_window(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        LOG.exception("无法打开浏览器")
    LOG.warning("请复制以下地址到浏览器打开 %s", url)


def main(*, desktop=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口范围为 1–65535")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    url = f"http://{HOST}:{args.port}/"
    if already_serving(args.port):
        LOG.info("美股终端已在运行 %s", url)
        if not args.no_browser:
            open_window(url)
        return 0
    if not (WEB / "index.html").is_file():
        LOG.error("找不到界面文件 %s", WEB / "index.html")
        return 1
    try:
        snapshot = Snapshot()
    except Exception:
        LOG.exception("无法加载行情，请检查 data 目录下的日线和代码表。")
        return 1
    try:
        server = LocalServer(args.port, snapshot)
    except OSError:
        if already_serving(args.port):
            if not args.no_browser:
                open_window(url)
            return 0
        LOG.error("无法监听本机端口 %d，请检查端口占用或通过 --port 更换端口。", args.port)
        return 1
    with server:
        from daily_update import DailyUpdater
        from screener import stock_day

        def refresh():
            server.snapshot = server.snapshot.refreshed()
            if server.updater and not server.updater.status()["running"]:
                server.screen.retry(server.snapshot, server.updater.status().get("day"))

        def post_close(batches):
            current = server.snapshot
            # Publish the matching cap batch before the screen takes its input fingerprint.
            market_cap.refresh(current)
            # Do not recalculate yesterday against today's directory if quotes are delayed.
            if server.updater.status()["day"] == stock_day(current):
                server.screen.request(current, batches=batches)

        server.updater = DailyUpdater(snapshot, refresh, after_close=post_close)
        tray = None
        if desktop:
            from tray_windows import Tray

            tray = Tray(
                WEB / "dream.ico", lambda: open_window(url), server.updater.request, server.shutdown
            )
            tray.start()
        LOG.info("美国梦 · 美股终端  %s  本地日线截至 %s。", url, snapshot.asof)
        if not desktop:
            LOG.info("请保留此窗口，按 Ctrl+C 退出。")
        server.updater.start()
        if not args.no_browser:
            threading.Timer(0.1, open_window, args=(url,)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOG.info("美股终端已关闭。")
        finally:
            server.updater.close()
            server.screen.close()
            if tray:
                tray.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
