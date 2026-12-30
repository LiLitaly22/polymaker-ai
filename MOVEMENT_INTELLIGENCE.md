# Movement Intelligence (read-only)

`movement_intelligence.py` calculates a transparent multi-signal score for
each candidate using completed 1-minute and 5-minute OHLCV candles, market
flow, liquidity and optional external-provider evidence.

The score includes:
- Momentum: RSI, MACD and rate of change.
- Volume: relative volume and volume expansion.
- Buying pressure: recent buy/sell transaction balance.
- Trend: EMA 9/21/50 alignment on both chart timeframes.
- Accumulation: unique-buyer growth when supplied, otherwise buying pressure.
- Breakout: recent-high break and range context.
- Liquidity: available liquidity and estimated price impact.

Provider evidence is supplemental and capped to a maximum five-point adjustment.
Signals from the same provider family are counted once. Missing or insufficient
candle history raises an error rather than inventing a score.

This first delivery is deliberately read-only. It does not connect ChatGPT
plugins directly to Railway, fetch provider credentials, change candidate
eligibility, authorize orders, or alter live-trading settings. A source must
have a supported API/webhook and confirmed Solana token coverage before it can
be added as an adapter. Existing execution and risk gates remain authoritative.

Example:
```python
from movement_intelligence import score_candidate, rank_candidates

movement = score_candidate(candles_1m, candles_5m, market_data, provider_signals)
```
