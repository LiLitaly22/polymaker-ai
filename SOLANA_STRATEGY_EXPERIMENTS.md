# Solana rhythm scalper — parallel paper experiments

The rhythm scalper keeps its original baseline profile and runs three additional,
independent paper profiles on each newly completed one-minute candle:

| Profile | Change under test |
| --- | --- |
| baseline | Existing configured thresholds and exits; unchanged reference |
| lower_activity_gates | Lower liquidity and five-minute volume floors, with slightly looser flow confirmation |
| faster_exit | Earlier net take-profit and tighter stop-loss, with a one-candle cooldown |
| earlier_momentum | Lower movement-score threshold and looser flow confirmation, with quicker exits |

Each profile has its own persisted position and trade history in the SQLite
paper ledger. A position in one profile never blocks another profile. The
baseline continues using the original state table; experimental states and
decisions are stored separately.

All profiles remain paper-only, use the designated mint, evaluate completed
candles only, cap each simulated entry at $3, and deduct the configured
round-trip cost estimate from realized net P&L. The lower activity gates do not
disable price/trend/flow confirmation or data freshness checks.

Compare profiles using realized net P&L after estimated costs, number of closed
trades, drawdown, average trade, and exposure time. Do not select a winner from
win rate alone, and do not treat unrealized position estimates as profit.
These are hypotheses, not evidence of profitability. No profile can submit a
live order.
