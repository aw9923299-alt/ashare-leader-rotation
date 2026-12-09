"""Offline forward-ledger checks for record-close dividend and bonus entitlements."""
import json
import unittest
from datetime import date

from research.v2.phase25_forward_ledger import Branch, day_market
from research.v2.unified_book import STOCK


CODE = "600001.SH"
DAYS = ("2027-01-11", "2027-01-12", "2027-01-13", "2027-01-14", "2027-01-15", "2027-01-18")
PRICE = 100_000  # cents. A standard 450,000-yuan Branch can buy one lot in a slot.
FIRST_SESSION = 1  # StockBook requires a preceding market session.


def session(index, *events, price=PRICE, opened=True, cap=100_000_000):
    quote = dict(opened=opened, open_cents=price, close_cents=price, upper_cents=0, lower_cents=0,
                 adv_cents=cap, member=True)
    return dict(index=FIRST_SESSION + index, day=DAYS[index], month_end=False, quotes={CODE: quote}, actions=list(events))


def distribution(record, ex, pay):
    return dict(code=CODE, event_id="notice-1", record_date=DAYS[record], ex_date=DAYS[ex],
                cash_per_share=1., bonus=0., pay_date=DAYS[pay], pay_index=FIRST_SESSION + pay)


def order(branch, signal_day, *, buy, price=PRICE):
    branch.schedule([CODE] if buy else [], {CODE: price}, signal_day, 0, cause={CODE: "rebalance"})


