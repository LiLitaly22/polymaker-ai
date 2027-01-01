# Smart Money Hunter — Developer-Pattern Learning Protocol

Status: research protocol for the paper-only three-wallet study. This is not an execution strategy and must never authorize a live order.

## Objective

Learn, from observable on-chain evidence, what distinguishes Pump.fun launches that each watched wallet buys from comparable launches it does not buy. Prioritize developer/creator relationships and launch-time behavior, but do not assume either is causal or predictive.

The three watched wallets are configured in `smart_money_hunter.py`. Keep the analysis wallet-specific before looking for shared patterns.

## Core questions to investigate

### Hypothesis A — creator/developer relationship

For every observed buy, identify the token's actual on-chain creator/deployer and record:

- Exact creator address and confidence/source of attribution.
- Creator's prior token launches, launch frequency, and outcomes before this token.
- Whether this watched wallet previously bought tokens from that creator.
- Whether other watched wallets or recurring early buyers also bought creator launches.
- Creator's own purchases, funding source, timing, size, and subsequent sells, where observable.
- Creator wallet links to early buyers only when supported by transaction/funding evidence. Similar timing alone is not proof of common control.

Questions to answer:
- Does each trader repeatedly buy from a small set of creators?
- Does creator history or prior launch performance distinguish bought launches from comparable unbought launches?
- Do the wallets buy from the creator before, with, or after the creator's own first purchase?
- Does the relationship predict profitable, realistically sellable exits, or only frequent activity?

### Hypothesis B — creator-first-buy / launch sequence

Reconstruct the earliest available launch transactions and compare exact timestamps, slots, transaction signatures, and instruction order.

Record:
- Creator's first buy time, size, and transaction.
- Watched wallet's first buy time, size, and transaction.
- Whether both buys are in the same transaction, same slot, or merely the same second.
- Other early buyers, their buy sizes, and arrival sequence.
- Time from token creation to creator buy and watched-wallet buy.
- Whether the creator buys before the watched wallet, after it, or in the same transaction.

Never describe same-second timestamps as proof of a coordinated or same-transaction buy. Preserve timestamp precision and transaction evidence.

### Hypothesis C — repeat early-buyer network

Measure recurring early buyers across launches, but distinguish:
- Creator/deployer.
- Watched wallets.
- Wallets funded by the creator shortly before launch.
- Wallets repeatedly appearing early but with no demonstrated link.
- Bots, routers, arbitrage, and provider-generated/zero-value rows.

Do not infer common ownership from co-occurrence alone.

## Required comparison design

For each watched-wallet buy, build a time-aligned control set of Pump.fun launches that were available in the same time window and comparable on age and launch stage. Mark them as “not observed bought,” not “rejected,” unless there is evidence the wallet had exposure to them.

Compare creator and launch-sequence features between:
1. Tokens bought by each wallet.
2. Comparable tokens not observed bought by that wallet.
3. Tokens bought by another watched wallet but not this one.

Keep separate profiles for each wallet. Only call a pattern shared when it repeats across wallets with enough independent examples.

## Prevent hindsight and confirmation bias

- Freeze all predictor features at or before the watched wallet's buy time. Never use later prices, later holder data, or eventual outcome as entry-time predictors.
- Use future data only for outcome labels such as realized return, drawdown, exit success, and time-to-exit.
- Include losing, abandoned, rugged, and unsellable launches. Do not study winners only.
- Search actively for counterexamples to every candidate rule.
- Do not choose a pattern because a few striking examples fit it.
- Report sample sizes, missing data, confidence, and contradictory examples.
- Test rules on later unseen launches (walk-forward validation).
- Avoid calling a feature predictive until it beats a simple baseline out of sample.

## Candidate signals to rank, not assume

1. Repeat creator relationship: prior purchases by this wallet from the same creator, creator's pre-existing launch record, and prior outcomes.
2. Creator-first-buy sequence: creator buy size and timing relative to watched-wallet entry, with transaction/slot precision.
3. Creator-wallet funding/relationship evidence: recent SOL transfers and repeated launch participation, with attribution confidence.
4. Early-buyer network: recurring buyers and their arrival sequence.
5. Launch conditions at entry: age, bonding-curve progress, buy/sell flow, unique buyer arrival rate, liquidity, market cap, and price momentum.
6. Sellability: correct program/stage, real exit route, estimated proceeds for the paper position size, price impact, reserves, and observed successful exits.

The first two are the priority hypotheses because initial observations suggest possible creator repetition and creator/trader co-entry. They are hypotheses only.

## Evidence and scoring rules

For every proposed “reason they bought,” output:
- Claim in plain language.
- Evidence supporting it, including mint, creator address, wallet, timestamp, slot, transaction signature, and source.
- Evidence against it and counterexamples.
- Number of independent launches and wallets supporting it.
- Data coverage and confidence grade.
- Whether the signal was knowable before entry.
- Whether it predicts wallet entry, profitable outcome, sellability, or some combination.

Do not combine all signals into a single opaque score until feature coverage and out-of-sample validation are adequate. Start with interpretable counts, rates, and simple rules. Do not invent missing fields or infer private intent.

## Daily study report

Report:
1. New buys and sells for each watched wallet.
2. Creator identity and creator-history matches for each buy.
3. Creator-versus-trader launch sequence, with same-transaction/same-slot/same-second distinctions.
4. Repeated creators and recurring early buyers.
5. Bought-versus-control comparisons.
6. Candidate one or two strongest signals, with counterexamples and sample sizes.
7. Paper outcome and realistic sellability results.
8. Data gaps, provider failures, stale snapshots, and any uncertainty.

## Safety and operating boundaries

- Read-only observation and paper analysis only.
- Never request, store, expose, or use private keys or seed phrases.
- Never create, sign, or submit blockchain transactions.
- Never automatically buy or sell.
- Never change unrelated trading modules or live-mode settings as part of this study.
- A token being bought by a watched wallet or its creator is not a recommendation to buy it.
