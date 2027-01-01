"""Non-blocking bridge between the post-close update and the local screen."""
from datetime import datetime
import logging
import sqlite3
import threading
import time

import daily_store as store
import point_in_time as history
import screen_publication
from daily_sources import ET, Paused
from screen_data import HOME, market_close, read_json
from screen_inputs import INPUT, fingerprint, stock_day
from screener import execute, has_rejected_events, quote_gaps

LOG = logging.getLogger("screen")
QUOTE_RETRIES = (1800, 5400)


def quote_delay(result, attempts, now):
    """A short, bounded grace period for feeds that lag the closing auction."""
    day = result["day"]
    if attempts >= len(QUOTE_RETRIES) or not quote_gaps(result, day):
        return 0
    close = datetime.fromisoformat(market_close(day)).replace(tzinfo=ET).timestamp()
    delay = QUOTE_RETRIES[attempts]
    return delay if close <= now and now + delay <= close + 6 * 3600 else 0


def quote_retry_due(result, attempts, now):
    """The one-shot job has no monotonic timer between invocations."""
    delay = quote_delay(result, attempts, result["generated"])
    if not delay or now < result["generated"] + delay:
        return False
    close = datetime.fromisoformat(market_close(result["day"])).replace(tzinfo=ET).timestamp()
    return now <= close + 6 * 3600


class ScreenService:
    def __init__(self, root=HOME):
        self.root = root
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.running = False
        self.retry_at = 0
        self.note = self.error = ""
        self.thread = self.pending = None
        self.quote_day, self.quote_attempts = "", 0
        self.result = self.published = None
        self._read_published()
        if self.result and self.result.get("pendingActions"):
            # A restart should neither lose the final check nor poll the
            # manifest again immediately when a recent attempt failed.
            remaining = self.result["generated"] + 1800 - time.time()
            self.retry_at = time.monotonic() + max(0, min(1800, remaining))

    def _read_published(self):
        path = self.root / "latest.json"
        if self.running:
            return
        try:
            if screen_publication.journal(self.root).is_file() or not path.is_file():
                if self.published:
                    self.result = self.published = None
                return
            def tag(file):
                info = file.stat()
                return (info.st_mtime_ns, info.st_size, info.st_ino)

            db = history.path(self.root)
            stamp = (tag(path), tag(db) if db.is_file() else None)
            if stamp != self.published:
                result = read_json(path)
                if not isinstance(result, dict) or not {"day","signature","generated","rows"} <= result.keys():
                    raise ValueError("选股快照无效")
                if result.get("resultDigest") != screen_publication.result_digest(result):
                    raise ValueError("选股快照缺少校验或结果内容不匹配")
                if not result.get("preliminary") and (not screen_publication.verified(result)
                        or not history.archived(self.root, result)):
                    raise ValueError("请重新计算未完成终核的旧版快照")
                self.result, self.published = result, stamp
        except (ValueError, OSError, KeyError, TypeError, AttributeError, sqlite3.Error):
            self.result = self.published = None

    def _signature(self, snapshot):
        source = snapshot.files["s"][0] if hasattr(snapshot, "files") else INPUT
        return fingerprint(snapshot, self.root, source)

    def published_result(self):
        """Refresh the on-disk publication even when a client skips the status request."""
        with self.lock:
            self._read_published()
            if self.running and screen_publication.journal(self.root).is_file():
                return None
            return self.result

    def state(self, snapshot, expected_day=None):
        with self.lock:
            self._read_published()
            result = None if self.running and screen_publication.journal(self.root).is_file() else self.result
            latest = stock_day(snapshot)
            waiting = bool(expected_day and expected_day > latest)
            return dict(running=self.running, note=self.note, error=self.error,
                        ready=result is not None, day=result["day"] if result else None,
                        preliminary=bool(result and result.get("preliminary")),
                        waitingFor=result.get("waitingFor", []) if result else [],
                        step=result.get("step") if result else None,
                        latest=latest, expectedDay=expected_day or latest, waiting=waiting,
                        retryIn=max(0, int(self.retry_at-time.monotonic())) if self.retry_at else None,
                        signature=result["signature"] if result else None, version=snapshot.version,
                        reportVersion=result.get("version") if result else None,
                        generated=result["generated"] if result else None,
                        stale=waiting or not result or result["day"] != latest
                        or result["signature"] != self._signature(snapshot))

    def request(self, snapshot, *, batches=(), force=False):
        with self.lock:
            if self.stop.is_set():
                return False
            if self.running:
                if not force:
                    if self.pending and stock_day(self.pending[0]) == stock_day(snapshot):
                        batches = self.pending[1] + tuple(batches)
                    self.pending = (snapshot, batches)
                return False
            self._read_published()
            unchanged = None
            if not force and self.result and self.result["signature"] == self._signature(snapshot):
                if not has_rejected_events(self.root):
                    return False
                unchanged = self.result
            self.running = True
            if unchanged is None:
                self.retry_at = 0
            self.note, self.error = "正在准备全市场数据", ""
            self.thread = threading.Thread(target=self._work, args=(snapshot, batches, force, unchanged),
                                           name="stock-screen", daemon=True)
            self.thread.start()
            return True

    def retry(self, snapshot, expected_day=None):
        # Called from the existing post-close loop. A delayed manifest must
        # not cause a new download of already committed market bars.
        with self.lock:
            due = (self.retry_at and time.monotonic() >= self.retry_at and not self.running
                   and (not expected_day or stock_day(snapshot) >= expected_day))
        if due:
            self.request(snapshot, force=True)

    def update(self, message):
        with self.lock:
            self.note = message

    def _work(self, snapshot, batches, force, unchanged=None):
        retry_state = {}
        try:
            with store.writer_lock(self.root / "screen.sqlite3") as acquired:
                if not acquired:
                    raise ValueError("另一进程正在计算，稍后重新选股")
                result = execute(snapshot, root=self.root, progress=self.update, stop=self.stop,
                                 source=snapshot.files["s"][0] if hasattr(snapshot,"files") else INPUT,
                                 batches=batches, retry=force, unchanged=unchanged, retry_state=retry_state)
            with self.lock:
                if unchanged is not None and result is unchanged:
                    self.note = "没有新的已核验清单，沿用当前结果"
                    return
                self.result = result
                self.retry_at = 0
                self.note = "计算完成"
                if self.quote_day != result["day"]:
                    self.quote_day, self.quote_attempts = result["day"], 0
                if force and retry_state.get("sent"):
                    self.quote_attempts += 1
                delay = quote_delay(result, self.quote_attempts, time.time())
                if result.get("pendingActions"):
                    delay = 1800
                if delay:
                    self.retry_at = time.monotonic() + delay
            LOG.info("%s 选股核对完成，%s 个标的", result["day"], result["total"])
        except Paused:
            pass
        except Exception as exc:
            LOG.exception("选股更新失败")
            with self.lock:
                self.error = str(exc)[:160] if isinstance(exc, ValueError) else "选股失败，请检查本机数据源"
                self.note = ""
                self.retry_at = time.monotonic() + 1800
        finally:
            with self.lock:
                self.running = False
                pending, self.pending = self.pending, None
            if pending:
                self.request(pending[0], batches=pending[1])

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=4)
