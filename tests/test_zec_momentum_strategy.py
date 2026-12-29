import unittest

from zec_momentum_strategy import (
    MarketSnapshot, ZEC_SOL_MINT, evaluate_entry, evaluate_position,
)


def good_snapshot(**overrides):
    values = dict(
        mint=ZEC_SOL_MINT, price_usd=42.0, change_1m_pct=0.4,
        change_5m_pct=1.2, buy_sell_ratio_5m=1.5, volume_5m_usd=25000,
        liquidity_usd=500000, pullback_from_recent_high_pct=1.8,
        recovery_from_recent_low_pct=0.8, round_trip_net_pnl_pct=0.7,
        route_buy_available=True, route_sell_available=True, developer_sold=False,
        trend_15m_pct=0.6, trend_1h_pct=1.4, volume_expansion_5m=1.5,
        volatility_5m_pct=1.2, quote_age_seconds=1.0,
        estimated_price_impact_pct=0.1,
    )
    values.update(overrides)
    return MarketSnapshot(**values)


class ZecMomentumStrategyTests(unittest.TestCase):
    def test_buy_after_pullback_recovery(self):
        result = evaluate_entry(good_snapshot())
        self.assertEqual(result.action, "BUY")
        self.assertEqual(result.trade_usd, 3.0)

    def test_rejects_missing_confirmation_data(self):
        self.assertEqual(evaluate_entry(good_snapshot(trend_1h_pct=None)).reason,
                         "missing_confirmation_data")

    def test_rejects_downtrend_on_higher_timeframe(self):
        self.assertEqual(evaluate_entry(good_snapshot(trend_1h_pct=-0.2)).reason,
                         "higher_timeframe_trend_not_confirmed")

    def test_rejects_stale_quote(self):
        self.assertEqual(evaluate_entry(good_snapshot(quote_age_seconds=6)).reason,
                         "quote_too_old")

    def test_rejects_negative_quote_age_and_impact(self):
        self.assertEqual(evaluate_entry(good_snapshot(quote_age_seconds=-1)).reason,
                         "invalid_confirmation_data")
        self.assertEqual(evaluate_entry(good_snapshot(estimated_price_impact_pct=-0.1)).reason,
                         "invalid_confirmation_data")

    def test_rejects_high_price_impact(self):
        self.assertEqual(evaluate_entry(good_snapshot(estimated_price_impact_pct=0.8)).reason,
                         "price_impact_too_high")

    def test_rejects_excessive_volatility(self):
        self.assertEqual(evaluate_entry(good_snapshot(volatility_5m_pct=3.0)).reason,
                         "volatility_too_high")

    def test_rejects_wrong_mint(self):
        self.assertEqual(evaluate_entry(good_snapshot(mint="So11111111111111111111111111111111111111112")).reason,
                         "mint_not_allowlisted")

    def test_rejects_missing_sell_route(self):
        self.assertEqual(evaluate_entry(good_snapshot(route_sell_available=False)).reason,
                         "two_way_route_unavailable")

    def test_rejects_spike_chase(self):
        self.assertEqual(evaluate_entry(good_snapshot(change_1m_pct=4.0)).reason,
                         "avoid_chasing_spike")

    def test_rejects_weak_buy_pressure(self):
        self.assertEqual(evaluate_entry(good_snapshot(buy_sell_ratio_5m=0.8)).reason,
                         "buying_pressure_not_confirmed")

    def test_rejects_fee_negative_edge(self):
        self.assertEqual(evaluate_entry(good_snapshot(round_trip_net_pnl_pct=-0.4)).reason,
                         "fees_and_slippage_leave_no_edge")

    def test_rejects_developer_sell_before_entry(self):
        self.assertEqual(evaluate_entry(good_snapshot(developer_sold=True)).reason,
                         "developer_sell_detected")

    def test_trade_cap(self):
        self.assertEqual(evaluate_entry(good_snapshot(), 3.01).reason,
                         "trade_size_outside_cap")

    def test_developer_sell_exits_position_even_without_route(self):
        self.assertEqual(evaluate_position(
            good_snapshot(developer_sold=True, route_sell_available=False), 40).action,
            "SELL")

    def test_reversal_exits_position(self):
        snap = good_snapshot(change_1m_pct=-2.0, change_5m_pct=-3.0)
        self.assertEqual(evaluate_position(snap, 40, net_return_pct=-0.4).reason,
                         "momentum_reversal")

    def test_stop_and_target_use_net_return_not_price_proxy(self):
        snap = good_snapshot(price_usd=39.9)
        self.assertEqual(evaluate_position(snap, 40, net_return_pct=-2.1).reason,
                         "hard_stop_loss_net")
        self.assertEqual(evaluate_position(snap, 40, net_return_pct=2.1).reason,
                         "take_profit_net")

    def test_holds_when_net_return_is_missing(self):
        self.assertEqual(evaluate_position(good_snapshot(), 40).reason,
                         "net_return_unavailable")

    def test_holds_without_reversal(self):
        self.assertEqual(evaluate_position(good_snapshot(), 40, net_return_pct=0.2).action,
                         "HOLD")


if __name__ == "__main__":
    unittest.main()
