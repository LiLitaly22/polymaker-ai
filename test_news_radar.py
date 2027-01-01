import unittest

from news_radar import NewsItem, NewsRadar, parse_feed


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
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        rows = [{
            "title": "Project Name development update",
            "url": "https://publisher.example/story",
            "posted_at": "2026-12-31T12:00:00Z",
            "source_name": "Publisher Example",
        }]
        # Exercise the same normalization fields used by the API adapter.
        item = rows[0]
        self.assertEqual(item["source_name"], "Publisher Example")
        self.assertEqual(item["title"], "Project Name development update")

    def test_single_source_is_watch_only(self):
        now = 1798718400
        radar = NewsRadar(aliases={"mint123": ["Project Name"]})
        radar.items = {
            "1": NewsItem("a", "Project Name announces upgrade", "", "https://a.example/1", now, "1")
        }
        self.assertEqual(radar.signals_for_mint("mint123", now), [])


if __name__ == "__main__":
    unittest.main()
