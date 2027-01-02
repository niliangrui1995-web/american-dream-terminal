"""Run one market update, publish a complete display snapshot, then exit."""
from __future__ import annotations

import argparse
import concurrent.futures
from datetime import datetime, timezone
import gzip
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import re
import secrets
import sys
import time
from urllib.parse import urlsplit
import uuid

import requests

import cloud_blocks as blocks
from cloud_ledger import LedgerCache
import close_preview
import close_review
import company_logos
from corporate_actions import Actions
import cta_review
import daily_store as store
from daily_update import DailyUpdater, calendar, checkpoints, recheck_absences
import gap_reasons
from intraday import schedule as market_hours
import market_cap
import official_moves
from market_paths import DATA, ROOT
from market_sessions import DELAY
from market_snapshot import Snapshot, encode
from point_in_time import archived, checksum as signal_digest
from price_basis import QuoteBasis, version as basis_version
import preview_recheck
import screener
import screen_publication
import screen_pool
from screen_data import event_info, read_closing_archive, read_json, save_json, stocks
from screen_service import ScreenService, quote_retry_due
import volume_review

USER_AGENT = "AmericanDreamTerminal/1.0 (daily sync; +https://github.com/niliangrui1995-web/american-dream-terminal)"
LOG = logging.getLogger("once")


def endpoint(value):
    url = urlsplit(value)
    if (url.scheme != "https" or url.username or url.password or url.netloc != url.hostname
            or url.path not in ("", "/") or url.query or url.fragment or not url.hostname
            or not re.fullmatch(r"[A-Za-z0-9.-]+", url.hostname)):
        raise ValueError("同步地址应为不带端口、路径和凭据的 HTTPS 域名")
    return "https://" + url.hostname


def init_key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(32))
    return blocks.digest(read_key(path).encode())


def read_key(path):
    key = path.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", key):
        raise ValueError("同步密钥格式错误")
    return key


def _missing_blocks(state):
    """A staged digest, even in the right slot, cannot stand in for the active bytes."""
    stored = {(row["slot"], row["digest"]) for row in state.get("inventory") or ()}
    return {slot for slot, checksum in state["active"].items() if (slot, checksum) not in stored}


def verify_readback(remote, expected):
    """Verify the committed manifest, ignoring separately staged blocks and storage stats."""
    if remote.get("revision") != expected["revision"]:
        raise ValueError("远端版本已变化，需重新核对")
    if remote.get("active") != expected["active"] or remote.get("info") != expected["info"]:
        raise ValueError("远端版本号相同，但分块清单或发布信息与预期不符")
    if _missing_blocks(remote):
        raise ValueError("远端版本缺少清单所指的分块，需重新核对")


class Sender:
    def __init__(self, url, key):
        self.host, self.key = endpoint(url), key

    def send(self, path, body, headers=None):
        auth = {"Authorization": "Bearer " + self.key, "User-Agent": USER_AGENT,
                "Content-Type": "application/octet-stream", **(headers or {})}
        for attempt in range(4):
            try:
                with requests.post(self.host + "/bridge/" + path, data=body, headers=auth,
                                   timeout=(12, 65), allow_redirects=False) as r:
                    if r.status_code == 200:
                        return r.json()
                    if r.status_code not in (408, 429, 500, 502, 503, 504) or attempt == 3:
                        raise RuntimeError(f"同步请求失败 HTTP {r.status_code}")
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 3:
                    raise
            time.sleep(2 ** (attempt + 1))
        raise RuntimeError("同步未完成")

    def state(self):
        return self.send("state", b"{}")

    def nasdaq_close(self):
        # Never follow a redirect or automatically repeat a full feed transfer.
        headers = {"Authorization": "Bearer " + self.key, "User-Agent": USER_AGENT,
                   "Content-Type": "application/json"}
        with requests.post(self.host + "/bridge/nasdaq-close", data=b"{}", headers=headers,
                           timeout=(12, 35), allow_redirects=False, stream=True) as reply:
            return market_cap.response_bytes(reply)

    def block(self, slot, data, mark):
        checksum = blocks.digest(data)
        reply = self.send("block", data, {"X-Block": slot, "X-Digest": checksum, "X-History": mark})
        if reply.get("digest") != checksum:
            raise ValueError("存储回执不一致，停止发布")
        return checksum

    def publish(self, state, info, active):
        rev = str(uuid.uuid4())
        data = encode(dict(previous=state["revision"], revision=rev, active=active, info=info))
        if self.send("publish", data).get("revision") != rev:
            raise ValueError("没有收到版本回执")
        verify_readback(self.state(), json.loads(data))
        return rev


