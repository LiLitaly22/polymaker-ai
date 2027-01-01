"""Read-only crypto news ingestion for paper-only Trend Radar.

RSS sources are public publisher feeds. Optional API sources require the user's
own credentials. Headlines never authorize trades; exact mint/curated alias
matching and independent-source corroboration are required before a small
provider score is passed to movement_intelligence.
"""
from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import asyncio
import threading

import requests

LOG = logging.getLogger("trend_radar")

RSS_SOURCES = {
    "coindesk": ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    "cointelegraph": ("Cointelegraph", "https://cointelegraph.com/rss"),
    "decrypt": ("Decrypt", "https://decrypt.co/feed"),
    "theblock": ("The Block", "https://www.theblock.co/rss.xml"),
}
MAX_ITEM_AGE_SECONDS = 30 * 60


@dataclass(frozen=True)
class NewsItem:
    source: str
    title: str
    summary: str
    url: str
    published_at: float
    item_id: str
    author_id: str = ""

    @property
    def text(self) -> str:
        return (self.title + " " + self.summary).strip()


def _timestamp(value: str | None, fallback: float) -> float:
    if not value:
        return fallback
    # Benzinga's documented created field may be time-of-day only. Anchor it
    # to the latest UTC occurrence; do not silently treat it as an unknown-now
    # timestamp.
    if re.fullmatch(r"\d{2}:\d{2}:\d{2}", value.strip()):
        base = datetime.fromtimestamp(fallback, timezone.utc)
        hour, minute, second = (int(part) for part in value.split(":"))
        parsed_time = base.replace(hour=hour, minute=minute, second=second,
                                   microsecond=0)
        if parsed_time.timestamp() > fallback + 60:
            parsed_time -= timedelta(days=1)
        return parsed_time.timestamp()
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return fallback


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(xml_text: str, source: str, now: float | None = None) -> list[NewsItem]:
    """Parse RSS 2.0 or Atom without third-party XML dependencies."""
    now = time.time() if now is None else now
    root = ET.fromstring(xml_text)
    entries = [node for node in root.iter() if _local_name(node.tag) in ("item", "entry")]
    result = []
    for entry in entries:
        fields: dict[str, str] = {}
        for child in list(entry):
            key = _local_name(child.tag)
            value = (child.text or "").strip()
            if key == "link" and not value:
                value = str(child.attrib.get("href") or "").strip()
            if value and key not in fields:
                fields[key] = value
        title = fields.get("title", "")
        link = fields.get("link", "")
        summary = fields.get("description") or fields.get("summary") or fields.get("content", "")
        if not title or not link:
            continue
        published = _timestamp(fields.get("pubdate") or fields.get("published")
                               or fields.get("updated") or fields.get("date"), now)
        identity = link or (title + str(published))
        item_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        result.append(NewsItem(source, title[:500], summary[:3000], link[:2000],
                               published, item_id))
    return result


