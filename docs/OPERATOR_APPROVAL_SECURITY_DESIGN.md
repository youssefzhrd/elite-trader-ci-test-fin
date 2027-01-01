# Operator Approval Security Design

## Why this is a gate

The dashboard reports `operator_approval_required = true`. The per-trade approval gate is now enforced inside `PaperCandidateExecutor`: a cryptographically signed, short-lived assertion is bound to the exact candidate and execution claims, authenticated principal/session, and one-time nonce. The consumption record and execution request are committed atomically before the paper engine is called. The Windows host-security layer now composes a current-user DPAPI key store, an HMAC-authenticated PBKDF2 credential record, and an in-memory expiring session manager. However, the runnable desktop application does not yet instantiate this host layer, and the HTTP API remains read-only. Do not expose a submit-capable route or LAN listener until application integration and the remaining negative-test matrix are complete.

## Trust boundaries

1. The Windows host is the execution authority. The iPhone is a paired remote control, not an execution engine.
2. Only an authenticated operator session may request an approval challenge.
3. The executor, not the UI, validates and consumes approval.
4. The independent `PaperTradingEngine` and `RiskGovernor` remain final execution authorities. Approval cannot bypass freshness, exchange rules, accounting, risk, depth, slippage, or fill-risk checks.
5. No credential, signing key, device secret, or long-lived token is stored in the repository or QR code.

## Proposed approval flow

1. The UI requests an approval challenge for the current dashboard snapshot and selected candidate.
2. The host re-runs candidate preflight and creates a short-lived challenge bound to:
   - snapshot ID and scan-cycle ID;
   - candidate and evaluation IDs;
   - strategy ID/version, symbol, timeframe, and direction;
   - protective stop and requested notional (or explicit auto-size intent);
   - a unique nonce and expiry.
3. The authenticated operator explicitly confirms the displayed action. The host issues a one-time approval assertion tied to the authenticated principal and challenge.
4. `PaperCandidateExecutor` verifies the assertion, exact claim binding, expiry, principal/session validity, and nonce freshness. It atomically consumes the nonce and journals the approval with the execution request.
5. The executor re-runs preflight immediately before handoff. The engine then rechecks all market, symbol-rule, accounting, and risk gates.
6. The approval cannot be reused for a different candidate, changed stop/notional, later scan cycle, or second execution attempt.

## Token and storage requirements

- Use cryptographically random nonces and short expiries (target: 60 seconds).
- Bind assertions to an authenticated session and a specific device when remote pairing is used.
- Keep signing keys in an OS-protected secret store on Windows; never in source, logs, QR payloads, or dashboard JSON.
- Store only token hashes/nonce-consumption records where persistence is required.
- Consume each approval atomically in the same durable transaction that records the handoff request, preventing replay across processes.
- Logout, password change, device revocation, and emergency stop must invalidate relevant sessions/approvals.
- A failed journal write must prevent engine invocation.

## Device pairing and LAN prerequisites

- Pairing QR contains only a short-lived one-time enrollment code and host discovery information; never a reusable bearer token.
- Require authenticated pairing confirmation on the host and issue a per-device credential after successful enrollment.
- Use TLS with pinned host identity; reject unknown certificates and unexpected host/interface changes.
- Support per-device revocation, token rotation, expiry, and audit events.
- Bind the listener only to an explicitly selected home-LAN interface after all controls are tested. Loopback remains the default.
- Network fencing must reject public, guest, and untrusted interfaces; do not assume that a private RFC1918 address alone means a trusted home network.

## Required negative tests before enabling any submit action

- Missing, malformed, expired, revoked, or wrong-principal approval.
- Approval bound to a different snapshot, candidate, symbol, side, stop, or notional.
- Duplicate/replayed nonce from same or separate processes.
- Candidate becomes unselected, retired, stale, or otherwise ineligible after challenge issuance.
- Journal unavailable, approval-consumption transaction failure, or engine exception.
- Concurrent approval consumption and duplicate handoff attempts.
- Device revocation during an active session and server restart.
- TLS certificate mismatch, DNS rebinding, origin/host mismatch, and untrusted network interface.

Until these requirements are implemented and the negative matrix passes, the operator API must remain read-only and loopback-only.
## Implemented in the paper-core mirror

