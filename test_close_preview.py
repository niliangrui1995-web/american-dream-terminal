import gzip
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_preview as preview
import close_review
import cloud_once as once
import daily_store as store
import screener
from screen_data import read_json, save_json


class ClosePreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(once, "DATA", self.root))
        self.day, self.base = "2026-12-28", "2026-12-24"
        self.now = datetime(2026, 12, 28, 23, 8, tzinfo=timezone.utc)
        at = int(datetime(2026, 12, 28, 21, 30, tzinfo=timezone.utc).timestamp())
        self.before = dict(asof=self.base, source="a"*40, version=1, count=2, identity="base",
                           layout=2, update=dict(deadlines=[[self.day, at]]), screen=dict(step=4))
        self.status = dict(day=self.day, step=2, pendingReviews={self.day: ["待核"]},
                           stages=[dict(name=n, at=at+d) for n, d in zip(close_review.STEPS, (0, 5400, 30600, 57600))])
        self.quote = dict(asof=self.day, time=self.day+" 16:00:00", price=14, volume=2000,
                          source="tencent_us", securityId="stock")
        self.pending = screener.ActionsPending(self.day, self.base, {"ABC": self.quote})
        self.issue = SimpleNamespace(sid="stock", start="2020-01-02", status="", exchange_code="Q")
        self.prior = {"s:ABC": self.issue}
        self.enterContext(patch.object(preview.ids, "directory", return_value=(self.base, self.prior)))
        item = dict(first="2020-01-02", count=20, close=14, prev=12, last=self.day)
        self.db = self.root / "daily.sqlite3"
        self.review = dict(step=2, seq=2, identity=21, checked=int(self.now.timestamp()))
        self.snapshot = SimpleNamespace(asof=self.day, directory_day=self.day, version=3, dbfile=self.db,
            issue_stamp=21, issues={"s:ABC": self.issue},
            tails={"i:SPX": [(self.day, 14)]}, original={"i:SPX": dict(last=self.base)},
            trades={"s:ABC": [(self.base, 12, 11), (self.day, 14, 13)]},
            items={"s:ABC": dict(item, securityId="stock", exchange="Nasdaq"), "i:SPX": dict(item, category="index")})
        self.snapshot.refreshed = lambda: self.snapshot
        with store.connect(self.db, write=True) as db:
            db.executemany("INSERT INTO bars VALUES(?,?,?,?,?,?,?,?,?)", [
                (1, "s:ABC", self.base, 11, 12, 11, 12, 500, "tencent"),
                (2, "s:ABC", self.day, 13, 15, 11, 14, 2000, "tencent_close"),
                (3, "i:SPX", self.day, 13, 15, 11, 14, None, "cboe")])
            close_review.save(db, self.day, self.review)

    def build(self):
        return preview.build(self.snapshot, self.status, self.pending, self.before, self.now)

    def test_only_daily_bars_with_identity_and_no_conflicting_evidence(self):
        summary, blob, review = self.build()
        size = int.from_bytes(blob[:4], "big")
        packet = json.loads(gzip.decompress(blob[size+4:]))
        self.assertEqual(set(packet["rows"]), {"s:ABC", "i:SPX"})
        self.assertEqual(packet["rows"]["s:ABC"], ["stock", "2020-01-02", 19, 12, 13, 15, 11, 14, 2000, "tencent_close"])
        self.assertIsNone(packet["rows"]["i:SPX"][-2])
        self.assertEqual((summary["stocks"], summary["indices"], summary["baseDay"]), (1, 1, self.base))
        self.assertEqual(review, self.review)
        self.assertEqual(summary["digest"], once.blocks.digest(blob))
        self.assertEqual(self.build()[1], blob)
        self.assertNotIn("closing", self.before)

    def test_only_a_verified_lag_can_open_the_preview_path(self):
        for name in ("stocks", "Feeds", "stock_day", "sync_closing_quotes", "sync_events", "Actions", "screening"):
            self.enterContext(patch.object(screener, name))
        self.enterContext(patch.object(screener.quote_identity, "migrate"))
        self.enterContext(patch.object(screener.market_cap, "screen_data_source",
                                       return_value=({}, self.day, "Nasdaq")))
        self.enterContext(patch.object(screener.screen_publication, "recover"))
        screener.stock_day.return_value = self.day
        screener.stocks.return_value = {}
        screener.sync_closing_quotes.return_value = self.pending.quotes
        manifest = dict(through=self.base, hashes={"split": "checked"})
        screener.Actions.return_value = SimpleNamespace(through=self.base, info=manifest)
        def run(online=True):
            screener.execute(self.snapshot, root=self.root, online=online, progress=lambda _: None)
        screener.sync_events.return_value = manifest
        with self.assertRaises(screener.ActionsPending) as ctx:
            run()
        self.assertIs(ctx.exception.quotes, self.pending.quotes)
        for online, error in [(False, None), (True, ValueError("bad ledger"))]:
            screener.sync_events.side_effect = error
            with self.assertRaises(ValueError) as failed:
                run(online)
            self.assertNotIsInstance(failed.exception, screener.ActionsPending)
        screener.screening.assert_not_called()

    def test_never_bridge_a_holiday_gap_to_the_wrong_session_or_cross_a_later_close(self):
        for now in [self.now.replace(hour=21, minute=29), self.now.replace(day=29)]:
            with self.subTest(now=now), self.assertRaises(ValueError):
                preview.build(self.snapshot, self.status, self.pending, self.before, now)
        for changes in [dict(asof="2026-12-23"), dict(version=3), dict(update={}), dict(source=""),
                        dict(closing=dict(step=3, version=3))]:
            with self.subTest(data=changes), self.assertRaises(ValueError):
                preview.build(self.snapshot, self.status, self.pending, dict(self.before, **changes), self.now)
        self.snapshot.directory_day = self.base
        with self.assertRaises(ValueError):
            self.build()

    def test_quote_cannot_invent_a_bar_or_override_a_conflict(self):
        for changes in [dict(volume=0), dict(volume=2300), dict(securityId="old"), dict(price=12),
                        dict(time=self.day+" 15:59:59"), dict(asof=self.base)]:
            with self.subTest(data=changes), patch.dict(self.quote, changes), self.assertRaisesRegex(ValueError, "没有可核实"):
                self.build()
        for flag in ["conflicts", "zeroPending", "empty"]:
            with store.connect(self.db, write=True) as db:
                close_review.save(db, self.day, dict(self.review, **{flag: {"s:ABC": "missing"}}))
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "没有可核实"):
                self.build()
        with store.connect(self.db, write=True) as db:
            close_review.save(db, self.day, self.review)
            db.execute("UPDATE bars SET volume=0 WHERE seq=2")
            db.commit()
        with self.assertRaisesRegex(ValueError, "没有可核实"):
            self.build()

    def test_must_not_use_a_carried_sale_as_a_preview_anchor_or_new_price(self):
        for field in ("priorCloseDays", "missingTradeDays"):
            for when in (self.base, self.day):
                with patch.dict(self.snapshot.items["s:ABC"], {field: [when]}):
                    with self.assertRaisesRegex(ValueError, "没有可核实"):
                        self.build()
            with patch.dict(self.snapshot.items["s:ABC"], {field: ["2025-02-11"]}):
                self.assertEqual(self.build()[0]["stocks"], 1)

    def test_does_not_cross_an_identity_or_trade_gap(self):
        with patch.dict(self.prior, {"s:ABC": SimpleNamespace(sid="retired")}), self.assertRaises(ValueError):
            self.build()
        with patch.object(self.issue, "status", "待核"), self.assertRaises(ValueError):
            self.build()
        self.snapshot.trades["s:ABC"].pop(0)
        with self.assertRaisesRegex(ValueError, "没有可核实"):
            self.build()

    def test_preview_reuses_the_frozen_market_and_does_not_acknowledge_a_screen(self):
        sender = Mock()
        active = {"site": "old", "api": "api", "d0": "d", "q20264-0": "q", "h0": "h"}
        state = dict(revision="base", active=active, info=self.before, inventory=[])
        sender.state.return_value = state
        sender.block.side_effect = lambda slot, blob, stamp: once.blocks.digest(blob)
        sender.publish.return_value = "new"
        path = self.root / "updates" / "cloud-progress.json"
        saved = dict(lastSuccess=dict(day=self.base), pendingPublish=dict(day=self.day))
        save_json(path, saved)
        def publish():
            return once.publish_preview(sender, self.snapshot, self.status, self.pending, "b"*40, self.now)
        with patch.object(once.screener, "strategies"), patch.object(once.blocks, "site_block", return_value=b"site"):
            result = publish()
            _, info, current = sender.publish.call_args.args
            self.assertEqual(info["asof"], self.base)
            self.assertEqual(info["closing"]["day"], self.day)
            self.assertEqual(info["screen"], self.before["screen"])
            self.assertEqual(result["blocks"], 2)
            self.assertEqual({k: current[k] for k in active if k != "site"}, {k: active[k] for k in active if k != "site"})
            self.assertEqual(current["closing"], info["closing"]["digest"])
            for k, v in saved.items():
                self.assertEqual(read_json(path)[k], v)
            sender.state.return_value = dict(revision="new", info=info, active=current,
                inventory=[dict(slot=k, digest=v, stamp="") for k, v in current.items()])
            self.assertEqual(publish()["blocks"], 0)
            sender.publish.assert_called_once()
            self.snapshot.refreshed = lambda: None
            with self.assertRaisesRegex(ValueError, "发生变化"):
                publish()
            sender.publish.assert_called_once()
            once.upload(sender, sender.state.return_value, dict(self.before, asof=self.day), [])
            self.assertNotIn("closing", sender.publish.call_args.args[2])
