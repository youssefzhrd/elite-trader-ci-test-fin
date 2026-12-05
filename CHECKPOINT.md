# Elite Trader v10 — Session Checkpoint

Checkpoint refreshed: 2026-12-05

## Non-negotiable collaboration instruction
**Do not ask the user to say “next” or “continue.”** Work continuously through the agreed roadmap:
- When a task is complete, immediately begin the next meaningful task.
- When tests fail, diagnose, fix, and rerun; do not stop at the first failure.
- When tests pass, proceed to the next audit or implementation step without requesting another prompt.
- Report meaningful progress and verified results.
- Stop only for a genuine blocker or a decision that genuinely requires the user's input.
- Do not claim background work continues after the chat/session ends. The user rejected background automation and extra setup.

This is a standing instruction, not a one-time request. Carry it forward whenever this checkpoint is loaded.

## Source of truth and safety
- Public repository only: https://github.com/youssefzhrd/elite-trader-ci-test-fin
- Branch: `main`
- SHA-1 repository; do not switch to the SHA-256 test repository or private `elite-trader` repository.
- This is an isolated v10 paper-core CI mirror, not the complete Elite Trader application.
- Paper execution only. Public market data only. No API keys and no real orders.
- Do not represent isolated paper-core validation as proof that the complete v10 product is finished or safe for live trading.

## Latest verified code state
- HEAD commit: `4b2707b9a55888719b6dbee0b0c9583ef8003efe`
- Latest CI run: https://github.com/youssefzhrd/elite-trader-ci-test-fin/actions/runs/47480181066
- Run ID: `47480181066`
- Result: completed successfully.
- Python 3.12 and Python 3.15 jobs both passed.
- 122 unit tests passed on each Python version.
- 25/25 concurrency stress repetitions passed on each Python version.

## Completed engineering work
### Accounting, fills, and restart
- Entry events persist requested quantity, actual filled quantity, unfilled remainder, and requested notional.
- Close events persist requested quantity, actual filled quantity, unfilled remainder, and whether the intent was “close all”.
- Replay validates requested/filled/unfilled consistency.
- Entry, exit, and funding retries remain idempotent after restart; conflicting payload reuse is rejected.
- Delayed and out-of-order funding inside a position lifetime reconciles correctly across partial and full closes.
- Mixed partial entry, partial exit, funding, final close, ledger reopen, and risk-state restore produce identical cash, PnL, fee, equity, and risk-state results.
- Risk-state persistence rejects older or timestamp-less snapshots after a newer timestamp has been established.
- Append-only hash-chain and projection replay integrity checks pass.

### Risk and leverage
- Risk inputs include each open position's current marked notional.
- New entries are capped by remaining portfolio leverage capacity: equity × max leverage minus marked open notional.
- Open-position iterables are materialized once so generator inputs cannot lose their notional on a second pass.
- Actual simulated fill notional is checked again after slippage; fills that would breach the portfolio cap are rejected before ledger recording.
- Mark-price changes and partial closes recalculate leverage capacity from current marked exposure and remaining quantity.

### Execution and paper-only safety
- Stale order books are rejected for both entries and exits; rejected attempts do not mutate position quantities or cash.
- Duplicate bid or ask price levels are rejected to prevent duplicated depth from inflating simulated liquidity.
- Spread and slippage thresholds accept exact configured boundary values and reject values above the limits.
- The static paper-only guard covers Binance REST order endpoints, Binance connector order methods, and common generic order-submission APIs; its own tests verify detection of attribute calls, direct function calls, dynamic `getattr`, and endpoint strings.
- The paper simulator is synchronous and does not maintain resting/pending orders. Unfilled remainder is audited but is not an open position or persistent risk reservation.

### Public market-data integrity
- Mark-price and open-interest responses must include valid exchange Unix-millisecond timestamps and the requested symbol.
- Funding-rate timestamps and symbols are validated; ticker and order-book responses are checked for symbol identity when the response includes it.
- 24-hour ticker freshness now uses the exchange-provided close time instead of local receive time.
- Bulk mark-price and ticker responses reject duplicate symbols.
- Market-data health ignores out-of-order success responses and does not allow a receive-time-only success to erase a known exchange timestamp.
- Future-dated timestamps, malformed raw order-book payloads, missing required exchange timestamps, mismatched symbols, duplicate data, fractional timestamps, and malformed bulk responses are rejected/fail closed.
- Kline responses must be lists of exact 12-field rows; open/close times and trade counts must be integral; open/close times and close-time ordering must be valid.
- Kline OHLC, volume, taker-buy volume, and chronological uniqueness checks remain enforced.

## Existing paper-core safeguards
- Market-health snapshots combine bulk freshness and symbol-specific failure information.
- Timestamp validation requires timezone-aware datetimes in relevant execution/market/risk paths.
- Keep paper-only safeguards and all risk/accounting invariants intact as work proceeds.

## Next engineering sequence
Continue from the current public `main` state. Keep changes small and evidence-led:
1. Audit remaining raw market-data payload validation and malformed/future timestamps.
2. Continue mixed partial-fill/restart accounting checks and event-time/idempotency checks.
3. Audit order-book depth, slippage, and rejected-fill behavior, ensuring rejected fills never mutate the ledger.
4. Verify paper-only fail-closed behavior remains intact through restart and concurrency.
5. Add focused regression tests for confirmed gaps, run CI on Python 3.12 and 3.15 plus 25 concurrency stress repetitions, fix failures, and verify the final run before claiming success.

Avoid unrelated refactors. Fetch current file contents and blob SHAs before editing. Commit sequentially and verify the resulting workflow run.