# Elite Trader v10 — Indeterminate paper-handoff recovery contract

Status: design contract only. No operator-resolution command, endpoint, authenticated approval provider, or execution-fencing host is implemented.

## Current behavior

A durable `PAPER_EXECUTION_REQUEST` is appended before the paper engine is called. If the engine outcome cannot be proven from the accounting ledger, the request remains pending. While any request is pending:

- New paper handoffs are blocked.
- A missing ledger event is reported as `RECONCILIATION_INDETERMINATE`.
- No terminal rejection result is fabricated.
- The journal is never edited or truncated to clear the request.
- Restart, elapsed time, a stale in-memory status, or an operator-supplied request ID is not proof that the engine call has stopped.

If a matching `POSITION_OPENED` ledger event exists, normal reconciliation may record the accepted result only after checking account, journal-instance, engine-event, candidate, position, symbol, and side identity. A conflicting event remains fail-closed.

## Why a manual “resolve” button is unsafe today

The decision journal and accounting ledger are separate SQLite databases. Their writes are not one atomic transaction. A reconciler can observe no ledger event while an engine call is still executing and may still commit. A simple timeout, process restart signal, boolean such as `force=true`, or typed request ID cannot rule out a late commit.

The current public mirror also has no trusted host that can authenticate an operator, fence all executor processes, or issue a verifiable quiescence proof. The dashboard adapter is read-only and its `DashboardAccessGrant` is claims data, not an authentication credential. Do not add a pseudo-secure resolution method to the paper core.

## Preconditions for a future resolution workflow

A future host may offer an explicit resolution only after every precondition below is implemented and independently tested:

1. **Global execution fence.** Acquire a cross-process, account-scoped execution fence that prevents every executor from starting or continuing the affected engine call. The fence must span request reservation, engine execution, and ledger commit. It must produce a monotonically increasing fencing epoch.
2. **Late-writer exclusion.** Every engine/ledger commit must prove it still owns the current fencing epoch inside the same ledger write transaction. An old worker must be unable to commit after a newer epoch has been issued. A host-side lock without commit-time fencing is insufficient.
3. **Quiescence proof.** The trusted host must hold the exclusive fence and prove no executor owns the prior epoch. A process heartbeat timeout or absence of a process in a UI is not enough by itself.
4. **Fresh integrity and identity checks.** Under the fence, verify the full journal hash chain and accounting-ledger integrity; confirm the exact `journal_instance_id`, logical `journal_id`, `account_id`, engine event ID, candidate ID, position ID, symbol, and side.
5. **Ledger recheck.** Re-read the ledger event for the exact engine event ID after acquiring the fence. If a matching `POSITION_OPENED` exists, use ordinary accepted reconciliation. If a different event exists, stop and keep the request pending. Only a verified absence under the current fence may proceed to a rejection resolution.
6. **Separate authenticated approval.** Require an authenticated operator session from the trusted host with a distinct, explicit scope such as `paper-handoff:resolve`. It must not be reusable from the read-only `dashboard:read` session. Approval must be explicit, recent, single-use, revocable, and bound to the exact request identity and fencing epoch.
7. **Immutable resolution event.** Append a terminal result event; never delete or rewrite the original request. A no-ledger resolution must record a fixed outcome code, operator/device identity, approval ID, reason, journal instance, account, and fencing epoch. Do not store session secrets or bearer credentials in the journal.
8. **Post-append verification.** Re-verify journal and ledger integrity and confirm the rejected result still has no ledger event. Keep all new entries blocked if any step or verification fails.

## Required state transitions

- `PENDING + matching ledger open` → `ACCEPTED_BY_LEDGER_RECONCILIATION`.
- `PENDING + conflicting ledger event` → remain pending; operator investigation required.
- `PENDING + no ledger event + no exclusive fence` → remain pending.
- `PENDING + no ledger event + valid fence + current epoch + authenticated approval` → immutable `OPERATOR_RESOLVED_NO_LEDGER_EVENT` result.
- Any failed, expired, revoked, mismatched, or replayed proof → remain pending.

No state transition may clear pending status by mutating the in-memory set alone. Pending status must continue to be derived from the durable request/result journal.

## Required tests before implementation

- An executor paused inside the engine call cannot be resolved by a concurrent operator action.
- A crashed executor releases its process ownership, but recovery still waits for the ledger transaction to settle and then rechecks the ledger.
- A stale worker with an old fencing epoch cannot commit after resolution begins.
- A matching ledger event discovered after fence acquisition resolves as accepted, not rejected.
- A mismatched ledger event, account ID, journal instance, candidate, position, symbol, or side blocks resolution.
- Missing, expired, future-issued, revoked, replayed, wrong-scope, or wrong-device approval is rejected.
- A dashboard-read session cannot authorize resolution.
- A crash before the immutable result append leaves the request pending; a crash after append is idempotently recoverable.
- Concurrent resolution attempts produce exactly one terminal result.
- Revocation and fencing remain effective across process restart and multiple independent connections.

Until the trusted host, fencing mechanism, approval protocol, and tests exist, the correct behavior is to leave indeterminate requests pending and keep paper execution blocked.
