"""A screen must respect late dated counter-evidence even without running the updater."""
from datetime import timedelta
import hashlib
import json
import os
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import close_review
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
import market_cap
from market_sessions import session_close
import point_in_time as history
import screen_data
import screen_inputs
import screener
import security_master as ids
import session_evidence
from test_support import start_case
import test_close_review as close_cases
import test_dataset_integrity as data_cases
import test_screen_boundaries as boundary_cases
from test_market_cap import feed, quote
from test_updates import NEXT
import verify_screen


class LateNasdaqTests(unittest.TestCase):
    def setUp(self):
        self.stage = start_case(self, close_cases.StagedScreen())
        self.case = self.stage.case
        self.root, self.snap, self.day = self.stage.root, self.stage.snap, self.stage.day
        self.stage.stage(4, market="ready")
        manifest = self.root / "sources/events.json"
        screen_data.save_json(manifest, dict(screen_data.read_json(manifest), finalCheck=self.day))

    def update(self, *, price=None, volume="4000", name=None, ipo=False, minute=31, **change):
        rows = []
        for key, item in self.case.items.items():
            target = key == "s:ZZXC"
            rows.append(quote(item["symbol"], name if target and name else item["name"],
                              price=price if target and price else f"${item['close']}",
                              volume=volume if target else "4000", cap="10000000000"))
        if ipo:
            rows.append(quote("IPO", "New Corp", price="$11", volume="113"))
        payload = feed(*rows, asof=self.day)
        captured = (session_close(self.day)+timedelta(minutes=minute)).isoformat()
        path = market_cap.cache_path(self.snap, self.day)
        batch = dict(day=self.day, captured=captured, verified=True,
                     sha256=hashlib.sha256(payload).hexdigest(), payload=payload.decode())
        screen_data.save_json(path.with_name("source.json"), dict(batch, **change))
        screen_data.save_json(path, market_cap._validate(self.snap, self.day, payload, captured=captured))

    def test_fresh_conflict_removes_rank_and_rechecks_if_source_changes(self):
        old = self.case.run_case()
        self.assertEqual(old["rows"][2]["status"], "pass")
        cases = ((dict(price="$200"), "收盘价"), (dict(volume="4121"), "成交量"),
                 (dict(price="$200", volume="4121"), "收盘价、成交量"))
        for minute, (args, fields) in enumerate(cases, 31):
            with self.subTest(fields=fields):
                self.update(minute=minute, **args)
                new = self.case.run_case()
                self.assertFalse(new["preliminary"])
                self.assertNotEqual(old["signature"], new["signature"])
                self.assertNotIn("ZZXC", {r["symbol"] for r in new["rows"]})
                proof = screen_data.read_json(close_review.late_path(self.root, self.day))["entries"]["s:ZZXC"]
                self.assertEqual("c" in proof, "收盘价" in fields)
                self.assertEqual("v" in proof, "成交量" in fields)
                self.assertEqual(new["samples"], {"50": 3, "120": 3, "250": 2})
                self.assertEqual(new["audit"]["ranked"], new["samples"])
                self.assertEqual(close_review.current(self.snap, self.day), dict(step=4, market="ready"))
        self.update(volume="4120", minute=34)
        self.assertEqual(self.case.run_case()["samples"], old["samples"])

    def test_independent_verification_catches_stale_ranking(self):
        self.update(price="$200")
        self.enterContext(patch.object(market_cap, "screen_data_source",
                                      return_value=({k: 5_000_000_000 for k in self.snap.items},
                                                    self.day, "Tencent")))
        with patch.object(market_cap, "screen_closes", return_value={}):
            stale = self.case.run_case()
        with self.assertRaisesRegex(ValueError, "排名不一致|行情核验条件"):
            verify_screen.verify(self.snap, root=self.root, source=self.case.src, report=stale)

    def test_untrusted_source_or_wrong_issue_cannot_challenge_the_ranking(self):
        for change in (dict(name="Another Corp"), dict(verified=False), dict(sha256="0"*64),
                       dict(day=self.case.days[-2]), dict(captured=self.day+"T10:00:00-05:00")):
            with self.subTest(change=change):
                self.update(price="$200", **change)
                report = self.case.run_case()
                self.assertEqual(report["samples"]["250"], 2 if "name" in change else 0)
                self.assertNotIn("ZZXC", {r["symbol"] for r in report["rows"]})
                self.assertFalse(close_review.late_path(self.root, self.day).exists())

    def test_fresh_positive_ipo_print_vetoes_outdated_empty_receipt(self):
        key = "s:IPO"
        self.snap.issues[key] = SimpleNamespace(status="", sid="IPO", category="equity_candidate", name="New Corp")
        self.stage.stage(4, market="ready", empty=[key])
        with store.connect(self.snap.dbfile, write=True) as db, db:
            db.execute("INSERT INTO checked VALUES(?,?,'quote','empty',1)", (self.day, key))
        self.update(ipo=True)
        qualified = self.case.run_case()
        self.assertFalse(qualified["preliminary"])
        self.assertNotIn("IPO", {r["symbol"] for r in qualified["rows"]})
        self.assertTrue(history.archived(self.root, qualified))
        with self.assertRaisesRegex(ValueError, "暂停发布"):
            history.check_membership(self.snap, self.day, screen_data.stocks(self.snap, self.root), pending=["IPO"])

    def test_verified_halt_cannot_outvote_a_late_positive_print(self):
        key = "s:IPO"
        self.snap.issues[key] = ids.Security(key, "IPO", "New Corp", "equity_candidate", "Q",
                                              None, self.day, "test")
        proof = dict(sid="IPO", symbol="IPO", name="New Corp", start=self.day, day=self.day)
        with store.connect(self.snap.dbfile, write=True) as db, db:
            db.execute("INSERT INTO metadata VALUES(?,?)", ("halts:"+self.day, json.dumps({"proofs": {key: proof}})))
        pool = screen_data.stocks(self.snap, self.root)
        self.assertEqual(history.check_membership(self.snap, self.day, pool, pending=["IPO"]), 0)
        self.update(ipo=True)
        self.assertEqual(history.check_membership(self.snap, self.day, pool, preview=True, pending=["IPO"]), 1)

    def test_legacy_batch_requires_matching_digest_even_after_equal_size_rewrite(self):
        self.update(price="$200")
        path = market_cap.cache_path(self.snap, self.day)
        raw = path.with_name("source.json")
        old = screen_data.read_json(raw)
        del old["verified"]
        screen_data.save_json(raw, old)
        with patch.object(market_cap, "cached_closes", wraps=market_cap.cached_closes) as read:
            for _ in range(3):
                self.assertEqual(market_cap.screen_closes(self.snap, self.day)["s:ZZXC"], (200.,4000))
            self.assertEqual(read.call_count, 1)
            stat = path.stat()
            path.write_bytes(path.read_bytes().replace(old["sha256"].encode(), b"0"*64))
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertFalse(market_cap.screen_closes(self.snap, self.day))
            self.assertEqual(read.call_count, 2)

    def test_receipt_identity_change_invalidates_the_screen_before_a_new_review(self):
        key = "s:IPO"
        self.snap.issues[key] = SimpleNamespace(status="", sid="new", category="equity_candidate", name="New Corp")
        self.stage.stage(4, market="ready", empty=[key])
        with store.connect(self.snap.dbfile, write=True) as db, db:
            db.execute("INSERT INTO checked VALUES(?,?,'quote','empty',1)", (self.day, key))
            db.execute("INSERT INTO checked VALUES(?,?,'quote_sid','retired',1)", (self.day, key))
        preview = self.case.run_case()
        self.assertFalse(preview["preliminary"])
        self.assertEqual(history.membership_gaps(self.snap, self.day, {}, pending=["IPO"]), ["IPO"])
        with store.connect(self.snap.dbfile, write=True) as db, db:
            db.execute("UPDATE checked SET result='new' WHERE source='quote_sid'")
        self.assertNotEqual(preview["signature"], screen_inputs.fingerprint(self.snap, self.root, self.case.src))
        self.assertEqual(history.membership_gaps(self.snap, self.day, {}, pending=["IPO"]), [])
        self.assertFalse(self.case.run_case()["preliminary"])

    def test_persisted_market_conflict_retained_when_nasdaq_matches(self):
        reason = "日文件与本地最高价不符"
        self.stage.stage(4, market="ready", conflicts={"s:ZZXC": reason})
        self.update()
        row = self.case.run_case()["rows"][2]
        self.assertIn(reason, row["issues"])
        self.assertIsNone(row["rps50"])


