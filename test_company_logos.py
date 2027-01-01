"""Offline checks for issuer artwork. No external services or production prices."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import company_logos as logos


class CompanyLogoTests(unittest.TestCase):
    def setUp(self):
        self.day = "2026-06-15"
        self.item = dict(id="s:TEST", securityId="today", last=self.day)
        self.snap = SimpleNamespace(asof=self.day, version=4, issue_stamp=42, items={"s:TEST": self.item})
        self.batch = dict(source="Nasdaq", day=self.day, version=4, asOf=self.day,
                          identityRevision="42", caps={"s:TEST": 10_000_000_000})
        self.bitmap = b"example bytes"
        self.tag = logos.fingerprint(self.bitmap)
        self.record = ["today", "paper", "example.com", self.tag, "image/png"]
        self.brands = {"TEST": self.record}

    def test_reviewed_manifest_shape_and_unique_issuer_keys(self):
        manifest = logos.registry()
        self.assertTrue({"NTSK", "SPCX", "ANT", "NVDA"}.issubset(manifest))
        self.assertEqual(len({r[0] for r in manifest.values()}), len(manifest))
        pairs = {}
        for code, (sid, style, src, tag, mime) in manifest.items():
            self.assertRegex(code, r"^[A-Z0-9.]+$")
            self.assertRegex(sid, r"^US-[0-9a-f]{24}$")
            if style == "inline":
                self.assertEqual((src, tag, mime), ("", "", ""))
                continue
            self.assertIn(style, logos.STYLES)
            self.assertIn(mime, logos.ALLOWED_MIME)
            self.assertTrue(logos.source_url(src), code)
            self.assertTrue(re.fullmatch("[A-Za-z0-9_-]{43}", tag))
            self.assertEqual(pairs.setdefault(tag, mime), mime)

    def test_exact_boundary_and_reused_symbol(self):
        with patch.object(logos, "registry", return_value=self.brands):
            expected = {"s:TEST": self.record}
            self.assertEqual(logos.attach(self.snap, self.batch), expected)
            self.assertEqual(self.batch["logos"], {"s:TEST": ["today", "paper", self.tag]})
            for amount in (None, 9_999_999_999, True, "10000000000", 1e10):
                batch = dict(self.batch, caps={"s:TEST": amount})
                self.assertFalse(logos.attach(self.snap, batch))
                self.assertNotIn("logos", batch)
            for key, value in (("source", "other"), ("identityRevision", "41"), ("version", 3),
                               ("day", "2026-06-12"), ("asOf", "2026-06-12")):
                self.assertFalse(logos.approved(self.snap, dict(self.batch, **{key: value})))
            for change in (dict(securityId="former"), dict(identityIssue=True),
                           dict(id="i:TEST"), dict(last="2026-06-12")):
                self.snap.items["s:TEST"] = dict(self.item, **change)
                self.assertFalse(logos.approved(self.snap, self.batch))

    def test_separate_classes_never_borrow_an_eligible_cap(self):
        other = dict(self.item, id="s:TEST.B", securityId="class-b")
        self.snap.items["s:TEST.B"] = other
        self.brands["TEST.B"] = ["class-b", "inline", "", "", ""]
        self.batch["caps"]["s:TEST.B"] = 9_999_999_999
        with patch.object(logos, "registry", return_value=self.brands):
            self.assertEqual(list(logos.attach(self.snap, self.batch)), ["s:TEST"])
            self.batch["caps"]["s:TEST.B"] += 1
            self.assertEqual(len(logos.attach(self.snap, self.batch)), 2)
            self.assertEqual(self.batch["logos"]["s:TEST.B"], ["class-b", "inline", ""])

    def test_only_a_missing_whole_batch_can_keep_prior_issuer_artwork(self):
        fallback = self.enterContext(patch.object(logos.market_cap, "previous_logo_ids",
                                                  return_value=("2026-06-12", {"s:TEST": "today"})))
        self.enterContext(patch.object(logos, "registry", return_value=self.brands))
        batch = dict(self.batch, caps={}, asOf=None)
        self.assertTrue(logos.attach(self.snap, batch))
        self.assertEqual(batch["logoDay"], "2026-06-12")
        self.assertEqual(batch["caps"], {})
        self.assertEqual(batch["logos"]["s:TEST"], ["today", "paper", self.tag])
        for caps in ({"s:OTHER": 20_000_000_000}, {"s:TEST": 9_999_999_999}):
            batch["caps"] = caps
            self.assertFalse(logos.attach(self.snap, batch))
            self.assertNotIn("logoDay", batch)
            self.assertNotIn("logos", batch)
        fallback.assert_called_once()
        fallback.return_value = ("2026-06-12", {"s:TEST": "prior-issuer"})
        batch["caps"] = {}
        self.assertFalse(logos.attach(self.snap, batch))
        self.assertNotIn("logoDay", batch)

    def test_only_reviewed_https_raster_sources(self):
        self.assertEqual(logos.source_url("!example.com"), "https://icon.horse/icon/example.com/64?fallback=404")
        self.assertEqual(logos.source_url("*example.com"), "https://logoapi.sh/icon/example.com")
        for value in ("", "../file", "http://example.com/x", "https://unknown.example/a.png"):
            self.assertIsNone(logos.source_url(value))
        with patch.object(logos, "registry", return_value=self.brands):
            self.record[-1] = "image/svg+xml"
            self.assertFalse(logos.approved(self.snap, self.batch))

    def test_disk_cache_still_requires_the_right_snapshot_and_fingerprint(self):
        with TemporaryDirectory() as tmp, patch.object(logos, "registry", return_value=self.brands), \
                patch.object(logos, "fetch") as download:
            (Path(tmp) / self.tag).write_bytes(self.bitmap)
            cache = logos.CompanyLogos(tmp)
            cache.install(self.snap, self.batch, "r1")
            self.assertIsNone(cache.read(self.snap, "r2", "s:TEST", self.tag))
            self.assertIsNone(cache.read(object(), "r1", "s:TEST", self.tag))
            self.assertIsNone(cache.read(self.snap, "r1", "s:TEST", "older"))
            with patch.object(logos, "fingerprint", wraps=logos.fingerprint) as verify:
                self.assertTrue(cache.read(self.snap, "r1", "s:TEST", self.tag)["image"].startswith("data:image/png;"))
                verify.assert_called_once_with(self.bitmap)
            self.batch["caps"].clear()
            cache.install(self.snap, self.batch, "r2")
            self.assertIsNone(cache.read(self.snap, "r2", "s:TEST", self.tag))
            download.assert_not_called()

    def test_changed_or_unavailable_bitmap_falls_back_and_is_cached_briefly(self):
        with TemporaryDirectory() as tmp, patch.object(logos, "registry", return_value=self.brands):
            (Path(tmp) / self.tag).write_bytes(b"old")
            for result in (b"changed", logos.requests.Timeout(), self.bitmap):
                cache = logos.CompanyLogos(tmp)
                cache.install(self.snap, self.batch, "r1")
                with patch.object(logos, "fetch", side_effect=[result]) as download:
                    for _ in range(2):
                        image = cache.read(self.snap, "r1", "s:TEST", self.tag)
                        self.assertEqual(bool(image), result == self.bitmap)
                    download.assert_called_once_with("https://logoapi.sh/icon/example.com.png?size=128")

    def test_slow_response_does_not_displace_or_extend_an_approved_bitmap(self):
        self.enterContext(patch.object(logos, "registry", return_value=self.brands))
        clock = self.enterContext(patch.object(logos, "time"))

        def scenario(elapsed, success):
            with self.subTest(elapsed=elapsed, success=success), TemporaryDirectory() as tmp, ThreadPoolExecutor(1) as pool:
                cache = logos.CompanyLogos(tmp)
                cache.install(self.snap, self.batch, "r1")
                clock.monotonic.return_value = 100
                started, finish = Event(), Event()

                def download(url):
                    self.assertEqual(url, "https://logoapi.sh/icon/example.com.png?size=128")
                    if not started.is_set():
                        started.set()
                        self.assertTrue(finish.wait(5))
                        if success:
                            return self.bitmap
                        raise logos.requests.Timeout()
                    return self.bitmap if clock.monotonic() == 100 else None

                def read():
                    return cache.read(self.snap, "r1", "s:TEST", self.tag)

                with patch.object(logos, "fetch", side_effect=download) as fetch:
                    first = pool.submit(read)
                    try:
                        self.assertTrue(started.wait(5))
                        good = read()
                        self.assertTrue(good)
                        clock.monotonic.return_value += elapsed
                    finally:
                        finish.set()
                    expected = good if elapsed < 3600 else None
                    self.assertEqual(first.result(), expected)
                    self.assertEqual(read(), expected)
                    self.assertIsNone(cache.read(self.snap, "r2", "s:TEST", self.tag))
                    self.assertEqual(fetch.call_count, 2)
                    clock.monotonic.return_value = 3700
                    self.assertIsNone(read())
                    calls = 3 if expected else 2
                    clock.monotonic.return_value += 89
                    self.assertIsNone(read())
                    self.assertEqual(fetch.call_count, calls)
                    clock.monotonic.return_value += 1
                    self.assertIsNone(read())
                    self.assertEqual(fetch.call_count, calls + 1)

        for elapsed, success in ((2, False), (3600, False), (2, True)):
            scenario(elapsed, success)

    def test_size_limit_and_no_redirects(self):
        with patch.object(logos.requests, "get") as get:
            reply = Mock(status_code=200)
            get.return_value.__enter__.return_value = reply
            reply.iter_content.return_value = iter([b"x" * logos.MAX_BYTES, b"y"])
            self.assertIsNone(logos.fetch("https://example.com/icon"))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            reply.status_code = 302
            self.assertIsNone(logos.fetch("https://example.com/icon"))
