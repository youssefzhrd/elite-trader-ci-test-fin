# Operator LAN security design — proposal, not implemented

## Current boundary

The current `OperatorHttpServer` is an unauthenticated, read-only IPv4-loopback service. It rejects non-loopback Host/Origin values and browser cross-site Fetch Metadata, emits restrictive response headers, and closes each connection after one response. It is suitable only for local development/testing. Any local process that can connect to its port can read the dashboard.

**Do not change the bind address to a LAN interface.** The current service has no user/device authentication, TLS, pairing, token revocation, or remote-client authorization. A QR code containing a plain HTTP URL would not make it secure.

## Intended home-Wi-Fi model

- The Windows PC remains the authoritative host and paper-trading process. The iPhone connects directly over the same trusted home Wi-Fi; no cloud relay, port forwarding, public endpoint, or internet exposure is required.
- Keep the API read-only for the first mobile release. The phone can inspect account state, positions, risk, market context, candidates, learning evidence, health, and audit events. It cannot submit, modify, or cancel orders. Paper execution remains controlled by the local engine and its independent `RiskGovernor`.
- Expose only a specifically selected private-LAN interface after the secure pairing implementation and its tests are complete. Never bind to `0.0.0.0` by default. If the network changes or becomes public/untrusted, stop serving and require re-pairing.

## Pairing and trust bootstrap

1. The operator explicitly starts a short pairing window from the Windows application. Pairing is disabled by default and requires local confirmation.
2. Generate a cryptographically random, single-use bootstrap secret with at least 256 bits of entropy. Store only a verifier/hash; never log or persist the plaintext.
3. Generate or load a local TLS certificate whose Subject Alternative Name matches the selected LAN address. The QR payload contains the HTTPS base URL, certificate SHA-256 fingerprint/public-key pin, and bootstrap secret. It must not contain exchange credentials or a reusable device token.
4. The QR/bootstrap secret expires after a short, fixed pairing window (proposed maximum: five minutes), is rate-limited, and is atomically consumed once. Failed attempts do not reveal whether a device identifier or secret was valid.
5. The iPhone app pins the certificate/public key from the QR before sending the bootstrap secret over TLS. A certificate mismatch is a hard failure; no "continue anyway" bypass.
6. After local approval, issue a separate high-entropy device token. Store only its verifier on Windows; store the token in iOS Keychain. Bind it to a device record and read-only scope. Do not put tokens in URLs, QR history, analytics, crash reports, or logs.

## Authentication, authorization, and lifecycle

- Require TLS 1.2 or newer (prefer TLS 1.3 where available) for every LAN request. Reject cleartext HTTP on the LAN listener.
- Require an Authorization header with a device-specific opaque bearer token. Compare verifiers in constant time. Tokens are device-scoped, revocable, and rotated without exposing the replacement in logs.
- Provide an explicit local device list and revoke-one/revoke-all workflow. Revocation takes effect immediately, including on existing keep-alive connections (connections are currently closed per response).
- Enforce expiry/rotation and rate limits. Exact idle/absolute lifetime values must be chosen as product policy before implementation; do not silently invent defaults.
- Authorize each route and method independently. Initial scope is dashboard reads only. No exchange keys, order endpoints, emergency-stop reset, strategy promotion, or risk-policy changes are exposed to the phone.
- For any future state-changing operator action, require a separate permission scope, explicit confirmation, fresh server-side risk/state validation, an idempotency key, audit event, and replay protection. Never let UI state itself authorize an action.

## Browser and network defenses

- Validate the exact configured Host authority and port; reject unknown Host values and malformed authorities.
- For browser clients, validate Origin and Fetch Metadata. Do not add permissive CORS headers. Native clients authenticate with their device token and pinned TLS certificate.
- Apply request/header/body size limits, read/write timeouts, bounded concurrency, and per-device/IP rate limits.
- Do not trust client-supplied account IDs, file paths, symbols, balances, risk values, or role claims. Resolve account scope from the authenticated device record.
- Bind only to the selected private interface; verify the address is private and still belongs to the active network. Do not rely on a client-provided "home network" label.
- Do not log Authorization headers, bootstrap secrets, QR payloads, or full sensitive dashboard bodies. Record pairing, failed authentication, revocation, and administrative changes as redacted audit events.

## Required tests before any LAN bind is enabled

- Pairing disabled by default; pairing window opens only after local confirmation.
- Bootstrap token has sufficient entropy, expires, is single-use, and is invalidated after success/restart/timeout as specified.
- Invalid, expired, replayed, throttled, and revoked tokens all fail closed without leaking account data.
- TLS certificate pin match succeeds; mismatch, expired certificate, wrong SAN, and downgrade/cleartext attempts fail closed.
- Host spoofing, DNS rebinding, hostile Origin, `Origin: null`, cross-site Fetch Metadata, and CORS preflight do not disclose dashboard data.
- Device A cannot use Device B's token or access a different account scope.
- Revocation immediately blocks the next request; token rotation invalidates the old token.
- Rate limits, oversized headers, slow clients, malformed paths, unsupported methods, and concurrent requests remain bounded.
- A network-interface change, public Wi-Fi, or loss of the configured private address stops LAN serving.
- Static no-live-orders checks and the independent `RiskGovernor` regression suite remain green.
- End-to-end acceptance covers Windows host plus iPhone on the same Wi-Fi, QR pairing, app restart, PC restart, router/IP change, revocation, and recovery without manual file editing.

## Release gate

No LAN listener, iPhone connection, QR distribution, or claim of secure remote access is approved until the implementation and all required security tests pass on the supported Windows/iOS devices. The current loopback-only server remains the only enabled transport.