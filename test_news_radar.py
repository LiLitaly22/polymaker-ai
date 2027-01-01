import unittest

from news_radar import NewsItem, NewsRadar, parse_feed, _timestamp


class FakeResponse:
    def __init__(self, text):
        self.text = text
    def raise_for_status(self):
        return None


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.headers = {}
    def get(self, url, timeout=8, params=None):
        if url not in self.responses:
            raise RuntimeError("unexpected URL")
        return FakeResponse(self.responses[url])


class TrendRadarTests(unittest.TestCase):
    def test_known_designated_mint_has_verified_project_aliases(self):
        radar = NewsRadar()
        self.assertIn("the curse is lifted", radar.aliases[
            "no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump"
        ])

    def test_time_only_timestamp_is_anchored_to_utc_day(self):
        fallback = 1798718400
        parsed = _timestamp("11:59:00", fallback)
        self.assertLessEqual(parsed, fallback + 60)
        self.assertGreater(parsed, fallback - 24 * 60 * 60)

    def test_parses_rss_and_atom(self):
        rss = """<rss><channel><item><title>Token project launches</title>
        <link>https://news.example/a</link><pubDate>Wed, 31 Dec 2026 12:00:00 GMT</pubDate>
        <description>Official announcement</description></item></channel></rss>"""
        rows = parse_feed(rss, "example", now=1798718400)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].title, "Token project launches")
        atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Solana ecosystem update</title><link href="https://solana.example/a"/>
        <updated>2026-12-31T12:00:00Z</updated><summary>Details</summary>
        </entry></feed>"""
        self.assertEqual(len(parse_feed(atom, "atom", now=1798718400)), 1)

    def test_requires_two_independent_domains_and_curated_alias(self):
        now = 1798718400
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        radar.items = {
            "1": NewsItem("a", "Project Name announces upgrade", "", "https://a.example/1", now, "1"),
            "2": NewsItem("b", "Project Name update", "", "https://b.example/2", now, "2"),
        }
        signal = radar.signals_for_mint("mint123", now)
        self.assertEqual(len(signal), 1)
        self.assertEqual(signal[0]["independent_sources"], 2)
        self.assertFalse(signal[0]["trade_authorized"])

    def test_ticker_or_unrelated_story_does_not_match(self):
        now = 1798718400
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        radar.items = {
            "1": NewsItem("a", "ABC rises today", "", "https://a.example/1", now, "1"),
            "2": NewsItem("b", "ABC market update", "", "https://b.example/2", now, "2"),
        }
        self.assertEqual(radar.signals_for_mint("mint123", now), [])

    def test_benzinga_stream_payload_is_normalized(self):
        rows = NewsRadar._benzinga_items({
            "id": 42, "title": "Solana ecosystem announcement",
            "teaser": "Summary", "url": "https://benzinga.example/story",
            "created": "2026-12-31T12:00:00Z",
        }, 1798718400)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].source, "benzinga")
        self.assertEqual(rows[0].title, "Solana ecosystem announcement")

    def test_coingecko_news_payload_is_normalized(self):
        rows = NewsRadar._coingecko_items([{
            "title": "Project Name development update",
            "url": "https://publisher.example/story",
            "posted_at": "2026-12-31T12:00:00Z",
            "source_name": "Publisher Example",
        }], 1798718400)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].source, "coingecko:publisher_example")
        self.assertEqual(rows[0].title, "Project Name development update")

    def test_x_post_stream_item_preserves_author_and_timestamp(self):
        item = NewsRadar._x_post_item({
            "id": "12345", "text": "the curse is lifted is trending",
            "created_at": "2026-12-31T12:00:00Z", "author_id": "author-1",
        }, 1798718400)
        self.assertEqual(item.source, "x")
        self.assertEqual(item.author_id, "author-1")
        self.assertIn("12345", item.url)

    def test_three_distinct_x_authors_plus_publisher_corroborate(self):
        now = 1798718400
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        radar.items = {
            "publisher": NewsItem("news", "Project Name is in the news", "",
                                  "https://publisher.example/story", now, "publisher"),
            "x1": NewsItem("x", "Project Name is trending", "",
                           "https://x.com/i/web/status/1", now, "x1", "author-1"),
            "x2": NewsItem("x", "Project Name is trending", "",
                           "https://x.com/i/web/status/2", now, "x2", "author-2"),
            "x3": NewsItem("x", "Project Name is trending", "",
                           "https://x.com/i/web/status/3", now, "x3", "author-3"),
        }
        signal = radar.signals_for_mint("mint123", now)
        self.assertEqual(len(signal), 1)
        self.assertEqual(signal[0]["distinct_x_authors"], 3)
        self.assertEqual(signal[0]["independent_publisher_domains"], 1)

    def test_single_source_is_watch_only(self):
        now = 1798718400
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        radar.items = {
            "1": NewsItem("a", "Project Name announces upgrade", "", "https://a.example/1", now, "1")
        }
        self.assertEqual(radar.signals_for_mint("mint123", now), [])


if __name__ == "__main__":
    unittest.main()
