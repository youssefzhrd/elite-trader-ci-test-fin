# Operator API Contract (v1)

## Scope and transport

- This contract describes the read-only paper-operator projection.
- Current HTTP transport binds to IPv4 loopback only. It is not a LAN or iPhone endpoint.
- Supported routes are `GET /healthz` and `GET /dashboard`. All write methods are rejected.
- The dashboard endpoint has no order-submission action. A dashboard candidate flag is informational only.
- Responses are JSON, use `Cache-Control: no-store`, and include restrictive browser security headers.
- Do not expose this server beyond loopback until authenticated TLS, explicit device pairing, token expiry/revocation, and network-interface fencing are implemented and tested.

## Versioning and value conventions

- Dashboard payloads identify their contract with `api_schema_version = operator-dashboard-api-v1`.
- Monetary amounts, prices, quantities, rates, and other exact decimal values are strings to avoid floating-point loss.
- Unknown optional numeric values are `null`; clients must not interpret null as zero.
- Timestamps in health extensions are ISO-8601 and must include a timezone.
- The serializer enforces explicit field allowlists and rejects non-finite or unsupported values.

## Top-level sections

- `snapshot`: snapshot ID, model version, and generation timestamp.
- `account`: account identifier, initial balance, cash, equity, realized/unrealized/total PnL, fees, and open-position count.
- `positions`: open position identifiers, side, prices, remaining quantity, stop risk, and realized/unrealized/lifetime net PnL.
- `markets`: symbol/timeframe context, entry eligibility, mark/spread, regime, transition state, and rejection reasons.
- `strategies`: strategy family, lifecycle status, evidence count, validation status, win rate, net expectancy, and net PnL.
- `candidates`: ranked candidate identity, direction, disposition, score, reason, and preflight eligibility.
- `recent_events`: a short tail of journal event identifiers, sequence numbers, timestamps, and hashes.
- `health`: paper/live mode assertions, ledger/journal integrity, accounting completeness, missing marks, reconciliation status, market-data health, paper-execution availability, and operator-approval requirement.

## Candidate and execution semantics

- `candidates[].can_submit_paper` means the candidate passed the dashboard's known preflight gates at snapshot time. It is not an order, an approval, or a guarantee of execution.
- The UI must label this as *eligible for operator review / paper-handoff preflight*, not *approved*, *filled*, or *will execute*.
- `health.operator_approval_required` is currently true. The current HTTP API does not implement an approval or submission route.
- The independent `PaperTradingEngine` remains authoritative after a user-approved handoff. It rechecks market-data freshness, order-book age, exchange symbol rules, account completeness, risk limits, visible depth, spread/slippage, and actual fill risk. It may reject a candidate that passed dashboard preflight.
- A strategy's `PAPER_APPROVED` lifecycle state is distinct from approval of an individual trade.

## Integrity and failure behavior

- Ledger or journal integrity failures, incomplete account marks, and unresolved handoff reconciliation disable paper-execution availability and candidate preflight eligibility.
- A failed dashboard provider returns a generic unavailable response; internal exception details are not disclosed.
- The API is a projection only. It must never be treated as a source of truth for order state, risk approval, or accounting; the ledger, journal, and independent paper engine remain authoritative.