def check_screen_pool(snapshot, root, report, caps):
    """Keep the published stock list and its quote-page cap batch in sync, including previews."""
    meta = report["meta"]
    amounts = caps["caps"]
    expected = {sym: amounts[item["id"]] for sym, item in stocks(snapshot, root).items()
                if screen_pool.eligible(item, amounts.get(item["id"]), report["day"])}
    actual = {row["symbol"]: row.get("marketCap") for row in report["rows"]}
    if (meta.get("minMarketCap") != market_cap.MIN_MARKET_CAP_USD
            or len(actual) != report["total"] or actual != expected
            or meta.get("minListingYears") != screen_pool.MIN_LISTING_YEARS
            or not all(map(screen_pool.meets_cap, actual.values()))
            or meta.get("capAsOf") != caps.get("asOf")
            or meta.get("capSource", "Nasdaq") != caps.get("source", "Nasdaq")
            or (not amounts) != ("等待当日市值核验" in report["waitingFor"])):
        raise ValueError("发布的股票池与当日市值批次不一致")


def display(snapshot, pricing, update, screen):
    status = screen.state(snapshot, update["day"])
    report = screen.result
    if (not status["ready"] or status["running"] or status["stale"] or status["error"]
            or not report or status["day"] != update["day"] or report["day"] != update["day"]
            or report["version"] != snapshot.version
            or report["total"] != len(report["rows"])
            or report["eventsThrough"] < report["day"]):
        raise ValueError("选股结果、行情或公司行动未同步，继续保留上一版")
    for row in report["rows"]:
        item = snapshot.items.get("s:" + row["symbol"])
        if not item or not row.get("securityId") or item.get("securityId") != row["securityId"]:
            raise ValueError("选股样本与当前证券身份不一致")
    quotes = pricing.quotes(snapshot)
    caps = market_cap.catalog(snapshot)
    if report.get("meta", {}).get("capUniverse"):
        check_screen_pool(snapshot, screen.root, report, caps)
    logos = company_logos.attach(snapshot, caps)
    if not report.get("preliminary") and not caps.get("caps"):
        raise ValueError("没有已核实的当日市值，保留上一版正式选股结果")
    if not report.get("preliminary") and (not screen_publication.verified(report)
            or getattr(snapshot, "directory_day", "") != report["day"]):
        raise ValueError("当日证券目录或独立终核凭据不完整")
    if any(status.get(field) != report.get(field) for field in
           ("signature", "generated", "step", "preliminary")):
        raise ValueError("发布期间选股批次发生变化")
    caps["revision"] = blocks.digest(encode(caps))[:16]
    identity = str(snapshot.issue_stamp)
    if (quotes["through"] < report["day"] or caps["day"] != report["day"]
            or caps["identityRevision"] != identity
            or quotes["identityRevision"] != identity or quotes["version"] != snapshot.version
            or quotes.get("priorRevision", "") != getattr(snapshot, "prior_revision", "")
            or caps["version"] != snapshot.version or pricing.error):
        raise ValueError("复权或市值数据版本不一致")
    quotes = official_moves.display(snapshot, pricing, update, quotes)
    # Ship long series on demand with the issue's action ledger. Keep the
    # verified result on disk unchanged, including its full digest.
    public = report
    review = report.get("review") or {}
    if review.get("series") or review.get("seriesDigest"):
        # Older snapshots may lack a digest. A stale one must never hide a changed
        # or withdrawn signal from the directory builder.
        review = dict(review)
        series = review.pop("series", None)
        review["seriesDigest"] = signal_digest(series) if series else ""
        public = dict(report, review=review)
    api = {
        "health": snapshot.health,
        "instruments": snapshot.catalog_bytes,
        "quotes": encode(quotes),
        "market-caps": encode(caps),
        "screen": encode(public),
        "sparks": encode({key: snapshot.sparks[key] for key in blocks.TAPE if key in snapshot.sparks}),
    }
    fields = {name: blocks.pack(data) for name, data in api.items()}
    for key, (_, style, src, digest, mime) in logos.items():
        if style != "inline":
            fields["l:" + key] = encode([company_logos.source_url(src), digest, mime])
    block = blocks.frame(fields)
    details = dict(update, version=snapshot.version, identityRevision=identity,
                   priorRevision=getattr(snapshot, "prior_revision", ""),
                   volumeRevision=getattr(snapshot, "volume_revision", 0),
                   capRevision=caps["revision"], basisRevision=quotes["revision"])
    # The edge must detect a missed run without relying on another publication.
    future = [row for row in market_hours(snapshot.asof) if row[0] > snapshot.asof]
    details["deadlines"] = [[day, end + int(DELAY.total_seconds())] for day, _, end in future]
    if not details["deadlines"] or (details.get("next") and details["next"] != details["deadlines"][0][1]):
        raise ValueError("发布日与下一交易日收盘计划不一致")
    info = dict(asof=snapshot.asof, version=snapshot.version, count=len(snapshot.items),
                priorRevision=details["priorRevision"],
                volumeRevision=details["volumeRevision"],
                # A restored directory can retain its mtime while changing the issuer.
                catalogDigest=blocks.digest(api["instruments"]),
                layout=2, ledgerThrough=quotes["through"], liveHours=future,
                hasCaps=bool(caps.get("caps")),
                basis=quotes["revision"], identity=identity, update=details, screen=status)
    if review.get("seriesDigest"):
        info["signalDigest"] = review["seriesDigest"]
    return info, block


