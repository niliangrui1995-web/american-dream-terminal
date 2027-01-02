"""Shared bounded reader for on-demand quotes. No polling or writes to daily bars."""
from collections import OrderedDict
import json
import re
import threading
import time

import requests

MAX_BYTES = 600_000


class MissingQuote(ValueError):
    """Provider has no series for this request."""


def eligible(item):
    return bool(item and item.get("category") in ("equity_candidate", "other")
                and item.get("securityId") and not item.get("identityIssue")
                and re.fullmatch(r"s:[A-Z][A-Z0-9]{0,8}(?:\.[A-Z])?", item.get("id", "")))


def get_json(url, *, agent="Mozilla/5.0", limit=MAX_BYTES):
    headers = {"User-Agent": agent, "Accept": "application/json"}
    with requests.get(url, headers=headers, stream=True, timeout=(3, 6),
                      allow_redirects=False) as response:
        if response.status_code == 404:
            raise MissingQuote("数据源未提供该标的")
        if response.status_code != 200:
            raise ValueError("暂未取得数据源响应")
        buf = bytearray()
        for chunk in response.iter_content(32768):
            if len(buf) + len(chunk) > limit:
                raise ValueError("数据源响应超限")
            buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


class QuoteFeed:
    """A small, per-server cache, isolated by security identity. No background polling."""

    def __init__(self, feeds, fetch, *, failure_ttl=15):
        self.feeds = feeds
        self.fetch = fetch
        self.failure_ttl = failure_ttl
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)
        self.cache = OrderedDict()
        self.pending = set()

    def accepts(self, item, feed):
        return eligible(item)

    def read(self, snapshot, key, feed):
        item = snapshot.items.get(key)
        if feed not in self.feeds or not self.accepts(item, feed) or key != item["id"]:
            return 404, None
        tag = (key, item.get("securityId"), snapshot.version, feed)
        with self.lock:
            saved = self.cache.get(tag)
            if saved and time.monotonic() < saved[0]:
                self.cache.move_to_end(tag)
                return saved[1:]
            if tag in self.pending or not self.slots.acquire(blocking=False):
                return 429, None
            self.pending.add(tag)
        try:
            code, payload = 502, None
            try:
                series = self.fetch(key, feed)
                result = dict(id=key, securityId=tag[1], version=tag[2], feed=feed,
                              received=int(time.time()), series=series)
                payload = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
                code = 200
            except (requests.RequestException, ValueError, KeyError, IndexError, AttributeError, TypeError):
                pass
            lifetime = self.feeds[feed] if code == 200 else self.failure_ttl
            with self.lock:
                self.cache[tag] = (time.monotonic() + lifetime, code, payload)
                self.cache.move_to_end(tag)
                while len(self.cache) > 64:
                    self.cache.popitem(last=False)
            return code, payload
        finally:
            with self.lock:
                self.pending.discard(tag)
                self.slots.release()
