# Single-mint rhythm scalper + Trend Radar — paper-only

This branch extends the isolated paper scalper with a read-only Trend Radar.
It does not modify the live Railway worker, Telegram command loop, wallet,
signer, swap adapter, or live-trading settings.

## News sources

The baseline reader polls these publisher RSS feeds every 15 seconds in parallel:

- CoinDesk — https://www.coindesk.com/arc/outboundfeeds/rss/
- Cointelegraph — https://cointelegraph.com/rss
- Decrypt — https://decrypt.co/feed
- The Block — https://www.theblock.co/rss.xml

An optional CryptoPanic API source can be enabled by setting
`CRYPTOPANIC_AUTH_TOKEN` in the paper worker's secret environment and
`CRYPTOPANIC_API_PLAN` to the account's actual plan. CryptoPanic documents
server-side caching and plan-dependent rate limits; its Enterprise push API is
not assumed here.

Benzinga's licensed Crypto News API offers a WebSocket stream. The adapter is
wired but remains inactive until `BENZINGA_API_KEY` is set in the paper
worker's secret environment. The stream reconnects with backoff and contributes
only corroborated headline evidence.

X's official filtered-stream API is also wired as an optional near-real-time
source. Set `X_API_BEARER_TOKEN` in the paper worker's secret environment.
The runner creates its exact configured stream rule if it is not already
present, then listens for matching posts. `X_STREAM_QUERY` can override the
default exact-mint/project-name query. X charges by usage; configure spending
limits in the X Developer Console. X posts alone are not enough: the current
corroboration rule requires at least three distinct X authors plus one
independent publisher domain. CoinGecko's curated 100+ publisher news API adapter is also wired, but it
requires an eligible Analyst-or-higher API key in `COINGECKO_API_KEY`.

## Token attribution and signal rules

Set `NEWS_TOKEN_ALIASES_JSON` to a JSON object mapping the exact mint to
manually verified project names/aliases, for example:

```json
{"no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump":["Verified Project Name"]}
```

A ticker by itself is never used for attribution. Headlines must mention the
exact mint or a configured alias. A news signal requires at least two
independent publisher domains and headlines no older than 30 minutes. Duplicate
items are de-duplicated. Missing, stale, or failed sources produce no boost.

Trend Radar contributes only through the existing movement score's small,
capped provider-evidence adjustment. It cannot override completed 1m/5m chart
confirmation, liquidity/volume limits, position rules, or the mandatory
sellability gate required before any future live buy. News alone cannot create
a BUY or submit an order.

## Paper-only status

The runner polls news asynchronously so RSS delays do not block the market
WebSocket handler. All decisions remain paper-only. This branch is not deployed
and does not submit real orders. Validate publisher feed terms before commercial
redistribution; the bot stores headline metadata and source links, not full
publisher articles.