def closed_status(snapshot, now, last_success=None):
    """Inspect stored checkpoints without starting an update or writing to the database."""
    updater = DailyUpdater(snapshot, lambda: None)
    first = min(snapshot.baseline.values())
    schedule, day, next_due = calendar(first, now)
    times = checkpoints(first, now, schedule[day], next_due) if day in schedule else ()
    with store.connect(snapshot.dbfile) as db:
        review = close_review.read(db, day) if times else {}
        updater.show(day=day, next=int(next_due.timestamp()),
                     stages=[dict(name=n, at=t) for n, t in zip(close_review.STEPS, times)])
        updater.report(db, day, next_due, now, 0, times, review, schedule=schedule)
        row = db.execute("SELECT checked FROM runs WHERE day=?", (day,)).fetchone()
        # Gap downloads and close reviews run independently. A retry may also
        # confirm an unchanged verdict without touching either database row.
        checks = [row[0] if row else None, review.get("checked")]
        if (isinstance(last_success, dict) and last_success.get("day") == day
                and last_success.get("version") == snapshot.version):
            checks.append(last_success.get("checked"))
        stamp = int(now.timestamp())
        updater.show(checked=max((t for t in checks if type(t) is int and 0 < t <= stamp), default=None))
    return updater.status()


def retry_due(report, status, now, attempts=0):
    """A one-shot process has no in-memory retry timer from the previous run."""
    if not report or report.get("day") != status["day"]:
        return False
    elapsed = now.timestamp() - report["generated"]
    if report.get("pendingActions"):
        return elapsed >= 1800 or status.get("retryIn") == 0
    return quote_retry_due(report, attempts, now.timestamp())


def screen_once(snapshot, day, now, progress, *, batches=(), force=False, offline=False):
    screen = ScreenService(DATA / "screening")
    current = screen.state(snapshot, day)
    previous = screen.result if current["day"] == day else None
    attempts = progress.get("quoteAttempts", 0) if progress.get("day") == day else 0
    retry = not offline and not force and retry_due(previous, current, now, attempts)
    retry_quotes = retry and not previous.get("pendingActions")
    retry_state = {}
    missing = previous and not current["preliminary"] and not archived(screen.root, previous)
    refresh = current["stale"] or not current["ready"] or force or retry or missing
    if refresh or not offline and screener.has_rejected_events(screen.root):
        with store.writer_lock(screen.root / "screen.sqlite3") as acquired:
            if not acquired:
                raise RuntimeError("另一进程正在选股")
            screener.execute(snapshot, root=screen.root, source=snapshot.files["s"][0],
                             online=not offline, batches=tuple(batches),
                             retry=retry_quotes, progress=LOG.info, unchanged=None if refresh else previous,
                             retry_state=retry_state)
            screen = ScreenService(screen.root)
            current = screen.state(snapshot, day)
    if (not current["ready"] or current["day"] != day or current["stale"]
            or current["running"] or current["error"]):
        raise ValueError("未读回本轮有效的选股快照")
    if not current["preliminary"] and not archived(screen.root, screen.result):
        raise ValueError("正式选股历史记录未通过读回核验")
    progress.update(day=day, quoteAttempts=attempts + int(retry_quotes and bool(retry_state.get("sent"))))
    pending = progress.setdefault("pendingReviews", {})
    if current["preliminary"] or current["step"] != 4:
        pending[day] = current["waitingFor"] or ["等待开盘前终核"]
    else:
        pending.pop(day, None)
    return screen


def recover_previous(snapshot, now, progress):
    """Finish the last available session before its dated inputs are superseded."""
    day = screener.stock_day(snapshot)
    schedule, latest, _ = calendar(min(snapshot.baseline.values()), now)
    if not latest or day >= latest:
        return snapshot
    pending = progress.setdefault("pendingReviews", {})
    for missed in schedule:
        if day < missed < latest:
            pending.setdefault(missed, ["缺少当日收盘快照"])
    review = close_review.current(snapshot, day)
    if not review:
        return snapshot
    screen = ScreenService(DATA / "screening")
    result = screen.result or {}
    if (review.get("step") == 4 and result.get("day") == day and result.get("step") == 4
            and not result.get("preliminary") and archived(screen.root, result)):
        pending.pop(day, None)
        return snapshot
    if snapshot.directory_day != day:
        pending[day] = ["缺少当日证券目录"]
        return snapshot
    updater = DailyUpdater(snapshot, lambda: None)
    try:
        updater.finish_previous(day, now)
        snapshot = snapshot.refreshed()
        if screener.stock_day(snapshot) != day or snapshot.directory_day != day:
            raise ValueError("补核期间交易日发生变化")
        market_cap.revalidate_stored(snapshot, day)
        screen_once(snapshot, day, now, progress, force=True)
    except Exception as exc:
        # Keep the gap visible. Never invent an earlier directory from a live feed.
        pending[day] = ["前一交易日终核未完成"]
        LOG.warning("%s 补核未完成 (%s)，继续当日更新", day, type(exc).__name__)
    finally:
        updater.close()
    return snapshot.refreshed()