class NewsRadar:
    def __init__(self, session: requests.Session | None = None,
                 aliases: dict[str, list[str]] | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": "PolyMaker-TrendRadar/1.0"})
        self.aliases = aliases if aliases is not None else self._load_aliases()
        self.items: dict[str, NewsItem] = {}
        self.last_poll = 0.0
        self.last_cryptopanic_poll = 0.0
        self.last_coingecko_poll = 0.0
        self.last_errors: dict[str, str] = {}
        self.last_poll_at: float | None = None
        self._x_stop: threading.Event | None = None

    @staticmethod
    def _load_aliases() -> dict[str, list[str]]:
        raw = os.getenv("NEWS_TOKEN_ALIASES_JSON", "{}")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("NEWS_TOKEN_ALIASES_JSON must be valid JSON") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("NEWS_TOKEN_ALIASES_JSON must be a mint-to-aliases object")
        clean: dict[str, list[str]] = {
            "no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump": [
                "the curse is lifted", "free the curse is lifted"
            ]
        }
        for mint, aliases in parsed.items():
            if not isinstance(mint, str) or not isinstance(aliases, list):
                continue
            clean[mint] = [a.strip() for a in aliases
                           if isinstance(a, str) and len(a.strip()) >= 4]
        return clean

    def _fetch_one_rss(self, key: str, url: str, now: float) -> list[NewsItem]:
        # Use an isolated session per worker; requests.Session is not shared
        # concurrently between threads.
        with requests.Session() as session:
            session.headers.update({"User-Agent": "PolyMaker-TrendRadar/1.0"})
            response = session.get(url, timeout=8)
            response.raise_for_status()
            return parse_feed(response.text, key, now)

    def _fetch_rss(self, now: float) -> list[NewsItem]:
        found: list[NewsItem] = []
        # One slow publisher must not hold up the other feeds.
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(self._fetch_one_rss, key, name_url[1], now): key
                for key, name_url in RSS_SOURCES.items()
            }
            for future in as_completed(futures):
                key = futures[future]
                try:
                    found.extend(future.result())
                    self.last_errors.pop(key, None)
                except (requests.RequestException, ET.ParseError, ValueError) as exc:
                    self.last_errors[key] = type(exc).__name__
                    LOG.warning("Trend Radar source %s unavailable: %s", key, type(exc).__name__)
        return found


    @staticmethod
    def _coingecko_items(payload: Any, now: float) -> list[NewsItem]:
        rows = payload if isinstance(payload, list) else (
            payload.get("data", []) if isinstance(payload, dict) else []
        )
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "")
            url = str(row.get("url") or "")
            if not title or not url:
                continue
            published = _timestamp(row.get("posted_at"), now)
            identity = str(row.get("id") or url)
            source = str(row.get("source_name") or "coingecko")
            items.append(NewsItem(
                "coingecko:" + source.lower().replace(" ", "_"),
                title[:500], str(row.get("description") or "")[:3000],
                url[:2000], published,
                hashlib.sha256(identity.encode()).hexdigest(),
            ))
        return items

    def _fetch_coingecko(self, now: float) -> list[NewsItem]:
        key = os.getenv("COINGECKO_API_KEY", "").strip()
        if not key:
            return []
        try:
            response = self.session.get(
                "https://pro-api.coingecko.com/api/v3/news",
                headers={"x-cg-pro-api-key": key},
                params={"language": "en"},
                timeout=8,
            )
            response.raise_for_status()
            items = self._coingecko_items(response.json(), now)
            self.last_errors.pop("coingecko", None)
            return items
        except (requests.RequestException, ValueError, TypeError) as exc:
            self.last_errors["coingecko"] = type(exc).__name__
            LOG.warning("Trend Radar CoinGecko unavailable: %s", type(exc).__name__)
            return []

    def _fetch_cryptopanic(self, now: float) -> list[NewsItem]:
        token = os.getenv("CRYPTOPANIC_AUTH_TOKEN", "").strip()
        if not token:
            return []
        plan = os.getenv("CRYPTOPANIC_API_PLAN", "developer").strip()
        if plan not in ("developer", "growth", "enterprise"):
            self.last_errors["cryptopanic"] = "invalid_api_plan"
            return []
        try:
            response = self.session.get(
                f"https://cryptopanic.com/api/{plan}/v2/posts/",
                params={"auth_token": token, "public": "true"},
                timeout=8,
            )
            response.raise_for_status()
            payload = response.json()
            items = []
            for row in payload.get("results", []):
                title = str(row.get("title") or "")
                url = str(row.get("url") or "")
                if not title or not url:
                    continue
                published = _timestamp(row.get("published_at"), now)
                identity = str(row.get("id") or url)
                items.append(NewsItem(
                    "cryptopanic", title[:500],
                    str(row.get("description") or "")[:3000], url[:2000],
                    published, hashlib.sha256(identity.encode()).hexdigest(),
                ))
            self.last_errors.pop("cryptopanic", None)
            return items
        except (requests.RequestException, ValueError, TypeError) as exc:
            self.last_errors["cryptopanic"] = type(exc).__name__
            LOG.warning("Trend Radar CryptoPanic unavailable: %s", type(exc).__name__)
            return []

    def poll(self, now: float | None = None, force: bool = False) -> int:
        now = time.time() if now is None else now
        # CoinDesk's feed cache is 10 seconds; keep RSS fresh without hammering
        # CryptoPanic, whose API documents a 30-second server cache.
        if not force and now - self.last_poll < 15:
            return 0
        self.last_poll = now
        incoming = self._fetch_rss(now)
        if force or now - self.last_cryptopanic_poll >= 30:
            incoming.extend(self._fetch_cryptopanic(now))
            self.last_cryptopanic_poll = now
        if force or now - self.last_coingecko_poll >= 30:
            incoming.extend(self._fetch_coingecko(now))
            self.last_coingecko_poll = now
        added = 0
        for item in incoming:
            if item.published_at > now + 60 or now - item.published_at > MAX_ITEM_AGE_SECONDS:
                continue
            if item.item_id not in self.items:
                self.items[item.item_id] = item
                added += 1
        cutoff = now - MAX_ITEM_AGE_SECONDS
        self.items = {key: item for key, item in self.items.items()
                      if item.published_at >= cutoff}
        self.last_poll_at = now
        return added

    def signals_for_mint(self, mint: str, now: float | None = None) -> list[dict[str, Any]]:
        """Return one corroborated, ranking-only signal; never an execution command."""
        now = time.time() if now is None else now
        aliases = self.aliases.get(mint, [])
        matched: list[NewsItem] = []
        for item in self.items.values():
            if now - item.published_at > MAX_ITEM_AGE_SECONDS:
                continue
            text = item.text
            if mint in text or any(
                re.search(r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])",
                          text, flags=re.IGNORECASE)
                for alias in aliases
            ):
                matched.append(item)
        domains = {urlparse(item.url).netloc.lower().removeprefix("www.")
                   for item in matched if urlparse(item.url).netloc
                   and urlparse(item.url).netloc.lower().removeprefix("www.") not in ("x.com", "twitter.com")}
        social_authors = {item.author_id for item in matched if item.source == "x" and item.author_id}
        corroboration = len(domains) + (1 if len(social_authors) >= 3 else 0)
        if corroboration < 2:
            return []
        confidence = min(90.0, 60.0 + 10.0 * (corroboration - 1))
        return [{
            "family": "news_radar",
            "provider": "news_radar",
            "signal": "BUY",
            "confidence": confidence,
            "independent_sources": corroboration,
            "independent_publisher_domains": len(domains),
            "distinct_x_authors": len(social_authors),
            "matched_headlines": len(matched),
            "latest_published_at": max(item.published_at for item in matched),
            "trade_authorized": False,
        }]



    @staticmethod
    def _x_post_item(payload: Any, now: float) -> NewsItem | None:
        if not isinstance(payload, dict):
            return None
        post_id = str(payload.get("id") or "")
        text = str(payload.get("text") or "")
        if not post_id or not text:
            return None
        published = _timestamp(str(payload.get("created_at") or ""), now)
        author_id = str(payload.get("author_id") or "")
        return NewsItem(
            "x", text[:500], "", "https://x.com/i/web/status/" + post_id,
            published, hashlib.sha256(("x:" + post_id).encode()).hexdigest(),
            author_id,
        )

    def _x_stream_loop(self, token: str, query: str, stop: threading.Event) -> None:
        delay = 2
        headers = {"Authorization": "Bearer " + token}
        rules_url = "https://api.x.com/2/tweets/search/stream/rules"
        stream_url = "https://api.x.com/2/tweets/search/stream"
        while not stop.is_set():
            try:
                with requests.Session() as session:
                    rules_response = session.get(rules_url, headers=headers, timeout=10)
                    rules_response.raise_for_status()
                    rules = rules_response.json().get("data") or []
                    if not any(str(rule.get("value") or "") == query for rule in rules):
                        add_response = session.post(
                            rules_url, headers={**headers, "Content-Type": "application/json"},
                            json={"add": [{"value": query, "tag": "polymaker-trend-radar"}]},
                            timeout=10,
                        )
                        add_response.raise_for_status()
                    response = session.get(
                        stream_url, headers=headers,
                        params={"tweet.fields": "created_at,author_id,public_metrics"},
                        stream=True, timeout=(10, 20),
                    )
                    response.raise_for_status()
                    self.last_errors.pop("x", None)
                    delay = 2
                    for line in response.iter_lines(decode_unicode=True):
                        if stop.is_set():
                            break
                        if not line or not line.startswith("data:"):
                            continue
                        try:
                            payload = json.loads(line[5:].strip())
                        except (json.JSONDecodeError, TypeError):
                            continue
                        item = self._x_post_item(payload.get("data"), time.time())
                        if item and item.published_at <= time.time() + 60:
                            self.items[item.item_id] = item
                    response.close()
                    if not stop.is_set():
                        raise ConnectionError("X filtered stream closed")
            except Exception as exc:
                self.last_errors["x"] = type(exc).__name__
                LOG.warning("Trend Radar X stream unavailable: %s", type(exc).__name__)
                stop.wait(delay)
                delay = min(delay * 2, 60)

    async def run_x_stream(self) -> None:
        """Optional near-real-time X filtered stream for verified token aliases."""
        token = os.getenv("X_API_BEARER_TOKEN", "").strip()
        if not token:
            return
        query = os.getenv(
            "X_STREAM_QUERY",
            '"the curse is lifted" OR "no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump"',
        ).strip()
        if not query:
            self.last_errors["x"] = "stream_query_missing"
            return
        stop = threading.Event()
        self._x_stop = stop
        try:
            await asyncio.to_thread(self._x_stream_loop, token, query, stop)
        except asyncio.CancelledError:
            stop.set()
            raise

    @staticmethod
    def _benzinga_items(payload: Any, now: float) -> list[NewsItem]:
        rows = payload if isinstance(payload, list) else [payload]
        items: list[NewsItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("data"), dict):
                row = row["data"]
            elif isinstance(row.get("news"), dict):
                row = row["news"]
            title = str(row.get("title") or "")
            url = str(row.get("url") or "")
            if not title or not url:
                continue
            published = _timestamp(str(row.get("created") or row.get("updated") or ""), now)
            identity = str(row.get("id") or url)
            summary = str(row.get("teaser") or row.get("body") or "")
            items.append(NewsItem(
                "benzinga", title[:500], summary[:3000], url[:2000],
                published, hashlib.sha256(identity.encode()).hexdigest(),
            ))
        return items

    async def run_benzinga(self) -> None:
        """Optional licensed low-latency Benzinga news stream."""
        key = os.getenv("BENZINGA_API_KEY", "").strip()
        if not key:
            return
        try:
            from websockets.legacy.client import connect
        except ImportError:
            self.last_errors["benzinga"] = "websockets_client_unavailable"
            return
        delay = 2
        while True:
            try:
                async with connect(
                    "wss://api.benzinga.com/api/v1/news/stream",
                    extra_headers={"Key": key},
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=2**20,
                ) as ws:
                    self.last_errors.pop("benzinga", None)
                    delay = 2
                    async for raw in ws:
                        try:
                            payload = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        now = time.time()
                        for item in self._benzinga_items(payload, now):
                            if (item.published_at <= now + 60
                                    and now - item.published_at <= MAX_ITEM_AGE_SECONDS):
                                self.items[item.item_id] = item
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_errors["benzinga"] = type(exc).__name__
                LOG.warning("Trend Radar Benzinga stream unavailable: %s", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "sources": sorted(RSS_SOURCES),
            "cryptopanic_configured": bool(os.getenv("CRYPTOPANIC_AUTH_TOKEN", "").strip()),
            "benzinga_stream_configured": bool(os.getenv("BENZINGA_API_KEY", "").strip()),
            "x_stream_configured": bool(os.getenv("X_API_BEARER_TOKEN", "").strip()),
            "coingecko_api_configured": bool(os.getenv("COINGECKO_API_KEY", "").strip()),
            "items_cached": len(self.items),
            "last_poll_at": self.last_poll_at,
            "source_errors": dict(self.last_errors),
            "trade_authorized": False,
        }