class ForwardDividendRecordDate(unittest.TestCase):
    def test_buyer_after_empty_record_close_gets_no_dividend(self):
        branch = Branch()
        self.assertEqual(branch.execute(session(0))["holdings"], {})
        order(branch, DAYS[0], buy=True)
        bought = branch.execute(session(1))
        self.assertEqual(bought["holdings"], {CODE: 100})
        ex = branch.execute(session(2, distribution(0, 2, 3)))
        pay = branch.execute(session(3))
        self.assertEqual((ex["receivable_cents"], pay["receivable_cents"]), (0, 0))
        self.assertEqual((ex["cash_cents"], pay["cash_cents"]), (bought["cash_cents"], bought["cash_cents"]))

    def test_sold_record_lot_gets_gross_claim_and_net_cash_despite_new_lot(self):
        branch = Branch()
        order(branch, "2027-01-08", buy=True)
        self.assertEqual(branch.execute(session(0))["holdings"], {CODE: 100})
        order(branch, DAYS[0], buy=False)
        self.assertEqual(branch.execute(session(1))["holdings"], {})
        order(branch, DAYS[1], buy=True)
        self.assertEqual(branch.execute(session(2))["holdings"], {CODE: 100})
        ex = branch.execute(session(3, distribution(0, 3, 4)))
        self.assertEqual((ex["receivable_cents"], ex["actions"]["cash_cents"]), (10_000, 0))
        self.assertEqual(ex["bridge"]["corporate_at_open_cents"], 10_000)
        pay = branch.execute(session(4))
        self.assertEqual((pay["cash_cents"] - ex["cash_cents"], pay["receivable_cents"]), (8_000, 0))
        self.assertEqual(pay["bridge"]["dividend_tax_cents"], 2_000)
        order(branch, DAYS[4], buy=False)
        sold = branch.execute(session(5))
        self.assertEqual((sold["holdings"], sold["bridge"]["dividend_tax_cents"]), ({}, 0))

    def test_same_day_ex_and_pay_after_full_sale(self):
        branch = Branch()
        order(branch, "2027-01-08", buy=True)
        self.assertEqual(branch.execute(session(0))["holdings"], {CODE: 100})
        order(branch, DAYS[0], buy=False)
        flat = branch.execute(session(1))
        self.assertEqual(flat["holdings"], {})
        paid = branch.execute(session(2, distribution(0, 2, 2)))
        self.assertEqual(paid["bridge"]["corporate_at_open_cents"], 10_000)
        self.assertEqual(paid["bridge"]["dividend_tax_cents"], 2_000)
        self.assertEqual(paid["cash_cents"] - flat["cash_cents"], 8_000)
        self.assertEqual((paid["holdings"], paid["receivable_cents"], paid["fills"]), ({}, 0, []))

    def test_adjacent_record_close_matches_overnight_book_cent_for_cent(self):
        branch = Branch()
        order(branch, "2027-01-08", buy=True)
        branch.execute(session(0))
        overnight = branch.fork()
        order(branch, DAYS[0], buy=False)
        order(overnight, DAYS[0], buy=False)
        for index in (1, 2):
            day = session(1, distribution(0, 1, 2)) if index == 1 else session(2)
            reference = day_market(day)
            # Replay exactly the same tape through the research book's overnight-entitlement path.
            reference.stock.record_date_actions = []
            if index == 1:
                reference.stock.events = {day["index"]: {CODE: [dict(holder_cash=1., bonus=0., pay_date=DAYS[2])]}}
            expected = overnight.execute(day, reference)
            actual = branch.execute(day)
            for field in ("cash_cents", "receivable_cents", "holdings", "nav_cents", "fills", "bridge"):
                self.assertEqual(actual[field], expected[field], (index, field))

    def test_snapshot_fork_and_replay_preserve_locked_bonus_and_pay_once(self):
        branch = Branch()
        order(branch, "2027-01-08", buy=True)
        branch.execute(session(0))
        order(branch, DAYS[0], buy=False)
        self.assertEqual(branch.execute(session(1))["holdings"], {})
        before = branch.fingerprint()
        fork = branch.fork()
        revived = Branch.restore(json.loads(json.dumps(branch.snapshot())))
        event = distribution(0, 2, 3) | dict(bonus=.5, share_date=DAYS[4], share_index=FIRST_SESSION + 4)
        day = session(2, event)
        ex = fork.execute(day)
        self.assertEqual(ex, revived.execute(day))
        self.assertEqual(fork.fingerprint(), revived.fingerprint())
        self.assertEqual(branch.fingerprint(), before)
        self.assertEqual((ex["receivable_cents"], ex["holdings"]), (10_000, {CODE: 50}))
        pos = fork.account.positions[STOCK][CODE]
        self.assertEqual((pos.locked, pos.lots[0].bought), (50, date.fromisoformat(DAYS[0]).toordinal()))
        after = fork.fingerprint()
        with self.assertRaisesRegex(ValueError, "already closed"):
            fork.execute(day)
        self.assertEqual(fork.fingerprint(), after)

        in_transit = Branch.restore(json.loads(json.dumps(fork.snapshot())))
        for index in (3, 4, 5):
            result = fork.execute(session(index))
            self.assertEqual(result, in_transit.execute(session(index)))
            self.assertEqual(fork.fingerprint(), in_transit.fingerprint())
            self.assertEqual(result["actions"]["cash_cents"], 8_000 if index == 3 else 0)
            self.assertEqual(result["bridge"]["dividend_tax_cents"], 2_000 if index == 3 else 0)
            self.assertEqual(result["receivable_cents"], 0)
            self.assertEqual(result["holdings"], {CODE: 50})
            self.assertEqual(fork.account.positions[STOCK][CODE].locked, 50 if index == 3 else 0)

    def test_missing_record_session_blocks_even_if_account_is_flat(self):
        branch = Branch()
        branch.execute(session(1))
        before = branch.fingerprint()
        with self.assertRaisesRegex(ValueError, r"Missing record-date closing inventory: 600001\.SH 2027-01-11"):
            branch.execute(session(2, distribution(0, 2, 3)))
        self.assertEqual(branch.fingerprint(), before)

    def test_delisting_before_bonus_unlock_does_not_revive_stock_on_restore(self):
        branch = Branch()
        order(branch, "2027-01-08", buy=True)
        self.assertEqual(branch.execute(session(0))["holdings"], {CODE: 100})
        order(branch, DAYS[0], buy=False)
        self.assertEqual(branch.execute(session(1))["holdings"], {})
        bonus = dict(code=CODE, event_id="share-notice", record_date=DAYS[0], ex_date=DAYS[2],
                     cash_per_share=0., bonus=.1, share_date=DAYS[3], share_index=FIRST_SESSION + 3)
        day = session(2, bonus)
        day["terminal"] = [dict(code=CODE, last_index=day["index"], last_day=day["day"], last_close_cents=PRICE)]
        settled = branch.execute(day)
        self.assertEqual(settled["holdings"], {})
        self.assertEqual([(f["shares"], f["settlement"]) for f in settled["fills"]], [(10, True)])
        restored = Branch.restore(json.loads(json.dumps(branch.snapshot())))
        self.assertEqual(restored.fingerprint(), branch.fingerprint())
        after_unlock = restored.execute(session(3))
        self.assertEqual(after_unlock, branch.execute(session(3)))
        self.assertEqual((after_unlock["holdings"], after_unlock["fills"]), ({}, []))
        self.assertEqual(after_unlock["cash_cents"], settled["cash_cents"])
        self.assertEqual(after_unlock["nav_cents"], settled["nav_cents"])

    def test_partial_fifo_sale_preserves_remaining_tax_basis(self):
        # One slot buys two lots at this price. One sale before ex-date fills only the first 100 shares.
        price = 70_000
        branch = Branch()
        order(branch, "2027-01-08", buy=True, price=price)
        self.assertEqual(branch.execute(session(0, price=price))["holdings"], {CODE: 200})
        order(branch, DAYS[0], buy=False, price=price)
        self.assertEqual(branch.execute(session(1, price=price, cap=7_000_000))["holdings"], {CODE: 100})
        ex = branch.execute(session(2, distribution(0, 2, 3), price=price, opened=False))
        pay = branch.execute(session(3, price=price, opened=False))
        self.assertEqual(ex["receivable_cents"], 20_000)
        self.assertEqual((pay["actions"]["cash_cents"], pay["bridge"]["dividend_tax_cents"]), (18_000, 2_000))
        sold = branch.execute(session(4, price=price))
        self.assertEqual((sold["holdings"], sold["bridge"]["dividend_tax_cents"]), ({}, 2_000))
