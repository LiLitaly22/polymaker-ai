import unittest
from decimal import Decimal

from polymarket_combo_strategy import (
    ComboStrategyError,
    combo_taker_fee,
    evaluate_combo_round_trip,
)


class ComboStrategyTests(unittest.TestCase):
    def test_official_combo_fee_examples(self):
        self.assertEqual(combo_taker_fee(100, "0.10", "BUY"), Decimal("1.02"))
        self.assertEqual(combo_taker_fee(100, "0.25", "BUY"), Decimal("1.78"))
        self.assertEqual(combo_taker_fee(100, "0.75", "SELL"), Decimal("2.90"))

    def test_fee_uses_half_even_rounding_at_exact_half_cent_boundaries(self):
        # These inputs produce unrounded fees of exactly $0.005 and $0.015.
        self.assertEqual(
            combo_taker_fee(1, "0.50", "BUY", theta="0.01015625"),
            Decimal("0.00"),
        )
        self.assertEqual(
            combo_taker_fee(1, "0.50", "BUY", theta="0.05015625"),
            Decimal("0.02"),
        )

    def test_round_trip_includes_both_taker_fees_and_no_rebate(self):
        result = evaluate_combo_round_trip("0.40", "0.45", 5)
        self.assertEqual(result["rebate_assumed_usd"], "0.00")
        self.assertFalse(result["live_execution"])
        self.assertLess(Decimal(result["net_profit_usd"]), Decimal(result["gross_profit_usd"]))

    def test_rejects_order_above_hard_three_dollar_cap(self):
        with self.assertRaises(ComboStrategyError):
            evaluate_combo_round_trip("0.50", "0.55", 7, max_notional_usd=50)

    def test_respects_lower_caller_cap_without_allowing_higher_cap(self):
        with self.assertRaises(ComboStrategyError):
            evaluate_combo_round_trip("0.50", "0.55", 5, max_notional_usd="2.00")
        with self.assertRaises(ComboStrategyError):
            evaluate_combo_round_trip("0.50", "0.55", 7, max_notional_usd="50.00")

    def test_rejects_invalid_inputs_and_sides(self):
        for args in (
            (0, "0.50", "BUY"),
            (1, "1.00", "BUY"),
            (1, "0.50", "HOLD"),
            (True, "0.50", "BUY"),
            (1, "NaN", "BUY"),
            (1, "Infinity", "BUY"),
        ):
            with self.subTest(args=args):
                with self.assertRaises(ComboStrategyError):
                    combo_taker_fee(*args)

    def test_rejects_invalid_taker_coefficients(self):
        for theta in ("-0.01", "1.01", "NaN"):
            with self.subTest(theta=theta):
                with self.assertRaises(ComboStrategyError):
                    combo_taker_fee(1, "0.50", "BUY", theta=theta)

    def test_profitable_after_fees_candidate_can_qualify(self):
        result = evaluate_combo_round_trip("0.30", "0.50", 5)
        self.assertTrue(result["eligible"])
        self.assertTrue(result["net_return_ok"])

    def test_one_hundred_fee_cases_across_buy_and_sell_prices(self):
        # 50 prices x 2 sides = 100 deterministic fee calculations.
        checked = 0
        for cents in range(1, 100, 2):
            price = Decimal(cents) / Decimal("100")
            for side in ("BUY", "SELL"):
                fee = combo_taker_fee(3, str(price), side)
                self.assertGreaterEqual(fee, Decimal("0"))
                self.assertEqual(fee, fee.quantize(Decimal("0.01")))
                checked += 1
        self.assertEqual(checked, 100)


if __name__ == "__main__":
    unittest.main()
