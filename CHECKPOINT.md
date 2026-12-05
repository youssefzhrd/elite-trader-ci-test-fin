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
- HEAD commit: `377eefa2bb8120a485833b2e838b0fb12298f8af`
- Latest CI run: https://github.com/youssefzhrd/elite-trader-ci-test-fin/actions/runs/47479140011
- Run ID: `47479140011`
- Result: completed successfully.
- Python 3.12 and Python 3.15 jobs both passed.
- 109 unit tests passed on each Python version.
- 25/25 concurrency stress repetitions passed on each Python version.

## Completed engineering work
### Partial close retry correctness
- Close events preserve requested quantity, actual filled quantity, unfilled remainder, and whether the original intent was “close all”.
- Retry validation compares original request intent while re-simulating recorded filled quantity and checking execution price/fee.
- Replay validates requested/filled/unfilled quantity consistency and the close-all flag.
- Regression tests verify same-intent partial-close retry idempotency and changed-intent conflict without position mutation.
- Legacy close events remain replay-compatible through defaults for new optional payload fields.

### Funding event-time and recovery coverage
- Added regression coverage for funding events delivered out of timestamp order around partial and full closes.
- Delayed funding with an event timestamp inside the position lifetime reconciles to cash and realized PnL, including delivery after final close.
- Reopening the ledger preserves reconciled cash, PnL, and fees; integrity replay passes.

### Partial entry fill auditability
- Entry events persist requested quantity, actual filled quantity, unfilled remainder, and requested notional.
- Ledger replay validates requested/filled/unfilled consistency.
- Entry retry validation rejects reuse of an event ID with a different requested notional.
- Regression tests verify partial-entry event persistence and same-request retry idempotency.

### Portfolio-wide leverage enforcement
- Risk inputs include each open position's current marked notional.
- New entries are capped by remaining portfolio leverage capacity: equity × max leverage minus marked open notional.
- Open-position iterables are materialized once so generator inputs cannot lose their notional on the second risk pass.
- Actual simulated fill notional is checked again after slippage; a fill that would breach the portfolio cap is rejected before it is recorded in the paper ledger.
- Mark-price changes and partial closes recalculate available leverage capacity from current marked exposure and remaining quantity.
- Tests cover aggregate exposure, generator inputs, slippage overrun, mark-to-market changes, and partial-close capacity release.

### Mixed partial-fill and restart recovery
- End-to-end coverage includes partial entry, partial exit, funding, final close, ledger reopen, and risk-state restore.
- Cash, realized PnL, fees, equity, total PnL, and persisted risk state match before and after restart.
- Entry, exit, and funding retries are verified idempotent after restart; conflicting funding payload reuse is rejected.
- Ledger hash-chain and projection replay integrity pass.

### Risk-state monotonicity
- Risk-state persistence rejects a snapshot whose `last_update_at` moves backwards or becomes unknown after a timestamp has been established.
- Exact retries of an existing risk-state event remain idempotent even if later risk snapshots exist.
- Regression tests verify stale and timestamp-less snapshots cannot overwrite the latest recoverable state.

### Execution-book rejection and depth safety
- Stale order books are rejected for both entries and exits.
- Rejected stale-book entries do not create positions or alter cash; rejected stale-book exits do not reduce or close existing positions.
- Duplicate bid or ask price levels are rejected to prevent duplicated depth from inflating simulated liquidity.
- Spread and slippage thresholds accept exact configured boundary values and reject values above the limits.
- Ledger integrity remains valid after rejected entry/exit attempts.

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
- Accounting uses append-only events, hash-chain integrity checks, and projection replay validation.
- Continue auditing accounting, execution, and risk interactions rather than assuming completeness.

## Next engineering sequence
Continue from the current public `main` state. Keep changes small and evidence-led:
1. Audit remaining order-book depth, partial-fill, and slippage boundary cases.
2. Verify paper-only safeguards and fail-closed behavior remain intact through restart and concurrency.
3. Reconcile cash, realized/unrealized PnL, fees, funding, and marked exposure through additional mixed partial-fill scenarios.
4. Continue checking event-time ordering and idempotency edge cases across all ledger event types.
5. Add focused regression tests for confirmed gaps, run CI on Python 3.12 and 3.15 plus 25 concurrency stress repetitions, fix failures, and verify the final run before claiming success.

Avoid unrelated refactors. Fetch current file contents and blob SHAs before editing. Commit sequentially and verify the resulting workflow run.