# Windows and iPhone operator frontend plan — not implemented

## Product boundary

The operator clients are a separate product layer over the versioned `operator-dashboard-api-v1` contract. They must not import or mutate the trading engine, accounting ledger, journal, or `RiskGovernor` directly. All displayed state comes from the backend API, and every control must be authorized and validated by the backend.

The current repository is an isolated paper-core CI mirror. It contains no runnable desktop/mobile application. This document defines the frontend workstream; it does not claim screens, installers, iOS packages, or device integration exist.

## Shared information architecture

1. **Overview** — equity, cash, realized/unrealized/total net PnL, fees, open positions, paper-only banner, risk/health status, and last successful update.
2. **Portfolio** — each open position, side, entry/mark, remaining quantity, stop, stop risk, net PnL, and execution-health/operator-action warnings. Never present an unexecutable close as available.
3. **Markets** — symbol/timeframe context, regime, confidence, spread, entry eligibility, secondary conditions, and rejection reasons.
4. **Candidates** — deterministic rank, strategy family, direction, disposition, reason, validation/lifecycle status, and whether paper submission is permitted by the server.
5. **Strategies and research** — evidence count, net expectancy, net PnL, validation status, lifecycle state, replay/walk-forward evidence, and multiple-testing status. Do not imply statistical certainty from small samples.
6. **Learning and experiments** — journal health, evidence provenance, experiment status, out-of-sample results, rollback state, and explicit separation of observed evidence from model-generated hypotheses.
7. **Audit and health** — recent event timeline, ledger/journal integrity, accounting completeness, missing marks, reconciliation-required state, market-data freshness, and paper execution health.
8. **Settings and security** — connection status, paired devices, revoke-device action, risk configuration visibility, and local operator approvals. Sensitive policy changes remain gated and audited.

## Windows desktop client

- Primary operator console on the Windows PC that hosts the paper engine.
- Clear start/stop/status lifecycle, paper-only state, data freshness, and integrity warnings; never hide a paused/emergency state behind a green dashboard.
- Responsive layouts for wide desktop and smaller Windows displays, accessible keyboard navigation, readable tables, clear empty/error/stale states, and light/dark themes.
- Local mode should use the loopback API. It must not require the user to edit Python files or manually change configuration files to install or connect.
- Package as a signed, versioned Windows installer with an explicit upgrade/uninstall path, logs/diagnostics, and rollback-safe configuration migration. Installer format and UI framework remain an architecture decision; do not choose one solely for convenience.

## iPhone client

- First release is a monitoring companion: read-only dashboard, positions, candidates, strategy evidence, health, and audit. No order submission or risk-policy changes from the phone in the first secure release.
- Connect only to the paired Windows host on the same home Wi-Fi. No cloud relay, internet endpoint, router port forwarding, or automatic fallback to an untrusted network.
- Use the pairing, TLS pinning, and per-device revocation contract in `OPERATOR_LAN_SECURITY_DESIGN.md`. Store device credentials in iOS Keychain; never ask the user to paste tokens or edit files.
- Handle Wi-Fi loss, host sleep/restart, IP changes, certificate mismatch, revoked devices, stale snapshots, and partial data explicitly. Never display old data as current.
- QR distribution must use a supported Apple signing/distribution route (for example, an approved store or beta-install link). A QR code is a convenient link/pairing carrier; it does not bypass iOS signing or installation rules. A home-screen web app is an alternative product choice, not an equivalent native install.

## Interaction and safety rules

- Initial phone and desktop dashboards are read-only. Any future operator action is a separate backend API design with permission scopes, explicit confirmation, fresh state/risk checks, idempotency, and audit.
- A client-side button state is never proof of eligibility. The backend rechecks candidate state, market freshness, ledger/journal integrity, accounting marks, lifecycle, and risk at action time.
- Treat the health fields as separate signals: `status` (provider state), `stale` (boolean freshness gate), `freshness` (category), `age_seconds`, `last_success_at`, `last_data_at`, `consecutive_failures`, and `error_count`. Do not infer freshness from `status` alone.
- If `stale=true`, data is stale even if a provider status string says HEALTHY. If status/freshness is missing or unknown, render UNKNOWN/UNAVAILABLE rather than green. Preserve the snapshot generation timestamp separately from source-data timestamps.
- Keep `snapshot.generated_at_ms` (when the server built the projection) separate from source timestamps such as `last_success_at` and `last_data_at`. A newly generated snapshot can still contain stale source data.
- On disconnect, retain the last snapshot only with a prominent disconnected/stale indicator and a visibly advancing age; never label cached values live. On reconnect, fetch a fresh snapshot and clear the warning only after a successful, integrity-valid response.
- Poll only while the client is active/foreground, use a bounded cadence aligned to the backend update rate, and apply exponential backoff with jitter after failures. Do not spin or silently fall back to a different network.
- Stale, disconnected, incomplete, or integrity-failed data must be visibly distinguished from healthy live updates. No optimistic success for an action until the server confirms it.
- No UI can enable real exchange orders. The independent `RiskGovernor` and no-live-orders guard remain authoritative.

## Backend-authoritative safety display

- If `paper_only` is false or `live_trading_enabled` is true, show a critical safety fault and disable every trading-related control; the client must never try to enable live trading.
- If `ledger_integrity` or `journal_integrity` is false, show an integrity fault and disable paper handoff controls.
- If `accounting_complete` is false or `missing_mark_symbols` is non-empty, suppress equity-dependent decisions and paper handoff; show exactly which marks are missing.
- If `reconciliation_required` is true, block paper handoff until the backend reports reconciliation complete.
- If `operator_approval_required` is true, show the approval state explicitly; never silently auto-approve from the client.
- The UI mirrors these server decisions for clarity but does not calculate or override eligibility. Backend checks remain authoritative at the moment of any future action.

## Frontend acceptance gates

- Contract tests for every API schema version and unknown-field behavior.
- View-model/unit tests for calculations, formatting, sorting, stale/disconnected states, missing marks, and integrity failures.
- Accessibility and responsive-layout checks; no critical state conveyed by color alone.
- Windows install/upgrade/uninstall, first-run setup, restart/recovery, and clean-machine smoke tests.
- iPhone pairing, certificate pinning, app restart, Wi-Fi loss/reconnect, host/IP change, revocation, and stale-data tests.
- End-to-end Windows-host/iPhone-on-same-Wi-Fi test using the real signed builds.
- Verify no credentials or sensitive dashboard payloads enter logs, analytics, crash reports, URLs, or QR install links.
- Run the paper-only static guard and full backend test matrix for every release candidate.

## Delivery status

Not implemented: Windows screens, iPhone screens, UI framework selection, packaging, signing, installer, iOS distribution, QR install flow, device pairing, end-to-end tests, and physical-device verification. These remain a distinct frontend/integration chapter and must not be hidden inside backend test counts.