"""Identity and vintage tests. All fixtures are synthetic and offline."""
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

import daily_store as store
import point_in_time as history
import security_master as master
from price_basis import checked_plan, last_pair


def directory(name="Example Class A", venue="Q", ticker="X"):
    return {"s:"+ticker: dict(name=name, category="equity_candidate", exchange_code=venue)}


class Registry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name)/"prices.db"
        self.original = {**directory(), **directory("Example Class B", ticker="Y")}
        self.references = {("X","Nasdaq"):123, ("Y","Nasdaq"):123}
        self.before = master.observe(self.db, "2025-04-01", self.original, self.references)

    def test_two_classes_same_filer_stay_distinct_and_ids_persist(self):
        a, b = self.before["s:X"], self.before["s:Y"]
        self.assertEqual(a.cik, b.cik)
        self.assertNotEqual(a.sid,b.sid)
        today = master.observe(self.db, "2025-04-02", self.original, self.references)
        self.assertEqual(a.sid, today["s:X"].sid)
        self.assertEqual(master.directory(self.db, "2025-04-01", exact=True)[1], self.before)
        self.assertEqual(master.directory(self.db, "2025-03-31")[1], {})
        self.assertFalse(master.directory(self.db,"2025-04-03",exact=True)[1])

    def test_forbid_same_code_different_issuer_even_if_name_unchanged(self):
        refs = dict(self.references)
        refs["X","Nasdaq"] = 789
        now = master.observe(self.db, "2025-04-02", self.original, refs)
        self.assertEqual(now["s:X"].status, master.CIK_CHANGE)
        self.assertTrue(master.blocked(now, "s:X", "2025-04-02"))
        self.assertFalse(master.blocked(now, "s:Y", "2025-04-02"))
        self.assertFalse(master.blocked(now, "i:X", "2025-04-02"))
        self.assertEqual(master.directory(self.db,"2025-04-01")[1]["s:X"].cik,123)

    def test_incomplete_or_inconsistent_day_cannot_replace_directory(self):
        with self.assertRaises(ValueError):
            master.observe(self.db,"2025-04-01",directory("Other"))
        with self.assertRaises(ValueError):
            master.observe(self.db,"2025-04-02",directory())
        with self.assertRaisesRegex(ValueError, "SEC"):
            master.observe(self.db,"2025-04-01",self.original,{("X","Nasdaq"):443})
        self.assertEqual(master.directory(self.db)[1], self.before)

    def test_delisting_and_reappearance_are_not_a_continuation(self):
        changed = {**directory(ticker="Z"), "s:Y":self.original["s:Y"]}
        master.observe(self.db,"2025-04-02",changed)
        self.assertEqual(master.directory(self.db)[1]["s:X"].status, master.ABSENT)
        later = master.observe(self.db,"2025-04-03",self.original)
        self.assertEqual(later["s:X"].status, master.RETURNED)
        self.assertEqual(later["s:Y"].status, "")
        self.assertEqual(later["s:Z"].status, master.ABSENT)

    def test_name_change_held_then_confirmed_new_issue_excludes_earlier_bars(self):
        changed = {**self.original,**directory("A New Company")}
        after = master.observe(self.db,"2025-04-02",changed)
        self.assertEqual(after["s:X"].status,master.DIFFERENT)
        with patch.dict(master.LISTINGS,{"X":("2025-04-03","A New Company","issuer filing")}):
            latest = master.observe(self.db,"2025-04-03",changed)
            self.assertNotEqual(latest["s:X"].sid, self.before["s:X"].sid)
            self.assertEqual(latest["s:X"].status,"")
        with store.connect(self.db,write=True) as db:
            with db:
                for day in ["2025-04-01","2025-04-03"]:
                    db.execute("""INSERT INTO bars(ticker,day,open,high,low,close,volume,source)
                                    VALUES('s:X',?,10,11,9,10,500,'fixture')""",(day,))
        self.assertEqual([r[0] for r in store.read_rows("s:X",path=self.db)],["2025-04-03"])
        self.assertEqual(store.new_closes(self.db)[1]["s:X"][0],1)

    def test_duplicate_sec_key_is_inconclusive(self):
        blob=json.dumps(dict(fields=["cik","name","ticker","exchange"],
                             data=[[111,"X","X","Nasdaq"],[333,"old","X","Nasdaq"]]))
        self.assertEqual(master.parse_sec(blob),{})

    def test_missing_bar_requires_explicit_evidence_of_no_trade_before_ranking(self):
        day="2025-04-01"
        pool={k[2:]:dict(id=k,securityId=r.sid,last=day) for k,r in self.before.items()}
        snap=SimpleNamespace(directory_day=day,issues=self.before,dbfile=self.db)
        history.check_membership(snap,day,pool)
        pool["X"]["last"]="2025-03-31"
        with self.assertRaisesRegex(ValueError,"暂停发布"):
            history.check_membership(snap,day,pool)
        with store.connect(self.db,write=True) as db:
            with db:
                db.execute("INSERT INTO checked VALUES(?, 's:X','quote','empty',1)",(day,))
        history.check_membership(snap,day,pool)
        pool["X"]["securityId"]=pool["Y"]["securityId"]
        with self.assertRaisesRegex(ValueError,"身份不匹配"):
            history.check_membership(snap,day,pool)

    def test_preview_lists_the_same_gaps_it_counts_and_rechecks_the_symbols(self):
        day = "2025-04-01"
        pool = {k[2:]: dict(id=k, securityId=r.sid, last="2025-03-31") for k, r in self.before.items()}
        snap = SimpleNamespace(directory_day=day, issues=self.before, dbfile=self.db)
        new = ("ZZZ.V", "AAA.V")
        expected = ["AAA.V", "X", "Y", "ZZZ.V"]
        self.assertEqual(history.membership_gaps(snap, day, pool, pending=new), expected)
        self.assertEqual(history.check_membership(snap, day, pool, preview=True,
                                                  pending=new, expected=expected), len(expected))
        with self.assertRaisesRegex(ValueError, "明细已变化"):
            history.check_membership(snap, day, pool, preview=True, pending=new, expected=[*expected[:-1], "Z"])
        with store.connect(self.db, write=True) as db, db:
            db.execute("INSERT INTO checked VALUES(?, 's:X','quote','empty',1)", (day,))
        pool["Y"]["last"] = day
        self.assertEqual(history.membership_gaps(snap, day, pool, pending=new), ["AAA.V", "ZZZ.V"])
        self.assertEqual(history.membership_gaps(snap, day, pool), [])

    def test_release_requires_current_identity_evidence_and_non_overlapping_dates(self):
        changed = {**self.original,**directory("New Class A")}
        after = master.observe(self.db,"2025-04-02",changed,{("X","Nasdaq"):298})
        row = store.DailyBar("s:X","2025-04-02",10,11,9,10,50,"fixture")
        with store.connect(self.db,write=True) as db:
            self.assertEqual(store.append(db,row.day,[row],{"s:X"}),0)
        args = dict(expected_id=after["s:X"].sid, expected_name="New Class A",
                    new_issue=True, effective=row.day, evidence="https://example.org/issuer")
        for bad in [dict(expected_id="invalid"),dict(expected_name="Old name"),
                    dict(new_issue=False),dict(effective="2025-04-01"),dict(evidence="")]:
            with self.assertRaises(ValueError):
                master.resolve(self.db,"s:X",**{**args,**bad})
        sid=master.resolve(self.db,"s:X",**args)
        self.assertNotEqual(sid,self.before["s:X"].sid)
        self.assertEqual(master.directory(self.db,"2025-04-01",exact=True)[1]["s:X"],self.before["s:X"])
        with store.connect(self.db,write=True) as db:
            self.assertEqual(store.append(db,row.day,[row],{"s:X"}),1)
        self.assertEqual(master.observe(self.db,"2025-04-03",changed)["s:X"].sid,sid)

    def test_verified_name_change_retains_id_and_prior_editions(self):
        changed = {**self.original,**directory("Example Renamed Class A")}
        after = master.observe(self.db,"2025-04-02",changed,self.references)
        sid=master.resolve(self.db,"s:X",expected_id=after["s:X"].sid,
            expected_name="Example Renamed Class A",new_issue=False,effective="2025-04-02",
            evidence="https://example.org/issuer")
        self.assertEqual(sid,self.before["s:X"].sid)
        self.assertEqual(master.directory(self.db,"2025-04-01")[1]["s:X"].name,"Example Class A")
        later=master.observe(self.db,"2025-04-03",changed,self.references)
        self.assertFalse(later["s:X"].status)


