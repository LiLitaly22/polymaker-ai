import unittest
from datetime import timezone

import Bot


class ScannerHelperTests(unittest.TestCase):
    def test_best_ask_chooses_lowest_valid_price(self):
        Bot.get_json = lambda url: {
            "asks": [
                {"price": "0.7", "size": "4"},
                {"price": "0.4", "size": "2"},
                {"price": "0.3", "size": "0"},
                {"price": "nan", "size": "9"},
                {"price": "bad", "size": "3"},
            ]
        }
        self.assertEqual(Bot.best_ask("token"), (0.4, 2.0))

    def test_best_ask_rejects_malformed_books(self):
        for book in (None, [], {}, {"asks": "bad"}, {"asks": []}):
            Bot.get_json = lambda url, value=book: value
            self.assertIsNone(Bot.best_ask("token"))

    def test_best_ask_rejects_boolean_price_and_size(self):
        Bot.get_json = lambda url: {
            "asks": [
                {"price": True, "size": 2},
                {"price": 0.4, "size": True},
                {"price": 0.5, "size": 3},
            ]
        }
        self.assertEqual(Bot.best_ask("token"), (0.5, 3.0))

    def test_best_ask_skips_malformed_levels(self):
        Bot.get_json = lambda url: {"asks": [None, {}, {"price": 0.5}]}
        self.assertIsNone(Bot.best_ask("token"))

    def test_parse_date_normalizes_zulu_to_utc(self):
        parsed = Bot.parse_date("2026-12-26T12:00:00Z")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_parse_date_assumes_utc_for_naive_timestamp(self):
        parsed = Bot.parse_date("2026-12-26T12:00:00")
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_parse_date_rejects_invalid_input(self):
        for value in (None, "", "not-a-date", 123):
            self.assertIsNone(Bot.parse_date(value))


if __name__ == "__main__":
    unittest.main()
