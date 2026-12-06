"""Versioned, credential-safe JSON serialization for the operator dashboard."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
from types import MappingProxyType
from typing import Any, Mapping

from .operator_dashboard import OperatorDashboardSnapshot


DASHBOARD_API_SCHEMA_VERSION = "operator-dashboard-api-v1"

_SAFE_HEALTH_FIELDS = frozenset({
    "status", "source", "last_success_at", "last_data_at", "age_seconds",
    "consecutive_failures", "error_count", "stale", "freshness",
})

_SAFE_HEALTH_STATUSES = frozenset({
    "OK", "HEALTHY", "DEGRADED", "DISCONNECTED", "STALE", "UNKNOWN",
})
_SAFE_HEALTH_SOURCES = frozenset({
    "public", "public_market_data", "binance_usdm_public",
})
_SAFE_FRESHNESS_STATES = frozenset({"FRESH", "STALE", "UNKNOWN", "DEGRADED"})


class DashboardSerializationError(ValueError):
    pass


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise DashboardSerializationError("non-finite float in dashboard snapshot")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise DashboardSerializationError("non-finite decimal in dashboard snapshot")
        return format(value, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise DashboardSerializationError("dashboard datetimes must be timezone-aware")
        return value.isoformat()
    raise DashboardSerializationError(f"unsupported dashboard value type: {type(value).__name__}")


def _safe_health_value(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key == "status":
        if not isinstance(value, str) or value not in _SAFE_HEALTH_STATUSES:
            raise DashboardSerializationError("dashboard health status is not an approved value")
        return value
    if key == "source":
        if not isinstance(value, str) or value not in _SAFE_HEALTH_SOURCES:
            raise DashboardSerializationError("dashboard health source is not an approved value")
        return value
    if key == "freshness":
        if not isinstance(value, str) or value not in _SAFE_FRESHNESS_STATES:
            raise DashboardSerializationError("dashboard freshness is not an approved value")
        return value
    if key in ("last_success_at", "last_data_at"):
        if isinstance(value, datetime):
            return _safe_scalar(value)
        if not isinstance(value, str) or not value or len(value) > 40:
            raise DashboardSerializationError("dashboard health timestamp is invalid")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DashboardSerializationError("dashboard health timestamp is invalid") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise DashboardSerializationError("dashboard health timestamp must include a timezone")
        return value
    if key == "age_seconds":
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise DashboardSerializationError("dashboard health age must be numeric")
        if isinstance(value, Decimal) and not value.is_finite():
            raise DashboardSerializationError("dashboard health age must be finite")
        if value < 0:
            raise DashboardSerializationError("dashboard health age cannot be negative")
        return _safe_scalar(value)
    if key in ("consecutive_failures", "error_count"):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DashboardSerializationError("dashboard health counters must be non-negative integers")
        return value
    if key == "stale":
        if not isinstance(value, bool):
            raise DashboardSerializationError("dashboard health stale flag must be boolean")
        return value
    return _safe_scalar(value)


def snapshot_to_dict(snapshot: OperatorDashboardSnapshot) -> dict[str, Any]:
    if not isinstance(snapshot, OperatorDashboardSnapshot):
        raise TypeError("snapshot must be an OperatorDashboardSnapshot")

    health = snapshot.health
    safe_health = {
        key: _safe_health_value(key, value)
        for key, value in health.market_data_health.items()
        if key in _SAFE_HEALTH_FIELDS
    }
    return {
        "api_schema_version": DASHBOARD_API_SCHEMA_VERSION,
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "model_version": snapshot.model_version,
            "generated_at_ms": snapshot.generated_at_ms,
        },
        "account": {
            "account_id": snapshot.account_id,
            "initial_balance": snapshot.initial_balance,
            "cash": snapshot.cash,
            "equity": snapshot.equity,
            "realized_net_pnl": snapshot.realized_net_pnl,
            "unrealized_net_pnl": snapshot.unrealized_net_pnl,
            "total_pnl": snapshot.total_pnl,
            "total_fees": snapshot.total_fees,
            "open_position_count": snapshot.open_position_count,
        },
        "positions": [
            {
                "position_id": item.position_id,
                "symbol": item.symbol,
                "side": item.side,
                "entry_price": item.entry_price,
                "mark_price": item.mark_price,
                "remaining_qty": item.remaining_qty,
                "stop_price": item.stop_price,
                "stop_risk_usdt": item.stop_risk_usdt,
                "unrealized_net_pnl": item.unrealized_net_pnl,
                "realized_net_pnl": item.realized_net_pnl,
                "lifetime_net_pnl": item.lifetime_net_pnl,
            }
            for item in snapshot.positions
        ],
        "markets": [
            {
                "symbol": item.symbol,
                "timeframe": item.timeframe,
                "context_status": item.context_status,
                "entry_eligible": item.entry_eligible,
                "mark_price": item.mark_price,
                "spread_bps": item.spread_bps,
                "regime": item.regime,
                "regime_confidence": item.regime_confidence,
                "transition_state": item.transition_state,
                "secondary_conditions": list(item.secondary_conditions),
                "rejection_reasons": list(item.rejection_reasons),
            }
            for item in snapshot.markets
        ],
        "strategies": [
            {
                "strategy_id": item.strategy_id,
                "strategy_family": item.strategy_family,
                "lifecycle_status": item.lifecycle_status,
                "evidence_count": item.evidence_count,
                "win_rate": item.win_rate,
                "net_expectancy_r": item.net_expectancy_r,
                "total_net_pnl": item.total_net_pnl,
                "validation_status": item.validation_status,
            }
            for item in snapshot.strategies
        ],
        "candidates": [
            {
                "candidate_id": item.candidate_id,
                "evaluation_id": item.evaluation_id,
                "symbol": item.symbol,
                "timeframe": item.timeframe,
                "strategy_id": item.strategy_id,
                "strategy_family": item.strategy_family,
                "direction": item.direction,
                "disposition": item.disposition,
                "ranking_score": item.ranking_score,
                "rank": item.rank,
                "reason": item.reason,
                "can_submit_paper": item.can_submit_paper,
            }
            for item in snapshot.candidates
        ],
        "recent_events": [
            {
                "sequence": item.sequence,
                "event_id": item.event_id,
                "event_type": item.event_type,
                "occurred_at_ms": item.occurred_at_ms,
                "event_hash": item.event_hash,
            }
            for item in snapshot.recent_events
        ],
        "health": {
            "paper_only": health.paper_only,
            "live_trading_enabled": health.live_trading_enabled,
            "ledger_integrity": health.ledger_integrity,
            "journal_integrity": health.journal_integrity,
            "accounting_complete": health.accounting_complete,
            "missing_mark_symbols": list(health.missing_mark_symbols),
            "reconciliation_required": health.reconciliation_required,
            "market_data_health": safe_health,
            "paper_execution_enabled": health.paper_execution_enabled,
            "operator_approval_required": health.operator_approval_required,
        },
    }


def snapshot_to_json(snapshot: OperatorDashboardSnapshot) -> str:
    return json.dumps(
        snapshot_to_dict(snapshot),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


@dataclass(frozen=True)
class DashboardAccessGrant:
    """Host-validated, read-only session claims for one paired operator device.

    This value is not a credential and does not authenticate itself. A transport
    host may create it only after validating the session's cryptographic proof,
    paired-device status, revocation state, and read-only authorization scope.
    """

    device_id: str
    session_id: str
    scopes: frozenset[str]
    issued_at_ms: int
    expires_at_ms: int
    revoked: bool = False

    def permits_dashboard_read(self, now_ms: int) -> bool:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int):
            raise TypeError("now_ms must be an integer millisecond timestamp")
        for identifier in (self.device_id, self.session_id):
            if (
                not isinstance(identifier, str)
                or not identifier.strip()
                or len(identifier) > 128
                or any(ord(character) < 32 or ord(character) == 127 for character in identifier)
            ):
                return False
        if not isinstance(self.scopes, frozenset):
            return False
        if any(
            not isinstance(scope, str)
            or not scope
            or len(scope) > 64
            or scope != scope.strip()
            or any(ord(character) < 33 or ord(character) == 127 for character in scope)
            for scope in self.scopes
        ):
            return False
        if isinstance(self.issued_at_ms, bool) or not isinstance(self.issued_at_ms, int):
            return False
        if isinstance(self.expires_at_ms, bool) or not isinstance(self.expires_at_ms, int):
            return False
        if not isinstance(self.revoked, bool) or self.revoked:
            return False
        if self.issued_at_ms < 0 or self.expires_at_ms <= self.issued_at_ms:
            return False
        if not self.issued_at_ms <= now_ms < self.expires_at_ms:
            return False
        return self.scopes == frozenset({"dashboard:read"})


@dataclass(frozen=True)
class DashboardAPIResponse:
    """Transport-neutral response; it does not open a socket or authenticate callers."""

    status_code: int
    headers: Mapping[str, str]
    body: str


def handle_dashboard_request(
    method: str,
    path: str,
    snapshot: OperatorDashboardSnapshot,
    *,
    access_grant: DashboardAccessGrant | None = None,
    now_ms: int | None = None,
) -> DashboardAPIResponse:
    """Handle the single read-only dashboard route without creating a network listener.

    A future host must authenticate the paired device, verify its session proof,
    check revocation and read-only scope, enforce origin policy and secure transport,
    then pass a host-validated grant and its current timestamp. A grant is claims data,
    not proof of identity; this adapter deliberately opens no listener and offers no
    mutation or paper-execution route.
    """
    if not isinstance(method, str) or not isinstance(path, str):
        raise TypeError("method and path must be strings")
    if now_ms is not None and (isinstance(now_ms, bool) or not isinstance(now_ms, int)):
        raise TypeError("now_ms must be an integer millisecond timestamp")

    common_headers = {
        "Cache-Control": "no-store, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    if access_grant is None or now_ms is None or not isinstance(access_grant, DashboardAccessGrant) or not access_grant.permits_dashboard_read(now_ms):
        status_code = 401
        body = {"error": "unauthorized"}
    elif path != "/v1/dashboard":
        status_code = 404
        body = {"error": "not_found"}
    elif method.upper() != "GET":
        status_code = 405
        common_headers["Allow"] = "GET"
        body = {"error": "method_not_allowed"}
    else:
        status_code = 200
        body = None

    if status_code == 200:
        try:
            serialized = snapshot_to_json(snapshot)
        except Exception:
            # Never return serializer exception details through the operator API.
            status_code = 500
            serialized = json.dumps(
                {"error": "internal_error"}, sort_keys=True, separators=(",", ":")
            )
    else:
        serialized = json.dumps(body, sort_keys=True, separators=(",", ":"))

    headers = dict(common_headers)
    headers["Content-Type"] = "application/json; charset=utf-8"
    return DashboardAPIResponse(
        status_code=status_code,
        headers=MappingProxyType(headers),
        body=serialized,
    )
