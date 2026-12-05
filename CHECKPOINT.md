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
- HEAD commit: `f8b8a169042187068607212eb9f493f2ba75aa1f`
- Latest CI run: https://github.com/youssefzhrd/elite-trader-ci-test-fin/actions/runs/47479351430
- Run ID: `47479351430`
- Result: completed successfully.
- Python 3.12 and Python 3.15 jobs both passed.
- 110 unit tests passed on each Python version.
- 25/25 concurrency stress repetitions passed on each Python version.

## Completed engineering work
### Accounting, fills, and restart
- Entry events persist requested quantity, actual filled quantity, unfilled remainder, and requested notional.
- Close events persist requested quantity, actual filled quantity, unfilled remainder, and whether the intent was “close all”.
- Replay validates requested/filled/unfilled consistency.
- Entry/exit/funding retries remain idempotent after restart; conflicting payload reuse is rejected.
- Delayed and out-of-order funding inside a position lifetime reconciles correctly across partial and full closes.
- Mixed partial entry, partial exit, funding, final close, ledger reopen, and risk-state restore produce identical cash, PnL, fee, equity, and risk-state results.
- Append-only hash-chain and projection replay integrity checks pass.

### Risk and leverage
- Risk inputs include each open position's current marked notional.
- New entries are capped by remaining portfolio leverage capacity: equity × max leverage minus marked open notional.
- Open-position iterables are materialized once so generator inputs cannot lose their notional on a second pass.
- Actual simulated fill notional is checked again after slippage; fills that would breach the portfolio cap are rejected before ledger recording.
- Mark-price changes and partial closes recalculate leverage capacity from current marked exposure and remaining quantity.
- Risk-state persistence rejects snapshots whose `last_update_at` moves backwards or becomes unknown after being established; exact retries remain idempotent.

### Execution and paper-only safety
- Stale order books are rejected for both entries and exits; tests confirm rejected attempts do not mutate position quantities or cash.
- Duplicate bid or ask price levels are rejected to prevent duplicated depth from inflating simulated liquidity.
- Spread and slippage thresholds accept exact configured boundary values and reject values above the limits.
- The static paper-only guard covers Binance REST order endpoints, Binance connector order methods, and common generic order-submission APIs.
- The guard has its own regression test proving it detects attribute calls, direct function calls, dynamic `getattr` calls, and order endpoint strings.

## Execution/reservation model
- The paper simulator executes marketable orders synchronously against a captured book; it does not maintain resting or pending orders.
- Any unfilled remainder is recorded in the event audit payload but is not an open position and has no persistent reservation.
- Risk and leverage calculations use actual filled/open position quantities only.
- Do not add pending-order reservations unless a real pending-order lifecycle is introduced and separately designed/tested.

## Existing paper-core safeguards
- Exchange-provided mark-price/open-interest timestamps are used for freshness checks; stale exchange data blocks entries.
- Market-health snapshots combine bulk freshness and symbol-specific failures.
- Risk governor rejects stale equity updates and persists/restores the accepted update timestamp.
- Kline validation covers OHLC consistency, nonnegative volume/trades, taker-buy volume bounds, and chronological unique candle times.
- Timestamp validation requires timezone-aware datetimes in relevant execution/market/risk paths.
- Keep paper-only safeguards and all risk/accounting invariants intact as work proceeds.

## Next engineering sequence
Continue from the current public `main` state. Keep changes small and evidence-led:
1. Audit remaining execution-book edge cases, including malformed raw exchange payloads and symbol/mark consistency.
2. Continue mixed partial-fill/restart accounting checks and event-time/idempotency checks.
3. Verify paper-only fail-closed behavior through restart and concurrency.
4. Add focused regression tests for confirmed gaps, run CI on Python 3.12 and 3.15 plus 25 concurrency stress repetitions, fix failures, and verify the final run before claiming success.

Avoid unrelated refactors. Fetch current file contents and blob SHAs before editing. Commit sequentially and verify the resulting workflow run.