# Coinbase Spot Scalper — isolated paper service

This is an isolated paper-trading worker using public Coinbase Advanced Trade market data. It does not connect to an account, wallet, or submit orders. Live mode is deliberately rejected.

## Initial configuration
- 15-second scan cycle (December 25 cadence)
- $1,000 simulated starting balance
- $100 maximum total open exposure
- $3 maximum per position
- 5 maximum simultaneous positions
- BTC-USD, ETH-USD, SOL-USD, XRP-USD, LTC-USD
- State persisted at `/data/paper_state.json`
- Health endpoint on port 8080 (`/health`)

The December 25 source strategy was a Polymarket binary-market scanner, not a spot-market strategy. This worker only carries over the scan cadence and planned risk ceilings. Its 1-minute EMA/breakout entry is a new hypothesis for paper testing, not a proven profitable strategy. Fee rate is a conservative placeholder and must be replaced with the actual account fee tier before judging profitability.

## Required Railway settings
`TRADING_MODE=paper`, `STATE_PATH=/data/paper_state.json`, `PORT=8080`.
Attach a persistent Railway volume at `/data` before relying on trade history.

No API secrets are required. Do not add trading credentials to this paper-only worker. A live execution service would require separate code review, account eligibility verification, exact fee/market validation, and explicit authorization.
