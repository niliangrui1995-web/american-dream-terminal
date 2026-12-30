"""Deterministic offline differential checks for ranking, dates, actions, identity filters and SQL."""
import math
from datetime import timedelta
from fractions import Fraction
import random
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

import numpy as np

import corporate_actions
import daily_store
import daily_update
import market_cap
import price_basis
import screener


class DifferentialTests(unittest.TestCase):
    def test_all_2026_sessions_preserve_preclose_and_halfday_boundaries(self):
        schedule = daily_update.session_hours("2026-01-02", 2026)
        seen_early = weekend = spring = autumn = False
        for i, (d, opening, closing) in enumerate(schedule):
            if d[:4]!="2026":
                continue
            prior = schedule[i-1]
            threshold = closing + timedelta(minutes=30)
            _, old, due = daily_update.calendar("2026-01-02", threshold-timedelta(microseconds=1))
            self.assertEqual((old, due), (prior[0], threshold))
            books, latest, next_due = daily_update.calendar("2026-01-02", threshold)
            self.assertEqual((books[d], latest), (closing, d))
            following = schedule[i+1]
            marks = daily_update.checkpoints("2026-01-02", threshold, closing, next_due)
            expected = tuple(int(t.timestamp()) for t in (threshold, closing+timedelta(hours=2),
                closing+timedelta(hours=9), following[1]-timedelta(hours=1)))
            self.assertEqual(marks, expected)
            # Calendar transitions are checked on every session. Build separate
            # intraday fetch calendars only for early closes, DST and month-ends.
            if (closing.astimezone(daily_update.ET).hour==13 or opening.hour!=prior[1].hour
                    or d[5:7]!=following[0][5:7]):
                self.assertTrue(market_cap._fetch_window(threshold,d))
                self.assertFalse(market_cap._fetch_window(opening, prior[0]))
                self.assertTrue(market_cap._fetch_window(opening-timedelta(microseconds=1), prior[0]))
            seen_early |= closing.astimezone(daily_update.ET).hour==13
            weekend |= (following[1]-opening).days>=3
            spring |= opening.hour < prior[1].hour
            autumn |= opening.hour > prior[1].hour
        self.assertTrue(all([seen_early, weekend, spring, autumn]))

    def test_multiperiod_ranks_match_exact_fractions_after_holds_and_missing_prices(self):
        rng = np.random.default_rng(721)
        price = rng.integers(1, 200001, size=(420, 21)).astype(float)
        price[rng.random(price.shape)<.03] = np.nan
        price[:,3]=price[:,1]
        breaks = np.cumsum(rng.random(price.shape)<.0015, axis=0)
        for span in (50,120,250):
            result = screener.strength(price, breaks, span)
            self.assertTrue(np.all(result[:span]==-1))
            for i in range(span,len(price)):
                ret={k:Fraction(int(a),int(b)) for k,(a,b) in enumerate(zip(price[i],price[i-span]))
                    if np.isfinite(a+b) and breaks[i,k]==breaks[i-span,k]}
                want=[-1]*price.shape[1]
                if len(ret)>1:
                    for k,value in ret.items():
                        numerator = 500*sum((x<value)+(x<=value) for x in ret.values())-500
                        want[k] = math.floor(Fraction(numerator,len(ret)-1)+Fraction(1,2))
                self.assertEqual(result[i].tolist(),want)

    def test_random_incremental_splits_and_dividends_price_volume_conservation(self):
        rng=random.Random(2718)
        days=[d for d,_ in daily_update.sessions('2025-01-02',2025) if d >= '2025-01-02'][:40]
        with TemporaryDirectory() as tmp:
            for _ in range(150):
                book=corporate_actions.Actions(Path(tmp));book.through=days[-1]
                steps={i:rng.choice((.5,2.,1/3,3.)) for i in rng.sample(range(1,len(days)),5)}
                cash={i:rng.uniform(.05, .15) for i in rng.sample(range(1,len(days)),6)}
                # Source is post-event, in each day's then-current share units.
                p=[90.]
                for i,d in enumerate(days[1:],1):
                    if i in steps:book.splits['QA'][d]=steps[i]
                    if i in cash:
                        book.cash['QA'][d]=cash[i]*math.prod(f for j,f in steps.items() if j>i)
                    p.append(p[-1]*steps.get(i,1)-cash.get(i,0))
                if min(p)<=0:continue
                a=np.asarray(p)
                plan=price_basis.checked_plan(book,'QA',days,a,a,np.full(len(a),100.),days[0])
                self.assertFalse(plan.issues)
                pf,vf=plan.arrays(len(a))
                np.testing.assert_allclose(a*pf,p[-1],rtol=1e-12)
                np.testing.assert_allclose(vf,[math.prod(1/f for j,f in steps.items() if j>i) for i in range(len(p))],rtol=1e-12)
                # A frozen earlier snapshot with a newer action ledger must
                # conserve returns in its own last observation's share units.
                for n in (10, 21, 35):
                    prefix=price_basis.checked_plan(book,'QA',days[:n],a[:n],a[:n],np.full(n,100.),days[0])
                    self.assertFalse(prefix.issues)
                    np.testing.assert_allclose(a[:n]*prefix.arrays(n)[0],a[n-1],rtol=1e-12)

    def test_sql_retries_and_late_writes_match_sorted_reference(self):
        rng=random.Random(424)
        days=[d for d,_ in daily_update.sessions('2025-01-02',2025) if d >= '2025-01-02'][:54]
        rng.shuffle(days)
        reference={}
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'daily.sqlite3'
            with daily_store.connect(path,write=True) as db:
                for i,day in enumerate(days):
                    bars=[]
                    for symbol in rng.sample(['s:QA','s:QB','s:QC'],2):
                        price=rng.randint(1,1000)
                        bars.append(daily_store.DailyBar(symbol,day,price,price,price,price,100,'qa'))
                        reference.setdefault(symbol,[]).append((day,price))
                    for n in (len(bars),0):
                        self.assertEqual(daily_store.append(db,day,bars*2,{b.ticker for b in bars}),n)
                    if not i%11:
                        seq,actual=daily_store.new_closes(path)
                        self.assertEqual(seq,2*(i+1))
                        for symbol,seen in reference.items():
                            self.assertEqual(actual[symbol], (len(seen),sorted(seen)[-21:],min(seen)[0]))
            for symbol,seen in reference.items():
                rows=daily_store.read_rows(symbol,path=path)
                self.assertEqual([(r[0],r[4]) for r in rows],sorted(seen))

if __name__ == "__main__":
    unittest.main()
