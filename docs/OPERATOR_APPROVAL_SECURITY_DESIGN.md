# Operator Approval Security Design (Proposed)

## Why this is a gate

The dashboard currently reports `operator_approval_required = true`, but the internal `PaperCandidateExecutor` does not yet require proof of a per-trade approval. A plain caller-supplied string or boolean would not establish an authenticated operator. Do not expose a submit-capable route or LAN listener until this gap is closed.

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
