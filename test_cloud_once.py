"""Offline checks for the daily publisher. All quotes and responses are synthetic."""

import gzip
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
import re
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cloud_blocks as blocks
import cloud_once as once
import market_snapshot
from daily_update import SessionPlan
from market_sessions import session_close
from screen_data import market_close
import security_master as ids


class BlockTests(unittest.TestCase):
    def test_each_preview_check_reads_an_independent_packet(self):
        packet = {"rows": {"s:A": [1, 2]}, "priceMoves": {"s:A": [3]}}
        payload = blocks.frame({"bars": blocks.pack(once.encode(packet))})
        changed = once._without_price_checks(payload)
        self.assertNotIn("priceMoves", changed)
        changed["rows"]["s:A"].pop()
        self.assertEqual(once._preview_packet(payload), packet)
        with self.assertRaises(ValueError):
            once._preview_packet(payload[:-1])

    def test_market_dependencies_invalidate_market_builder_revision(self):
        original = Path.read_bytes
        before = blocks.builder_revision()
        for name in ("intraday.py", "quote_feed.py", "market_sessions.py", "cloud_ledger.py",
                     "price_basis.py", "close_review.py", "daily_sources.py", "market_symbols.py"):
            def changed(p):
                return original(p) + (b"\n# simulated update" if p.name == name else b"")
            with self.subTest(name=name), patch.object(Path, "read_bytes", changed):
                self.assertNotEqual(blocks.builder_revision(), before)

    def test_published_page_loads_all_modules_and_sync_before_the_terminal(self):
        site = blocks.site_block()
        page = gzip.decompress(blocks.extract(site, "index.html")).decode()
        scripts = re.findall(r'<script[^>]+src="([^"]+)"', page)
        for name in ("market-sync.js", "updates.js", "names.js"):
            self.assertLess(scripts.index(name), scripts.index("app.js"))
        self.assertLess(scripts.index("app.js"), scripts.index("review.js"))
        self.assertLess(scripts.index("review.js"), scripts.index("screen.js"))
        self.assertIn('href="review.css"', page)
        self.assertEqual(gzip.decompress(blocks.extract(site, "review.css")),
                         (blocks.WEB / "review.css").read_bytes())
        for name in scripts:
            self.assertEqual(gzip.decompress(blocks.extract(site, name)), (blocks.WEB / name).read_bytes())

    def test_private_labels_are_optional_but_other_assets_are_required(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            labels = "company-names.local.json"
            with self.assertRaises(FileNotFoundError):
                blocks.site_block(folder)
            for name in blocks.SITE:
                if name != labels:
                    (folder / name).write_bytes(b"test")
            blob = blocks.site_block(folder)
            self.assertEqual(json.loads(gzip.decompress(blocks.extract(blob, labels))),
                             dict(format=1, entries={}))
            (folder / labels).write_bytes(b"custom")
            self.assertEqual(gzip.decompress(blocks.extract(blocks.site_block(folder), labels)), b"custom")

    def test_corrupt_index_cannot_read_bytes_before_the_payload(self):
        for fields in ({"k": [-1, 1]}, {"k": [0, 0]}, {"k": [True, 1]}):
            header = json.dumps(fields).encode()
            with self.assertRaises(ValueError):
                blocks.extract(struct.pack(">I", len(header)) + header + b"test", "k")

    def test_frame_is_order_independent_and_lengths_count_bytes(self):
        data = {"名称": "美股".encode(), "a": b"\x00\xff", "b": b"abc"}
        blob = blocks.frame(data)
        self.assertEqual(blob, blocks.frame(dict(reversed(list(data.items())))))
        size, = struct.unpack(">I", blob[:4])
        self.assertEqual(json.loads(blob[4:4 + size]), {"a": [0, 2], "b": [2, 3], "名称": [5, 6]})
        for name, value in data.items():
            self.assertEqual(blocks.extract(blob, name), value)
        with self.assertRaises(ValueError):
            blocks.extract(blob[:-1], "名称")

    def test_frame_limits_include_the_index_and_size_prefix(self):
        data = {"api": b"x" * 32}
        size = len(blocks.frame(data))
        with patch.object(blocks, "BLOCK_LIMIT", size):
            self.assertEqual(len(blocks.frame(data)), size)
            with self.assertRaises(ValueError):
                blocks.frame({"api": b"x" * 33})
        with self.assertRaises(ValueError):
            blocks.frame({"api": b""})
        with self.assertRaises(ValueError):
            blocks.frame({"h" * (128 * 1024): b"x"})

    def test_edge_partitions_and_symbol_boundaries(self):
        # Independent reference values from the JavaScript routing algorithm.
        for key, group in [("s:A", 250), ("s:SPCX", 57), ("s:BRK.B", 72),
                           ("i:SPX", 10), ("i:^GSPC", 236), ("s:" + "A" * 25, 122)]:
            with self.subTest(key=key):
                self.assertEqual(blocks.bucket(key, 256), group)
                self.assertEqual(blocks.bucket(key, 16), group % 16)
        for key in ("s:", "s:" + "A" * 26, "s:a", "x:A", "i:A\n", "s:A/B", "AAPL", "i: A"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                blocks.bucket(key, 256)

    def test_daily_append_keeps_history_and_one_corrected_boundary_rebuilds_one_slot(self):
        # One index in each recent partition. No price files or action ledger needed.
        names = ["i:" + chr(ord("A") + n) for n in range(blocks.RECENT_PARTS)]
        first, latest = "2026-01-05", "2026-01-06"
        rows = {key: [(first, 10, 11, 9, 10.125, 100)] for key in names}
        original = {key: dict(first=first, last=first, count=1) for key in names}
        snapshot = SimpleNamespace(original=original, items=original.copy(), files={}, version=1)
        marks = blocks.history_keys(snapshot)
        key = names[0]
        snapshot.items[key] = dict(first=first, last=latest, count=2)
        extra = (latest, 11, 13, 10, 12.375, 120)

        def base(_snapshot, kind):
            return sorted(rows.items()) if kind == "i" else []

        def build():
            with patch.object(blocks, "_base_rows", side_effect=base), \
                    patch.object(blocks, "_recent_rows", return_value=[(key, [extra])]):
                return {slot: blob for slot, blob, _ in blocks.market_blocks(snapshot, None, marks)}

        self.assertEqual(blocks.history_keys(snapshot), marks)
        after_append = build()
        self.assertFalse(any(slot.startswith("h") for slot in after_append))
        recent = "d" + str(blocks.bucket(key, blocks.RECENT_PARTS))
        tail = json.loads(blocks.extract(after_append[recent], "r:" + key))
        self.assertEqual((tail["base"], tail["segments"]), (1, ["20261"]))
        group = after_append["q20261-" + recent[1:]]
        self.assertEqual(json.loads(blocks.extract(after_append[recent], "@parts")),
                         {"20261": blocks.digest(group)})
        self.assertEqual(json.loads(gzip.decompress(blocks.extract(group, key))), list(extra))
        snapshot.version += 1
        self.assertEqual(build(), after_append)

        old = ("2026-01-02", 8, 10, 7, 9.25, 75)
        rows[key].insert(0, old)
        original[key] = dict(first=old[0], last=first, count=2)
        snapshot.items[key] = dict(first=old[0], last=latest, count=3)
        corrected = build()
        slot = "h" + str(blocks.bucket(key, blocks.HISTORY_PARTS))
        self.assertEqual([s for s in corrected if s.startswith("h")], [slot])
        encoded = gzip.decompress(blocks.extract(corrected[slot], key))
        self.assertEqual(json.loads(b"[" + encoded + b"]"), [list(row) for row in rows[key]])

    def test_duplicate_day_or_incomplete_directory_stops_export(self):
        key, day = "s:SYN", "2026-01-02"
        item = dict(first=day, last=day, count=2)
        snap = SimpleNamespace(items={key: item})
        with patch.object(blocks, "_base_rows", return_value=[]), \
                patch.object(blocks, "_recent_rows", return_value=[(key, [(day,), (day,)])]):
            with self.assertRaises(ValueError):
                list(blocks.histories(snap))
        with patch.object(blocks, "_base_rows", return_value=[]), \
                patch.object(blocks, "_recent_rows", return_value=[]):
            with self.assertRaises(ValueError):
                list(blocks.histories(snap))


class PublisherTests(unittest.TestCase):
    @patch.object(once.requests, "post")
    def test_close_feed_uses_publisher_origin_without_redirects_retries_or_user_input(self, post):
        sender = once.Sender("https://unit.invalid", "unused")
        reply = post.return_value.__enter__.return_value
        reply.status_code = 200
        reply.iter_content.return_value = [b"batch ", b"bytes"]
        self.assertEqual(sender.nasdaq_close(), b"batch bytes")
        self.assertEqual(post.call_args.args, ("https://unit.invalid/bridge/nasdaq-close",))
        options = post.call_args.kwargs
        self.assertFalse(options["allow_redirects"])
        self.assertTrue(options["stream"])
        self.assertEqual(options["data"], b"{}")
        self.assertEqual(options["headers"]["Authorization"], "Bearer unused")
        reply.status_code = 502
        with self.assertRaisesRegex(ValueError, "HTTP 502"):
            sender.nasdaq_close()
        self.assertEqual(post.call_count, 2)

    def setUp(self):
        self.info = dict(asof="2026-01-06", count=2)
        self.content = b"known snapshot"
        self.sha = hashlib.sha256(self.content).hexdigest()
        self.state = dict(revision="old", active={"h0": self.sha}, info=self.info.copy(),
                          inventory=[dict(slot="h0", digest=self.sha, stamp="first")])
        self.sender = Mock()
        self.sender.state.return_value = self.state
        self.sender.publish.return_value = "updated"

    def test_only_a_plain_https_origin_is_accepted(self):
        self.assertEqual(once.endpoint("https://unit.invalid/"), "https://unit.invalid")
        for url in ("", "http://unit.invalid", "//unit.invalid", "https://", "https://user@unit.invalid",
                    "https://unit.invalid:443", "https://unit.invalid/path", "https://unit.invalid?q=1",
                    "https://unit.invalid#fragment", "https://unit.invalid\\path"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                once.endpoint(url)

    def test_cloud_job_does_not_depend_on_the_local_terminal(self):
        subprocess.run([sys.executable, "-B", "-c", "import sys; sys.modules['terminal'] = None; import cloud_once"],
                       cwd=Path(once.__file__).parent, check=True, timeout=30)

    def test_unchanged_content_does_not_upload_or_publish(self):
        result = once.upload(self.sender, self.state, self.info, [("h0", self.content, "first")])
        self.sender.block.assert_not_called()
        self.sender.publish.assert_not_called()
        self.assertEqual((result["revision"], result["bytes"], result["blocks"]), ("old", 0, 0))

    def test_each_immutable_frame_is_hashed_once_including_its_quarter_link(self):
        sender = once.Sender("https://unit.invalid", "unused")
        quarter = blocks.frame({"s:A": b"data"})
        digest = hashlib.sha256

        def jobs():
            link = blocks.digest(quarter)
            yield "q20261-2", quarter, ""
            yield "d2", blocks.frame({"@parts": once.encode({"20261": link})}), ""
            mutable = bytearray(b"before")
            yield "h1", mutable, "first"
            mutable[:] = b"after"
            yield "h2", mutable, "second"
            yield "h3", blocks.frame({}), "empty"

        def receipt(path, payload, headers):
            self.assertEqual(path, "block")
            self.assertIsInstance(payload, bytes)
            self.assertEqual(headers["X-Digest"], digest(payload).hexdigest())
            return {"digest": headers["X-Digest"]}

        with patch.object(sender, "send", side_effect=receipt), patch.object(sender, "publish") as publish, \
                patch.object(blocks.hashlib, "sha256", wraps=digest) as count:
            once.upload(sender, self.state, self.info, jobs(), parallel=2)
            self.assertEqual(count.call_count, 5)
        active = publish.call_args.args[2]
        self.assertEqual(active["h1"], digest(b"before").hexdigest())
        self.assertEqual(active["h2"], digest(b"after").hexdigest())

    def test_retries_send_the_same_immutable_bytes_and_verified_digest(self):
        sender = once.Sender("https://unit.invalid", "unused")
        frame = blocks.frame({"s:A": b"data"})
        checksum = hashlib.sha256(frame).hexdigest()
        with patch.object(once.requests, "post") as post, patch.object(once.time, "sleep"), \
                patch.object(blocks.hashlib, "sha256", wraps=hashlib.sha256) as count:
            reply = Mock(status_code=200)
            reply.json.return_value = {"digest": checksum}
            post.return_value.__enter__.side_effect = [Mock(status_code=502), reply]
            self.assertEqual(sender.block("q20261-2", frame, ""), checksum)
            count.assert_called_once_with(frame)
        self.assertEqual(post.call_count, 2)
        for call in post.call_args_list:
            self.assertIs(call.kwargs["data"], frame)
            self.assertEqual(call.kwargs["headers"]["X-Digest"], checksum)

    def test_quarters_not_referenced_by_new_catalog_are_retired_only_on_rebuild(self):
        old = "q20261-2"
        self.state["active"][old] = self.sha
        self.state["inventory"].append(dict(slot=old, digest=self.sha, stamp=""))
        self.assertEqual(once.upload(self.sender, self.state, self.info, [])["revision"], "old")
        jobs = [("q20262-2", self.content, "")]
        self.sender.block.return_value = self.sha
        once.upload(self.sender, self.state, self.info, jobs, rebuild_quarters=True)
        self.assertEqual(self.sender.publish.call_args.args[2], {"h0": self.sha, "q20262-2": self.sha})

    def test_unchanged_batch_does_not_acknowledge_a_racing_publisher(self):
        self.sender.state.return_value = dict(self.state, revision="new")
        with self.assertRaisesRegex(ValueError, "远端版本"):
            once.upload(self.sender, self.state, self.info, [])
        self.sender.publish.assert_not_called()

    def test_unchanged_batch_rechecks_the_manifest_but_not_staged_blocks(self):
        staged = [dict(slot="h0", digest="other"), dict(slot="h1", digest=self.sha)]
        self.sender.state.return_value = dict(self.state, inventory=self.state["inventory"] + staged, size=123)
        self.assertEqual(once.upload(self.sender, self.state, self.info, [])["revision"], "old")
        committed = Mock()
        for inventory in ([], staged):
            self.sender.state.return_value = dict(self.state, inventory=inventory)
            with self.assertRaisesRegex(ValueError, "分块"):
                once.upload(self.sender, self.state, self.info, [], committed=committed)
        committed.assert_not_called()
        self.sender.state.return_value = dict(self.state, active={"h0": "different"})
        with self.assertRaisesRegex(ValueError, "分块清单"):
            once.upload(self.sender, self.state, self.info, [])
        self.sender.publish.assert_not_called()

    def test_publish_receipt_must_match_the_readback_including_source_and_digests(self):
        sender = once.Sender("https://unit.invalid", "unused")
        info = dict(self.info, source="a" * 40, schedule=[("2026-01-07", 123)])
        for override in ({}, {"active": {}}, {"info": dict(info, source="b" * 40)}, {"revision": "other"},
                         {"inventory": []}, {"inventory": [dict(slot="h0", digest="other")]}):
            def reply(path, body):
                if path == "publish":
                    remote.update(json.loads(body))
                    return {"revision": remote["revision"]}
                self.assertEqual(path, "state")
                return {**remote, **override}

            remote = dict(inventory=self.state["inventory"])
            with self.subTest(override=override), patch.object(sender, "send", side_effect=reply) as send:
                if override:
                    with self.assertRaisesRegex(ValueError, "远端版本"):
                        sender.publish(self.state, info, self.state["active"])
                else:
                    revision = sender.publish(self.state, info, self.state["active"])
                    self.assertEqual(revision, remote["revision"])
                self.assertEqual(send.call_count, 2)

    def test_volatile_timestamps_do_not_republish_but_new_verdict_does(self):
        self.state["info"].update(update=dict(checked=1, added=10, requests=3,
                                  review=dict(checked=1, market="waiting")), screen=dict(retryIn=45))
        self.info.update(update=dict(checked=2, added=0, requests=0,
                         review=dict(checked=2, market="waiting")), screen=dict(retryIn=15))
        self.assertEqual(once.upload(self.sender, self.state, self.info, [])["revision"], "old")
        self.sender.publish.assert_not_called()
        self.info["update"]["review"]["market"] = "ready"
        self.assertEqual(once.upload(self.sender, self.state, self.info, [])["revision"], "updated")
        self.assertEqual(self.state["info"]["update"]["review"]["checked"], 1)

    def test_repacked_identical_history_records_new_stamp_only_once(self):
        jobs = [("h0", self.content, "new")]
        once.upload(self.sender, self.state, self.info, jobs)
        self.sender.block.assert_not_called()
        self.state["info"] = self.sender.publish.call_args.args[1]
        self.assertEqual(once.prior_keys(self.state)[0], "new")
        once.upload(self.sender, self.state, self.info, [])
        self.sender.publish.assert_called_once()

    def test_resume_staged_block_but_never_reuse_it_for_a_different_slot(self):
        data = b"pending payload"
        digest = hashlib.sha256(data).hexdigest()
        self.state["inventory"].append(dict(slot="h0", digest=digest, stamp="second"))
        self.assertEqual(once.prior_keys(self.state)[0], "first")
        self.sender.block.return_value = digest
        jobs = [("h0", data, "second"), ("h1", data, "third")]
        result = once.upload(self.sender, self.state, self.info, jobs)
        self.sender.block.assert_called_once_with("h1", data, "third")
        self.sender.publish.assert_called_once()
        self.assertEqual(self.sender.publish.call_args.args[2], {"h0": digest, "h1": digest})
        self.assertEqual(self.state["active"], {"h0": self.sha})
        self.assertEqual((result["blocks"], result["bytes"]), (1, len(data)))

    def test_failed_batch_never_changes_the_active_revision(self):
        self.sender.block.side_effect = ["ok", RuntimeError("failed second block")]
        with self.assertRaises(RuntimeError):
            once.upload(self.sender, self.state, self.info,
                        [("h0", b"one", ""), ("h1", b"two", "")], parallel=1)
        self.sender.publish.assert_not_called()
        self.assertEqual(self.state["active"], {"h0": self.sha})

    def test_changes_during_last_upload_cancel_the_commit(self):
        def validate():
            self.sender.block.assert_called_once()
            raise ValueError("changed")

        with self.assertRaisesRegex(ValueError, "changed"):
            once.upload(self.sender, self.state, self.info, [("api", b"new", "")], validate=validate)
        self.sender.publish.assert_not_called()

    def test_invalid_digest_receipt_aborts_publication(self):
        sender = once.Sender("https://unit.invalid", "unused")
        with patch.object(sender, "send", return_value={"digest": "0" * 64}) as send, \
                patch.object(sender, "publish") as publish:
            with self.assertRaises(ValueError):
                once.upload(sender, self.state, self.info, [("h1", self.content, "marker")])
            self.assertEqual(send.call_args.args[2]["X-Digest"], self.sha)
            publish.assert_not_called()

    def test_http_redirect_is_not_followed_or_retried(self):
        sender = once.Sender("https://unit.invalid", "unused")
        with patch.object(once.requests, "post") as post:
            post.return_value.__enter__.return_value.status_code = 307
            with self.assertRaises(RuntimeError):
                sender.state()
            post.assert_called_once()
            self.assertIs(post.call_args.kwargs["allow_redirects"], False)


class OneShotTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(once, "DATA", self.folder))
        self.day = "2026-12-24"
        now = datetime.fromisoformat(self.day + "T13:30:00-05:00")
        self.now = now
        self.snap = SimpleNamespace(
            version=10, issue_stamp=123, asof=self.day, files={}, original={}, sparks={},
            health=b"ok", catalog_bytes=b"catalog", baseline={"s": self.day},
            items={"s:A": dict(id="s:A", last=self.day, securityId="abc")})
        self.snap.refreshed = lambda: self.snap
        self.status = dict(ready=True, running=False, error="", stale=False, day=self.day,
                           signature="good", generated=int(now.timestamp()), step=1,
                           preliminary=True, waitingFor=["等待开盘前终核"], retryIn=None)
        self.report = dict(self.status, version=10, total=1, eventsThrough=self.day,
                           rows=[dict(symbol="A", securityId="abc", last=self.day,
                                      volume=10, issues=[])])
        self.screen = SimpleNamespace(root=self.folder / "screening", result=self.report,
                                      state=lambda *_: dict(self.status))
        self.screen.root.mkdir()
        (self.screen.root / "strategy.tdx").write_text("C>0;", encoding="utf-8")
        (self.screen.root / "strategy.json").write_text("{}", encoding="utf-8")
        self.pricing = Mock(error="", book=None)
        self.pricing.quotes.return_value = dict(version=10, identityRevision="123",
                                                 through=self.day, revision="basis")
        self.caps = dict(version=10, identityRevision="123", day=self.day, caps={"s:A": 5})
        self.enterContext(patch.object(once.market_cap, "catalog", side_effect=lambda _: dict(self.caps)))

    def display(self):
        return once.display(self.snap, self.pricing, dict(day=self.day), self.screen)

    def test_only_the_local_catalog_reader_needs_the_lazy_gzip(self):
        snap = object.__new__(market_snapshot.Snapshot)
        vars(snap).update(vars(self.snap))
        snap.catalog_bytes = b"catalog" * 500
        self.snap = snap
        with patch.object(market_snapshot, "compressed", wraps=market_snapshot.compressed) as compress:
            _, api = self.display()
            self.assertEqual(blocks.extract(api, "instruments"), blocks.pack(snap.catalog_bytes))
            compress.assert_not_called()
            self.assertIs(snap.catalog, snap.catalog)
            self.assertEqual(gzip.decompress(snap.catalog[1]), snap.catalog_bytes)
            compress.assert_called_once_with(snap.catalog_bytes)

    def test_long_review_series_stay_out_of_the_shared_screen_response(self):
        history = {"abc": [["2026-12-23", 1, 940, 991, 968, 1798146000]]}
        self.report["review"] = dict(series=history, seriesDigest="c"*64, items={"abc": {"streak": 2}})
        info, api = self.display()
        shown = json.loads(gzip.decompress(blocks.extract(api, "screen")))
        self.assertEqual(info["signalDigest"], once.signal_digest(history))
        self.assertEqual(shown["review"]["seriesDigest"], info["signalDigest"])
        self.assertNotIn("series", shown["review"])
        self.assertEqual(shown["review"]["items"]["abc"]["streak"], 2)
        self.assertEqual(self.report["review"]["series"], history)
        self.assertEqual(self.report["review"]["seriesDigest"], "c"*64)
        self.report["review"]["series"] = {}
        self.assertNotIn("signalDigest", self.display()[0])

    def publication_fixture(self):
        self.enterContext(patch.object(once, "Snapshot", return_value=self.snap))
        self.enterContext(patch.object(once, "basis_version", return_value="basis"))
        self.enterContext(patch.object(once, "QuoteBasis", return_value=self.pricing))
        self.enterContext(patch.object(once, "update_once", return_value=(self.snap, self.status, self.screen)))
        self.enterContext(patch.dict(once.os.environ, DREAM_SOURCE_SHA=""))

    def test_signal_only_publication_preserves_active_quarters_or_rebuilds_on_missing_proof(self):
        self.publication_fixture()
        full = self.enterContext(patch.object(blocks, "market_blocks", return_value=[("q20264-2", b"new", "")]))
        delta = self.enterContext(patch.object(blocks, "signal_changes"))
        cache = self.enterContext(patch.object(once, "LedgerCache")).return_value
        before = dict(self.display()[0], builder=blocks.builder_revision())
        history = [dict(slot=f"h{i}", stamp=mark, digest="history")
                   for i, mark in enumerate(blocks.history_keys(self.snap))]
        active = {v["slot"]: v["digest"] for v in history}
        active.update({"site": "site", "q20263-2": "old"})
        sender = Mock()
        sender.publish.return_value = "new"
        inventory = history + [dict(slot=k, digest=active[k], stamp="") for k in ("site", "q20263-2")]
        sender.state.return_value = dict(revision="old", info=before, active=active, inventory=inventory)
        sender.block.side_effect = lambda slot, payload, stamp: blocks.digest(payload)
        self.report["review"] = dict(series={"abc": [["2026-12-23", 1, 940, 991, 968, 1798146000]]})
        delta.return_value = [("d2", b"new", "")]
        once.publish_once(sender, now=self.now)
        full.assert_not_called()
        generated = sender.publish.call_args.args[2]
        self.assertEqual(generated["q20263-2"], "old")
        self.assertEqual(generated["d2"], blocks.digest(b"new"))
        cache.save.assert_called_once_with(generated)

        delta.return_value = None
        once.publish_once(sender, now=self.now)
        self.assertEqual(full.call_args.args[2], ())
        generated = sender.publish.call_args.args[2]
        self.assertNotIn("q20263-2", generated)
        self.assertIn("q20264-2", generated)
        before["layout"] = 1
        once.publish_once(sender, now=self.now)
        self.assertEqual(delta.call_count, 2)
        self.assertEqual(full.call_count, 2)

    def catalog_bytes(self):
        return once.encode(dict(items=list(self.snap.items.values()), version=self.snap.version,
                                identityRevision=str(self.snap.issue_stamp)))

    def published_market(self):
        self.publication_fixture()
        for n in range(blocks.RECENT_PARTS):
            key = "i:" + chr(65 + n)
            self.snap.items[key] = dict(id=key, first=self.day, last=self.day, count=1)
        self.snap.items["s:A"].update(first=self.day, count=1)
        self.snap.catalog_bytes = self.catalog_bytes()
        self.pricing.publication_basis.return_value = ("basis", None)
        self.pricing.ledger.side_effect = lambda snap, key, **_: dict(
            id=key, securityId=snap.items[key]["securityId"], events=[], issues=[])
        self.enterContext(patch.object(blocks, "_base_rows", return_value=[]))
        recent = [(key, [(self.day, 10, 11, 9, 10, 100)]) for key in sorted(self.snap.items)]
        self.enterContext(patch.object(blocks, "_recent_rows", return_value=recent))
        info, api = once.display(self.snap, self.pricing, self.status, self.screen)
        info["builder"] = blocks.builder_revision()
        jobs = list(blocks.market_blocks(self.snap, self.pricing))
        rows = [dict(slot=k, digest=blocks.digest(blob), stamp=stamp)
                for k, blob, stamp in jobs + [("api", api, ""), ("site", b"site", "")]]
        return dict(revision="old", info=info, active={r["slot"]: r["digest"] for r in rows}, inventory=rows)

    def test_same_stamp_issuer_change_updates_only_the_correct_directory_and_api(self):
        sender = Mock()
        sender.state.return_value = self.published_market()
        sender.block.side_effect = lambda slot, payload, stamp: blocks.digest(payload)
        sender.publish.return_value = "new"
        # Restoring a directory can preserve its timestamp and sequence number.
        self.snap.items["s:A"]["securityId"] = self.report["rows"][0]["securityId"] = "xyz"
        self.snap.catalog_bytes = self.catalog_bytes()
        once.publish_once(sender, now=self.now)
        sent = {call.args[0]: call.args[1] for call in sender.block.call_args_list}
        group = "d" + str(blocks.bucket("s:A", blocks.RECENT_PARTS))
        self.assertEqual(set(sent), {"api", group})
        self.assertEqual(gzip.decompress(blocks.extract(sent["api"], "instruments")), self.snap.catalog_bytes)
        self.assertEqual(json.loads(blocks.extract(sent[group], "r:s:A"))["securityId"], "xyz")
        self.assertEqual(json.loads(gzip.decompress(blocks.extract(sent[group], "a:s:A")))["securityId"], "xyz")

    def test_legacy_manifest_revalidates_directory_without_uploading_identical_data(self):
        sender = Mock()
        state = sender.state.return_value = self.published_market()
        state["info"].pop("catalogDigest", None)
        sender.publish.return_value = "upgraded"
        with patch.object(blocks, "market_blocks", wraps=blocks.market_blocks) as build:
            once.publish_once(sender, now=self.now)
            build.assert_called_once()
        sender.block.assert_not_called()
        _, info, active = sender.publish.call_args.args
        self.assertEqual(active, state["active"])
        self.assertEqual(info["catalogDigest"], hashlib.sha256(self.snap.catalog_bytes).hexdigest())

    def test_unchanged_release_repairs_missing_directory_or_quarter_and_verifies_storage(self):
        state = self.published_market()
        rows = state["inventory"]
        for missing in ("d2", "q20264-2"):
            sender = Mock()
            staged = dict(slot=missing, digest=blocks.digest(b"staged"), stamp="")
            damaged = dict(state, inventory=[r for r in rows if r["slot"] != missing] + [staged])
            sender.state.side_effect = [damaged, dict(state, inventory=rows + [staged])]
            sender.block.side_effect = lambda slot, payload, stamp: blocks.digest(payload)
            with self.subTest(missing=missing), patch.object(blocks, "market_blocks", wraps=blocks.market_blocks) as build:
                result = once.publish_once(sender, now=self.now)
                build.assert_called_once()
                self.assertEqual(build.call_args.args[2], ())
                self.assertEqual((result["revision"], result["blocks"]), ("old", 1))
                sender.block.assert_called_once()
                self.assertEqual(sender.block.call_args.args[0], missing)
                sender.publish.assert_not_called()
        # An older Worker may acknowledge an already active digest without restoring its bytes.
        sender.state.side_effect = [damaged, damaged]
        with self.assertRaisesRegex(ValueError, "分块"):
            once.publish_once(sender, now=self.now)

    def test_published_schedule_starts_at_next_real_close_plus_thirty_minutes(self):
        info, _ = self.display()
        deadlines = info["update"]["deadlines"]
        self.assertEqual(deadlines[0], ["2026-12-28", int(datetime.fromisoformat(
            "2026-12-28T16:30:00-05:00").timestamp())])
        self.assertEqual(deadlines, sorted(deadlines))
        self.assertGreater(len(deadlines), 45)
        hours = info["liveHours"]
        self.assertEqual([[day, close + 1800] for day, _, close in hours], deadlines)
        self.assertEqual(hours[0][1], int(datetime.fromisoformat("2026-12-28T09:30:00-05:00").timestamp()))
        self.assertEqual(dict((d, start) for d, start, _ in hours)["2027-03-15"],
                         int(datetime.fromisoformat("2027-03-15T09:30:00-04:00").timestamp()))
        with self.assertRaisesRegex(ValueError,"收盘计划"):
            once.display(self.snap, self.pricing, dict(day=self.day,next=1), self.screen)

    def test_missing_private_strategy_stops_before_market_or_upload(self):
        with patch.object(once, "update_once") as run:
            sender = Mock()
            for name in ("strategy.json", "strategy.tdx"):
                (self.screen.root / name).unlink()
                with self.assertRaisesRegex(ValueError, "私有策略"):
                    once.publish_once(sender, now=self.now, offline=True)
            run.assert_not_called()
            sender.state.assert_not_called()
        progress = once.read_json(self.folder / "updates/cloud-progress.json")
        self.assertEqual(progress["lastFailure"]["stage"],"strategy")
        self.assertNotIn("lastSuccess",progress)

    def test_issuer_marks_are_optional_and_publish_only_eligible_references(self):
        tag = once.company_logos.fingerprint(b"artwork")
        record = ["abc", "paper", "example.com", tag, "image/png"]
        self.caps.update(source="Nasdaq", caps={"s:A": 10_000_000_000})
        with patch.object(once.company_logos, "registry", return_value={"A": record}):
            info, blob = self.display()
            caps = json.loads(gzip.decompress(blocks.extract(blob, "market-caps")))
            self.assertEqual(info["count"], 1)
            self.assertEqual(caps["logos"], {"s:A": ["abc", "paper", tag]})
            self.assertNotIn(b"example.com", gzip.decompress(blocks.extract(blob, "market-caps")))
            self.assertEqual(json.loads(blocks.extract(blob, "l:s:A")),
                             ["https://logoapi.sh/icon/example.com.png?size=128", tag, "image/png"])
            self.caps["caps"]["s:A"] -= 1
            _, blob = self.display()
            self.assertNotIn(b"l:s:A", blob)
            self.assertNotIn("logos", json.loads(gzip.decompress(blocks.extract(blob, "market-caps"))))

    def test_display_prior_artwork_without_exposing_or_using_the_previous_market_cap(self):
        tag = once.company_logos.fingerprint(b"artwork")
        self.caps.update(source="Nasdaq", caps={})
        record = ["abc", "paper", "example.com", tag, "image/png"]
        with patch.object(once.company_logos, "registry", return_value={"A": record}), \
                patch.object(once.market_cap, "previous_logo_ids", return_value=("2026-12-23", {"s:A": "abc"})):
            info, blob = self.display()
            caps = json.loads(gzip.decompress(blocks.extract(blob, "market-caps")))
            self.assertFalse(info["hasCaps"])
            self.assertEqual(caps["caps"], {})
            self.assertEqual(caps["logoDay"], "2026-12-23")
            self.assertEqual(caps["logos"], {"s:A": ["abc", "paper", tag]})
            self.assertEqual(json.loads(blocks.extract(blob, "l:s:A"))[1], tag)
            self.assertNotIn("logoDay", json.loads(gzip.decompress(blocks.extract(blob, "screen"))))
            self.report["preliminary"] = False
            with self.assertRaisesRegex(ValueError, "没有已核实的当日市值"):
                self.display()

    def test_missing_or_conflicting_identity_cannot_publish(self):
        self.display()
        for sid in ("", None, "retired"):
            self.report["rows"][0]["securityId"] = sid
            with self.assertRaisesRegex(ValueError, "身份"):
                self.display()
        self.report["rows"][0].pop("securityId")
        with self.assertRaisesRegex(ValueError, "身份"):
            self.display()

    def test_carried_price_evidence_must_match_even_at_the_same_bar_version(self):
        self.snap.prior_revision = "changed"
        with self.assertRaisesRegex(ValueError, "版本"):
            self.display()
        self.pricing.quotes.return_value["priorRevision"] = "changed"
        info, api = self.display()
        quotes = json.loads(gzip.decompress(blocks.extract(api, "quotes")))
        self.assertEqual(info["priorRevision"], "changed")
        self.assertEqual(info["update"]["priorRevision"], quotes["priorRevision"])

    def test_missing_caps_may_only_publish_preview_for_same_day(self):
        self.caps["caps"] = {}
        self.assertFalse(self.display()[0]["hasCaps"])
        self.report["preliminary"] = False
        with self.assertRaisesRegex(ValueError, "市值"):
            self.display()
        self.report["preliminary"] = True
        self.caps["day"] = "2026-12-23"
        with self.assertRaisesRegex(ValueError, "市值"):
            self.display()

    def test_offline_revalidates_saved_batch_before_screen_without_downloading(self):
        self.snap.directory_day = self.day
        self.enterContext(patch.object(once, "closed_status", return_value={"day":self.day}))
        network = self.enterContext(patch.object(once.market_cap, "refresh"))
        rebind = self.enterContext(patch.object(once.market_cap, "revalidate_stored"))

        def screen(*args, **kwargs):
            rebind.assert_called_once_with(self.snap, self.day)
            self.assertTrue(kwargs["offline"])
            return self.screen

        self.enterContext(patch.object(once, "screen_once", side_effect=screen))
        self.enterContext(patch.object(once, "read_json", return_value={"pendingReviews":{}}))
        once.update_once(self.snap, self.now, offline=True)
        self.snap.directory_day = "2026-12-23"
        once.update_once(self.snap, self.now, offline=True)
        rebind.assert_called_once()
        network.assert_not_called()

    def offline_fixture(self):
        self.snap.baseline["i"] = self.day
        self.snap.dbfile = self.folder / "updates/daily.sqlite3"
        self.snap.directory_day = self.day
        reports = self.folder / "reports"
        reports.mkdir()
        (reports / "stocks.csv").write_text("symbol,name\nA,Example\n", encoding="utf-8")
        self.snap.original = {"s:A": {"last": self.day}}
        # The market closed early on Thursday, with a holiday and weekend
        # between that session and the Monday pre-open review.
        now = datetime.fromisoformat("2026-12-28T02:39:00+00:00")
        with once.store.connect(self.snap.dbfile, write=True) as db:
            db.execute("INSERT INTO runs VALUES(?, 1, ?, NULL, '', 0)",
                       (self.day, int(now.timestamp()) - 3600))
            once.close_review.save(db, self.day, dict(step=3, checked=int(now.timestamp()) - 1200))
        return now

    def test_offline_restores_newer_review_and_next_real_close_without_advancing_time(self):
        now = self.offline_fixture()
        stamp = int(now.timestamp())
        before = self.snap.dbfile.read_bytes()
        with patch.object(once.DailyUpdater, "run", side_effect=AssertionError("online")):
            for seen_at in (now, now + timedelta(minutes=5)):
                status = once.closed_status(self.snap, seen_at)
                self.assertEqual(status["checked"], stamp - 1200)
                self.assertEqual(status["next"], int(datetime.fromisoformat(
                    "2026-12-28T16:30:00-05:00").timestamp()))
                self.assertEqual((status["step"], status["requests"]), (3, 0))
        self.assertEqual(self.snap.dbfile.read_bytes(), before)
        with once.store.connect(self.snap.dbfile, write=True) as db:
            db.execute("UPDATE runs SET checked=?", (stamp - 600,))
            db.commit()
        self.assertEqual(once.closed_status(self.snap, now)["checked"], stamp - 600)
        with once.store.connect(self.snap.dbfile, write=True) as db:
            db.execute("DELETE FROM runs")
            db.execute("DELETE FROM metadata")
            db.commit()
        self.assertIsNone(once.closed_status(self.snap, now)["checked"])

    def test_offline_only_keeps_last_check_for_matching_day_and_version(self):
        now = self.offline_fixture()
        stamp = int(now.timestamp())
        saved = dict(day=self.day, version=self.snap.version, checked=stamp - 300, at=stamp - 60)
        self.enterContext(patch.object(once.market_cap, "revalidate_stored"))
        self.enterContext(patch.object(once, "screen_once", return_value=self.screen))
        for change, expected in (({}, 300), (dict(day="2026-12-23"), 1200),
                                 (dict(version=9), 1200), (dict(checked=stamp + 1), 1200),
                                 (dict(checked=stamp - 2400), 1200), (dict(checked=None), 1200)):
            with self.subTest(change=change):
                once.save_json(self.folder / "updates/cloud-progress.json",
                               dict(pendingReviews={}, lastSuccess=dict(saved, **change)))
                _, status, _ = once.update_once(self.snap, now, offline=True)
                self.assertEqual(status["checked"], stamp - expected)

    def test_screen_archive_reopens_only_the_matching_no_trade_receipt(self):
        now = self.offline_fixture()
        prior = "2026-12-23"
        gaps = ["s:B", "s:C", "s:D"]
        self.snap.original.update({key: {"last": prior} for key in gaps})
        self.snap.issues = ids.observe(self.snap.dbfile, self.day, {
            key: dict(name="Example " + key[2:], category="equity_candidate", exchange_code="Q")
            for key in self.snap.original})
        self.snap.issue_stamp = ids.stamp(self.snap.dbfile)
        for key, issue in self.snap.issues.items():
            self.snap.items[key] = dict(self.snap.original[key], id=key, securityId=issue.sid)
        with once.store.connect(self.snap.dbfile, write=True) as db:
            plan = SessionPlan(once.DailyUpdater(self.snap, lambda: None), db, self.day,
                               session_close(self.day), now, None)
            plan.record(gaps, "quote", "empty", 6 * 3600)
        before = once.closed_status(self.snap, now)
        self.assertEqual(before["emptySymbols"], gaps)
        stamp = int(now.timestamp())
        counters = dict(requests=17, added=1, checked=stamp, retry=stamp + 900)

        def update(job, at):
            job.show(**dict(before, **counters))
            return True

        def screen(*args, **kwargs):
            # The archive's filename and as-of date alone cannot date the last trade.
            records = {key[2:]: dict(asof=self.day, time=market_close(self.day), price=11., volume=113,
                                     source="tencent_us", securityId=self.snap.issues[key].sid)
                       for key in gaps}
            records["C"]["time"] = market_close(prior)
            records["D"]["securityId"] = "retired"
            once.save_json(self.screen.root / "closing_quotes" / (self.day + ".json"), records)
            return self.screen

        self.enterContext(patch.object(once.DailyUpdater, "run", autospec=True, side_effect=update))
        self.enterContext(patch.object(once.market_cap, "ensure_backup"))
        self.enterContext(patch.object(once, "screen_once", side_effect=screen))
        _, status, _ = once.update_once(self.snap, now)
        self.assertEqual((status["missingSymbols"], status["emptySymbols"]), (["s:B"], ["s:C", "s:D"]))
        self.assertEqual((status["missing"], status["empty"], status["phase"]), (1, 2, "partial"))
        self.assertEqual(status["message"], once.closed_status(self.snap, now)["message"])
        self.assertEqual({k: status[k] for k in counters}, counters)

    def test_same_day_empty_cap_batch_cannot_displace_verified_values(self):
        sender = Mock()
        sender.state.return_value = dict(active={"site":"ok"},info=dict(asof=self.day,hasCaps=True))
        self.caps["caps"] = {}
        self.enterContext(patch.object(once, "Snapshot", return_value=self.snap))
        self.enterContext(patch.object(once, "QuoteBasis", return_value=self.pricing))
        self.enterContext(patch.object(once, "update_once", return_value=(
            self.snap, dict(day=self.day), self.screen)))
        with self.assertRaisesRegex(ValueError, "空数据覆盖"):
            once.publish_once(sender, now=self.now, offline=True)
        sender.block.assert_not_called()
        sender.publish.assert_not_called()

    def test_retry_clock_survives_restarts_and_obeys_early_close(self):
        self.report["rows"][0]["issues"] = ["两源收盘价不符"]
        for minutes, attempt, expected in ((29, 0, False), (30, 0, True), (89, 1, False),
                                            (90, 1, True), (150, 2, False), (331, 0, False)):
            self.assertEqual(once.retry_due(self.report, self.status,
                                            self.now + timedelta(minutes=minutes), attempt), expected)
        self.assertFalse(once.retry_due(self.report, dict(day="2026-12-28"), self.now + timedelta(hours=1)))

    def test_unavailable_edge_keeps_checkpoint_and_restart_reuses_confirmed_blocks(self):
        self.enterContext(patch.object(once, "Snapshot", return_value=self.snap))
        self.enterContext(patch.object(once, "basis_version", return_value="basis"))
        self.enterContext(patch.object(once, "QuoteBasis", return_value=self.pricing))
        self.enterContext(patch.object(once, "ScreenService", return_value=self.screen))
        self.enterContext(patch.object(once.market_cap, "refresh"))
        updater = self.enterContext(patch.object(once, "DailyUpdater")).return_value
        updater.status.side_effect = lambda: dict(day=self.day, checked=1)
        env = self.enterContext(patch.dict(once.os.environ, DREAM_SOURCE_SHA="a"*40))
        sender = Mock()
        sender.state.side_effect = RuntimeError("edge down")
        with self.assertRaisesRegex(RuntimeError, "edge down"):
            once.publish_once(sender, now=self.now)
        self.assertEqual(updater.run.call_count, 1)
        path = self.folder / "updates/cloud-progress.json"
        self.assertEqual(once.read_json(path)["pendingPublish"], dict(day=self.day, signature="good"))
        sender.state.side_effect = None
        site = dict(slot="site", digest="site", stamp="")
        sender.state.return_value = dict(revision="old", active={"site": "site"}, info=None, inventory=[site])
        sender.publish.return_value = "new"
        sender.block.side_effect = lambda slot, payload, stamp: blocks.digest(payload)
        market = self.enterContext(patch.object(blocks, "market_blocks", return_value=[]))
        checkpoint = self.enterContext(patch.object(once, "LedgerCache"))
        sender.publish.side_effect = ValueError("readback")
        with self.assertRaisesRegex(ValueError, "readback"):
            once.publish_once(sender, now=self.now)
        checkpoint.return_value.save.assert_not_called()
        sender.publish.side_effect = None
        sender.reset_mock()
        market.reset_mock()
        once.publish_once(sender, now=self.now)
        self.assertIs(market.call_args.kwargs["cache"], checkpoint.return_value)
        checkpoint.return_value.save.assert_called_once()
        saved = once.read_json(path)
        self.assertNotIn("pendingPublish", saved)
        self.assertEqual(saved["published"], dict(day=self.day, revision="new"))
        self.assertEqual(saved["lastSuccess"]["revision"],"new")
        self.assertEqual(saved["lastSuccess"]["checked"], 1)
        self.assertEqual(saved["lastSuccess"]["version"], self.snap.version)
        _, info, active = sender.publish.call_args.args
        self.assertEqual(info["source"], "a"*40)
        history = [dict(slot="h"+str(i), digest="digest", stamp=mark)
                   for i, mark in enumerate(blocks.history_keys(self.snap))]
        active = dict(active, **{r["slot"]: r["digest"] for r in history})
        sender.state.return_value = dict(revision="new", info=info, active=active,
            inventory=history + [site, dict(slot="api", digest=active["api"], stamp="")])
        self.assertEqual(once.publish_once(sender, now=self.now)["revision"], "new")
        sender.publish.assert_called_once()
        market.assert_called_once()
        env["DREAM_SOURCE_SHA"] = "b"*40
        once.publish_once(sender, now=self.now)
        # A UI-only commit publishes its new provenance without a price scan.
        market.assert_called_once()
        checkpoint.return_value.save.assert_called_once()
        self.assertEqual(once.prior_keys(sender.state.return_value), blocks.history_keys(self.snap))
        self.assertEqual(sender.publish.call_args.args[1]["source"], "b"*40)
        sender.block.assert_called_once()
        # A new CTA verdict can change action ledgers without changing a single source bar.
        self.snap.prior_revision = "changed"
        self.pricing.quotes.return_value["priorRevision"] = self.snap.prior_revision
        once.publish_once(sender, now=self.now)
        self.assertEqual(market.call_count, 2)


if __name__ == "__main__":
    unittest.main()