def update_once(snapshot, now, *, offline=False, cap_source=None):
    """Use exactly the desktop updater and rule engine, without a server or a scheduling loop."""
    if now.utcoffset() is None:
        raise ValueError("更新时刻缺少时区")
    path = DATA / "updates" / "cloud-progress.json"
    progress = read_json(path, {})
    batches = []
    if offline:
        status = closed_status(snapshot, now, progress.get("lastSuccess"))
    else:
        snapshot = recover_previous(snapshot, now, progress)
        save_json(path, progress)

        def reload_catalog():
            nonlocal snapshot
            snapshot = snapshot.refreshed()

        updater = DailyUpdater(snapshot, reload_catalog, after_close=batches.extend,
                               prepare_closes=lambda: market_cap.refresh(
                                   snapshot, secondary=cap_source, checkpoint=updater.checkpoint))
        try:
            if not updater.run(now):
                raise RuntimeError("行情库正在使用，未替换网页结果")
            status = updater.status()
        finally:
            updater.close()
        snapshot = snapshot.refreshed()
        progress.setdefault("pendingReviews", {})[status["day"]] = ["等待当日选股核验"]
        save_json(path, progress)
    if status["day"] != screener.stock_day(snapshot):
        raise ValueError("当日日线未就绪，保留先前已发布的行情")
    if offline and snapshot.directory_day == status["day"]:
        # Cache schemas can change with the Git release. Rebuild from the original
        # dated, verified Nasdaq response before fingerprinting the screen.
        market_cap.revalidate_stored(snapshot, status["day"])
    if not offline:
        market_cap.ensure_backup(snapshot, batches)
    try:
        screen = screen_once(snapshot, status["day"], now, progress, batches=batches, offline=offline)
    except screener.ActionsPending as pending:
        if offline:
            raise
        status = preview_recheck.previous_prices(snapshot, status, now)
        progress["pendingReviews"][status["day"]] = ["等待拆股和分红清单覆盖当日"]
        screen = pending
    else:
        progress["pendingPublish"] = dict(day=status["day"], signature=screen.result["signature"])
    status = recheck_absences(snapshot, status, DATA / "screening")
    status["pendingReviews"] = progress["pendingReviews"]
    save_json(path, progress)
    return snapshot, status, screen


def comparable(info):
    """Ignore transient progress fields, but retain changed verdicts and schedules."""
    if not info:
        return info
    value = info.copy()
    for field, ignored in (("update", ("checked", "requests", "added")), ("screen", ("retryIn",))):
        section = value.get(field)
        if section:
            value[field] = {k: v for k, v in section.items() if k not in ignored}
    review = value.get("update", {}).get("review")
    if review:
        value["update"]["review"] = {k: v for k, v in review.items() if k != "checked"}
    return value


def upload(sender, state, info, jobs, *, parallel=3, validate=None, rebuild_quarters=False, committed=None):
    """Content-identical blocks already staged on the edge need no second upload."""
    inventory = {(v["slot"], v["digest"]): v.get("stamp") for v in state["inventory"]}
    active = {k: v for k, v in state["active"].items()
              if (not rebuild_quarters or not k.startswith("q")) and k != "closing"}
    # A repacked Parquet source changes its fingerprints even for unchanged
    # output bytes. Remember those new marks in the atomically committed metadata.
    marks = dict((state.get("info") or {}).get("historyStamps", {}))
    count, size = 0, 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
        pending = {}

        def collect():
            nonlocal count, size
            finished, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in finished:
                slot, n = pending.pop(future)
                active[slot] = future.result()
                count += 1
                size += n
                if count % 25 == 0:
                    LOG.info("已验证 %d 个分块，%.1f MiB", count, size / 1048576)

        try:
            for slot, payload, stamp in jobs:
                # Freeze caller-owned buffers before computing or queuing their digest.
                if type(payload) is not blocks.Block:
                    payload = blocks.Block(payload)
                checksum = payload.checksum
                marks.pop(slot, None)
                if (slot, checksum) in inventory:
                    active[slot] = checksum
                    if stamp and stamp != inventory[slot, checksum]:
                        marks[slot] = stamp
                    continue
                future = pool.submit(sender.block, slot, payload, stamp)
                pending[future] = (slot, len(payload))
                if len(pending) >= parallel * 2:
                    collect()
            while pending:
                collect()
        except BaseException:
            for future in pending:
                future.cancel()
            raise

    if validate:
        validate()
    info = info.copy()
    if marks:
        info["historyStamps"] = marks
    else:
        info.pop("historyStamps", None)
    if active == state["active"] and comparable(info) == comparable(state["info"]):
        revision = state["revision"]
        verify_readback(sender.state(), state)
    else:
        revision = sender.publish(state, info, active)
    if committed:
        committed(active)
    return dict(revision=revision, blocks=count, bytes=size, day=info["asof"], count=info["count"])


