import unittest
from unittest.mock import patch

import raydium_jupiter


class RaydiumJupiterTests(unittest.TestCase):
    def test_quote_request_is_quote_only_without_taker(self):
        with patch.object(raydium_jupiter._SESSION, "get") as get:
            response = get.return_value
            response.json.return_value = {
                "outAmount": "12345",
                "routePlan": [{"swapInfo": {"label": "Raydium"}}],
            }
            quote = raydium_jupiter.jupiter_quote(
                raydium_jupiter.SOL_MINT, "A" * 32, 1000000
            )
            self.assertEqual(quote["outAmount"], "12345")
            params = get.call_args.kwargs["params"]
            self.assertNotIn("taker", params)
            self.assertEqual(get.call_args.args[0], raydium_jupiter.JUPITER_ORDER_URL)

    def test_sellability_requires_both_buy_and_sell_quotes(self):
        buy = {"outAmount": "500000", "routePlan": [{"swapInfo": {}}],
               "priceImpactPct": "0.001"}
        sell = {"outAmount": "900000", "routePlan": [{"swapInfo": {}}],
                "priceImpactPct": "0.002"}
        with patch.object(raydium_jupiter, "jupiter_quote", side_effect=[buy, sell]) as quote:
            result = raydium_jupiter.screen_sellability("A" * 32, 0.001)
        self.assertTrue(result["sellable"])
        self.assertEqual(quote.call_count, 2)
        self.assertEqual(quote.call_args_list[1].args[0], "A" * 32)
        self.assertEqual(quote.call_args_list[1].args[1], raydium_jupiter.SOL_MINT)

    def test_missing_sell_route_rejects_candidate(self):
        buy = {"outAmount": "500000", "routePlan": [{"swapInfo": {}}]}
        sell = {"outAmount": "0", "routePlan": []}
        with patch.object(raydium_jupiter, "jupiter_quote", side_effect=[buy, sell]):
            result = raydium_jupiter.screen_sellability("A" * 32)
        self.assertFalse(result["sellable"])
        self.assertEqual(result["reason"], "no_sell_route")

    def test_quote_failure_fails_closed(self):
        with patch.object(raydium_jupiter, "jupiter_quote", side_effect=__import__("requests").ConnectionError("no route")):
            result = raydium_jupiter.screen_sellability("A" * 32)
        self.assertFalse(result["sellable"])
        self.assertEqual(result["reason"], "quote_unavailable")

    def test_invalid_mint_is_rejected_without_api_call(self):
        with patch.object(raydium_jupiter, "jupiter_quote") as quote:
            result = raydium_jupiter.screen_sellability("bad")
        self.assertFalse(result["sellable"])
        quote.assert_not_called()


if __name__ == "__main__":
    unittest.main()
