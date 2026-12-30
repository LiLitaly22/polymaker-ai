import asyncio
import json
import unittest

from pumpfun_event_monitor import PumpFunEventMonitor


CREATOR = "AArPXm8JatJiuyEffuC1un2Sc835SULa4uQqDcaGpAjV"
MINT = "91WNez8D22NwBssQbkzjy4s2ipFrzpmn5hfvWVe2aY5p"


class FakeWebsocket:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(json.loads(payload))


class PumpFunEventMonitorTests(unittest.TestCase):
    def test_live_disabled_monitor_does_not_start(self):
        monitor = PumpFunEventMonitor(env={"PUMP_FUN_LIVE_TRADING_ENABLED": "false"})
        self.assertIsNone(monitor.start())
        self.assertFalse(monitor.status()["connected"])
        self.assertEqual(monitor.status()["last_error"], "live_mode_disabled")

    def test_create_subscribes_creator_before_dispatch_and_unsubscribes_if_not_bought(self):
        websocket = FakeWebsocket()
        calls = []

        def handler(event):
            calls.append(event)
            return "slot_busy"

        monitor = PumpFunEventMonitor(event_handler=handler, env={})
        outcome = asyncio.run(monitor._handle_event(
            websocket,
            {"txType": "create", "mint": MINT, "traderPublicKey": CREATOR},
            set(),
        ))
        self.assertEqual(outcome, "slot_busy")
        self.assertEqual(
            websocket.sent,
            [
                {"method": "subscribeAccountTrade", "keys": [CREATOR]},
                {"method": "unsubscribeAccountTrade", "keys": [CREATOR]},
            ],
        )
        self.assertEqual(len(calls), 1)

    def test_confirmed_buy_keeps_creator_subscription_for_exit_monitoring(self):
        websocket = FakeWebsocket()
        monitor = PumpFunEventMonitor(
            event_handler=lambda event: "live_bought",
            env={},
        )
        subscribed = set()
        outcome = asyncio.run(monitor._handle_event(
            websocket,
            {"txType": "create", "mint": MINT, "traderPublicKey": CREATOR},
            subscribed,
        ))
        self.assertEqual(outcome, "live_bought")
        self.assertIn(CREATOR, subscribed)
        self.assertEqual(monitor.status()["active_mint"], MINT)
        self.assertEqual(monitor.status()["active_creator"], CREATOR)

    def test_creator_sell_unsubscribes_after_live_sell_confirmation(self):
        websocket = FakeWebsocket()
        monitor = PumpFunEventMonitor(
            event_handler=lambda event: "live_sold",
            env={},
        )
        subscribed = {CREATOR}
        monitor._set_status(active_mint=MINT, active_creator=CREATOR)
        outcome = asyncio.run(monitor._handle_event(
            websocket,
            {"txType": "sell", "mint": MINT, "traderPublicKey": CREATOR},
            subscribed,
        ))
        self.assertEqual(outcome, "live_sold")
        self.assertEqual(
            websocket.sent,
            [{"method": "unsubscribeAccountTrade", "keys": [CREATOR]}],
        )
        self.assertEqual(monitor.status()["active_mint"], None)
        self.assertEqual(subscribed, set())

    def test_rejected_second_launch_does_not_unsubscribe_active_creator(self):
        websocket = FakeWebsocket()
        monitor = PumpFunEventMonitor(
            event_handler=lambda event: "slot_busy",
            env={},
        )
        subscribed = {CREATOR}
        monitor._set_status(active_mint=MINT, active_creator=CREATOR)
        outcome = asyncio.run(monitor._handle_event(
            websocket,
            {"txType": "create", "mint": "2" + MINT[1:],
             "traderPublicKey": CREATOR},
            subscribed,
        ))
        self.assertEqual(outcome, "slot_busy")
        self.assertEqual(websocket.sent, [])
        self.assertIn(CREATOR, subscribed)
        self.assertEqual(monitor.status()["active_mint"], MINT)

    def test_invalid_creator_is_not_subscribed(self):
        websocket = FakeWebsocket()
        monitor = PumpFunEventMonitor(event_handler=lambda event: "rejected", env={})
        asyncio.run(monitor._handle_event(
            websocket,
            {"txType": "create", "mint": MINT, "traderPublicKey": "not-a-wallet"},
            set(),
        ))
        self.assertEqual(websocket.sent, [])


if __name__ == "__main__":
    unittest.main()