def prior_keys(state):
    overrides = (state.get("info") or {}).get("historyStamps", {})
    history = {v["slot"]: overrides.get(v["slot"], v["stamp"]) for v in state["inventory"]
               if state["active"].get(v["slot"]) == v["digest"]}
    return [history.get(f"h{i}", "") for i in range(blocks.HISTORY_PARTS)]


def _preview_quotes(root, snapshot, day):
    # Read the validated projection without migrating or refreshing the archive.
    quotes = read_closing_archive(root / "closing_quotes" / (day + ".json"))
    return volume_review.confirmed_quotes(snapshot, day, quotes)


def _preview_packet(payload):
    """Every compatibility check edits its own copy of the original packet."""
    return json.loads(gzip.decompress(blocks.extract(payload, "bars")))


def _without_price_checks(payload):
    """Reconstruct the generation that already published per-stock moves and actions."""
    packet = _preview_packet(payload)
    packet.pop("isolatedMoves", None)
    packet.pop("listingChanges", None)
    packet.pop("sessionNotes", None)
    packet.pop("isolatedCloses", None)
    packet.pop("priceMoves", None)
    return packet


def _without_source_moves(packet):
    packet.pop("pendingAdjustments", None)
    packet.pop("sourceMoves", None)
    return packet


def _prior_comparisons(payload):
    """Strip only the additive, display-only evidence introduced after preciseMoves."""
    return _without_source_moves(_without_price_checks(payload))


def _only_display_additions(preview, payload, active, original):
    """Require the entire previous packet and metadata, including its optional groups."""
    summary, previous, _ = original
    if (summary != active or not active.get("digest") or blocks.digest(previous) != active["digest"]
            or blocks.digest(payload) != preview.get("digest")
            or dict(preview, digest=active["digest"]) != active):
        return False
    before = _preview_packet(previous)
    current = _preview_packet(payload)
    for name in ("priceMoves", "isolatedCloses", "pendingAdjustments", "sessionNotes", "listingChanges",
                 "isolatedMoves"):
        old, new = before.get(name, {}), current.get(name, {})
        if not isinstance(old, dict) or not isinstance(new, dict) or old.keys() - new.keys():
            return False
        for key in new.keys() - old.keys():
            del new[key]
        if name not in before:
            current.pop(name, None)
    # Compare bytes, not just numeric equality. Existing prices, dates, field
    # order, volume, identity and any non-display changes must remain intact.
    return blocks.frame({"bars": blocks.pack(encode(current))}) == previous


def _only_restored_chains(preview, payload, active, original):
    """Upgrade only isolated closes reproduced by the strict frozen-volume builder."""
    summary, previous, _ = original
    if (not preview.get("trail") or summary != active or blocks.digest(previous) != active.get("digest")
            or blocks.digest(payload) != preview.get("digest")):
        return False
    before = _preview_packet(previous)
    current = _preview_packet(payload)
    added = current["rows"].keys() - before["rows"].keys()
    if (not added or not added <= before.get("isolatedCloses", {}).keys()
            or dict(active, stocks=active["stocks"] + len(added), digest=preview["digest"]) != preview):
        return False
    # Compare the two packets after removing just these complete chains
    # and the exact same dated prices they had already displayed.
    for key in added:
        row = current["rows"].pop(key)
        if (not key.startswith("s:") or not row[0]
                or encode(before["isolatedCloses"].pop(key)) != encode([row[0], current["day"], row[7], row[9]])):
            return False
        for part in reversed(current["trail"]):
            prior = part["rows"].pop(key, None)
            if not prior or prior[0] != row[0] or prior[7] != row[3]:
                return False
            row = prior
    if "isolatedMoves" in current and "isolatedMoves" not in before:
        # When upgrading across both changes, an independent comparison
        # still needs the identical isolated price in both packets.
        for key, pair in current["isolatedMoves"].items():
            if (not isinstance(pair, list) or len(pair) != 7 or not current.get("trail")
                    or pair[1] != current["trail"][-1]["day"]
                    or encode(before["isolatedCloses"].get(key)) != encode([pair[0], *pair[4:]])):
                return False
        del current["isolatedMoves"]
    if not before["isolatedCloses"]:
        del before["isolatedCloses"]
    for name in ("moves", "preciseMoves", "sourceMoves", "priceMoves", "pendingAdjustments"):
        if name in current:
            for key in added - before.get(name, {}).keys():
                current[name].pop(key, None)
            if not current[name] and name not in before:
                del current[name]
    return encode(current) == encode(before)


def _previous_packet(payload, when_issued):
    """Reproduce a preview from before the per-security price comparison."""
    packet = _prior_comparisons(payload)
    packet.pop("moves", None)
    packet.pop("preciseMoves", None)
    packet.pop("coverage", None)
    if not when_issued:
        for key in cta_review.WI:
            row = packet["rows"].get(key)
            if row and row[-1] == "cta_nyse":
                del packet["rows"][key]
    return blocks.frame({"bars": blocks.pack(encode(packet))})


