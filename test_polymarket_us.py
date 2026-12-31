import base64
import unittest
from unittest.mock import Mock

from polymarket_us import (
    PolymarketUSClient, PolymarketUSError, live_trading_is_armed,
    validate_cash_order,
)


def test_env(**overrides):
    env = {
        "POLYMARKET_US_API_KEY_ID": "test-key-id",
        "POLYMARKET_US_SECRET_KEY": base64.b64encode(b"x" * 32).decode(),
    }
    env.update(overrides)
    return env


class Response:
    ok = True
    status_code = 200
    def __init__(self, body):
        self.body = body
    def json(self):
        return self.body


class Ledger:
    def __init__(self):
        self.reservations = []
        self.submitted = []
    def reserve(self, *args):
        self.reservations.append(args)
    def mark_submitted(self, *args):
        self.submitted.append(args)


class PolymarketUSTests(unittest.TestCase):
    def test_live_gate_defaults_off_and_requires_three_switches(self):
        self.assertFalse(live_trading_is_armed({}))
        env = {"POLYMARKET_US_LIVE_TRADING_ENABLED": "true",
               "POLYMARKET_US_LIVE_KILL_SWITCH": "false"}
        self.assertFalse(live_trading_is_armed(env))
        env["POLYMARKET_US_EXECUTION_ARMED"] = "true"
        self.assertTrue(live_trading_is_armed(env))

    def test_hard_three_dollar_cap_cannot_be_raised(self):
        self.assertEqual(validate_cash_order(3, 50), 3.0)
        with self.assertRaises(PolymarketUSError):
            validate_cash_order(3.01, 50)

    def test_rejects_invalid_amounts(self):
        for amount in (0, -1, True, float("nan"), float("inf")):
            with self.subTest(amount=amount):
                with self.assertRaises(PolymarketUSError):
                    validate_cash_order(amount)

    def test_reads_portfolio_positions_from_official_us_endpoint(self):
        session = Mock()
        session.request.return_value = Response({"positions": {}, "eof": True})
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        self.assertEqual(client.get_portfolio_positions(), {"positions": {}, "eof": True})
        self.assertEqual(session.request.call_args.kwargs["params"], {"limit": 100})
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/portfolio/positions"))


    def test_positions_are_paginated_until_eof(self):
        session = Mock()
        session.request.side_effect = [
            Response({"positions": {"market-a": {"netPositionDecimal": "1.5"}}, "eof": False,
                      "nextCursor": "cursor-2"}),
            Response({"positions": {"market-b": {"netPositionDecimal": "-2"}}, "eof": True}),
        ]
        client = PolymarketUSClient(test_env(), session=session)
        result = client.get_portfolio_positions()
        self.assertEqual(set(result["positions"]), {"market-a", "market-b"})
        self.assertTrue(result["eof"])
        self.assertEqual(session.request.call_args.kwargs["params"],
                         {"limit": 100, "cursor": "cursor-2"})
        self.assertEqual(session.request.call_count, 2)

    def test_positions_reject_repeated_cursor(self):
        session = Mock()
        session.request.side_effect = [
            Response({"positions": {}, "eof": False, "nextCursor": "same"}),
            Response({"positions": {}, "eof": False, "nextCursor": "same"}),
        ]
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaises(PolymarketUSError):
            client.get_portfolio_positions()


    def test_positions_reject_incomplete_pagination(self):
        session = Mock()
        session.request.return_value = Response({"positions": {}, "eof": False})
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaises(PolymarketUSError):
            client.get_portfolio_positions()

    def test_positions_reject_duplicate_market_across_pages(self):
        session = Mock()
        session.request.side_effect = [
            Response({"positions": {"market-a": {"netPositionDecimal": "1"}},
                      "eof": False, "nextCursor": "cursor-2"}),
            Response({"positions": {"market-a": {"netPositionDecimal": "2"}}, "eof": True}),
        ]
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaises(PolymarketUSError):
            client.get_portfolio_positions()

    def test_order_lookup_uses_documented_v2_read_endpoint(self):
        session = Mock()
        session.request.return_value = Response({"order": {
            "id": "order-1", "state": "ORDER_STATE_FILLED",
            "quantity": "3", "cumQuantity": "3", "leavesQuantity": "0",
        }})
        client = PolymarketUSClient(test_env(), session=session)
        result = client.get_order("order-1")
        self.assertEqual(result["order"]["state"], "ORDER_STATE_FILLED")
        self.assertEqual(
            session.request.call_args.args[:2],
            ("GET", "https://api.polymarket.us/v2/order/order-1"))

    def test_signs_timestamp_method_and_path(self):
        session = Mock()
        session.request.return_value = Response({"balances": []})
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        self.assertEqual(client.get_account_balances(), {"balances": []})
        kwargs = session.request.call_args.kwargs
        self.assertEqual(kwargs["headers"]["X-PM-Timestamp"], "1700000000000")
        self.assertTrue(kwargs["headers"]["X-PM-Signature"])
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/account/balances"))

    def test_buy_is_blocked_without_live_gates_before_reservation(self):
        session = Mock()
        client = PolymarketUSClient(test_env(), session=session)
        ledger = Ledger()
        with self.assertRaises(PolymarketUSError):
            client.create_market_buy("market-slug", 1, "signal-1", ledger, env=test_env())
        self.assertEqual(ledger.reservations, [])
        session.request.assert_not_called()

    def test_market_buy_uses_us_cash_amount_and_persists_order_id(self):
        session = Mock()
        session.request.return_value = Response({"id": "us-order-123", "executions": []})
        env = test_env(
            POLYMARKET_US_LIVE_TRADING_ENABLED="true",
            POLYMARKET_US_LIVE_KILL_SWITCH="false",
            POLYMARKET_US_EXECUTION_ARMED="true",
        )
        client = PolymarketUSClient(env, session=session)
        ledger = Ledger()
        result = client.create_market_buy("market-slug", 2.50, "signal-2", ledger)
        payload = session.request.call_args.kwargs["json"]
        self.assertEqual(payload["cashOrderQty"], {"value": "2.50", "currency": "USD"})
        self.assertEqual(payload["intent"], "ORDER_INTENT_BUY_LONG")
        self.assertEqual(result["order_id"], "us-order-123")
        self.assertEqual(ledger.submitted, [("signal-2", "us-order-123")])

    def test_market_buy_maps_short_direction_to_buy_short_intent(self):
        session = Mock()
        session.request.return_value = Response({"id": "us-order-short-1", "executions": []})
        env = test_env(
            POLYMARKET_US_LIVE_TRADING_ENABLED="true",
            POLYMARKET_US_LIVE_KILL_SWITCH="false",
            POLYMARKET_US_EXECUTION_ARMED="true",
        )
        client = PolymarketUSClient(env, session=session)
        ledger = Ledger()
        result = client.create_market_buy(
            "market-slug", 3.00, "signal-short-1", ledger, direction="short")
        payload = session.request.call_args.kwargs["json"]
        self.assertEqual(payload["intent"], "ORDER_INTENT_BUY_SHORT")
        self.assertEqual(result["amount_usd"], 3.0)

    def test_market_buy_rejects_unknown_direction_before_reservation(self):
        session = Mock()
        client = PolymarketUSClient(test_env(), session=session)
        ledger = Ledger()
        with self.assertRaises(PolymarketUSError):
            client.create_market_buy(
                "market-slug", 1.0, "signal-invalid-side", ledger,
                env=test_env(
                    POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                    POLYMARKET_US_LIVE_KILL_SWITCH="false",
                    POLYMARKET_US_EXECUTION_ARMED="true",
                ),
                direction="sideways")
        self.assertEqual(ledger.reservations, [])
        session.request.assert_not_called()

    def test_close_requires_fresh_position_confirmation_and_live_gates(self):
        session = Mock()
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaises(PolymarketUSError):
            client.close_position("market-slug", True, env=test_env())
        self.assertEqual(session.request.call_count, 0)

    def test_close_uses_documented_us_endpoint_and_does_not_claim_a_fill(self):
        session = Mock()
        session.request.return_value = Response({"id": "close-order-9", "executions": []})
        env = test_env(
            POLYMARKET_US_LIVE_TRADING_ENABLED="true",
            POLYMARKET_US_LIVE_KILL_SWITCH="false",
            POLYMARKET_US_EXECUTION_ARMED="true",
        )
        client = PolymarketUSClient(env, session=session)
        result = client.close_position("market-slug", True)
        self.assertEqual(session.request.call_args.args[:2],
                         ("POST", "https://api.polymarket.us/v1/order/close-position"))
        self.assertEqual(result["status"], "close_submitted_execution_reconciliation_required")

    def test_reservation_is_retained_if_exchange_response_is_ambiguous(self):
        session = Mock()
        session.request.return_value = Response({"executions": []})
        env = test_env(
            POLYMARKET_US_LIVE_TRADING_ENABLED="true",
            POLYMARKET_US_LIVE_KILL_SWITCH="false",
            POLYMARKET_US_EXECUTION_ARMED="true",
        )
        client = PolymarketUSClient(env, session=session)
        ledger = Ledger()
        with self.assertRaises(PolymarketUSError):
            client.create_market_buy("market-slug", 1, "signal-3", ledger)
        self.assertEqual(len(ledger.reservations), 1)
        self.assertEqual(ledger.submitted, [])


if __name__ == "__main__":
    unittest.main()