class FutureUpdate(unittest.TestCase):
    def test_delayed_or_future_directory_never_relabeled_as_the_trading_day(self):
        from daily_update import DailyUpdater
        from test_updates import FakeFeeds, fixture, utc
        import market_snapshot
        import terminal
        import threading
        for directory_day in ("2026-12-24","2026-12-29"):
            with self.subTest(directory_day=directory_day), tempfile.TemporaryDirectory() as temp:
                folder=Path(temp)
                path=folder/"updates/daily.sqlite3"
                with patch.multiple(market_snapshot,DATA=folder,FILES=fixture(folder)):
                    original={"s:AAPL":dict(name="Apple Inc.",category="equity_candidate",exchange_code="Q"),
                              "s:ABR$D":dict(name="Example D",category="preferred",exchange_code="N")}
                    master.observe(path,"2026-12-24",original)
                    feed=FakeFeeds(threading.Event(),path.parent)
                    feed.listings=lambda:(directory_day,original)
                    worker=DailyUpdater(terminal.Snapshot(path),lambda:None,
                                        directory=original,feeds=lambda *_:feed)
                    worker.run(utc("2026-12-28T21:30"))
                    self.assertEqual(master.directory(path)[0],"2026-12-24")
                    self.assertEqual(set(worker.status()["identityHolds"]),set(original))
                    self.assertEqual(store.read_rows("s:AAPL",path=path),[])
                    self.assertTrue(store.read_rows("i:SPX",path=path))

    def test_directory_change_blocks_only_conflicted_symbol_after_restart(self):
        import threading
        from daily_update import DailyUpdater
        from test_updates import FakeFeeds, fixture, utc
        import market_snapshot
        import terminal
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            path=folder/"updates/daily.sqlite3"
            files=fixture(folder)
            with patch.multiple(market_snapshot,DATA=folder,FILES=files):
                original={"s:AAPL":dict(name="Apple Inc.",category="equity_candidate",exchange_code="Q"),
                          "s:ABR$D":dict(name="Example D",category="preferred",exchange_code="N")}
                changed={**original, "s:AAPL":dict(original["s:AAPL"],name="A different company")}
                snap = terminal.Snapshot(path)
                feed=FakeFeeds(threading.Event(),path.parent)
                feed.listings=lambda:("2026-12-28",changed)
                worker=DailyUpdater(snap,lambda:None,directory=original,feeds=lambda *_:feed)
                worker.run(utc("2026-12-28T21:30"))
                self.assertEqual(master.directory(path,"2026-12-24",exact=True),("",{}))
                self.assertEqual(worker.status()["identityHolds"],["s:AAPL"])
                newer=terminal.Snapshot(path)
                self.assertTrue(newer.items["s:AAPL"]["identityIssue"])
                self.assertEqual(newer.items["s:AAPL"]["last"],"2026-12-24")
                self.assertEqual(newer.items["s:ABR$D"]["last"],"2026-12-28")
                self.assertEqual(len(json.loads(newer.bars("s:AAPL")[0])["rows"]),1)
                self.assertEqual(snap.refreshed().items,newer.items)
                self.assertEqual(newer.trades["s:AAPL"],[("2026-12-24",10,9)])
                self.assertEqual(worker.status()["stocks"],1)
                previous=newer.items["s:AAPL"]["securityId"]
                sid=master.resolve(path,"s:AAPL",expected_id=previous,expected_name="A different company",
                    effective="2026-12-28",new_issue=True,evidence="https://example.org/issuer")
                self.assertNotEqual(previous,sid)
                restarted=terminal.Snapshot(path)
                self.assertNotIn("s:AAPL",restarted.items)
                resumed=DailyUpdater(restarted,lambda:None,directory=original,feeds=lambda *_:feed)
                resumed.run(utc("2026-12-28T21:45"),force=True)
                new_snapshot=restarted.refreshed()
                row=new_snapshot.items["s:AAPL"]
                self.assertEqual((row["securityId"],row["first"],row["count"]),(sid,"2026-12-28",1))
                self.assertEqual(row["name"],"A different company")
                self.assertIsNone(row["prev"])
                self.assertEqual(len(new_snapshot.trades["s:AAPL"]),1)
                self.assertEqual(len(json.loads(new_snapshot.bars("s:AAPL")[0])["rows"]),1)
                self.assertEqual(terminal.Snapshot(path).items,new_snapshot.items)


