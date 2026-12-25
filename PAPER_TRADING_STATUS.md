# PolyMaker AI — Paper Trading Build

## Current verified state
- The market scanner runs from GitHub Actions.
- The scanner reads Polymarket Gamma market data and CLOB order books.
- The current workflow has completed successfully, but a successful run does not mean a trade was placed.
- The current scanner reports opportunities but does not yet maintain a paper account or simulate fills.

## Next implementation steps
1. Add a persistent paper account with configurable starting cash and exposure limits.
2. Include market IDs, token IDs, top-of-book prices, and available sizes in scanner results.
3. Simulate paired outcome fills using available ask size and conservative execution assumptions.
4. Track open positions, cash, realized/unrealized P&L, and trade history.
5. Verify market resolution before recording settlement; never assume an outcome or payout.
6. Test repeated scheduled runs and state persistence before considering live execution.

## Safety
Paper mode only. No live orders, wallet credentials, or private keys are used by this build.