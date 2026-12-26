# polymaker-ai
Automated poly market market scanner and paper trading engine


## Always-on Railway paper worker

The Railway service runs the existing scanner and paper trader continuously. It is
paper-only: the worker does not submit real orders and the live-trading preflight
is not an execution adapter.

1. Create a Railway project from this GitHub repository and deploy the `main` branch.
2. Add a Railway Volume mounted at `/data`.
3. Set these service variables:
   - `POLYMAKER_STATE_PATH=/data/paper_state.json`
   - `POLYMAKER_SCAN_INTERVAL_SECONDS=15`
4. Deploy the service. Railway checks `/health`; logs should show repeated
   `WORKER CYCLE COMPLETE` messages.

The volume is required so the paper account survives container restarts and
redeployments. Do not put API secrets, wallet private keys, or seed phrases in
the repository. Live order submission is not implemented or enabled.

## Dedicated live-wallet preparation (paper-only)

Wallet configuration is prepared separately from production and remains fail-closed.
The worker does not sign or submit live orders. Do not set live trading flags or fund
these accounts as part of setup.

Create Railway service variables only after the matching wallet accounts are ready:

- `PUMP_FUN_WALLET_ADDRESS`: public Solana address for the dedicated Pump.fun account.
- `PUMP_FUN_WALLET_PRIVATE_KEY`: that account's exported private key, stored only as a Railway secret.
- `POLYMARKET_WALLET_ADDRESS`: public Polygon/EVM address for the dedicated Polymarket account.
- `POLYMARKET_PRIVATE_KEY`: that account's private key, stored only as a Railway secret.

Never put private keys, seed phrases, API secrets, or wallet exports in GitHub, chat,
logs, screenshots, or issue reports. The preflight derives each public address from
its corresponding private key and fails closed on a mismatch. Its status output contains
only readiness booleans and missing variable names, never secret values.

The two accounts must be genuinely separate: a Solana key for Pump.fun and an EVM
key for Polymarket. Phantom's network selector changes the displayed network, not
the underlying key type. A Solana-only account cannot be used as an EVM signer.

This is configuration validation only. Actual order adapters, spending limits,
loss accounting, and emergency-stop behavior must be implemented and tested before
any live execution can be considered.