- `OperatorApprovalAuthority` issues HMAC-SHA256 signed challenges/assertions with short expiry and exact candidate/position/execution claims.
- `PaperCandidateExecutor` rejects missing/invalid proof by default and atomically appends `OPERATOR_APPROVAL_CONSUMED` with `PAPER_EXECUTION_REQUEST` before calling the independent paper engine.
- The executor revalidates that the principal/session is still active immediately before consuming proof. Logout, absolute/idle expiry, emergency session invalidation, and password replacement therefore block an already-issued assertion that has not yet been consumed.
- The Windows host now supplies an atomic session guard: the live identity check and durable approval-consumption/request journal batch execute while holding the session manager's revocation lock. Logout, session invalidation, and shutdown therefore serialize either before the commit (blocking it) or after the commit (the request was already authorized); they cannot race between validation and consumption.
- Password replacement runs under the same session-manager lock and clears all sessions only after the protected credential record is successfully replaced. A concurrent approval commit and credential change therefore have the same deterministic ordering; a failed credential write leaves existing sessions intact.
- The Windows host owns the wall clock used for credential initialization, login, challenge issue/approval, executor creation, and password replacement; these host APIs do not accept a caller-provided timestamp. The executor receives the same host clock. Snapshot age is checked again after the trusted snapshot provider returns, so provider latency cannot extend a stale dashboard's validity.
- The read-only loopback HTTP server's `close(timeout)` shuts the accept loop/socket, then waits for every accepted request worker to release its bounded slot. It returns whether shutdown is fully drained; callers must not close the ledger/journal while it returns false. The context manager raises on a drain timeout, and concurrent close calls are serialized.
- Shutdown ordering for a future integrated host is strict: stop accepting operator HTTP requests and require worker drain; close the operator host/session manager (which serializes with any in-flight approval-consumption journal commit and then invalidates all sessions); only then close the shared journal and accounting ledger. A drain timeout or failed host close is a teardown blocker, not permission to close shared persistence.
- A regression holds the approval-consumption callback while shutdown starts, proves shutdown waits for that durable commit, then confirms the manager is closed and rejects any later consumption callback.
- Startup handoff reconciliation acquires the same cross-connection `paper-handoff` journal lease as candidate execution. It cannot classify a request as `NO_LEDGER_EVENT` while another process is between its durable request and ledger commit; if execution/reconciliation already owns the lease, recovery fails closed and can be retried.
- Every accounting ledger now has a stable persisted `ledger_identity`; each durable handoff request also binds the pre-execution `latest_event_hash`. Reconciliation rejects a different/unbound ledger, requires a matching engine event to descend from the recorded head, and may record no-event only if the ledger head is unchanged. Legacy pending requests without this binding fail closed for manual recovery.
- The executor passes a boolean pre-execution fence into the paper engine's own durable ledger transaction. The fence verifies the journal lease owner/expiry, checks that reconciliation has not already written a result, and confirms the ledger head has not changed. The engine invokes this before trade checks or mutation; a false/invalid fence result cannot enter a position.
- Durable journal leases can be renewed only by their current, unexpired owner. Reconciliation renews after obtaining the ledger write reservation, refreshes pending journal state under that reservation, and renews again immediately before publishing recovery results. If a lease expires or is replaced while recovery waits/scans, it fails closed without publishing stale results.
- An existing ledger event with no matching pending journal request is rejected before a new request is created. This prevents an orphaned or externally inserted event from being mistaken for the event generated by a fresh handoff.
- The reconciliation path holds a SQLite write reservation while it reads the ledger and publishes recovery results. This prevents WAL readers from seeing a pre-commit snapshot while a live engine transaction is still in progress. If an old owner resumes after its lease expires, the in-transaction fence blocks it; if execution had already started, the ledger reservation forces recovery to observe its committed event first.
- The host injects a trusted current-snapshot provider into the executor. Immediately before consuming proof, the executor rechecks that the dashboard snapshot ID and scan cycle are still current, the snapshot is recent and integrity-valid, and the candidate remains selected/eligible. A changed or stale snapshot invalidates the pending approval and requires a new operator confirmation.
- `OperatorSessionManager` maintains opaque-token, in-memory sessions with absolute/idle expiry, logout revocation, and failed-login lockout.
- `WindowsDPAPIKeyStore` protects a random 32-byte key using current-user DPAPI; a Windows CI job tests create/reload and tamper rejection.
- `OperatorCredentialStore` stores a PBKDF2-HMAC-SHA256 verifier (minimum 600,000 iterations) and HMAC-authenticated record; it never persists the password.
- `OperatorHostSecurity` composes the above and creates a per-session executor. Its first-run credential initialization must be invoked by a trusted local UI; no defaults are embedded.
- `OperatorHostSecurity.issue_approval_challenge()` accepts a server-built dashboard snapshot and matching pipeline result, not a caller-supplied claims dictionary. It enforces a 60-second snapshot age, paper-only/integrity/accounting/reconciliation health gates, selected-candidate eligibility, and exact snapshot-candidate-to-pipeline identity before signing claims.

## Still required before enabling operator actions

- Integrate `OperatorHostSecurity.create_windows()` into the real Windows application startup and implement trusted first-run/login/logout/password-change screens.
- Bind challenge display to the exact current dashboard snapshot and require explicit human confirmation before approval.
- Add session invalidation on emergency stop, application shutdown, and credential/key replacement.
- Add authenticated loopback API routes only after host integration, CSRF/origin protection, request-size limits, rate limiting, audit coverage, and idempotency behavior are tested.
- Keep iPhone monitoring read-only for the first release. Remote pairing, TLS pinning, per-device revocation, and interface fencing remain separate unimplemented work.
