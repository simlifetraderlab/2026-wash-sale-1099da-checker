#!/usr/bin/env python3
"""Unit tests for the wash-sale screen and the crypto 1099-DA FIFO check."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import crypto_1099da_check as crypto
import wash_sale_check as wash

SAMPLES = os.path.join(ROOT, "samples")


def write_csv(directory: str, name: str, text: str) -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


class WashSaleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def flags_for(self, text: str):
        path = write_csv(self.tmp.name, "trades.csv", text)
        trades = wash.read_trades(path)
        lots, slices, warnings = wash.match_fifo(trades)
        return wash.find_wash_sales(lots, slices), slices, warnings

    def test_sample_cross_year_and_partial(self) -> None:
        path = os.path.join(SAMPLES, "broker_trades.csv")
        trades = wash.read_trades(path)
        lots, slices, warnings = wash.match_fifo(trades)
        flags = wash.find_wash_sales(lots, slices)
        self.assertEqual(warnings, [])
        by_symbol = {flag.slice.symbol: flag for flag in flags}
        self.assertEqual(set(by_symbol), {"MSFT", "TSLA"})

        msft = by_symbol["MSFT"]
        self.assertTrue(msft.cross_year)
        self.assertEqual(msft.deferred_loss, Decimal("602.00"))
        self.assertEqual(msft.replacement_qty, Decimal("20"))

        tsla = by_symbol["TSLA"]
        self.assertFalse(tsla.cross_year)
        self.assertEqual(tsla.replacement_qty, Decimal("4"))
        self.assertEqual(tsla.deferred_loss, Decimal("120"))
        self.assertEqual(tsla.allowed_loss, Decimal("180"))

    def test_repurchase_on_day_30_is_flagged(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-01-01,XYZ,BUY,10,50\n"
            "2026-02-01,XYZ,SELL,10,40\n"
            "2026-03-03,XYZ,BUY,10,41\n"
        )
        # 2026-02-01 to 2026-03-03 is 30 days.
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0].deferred_loss, Decimal("100"))

    def test_repurchase_on_day_31_is_not_flagged(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-01-01,XYZ,BUY,10,50\n"
            "2026-02-01,XYZ,SELL,10,40\n"
            "2026-03-04,XYZ,BUY,10,41\n"
        )
        self.assertEqual(flags, [])

    def test_original_purchase_is_not_its_own_replacement(self) -> None:
        flags, slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-05-01,XYZ,BUY,10,50\n"
            "2026-05-10,XYZ,SELL,10,40\n"
        )
        self.assertEqual(len(slices), 1)
        self.assertLess(slices[0].gain, 0)
        self.assertEqual(flags, [])

    def test_gain_sale_is_not_a_wash_sale(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-05-01,XYZ,BUY,10,40\n"
            "2026-05-10,XYZ,SELL,10,55\n"
            "2026-05-12,XYZ,BUY,10,54\n"
        )
        self.assertEqual(flags, [])

    def test_prior_purchase_still_held_can_replace(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-04-01,XYZ,BUY,10,50\n"
            "2026-04-10,XYZ,BUY,10,48\n"
            "2026-04-20,XYZ,SELL,10,40\n"
        )
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0].replacements[0][0].isoformat(), "2026-04-10")
        self.assertEqual(flags[0].deferred_loss, Decimal("100"))

    def test_january_sale_after_december_purchase_is_cross_year(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-12-01,XYZ,BUY,5,30\n"
            "2026-12-20,XYZ,BUY,5,28\n"
            "2027-01-05,XYZ,SELL,5,20\n"
        )
        self.assertEqual(len(flags), 1)
        self.assertTrue(flags[0].cross_year)
        self.assertEqual(flags[0].deferred_loss, Decimal("50"))

    def test_replacement_shares_are_not_reused(self) -> None:
        flags, _slices, _warnings = self.flags_for(
            "date,symbol,action,qty,price\n"
            "2026-03-01,XYZ,BUY,10,50\n"
            "2026-03-02,XYZ,BUY,10,50\n"
            "2026-03-10,XYZ,SELL,10,40\n"
            "2026-03-11,XYZ,SELL,10,40\n"
            "2026-03-15,XYZ,BUY,10,39\n"
        )
        # First loss consumes the still-held second lot (10).
        # Second loss can use the later repurchase (10).
        self.assertEqual(len(flags), 2)
        self.assertEqual(sum((flag.deferred_loss for flag in flags), Decimal("0")), Decimal("200"))

    def test_cli_sample_and_bad_input(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = wash.main([os.path.join(SAMPLES, "broker_trades.csv")])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Possible deferred (disallowed) loss: 722.00", text)
        self.assertIn("cross-year", text)
        self.assertIn("Not tax or legal advice.", text)

        err = io.StringIO()
        with redirect_stderr(err):
            code = wash.main([os.path.join(self.tmp.name, "missing.csv")])
        self.assertEqual(code, 2)
        self.assertIn("Error:", err.getvalue())


class CryptoFifoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sample_fifo_and_basis_difference(self) -> None:
        trades = crypto.read_trades(os.path.join(SAMPLES, "crypto_trades.csv"))
        disposals, warnings = crypto.fifo_disposals(trades)
        self.assertEqual(warnings, [])
        in_2026 = [item for item in disposals if item.date.year == 2026]
        proceeds = sum((item.proceeds for item in in_2026), Decimal("0"))
        basis = sum((item.basis for item in in_2026), Decimal("0"))
        self.assertEqual(proceeds, Decimal("31966.00"))
        self.assertEqual(basis, Decimal("29632.00"))
        self.assertEqual(proceeds - basis, Decimal("2334.00"))

        reported = crypto.read_1099da(os.path.join(SAMPLES, "form_1099da.csv"), 2026)
        self.assertEqual(reported.proceeds, Decimal("31966.00"))
        self.assertEqual(reported.basis, Decimal("26832.00"))
        self.assertIsNone(reported.gain)

    def test_fifo_uses_oldest_lot_first(self) -> None:
        path = write_csv(
            self.tmp.name,
            "crypto.csv",
            "date,symbol,action,qty,price\n"
            "2026-01-01,BTC,BUY,1,100\n"
            "2026-02-01,BTC,BUY,1,300\n"
            "2026-03-01,BTC,SELL,1,200\n",
        )
        disposals, warnings = crypto.fifo_disposals(crypto.read_trades(path))
        self.assertEqual(warnings, [])
        self.assertEqual(len(disposals), 1)
        self.assertEqual(disposals[0].basis, Decimal("100"))
        self.assertEqual(disposals[0].gain, Decimal("100"))

    def test_year_filter_keeps_prior_lots(self) -> None:
        path = write_csv(
            self.tmp.name,
            "crypto.csv",
            "date,symbol,action,qty,price,fees\n"
            "2025-06-01,ETH,BUY,2,1000,0\n"
            "2025-07-01,ETH,SELL,1,1100,0\n"
            "2026-02-01,ETH,SELL,1,1500,0\n",
        )
        disposals, _warnings = crypto.fifo_disposals(crypto.read_trades(path))
        in_2026 = [item for item in disposals if item.date.year == 2026]
        self.assertEqual(len(in_2026), 1)
        self.assertEqual(in_2026[0].basis, Decimal("1000"))
        self.assertEqual(in_2026[0].proceeds, Decimal("1500"))

    def test_cli_reports_difference(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = crypto.main(
                [
                    os.path.join(SAMPLES, "crypto_trades.csv"),
                    os.path.join(SAMPLES, "form_1099da.csv"),
                    "--year",
                    "2026",
                ]
            )
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Proceeds: 31966.00", text)
        self.assertIn("2800.00", text)
        self.assertIn("Difference found", text)
        self.assertIn("Not tax or legal advice.", text)

    def test_cli_reported_proceeds_flag_matches(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = crypto.main(
                [
                    os.path.join(SAMPLES, "crypto_trades.csv"),
                    "--year",
                    "2026",
                    "--reported-proceeds",
                    "31966.00",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("No difference of $0.01 or more", out.getvalue())

    def test_unmatched_sell_warns(self) -> None:
        path = write_csv(
            self.tmp.name,
            "crypto.csv",
            "date,symbol,action,qty,price\n"
            "2026-01-01,SOL,BUY,1,10\n"
            "2026-01-02,SOL,SELL,3,12\n",
        )
        disposals, warnings = crypto.fifo_disposals(crypto.read_trades(path))
        self.assertEqual(len(disposals), 1)
        self.assertEqual(disposals[0].qty, Decimal("1"))
        self.assertEqual(len(warnings), 1)


if __name__ == "__main__":
    unittest.main()
