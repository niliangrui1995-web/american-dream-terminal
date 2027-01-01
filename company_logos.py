"""Vetted issuer artwork for the personal terminal. No artwork is stored in Git."""
from base64 import b64encode, urlsafe_b64encode
from collections import OrderedDict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit

import requests

import market_cap

MINIMUM = 10_000_000_000
MAX_BYTES = 196_608
STYLES = {"full", "paper", "wide", "dark", "frame", "ink"}
ALLOWED_MIME = {"image/png", "image/x-icon", "image/webp", "image/jpeg", "image/gif"}
OFFICIAL_HOSTS = frozenset("""
www.spacex.com www.anthropic.com www.netskope.com www.gsk.com www.morganstanley.com
about.roblox.com shop.deere.com sustainability.wm.com news.skhynix.com janusreit.com
www.innio.com wise.com ir.fedexfreight.com ir.paypay.ne.jp
investors.madisonair.com www.vylor.com ir.sunbeltrentals.com cdn.prod.website-files.com
d1io3yog0oux5.cloudfront.net d2f6h2rm95zg9t.cloudfront.net
cdn.phenompeople.com churchdwight.com ensigngroup.net ftaiglobal.com gf.com
global.honda images.publicstorage.com ir.kraftheinzcompany.com s23.q4cdn.com tkogrp.com
www.crh.com www.eni.com www.expandenergy.com www.firstenergycorp.com www.hii.com
www.idexx.com www.latticesemi.com www.williams.com
www.cheniere.com www.plains.com
""".split())
REGISTRY = Path(__file__).with_name("company_logos.json")
AGENT = "AmericanDreamTerminal/1.0 (personal research; +https://github.com/niliangrui1995-web/american-dream-terminal)"


def fingerprint(body):
    return urlsafe_b64encode(sha256(body).digest()).decode("ascii").rstrip("=")


@lru_cache(maxsize=1)
def registry():
    try:
        entries = json.loads(REGISTRY.read_text(encoding="utf-8"))
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError):
        # Missing optional branding must never delay a quote or an update.
        return {}


def _eligible(snapshot, batch):
    """A partial current edition cannot borrow missing entries from a previous day."""
    if (batch.get("source") not in ("Nasdaq", "Tencent") or batch.get("version") != snapshot.version
            or batch.get("source") == "Tencent" and batch.get("asOf") != snapshot.asof
            or batch.get("identityRevision") != str(snapshot.issue_stamp)
            or batch.get("day") != snapshot.asof or batch.get("asOf") not in (None, snapshot.asof)
            or not isinstance(batch.get("caps"), dict)):
        return None, {}
    if not batch["caps"] and batch.get("asOf") is None:
        return market_cap.previous_logo_ids(snapshot, batch["day"], MINIMUM)
    return None, {key: None for key, dollars in batch["caps"].items()
                  if type(dollars) is int and dollars >= MINIMUM}


def _artwork(snapshot, batch):
    """Resolve only registered marks tied to the correct listing."""
    previous, eligible = _eligible(snapshot, batch)
    result = {}
    brands = registry()
    for key, prior_sid in eligible.items():
        item = snapshot.items.get(key)
        if (not item or key != item.get("id") or not key.startswith("s:") or not item.get("securityId")
                or item.get("identityIssue") or item.get("last") != batch["day"]
                or prior_sid is not None and prior_sid != item["securityId"]):
            continue
        entry = brands.get(key[2:])
        if (not isinstance(entry, list) or len(entry) != 5 or entry[0] != item["securityId"]
                or not all(isinstance(field, str) for field in entry)):
            continue
        sid, style, src, digest, mime = entry
        if style == "inline" and not (src or digest or mime):
            result[key] = entry
        elif (style in STYLES and mime in ALLOWED_MIME and re.fullmatch(r"[\w-]{43}", digest, re.ASCII)
              and source_url(src)):
            result[key] = entry
    return previous, result


def approved(snapshot, batch):
    return _artwork(snapshot, batch)[1]


def source_url(source):
    # Only values from the reviewed registry are accepted, never a client-supplied URL.
    if re.fullmatch(r"[*!]?[a-z0-9][a-z0-9.-]{1,75}\.[a-z]{2,20}", source) and ".." not in source:
        if source.startswith("!"):
            return "https://icon.horse/icon/" + source[1:] + "/64?fallback=404"
        return "https://logoapi.sh/icon/" + source.lstrip("*") + ("" if source.startswith("*") else ".png?size=128")
    if source.startswith("https://") and len(source) <= 300:
        try:
            origin = urlsplit(source)
            if (origin.netloc in OFFICIAL_HOSTS and not origin.fragment and ".." not in source
                    and re.fullmatch(r"/[A-Za-z0-9./_-]+", origin.path)
                    and (not origin.query or re.fullmatch(r"(?:w|v|width)=[0-9]{1,4}(?:&height=[0-9]{1,4})?",
                                                          origin.query))):
                return source
        except ValueError:
            pass
    return None


def attach(snapshot, batch):
    previous, refs = _artwork(snapshot, batch)
    batch.pop("logos", None)
    batch.pop("logoDay", None)
    if refs:
        # Only expose an opaque version and styling information to the browser.
        batch["logos"] = {key: [sid, style, checksum] for key, (sid, style, _, checksum, _) in refs.items()}
        if previous:
            batch["logoDay"] = previous
    return refs


def fetch(url):
    headers = {"User-Agent": AGENT, "Accept": "image/png,image/x-icon,image/webp,image/*"}
    with requests.get(url, headers=headers, stream=True, timeout=(3, 5), allow_redirects=False) as r:
        if r.status_code != 200:
            return None
        body = bytearray()
        for chunk in r.iter_content(16384):
            if len(body) + len(chunk) > MAX_BYTES:
                return None
            body.extend(chunk)
        return body


class CompanyLogos:
    """Read-only optional disk cache. Network results stay in bounded process memory."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.current = (None, None, {})
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(5)
        self.memory = OrderedDict()

    def install(self, snapshot, batch, revision):
        self.current = (snapshot, revision, attach(snapshot, batch))

    def read(self, snapshot, revision, key, digest):
        owner, stamp, entries = self.current
        if owner is not snapshot or stamp != revision:
            return None
        ref = entries.get(key)
        if not ref or not digest or ref[3] != digest:
            return None
        with self.lock:
            cached = self.memory.get(digest)
            if cached and cached[0] > time.monotonic():
                self.memory.move_to_end(digest)
                return cached[1]
        if not self.slots.acquire(blocking=False):
            return None
        try:
            payload = self._image(ref)
            with self.lock:
                now = time.monotonic()
                # All verified responses for this digest contain the same bitmap.
                # A late reader may fill a miss, but must not restart a live TTL.
                current = self.memory.get(digest)
                if current and current[0] > now and (current[1] is not None or payload is None):
                    return current[1]
                self.memory[digest] = (now + (3600 if payload else 90), payload)
                self.memory.move_to_end(digest)
                if len(self.memory) > 192:
                    self.memory.popitem(last=False)
            return payload
        finally:
            self.slots.release()

    def _image(self, ref):
        _, _, src, digest, mime = ref
        try:
            with (self.directory / digest).open("rb") as f:
                data = f.read(MAX_BYTES + 1)
        except OSError:
            data = None
        if not data or len(data) > MAX_BYTES or fingerprint(data) != digest:
            try:
                data = fetch(source_url(src))
            except (requests.RequestException, ValueError):
                return None
            if not data or len(data) > MAX_BYTES or fingerprint(data) != digest:
                return None
        return {"image": "data:" + mime + ";base64," + b64encode(data).decode("ascii")}
