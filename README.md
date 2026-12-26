# polymaker-ai
Automated Polymarket and Pump.fun market scanner and paper trading engine.

## Always-on Railway paper worker

The Railway service runs the existing scanner and paper trader continuously. It is
paper-only: the worker does not submit real orders and the live-trading preflight
is not an execution adapter.

1. Create a Railway project from this GitHub repository and deploy the `main` branch.
2. Add a Railway Volume mounted at `/data`.
3. Set `POLYMAKER_STATE_PATH=/data/paper_state.json` and
   `POLYMAKER_SCAN_INTERVAL_SECONDS=15`.
4. Deploy the service. Railway checks `/health`; logs should show repeated
   `WORKER CYCLE COMPLETE` messages.

The volume is required so the paper account survives container restarts and
redeployments. Do not put API secrets, wallet private keys, or seed phrases in
the repository.

## Phantom wallet connection (public-address test only)

Open `/connect` on the deployed service from Phantom's in-app browser. The page
offers separate Solana and EVM/Polygon connect buttons. It requests only the
wallet's public account address and, for EVM, reads the current chain ID.

After connecting, tap the separate ownership-verification buttons. Phantom signs a
short, domain-bound, one-time text challenge for each network. The server verifies
the signature and stores only the public address and verification timestamp on
the Railway volume at `/data/wallet_links.json`. The challenge expires after five
minutes and cannot be reused. This signature proves address control only; it does
not authorize transactions or grant the server signing access. Never approve a
transaction or token approval during this process.

On iPhone, open Phantom, use its in-app search/browser, and enter the service's
HTTPS URL followed by `/connect`. Phantom mobile connections must be initiated
inside Phantom's in-app browser, not Safari or Chrome.

## Safety and current limitations

- Railway wallet private-key variables are not required and must not be added.
- Wallet connection is not permission to trade and does not give the server
  signing authority.
- The current trading system remains paper-only. No live order adapters or
  phone-approved transaction relay have been implemented.
- Do not enable live trading or fund a bot wallet as part of this connection test.
- Before any future execution work, implement transaction preview, explicit
  wallet signing, strict spending/loss limits, replay protection, audit logging,
  and a tested emergency stop.
