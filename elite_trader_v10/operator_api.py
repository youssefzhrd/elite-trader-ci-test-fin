"""Versioned, credential-safe JSON serialization for the operator dashboard."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
import re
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


_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)(?:api[_-]?key|secret|password|(?:access|refresh)?[_-]?token|authorization)\\s*[:=]"
)
_SENSITIVE_BEARER = re.compile(r"(?i)\\bbearer\\s+[A-Za-z0-9._~+/=-]{16,}")


def _safe_text(value: Any, field: str, *, max_length: int = 128, optional: bool = False, allow_empty: bool = False) -> Any:
    if value is None and optional:
        return None
    if (
        not isinstance(value, str)
        or len(value) > max_length
        or (not allow_empty and not value.strip())
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
        or _SENSITIVE_ASSIGNMENT.search(value)
        or _SENSITIVE_BEARER.search(value)
    ):
        raise DashboardSerializationError(f"dashboard {field} is invalid")
    return value


def _safe_text_list(values: Any, field: str, *, max_items: int = 128) -> list[str]:
    if not isinstance(values, (tuple, list)) or len(values) > max_items:
        raise DashboardSerializationError(f"dashboard {field} list is invalid")
    return [_safe_text(value, field, max_length=128) for value in values]


def _safe_decimal_text(value: Any, field: str, *, optional: bool = False) -> Any:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > 64:
        raise DashboardSerializationError(f"dashboard {field} is invalid")
    try:
        parsed = Decimal(value)
    except Exception as exc:
        raise DashboardSerializationError(f"dashboard {field} is not a decimal") from exc
    if not parsed.is_finite():
        raise DashboardSerializationError(f"dashboard {field} must be finite")
    return value


def _safe_int(value: Any, field: str, *, optional: bool = False) -> Any:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DashboardSerializationError(f"dashboard {field} must be a non-negative integer")
    return value


def _safe_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise DashboardSerializationError(f"dashboard {field} must be boolean")
    return value


def _safe_event_hash(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise DashboardSerializationError("dashboard event hash is invalid")
    return value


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
            "snapshot_id": _safe_text(snapshot.snapshot_id, "snapshot_id", max_length=64),
            "model_version": _safe_text(snapshot.model_version, "model_version", max_length=64),
            "generated_at_ms": _safe_int(snapshot.generated_at_ms, "generated_at_ms"),
        },
        "account": {
            "account_id": _safe_text(snapshot.account_id, "account_id"),
            "initial_balance": _safe_decimal_text(snapshot.initial_balance, "initial_balance"),
            "cash": _safe_decimal_text(snapshot.cash, "cash"),
            "equity": _safe_decimal_text(snapshot.equity, "equity", optional=True),
            "realized_net_pnl": _safe_decimal_text(snapshot.realized_net_pnl, "realized_net_pnl"),
            "unrealized_net_pnl": _safe_decimal_text(snapshot.unrealized_net_pnl, "unrealized_net_pnl", optional=True),
            "total_pnl": _safe_decimal_text(snapshot.total_pnl, "total_pnl", optional=True),
            "total_fees": _safe_decimal_text(snapshot.total_fees, "total_fees"),
            "open_position_count": _safe_int(snapshot.open_position_count, "open_position_count"),
        },
        "positions": [
            {
                "position_id": _safe_text(item.position_id, "position_id"),
                "symbol": _safe_text(item.symbol, "symbol", max_length=32),
                "side": _safe_text(item.side, "side", max_length=8),
                "entry_price": _safe_decimal_text(item.entry_price, "entry_price"),
                "mark_price": _safe_decimal_text(item.mark_price, "mark_price", optional=True),
                "remaining_qty": _safe_decimal_text(item.remaining_qty, "remaining_qty"),
                "stop_price": _safe_decimal_text(item.stop_price, "stop_price", optional=True),
                "stop_risk_usdt": _safe_decimal_text(item.stop_risk_usdt, "stop_risk_usdt", optional=True),
                "unrealized_net_pnl": _safe_decimal_text(item.unrealized_net_pnl, "unrealized_net_pnl", optional=True),
                "realized_net_pnl": _safe_decimal_text(item.realized_net_pnl, "realized_net_pnl"),
                "lifetime_net_pnl": _safe_decimal_text(item.lifetime_net_pnl, "lifetime_net_pnl", optional=True),
            }
            for item in snapshot.positions
        ],
        "markets": [
            {
                "symbol": _safe_text(item.symbol, "symbol", max_length=32),
                "timeframe": _safe_text(item.timeframe, "timeframe", max_length=16),
                "context_status": _safe_text(item.context_status, "context_status", max_length=64),
                "entry_eligible": _safe_bool(item.entry_eligible, "entry_eligible"),
                "mark_price": _safe_decimal_text(item.mark_price, "mark_price", optional=True),
                "spread_bps": _safe_decimal_text(item.spread_bps, "spread_bps", optional=True),
                "regime": _safe_text(item.regime, "regime", max_length=64),
                "regime_confidence": _safe_decimal_text(item.regime_confidence, "regime_confidence"),
                "transition_state": _safe_text(item.transition_state, "transition_state", max_length=64),
                "secondary_conditions": _safe_text_list(item.secondary_conditions, "secondary_conditions"),
                "rejection_reasons": _safe_text_list(item.rejection_reasons, "rejection_reasons"),
            }
            for item in snapshot.markets
        ],
        "strategies": [
            {
                "strategy_id": _safe_text(item.strategy_id, "strategy_id"),
                "strategy_family": _safe_text(item.strategy_family, "strategy_family", max_length=64),
                "lifecycle_status": _safe_text(item.lifecycle_status, "lifecycle_status", max_length=64),
                "evidence_count": _safe_int(item.evidence_count, "evidence_count"),
                "win_rate": _safe_decimal_text(item.win_rate, "win_rate", optional=True),
                "net_expectancy_r": _safe_decimal_text(item.net_expectancy_r, "net_expectancy_r", optional=True),
                "total_net_pnl": _safe_decimal_text(item.total_net_pnl, "total_net_pnl", optional=True),
                "validation_status": _safe_text(item.validation_status, "validation_status", max_length=64),
            }
            for item in snapshot.strategies
        ],
        "candidates": [
            {
                "candidate_id": _safe_text(item.candidate_id, "candidate_id", optional=True),
                "evaluation_id": _safe_text(item.evaluation_id, "evaluation_id"),
                "symbol": _safe_text(item.symbol, "symbol", max_length=32),
                "timeframe": _safe_text(item.timeframe, "timeframe", max_length=16),
                "strategy_id": _safe_text(item.strategy_id, "strategy_id"),
                "strategy_family": _safe_text(item.strategy_family, "strategy_family", max_length=64),
                "direction": _safe_text(item.direction, "direction", max_length=16, optional=True),
                "disposition": _safe_text(item.disposition, "disposition", max_length=64),
                "ranking_score": _safe_decimal_text(item.ranking_score, "ranking_score", optional=True),
                "rank": _safe_int(item.rank, "rank", optional=True),
                "reason": _safe_text(item.reason, "candidate reason", max_length=256, allow_empty=True),
                "can_submit_paper": _safe_bool(item.can_submit_paper, "can_submit_paper"),
            }
            for item in snapshot.candidates
        ],
        "recent_events": [
            {
                "sequence": _safe_int(item.sequence, "event sequence"),
                "event_id": _safe_text(item.event_id, "event_id", max_length=128),
                "event_type": _safe_text(item.event_type, "event_type", max_length=64),
                "occurred_at_ms": _safe_int(item.occurred_at_ms, "event timestamp"),
                "event_hash": _safe_event_hash(item.event_hash),
            }
            for item in snapshot.recent_events
        ],
        "health": {
            "paper_only": _safe_bool(health.paper_only, "paper_only"),
            "live_trading_enabled": _safe_bool(health.live_trading_enabled, "live_trading_enabled"),
            "ledger_integrity": _safe_bool(health.ledger_integrity, "ledger_integrity"),
            "journal_integrity": _safe_bool(health.journal_integrity, "journal_integrity"),
            "accounting_complete": _safe_bool(health.accounting_complete, "accounting_complete"),
            "missing_mark_symbols": _safe_text_list(health.missing_mark_symbols, "missing_mark_symbols"),
            "reconciliation_required": _safe_bool(health.reconciliation_required, "reconciliation_required"),
            "market_data_health": safe_health,
            "paper_execution_enabled": _safe_bool(health.paper_execution_enabled, "paper_execution_enabled"),
            "operator_approval_required": _safe_bool(health.operator_approval_required, "operator_approval_required"),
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