def _same_original_moves(snapshot, root, preview, active, payload, status):
    """A newer site may enrich diagnostics and add separately proven exact prices.

    The previous set of moves, every original bar, and all timing must reproduce
    the live digest. Never apply this migration to an already enriched packet.
    """
    if preview["stocks"] != active.get("stocks") or blocks.digest(payload) != preview.get("digest"):
        return False
    packet = _preview_packet(payload)

    def matches():
        original = blocks.frame({"bars": blocks.pack(encode(packet))})
        return dict(preview, digest=blocks.digest(original)) == active

    # The earlier independent comparisons required a full bar on both
    # days. A new prior dual-source price may only add entire comparisons.
    pairs = packet.get("isolatedMoves")
    if preview.get("trail") and pairs:
        previous = {key: pair for key, pair in pairs.items()
                    if not (isinstance(pair, list) and len(pair) == 7 and pair[3] == "paired_close")}
        if previous and len(previous) < len(pairs):
            packet["isolatedMoves"] = previous
            if matches():
                return True
            packet["isolatedMoves"] = pairs
    # Reproduce preceding layouts in reverse release order. Keep all old
    # listing annotations, explanations, closes and moves byte-for-byte.
    for name in ("isolatedMoves", "listingChanges", "sessionNotes"):
        if name in packet:
            packet.pop(name)
            if matches():
                return True
    # Try each complete historic layout. Never strip just one of the two
    # fields shipped together or replace an existing isolated closing price.
    packet.pop("isolatedCloses", None)
    packet.pop("priceMoves", None)
    if matches():
        return True
    if "pendingAdjustments" in packet or "sourceMoves" in packet:
        _without_source_moves(packet)
        if matches():
            return True
    if preview.get("trail"):
        return False
    packet.pop("preciseMoves", None)
    groups = {}
    if "coverage" in packet:
        with store.connect(snapshot.dbfile) as db:
            groups = gap_reasons.from_status(db, status, snapshot.issues, root, legacy=True)
            packet["coverage"]["gapReasons"] = groups

    if matches():
        return True
    if "positive" not in groups:
        return False
    # An online update could first learn of a trade after classifying the
    # other gaps. The old refresh appended that group last. Move only its
    # insertion point and still require the complete active digest.
    groups["positive"] = groups.pop("positive")
    return matches()


def _same_cent_preview(snapshot, root, preview, active, payload, status, build):
    """Replay the last cent-only check, preserving every price, receipt and bar."""
    if (dict(preview, digest=active.get("digest")) != active or blocks.digest(payload) != preview.get("digest")):
        return False
    older = status
    if "gapReasons" in status:
        with store.connect(snapshot.dbfile) as db:
            current = gap_reasons.from_status(db, status, snapshot.issues, root)
            if encode(current) != encode(status["gapReasons"]):
                return False
            groups = gap_reasons.from_status(db, status, snapshot.issues, root, legacy_cents=True)
        older = dict(status, gapReasons=groups)
    summary, previous, _ = build(report=older, legacy_cents=True)
    if summary != active or blocks.digest(previous) != active.get("digest"):
        return False
    before = _preview_packet(previous)
    after = _preview_packet(payload)
    if "gapReasons" in status:
        if (encode(before.get("coverage", {}).get("gapReasons")) != encode(older["gapReasons"])
                or encode(after.get("coverage", {}).get("gapReasons")) != encode(current)):
            return False
        before["coverage"]["gapReasons"] = current
    # An unsupported precise comparison can be withdrawn, never replaced with a
    # different price, comparison, or move from an unrelated source.
    old = before.get("preciseMoves", {})
    for key in old.keys() - after.get("preciseMoves", {}).keys():
        del old[key]
    if not old:
        before.pop("preciseMoves", None)
    return blocks.frame({"bars": blocks.pack(encode(before))}) == payload