class LateRolloverTests(unittest.TestCase):
    def setUp(self):
        self.f = start_case(self, boundary_cases.DatedEvidenceTests())
        self.f.advance()  # An incremental day, not the retained base snapshot.
        self.data = self.f.root
        self.f.root = self.f.case.root = self.data / "screening"
        for name in ("sources", "closing_quotes"):
            shutil.copytree(self.data / name, self.f.root / name)
        self.f.case.strategy = self.f.root / "strategy.tdx"
        self.f.formula("REF(C,1)>180;")
        self.f.day = self.f.staged.day
        self.day = self.f.day
        self.sid = self.f.snap.items["s:ZZXC"]["securityId"]
        self.current = {k: v.copy() for k, v in self.f.snap.items.items()}
        self.path = close_review.late_path(self.f.root, self.day)

    def receive(self, **changes):
        LateNasdaqTests.update(self.f, **changes)

    def row(self, text="REF(C,1)>180;"):
        self.f.formula(text)
        report = self.f.case.run_case()
        self.assertFalse(report["preliminary"])
        self.assertEqual(report["audit"]["checked"], 3 * report["total"])
        return next((r for r in report["rows"] if r["symbol"] == "ZZXC"), None)

    def review(self, *, primary=0, sid=None, revision=0):
        """Use the real updater, raw cached response and four independently dated bars."""
        snap = self.f.snap
        state = SimpleNamespace(dbfile=snap.dbfile, files=snap.files, data_dir=self.data, original=self.current,
                                baseline=dict(snap.baseline, i=snap.baseline["s"]))
        owner = DailyUpdater(state, lambda: None, directory=self.current.copy())
        owner.identity_day = self.day
        refs = []
        for key, item in self.current.items():
            observed = sid if key == "s:ZZXC" and sid else item["securityId"]
            owner.identities[key] = ids.Security(key, observed, item["name"], item["category"], "Q",
                                                None, item["first"], "test")
            price = item["close"]
            refs.append(store.DailyBar(key, self.day, price, price+1, price-1,
                                       price+(primary if key == "s:ZZXC" else 0), 4000, "market"))
        with store.connect(snap.dbfile, write=True) as db, patch.object(store, "volume_version", return_value=revision):
            review = close_review.read(db, self.day)
            owner.review_day(db, self.day, 4, review, int(session_close(self.day).timestamp())+7200,
                             True, SimpleNamespace(references=refs), None)
            return close_review.read(db, self.day)

    def test_late_conflict_survives_rollover_without_changing_the_daily_database(self):
        self.receive(price="$200")
        before = close_review.current(self.f.snap, self.day)
        self.assertIsNone(self.row())
        self.assertEqual(close_review.current(self.f.snap, self.day), before)
        self.f.advance()
        row = self.row()
        self.assertEqual(row["status"], "review")
        self.assertIn(self.day, " ".join(row["issues"]))
        self.assertIsNone(row["values"][-1])
        self.assertEqual(self.row("REF(VOL,1)>0;")["status"], "pass")
        signature = self.f.signature()
        # A new market file, volume revision or another ticker's observation
        # cannot sign a receipt for the missing Nasdaq print.
        self.assertFalse(self.review(revision=7).get("screenReceipts"))
        self.assertEqual(signature, self.f.signature())
        self.assertEqual(self.row()["status"], "review")

    def test_same_day_revision_can_clear_an_objection_but_not_a_missing_print(self):
        self.receive(price="$200", volume="5000")
        self.assertIsNone(self.row())
        self.receive(name="Other Corp")
        self.assertIsNone(self.row())
        self.assertTrue({"c", "v"} <= screen_data.read_json(self.path)["entries"]["s:ZZXC"].keys())
        self.receive(volume="5000", minute=32)
        self.assertIsNone(self.row())
        self.assertEqual({"c", "v"} & screen_data.read_json(self.path)["entries"]["s:ZZXC"].keys(), {"v"})
        self.f.advance()
        self.assertEqual(self.row()["status"], "pass")
        self.assertEqual(self.row("REF(VOL,1)>0;")["status"], "review")

    def test_corrected_local_values_clear_only_the_corresponding_field(self):
        self.receive(price="$200", volume="5000")
        self.assertIsNone(self.row())
        self.f.advance()
        snap, root = self.f.snap, self.f.root
        pool = dict(sorted(screen_data.stocks(snap, root).items()))
        x = screen_inputs.market_rows(snap, pool, self.f.case.src)
        cuts = screen_inputs.validate_rows(x, len(pool))
        dates, t = screen_inputs.calendar_index(x["d"], self.f.staged.day)
        i = cuts[list(pool).index("ZZXC")+1]-2

        def mask():
            flags = screen_inputs.disputed_inputs(snap, root, pool, dates, x, t, cuts)
            return int(flags[i]) & screen_inputs.ALL_FIELDS

        self.assertEqual(mask(), screen_inputs.FIELDS["c"] | screen_inputs.FIELDS["v"])
        x["c"][i] = 200.
        self.assertEqual(mask(), screen_inputs.FIELDS["v"])
        x["v"][i] = 5000
        self.assertEqual(mask(), 0)

    def test_new_official_comparison_retains_independent_market_file_objections(self):
        self.receive(price="$200", volume="5000")
        self.assertIsNone(self.row())
        self.receive(minute=40)
        result = self.review(primary=1)
        self.assertIn("s:ZZXC", result["screenReceipts"])
        self.assertEqual(result["sourceFields"]["s:ZZXC"], {"market":["c"]})
        self.f.advance()
        self.assertEqual(self.row()["status"], "review")
        self.assertEqual(self.row("REF(VOL,1)>0;")["status"], "pass")

    def test_same_time_is_idempotent_but_cannot_withdraw_an_objection(self):
        self.receive(price="$200", minute=40)
        self.assertIsNone(self.row())
        proof = self.path.read_bytes()
        self.receive(minute=40)
        self.assertEqual(self.row()["status"], "review")
        self.assertFalse(self.review().get("screenReceipts"))
        self.assertEqual(self.path.read_bytes(), proof)
        self.receive(price="$200", minute=40)
        self.assertEqual(self.review()["sourceFields"]["s:ZZXC"], {"nasdaq": ["c"]})
        self.receive(minute=40)
        self.assertEqual(self.review()["sourceFields"]["s:ZZXC"], {"nasdaq": ["c"]})
        self.receive(minute=41)
        self.assertNotIn("s:ZZXC", self.review()["conflicts"])
        self.assertEqual(self.row()["status"], "pass")

    def test_official_receipt_rejects_older_batches_even_without_the_sidecar(self):
        self.receive(price="$200", minute=40)
        self.assertIsNone(self.row())
        self.receive(minute=50)
        result = self.review()
        self.assertFalse(result["conflicts"])
        self.path.unlink()
        for minute in (40, 50):
            self.receive(price="$200", minute=minute)
            row = self.row()
            # The restored batch no longer supplies a verified market cap.
            # Do not turn that separate restriction into a disputed price.
            self.assertIsNone(row)
            self.assertFalse(self.path.exists())
            reviewed = self.review(revision=minute)
            self.assertFalse(reviewed["conflicts"])
            self.assertEqual(reviewed["screenReceipts"], result["screenReceipts"])
        self.receive(price="$200", minute=51)
        self.assertIsNone(self.row())
        self.assertIn("s:ZZXC", self.review()["conflicts"])

    def test_daily_dispute_keeps_its_time_without_an_independent_screen(self):
        self.receive(price="$200", minute=40)
        self.assertIn("s:ZZXC", self.review()["conflicts"])
        self.receive(minute=35)
        self.assertIn("s:ZZXC", self.review()["conflicts"])
        self.receive(minute=41)
        self.assertFalse(self.review()["conflicts"])
        self.receive(price="$200", minute=40)
        self.assertFalse(self.review()["conflicts"])
        self.assertFalse(self.path.exists())

    def test_a_later_objection_with_the_same_price_moves_the_time_boundary(self):
        self.receive(price="$200", minute=31)
        self.assertIn("s:ZZXC", self.review()["conflicts"])
        self.assertIsNone(self.row())
        self.assertFalse(self.path.exists())
        self.receive(price="$200", minute=40)
        self.assertIsNone(self.row())
        self.receive(minute=35)
        self.assertIn("s:ZZXC", self.review()["conflicts"])
        self.f.advance()
        self.assertEqual(self.row()["status"], "review")

    def test_one_share_counterexample_preserves_the_zero_slot_after_rollover(self):
        with store.connect(self.f.snap.dbfile, write=True) as db:
            db.execute("""UPDATE bars SET volume=0,open=close,high=close,low=close
                          WHERE ticker='s:ZZXC' AND day=?""", (self.day,))
            db.commit()
        self.receive(volume="1")
        # Three verified caps and three valid bars. The zero slot is outside the pool.
        self.assertIsNone(self.row())
        self.assertEqual(screen_data.read_json(self.path)["entries"]["s:ZZXC"]["v"], [0., 1])
        self.f.advance()
        self.f.formula("REF(C,1)>180;", strict=False)
        row = self.f.result()["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertIn(self.day, " ".join(row["issues"]))
        self.assertIsNone(row["values"][-1])

    def test_empty_or_malformed_proof_cannot_clear_a_historical_objection(self):
        self.receive(price="$200")
        self.assertIsNone(self.row())
        self.f.advance()
        for invalid in ("{}", "null", "[]", "{"):
            with self.subTest(invalid=invalid):
                self.path.write_text(invalid, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "补充收盘证据"):
                    self.f.case.run_case()

    def test_only_a_new_same_issue_observation_acknowledges_the_exact_dispute(self):
        self.receive(price="$200", minute=40)
        self.assertIsNone(self.row())
        self.receive(minute=35)
        self.assertFalse(self.review().get("screenReceipts"))
        self.assertEqual(self.row()["status"], "review")
        self.receive(name="Other Corp", minute=45)
        self.assertFalse(self.review(revision=2).get("screenReceipts"))
        self.receive(minute=50)
        self.assertFalse(self.review(sid="retired").get("screenReceipts"))
        released = self.review()
        self.assertIn("s:ZZXC", released["screenReceipts"])
        stamp = self.f.signature()
        receipt = released["screenReceipts"]["s:ZZXC"]
        released["screenReceipts"]["s:ZZXC"] = dict(reversed(receipt.items()))
        with store.connect(self.f.snap.dbfile, write=True) as db:
            db.execute("UPDATE metadata SET value=? WHERE name=?", (json.dumps(released), "close:"+self.day))
            db.commit()
        self.assertEqual(stamp, self.f.signature())
        self.f.advance()
        self.assertEqual(self.row()["status"], "pass")
        stamp = self.f.signature()
        with store.connect(self.f.snap.dbfile, write=True) as db:
            close_review.save(db, self.day, released)
        self.assertEqual(stamp, self.f.signature())
        proof = screen_data.read_json(self.path)
        self.path.write_text(json.dumps(proof, sort_keys=True), encoding="utf-8")
        self.assertEqual(stamp, self.f.signature())
        self.assertEqual(self.row()["status"], "pass")
        record = proof["entries"]["s:ZZXC"]
        record["c"][1] = 215.
        proof["digest"] = close_review.evidence_digest([self.day, proof["entries"]])
        screen_data.save_json(self.path, proof)
        self.assertNotEqual(stamp, self.f.signature())
        self.assertEqual(self.row()["status"], "review")

    def test_earlier_issue_is_ignored_and_tampered_proofs_stop_release(self):
        self.receive(price="$200")
        self.assertIsNone(self.row())
        path = self.path
        self.assertEqual(screen_data.read_json(path)["entries"], {
            "s:ZZXC": {"securityId": self.sid, "c": [self.f.snap.items["s:ZZXC"]["close"], 200.],
                       "captured": (session_close(self.day)+timedelta(minutes=31)).timestamp()}})
        self.f.advance()
        self.f.snap.issues["s:ZZXC"].sid = self.f.snap.items["s:ZZXC"]["securityId"] = "new"
        self.f.case.save_caps(self.f.staged.day)
        self.assertEqual(self.row()["status"], "pass")
        stamp = self.f.signature()
        info = path.stat()
        path.write_bytes(path.read_bytes().replace(b"200.0", b"300.0"))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertNotEqual(stamp, self.f.signature())
        with self.assertRaisesRegex(ValueError, "补充收盘证据"):
            self.f.case.run_case()

    def test_changing_the_source_during_collection_cannot_stamp_a_mixed_batch(self):
        self.receive(price="$200")
        prepare = screener.prepare

        def replace(*args, **kwargs):
            result = prepare(*args, **kwargs)
            self.receive()
            return result

        with patch.object(screener, "prepare", side_effect=replace), self.assertRaisesRegex(ValueError, "发生变化"):
            self.f.case.run_case()
        self.assertFalse((self.f.root / "closing_quotes" / "nasdaq" / (self.day+".json")).exists())
        self.assertEqual(self.row()["status"], "pass")

    def test_independent_verification_rejects_a_release_that_ignored_an_earlier_conflict(self):
        self.receive(price="$200")
        self.assertIsNone(self.row())
        self.f.advance()
        with patch.object(screen_inputs, "_prior_late", return_value=()):
            obsolete = self.f.result()
        self.assertEqual(obsolete["rows"][2]["status"], "pass")
        obsolete["signature"] = self.f.signature()
        with self.assertRaisesRegex(ValueError, "ZZXC"):
            verify_screen.verify(self.f.snap, root=self.f.root, source=self.f.case.src, report=obsolete)

    def test_resolved_or_foreign_issue_cannot_revive_a_prior_objection(self):
        self.receive(price="$200")
        self.assertIsNone(self.row())
        self.receive(minute=32)
        self.assertEqual(self.row()["status"], "pass")
        self.f.advance()
        self.assertEqual(self.row()["status"], "pass")
        self.f.evidence(self.f.staged.day, conflicts={"s:ZZXC":"日文件与本地收盘价不符"},
                        conflictIds={"s:ZZXC":"retired"})
        self.assertEqual(self.row()["status"], "pass")


class EmptyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.f = start_case(self, data_cases.DatasetTests())
        self.key = "s:AAPL"
        self.db = self.enterContext(store.connect(self.f.db, write=True))
        with self.db:
            self.db.execute("INSERT INTO checked VALUES (?,?,'quote','empty',?)",
                            (NEXT, self.key, int(session_close(NEXT).timestamp()) + 86400))

    def resolve(self, new_issue):
        new = dict(name="Another Issuer Common Shares", category="equity_candidate", exchange_code="N")
        pending = ids.observe(self.f.db, NEXT, {**self.f.listings, self.key: new})[self.key]
        ids.resolve(self.f.db, self.key, expected_id=pending.sid, expected_name=new["name"],
                    effective=NEXT, new_issue=new_issue, evidence="https://example.invalid/change")
        self.snap = self.f.snapshot(self.f.db, data_dir=self.f.data)
        self.pool = screen_data.stocks(self.snap, self.f.data)
        self.pending = history.unrepresented(self.snap, self.f.data)
        self.owner = DailyUpdater(self.snap, lambda: None)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES('directory_day',?)", (NEXT,))
        self.owner.new_listings(self.db, None, NEXT, int(session_close(NEXT).timestamp()))

    def plan(self):
        close = session_close(NEXT)
        return SessionPlan(self.owner, self.db, NEXT, close, close+timedelta(hours=1), None)

    def gaps(self):
        return history.check_membership(self.snap, NEXT, self.pool, pending=self.pending, preview=True)

    def test_legacy_empty_cannot_cross_reissue_but_a_fresh_receipt_can(self):
        self.resolve(True)
        self.assertEqual(self.pending, ["AAPL"])
        self.assertEqual(self.gaps(), 1)
        plan = self.plan()
        self.assertIn(self.key, plan.want("quote"))
        plan.record([self.key], "quote", "empty", 3600)
        self.assertEqual(self.gaps(), 0)
        self.assertNotIn(self.key, self.plan().want("quote"))
        self.assertNotIn(self.key, session_evidence.no_trade(self.db, NEXT, self.f.book)[0])

    def test_confirmed_rename_does_not_invalidate_matching_receipt(self):
        self.resolve(False)
        self.assertEqual(self.snap.issues[self.key].sid, self.f.book[self.key].sid)
        self.assertEqual(self.gaps(), 0)
        self.assertNotIn(self.key, self.plan().want("quote"))


if __name__ == "__main__":
    unittest.main()
