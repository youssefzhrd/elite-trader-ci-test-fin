# Elite Trader v10 operator runtime composition contract

## Scope

This document defines the real composition boundary for the Windows operator application. It is an integration contract, not an application implementation. The CI mirror currently contains reusable paper-core libraries but no runnable host, desktop UI, iPhone client, or installer. Do not present this document or the backend dashboard view-model as a finished application.

Paper-only is mandatory. There is no exchange order-placement client in the paper engine. The independent `RiskGovernor` remains the sole portfolio-risk authority. No runtime may bypass it, reset existing accounting state, or enable live orders.

## Existing components and ownership

| Component | Existing responsibility | Runtime owner requirement |
|---|---|---|
| `BinanceUsdMMarketData` | Public USD-M market data, exchange rules, freshness health; no order API | One process-owned instance; close its client at shutdown |
| `PaperMarketScanner` | Complete-universe validation, symbol ranking, per-symbol books/candles | Runtime supplies the active symbol universe and scan policy |
| `DecisionPipeline` | Context/regime/strategy evaluation, candidate ranking, append-only journal batch | Runtime owns previous-regime cache and any scoped history provider |
| `AccountingLedger` | Durable accounting, integrity, replay, risk-state persistence | Open existing configured DB; never replace/reset it on startup |
| `RiskGovernor` | Independent sizing and portfolio/daily risk gates | Construct once and inject into the paper engine; never substitute strategy-side approval |
| `PaperExecutionSimulator` | Paper-only order-book/depth fills | Inject into the paper engine; no exchange order client |
| `PaperTradingEngine` | Risk-approved paper fills and durable ledger mutations | One process-owned instance sharing the existing ledger |
| `DecisionJournal` | Append-only scan/decision/handoff audit | Open existing configured DB and verify integrity before scanning |
| `PaperCandidateExecutor` | Durable, idempotent candidate-to-paper handoff and approval checks | Construct from the host security session; always use the same pipeline result and engine |
| `OperatorDashboardBuilder` | Read-only dashboard snapshot | Build from the same ledger, journal, current pipeline result, marks and health |
| `OperatorHostSecurity` | Windows DPAPI key, local credentials, sessions, approval challenges | Windows-only bootstrap; first-run credentials must come from a trusted local UI |
| `OperatorHttpServer` | Read-only `GET /healthz` and `GET /dashboard`, IPv4 loopback only | Optional local display transport; never expose to LAN/mobile or add write routes without a separate reviewed design |

## Required startup sequence

1. Resolve the configured data directory without changing or deleting its contents. Verify that ledger/journal files already present are opened in place.
2. Open the accounting ledger and decision journal in place. Verify both integrity states and the stable ledger identity. Reconcile pending handoffs against that exact ledger before enabling scans or entries. A missing/corrupt ledger, journal, or risk-state record is a fail-closed startup; legacy pending requests without a ledger identity/head binding require manual recovery and must not be auto-classified.
3. Create one explicit `RiskGovernor` and one `PaperExecutionSimulator`; inject both into `PaperTradingEngine` with the opened ledger. Do not rely on hidden defaults in production composition.
4. Create the public market-data adapter with no API keys, then create `PaperMarketScanner` and `DecisionPipeline(journal=...)`.
5. On Windows, call `OperatorHostSecurity.create_windows(data_dir, snapshot_context_provider=...)`. The provider must be host-owned and return the exact current `OperatorDashboardSnapshot` and `DecisionPipelineResult`; it must not accept caller-invented snapshot claims.
6. Only after the previous gates pass may the runtime start its scan scheduler. Obtain active symbols from validated exchange rules, run the scanner, and pass the immutable `ScanCycle` to the pipeline. Any universe failure or journal failure blocks candidate handoff.
7. Build the dashboard snapshot from verified ledger marks, current pipeline result, current market-health data, and lifecycle state. Missing marks, stale data, integrity faults, or pending reconciliation must suppress paper-submission eligibility.
8. Bind the optional HTTP server to `127.0.0.1` only. It remains read-only and is not an authenticated remote service. A desktop UI should use the in-process host-security methods for login/approval; no HTTP login or submit route currently exists.

