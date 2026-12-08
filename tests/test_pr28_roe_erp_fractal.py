"""PR #28 production contracts exercised on offline, fabricated inputs."""

from dataclasses import asdict
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from backend.app.services.phase19_offline import forbid_http
from research.v2 import pr28_roe_erp_fractal as study


def day(n):
    return (date(2020, 1, 1) + timedelta(days=n)).isoformat()


def statement(kind, period, value, release=None, **kw):
    release = release or (date.fromisoformat(period) + timedelta(days=5)).isoformat()
    return study.Statement("X", kind, period, value, release, **kw)


def accounts(income, equity):
    return [statement(kind, period, value) for kind, rows in (("income", income), ("equity", equity))
            for period, value in rows.items()]


def pivot(kind, k, price, extreme=None, confirmed=None):
    return study.Pivot(kind, k, price, day(extreme or k), day(confirmed or k + 1))


class PR28(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())

    def tearDown(self):
        self.assertEqual(self.audit["market_http_requests"], 0)

    def test_rank_denominator_reversal(self):
        values = dict(zip("abcdefgh", [1, 2, 3, 4, None, None, None, None]))
        industries = dict(zip("abcdefgh", ["A", "A", "B", "B", "A", "B", None, None]))
        result = study.shrunk_ranks(values, industries)
        self.assertEqual((result["b"], result["c"]), (27/56, 29/56))
        self.assertLess(result["b"], result["c"])
        self.assertGreater(39/112, 33/112)
        self.assertEqual(result | {"e": None, "f": None, "g": None, "h": None},
                         study.shrunk_ranks(dict(reversed(list(values.items()))), industries))

    def test_finite_ties_and_independent_rank_domains(self):
        self.assertEqual(study.open_ranks(dict(a=3, b=7, c=None, d=float("nan"), e=float("inf"))),
                         dict(a=.25, b=.75, c=None, d=None, e=None))
        self.assertEqual(study.open_ranks(dict(a=7, b=3, c=7, d=None)),
                         dict(a=2/3, b=1/6, c=2/3, d=None))
        self.assertEqual(study.open_ranks(dict(a=None, b=7)), dict(a=None, b=.5))
        self.assertEqual(study.open_ranks({}), {})
        self.assertEqual(study.open_ranks(dict(a=7, b=7)), dict(a=.5, b=.5))
        ttm, change, total = study.quality_ranks(dict(a=1, b=2, c=None), dict(a=3, b=None, c=2),
                                                 dict(a="S", b="S", c=None))
        self.assertEqual(ttm, dict(a=.25, b=.75, c=None))
        self.assertEqual(change, dict(a=(.5+5*.75)/6, b=None, c=None))
        self.assertEqual(total, dict(a=(ttm["a"]+change["a"])/2, b=None, c=None))

    def test_ttm_and_single_quarter_math(self):
        q1, q2, p1, p2, prev = "2024-03-31", "2024-06-30", "2023-03-31", "2023-06-30", "2023-12-31"
        rows = accounts({q1:40, q2:60, p1:52, p2:70, prev:100}, dict.fromkeys((q1,q2,p1,p2), 100))
        out = study.roe_snapshot(rows, "2024-08-01")
        self.assertAlmostEqual(out.ttm, .90)
        self.assertAlmostEqual(out.change, .02)
        now, last, earlier = "2024-03-31", "2023-03-31", "2022-12-31"
        rows = accounts({now:-5, last:10, prev:40}, {now:100, last:100, prev:50, earlier:100})
        out = study.roe_snapshot(rows, "2024-05-01")
        self.assertAlmostEqual(out.ttm, .25)
        self.assertAlmostEqual(out.change, -5/75 - .1)
        out = study.roe_snapshot([r for r in rows if (r.kind, r.period) != ("equity", last)] +
                                 [statement("equity", last, -1)], "2024-05-01")
        self.assertIsNone(out.ttm)
        self.assertIsNone(out.change)

    def test_as_of_pair_staleness_and_annual_report(self):
        q3, q4, prev = "2024-09-30", "2024-12-31", "2023-12-31"
        rows = accounts({q3:50, "2023-09-30":30, prev:55}, {q3:100, "2023-09-30":100, prev:100})
        rows += [statement("income", q4, -20, "2025-03-10"), statement("equity", q4, 100, "2025-03-12")]
        self.assertEqual(study.roe_snapshot(rows, "2025-03-10").anchor, q3)
        for cutoff in ("2025-03-11", "2025-03-12"):
            out = study.roe_snapshot(rows, cutoff)
            self.assertEqual(out.anchor, q4)
            self.assertIsNone(out.ttm)
        self.assertEqual(study.roe_snapshot(rows, "2025-03-13").ttm, -.2)
        self.assertEqual(study.roe_snapshot(rows, "2025-07-29").ttm, -.2)
        self.assertIsNone(study.roe_snapshot(rows, "2025-07-30").ttm)

    def test_first_release_conflicts_and_historical_industry(self):
        p, previous = "2024-12-31", "2023-12-31"
        rows = accounts({p:1}, {p:100, previous:100})
        revised = statement("income", p, 20, "2025-01-06", update_flag="1")
        self.assertEqual(study.roe_snapshot(rows+[revised], "2025-02-01").ttm, .01)
        self.assertEqual(study.roe_snapshot(rows+[rows[0]], "2025-02-01").ttm, .01)
        clash = statement("income", p, 2)
        out = study.roe_snapshot(rows+[clash], "2025-02-01")
        self.assertIsNone(out.ttm)
        self.assertIn("first_release_conflict", str(out.reasons))
        unverified = study.Statement("X", "income", p, 1, None, ann_date="2025-01-05")
        self.assertIsNone(study.roe_snapshot([unverified]+rows[1:], "2025-02-01").ttm)
        fallback = study.Statement("X", "income", p, 1, None, ann_date="2025-01-05", evidence="archive")
        self.assertEqual(study.roe_snapshot([fallback]+rows[1:], "2025-02-01").anchor_sources["income"], "ann_date")
        history = [study.Industry("X", "old", "2020-01-01", "2020-01-01"),
                   study.Industry("X", "new", "2024-01-02", "2024-01-01")]
        self.assertEqual(study.industry_at(history, "2024-01-01"), "old")
        self.assertEqual(study.industry_at(history, "2024-01-02"), "new")
        self.assertIsNone(study.industry_at([], "2024-01-01"))

    def test_release_cutoff_late_and_units(self):
        date_ = "2025-03-10"
        pe = study.Valuation(date_, 10, "multiple", study.PE_SOURCE, date_+"T15:30:00+08:00", date_+"T15:30:00+08:00", "archive")
        debt = study.Valuation(date_, 2.10, "percent", study.YIELD_SOURCE, date_+"T17:30:00+08:00", date_+"T17:30:00+08:00", "archive")
        from dataclasses import replace
        self.assertIsNone(study.erp_at(date_, [pe], [debt], hour=15)[0])
        self.assertAlmostEqual(study.erp_at(date_, [pe], [debt])[0], .079)
        self.assertIsNone(study.erp_at(date_, [pe], [replace(debt, available_at="2025-03-11T09:00:00+08:00")])[0])
        self.assertIsNone(study.erp_at(date_, [pe], [replace(debt, unit="decimal")])[0])
        self.assertIsNone(study.erp_at(date_, [replace(pe, source="PIT300_ex688")], [debt])[0])
        self.assertIsNone(study.erp_at(date_, [pe, replace(pe, value=11)], [debt])[0])

    def test_erp_inclusive_window(self):
        self.assertIsNone(study.erp_ecdf([1.]*251))
        self.assertEqual(study.erp_ecdf([1.]*252), (252,252))
        self.assertEqual(study.erp_ecdf([99, 3, None, 1, 1], window=4, minimum=3), (2,3))
        self.assertEqual(study.erp_ecdf([2.]+[1.]*1260), (1260,1260))
        self.assertEqual(study.erp_ecdf([2.]+[1.]*1259), (1259,1260))
        self.assertIsNone(study.erp_ecdf([1.]*252+[None]))

    def test_unlock_memory_budget_and_restart(self):
        previous = "weak"
        results = []
        for count, value in (((4,5),101), ((3,5),99), (None,98), ((5,5),97.9)):
            previous = study.macro_transition(previous, "weak", count, value, 100, 100)[0]
            results.append(study.attack_budget(previous, 400)[0])
        self.assertEqual(results, [200, 200, 200, 0])
        self.assertEqual(study.macro_transition("unlocked_neutral","strong",None,90,100,None)[0], "strong")
        self.assertEqual(study.macro_transition("strong","weak",None,101,100,99)[0], "weak")
        self.assertEqual(study.macro_transition("weak","weak",(4,5),100,100,99)[0], "weak")
        self.assertEqual(study.macro_transition("weak","weak",(4,5),101,100,101)[0], "weak")
        self.assertEqual(study.attack_budget("unlocked_neutral", 45_000_000), (22_500_000,22_500_000))
        state = study.MacroLog()
        for i in range(199):
            self.assertFalse(state.step(day(i),150-i/4,1)["executable"])
        for i in range(199,260):
            state.step(day(i),150-i/4,1)
        resumed = study.MacroLog.restore(json.loads(json.dumps(state.rows)))
        for i in range(260,280):
            self.assertEqual(state.step(day(i),90+i/8,1), resumed.step(day(i),90+i/8,1))
        self.assertEqual(resumed.step(day(280),None,None)["state"], state.rows[-1]["state"])

    def test_confirmed_containment_and_all_prefixes(self):
        bars = [(12,10),(10,8),(11,9),(13,8.5),None,(12,9.5),(11,8.7),(14,8)]
        def replay(rows):
            geom = study.Geometry()
            for i, bar in enumerate(rows, 1):
                if bar:
                    geom.step(day(i), *bar)
            return geom.snapshot()
        full = study.Geometry()
        saved = []
        for i, bar in enumerate(bars, 1):
            if bar:
                full.step(day(i), *bar)
            saved.append(full.snapshot())
        for i, snapshot in enumerate(saved, 1):
            self.assertEqual(snapshot, replay(bars[:i]))
        self.assertEqual(saved[1][1], ())
        self.assertEqual(saved[2][1], (pivot("bottom",2,8,2,3),))
        self.assertEqual((saved[3][0][-1].high, saved[3][0][-1].low), (13,9))
        self.assertEqual(saved[3], saved[4])
        self.assertEqual(saved[-1][1][-1], pivot("top",3,13,4,7))
        first = study.Geometry()
        first.step(day(1), 12, 8)
        first.step(day(2), 11, 9)
        first.step(day(3), 12, 9)
        candle, = first.snapshot()[0]
        self.assertEqual((candle.high_at,candle.low_at), (day(1),day(2)))

    def test_structure_replaces_future_anchor_only(self):
        structure = study.Structure()
        bottom, top = pivot("bottom",2,90), pivot("top",6,110)
        structure.step(bottom,2)
        structure.step(top,2)
        old = structure.snapshot()
        for proposed, atr in ((pivot("bottom",7,103),2),(pivot("top",8,110),2),(pivot("top",8,113),20)):
            self.assertIsNone(structure.step(proposed,atr))
        replaced = structure.step(pivot("top",8,113),2)
        self.assertEqual(replaced.supersedes_id, top.event_id)
        self.assertEqual(old[-1],top)
        self.assertIsNone(structure.step(pivot("bottom",10,100),2))
        self.assertEqual(structure.step(pivot("bottom",12,110),2).pivot.center_k,12)
        self.assertEqual(structure.diagnostic(100)["state"], "not_ready")

    def test_adjustment_wilder_and_scale(self):
        points = [(102,98,100,1)]*15+[None,(51,49,50,2),(52.5,49.5,51,2)]
        def path(scale):
            tape = study.AdjustedTape()
            output = []
            for n,p in enumerate(points):
                if p:
                    h,l,c,f = p
                    output.append(tape.step(day(n),"open",h,l,c,f*scale))
                else:
                    output.append(tape.step(day(n),"suspended"))
            return tape, output
        tape, out = path(1)
        self.assertEqual((out[0].tr,out[0].atr),(4,None))
        self.assertIsNone(out[12].atr)
        self.assertEqual([(s.tr,s.atr) for s in out[13:17]], [(4,4),(4,4),(None,4),(4,4)])
        self.assertAlmostEqual(out[-1].atr,(13*4+6)/14)
        self.assertEqual(max(51-49,abs(51-100),abs(49-100)),51)
        self.assertAlmostEqual(path(3)[1][-1].atr,3*out[-1].atr)
        self.assertEqual(tape.step(day(19),"open").status,"gap")
        self.assertEqual(tape.step(day(20),"open",51,49,50,2).status,"blocked_after_gap")

    def test_ratchet_uses_raw_event_occurrence_and_live_atr(self):
        events = [pivot("bottom",3,111,4,7),pivot("bottom",8,100,8,10)]
        self.assertEqual(study.ratchet(90,day(5),day(9),events,4),90)
        self.assertAlmostEqual(study.ratchet(90,day(5),day(10),events,4),98.8)
        self.assertAlmostEqual(study.ratchet(98.8,day(5),day(11),events,2),99.4)
        self.assertAlmostEqual(study.ratchet(99.4,day(5),day(12),events,6),99.4)
        self.assertIsNone(study.ExitRound(day(5),5000,2,4).close(day(5),93,4,(),93))
        self.assertEqual(study.ExitRound(day(5),5000,2,2).close(day(5),93,2,(),93),day(5))

    def test_next_open_real_l3_partial_and_reentry(self):
        def simulate(scale):
            run = study.ExitRound(day(1),10000,scale,2*scale)
            self.assertIsNone(run.close(day(1),95*scale,2*scale,(),100*scale))
            self.assertEqual(run.close(day(2),94*scale,2*scale,(),100*scale),day(2))
            self.assertIsNone(run.sell(day(2),300,4800,4000,10**8,opened=True))
            self.assertIsNone(run.sell(day(3),300,4300,4300,10**8,opened=True))
            self.assertIsNone(run.sell(day(4),300,4400,4300,10**8,opened=False))
            self.assertEqual(run.close(day(4),97*scale,2*scale,(),100*scale),day(2))
            partial = run.sell(day(5),300,4200,4100,4200*150,opened=True)
            complete = run.sell(day(6),200,4100,4000,10**8,opened=True)
            self.assertEqual((partial.shares,complete.shares),(100,200))
            self.assertLess(partial.price,4200)
            reopened = study.ExitRound(day(7),4200,scale,2*scale)
            self.assertIsNone(reopened.triggered_at)
            return [asdict(partial),asdict(complete)]
        self.assertEqual(simulate(1),simulate(3))

    def test_random_future_suffix_and_canonical_output(self):
        rand = random.Random(28)
        closes = [120+rand.random() for _ in range(320)]
        def replay(closes, rows):
            state = study.MacroLog()
            for i, price in enumerate(closes):
                state.step(day(i),price,rows[i])
            return state.rows
        data = [rand.random() for _ in closes]
        full = replay(closes+[1e6]*20,data+[1e6]*20)
        for n in rand.sample(range(1,320),8):
            self.assertEqual(study.canonical(replay(closes[:n],data[:n])),study.canonical(full[:n]))

    def test_lock_registry_blocks_reopen_before_reader(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock = study.research_lock({"admitted": True}, {"fixture": "abc"})
            registry = root / "fixed"
            opened = []
            result = study.open_oos_once(registry, lock, lock, root/"out-a", lambda: opened.append(1) or {"passed":True})
            self.assertEqual(result, {"passed":True})
            with self.assertRaisesRegex(ValueError,"already opened"):
                study.open_oos_once(registry,lock,lock,root/"out-b",lambda: opened.append(2))
            broken = lock | {"evidence":{}}
            with self.assertRaisesRegex(ValueError,"research lock"):
                study.open_oos_once(root/"fresh",broken,lock,root/"out-c",lambda: opened.append(3))
            self.assertEqual(opened,[1])




    def test_real_account_c2_shadow_and_self_financing_paths(self):
        from types import SimpleNamespace
        import numpy as np
        from research.v2.pr28_experiment import ARMS, c2_replay, geometry_tapes, ledger_identity, shadow_exits

        def market(scale):
            days = [day(n) for n in range(23)]
            values = np.full((23,1),100.)
            values[15,0] = 90.
            shares = lambda seq: np.array(seq,dtype=int)[:,None]
            opening = shares([10000]*16 + [8800,9100,9500,9400,9300,9300,9300])
            opened = np.ones_like(values,dtype=bool)
            opened[17,0] = False
            lower = shares([8000]*16 + [8800,8000,8000,8000,8000,8000,8000])
            cap = shares([10**9]*18 + [9500*120,10**9,10**9,10**9,10**9])
            factor = np.full_like(values, float(scale))
            panel = dict(high=values+1,low=values-1,close=values,adj_factor=factor,
                         is_full_suspended=~opened,is_inferred_suspended=np.zeros_like(opened))
            stock = SimpleNamespace(codes=["600001.SH"], panel=panel, opened=opened, events={},
                                    terminal={}, transfer_credit={}, transfer_records={})
            blank = np.zeros((len(days),0),dtype=int)
            return SimpleNamespace(days=days, stock=stock, etf=SimpleNamespace(events={}),
                                   close_ticks=((values*100).astype(int), blank), open_ticks=(opening,blank),
                                   buyable=(opened,blank), sellable=(opened & (opening>lower),blank),
                                   upper=(opening+1000,blank), lower=(lower,blank), adv=(cap,blank),
                                   ordinals=[date.fromisoformat(d).toordinal() for d in days], month_end=set(),
                                   member=np.ones_like(opened))

        book = market(1)
        tapes = geometry_tapes(book,{0},23)
        span = day(15),day(22)
        results = {a:c2_replay(book,span,tapes,{14:(0,),20:(0,)},{15:(0,)},a,slots=1,retain=1) for a in ARMS}
        attack = results["fractal"]
        entries = [f for f in attack["fills"] if not f["sell"]]
        exits = [f for f in attack["fills"] if f["sell"]]
        self.assertEqual([f["day"] for f in entries],[day(15),day(21)])
        self.assertEqual([(f["day"],f["shares"]) for f in exits],
                         [(day(18),100),(day(19),entries[0]["shares"]-100)])
        self.assertEqual([r["reason"] for r in attack["exit_attempts"][:4]],
                         ["limit_down","suspended_or_missing","partial","filled"])
        shadow = shadow_exits(book,span,tapes,[dict(day=day(15),code="600001.SH",price=entries[0]["price"],
                                                  shares=entries[0]["shares"])],{15:(0,)})
        self.assertEqual(len(shadow),3)
        self.assertEqual(shadow[-1]["end"],day(19))
        scaled = market(3)
        run = c2_replay(scaled,span,geometry_tapes(scaled,{0},23),{14:(0,),20:(0,)},{15:(0,)},
                        "fractal",slots=1,retain=1)
        self.assertEqual(ledger_identity(attack),ledger_identity(run))

    def test_real_account_c1_matches_budget_and_weekly_sampling(self):
        from types import SimpleNamespace
        import numpy as np
        from research.v2.frictions import SLIP_TICK
        from research.v2.pr28_experiment import c1_replay
        from research.v2.unified_book import Settings

        days = [day(i) for i in range(9)]
        stock = SimpleNamespace(codes=[],events={},transfer_credit={},transfer_records={},terminal={})
        etf = SimpleNamespace(codes=["510300.SH","511010.SH"],events={})
        states = ["weak","weak","unlocked_neutral","unlocked_neutral","unlocked_neutral","weak","weak","weak","weak"]
        ticks = np.full((9,2), 10000)
        cols = (np.empty((9,0),dtype=int),ticks)
        blank = cols[0]
        market = SimpleNamespace(days=days, ordinals=[date.fromisoformat(d).toordinal() for d in days],
                                 stock=stock, etf=etf, open_ticks=cols, close_ticks=cols, member=blank,
                                 upper=(blank,ticks+1000),lower=(blank,ticks-1000),
                                 sellable=(blank,ticks>0),buyable=(blank,ticks>0),adv=(blank,ticks*10**6),
                                 weeks=[1,4,7],week=np.isin(np.arange(9),[1,4,7]),month_end={1},year_start=set())
        log = SimpleNamespace(rows=[dict(state=s,m200="weak",executable=True) for s in states])
        context = (market,Settings("E4M",slip=SLIP_TICK,real=True),{},{1:(0,)},(),{})
        span = day(2),day(8)
        control = c1_replay(context,span,log,unlock=False)
        enhanced = c1_replay(context,span,log,unlock=True)
        self.assertEqual([(f["day"],f["code"]) for f in enhanced["fills"] if not f["sell"]],
                         [(day(2),1),(day(5),0),(day(8),1)])
        self.assertTrue(all(f["code"]==1 for f in control["fills"]))
        allocation = enhanced["allocations"][1]
        self.assertEqual(allocation["signal_date"],day(4))
        self.assertEqual(allocation["equity_cents"],allocation["full_attack_cents"]//2)
        self.assertEqual(allocation["equity_cents"]+allocation["bond_cents"],allocation["full_attack_cents"])

    def test_oos_permutation_uses_registered_family_with_unavailable_member(self):
        import numpy as np
        from research.v2.pr28_experiment import paired_verdict
        from research.v2.pr28_roe_erp_fractal import OOS

        start = date.fromisoformat(OOS[0])-timedelta(days=1)
        days = [(start+timedelta(days=i)).isoformat() for i in range(123)]
        baseline = np.array([10000+i*3+(-1)**i*10 for i in range(len(days))])
        candidate = baseline + np.arange(len(days))
        books = {k:dict(first=0,end=len(days),initial=10000,nav=series)
                 for k,series in (("A_ValueDiv_matched",baseline),("A_ValueDiv_plus_Q",candidate),
                                  ("C1_bond",baseline),("C1_ERP",candidate))}
        tests = paired_verdict(books,days)
        self.assertEqual(len(tests),3)
        self.assertEqual((tests[0]["draws"],tests[0]["block_sessions"]),(200,20))
        self.assertAlmostEqual(tests[0]["net"]["holm_p"],min(1,3*tests[0]["net"]["p_upper"]))
        self.assertIsNone(tests[2]["net"]["holm_p"])

    def test_default_does_not_open_oos_bundle_and_npz_respects_prefix(self):
        from io import BytesIO
        from unittest.mock import patch
        from zipfile import ZipFile
        import numpy as np
        from scripts import run_pr28_offline_study as runner

        with TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            for memory in ("F","C"):
                full = np.array([[1,2],[3,4],[10**12,10**12]],order=memory)
                buffer = BytesIO()
                np.savez_compressed(buffer, close=full)
                with ZipFile(buffer) as zipped:
                    np.testing.assert_array_equal(runner.prefix_npy(zipped,"close",2), [[1,2],[3,4]])
            with patch.object(runner,"shared_git",return_value=base/".git"), patch.object(
                runner,"verify_frozen_locks",return_value={}), patch.object(
                runner,"evaluate_is",return_value=({"synthetic_tests":1}, {"evidence":{"admitted":False}})), patch.object(
                runner,"historical_once",side_effect=AssertionError("historical read")), patch.object(
                runner,"markdown",return_value=b"fixture"), patch("builtins.print"):
                self.assertEqual(runner.main(["--output",str(base/"out"),"--local-root",str(base)]),0)
            self.assertFalse((base/".git").exists())




    def test_failed_oos_read_still_occupies_stable_id(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            lock = study.research_lock({"admitted":True}, {"fixture":"verified_prefix"})

            def fail():
                raise OSError("simulated post-admission source failure")

            with self.assertRaisesRegex(OSError,"source failure"):
                study.open_oos_once(root/"common",lock,lock,root/"out-1",fail)
            marker, = list((root/"common").glob("*.json"))
            self.assertEqual(json.loads(marker.read_bytes())["lock_sha256"],lock["lock_sha256"])
            with self.assertRaisesRegex(ValueError,"already opened"):
                study.open_oos_once(root/"common",lock,lock,root/"out-2",lambda: self.fail("OOS reopened"))




    def test_a_matched_inputs_reach_real_l3_book(self):
        from types import SimpleNamespace
        import numpy as np
        from research.v2.pr28_experiment import a_books

        days = [day(i) for i in range(32)]
        codes = ["600001.SH","600002.SH","600003.SH","600004.SH"]
        rows = np.ones((32,4))
        ticks = np.tile([1000,1000,1000,1000],(32,1))
        opened = rows.astype(bool)
        panel = dict(open=ticks/100,pe_ttm=rows*[5,10,15,20],dv_ttm=rows*[8,6,4,2])
        stock = SimpleNamespace(days=days, codes=codes, panel=panel, opened=opened, basic=opened, member=opened,
                                star=[False]*4,buyable=opened,sellable=opened,marks=ticks,events={},
                                terminal={},transfer_credit={},transfer_records={})
        blank = np.zeros((32,0),dtype=int)
        market = SimpleNamespace(days=days,stock=stock,etf=SimpleNamespace(events={}),month_end={2},
                                 member=opened,ordinals=[date.fromisoformat(d).toordinal() for d in days],
                                 open_ticks=(ticks,blank),close_ticks=(ticks,blank),
                                 buyable=(opened,blank),sellable=(opened,blank),
                                 upper=(ticks+100,blank),lower=(ticks-100,blank),adv=(ticks*10**6,blank))
        from dataclasses import replace
        financials = []
        for i,code in enumerate(codes,1):
            records = accounts(
                {"2019-09-30":20*i,"2019-06-30":10*i,"2018-09-30":10*i,"2018-06-30":5*i,"2018-12-31":15*i},
                dict.fromkeys(("2019-09-30","2019-06-30","2018-09-30","2018-06-30"),100))
            financials.extend(replace(r,code=code) for r in records)
        files = dict(income=[r for r in financials if r.kind=="income"],equity=[r for r in financials if r.kind=="equity"],
                     industry=[study.Industry(code,"S","2018-01-01","2018-01-01") for code in codes],
                     report_rc={days[2]:dict(zip(codes,(1,2,3,4)))})
        result, periods = a_books(market,(days[2],days[-1]),files,len(days))
        self.assertIn("A_ValueDiv_plus_Q",result)
        self.assertIn("A_report_rc_plus_Q",result)
        self.assertEqual(periods[0]["coverage"]["S"]["composite"],4)
        self.assertTrue(result["A_ValueDiv"]["fills"])
        self.assertTrue(all(row["day"]==days[3] and row["price"]==1001 for row in result["A_ValueDiv_plus_Q"]["fills"]))


class PR28ISEvidence(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())

    def tearDown(self):
        self.assertEqual(self.audit["market_http_requests"], 0)

    def test_pit_financial_first_release_and_future_guard(self):
        from research.v2.pr28_is_evidence import clean_panel

        first = dict(ts_code="000001.SZ", end_date="20191231", f_ann_date="20200320",
                     ann_date="20200320", n_income_attr_p=-20, report_type="1",
                     update_flag="0", evidence="fixture:first")
        revision = dict(first, f_ann_date="20210410", ann_date="20210410",
                        n_income_attr_p=40, update_flag="1")
        rows, audit = clean_panel("income", [revision, first, first], [])
        self.assertEqual([row["value"] for row in rows], [-20])
        self.assertEqual(audit["revisions_ignored"], 1)
        with self.assertRaisesRegex(ValueError, "outside"):
            clean_panel("income", [dict(first, f_ann_date="20230121")], [])
        with self.assertRaisesRegex(ValueError, "visible_date outside"):
            clean_panel("income", [dict(first, visible_date="20230121")], [])
        competing = dict(first, n_income_attr_p=777)
        next_version = dict(first, f_ann_date="20200415")
        other_code = dict(first, ts_code="000002.SZ")
        rows, audit = clean_panel("income", [first, competing, next_version, other_code], [])
        self.assertEqual([row["code"] for row in rows], ["000002.SZ"])
        self.assertEqual([record["code"] for record in audit["first_release_conflicts"]], ["000001.SZ"])

    def test_industry_expiry_redaction_and_static_rejection(self):
        from research.v2.pr28_is_evidence import clean_panel, validate_panel

        first = dict(ts_code="000001.SZ", industry="BANK", in_date="20150105",
                     visible_date="20150105", evidence="fixture:history",
                     out_date="20180101", out_visible_date="20171231")
        second = dict(first, in_date="20180101", visible_date="20180101",
                      out_date="20230121", out_visible_date="20230121")
        rows, audit = clean_panel("industry", [first, second], [])
        self.assertIsNone(rows[1]["effective_until"])
        self.assertEqual(audit["future_expiries_redacted"], 1)
        with self.assertRaisesRegex(ValueError, "outside"):
            validate_panel("industry", [rows[0], dict(rows[1], effective_until="2023-01-21")], [])
        with self.assertRaisesRegex(ValueError, "outside"):
            clean_panel("industry", [first, dict(second, in_date="20230121")], [])
        with self.assertRaisesRegex(ValueError, "removal needs proof"):
            clean_panel("industry", [dict(first, out_visible_date="20180102")], [])
        with self.assertRaisesRegex(ValueError, "static"):
            clean_panel("industry", [dict(first, out_date=None, out_visible_date=None)], [])

    def test_cgb_cutoff_and_missing_sessions(self):
        from research.v2.pr28_is_evidence import clean_panel

        day = "2015-01-05"
        rate = dict(day=day, value=3.1, unit="percent", source="CHINABOND.CGB.10Y",
                    published_at=day + "T17:30:00+08:00", available_at=day + "T18:00:00+08:00",
                    evidence="fixture:official-clock")
        with self.assertRaisesRegex(ValueError, "18:00"):
            clean_panel("yield", [dict(rate, available_at=day + "T18:00:01+08:00")], [day])
        with self.assertRaisesRegex(ValueError, "2015-01-06"):
            clean_panel("yield", [rate], [day, "2015-01-06"])
        self.assertEqual(clean_panel("yield", [rate], [day])[1]["missing_sessions"], [])


    def test_export_import_seal_and_replay_reader_under_offline_guard(self):
        import csv
        from contextlib import redirect_stdout
        from hashlib import sha256
        from io import StringIO
        from unittest.mock import patch
        import numpy as np

        from core.integrity import sha256_file
        from research.v2.inputs import weeks_from_dates
        from research.v2.pr28_experiment import ledger_identity
        from research.v2.pr28_is_evidence import BASELINES, PANELS
        from scripts import export_pr28_local_baselines as exporter, fetch_pr28_is_pit_data as importer
        from scripts import run_pr28_offline_study as runner

        def working_days(start, through):
            first, last = map(date.fromisoformat, (start, through))
            return [d.isoformat() for i in range((last - first).days + 1)
                    if (d := first + timedelta(days=i)).weekday() < 5]

        pre = working_days("2015-01-05", "2015-12-31")
        sample = working_days(*study.IS)
        inside = [sample[0]] + sample[-1716:]
        days = pre[:243] + [pre[-1]] + inside
        week_ends = weeks_from_dates([date.fromisoformat(d) for d in days])

        def call(entry, *args, code=0):
            buffer = StringIO()
            with redirect_stdout(buffer):
                self.assertEqual(entry(list(map(str, args))), code, buffer.getvalue())
            result = json.loads(buffer.getvalue())
            self.assertFalse(result["OOS_opened"])
            self.assertEqual(result["market_http_requests"], 0)
            return result

        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            market_files, artifact_receipts = {}, {}
            checkout = root / "fixture"
            (checkout / "data").mkdir(parents=True)
            index = checkout / "data/index.csv"
            index.write_text("date,close\n" + "".join(f"{d},100.0\n" for d in days), encoding="utf-8")
            (checkout / "data/calendar.csv").write_text("date\n" + "\n".join(days) + "\n", encoding="utf-8")
            market_files["data/index.csv"] = sha256_file(index)
            for folder, filename, stock in exporter.MARKET.values():
                panel = checkout / "data" / folder / "compiled" / filename
                panel.parent.mkdir(parents=True)
                matrix = np.ones((len(days), 1))
                cols = dict.fromkeys(("open", "high", "low", "close", "adj_factor"), matrix)
                cols |= dict.fromkeys(("is_open", "is_csi300_pit"), matrix.astype(bool))
                cols |= dict.fromkeys(("is_full_suspended", "is_inferred_suspended"), np.zeros_like(matrix, dtype=bool))
                np.savez(panel, dates=days, codes=["000001.SZ"], **cols)
                market_files[panel.relative_to(checkout).as_posix()] = sha256_file(panel)
            shares, price = 100, 1000
            fill = dict(day=inside[0], sleeve=0, code=0, shares=shares, price=price, sell=False,
                        gross_cents=100000, cash_cents=44899500, dividend_tax_cents=0,
                        transfer_fee_cents=0, settlement=False)
            book = dict(days=inside, nav=[44999500] * len(inside), cash=[44899500] * len(inside),
                        daily_gross=[100000] + [0] * (len(inside)-1), fills=[fill])
            mother = {
                "trend_signals": {d: (["000001.SZ"] if d == pre[-1] else [])
                                  for d, is_week_end in zip(days, week_ends, strict=True)
                                  if d >= pre[-1] and is_week_end},
                "trend_ma60": dict.fromkeys(inside, []),
                "frozen_entries": [dict(day=inside[0], code="000001.SZ", shares=shares, price=price)],
            }
            for name, rows in (dict.fromkeys(BASELINES, book) | mother).items():
                target = checkout / (name + ".json")
                target.write_bytes(study.canonical(rows))
                artifact_receipts[name] = dict(path=target.name, sha256=sha256_file(target), provenance="fixture")
                if name in BASELINES:
                    artifact_receipts[name]["ledger_identity"] = ledger_identity(book)
            upstream = checkout / "signed.json"
            upstream.write_bytes(study.canonical(dict(
                research_id=study.RESEARCH_ID, through=study.IS[1], OOS_opened=False, artifacts=artifact_receipts,
                source_kind="signed_pr28_is_reference", is_sessions_sha256=sha256(study.canonical(inside)).hexdigest(),
                market_files=market_files,
            )))

            stage = root / "stage"
            pit_stage = root / "pit"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            sealed = root / "sealed"
            signed_export = call(exporter.main, "--local-root", checkout, "export", "--stage", stage,
                                 "--signed-source", upstream, "--signed-source-sha256", sha256_file(upstream))
            self.assertEqual(set(signed_export["artifacts"]), set((*BASELINES, *mother)))
            seal_args = ("--local-root", checkout, "seal", "--local-stage", stage, "--pit-stage", pit_stage,
                         "--output", sealed)
            self.assertEqual(call(exporter.main, *seal_args, code=1)["status"], "BLOCKED")
            self.assertFalse(sealed.exists())
            first = dict(code="000001.SZ", period="2015-12-31", f_ann_date="2016-02-01", report_type="1",
                         update_flag="0", value=20, evidence="fixture:release")
            industry = dict(code="000001.SZ", industry="CACHE_FIXTURE", in_date="2015-01-05",
                            out_date="2019-02-02", out_visible_date="2019-02-02", visible_date="2015-01-05",
                            evidence="fixture:industry")
            raw_rows = {"income": [first], "equity": [dict(first, value=200)],
                        "industry": [industry, dict(industry, in_date="2019-02-02", visible_date="2019-02-02",
                                                    out_date="2023-09-01", out_visible_date="2023-09-01")]}
            for kind, source, unit, value in (("pe", study.PE_SOURCE, "multiple", 12.4),
                                              ("yield", study.YIELD_SOURCE, "percent", 3.1)):
                raw_rows[kind] = [dict(day=d, value=value, unit=unit, source=source,
                                       published_at=d + "T17:30:00+08:00", available_at=d + "T17:31:00+08:00",
                                       evidence="fixture:clock") for d in days]
            try:
                import pyarrow as pa
                import pyarrow.parquet as parquet
            except ImportError:
                parquet = None
            for kind, rows in raw_rows.items():
                if kind == "equity" and parquet is not None:
                    parquet.write_table(pa.Table.from_pylist(rows), raw_dir / (PANELS[kind] + ".parquet"))
                    continue
                with (raw_dir / (PANELS[kind] + ".csv")).open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(stream, rows[0])
                    writer.writeheader()
                    writer.writerows(rows)
            imported = call(importer.main, "--provider", "local_staging", "--raw-dir", raw_dir, "--calendar",
                            stage / "exchange_sessions.json", "--stage", pit_stage)
            self.assertEqual(imported["status"], "READY")
            self.assertEqual(imported["artifacts"]["industry"]["pit_audit"]["future_expiries_redacted"], 1)
            # Fixtures cover real container and seal validation; the production tape loader needs full L3 inputs.
            with patch.object(exporter, "market_context", return_value=object()):
                result = call(exporter.main, *seal_args)
                self.assertEqual(call(exporter.main, *seal_args)["manifest_sha256"], result["manifest_sha256"])
            options = dict(days=days, closes=runner.index_prefix(index, study.IS[1]),
                           pinned_manifest=result["manifest_sha256"])
            files, manifest = runner.read_bundle(sealed, study.IS[1], **options)
            self.assertEqual(files["signed_baselines"]["C1_M200"], ledger_identity(book))
            self.assertEqual(manifest["sessions"], 1717)
            self.assertEqual(len(files["yield"]), 1961)
            self.assertIsNone(files["industry"][-1].effective_until)
            suspicious = sealed / "unexpected.json"
            suspicious.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unregistered"):
                runner.read_bundle(sealed, study.IS[1], **options)
            suspicious.unlink()
            (sealed / "artifacts" / "trend_signals.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unverified input artifact"):
                runner.read_bundle(sealed, study.IS[1], **options)


if __name__ == "__main__":
    unittest.main()
