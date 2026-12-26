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