class ReturnTests(unittest.TestCase):
    def test_cash_and_zero_placeholder(self):
        rows=[["2025-04-01", 10, 10, 10, 10, 50], ["2025-04-02", 10,10,10,10,0],
              ["2025-04-03", 9.5,10,9,9.5,80]]
        plan=SimpleNamespace(issues=[],usable_from="",arrays=lambda n:([.9,1.,1.],[1,1,1]))
        self.assertEqual(last_pair(rows,plan),["2025-04-03",9.5,10,9.,""])
        self.assertEqual(last_pair(rows[:2],plan)[:4],["2025-04-01",10,None,None])
        self.assertIsNone(last_pair(rows[1:2])[1])
        plan.issues=[["2025-04-03","unverified"]]
        self.assertIsNone(last_pair(rows,plan)[3])
        plan.usable_from="2025-04-03"
        self.assertEqual(last_pair(rows,plan)[2:4],[None,None])

    def test_action_date_and_conflicting_units_block_comparison(self):
        days = ["2025-04-01","2025-04-03"]
        for evt in [[1, .5, 2., "split","2025-04-02",.5],[1,.5,2., "split",days[1],.5],
                    [1, .8, 1., "cash",days[1],2.]]:
            actions = SimpleNamespace(factors=lambda *a:SimpleNamespace(events=[evt],issues=[]))
            test = checked_plan(actions,"X",days,[10.,10.],[10.,10.],[0.,20.],days[0])
            self.assertFalse(test.events)
            self.assertTrue(test.issues)

    def test_no_double_split_and_no_repeated_action(self):
        event=[1,.5,2., "split","2025-04-02",.5]
        def guard(events):
            return checked_plan(SimpleNamespace(factors=lambda *a:SimpleNamespace(events=events,issues=[])),
                 "X", ["2025-04-01","2025-04-02"], [10.,5.], [10.,5.], [20.,40.], "2025-04-01")
        self.assertEqual(guard([event]).events,[event])
        with self.assertRaises(ValueError):
            guard([event,event])
        with self.assertRaises(ValueError):
            guard([[1,.5,1., "split","2025-04-02",.5]])


class VintageTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.day="2025-04-01"
        self.timestamp=history.end_of(self.day)-100
        self.snapshot=SimpleNamespace(directory_day=self.day)
        self.pool={c:dict(id="s:"+c,name=c,category="equity_candidate",securityId="class-"+c)
                   for c in ("Y","X")}
        self.quotes={c:dict(asof=self.day,securityId="class-"+c)
                     for c in self.pool}
        self.payload=dict(day=self.day,generated=self.timestamp,signature="one",eventsThrough=self.day,
             rows=[dict(symbol=c,securityId="class-"+c,volume=100,close=10,
                        last=self.day,rps50=45.6,rps120=99.,rps250=None,
                        status="fail",issues=[]) for c in self.pool])

    def record(self):
        return history.publish(self.root,self.snapshot,self.pool,self.quotes,self.payload)

    def test_two_securities_of_the_same_issuer_keep_both_ranks(self):
        self.pool={s:dict(v,issuerCik=123) for s,v in self.pool.items()}
        self.payload["rows"][0]["rps50"]=12.3
        self.record()
        rows=history.replay(self.root,self.day)["rows"]
        self.assertEqual([(r["sid"],r["rps50"]) for r in rows],[("class-X",45.6),("class-Y",12.3)])

    def test_new_rank_history_uses_only_the_same_cap_threshold_and_validates_each_amount(self):
        floor = 5_000_000_000
        self.record()
        tomorrow = "2025-04-02"
        self.assertTrue(history.replay(self.root, self.day))
        self.assertIsNone(history.replay(self.root, self.day, minimum=floor))
        self.assertEqual(history.signature(self.root, tomorrow, minimum=floor), 0)
        for limit in (10_000_000_000, floor):
            self.payload.update(meta=dict(capUniverse=True, minMarketCap=limit, minListingYears=1), signature=str(limit))
            for i, row in enumerate(self.payload["rows"]):
                row["marketCap"] = limit + i
                row["first"] = self.pool[row["symbol"]]["first"] = "2024-04-01"
            edition = self.record()["edition"]
            self.assertEqual(history.signature(self.root, tomorrow, minimum=limit), edition)
            section = history.replay(self.root, self.day, minimum=limit)
            self.assertEqual([(r["symbol"], r["marketCap"]) for r in section["rows"]],
                             [("X", limit+1), ("Y", limit)])
        self.payload["rows"][1]["marketCap"] = floor - 1
        with self.assertRaisesRegex(ValueError, "市值"):
            self.record()
        db = sqlite3.connect(history.path(self.root))
        self.addCleanup(db.close)
        with db:
            db.execute("UPDATE cap_universes SET amounts=? WHERE edition=?",
                       (json.dumps([floor, floor+1]), edition))
        with self.assertRaisesRegex(ValueError, "市值"):
            history.replay(self.root, self.day, minimum=floor)
        self.assertEqual(history.replay(self.root, self.day, minimum=10_000_000_000)["id"], edition-1)

    def test_legacy_schema_migrates_verified_ranks_only_and_refuses_corruption(self):
        schema=history.MEMBERS.replace("volume REAL","obsolete INTEGER, volume REAL")
        db=sqlite3.connect(history.path(self.root))
        self.addCleanup(db.close)
        db.executescript(history.SCHEMA+schema)
        raw=("class-X","X","Example","pass",200,12.,4.,501,990,None,"old","old","old")
        with db:
            db.execute("INSERT INTO editions VALUES (1,?,?,?,?,?,?,?,?)",
                       (self.day,self.timestamp,"old",self.day,self.day,1,1,"corrupt"))
            db.execute("INSERT INTO members VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?)", raw)
        with self.assertRaisesRegex(ValueError,"快照"):
            history.initialize(db)
        self.assertEqual(db.execute("SELECT obsolete FROM members").fetchone()[0],200)
        with db:
            db.execute("UPDATE editions SET digest=?", (history.checksum([raw]),))
        history.initialize(db)
        history.initialize(db)
        row=history.replay(self.root,self.day)["rows"][0]
        self.assertNotIn("obsolete",row)
        self.assertEqual((row["volume"],row["rps50"],row["status"],row["reason"]),(12.,50.1,"observed",""))
        self.assertIsNone(row["source"])

    def test_known_at_and_removal_do_not_rewrite_history(self):
        self.assertEqual(self.record(), self.record())
        self.assertIsNone(history.replay(self.root,self.day,known_at=self.timestamp-1))
        self.assertEqual(history.signature(self.root,self.day),0)
        self.assertGreater(history.signature(self.root,"2025-04-02"),0)
        self.pool.pop("Y")
        self.payload["rows"].pop(0)
        self.payload.update(generated=self.timestamp+20,signature="two")
        self.record()
        old=history.replay(self.root,self.day,known_at=self.timestamp)["rows"]
        self.assertEqual([r["symbol"] for r in old],["X","Y"])
        self.assertEqual(old[0]["rps50"],45.6)
        self.assertEqual(len(history.replay(self.root,self.day)["rows"]),1)

    def test_no_undated_directory_forward_fill_or_tomorrows_quote(self):
        self.snapshot.directory_day = "2025-04-02"
        self.assertFalse(self.record()["membershipVerified"])
        self.assertIsNone(history.replay(self.root,self.day))
        self.quotes["X"]["asof"]="2025-04-02"
        with self.assertRaises(ValueError):
            self.record()
        self.quotes["X"].update(asof=self.day,securityId="former")
        with self.assertRaises(ValueError):
            self.record()
        self.quotes["X"].update(securityId="class-X",source="tencent_us",time=self.day+" 23:59:59")
        with self.assertRaisesRegex(ValueError,"可用时间"):
            self.record()

    def test_historical_rank_requires_same_identity_and_split_adjusted_volume(self):
        self.record()
        dates=np.array([self.day,"2025-04-02","2025-04-03"],dtype=object)
        x={"v":np.array([200., 200., 100.])}
        ranks={n:np.full((3,1),-1,dtype=np.int16) for n in history.PERIODS}
        row=dict(last=dates[-1],volume=100,shareSteps=[["2025-04-02",.5]])
        def fill(item):
            return history.load_inputs(self.root,{"X":item},[row],dates,np.arange(3),[0,3],x,ranks)
        self.assertEqual(fill(self.pool["X"])["priorDays"],1)
        span = fill(self.pool["X"])
        self.assertEqual((span["possiblePrior"],span["gapsSinceFirst"],span["lastGap"]), (2,1,"2025-04-02"))
        self.assertEqual(history.history_span(dates, ["2025-04-02"])["gapsSinceFirst"], 0)
        self.assertIsNone(history.history_span(dates, [])["firstPrior"])
        self.assertEqual(set(x),{"v"})
        self.assertEqual(ranks[50][0,0],456)
        self.assertEqual(ranks[120][0,0],990)
        self.assertEqual(ranks[250][0,0],-1)
        ranks[50].fill(-1)
        fill(dict(self.pool["X"],securityId="different"))
        self.assertEqual(ranks[50][0,0],-1)
        x["v"][0]=50.
        fill(self.pool["X"])
        self.assertEqual(ranks[50][0,0],-1)

    def test_bad_archive_detected(self):
        self.record()
        db=sqlite3.connect(history.path(self.root))
        try:
            with db:
                db.execute("UPDATE members SET volume=volume+1 WHERE symbol='X'")
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError,"快照内容"):
            history.replay(self.root,self.day)

    def test_certified_import_old_symbol_duplicate_and_calendar_guards(self):
        import hashlib
        from daily_update import sessions
        from import_history import HEADINGS, load
        listed = self.root/"listed.csv"
        manifest = self.root/"manifest.json"
        raw = ",".join(HEADINGS)+"\n"+(
            "EXT-former,T,Former Company,20,250,10,10,10,5000000000,2024-04-01\n"
            "EXT-active,A,Active Company,20,250,11,10,9,5100000000,2021-01-04\n"
            "EXT-halted,C,Halted Company,,0,,,,5000000000,2023-02-01\n"
            "EXT-small,S,Small Company,50,250,11,10,9,4999999999,2022-04-04\n"
            "EXT-unknown,U,Unknown Cap Company,60,500,11,10,9,,2021-01-05\n"
            "EXT-new,N,Young Company,60,500,11,10,,6000000000,2024-04-02\n")
        listed.write_bytes(raw.encode())
        dates = [d for d,_ in sessions("2023-11-01",2025) if d <= self.day]
        spec=dict(sha256=hashlib.sha256(listed.read_bytes()).hexdigest(),count=6,
                  source_url="https://example.org/source",price_basis="forward_to_day",
                  date_et=self.day,available_at=self.day+"T17:00:00-04:00",universe="us_equities_as_of",
                  dates={str(n):dates[-n-1] for n in history.PERIODS})
        def run(**changes):
            manifest.write_text(json.dumps({**spec,**changes}),encoding="utf-8")
            return load(self.root,listed,manifest,dbfile=self.root/"local.db")
        for bad in [dict(dates={**spec["dates"],"50":self.day}),dict(count=2),
                    dict(sha256="wrong"),dict(available_at=self.day+"T09:30:00-04:00"),
                    dict(price_basis="total_return"), dict(universe="current_survivors")]:
            with self.assertRaises(ValueError):
                run(**bad)
        self.assertEqual(run()["traded"],2)
        self.assertEqual(run()["edition"],1)
        result = history.replay(self.root,self.day)
        rows = {r["symbol"]:r for r in result["rows"]}
        self.assertEqual(set(rows), {"A", "T", "C"})
        self.assertEqual(result["minMarketCap"], 5_000_000_000)
        self.assertEqual(result["minListingYears"], 1)
        self.assertEqual(rows["T"]["first"], "2024-04-01")
        self.assertEqual(rows["T"]["rps50"],100.)
        self.assertEqual(rows["T"]["rps120"],50.)
        self.assertEqual(rows["T"]["rps250"],0.)
        self.assertEqual(rows["T"]["volume"],250.)
        self.assertIsNone(rows["C"]["close"])
        self.assertIsNone(rows["C"]["rps50"])
        bad = raw.replace("EXT-active,A","EXT-active,T")
        listed.write_bytes(bad.encode())
        with self.assertRaises(ValueError):
            run(sha256=hashlib.sha256(listed.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