## Candidate approval and paper handoff

1. The operator UI displays a specific candidate from a recent, server-built dashboard snapshot.
2. The host calls `issue_approval_challenge` with that snapshot and its matching pipeline result. The host rebuilds claims and checks current snapshot identity, freshness, accounting/journal integrity, paper-only state, and candidate eligibility.
3. The operator explicitly approves the challenge through the active session. Logout, expiry, password replacement, host shutdown, or snapshot refresh invalidates the authority as already enforced by the host/executor components.
4. The session-bound `PaperCandidateExecutor` executes only the selected candidate against the same `PaperTradingEngine`. It consumes approval only while the live session identity is active, records the ledger identity and pre-execution chain head in the durable request, and passes a boolean lease/ledger fence into the engine's own atomic ledger transaction. The fence verifies the lease owner/expiry, confirms no reconciliation result already exists, and checks the ledger head before trade logic begins. The engine then performs independent RiskGovernor checks; the UI and strategy layer cannot provide risk approval.
5. The handoff request/result must remain durably journaled and reconciled with the same ledger identity. Recovery acquires the same `paper-handoff` lease as execution and a SQLite write reservation on the ledger before reading it. A matching ledger event must descend from the request's recorded head; `NO_LEDGER_EVENT` is permitted only if the head is unchanged. No candidate can call an exchange order endpoint.

## Shutdown and recovery

- Stop scheduling new scans and accepting new candidate approvals first; do not interrupt an in-flight ledger transaction.
- Stop the read-only HTTP server and require close(timeout) to return True (all accepted request workers drained). If it returns False, wait/retry; do not close any shared persistence.
- Close the operator host/session manager next. Its revocation lock waits for any in-flight approval-consumption journal commit, then invalidates all sessions and pending authority.
- Close the market-data client and stop any remaining host-owned workers.
- Reconcile pending handoffs against the same ledger identity, verify journal/ledger integrity, then close the journal and ledger. A failed host close, worker drain, reconciliation, or integrity check blocks teardown.
- On next startup, re-open existing files, verify integrity and ledger identity, rebuild lifecycle/session state from durable sources, and require new operator authentication. Never generate a replacement DPAPI key over an existing credential record.

## Required integration tests before a desktop release

- Existing ledger/journal reopen without data loss; integrity failure prevents host startup.
- First-run credential setup and login through the actual Windows UI; no default credentials.
- Session expiry/logout/password replacement invalidates pending approvals and already-created executors.
- Snapshot refresh, stale/future timestamps, missing marks, degraded health, or reconciliation pending block approval and handoff.
- A process interruption between handoff request, paper-ledger mutation, and journal result is recovered idempotently, including lease expiry/replacement and a stale owner resuming after recovery.
- Recovery rejects a different ledger identity, a changed chain head without the matching event, orphan ledger events without a pending request, and legacy pending requests without the new ledger binding.
- Engine construction proves the same independent RiskGovernor instance is used for all handoffs; tests assert risk rejections remain effective.
- Shutdown is bounded and idempotent; restart does not duplicate scans, positions, or user state.
- HTTP remains loopback-only and read-only. No LAN bind, iPhone pairing, or write endpoint is enabled by this contract.

## Product workstreams that remain separate

- Backend runtime composition and lifecycle.
- Windows desktop UI (login, dashboard, candidate review, paper approval, health and audit).
- Frontend design system and interaction/accessibility tests.
- iPhone read-only companion and device identity.
- Secure home-Wi-Fi pairing and transport security (currently disabled).
- Windows installer, signed release, direct download, iOS distribution and QR onboarding.

The source repository currently lacks the actual application host and UI source. Implement those only as a real integration with the components and invariants above, not as a disconnected mock dashboard.