def publish_preview(sender, snapshot, status, pending, source, now):
    """Keep every official data block and screen frozen until a full run succeeds."""
    root = DATA / "screening"
    basis = basis_version(root)
    state = sender.state()
    if not source or "site" not in state["active"] or "api" not in state["active"]:
        raise ValueError("预览需要现有正式行情及已核实的代码版本")
    before = state["info"]
    replay = pending is None
    book = Actions(root)
    if replay:
        active = before.get("closing")
        if not active or not active.get("digest") or state["active"].get("closing") != active["digest"]:
            raise ValueError("离线重打需要已发布的同日收盘预览")
        day = status["day"]
        pending = screener.ActionsPending(day, book.through, _preview_quotes(root, snapshot, day))
    elif (deadlines := before.get("update", {}).get("deadlines")) and deadlines[0][0] < pending.day:
        # A pass without a new batch can filter obsolete or ambiguous keys
        # in memory without rewriting the archive. Match the offline view.
        # An extra archived record can veto its own row, not the whole day.
        saved = _preview_quotes(root, snapshot, pending.day)
        if any(saved.get(k) != v for k, v in pending.quotes.items()):
            raise ValueError("本轮收盘凭据与存档不一致")
        pending = screener.ActionsPending(pending.day, pending.through, saved)
    def build(*, original_pricing=False, strict_anchor_volume=False, remember_quotes=False,
              pair_supplements=True, legacy_cents=False, report=status):
        return close_preview.build(snapshot, report, pending, before, now, book=book if book.through else None,
                                   original_pricing=original_pricing, strict_anchor_volume=strict_anchor_volume,
                                   remember_quotes=remember_quotes, pair_supplements=pair_supplements,
                                   legacy_cents=legacy_cents)

    preview, payload, review = build(remember_quotes=not replay)
    if (replay and preview != active
            and not _same_original_moves(snapshot, root, preview, active, payload, status)
            # A live packet may already have some adjacent comparisons.
            # Rebuild it with the old inputs and require every existing byte.
            and not (preview.get("trail") and preview["stocks"] == active.get("stocks")
                     and _only_display_additions(preview, payload, active, build(pair_supplements=False)))
            and not (preview.get("trail") and preview["stocks"] != active.get("stocks")
                     and _only_restored_chains(preview, payload, active, build(strict_anchor_volume=True)))
            and not _only_display_additions(preview, payload, active, build(original_pricing=True))
            and not _same_cent_preview(snapshot, root, preview, active, payload, status, build)):
        # Reconstruct the exact old bytes, including the release before the
        # two authenticated when-issued listings entered the preview.
        when_issued = preview["stocks"] == active.get("stocks")
        original, old_packet, _ = close_preview.build(
            snapshot, status, pending, before, now, moves=False, when_issued=when_issued)
        if original != active or _previous_packet(payload, when_issued) != old_packet:
            raise ValueError("无法复现已发布的收盘预览，保留原版")
    info = dict(before, source=source, closing=preview)

    def validate():
        screener.strategies(root, require_private=True)
        if (snapshot.refreshed() is not snapshot or basis_version(root) != basis
                or close_review.current(snapshot, pending.day) != review):
            raise ValueError("预览期间行情、复权或核验结果发生变化")
        if (((replay or preview.get("trail")) and _preview_quotes(root, snapshot, pending.day) != pending.quotes)
                or build()[0] != preview):
            raise ValueError("预览发布期间收盘凭据发生变化，保留原版")

    jobs = [("closing", payload, ""), ("site", blocks.site_block(), "")]
    result = upload(sender, state, info, jobs, validate=validate)
    path = DATA / "updates" / "cloud-progress.json"
    progress = read_json(path, {})
    progress["closing"] = dict(preview, revision=result["revision"])
    save_json(path, progress)
    return dict(result, closing=preview, pendingReviews=status["pendingReviews"])


def publish_once(sender, *, offline=False, deploy_site=False, now=None):
    """Record bounded diagnostics even when no new snapshot can reach the edge."""
    phase = SimpleNamespace(name="strategy")
    try:
        return _publish_once(sender, offline, deploy_site, now, phase)
    except Exception as exc:
        path = DATA / "updates" / "cloud-progress.json"
        try:
            progress = read_json(path, {})
            # An exception's message can include URLs or private filenames.
            failure = dict(at=int(time.time()), stage=phase.name, type=type(exc).__name__)
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                failure["status"] = exc.response.status_code
            progress["lastFailure"] = failure
            save_json(path, progress)
        except (OSError, ValueError, TypeError):
            LOG.warning("无法记录本次云端更新失败状态")
        raise


