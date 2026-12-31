# polymaker-ai
Automated Solana established-coin trading worker with a separate read-only Polymarket US market scanner.

## Railway production worker

The Railway worker runs the established-Solana-coin strategy. Live order execution is conditional on the production wallet, RPC, Jupiter credentials, and readiness checks; a health response reporting live readiness is not proof that an order was submitted or filled. The configured per-trade ceiling and daily spend/fee reserves are enforced by the live execution path.

The Polymarket US subsystem is read-only and does not place orders. Pump.fun live execution is disabled in the current production configuration. Paper-trading workflows and manual paper-profile runners are disabled/removed; unit tests may still exercise paper-trader modules but do not represent production trading.

Keep API credentials and wallet private keys only in Railway's secret manager. Never commit them to this repository.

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

## Pump.fun live execution (opt-in; default OFF)

The live path uses PumpPortal's Local Trading API. The serialized transaction is
signed inside the Railway worker with the dedicated Solana keypair and broadcast
through the operator's HTTPS Solana RPC. The private key is never sent to
PumpPortal and must never be committed to GitHub.

Required Railway service variables (set values only in Railway's secret manager):

- `PUMP_FUN_LIVE_TRADING_ENABLED=false` (keep false until the operator completes
  the live-readiness checklist and explicitly enables it)
- `PUMP_FUN_WALLET_ADDRESS`
- `PUMP_FUN_WALLET_PRIVATE_KEY` (base58 secret key; never paste into chat or GitHub)
- `SOLANA_RPC_URL` (private HTTPS mainnet RPC endpoint)
- `PUMP_FUN_LIVE_TRADE_SOL=0.01` (per-buy SOL amount; the code also enforces a
  $3 USD ceiling using a live SOL/USD price check)
- `PUMPPORTAL_API_KEY` (needed for the real-time token/account event stream)
- `PUMP_FUN_LIVE_STATE_PATH=/data/pumpfun_live_state.json`
- `PUMP_FUN_LIVE_STRATEGY_STATE_PATH=/data/pumpfun_live_strategy_state.json`

Initial safeguards: one open token position, at most $3 per buy, 0.02 SOL fee
reserve, 0.10 SOL daily buy ceiling, 10% maximum slippage, 0.00005 SOL priority
fee, and 100% position exit when the creator wallet sells or the observed market
cap reaches the 50% take-profit threshold. All strategy and execution state lives
on the Railway volume.

The live executor fails closed when disabled, when wallet/RPC preflight fails,
when a transaction is unresolved, or when it detects a duplicate request. An
unresolved transaction deliberately blocks further live trading until its
signature and token balance are reconciled manually. Health endpoint `/health`
reports non-secret live readiness.

Before enabling live mode, verify the dedicated wallet contains only the amount
you intend to risk, the RPC endpoint is a private mainnet endpoint, the Railway
volume is mounted at `/data`, and the health endpoint reports
`pumpfun_live.ready=true`. Start with the smallest configured buy and inspect
the confirmed transaction on Solscan. Live trading is not guaranteed to be
profitable and may lose the entire wallet balance.

## Safety and current limitations

- The existing Polymarket worker remains paper-only; Pump.fun live execution is
  a separate, opt-in path and is OFF unless explicitly enabled.
- Phantom public-address connection is not transaction authorization.
- Never commit private keys, seed phrases, or RPC credentials to this repository.
- Live execution requires the dedicated Solana wallet, private HTTPS RPC,
  PumpPortal event API key, mounted Railway volume, and successful readiness check.
- An unresolved trade intentionally blocks further live orders until manually
  reconciled. Do not delete the pending state file to bypass this protection.
- The initial safeguards reduce exposure but cannot prevent losses, failed fills,
  slippage, token freezes, or malicious token behavior.

## Read-only Pump.fun position reconciliation

`solana_reconcile.py` is a read-only diagnostic for the recorded Pump.fun
position. It reads the existing strategy and execution state files, queries the
configured Solana RPC for the wallet's current token balance and transaction
details, and reports whether a successful confirmed token-balance decrease
agrees with a zero remaining balance. It never signs, submits, retries, or
clears a transaction or strategy marker.

Run it only in a trusted environment with the same `/data` volume mounted as
the worker and these existing Railway variables available:

- `SOLANA_RPC_URL` (HTTPS read-only RPC access)
- `PUMP_FUN_WALLET_ADDRESS` (public wallet address only)
- `PUMP_FUN_PROGRAM_ID` (public Pump.fun program ID used to distinguish a Pump.fun sell from an unrelated token transfer)
- `PUMP_FUN_LIVE_STRATEGY_STATE_PATH` (defaults to
  `/data/pumpfun_live_strategy_state.json`)
- `PUMP_FUN_LIVE_STATE_PATH` (defaults to `/data/pumpfun_live_state.json`)

Run `python solana_reconcile.py` only in a trusted environment. The running worker exposes this diagnostic through
`GET /api/diagnostics/pumpfun-reconciliation`, protected by the existing
`POLYMAKER_DIAGNOSTIC_TOKEN` using an `Authorization: Bearer` header. The
endpoint reads the worker's own mounted state volume and its configured
read-only Solana RPC. It returns no wallet address, mint, signature, or RPC URL.
Do not put the diagnostic token in a URL, browser history, logs, GitHub, or chat.

The JSON output intentionally omits wallet addresses, token mints, transaction signatures, and RPC URLs. A positive
`confirmed_exit` requires a successful confirmed sell transaction and a zero
current token balance. `state_mutated` is always false; strategy state must be
reviewed and reconciled separately after the evidence is checked.

Do not put wallet private keys or RPC credentials in GitHub, logs, or chat.
Keep live trading disabled while the existing position is unresolved.
