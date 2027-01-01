# Single-mint rhythm scalper — paper-only runner

The deployed Railway service uses `rhythm_scalper_runner.py` and is paper-only.
It does not import wallet, RPC, swap, or live-order code.

## Data path

- DexScreener is polled every 15 seconds for the designated mint's Solana pool,
  current USD price, liquidity, five-minute volume, and five-minute buy/sell
  transaction counts.
- The highest-liquidity Solana pair with the designated mint as its base token
  is selected.
- GeckoTerminal supplies historical one-minute OHLCV for that exact pool.
  Five-minute candles are aggregated only from five consecutive one-minute bars.
- The public GeckoTerminal endpoint is refreshed no more than once per minute
  (its published public limit is approximately 10 requests/minute).
- The strategy evaluates once per newly completed one-minute candle and stores
  every decision in the persistent SQLite ledger.

## Strategy and risk settings

The existing strategy rules are preserved: 30 completed candles on both
timeframes, movement score at least 65, aligned EMA trend, dip/rebound,
relative-volume confirmation, buy-pressure confirmation, and configured
minimum liquidity and five-minute volume. Each simulated entry remains capped
at $3. Estimated round-trip costs are deducted; take-profit and stop-loss
thresholds remain unchanged.

## Important interpretation

DexScreener's public pair response exposes five-minute buy/sell transaction
counts, not buy/sell dollar volume. The movement score therefore uses trade
counts for the buy-pressure ratio. This is explicitly recorded in every
decision as `flow_metric=transaction_count`.

No historical candles are fabricated. If the selected pool cannot supply
completed OHLCV, the bot records/logs that data is unavailable and does not
invent entries. No live orders can be submitted.