def _publish_once(sender, offline, deploy_site, now, phase):
    source = os.environ.get("DREAM_SOURCE_SHA")
    if source and not re.fullmatch("[0-9a-f]{40}", source):
        raise ValueError("DREAM_SOURCE_SHA 应为 40 位小写十六进制 Git 提交号")
    now = now or datetime.now(timezone.utc)
    screener.strategies(DATA / "screening", require_private=True)
    # Download, validate and screen even if the edge is temporarily unreachable.
    phase.name = "update-and-screen"
    snapshot = Snapshot()
    if offline and deploy_site:
        through = event_info(DATA / "screening" / "sources").get("through")
        if through and through < screener.stock_day(snapshot):
            phase.name = "rebuild-preview"
            status = closed_status(snapshot, now)
            progress = read_json(DATA / "updates" / "cloud-progress.json", {})
            status["pendingReviews"] = progress.get("pendingReviews", {})
            return publish_preview(sender, snapshot, status, None, source, now)
    snapshot, status, screen = update_once(snapshot, now, offline=offline,
                                           cap_source=None if offline else sender.nasdaq_close)
    if isinstance(screen, screener.ActionsPending):
        if offline or not deploy_site:
            raise screen
        phase.name = "close-preview"
        return publish_preview(sender, snapshot, status, screen, source, now)
    phase.name = "snapshot"
    pricing = QuoteBasis(screen.root)
    info, api = display(snapshot, pricing, status, screen)
    phase.name = "check-remote"
    state = sender.state()
    if not deploy_site and "site" not in state["active"]:
        raise ValueError("首次发布请使用 --deploy-site 同步网页")
    before = state["info"] or {}
    preview = before.get("closing", {})
    if info["asof"] < preview.get("day", "") or info["version"] < preview.get("version", 0):
        raise ValueError("完整行情早于当前收盘预览，保留原版")
    if before.get("asof") == info["asof"] and before.get("screen", {}).get("preliminary") is False \
            and info["screen"]["preliminary"]:
        raise ValueError("同一交易日已有正式结果，保留到新一轮终核完成")
    if (before.get("asof") == info["asof"] and before.get("hasCaps") and not info["hasCaps"]):
        raise ValueError("同一交易日已发布有效市值，暂不以空数据覆盖")
    marks = blocks.history_keys(snapshot)
    missing = _missing_blocks(state)
    if "site" in missing and not deploy_site:
        raise ValueError("远端版本缺少网页分块，请使用 --deploy-site 同步网页")
    # A directory and its quarters must be verified together. Rebuild from
    # source on loss, then upload only exact (slot, digest) misses.
    old = () if any(slot.startswith(("d", "q")) for slot in missing) else prior_keys(state)
    if source:
        info["source"] = source
    info["builder"] = blocks.builder_revision()
    market_fields = ("asof", "version", "count", "identity", "catalogDigest", "basis", "layout",
                     "ledgerThrough", "builder")
    same_market = (all(info[field] == before.get(field) for field in market_fields)
                   and info.get("volumeRevision", 0) == before.get("volumeRevision", 0)
                   and info.get("priorRevision", "") == before.get("priorRevision", "")
                   and marks == old)
    same = same_market and info.get("signalDigest") == before.get("signalDigest")
    cache = None if same else LedgerCache(DATA / "updates" / "cloud-ledgers-v1.gz", info["builder"],
                                         snapshot, pricing.book)
    signals = (screen.result.get("review") or {}).get("series")
    changes = None
    if same_market and not same:
        changes = blocks.signal_changes(snapshot, pricing, marks, cache, signals, state)
        if changes is None:
            # Missing, legacy or inconsistent local proof. Verify from source,
            # even when all the remote history stamps appear unchanged.
            old = ()

    def resources():
        if deploy_site:
            yield "site", blocks.site_block(), ""
        if changes is not None:
            yield from changes
        elif not same:
            yield from blocks.market_blocks(snapshot, pricing, old, marks=marks, cache=cache, signals=signals)
        yield "api", api, ""

    def validate():
        # Wait for every upload before the final read, including the API block.
        screener.strategies(screen.root, require_private=True)
        current = screen.state(snapshot, status["day"])
        if (snapshot.refreshed() is not snapshot or
                basis_version(screen.root) != info["basis"] or
                current["signature"] != info["screen"]["signature"] or current["stale"] or
                current["generated"] != info["screen"]["generated"] or
                (not current["preliminary"] and not archived(screen.root, screen.result)) or
                marks != blocks.history_keys(snapshot)):
            raise ValueError("发布时行情或复权版本发生变化，保留上一版")

    phase.name = "publish"
    result = upload(sender, state, info, resources(), validate=validate,
                    rebuild_quarters=not same and changes is None, committed=cache.save if cache else None)
    phase.name = "readback"
    path = DATA / "updates" / "cloud-progress.json"
    progress = read_json(path, {})
    if progress.get("pendingPublish") == dict(day=status["day"], signature=info["screen"]["signature"]):
        progress.pop("pendingPublish")
        progress["published"] = dict(day=result["day"], revision=result["revision"])
    progress["lastSuccess"] = dict(at=int(time.time()), day=result["day"], next=status.get("next"),
                                   revision=result["revision"], version=snapshot.version,
                                   checked=status.get("checked"))
    progress.pop("closing", None)
    save_json(path, progress)
    result["pendingReviews"] = status.get("pendingReviews", {})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="私人终端的 HTTPS 地址")
    parser.add_argument("--key", type=Path, default=ROOT / "publish.key")
    parser.add_argument("--init-key", action="store_true", help="在当前工作区创建发布密钥，只输出摘要")
    parser.add_argument("--offline", action="store_true", help="只发布现有快照，不拉取外部行情")
    parser.add_argument("--deploy-site", action="store_true", help="同时同步终端网页资源，首次发布时必选")
    args = parser.parse_args()
    if args.init_key:
        print(init_key(args.key))
        return 0
    if not args.url:
        parser.error("请指定 --url")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        sender = Sender(args.url, read_key(args.key))
        with store.writer_lock(DATA / "updates" / "cloud.sqlite3") as locked:
            if not locked:
                raise RuntimeError("另一个云端同步进程正在工作")
            result = publish_once(sender, offline=args.offline, deploy_site=args.deploy_site)
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, RuntimeError, OSError, requests.RequestException) as exc:
        LOG.error("发布未确认，请检查最近发布版本。%s", str(exc)[:180])
        return 1


if __name__ == "__main__":
    sys.exit(main())
