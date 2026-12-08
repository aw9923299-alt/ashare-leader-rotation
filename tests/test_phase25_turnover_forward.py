"""Adversarial offline cases for the PR43 prospective lifecycle."""
from copy import deepcopy
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from research.v2 import phase25_turnover_forward as forward
from research.v2 import phase25_forward_ledger as ledger
from research.v2 import phase25_forward_statistics as stats
from research.v2.frictions import fees


class ForwardContracts(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()

    def tearDown(self):
        self.assertEqual(self.audit["market_http_requests"],0)

    def test_boundary_shadow_and_affordability(self):
        threshold = .03125
        for x, allowed in ((np.nextafter(threshold,0),False),(threshold,False),
                           (np.nextafter(threshold,1),True)):
            self.assertEqual(ledger.gate_decisions(0,x,threshold,.01)["C"],allowed)
        self.assertFalse(ledger.gate_decisions(0,.0035,.005,.002)["U"])
        self.assertFalse(ledger.gate_decisions(0,float("nan"),.005,.001)["C"])
        self.assertFalse(ledger.gate_decisions(0,.9,float("inf"),float("inf"))["U"])
        self.assertFalse(ledger.gate_decisions(0,.9,.001,.0001)["H"])
        self.assertFalse(ledger.gate_decisions(0,.003,.005,.002)["F"])
        self.assertTrue(ledger.gate_decisions(0,.0031,.005,.002)["F"])
        self.assertEqual(set(ledger.ARMS),set("BCHU"))

    def test_fork_preserves_pending_lots_and_distribution_aliases(self):
        state = ledger.Branch()
        pos = state.account.position(0,"600001.SH")
        lot = pos.buy(739600,100,locked=True)
        payment = pos.register(.4,7)
        state.account.pending_cash[7].append((0,payment))
        state.account.pending_shares[8].append((pos,lot,100))
        state.account.receivable[0] = payment.gross_cents
        state.pending.add("600001.SH")
        state.plan["600001.SH"] = (15_000_000,100)
        clones = [state.fork() for _ in ledger.ARMS]
        self.assertEqual(len({x.fingerprint() for x in [state,*clones]}),1)
        original = state.fingerprint()
        clone = clones[0]
        revived = ledger.Branch.restore(clone.snapshot())
        self.assertEqual(revived.fingerprint(),original)
        p = revived.account.positions[0]["600001.SH"].lots[0]
        self.assertIs(next(iter(p.dividends)),revived.account.pending_cash[7][0][1])
        self.assertIs(p,revived.account.pending_shares[8][0][1])
        clone.account.pending_cash[7][0][1].deferred_tax_cents += 7
        clone.pending.clear()
        self.assertEqual(state.fingerprint(),original)
        self.assertTrue(all(c.fingerprint()==original for c in clones[1:]))

    def test_select_forced_exits_vacancies_equal_weight_and_industry(self):
        state = ledger.Branch()
        a,b,c,d,e,f,g = forward.fixture_codes()[:7]
        for code in (f,g):
            state.account.position(0,code).buy(739606,100)
        prices = dict.fromkeys((a,b,c,d,e,f,g),1000)
        ranking = [a,b,c,d,e,f]  # g lost eligibility; f is beyond the buffer.
        decision = ledger.plan_targets(state,ranking,dict.fromkeys(ranking,0.),prices,"2027-02-01","H")
        self.assertEqual(decision["forced_exits"],[g])
        self.assertIn(f,decision["chosen"])
        self.assertEqual(set(decision["chosen"]),{f,b,c})
        self.assertFalse(any(p["allow"]["H"] for p in decision["proposals"]))
        self.assertTrue(all(state.queued["plan"][code][0]==15_000_000 for code in decision["chosen"]))
        limited = ledger.Branch()
        decision = ledger.plan_targets(limited,[a,b],{},prices,"2027-02-01","B")
        self.assertEqual(decision["chosen"],[a,b])

    def test_signal_times_old_scores_and_future_industry_revision(self):
        dates = ["2027-01-01","2027-02-01","2027-03-01"]
        base = dict(code="600001.SH",source="fixture",effective_at=dates[0]+"T00:00:00+08:00",
                    available_at=dates[0]+"T12:00:00+08:00",as_of=dates[0]+"T12:00:00+08:00",
                    industry="BANK",version="old")
        later = base | dict(industry="A",available_at=dates[2]+"T12:00:00+08:00",
                           as_of=dates[2]+"T12:00:00+08:00",version="new")
        self.assertEqual(forward.industry_asof([base,later],dates[1]+"T18:00:00+08:00"),{"600001.SH":"BANK"})
        self.assertEqual(forward.industry_asof([base,later],dates[2]+"T18:00:00+08:00"),{"600001.SH":"A"})
        self.assertEqual(forward.market_state([100]*60),"TRANSITION")
        self.assertEqual(forward.market_state([100]*59),"UNKNOWN")
        self.assertEqual(forward.market_state([100]*59+[None]),"UNKNOWN")
        code = forward.fixture_codes()[:2]
        vectors = [[1.]*11,[-1.]*11]
        history = {str(i):dict(codes=code,x=vectors,z=[-1.,1.]) for i in range(12)}
        labels = [dict(signal=i,code=c,available_session=i+22,settled=True,value=x)
                  for i in range(12) for c,x in zip(code,(-.02,.02),strict=True)]
        bad = [dict(signal=1,code=code[0],available_session=40,settled=True,value=999),
               dict(signal=2,code=code[0],available_session=8,settled=False,value=-999),
               dict(signal=20,code=code[0],available_session=30,settled=True,value=999)]
        a = forward.forecast_at(40,code,vectors,history,labels)
        b = forward.forecast_at(40,code,vectors,history,labels+bad)
        self.assertEqual(a,b)
        self.assertAlmostEqual(a["gamma"],.02)
        self.assertEqual(a["training_months"],12)
        self.assertEqual(a["calibration_rows"],24)

    def test_month_path_and_atomic_recovery(self):
        scenario = forward.synthetic_inputs(2)
        stores = [forward.RunStore(self.temp/name,synthetic=True) for name in ("clean","resume")]
        for store in stores:
            store.lock({})
            start = store.prepare(scenario["prepare"])
            self.assertEqual(start["mothers"],18)
            self.assertEqual(start["branches"],96)
        a,b = stores
        packet = scenario["append"][0]
        self.assertEqual(a.append(packet)["status"],"APPENDED_SYNTHETIC")
        journal = a.head()
        self.assertEqual(a.append(packet)["status"],"ALREADY_APPLIED")
        self.assertEqual(a.head(),journal)
        changed = deepcopy(packet)
        changed["days"][0]["quotes"][forward.fixture_codes()[0]]["close_cents"] += 1
        with self.assertRaisesRegex(ValueError,"conflict"):
            a.append(changed)
        before = b.head()
        with patch.object(b,"publish",side_effect=OSError("injected before publish")),self.assertRaises(OSError):
            b.append(packet)
        self.assertEqual(b.head(),before)
        b.append(packet)
        self.assertEqual(a.head()["state_sha256"],b.head()["state_sha256"])
        self.assertEqual(a.head()["rows"],b.head()["rows"])
        first = a.head()["rows"][0]
        self.assertEqual(first["period"],1)
        self.assertEqual(first["start_signal"],start["branch_day"])
        self.assertFalse(any(row["day"]<=start["branch_day"] for row in a.head()["rows"]))
        a.append(scenario["append"][1])
        closed = a.finalize(test_months=2)
        self.assertEqual(closed["status"],"SYNTHETIC_FINALIZED")
        self.assertFalse(closed["formal"])
        self.assertEqual(closed["verdict"],"UNIDENTIFIABLE")
        self.assertEqual(a.finalize(test_months=2),closed)

    def test_same_mechanism_cents_and_economic_counterexamples(self):
        # Real execution primitives supply both legs' money flows and round-lot fees.
        sale, buy = 1000, 1000
        n = 100
        debt = sum(fees(sale*n,"2027-02-01",sell=True,etf=False,transfer=True))
        debt += sum(fees(buy*n,"2027-02-01",sell=False,etf=False,transfer=True))
        slip = 2*n
        base = dict(prior_nav_cents=100_000,nav_cents=100_000-debt-slip,gross_cents=200_000,
                    holdings={"new":100}, fills=[dict(code="new",sell=False,shares=100,price=1001,
                    signal_period=1,cause="optional")])
        hold = dict(prior_nav_cents=100_000,nav_cents=100_000,gross_cents=0,holdings={"old":100},fills=[])
        self.assertGreater(stats.daily_pair(base,hold)[0],0)
        self.assertGreater(stats.daily_pair(base,hold)[1],0)
        winner = base | {"nav_cents":120_000}
        self.assertLess(stats.daily_pair(winner,hold)[0],0)
        self.assertEqual(stats.daily_pair(hold,hold),(0.,0.))
        x = stats.effect([0.,0.],[20,20],stats.stationary_indices(2,3,300))
        self.assertFalse(x["identifiable"])
        self.assertEqual(x["p"],1.)

    def test_same_open_input_same_account_and_fees(self):
        scenario = forward.synthetic_inputs(1)
        packet = scenario["prepare"]
        target = forward.fixture_codes()[:3]
        mother = ledger.Branch()
        day = packet["days"][0]
        prices = {c:x["close_cents"] for c,x in day["quotes"].items()}
        mother.schedule(target,prices,day["day"],0,cause={c:"setup" for c in target})
        a,b = mother.fork(),mother.fork()
        for d in packet["days"][1:]:
            e1,e2 = a.execute(d),b.execute(d)
            self.assertEqual(e1,e2)
            self.assertTrue(e1["bridge"]["balanced"])
        self.assertEqual(a.fingerprint(),b.fingerprint())
        self.assertTrue(a.account.stats["commission_cents"])

    def test_statistics_replication_and_empty_environment(self):
        idx = stats.stationary_indices(6,3,399)
        a = [stats.weighted_pairs([("1",x)]) for x in ((.1,.2),(.2,.3),(.4,.2),(-.1,.3),(.4,.5),(.2,-.1))]
        b = [stats.weighted_pairs([("1/10",x)]*10) for x in a]
        self.assertEqual(a,b)
        self.assertEqual(stats.effect([x[0] for x in a],[20]*6,idx),stats.effect([x[0] for x in b],[20]*6,idx))
        self.assertEqual(stats.effect([0.]*6,[0]*6,idx)["p"],1.)
        self.assertEqual(stats.holm({"env":1.,"hold":.02,"uniform":.03}),{"env":1.,"hold":.06,"uniform":.06})
        self.assertEqual(stats.episodes(["UP","UP","DOWN","UP","UNKNOWN","UP"],"UP"),3)

    def test_true_waiting_and_archive_protection(self):
        before = forward.protected_hashes()
        draft = forward.RunStore(self.temp/"draft",synthetic=False)
        self.assertEqual(draft.lock({})["status"],"DRAFT")
        self.assertEqual(draft.append(None)["status"],"WAITING_FOR_FORWARD_DATA")
        self.assertEqual(draft.prepare(None)["status"],"WAITING_FOR_FORWARD_DATA")
        with self.assertRaisesRegex(ValueError,"60"):
            draft.finalize()
        self.assertEqual(before,forward.protected_hashes())




    def test_future_suffix_cannot_rewrite_prefix_and_bank_start_group(self):
        case = forward.synthetic_inputs(2)
        baseline = forward.RunStore(self.temp/"baseline",synthetic=True)
        revised = forward.RunStore(self.temp/"revised",synthetic=True)
        for store in (baseline,revised):
            store.lock({})
            store.prepare(case["prepare"])
        baseline.append(case["append"][0])
        original = baseline.head()
        second = deepcopy(case["append"][1]["days"])
        d = second[0]
        c = forward.fixture_codes()[0]
        d["industry"] = [dict(code=c,industry="A",source="fixture",version="correction",
                              available_at=d["cutoff"],as_of=d["cutoff"],effective_at=d["open_at"])]
        d["membership"] = [dict(code=c,member=False,source="fixture",version="future",available_at=d["cutoff"],
                                as_of=d["cutoff"],effective_at=d["open_at"])]
        d["labels"] = [dict(signal=77,code=c,value=999999,settled=True,available_session=d["index"])]
        d["benchmark"]["close"] = 1e12
        second[-1]["signal"]["fixture_ranking"] = list(reversed(forward.fixture_codes()))
        revised.append(dict(synthetic=True,days=case["append"][0]["days"]+second))
        combined = revised.head()
        self.assertEqual(ledger.canonical(original["rows"]),ledger.canonical(combined["rows"][:len(original["rows"])]))
        self.assertEqual(original["signals"],combined["signals"][:len(original["signals"])])
        self.assertEqual(original["decisions"],combined["decisions"][:len(original["decisions"])])
        ledger_meta = combined["state"]["cohorts"]["main"]["meta"]
        self.assertEqual(ledger_meta["BANK-1"]["family"],"BANK")
        self.assertEqual(combined["signals"][-1]["industries"][c],"A")
        self.assertEqual(forward.industry_asof([],d["cutoff"]),{})

    def test_preparation_insufficiency_does_not_choose_a_later_start(self):
        case = forward.synthetic_inputs(1)["prepare"]
        case["days"][0]["industry"] = case["days"][0]["industry"][1:]
        store = forward.RunStore(self.temp/"insufficient",synthetic=True)
        store.lock({})
        answer = store.prepare(case)
        self.assertEqual(answer["status"],"PREPARATION_INSUFFICIENT")
        self.assertEqual(answer["mothers"],0)
        self.assertIsNone(answer["branch_day"])
        self.assertEqual(store.head()["state"]["setup_receipt"]["populations"]["BANK"],5)

    def test_no_legal_signal_does_not_drop_an_observed_month(self):
        case = forward.synthetic_inputs(2)
        case["append"][0]["days"][-1]["signal"] = {"features":{}}
        store = forward.RunStore(self.temp/"no-signal",synthetic=True)
        store.lock({})
        store.prepare(case["prepare"])
        store.append(case["append"][0])
        self.assertEqual(store.head()["signals"][0]["status"],"no_legal_signal")
        store.append(case["append"][1])
        self.assertEqual(store.finalize(test_months=2)["months"],2)




    def test_delayed_trade_coverage_uses_the_signal_market_state(self):
        base = dict(prior_nav_cents=1000,nav_cents=1000,gross_cents=0,holdings={},fills=[])
        delayed = dict(code="600001.SH",sell=False,shares=100,price=10,signal_period=1,cause="optional")
        rows = [dict(period=1,state="UP",accounts={"account":{"B":base,"C":base}}),
                dict(period=2,state="DOWN",accounts={"account":{"B":base|dict(fills=[delayed],
                                                                              holdings={"600001.SH":100}),
                                                                "C":base}})]
        accounts = {"account":dict(weight="1")}
        indices = {3:stats.stationary_indices(2,3,100)}
        up = stats.compare(rows,accounts,2,indices,state="UP")
        down = stats.compare(rows,accounts,2,indices,state="DOWN")
        self.assertEqual(up["divergence_signal_months"],[1])
        self.assertEqual(up["optional_holding_divergence_months"],[1])
        self.assertEqual(down["divergence_signal_months"],[])
        self.assertEqual(up["monthly"][1]["sessions"],0)

    def test_one_lot_failure_reaches_the_original_cost_adapter(self):
        names = forward.fixture_codes()[:6]
        branch = ledger.Branch(nav=31500)
        branch.account.position(0,names[-1]).buy(739600,100)
        prices = dict.fromkeys(names,100)
        estimates = dict.fromkeys(names,1.)
        estimates[names[-1]] = 0.
        decision = ledger.plan_targets(branch,names,estimates,prices,"2027-02-01","U")
        proposal, = decision["proposals"]
        self.assertIsNone(proposal["cost"])
        self.assertTrue(proposal["cost_unaffordable"])
        self.assertFalse(proposal["allow"]["U"])
        self.assertFalse(proposal["allow"]["F"])



class LaunchContracts(unittest.TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()

    def tearDown(self):
        self.assertEqual(self.audit["market_http_requests"], 0)

    def call(self, main, *args, expected=0):
        from contextlib import redirect_stdout
        from io import StringIO

        stdout = StringIO()
        with redirect_stdout(stdout):
            code = main(list(map(str, args)))
        self.assertEqual(code, expected, stdout.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["market_http_requests"], 0)
        return result

    def issue_fixture_stamp(self, root, lock):
        from research.v2.phase25_forward_registration import openssl

        def run(*args):
            return openssl(*args)

        query = root / "lock.tsq"
        run("ts", "-query", "-data", lock, "-sha256", "-cert", "-out", query)
        config = root / "tsa.cnf"
        config.write_text(f"""
[tsa]
default_tsa = fixture
[fixture]
serial = {root.as_posix()}/serial
crypto_device = builtin
signer_cert = {root.as_posix()}/tsa.crt
certs = {root.as_posix()}/cacert.pem
signer_key = {root.as_posix()}/tsa.key
signer_digest = sha256
default_policy = 1.2.3.4.1
digests = sha256
accuracy = secs:1
ordering = no
tsa_name = yes
ess_cert_id_chain = yes
ess_cert_id_alg = sha256
""".lstrip(), encoding="ascii")
        (root / "serial").write_text("01\n", encoding="ascii")
        run("ts", "-reply", "-queryfile", query, "-config", config, "-out", root / "lock.tsr")

    def test_rfc3161_valid_bad_request_wrong_chain_and_immutable_activation(self):
        from datetime import datetime, timedelta, timezone
        from hashlib import sha256
        import shutil

        from research.v2.phase25_forward_registration import exact_json, openssl, read_proof, verify_timestamp
        from scripts.seal_pr43_forward_lock import activate

        if not shutil.which("openssl"):
            self.skipTest("OpenSSL 3 is required for cryptographic fixtures")
        store = forward.RunStore(self.temp / "tsa-fixture")
        evidence = store.path / "timestamp"
        evidence.mkdir(parents=True)
        ca = evidence / "cacert.pem"
        leaf = evidence / "tsa.crt"
        ca_key = evidence / "ca.key"
        tsa_key = evidence / "tsa.key"
        csr = evidence / "tsa.csr"
        extensions = evidence / "ext.cnf"
        extensions.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                              "extendedKeyUsage=critical,timeStamping\n", encoding="ascii")
        local_config = self.temp / "req.cnf"
        local_config.write_text("[req]\ndistinguished_name=dn\n[dn]\n", encoding="ascii")
        openssl("req", "-config", local_config, "-new", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", ca_key, "-out", ca,
                "-days", "3", "-subj", "/CN=PR43 Fixture CA", "-addext", "basicConstraints=critical,CA:TRUE")
        openssl("req", "-config", local_config, "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", tsa_key, "-out", csr,
                "-subj", "/CN=PR43 Fixture TSA")
        openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial",
                "-days", "3", "-extfile", extensions, "-out", leaf)
        trust = sha256(ca.read_bytes()).hexdigest()
        packet_key = self.temp / "packet-fixture.key"
        openssl("genpkey", "-algorithm", "ED25519", "-out", packet_key)
        key_pem = openssl("pkey", "-in", packet_key, "-pubout").decode("ascii")
        now = datetime.now(timezone.utc)
        near_future = (now + timedelta(days=2)).date().isoformat()
        minimum = (now - timedelta(days=2)).date().isoformat()
        config = dict(sources=dict.fromkeys(forward.SOURCE_ROLES, "fixture-source"), bank_industry="BANK",
                      packet_public_key_pem=key_pem, warmup_sha256="a"*64, tsa_ca_sha256=trust,
                      launch=dict(method="RFC3161", git_head="f"*40,
                                  schedule=dict(warmup_date=near_future, fork_date="2027-01-29",
                                                first_month_end="2027-02-26")))
        lock = store.path / "lock.json"
        self.assertFalse(store.lock(config)["formal"])
        raw = lock.read_bytes()
        self.assertEqual(raw, exact_json(store.read("lock.json")))
        self.assertEqual(store.append(None)["registration_status"], "DRAFT")
        with self.assertRaises(OSError):
            activate(store)
        self.assertFalse((store.path / "activation.json").exists())
        self.issue_fixture_stamp(evidence, lock)
        proof = read_proof(evidence)
        checked = verify_timestamp(raw, proof, trust)
        self.assertEqual(checked["lock_sha256"], sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, "RFC 3161 operation failed"):
            verify_timestamp(raw + b" ", proof, trust)
        with self.assertRaisesRegex(ValueError, "independently pinned root"):
            verify_timestamp(raw, proof, "0" * 64)
        other_key, other_ca = self.temp / "other.key", self.temp / "other.pem"
        openssl("req", "-config", local_config, "-new", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", other_key, "-out", other_ca, "-days", "3", "-subj", "/CN=Wrong Fixture CA",
                "-addext", "basicConstraints=critical,CA:TRUE")
        other = other_ca.read_bytes()
        with self.assertRaisesRegex(ValueError, "RFC 3161 operation failed"):
            verify_timestamp(raw, proof | {"cacert.pem": other}, sha256(other).hexdigest())
        unrelated = self.temp / "other.tsq"
        openssl("ts", "-query", "-data", lock, "-sha256", "-out", unrelated)
        with self.assertRaisesRegex(ValueError, "RFC 3161 operation failed"):
            verify_timestamp(raw, proof | {"lock.tsq": unrelated.read_bytes()}, trust)
        lock.write_bytes(raw + b"\n")
        with self.assertRaisesRegex(ValueError, "canonical"):
            activate(store)
        lock.write_bytes(raw)
        self.assertEqual(store.append(None)["registration_status"], "DRAFT")
        # The fixture uses the current runner clock and a temporary, never operational, trust root.
        with patch.object(forward, "MIN_DATE", minimum):
            activated = activate(store)
            self.assertTrue(activated["formal"])
            self.assertEqual(activated["status"], forward.WAITING)
            self.assertEqual(activate(store), activated)
            self.assertEqual(lock.read_bytes(), raw)
            self.assertEqual(store.append(None)["registration_status"], "REGISTERED")
            self.assertTrue(store.append(None)["formal"])
            registration = store.path / "activation.json"
            registration.chmod(0o644)
            registration.write_bytes(ledger.canonical({"formal": True, "receipt_sha256": "0"*64}))
            with self.assertRaisesRegex(ValueError, "activation differs"):
                store.append(None)
        lock.chmod(0o644)

    def packed_fixture(self):
        scenario = forward.synthetic_inputs(2)
        packet = scenario["append"][0]
        previous = scenario["prepare"]["days"][-1]
        for day in packet["days"]:
            for quote in day["quotes"].values():
                quote.update(high_cents=quote["close_cents"]+10, low_cents=quote["open_cents"]-10,
                             volume_shares=10_000, trading_status="OPEN")
            day["actions"] = []
        first, last = packet["days"]
        for key in ("industry", "membership"):
            last[key] = [dict(row, snapshot_kind="PIT_VERSIONED", version="fixture-month-end",
                              as_of=last["cutoff"], available_at=last["cutoff"])
                         for row in scenario["prepare"]["days"][0][key]]
        code = forward.fixture_codes()[0]
        first["actions"] = [dict(code=code, cash_per_share=.12, bonus=.1, record_date=previous["day"],
                                 ex_date=first["day"], pay_date=last["day"], pay_index=last["index"],
                                 share_date=last["day"], share_index=last["index"])]
        first["labels"] = [dict(code=code, signal=100, signal_day="2026-10-26", available_session=122,
                                settled_day="2027-02-01", settled_session=121, settled=True, value=.013,
                                published_at="2027-02-01T17:00:00+08:00")]
        return scenario, packet

    def test_monthly_pack_refuses_leaked_labels_missing_actions_and_static_industry(self):
        from research.v2.phase25_forward_pack import build_pack

        scenario, valid = self.packed_fixture()
        store = forward.RunStore(self.temp / "bad", synthetic=True)
        store.lock({})
        store.prepare(scenario["prepare"])
        immature = deepcopy(valid)
        immature["days"][0]["labels"][0]["signal"] = immature["days"][0]["index"] - 21
        with self.assertRaisesRegex(ValueError, "20D label"):
            build_pack(store, immature)
        future = deepcopy(valid)
        future["days"][0]["labels"][0]["published_at"] = "2027-03-30T17:00:00+08:00"
        with self.assertRaisesRegex(ValueError, "publication"):
            build_pack(store, future)
        missing = deepcopy(valid)
        del missing["days"][0]["actions"][0]["share_date"]
        with self.assertRaisesRegex(ValueError, "action fields missing"):
            build_pack(store, missing)
        static = deepcopy(valid)
        static["days"][-1]["industry"][0]["version"] = "static"
        with self.assertRaisesRegex(ValueError, "Static"):
            build_pack(store, static)
        self.assertFalse((store.path / "packs").exists())
        self.assertEqual(store.head()["sequence"], 1)

    def test_monthly_cli_append_replay_and_tamper_evidence(self):
        from research.v2.phase25_forward_pack import verify_pack
        from scripts import build_pr43_monthly_pack as pack_cli
        from scripts.run_phase25_turnover_forward import main as runner

        scenario, packet = self.packed_fixture()
        store = forward.RunStore(self.temp / "monthly", synthetic=True)
        store.lock({})
        store.prepare(scenario["prepare"])
        prefix = ("--run-id", "monthly", "--synthetic", "--test-root", self.temp)
        source = self.temp / "export.json"
        source.write_bytes(ledger.canonical(packet))
        result = self.call(pack_cli.main, *prefix, "build", "--input", source)
        pack = Path(result["pack"])
        manifest_sha = result["manifest_sha256"]
        prepare = store.head()
        self.assertEqual(self.call(pack_cli.main, *prefix, "build", "--input", source), result)
        self.assertEqual(self.call(pack_cli.main, *prefix, "verify-pack", pack,
                                   "--manifest-sha256", manifest_sha)["status"], "PACK_VERIFIED")
        append = (*prefix, "append", "--pack", pack, "--pack-manifest-sha256", manifest_sha)
        applied = self.call(runner, *append)
        self.assertEqual(applied["status"], "APPENDED_SYNTHETIC")
        self.assertGreater(applied["pack_verification"]["decisions_verified"], 0)
        observed = self.call(pack_cli.main, *prefix, "verify-pack", pack,
                             "--manifest-sha256", manifest_sha, "--after-append")
        self.assertEqual(observed["sequence"], 2)
        self.assertEqual(observed["previous_sha256"], prepare["commit_sha256"])
        self.assertEqual(observed["pre_state_sha256"], prepare["state_sha256"])
        self.assertIn(observed["commit_sha256"], observed["phase26"]["release"])
        self.assertEqual(self.call(runner, *append)["status"], "ALREADY_APPLIED")
        self.assertEqual(store.head()["pack_manifest_sha256"], manifest_sha)
        direct = forward.RunStore(self.temp / "reference", synthetic=True)
        direct.lock({})
        direct.prepare(scenario["prepare"])
        direct.append(packet)
        self.assertEqual(direct.head()["state_sha256"], observed["state_sha256"])
        self.assertEqual(direct.head()["rows"], store.head()["rows"])
        with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
            verify_pack(store, pack, "0"*64)
        prices = pack / "sessions.json"
        good = prices.read_bytes()
        prices.chmod(0o644)
        prices.write_bytes(good + b" ")
        with self.assertRaisesRegex(ValueError, "file SHA-256"):
            verify_pack(store, pack, manifest_sha)
        prices.write_bytes(good)
        committed_path = store.path / "commit-00000002.json"
        original = store.read(committed_path.name)
        corrupted = deepcopy(original)
        corrupted["decisions"][0]["pre_state_sha256"] = "0"*64
        corrupted["commit_sha256"] = ledger.digest({k: v for k, v in corrupted.items() if k != "commit_sha256"})
        committed_path.write_bytes(ledger.canonical(corrupted))
        with self.assertRaisesRegex(ValueError, "Replayed decision pre-state"):
            verify_pack(store, pack, manifest_sha, committed=True)
        committed_path.write_bytes(ledger.canonical(original))
        first_commit = store.path / "commit-00000001.json"
        prior = store.read(first_commit.name)
        prior["commit_sha256"] = "0"*64
        first_commit.write_bytes(ledger.canonical(prior))
        with self.assertRaisesRegex(ValueError, "Journal commit hash"):
            verify_pack(store, pack, manifest_sha, committed=True)
        for path in pack.iterdir():
            path.chmod(0o644)


if __name__ == "__main__":
    unittest.main()
