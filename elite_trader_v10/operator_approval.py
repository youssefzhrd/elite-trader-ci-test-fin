"""Short-lived, candidate-bound paper-trade approval assertions.

The signing key must be supplied by a host integration backed by OS-protected
storage. This module deliberately has no default key and never persists secrets.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from typing import Any, Mapping

from .journal import JournalAppend


class OperatorApprovalError(ValueError):
    """Approval proof is missing, invalid, expired, or bound to another action."""


_REQUIRED_CLAIMS = frozenset({
    "snapshot_id", "scan_cycle_id", "candidate_id", "evaluation_id",
    "engine_event_id", "position_id",
    "strategy_id", "strategy_version", "symbol", "timeframe", "side",
    "stop_price", "requested_notional",
})


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _identity(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise OperatorApprovalError(f"{field} must be a non-empty string of at most 256 characters")
    return value.strip()


def _claims(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _REQUIRED_CLAIMS:
        raise OperatorApprovalError("approval claims must contain the exact required fields")
    result: dict[str, Any] = {}
    for key in sorted(_REQUIRED_CLAIMS):
        item = value[key]
        if key == "requested_notional" and item is None:
            result[key] = None
        elif not isinstance(item, str) or not item.strip() or len(item) > 256:
            raise OperatorApprovalError(f"approval claim {key} must be a non-empty string")
        else:
            result[key] = item.strip()
    if result["side"] not in {"LONG", "SHORT"}:
        raise OperatorApprovalError("approval side must be LONG or SHORT")
    return result


class OperatorApprovalAuthority:
    """HMAC-backed, one-time approval proof bound to principal, session and trade."""

    def __init__(self, signing_key: bytes) -> None:
        if not isinstance(signing_key, bytes) or len(signing_key) < 32:
            raise ValueError("operator approval signing key must contain at least 32 bytes")
        self._key = bytes(signing_key)

    def _encode(self, payload: Mapping[str, Any]) -> str:
        raw = _canonical(payload)
        signature = hmac.new(self._key, raw, hashlib.sha256).digest()
        return (
            base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
            + "."
            + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
        )

    def _decode(self, token: str, purpose: str) -> dict[str, Any]:
        if not isinstance(token, str) or len(token) > 8192 or token.count(".") != 1:
            raise OperatorApprovalError("approval token is malformed")
        encoded, supplied = token.split(".", 1)
        try:
            raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            signature = base64.urlsafe_b64decode(supplied + "=" * (-len(supplied) % 4))
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise OperatorApprovalError("approval token is malformed") from exc
        expected = hmac.new(self._key, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise OperatorApprovalError("approval token signature is invalid")
        if not isinstance(payload, dict) or payload.get("purpose") != purpose:
            raise OperatorApprovalError("approval token purpose is invalid")
        return payload

    @staticmethod
    def _time(now_ms: int) -> int:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise OperatorApprovalError("approval timestamp must be a positive integer")
        return now_ms

    def issue_challenge(
        self,
        principal_id: str,
        session_id: str,
        claims: Mapping[str, Any],
        *,
        now_ms: int,
        ttl_ms: int = 60_000,
    ) -> str:
        now = self._time(now_ms)
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 1_000 <= ttl_ms <= 60_000:
            raise OperatorApprovalError("approval challenge lifetime must be 1000..60000 ms")
        payload = {
            "purpose": "challenge",
            "nonce": secrets.token_urlsafe(24),
            "principal_id": _identity(principal_id, "principal_id"),
            "session_id": _identity(session_id, "session_id"),
            "issued_at_ms": now,
            "expires_at_ms": now + ttl_ms,
            "claims": _claims(claims),
        }
        return self._encode(payload)

    def approve_challenge(
        self,
        challenge: str,
        principal_id: str,
        session_id: str,
        *,
        now_ms: int,
    ) -> str:
        now = self._time(now_ms)
        payload = self._decode(challenge, "challenge")
        if payload.get("principal_id") != _identity(principal_id, "principal_id"):
            raise OperatorApprovalError("approval challenge belongs to another principal")
        if payload.get("session_id") != _identity(session_id, "session_id"):
            raise OperatorApprovalError("approval challenge belongs to another session")
        issued = payload.get("issued_at_ms")
        expires = payload.get("expires_at_ms")
        if (
            isinstance(issued, bool) or not isinstance(issued, int)
            or isinstance(expires, bool) or not isinstance(expires, int)
            or now < issued or now > expires
        ):
            raise OperatorApprovalError("approval challenge has expired or has an invalid lifetime")
        claims = _claims(payload.get("claims", {}))
        return self._encode({
            "purpose": "assertion",
            "nonce": payload["nonce"],
            "principal_id": payload["principal_id"],
            "session_id": payload["session_id"],
            "issued_at_ms": issued,
            "expires_at_ms": expires,
            "claims": claims,
        })

    def consumption_record(
        self,
        assertion: str,
        expected_claims: Mapping[str, Any],
        principal_id: str,
        session_id: str,
        *,
        now_ms: int,
    ) -> JournalAppend:
        now = self._time(now_ms)
        payload = self._decode(assertion, "assertion")
        principal = _identity(principal_id, "principal_id")
        session = _identity(session_id, "session_id")
        if payload.get("principal_id") != principal or payload.get("session_id") != session:
            raise OperatorApprovalError("approval assertion belongs to another principal or session")
        issued = payload.get("issued_at_ms")
        expires = payload.get("expires_at_ms")
        if (
            isinstance(issued, bool) or not isinstance(issued, int)
            or isinstance(expires, bool) or not isinstance(expires, int)
            or now < issued or now > expires
        ):
            raise OperatorApprovalError("approval assertion has expired or has an invalid lifetime")
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not nonce or len(nonce) > 128:
            raise OperatorApprovalError("approval assertion nonce is invalid")
        approved_claims = _claims(payload.get("claims", {}))
        if approved_claims != _claims(expected_claims):
            raise OperatorApprovalError("approval assertion does not match the selected trade")
        return JournalAppend(
            event_id=f"operator-approval-consumed:{nonce}",
            event_type="OPERATOR_APPROVAL_CONSUMED",
            occurred_at_ms=now,
            payload={
                "nonce": nonce,
                "principal_id": principal,
                "session_id": session,
                "claims": approved_claims,
                "assertion_sha256": hashlib.sha256(assertion.encode("ascii")).hexdigest(),
                "consumption_attempt_id": secrets.token_urlsafe(18),
            },
        )
