# Single-mint rhythm scalper — paper-only module

`rhythm_scalper.py` is an isolated, paper-only strategy module for the designated
mint `no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump`.

It reuses `movement_intelligence.py` and requires completed 1m and 5m candles.
An entry needs a dip/rebound, aligned short-term trend, sufficient relative
volume, buy-pressure confirmation, and configured minimum liquidity and volume.
An open paper position exits at a configured net take-profit, net stop-loss, or
when momentum/buy pressure breaks. Estimated round-trip costs are deducted from
reported paper P&L.

Every risk/market threshold except the existing $3 paper cap is explicit in
`ScalperConfig`; no hidden fee or liquidity assumptions are supplied.
The module has no wallet, RPC, swap, or live-order imports and cannot submit a
real trade. It is not wired into the Railway worker or Telegram command loop.
That separation is intentional until historical/paper results and data coverage
are validated.
