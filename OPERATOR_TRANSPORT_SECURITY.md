# Elite Trader v10 — Operator transport security contract

Status: design contract only. No network listener, pairing service, token issuer, or transport is implemented by this document.

## Security boundary

The public repository is an isolated paper-core mirror. The dashboard request adapter is transport-neutral and read-only. It must not be treated as a server, an authentication system, or proof that a desktop/mobile connection is safe.

The only dashboard route currently defined is `GET /v1/dashboard`. The adapter requires a host-validated `DashboardAccessGrant` and an explicit current timestamp. It rejects missing, expired, future-issued, revoked, malformed, or insufficiently scoped grants before serializing the snapshot.

`DashboardAccessGrant` is claims data, not a credential and not proof of identity. A Python caller can construct this dataclass. Therefore, the host must never trust a grant merely because it is structurally valid; it must create/pass one only after independently validating the authenticated session and paired-device registry.

## Required host authorization sequence

For every request, the future host must:

1. Validate the TLS connection and allowed request origin/host before application routing.
2. Resolve the session credential without logging or echoing it.
3. Verify the session proof cryptographically using a vetted, maintained library and a documented protocol. Do not implement cryptographic primitives manually.
4. Resolve the device identity against the local paired-device registry and verify that pairing has not been revoked.
5. Verify issuer, audience, session identity, issued-at/not-before, expiry, and revocation state using a trusted UTC clock.
6. Verify the exact least-privilege scope `dashboard:read`; do not accept wildcard or implied trading scopes.
7. Construct a `DashboardAccessGrant` only after all checks pass, and call `handle_dashboard_request(..., access_grant=grant, now_ms=trusted_utc_epoch_ms)`.
8. Record a privacy-safe audit event for allow/deny decisions without recording credentials, session secrets, or full authorization headers.

The host must repeat authorization and revocation checks on every request. A cached authorization result must not outlive the session or delay an explicit revocation.

## Pairing and session requirements

- Pairing is explicit and initiated by the operator on the trusted desktop; a new phone is never trusted merely because it is on the same Wi-Fi network.
- Pairing proof must be high entropy, short-lived, single-use, and rate-limited. A short numeric PIN alone is not sufficient.
- QR codes may carry a one-time pairing challenge, never a long-lived bearer token or reusable secret.
- Pairing must bind the new device to a stable device identity and require proof of possession before issuing a session.
- Sessions must be device-bound, short-lived, scoped to dashboard reading, and revocable per device and globally.
- Refresh, if implemented, must rotate credentials and detect replay/reuse. Logout and device removal must revoke sessions.
- Session credentials must be stored using platform secure storage where available; never place them in source code, URLs, analytics, crash reports, or ordinary logs.

## Transport and browser protections

- Default host binding is loopback only. LAN access remains disabled until TLS, pairing, authorization, origin checks, and network tests are implemented.
- LAN access requires authenticated TLS with certificate validation/pinning appropriate to the pairing design. Never silently fall back to plaintext HTTP.
- Do not expose a public listener, port-forward, use UPnP, or bind to all interfaces by default.
- Validate the Host header and reject unexpected hostnames/IPs to reduce DNS-rebinding risk.
- Use a strict allowlist for browser origins. Do not use wildcard CORS with credentials.
- Apply request-size limits, connection/time limits, and per-device rate limits.
- Preserve `Cache-Control: no-store`, `Pragma: no-cache`, and `X-Content-Type-Options: nosniff`. Never cache authenticated dashboard payloads in shared caches.
- Return generic authorization errors; do not disclose whether a device, session, or secret exists.

## Scope and safety constraints

- The operator API remains read-only. No endpoint may place, amend, cancel, or close an exchange order.
- No credentials for an exchange account are required or accepted by this dashboard transport.
- Paper-only guards, risk controls, and accounting integrity remain independent of dashboard authentication.
- A UI action must not gain trading authority by reusing a dashboard-read session.
- Any future command capability requires a separate threat model, explicit operator confirmation, a distinct scope, and independent risk/safety authorization. It is outside this contract.

## Required verification before enabling a listener

- Unit tests for pairing challenge entropy, expiry, single use, replay rejection, device binding, revocation, session expiry, scope denial, and clock edge cases.
- Integration tests for TLS-only behavior, invalid certificates, Host/origin rejection, DNS-rebinding attempts, CORS, request limits, rate limits, and concurrent revocation.
- Desktop and iPhone tests covering first pairing, re-pairing, lost-device revocation, logout, app restart, clock skew, and network changes.
- Security review of the selected cryptographic protocol and dependency versions.
- CI evidence on supported Python/runtime versions and packaged-device builds.

Until these gates pass, keep the listener disabled and treat the adapter as a unit-testable serialization/authorization boundary only.
