# Elite Trader v10 — Session Checkpoint

Checkpoint created: 2026-12-05

## Non-negotiable collaboration instruction
**Do not ask the user to say “next” or “continue.”** Work continuously through the agreed roadmap within the active session:
- When a task is complete, immediately begin the next meaningful task.
- When tests fail, diagnose, fix, and rerun; do not stop at the first failure.
- When tests pass, proceed to the next audit or implementation step without requesting another prompt.
- Report meaningful progress and verified results.
- Stop only for a genuine blocker or a decision that genuinely requires the user's input.
- Do not claim background work continues after the chat/session ends. The user rejected background automation and extra setup.

This is a standing instruction, not a one-time request. It applies across future Elite Trader work and should be carried forward whenever this checkpoint is loaded.

## Source of truth and safety
- Public repository only: https://github.com/youssefzhrd/elite-trader-ci-test-fin
- Branch: `main`
- SHA-1 repository; do not switch to the SHA-256 test repository or the private `elite-trader` repository.
- This is an isolated v10 paper-core CI mirror, not the complete Elite Trader application.
- Paper execution only. Public market data only. No API keys and no real orders.
- Do not represent isolated paper-core validation as proof that the complete v10 product is finished or safe for live trading.

## Verified repository state at checkpoint
- HEAD commit: `051e3d05351114b08b46dd7aa6ab4145ccc7ff72`
- Commit message: `Evaluate exchange-timestamp freshness against matching test clock`
- Latest workflow run: https://github.com/youssefzhrd/elite-trader-ci-test-fin/actions/runs/47476345028
- Run ID: `47476345028`
- Result: completed successfully.
- Python 3.12 and Python 3.15 matrix jobs passed.
- 91 tests passed on each Python version.
- 25-repeat concurrency stress test passed on both versions.
- The prior test-clock mismatch was corrected by using the injected deterministic clock in the freshness test.

## Work already covered in the paper-core
- Exchange-provided mark-price/open-interest timestamps are used for freshness checks; stale exchange data blocks entries.
- Market-health snapshots combine bulk freshness and symbol-specific failures.
- Risk governor rejects stale equity updates and persists/restores the accepted update timestamp.
- Kline validation covers OHLC consistency, nonnegative volume/trades, taker-buy volume bounds, and chronological unique candle times.
- Timestamp validation requires timezone-aware datetimes in relevant execution/market/risk paths.
- Prior accounting/recovery/funding/idempotency and concurrency safeguards have been developed and tested; continue auditing edge cases rather than assuming completeness.

## Next engineering sequence
Continue from the current public `main` state. Audit the accounting/execution boundary in small, evidence-led steps:
1. Partial fills: book only actual filled quantity; maintain or safely release reservation for unfilled remainder; calculate fees only on actual fills; preserve weighted-average entry price.
2. Partial/full close behavior: reconcile closed quantity, realized PnL, fees, funding, residual position, and risk reservation.
3. Restart/replay: ensure the ledger reconstructs partial fills, positions, fees, funding, and reservations deterministically; duplicate fill IDs are idempotent and conflicting reuse is rejected.
4. Funding events after partial/full closure and recovery allocation: verify event ordering and allocation against the position quantity actually eligible at the funding timestamp.
5. Add focused regression tests for confirmed gaps, run CI on Python 3.12 and 3.15 plus concurrency stress, fix failures, and verify the final run before claiming success.

Avoid unrelated refactors. Fetch current file contents and blob SHAs before editing. Commit sequentially and verify the resulting workflow run.