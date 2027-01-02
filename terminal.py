"""Local US daily terminal with an incremental, post-close price feed."""

import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import re
import socket
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

import company_logos
import intraday
import market_cap
import official_moves
from price_basis import QuoteBasis, version as basis_version
from market_paths import DATA, FILES as FILES, ROOT as ROOT, SERVICE, WEB
from market_snapshot import Snapshot, compressed, encode
import valuation

HOST = "127.0.0.1"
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
        location = "(self)" if kind == STATIC_TYPES[".html"] else "()"
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=" + location)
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
        if route == "/api/timezone":
            if query:
                return self.problem(400, "时区查询不接受参数")
            # Loopback carries no location. The client can use the device's
            # own time zone or resolve a user-authorized position locally.
            return self.respond(encode({"timeZone": None}))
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
            asset = self.server.logos.read(data, market_cap.revision(data, allow_cached=True),
                                           query["id"][0], query["v"][0])
            if not asset:
                return self.problem(404, "无可核实的公司图标")
            return self.respond(encode(asset))
        if route == "/api/quotes":
            if query:
                return self.problem(400, "报价不接受查询参数")
            quotes = self.server.pricing.quotes(data)
            if self.server.updater:
                update = self.server.updater.status()
                if not update.get("running"):
                    quotes = official_moves.display(data, self.server.pricing, update, quotes)
            payload = encode(quotes)
            return self.respond(payload, compressed(payload))
        if route in ("/api/screen", "/api/screen/status"):
            if query:
                return self.problem(400, "选股结果不接受查询参数")
            screen = self.server.screen
            if route == "/api/screen":
                result = screen.published_result()
                if not result:
                    return self.problem(503, "选股结果尚未生成")
                payload = encode(result)
                zipped = compressed(payload)
            # Check after serialization, since the market generation, rules or
            # publication can change while a large report is being compressed.
            target = self.server.updater.status().get("day") if self.server.updater else None
            state = screen.state(data, target)
            if route.endswith("/status"):
                return self.respond(encode(state))
            if (state["stale"] or data is not self.server.snapshot or result is not screen.result
                    or state["signature"] != result["signature"]):
                return self.problem(409, "选股结果已过期或正在切换，请查询最新状态")
            return self.respond(payload, zipped)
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
            from daily_update import recheck_absences
            update = self.server.updater.status()
            state = self.server.screen.state(data, update.get("day"))
            if not update.get("running"):
                try:
                    update = recheck_absences(data, update, self.server.screen.root)
                except (OSError, ValueError, AttributeError, RecursionError):
                    return self.problem(503, "收盘凭据暂不可读，无法确认无成交或停牌状态")
            return self.respond(encode(dict(update, version=data.version, screening=state,
                                    identityRevision=str(data.issue_stamp),
                                    priorRevision=getattr(data, "prior_revision", ""),
                                    volumeRevision=getattr(data, "volume_revision", 0),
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
                return self.problem(400, "请选择股票或指数和分时来源" if prices else "请选择一只股票和估值来源")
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
        from screen_inputs import stock_day

        def refresh():
            server.snapshot = server.snapshot.refreshed()
            if server.updater and not server.updater.status()["running"]:
                server.screen.retry(server.snapshot, server.updater.status().get("day"))

        def post_close(batches):
            current = server.snapshot
            market_cap.ensure_backup(current, batches)
            # Do not recalculate yesterday against today's directory if quotes are delayed.
            if server.updater.status()["day"] == stock_day(current):
                server.screen.request(current, batches=batches)

        server.updater = DailyUpdater(snapshot, refresh, after_close=post_close,
                                      prepare_closes=lambda: market_cap.refresh(
                                          server.snapshot, checkpoint=server.updater.checkpoint))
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
