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


class ResponseWithStatus(Response):
    def __init__(self, body, status_code):
        super().__init__(body)
        self.status_code = status_code
        self.ok = 200 <= status_code < 300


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

    def test_rfq_access_probe_uses_official_read_only_trades_endpoint(self):
        session = Mock()
        session.request.return_value = Response({"trades": []})
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        result = client.check_rfq_access()
        self.assertEqual(result["status"], "accessible")
        self.assertTrue(result["access"])
        self.assertFalse(result["requester_combo_workflow_verified"])
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/rfqs/trades"))
        self.assertEqual(session.request.call_args.kwargs["params"], {"limit": 1})

    def test_rfq_access_probe_reports_beta_permission_denial_without_orders(self):
        session = Mock()
        session.request.return_value = ResponseWithStatus({"message": "forbidden"}, 403)
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        result = client.check_rfq_access()
        self.assertEqual(result["status"], "not_authorized_or_beta_not_enabled")
        self.assertFalse(result["access"])
        self.assertFalse(result["requester_combo_workflow_verified"])
        self.assertEqual(session.request.call_count, 1)

    def test_rfqs_queries_use_documented_paths_and_filters(self):
        session = Mock()
        session.request.side_effect = [
            Response({"rfqs": [], "cursor": ""}),
            Response({"quotes": [], "cursor": ""}),
        ]
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        self.assertEqual(client.get_rfqs(limit=25, status="RFQ_STATUS_OPEN"), {"rfqs": [], "cursor": ""})
        self.assertEqual(session.request.call_args_list[0].args[:2],
                         ("GET", "https://api.polymarket.us/v1/rfqs"))
        self.assertEqual(session.request.call_args_list[0].kwargs["params"],
                         {"limit": 25, "status": "RFQ_STATUS_OPEN"})
        self.assertEqual(client.get_rfqs_quotes(rfqId="rfq-1"), {"quotes": [], "cursor": ""})
        self.assertEqual(session.request.call_args_list[1].kwargs["params"], {"rfqId": "rfq-1"})

    def test_quote_query_requires_documented_filter(self):
        client = PolymarketUSClient(test_env(), session=Mock())
        with self.assertRaises(PolymarketUSError):
            client.get_rfqs_quotes(limit=10)

    def test_create_rfq_is_locked_without_live_gates_and_enforces_cap(self):
        session = Mock()
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaises(PolymarketUSError):
            client.create_rfq("combo-symbol", cash_order_qty="2.00", env=test_env())
        self.assertEqual(session.request.call_count, 0)
        env = test_env(POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                       POLYMARKET_US_LIVE_KILL_SWITCH="false",
                       POLYMARKET_US_EXECUTION_ARMED="true")
        with self.assertRaises(PolymarketUSError):
            client.create_rfq("combo-symbol", cash_order_qty="3.01", env=env)
        self.assertEqual(session.request.call_count, 0)

    def test_create_rfq_uses_documented_payload_and_requires_returned_id(self):
        session = Mock()
        session.request.return_value = Response({"rfqId": "rfq-123"})
        env = test_env(POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                       POLYMARKET_US_LIVE_KILL_SWITCH="false",
                       POLYMARKET_US_EXECUTION_ARMED="true")
        client = PolymarketUSClient(env, session=session)
        result = client.create_rfq("combo-symbol", cash_order_qty="2", env=env)
        self.assertEqual(result["rfq_id"], "rfq-123")
        self.assertEqual(session.request.call_args.kwargs["json"],
                         {"symbol": "combo-symbol", "restRemainder": False, "cashOrderQty": "2.00"})

    def test_accept_quote_requires_matching_fresh_active_quote_and_cap(self):
        session = Mock()
        session.request.return_value = Response({})
        env = test_env(POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                       POLYMARKET_US_LIVE_KILL_SWITCH="false",
                       POLYMARKET_US_EXECUTION_ARMED="true")
        client = PolymarketUSClient(env, session=session)
        rfq = {"id": "rfq-1", "cashOrderQty": "2.00"}
        quote = {"id": "q-1", "rfqId": "rfq-1", "status": "QUOTE_STATUS_ACTIVE"}
        result = client.accept_rfq_quote("rfq-1", "q-1", "SIDE_BUY", rfq, quote, env=env)
        self.assertEqual(result["status"], "quote_accepted_last_look_reconciliation_required")
        self.assertEqual(session.request.call_args.args[:2],
                         ("PUT", "https://api.polymarket.us/v1/rfqs/rfq-1/quotes/q-1/accept"))
        self.assertEqual(session.request.call_args.kwargs["json"], {"acceptedSide": "SIDE_BUY"})
        session.reset_mock()
        with self.assertRaises(PolymarketUSError):
            client.accept_rfq_quote("rfq-1", "q-1", "SIDE_BUY",
                                    {"id": "rfq-1", "cashOrderQty": "3.01"}, quote, env=env)
        session.request.assert_not_called()

    def test_requester_cannot_confirm_another_makers_accepted_quote(self):
        session = Mock()
        session.request.return_value = Response({"rfqUserId": "requester-user"})
        client = PolymarketUSClient(test_env(), session=session)
        accepted = {"id": "q-1", "rfqId": "rfq-1",
                    "status": "QUOTE_STATUS_ACCEPTED",
                    "creatorRfqUserId": "different-maker-user"}
        env = test_env(POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                       POLYMARKET_US_LIVE_KILL_SWITCH="false",
                       POLYMARKET_US_EXECUTION_ARMED="true")
        with self.assertRaisesRegex(PolymarketUSError, "not the selected quote's maker"):
            client.confirm_accepted_rfq_quote("rfq-1", "q-1", accepted, env=env)
        self.assertEqual(session.request.call_count, 1)
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/rfqs/user-id"))

    def test_quote_owner_can_confirm_accepted_quote(self):
        session = Mock()
        session.request.side_effect = [
            Response({"rfqUserId": "maker-user"}),
            Response({}),
        ]
        env = test_env(POLYMARKET_US_LIVE_TRADING_ENABLED="true",
                       POLYMARKET_US_LIVE_KILL_SWITCH="false",
                       POLYMARKET_US_EXECUTION_ARMED="true")
        client = PolymarketUSClient(env, session=session)
        accepted = {"id": "q-1", "rfqId": "rfq-1",
                    "status": "QUOTE_STATUS_ACCEPTED",
                    "creatorRfqUserId": "maker-user"}
        result = client.confirm_accepted_rfq_quote("rfq-1", "q-1", accepted, env=env)
        self.assertEqual(result["status"],
                         "maker_confirmation_submitted_reconciliation_required")
        self.assertEqual(session.request.call_args.args[:2],
                         ("PUT", "https://api.polymarket.us/v1/rfqs/rfq-1/quotes/q-1/confirm"))
        self.assertEqual(session.request.call_args.kwargs["json"], {})

    def test_reconcile_quote_reports_waiting_for_maker(self):
        session = Mock()
        session.request.return_value = Response({"quotes": [{
            "id": "q-1", "rfqId": "rfq-1", "status": "QUOTE_STATUS_ACCEPTED"
        }]})
        client = PolymarketUSClient(test_env(), session=session)
        result = client.reconcile_accepted_rfq_quote("rfq-1", "q-1")
        self.assertEqual(result["status"], "awaiting_maker_confirmation")
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/rfqs/quotes"))
        self.assertEqual(session.request.call_args.kwargs["params"],
                         {"rfqId": "rfq-1", "quoteId": "q-1"})

    def test_reconcile_executed_quote_requires_both_order_ids(self):
        session = Mock()
        session.request.return_value = Response({"quotes": [{
            "id": "q-1", "rfqId": "rfq-1", "status": "QUOTE_STATUS_EXECUTED",
            "rfqCreatorOrderId": "requester-order", "creatorOrderId": "maker-order"
        }]})
        client = PolymarketUSClient(test_env(), session=session)
        result = client.reconcile_accepted_rfq_quote("rfq-1", "q-1")
        self.assertEqual(result["status"],
                         "paired_orders_submitted_reconciliation_required")
        self.assertEqual(result["requester_order_id"], "requester-order")
        self.assertEqual(result["maker_order_id"], "maker-order")

    def test_reconcile_executed_quote_without_both_order_ids_fails_closed(self):
        session = Mock()
        session.request.return_value = Response({"quotes": [{
            "id": "q-1", "rfqId": "rfq-1", "status": "QUOTE_STATUS_EXECUTED",
            "rfqCreatorOrderId": "requester-order"
        }]})
        client = PolymarketUSClient(test_env(), session=session)
        with self.assertRaisesRegex(PolymarketUSError, "one or both paired order IDs"):
            client.reconcile_accepted_rfq_quote("rfq-1", "q-1")

    def test_reads_portfolio_positions_from_official_us_endpoint(self):
        session = Mock()
        session.request.return_value = Response({"positions": []})
        client = PolymarketUSClient(test_env(), session=session, clock=lambda: 1700000000)
        self.assertEqual(client.get_portfolio_positions(), {"positions": []})
        self.assertEqual(session.request.call_args.args[:2],
                         ("GET", "https://api.polymarket.us/v1/portfolio/positions"))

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
