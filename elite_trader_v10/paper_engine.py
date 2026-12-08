"""Restart-aware paper engine wiring risk, execution, and accounting together.

This engine accepts externally acquired market snapshots. It has no exchange client
and cannot submit real orders.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import json
from functools import wraps
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional
from types import MappingProxyType
import threading
import uuid
from datetime import datetime, timezone

from .accounting import AccountingLedger, LedgerValidationError
from .execution import (
    PAPER_EXECUTION_MODEL_VERSION,
    OrderBookSnapshot,
    PaperExecutionSimulator,
    PaperFill,
)
from .risk import OpenPositionRisk, RiskDecision, RiskGovernor, RiskStatus


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def calculate_funding_cash_flow(
    *,
    signed_position_qty: Any,
    mark_price: Any,
    funding_rate: Any,
) -> Decimal:
    """Calculate a USDⓈ-M linear funding cash flow from signed quantity.

    Positive quantity represents a long; negative quantity represents a short.
    Positive results are cash received and negative results are cash paid.
    The caller must supply the position quantity actually held at the funding
    event timestamp and the mark price/rate from that same settled event.
    """
    quantity = _decimal(signed_position_qty, "signed_position_qty")
    price = _decimal(mark_price, "funding mark_price")
    rate = _decimal(funding_rate, "funding_rate")
    if quantity == 0:
        raise ValueError("signed_position_qty must be non-zero")
    if price <= 0:
        raise ValueError("funding mark_price must be positive")
    return -(quantity * price * rate)


def _fmt(value: Decimal) -> str:
    normalized = value.normalize()
    return format(normalized, "f")


def _execution_market_snapshot(book: OrderBookSnapshot) -> dict[str, Any]:
    return {
        "symbol": book.symbol,
        "captured_at": book.captured_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "mark_price_at": book.mark_price_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "mark_price": format(book.mark_price, "f"),
        "bids": [
            {"price": format(level.price, "f"), "quantity": format(level.quantity, "f")}
            for level in book.bids
        ],
        "asks": [
            {"price": format(level.price, "f"), "quantity": format(level.quantity, "f")}
            for level in book.asks
        ],
    }


def _execution_market_snapshot_id(book: OrderBookSnapshot) -> str:
    encoded = json.dumps(
        _execution_market_snapshot(book),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _execution_context_snapshot(
    execution: PaperExecutionSimulator,
    symbol: str,
    book: Optional[OrderBookSnapshot] = None,
    *,
    model_version: Optional[str] = None,
    include_model_version: bool = True,
) -> dict[str, Any]:
    config = execution.config
    config_data = {
        "taker_fee_rate": format(config.taker_fee_rate, "f"),
        "max_spread_bps": format(config.max_spread_bps, "f"),
        "max_slippage_bps": format(config.max_slippage_bps, "f"),
        "max_book_age_ms": config.max_book_age_ms,
        "assumed_latency_ms": config.assumed_latency_ms,
        "depth_participation_rate": format(config.depth_participation_rate, "f"),
        "require_symbol_rules": config.require_symbol_rules,
        "allow_order_chunking": config.allow_order_chunking,
        "max_symbol_rules_age_seconds": format(
            config.max_symbol_rules_age_seconds, ".17g"
        ),
    }
    rules = execution.symbol_rules.get(str(symbol).upper())
    rules_data = None if rules is None else {
        "symbol": rules.symbol,
        "status": rules.status,
        "price_tick_size": format(rules.price_tick_size, "f"),
        "min_price": format(rules.min_price, "f"),
        "max_price": format(rules.max_price, "f"),
        "market_min_qty": format(rules.market_min_qty, "f"),
        "market_max_qty": format(rules.market_max_qty, "f"),
        "market_step_size": format(rules.market_step_size, "f"),
        "min_notional": format(rules.min_notional, "f"),
    }
    snapshot = {
        "config": config_data,
        "symbol_rules": rules_data,
    }
    if include_model_version:
        snapshot["model_version"] = model_version or PAPER_EXECUTION_MODEL_VERSION
    if book is not None:
        snapshot["market_snapshot"] = _execution_market_snapshot(book)
    return snapshot


def _execution_context_fingerprint(
    execution: PaperExecutionSimulator,
    symbol: str,
    book: Optional[OrderBookSnapshot] = None,
    *,
    model_version: Optional[str] = None,
    include_model_version: bool = True,
) -> str:
    encoded = json.dumps(
        _execution_context_snapshot(
            execution, symbol, book,
            model_version=model_version,
            include_model_version=include_model_version,
        ),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _serialize_order_fills(order_fills: Any) -> Optional[list[dict[str, Any]]]:
    if not order_fills:
        return None

    def exact(value: Decimal) -> str:
        return format(value, "f")

    return [
        {
            "requested_qty": exact(order.requested_qty),
            "filled_qty": exact(order.filled_qty),
            "unfilled_qty": exact(order.unfilled_qty),
            "average_price": (
                exact(order.average_price) if order.average_price is not None else None
            ),
            "notional_usdt": exact(order.notional_usdt),
            "fee_usdt": exact(order.fee_usdt),
            "status": order.status,
            "fills": [
                {"price": exact(item.price), "quantity": exact(item.quantity)}
                for item in order.fills
            ],
        }
        for order in order_fills
    ]


_SHARED_LEDGER_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_SHARED_LEDGER_LOCKS_LOCK = threading.Lock()


def _shared_ledger_lock(ledger: AccountingLedger) -> threading.RLock:
    path = ledger.db_path
    if path == ":memory:":
        identity = f":memory:{id(ledger)}"
    else:
        identity = os.path.realpath(os.path.expanduser(path))
    key = (identity, ledger.account_id)
    with _SHARED_LEDGER_LOCKS_LOCK:
        lock = _SHARED_LEDGER_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SHARED_LEDGER_LOCKS[key] = lock
        return lock


def _ledger_atomic_operation(method):
    """Hold SQLite's cross-process write reservation through a portfolio mutation."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        previous_state = None
        try:
            with self.ledger.atomic_write():
                self._refresh_risk_state_from_ledger()
                previous_state = self.risk.state_dict()
                return method(self, *args, **kwargs)
        except Exception:
            # The outer transaction may have rolled back a risk snapshot written
            # during pre-trade checks. Restore from the durable ledger, or from
            # the exact pre-operation state when no snapshot existed yet.
            persisted = self.ledger.latest_risk_state()
            if persisted is not None:
                self.risk.restore_state(persisted)
                self._last_persisted_risk = self._durable_risk_fields(persisted)
            elif previous_state is not None:
                self.risk.restore_state(previous_state)
                self._last_persisted_risk = None
            raise
    return wrapped


def _engine_serialized(method):
    """Serialize portfolio checks and mutations across engines sharing one ledger."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._operation_lock:
            with _shared_ledger_lock(self.ledger):
                return method(self, *args, **kwargs)
    return wrapped


@dataclass(frozen=True)
class PaperEngineResult:
    accepted: bool
    reason: str
    position_id: Optional[str] = None
    risk_decision: Optional[RiskDecision] = None
    fill: Optional[PaperFill] = None
    snapshot: Optional[dict[str, Any]] = None
    operator_action_required: bool = False


def _risk_decision_evidence(
    risk: RiskGovernor,
    decision: Any,
    *,
    open_positions: list[OpenPositionRisk],
    requested_notional: Any | None,
    estimated_fee_rate: Decimal,
    daily_trade_count: Optional[int],
    same_symbol_open_count: Optional[int],
    correlated_open_count: Optional[int],
    at: Optional[datetime],
) -> dict[str, Any]:
    """Persist the complete, reproducible input and output of an approved risk decision."""
    config = risk.config
    state = risk.state_dict()
    decision_at = (
        at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        if at is not None else state["last_update_at"]
    )
    return {
        "version": "risk-decision-v1",
        "config": {
            "initial_balance": format(config.initial_balance, "f"),
            "risk_per_trade_pct": format(config.risk_per_trade_pct, "f"),
            "max_portfolio_stop_risk_pct": format(config.max_portfolio_stop_risk_pct, "f"),
            "max_daily_loss_pct": format(config.max_daily_loss_pct, "f"),
            "emergency_drawdown_pct": format(config.emergency_drawdown_pct, "f"),
            "max_leverage": format(config.max_leverage, "f"),
            "min_notional": format(config.min_notional, "f"),
            "max_daily_trades": config.max_daily_trades,
            "max_same_symbol": config.max_same_symbol,
            "correlation_limit": config.correlation_limit,
        },
        "state": state,
        "inputs": {
            "equity": format(risk.current_equity, "f"),
            "open_positions": [
                {
                    "symbol": item.symbol,
                    "risk_usdt": format(item.risk_usdt, "f"),
                    "notional_usdt": format(item.notional_usdt, "f"),
                }
                for item in open_positions
            ],
            "requested_notional": (
                format(_decimal(requested_notional, "requested_notional"), "f")
                if requested_notional is not None else None
            ),
            "estimated_entry_fee_rate": format(estimated_fee_rate, "f"),
            "estimated_exit_fee_rate": format(estimated_fee_rate, "f"),
            "daily_trade_count": daily_trade_count,
            "same_symbol_open_count": same_symbol_open_count,
            "correlated_open_count": correlated_open_count,
            "at": decision_at,
        },
        "decision": {
            "approved": decision.approved,
            "reason": decision.reason,
            "symbol": decision.symbol,
            "side": decision.side,
            "notional_usdt": format(decision.notional_usdt, "f"),
            "quantity": format(decision.quantity, "f"),
            "stop_risk_usdt": format(decision.stop_risk_usdt, "f"),
            "estimated_cost_usdt": format(decision.estimated_cost_usdt, "f"),
            "total_risk_usdt": format(decision.total_risk_usdt, "f"),
            "leverage": format(decision.leverage, "f"),
            "per_trade_budget_usdt": format(decision.per_trade_budget_usdt, "f"),
            "portfolio_remaining_risk_usdt": format(decision.portfolio_remaining_risk_usdt, "f"),
            "capped": decision.capped,
        },
    }

class PaperTradingEngine:
    """Coordinates fail-closed entry sizing, simulated fills, and ledger events."""

    def __init__(
        self,
        ledger: AccountingLedger,
        risk_governor: Optional[RiskGovernor] = None,
        execution: Optional[PaperExecutionSimulator] = None,
        correlation_groups: Optional[Mapping[str, str]] = None,
    ) -> None:
        if not isinstance(ledger, AccountingLedger):
            raise TypeError("ledger must be an AccountingLedger")
        if risk_governor is None:
            risk_governor = RiskGovernor()
        elif not isinstance(risk_governor, RiskGovernor):
            raise TypeError("risk_governor must be a RiskGovernor")
        if execution is None:
            execution = PaperExecutionSimulator()
        elif not isinstance(execution, PaperExecutionSimulator):
            raise TypeError("execution must be a PaperExecutionSimulator")
        normalized_groups: dict[str, str] = {}
        if correlation_groups is not None:
            if not isinstance(correlation_groups, Mapping):
                raise TypeError("correlation_groups must be a symbol-to-group mapping")
            for raw_symbol, raw_group in correlation_groups.items():
                if not isinstance(raw_symbol, str) or not raw_symbol.strip():
                    raise ValueError("correlation group symbols must be non-empty strings")
                if not isinstance(raw_group, str) or not raw_group.strip():
                    raise ValueError("correlation group names must be non-empty strings")
                symbol = raw_symbol.strip().upper()
                if symbol in normalized_groups:
                    raise ValueError(f"duplicate correlation group symbol: {symbol}")
                normalized_groups[symbol] = raw_group.strip().upper()
        self._operation_lock = threading.RLock()
        self.ledger = ledger
        self.risk = risk_governor
        self.execution = execution
        self.correlation_groups = MappingProxyType(normalized_groups)
        ledger_initial = _decimal(
            self.ledger.snapshot({})["initial_balance"], "ledger initial balance"
        )
        if self.risk.config.initial_balance != ledger_initial:
            raise ValueError("risk config initial_balance must match the accounting ledger")
        if self.risk.config.correlation_limit > 0 and not normalized_groups:
            raise ValueError(
                "correlation_groups are required when correlation_limit is enabled"
            )
        risk_config = self.risk.config
        with self.ledger.atomic_write():
            correlation_policy_event = self.ledger.get_event(
                "correlation-policy-config:v1"
            )
            if risk_config.correlation_limit > 0:
                self.ledger.record_correlation_policy_config(
                    event_id="correlation-policy-config:v1",
                    correlation_limit=risk_config.correlation_limit,
                    groups=normalized_groups,
                )
            elif correlation_policy_event is not None:
                raise ValueError(
                    "durable correlation policy cannot be disabled or changed on restart"
                )
            self.ledger.record_risk_policy_config(
                event_id="risk-policy-config:v1",
                config={
                    "initial_balance": risk_config.initial_balance,
                    "risk_per_trade_pct": risk_config.risk_per_trade_pct,
                    "max_portfolio_stop_risk_pct": risk_config.max_portfolio_stop_risk_pct,
                    "max_daily_loss_pct": risk_config.max_daily_loss_pct,
                    "emergency_drawdown_pct": risk_config.emergency_drawdown_pct,
                    "max_leverage": risk_config.max_leverage,
                    "min_notional": risk_config.min_notional,
                    "max_daily_trades": risk_config.max_daily_trades,
                    "max_same_symbol": risk_config.max_same_symbol,
                    "correlation_limit": risk_config.correlation_limit,
                },
            )
        persisted = self.ledger.latest_risk_state()
        if persisted is not None:
            self.risk.restore_state(persisted)
            self._last_persisted_risk = self._durable_risk_fields(persisted)
        else:
            self._last_persisted_risk = None

    @staticmethod
    def _conservative_count(value: Optional[int], derived: int, field: str) -> int:
        if value is None:
            return derived
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{field} must be a non-negative integer")
        return max(value, derived)

    def _daily_open_count(self, at: Optional[datetime]) -> int:
        current = at or datetime.now(timezone.utc)
        if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("entry timestamp must include an explicit timezone")
        utc_day = current.astimezone(timezone.utc).date().isoformat()
        return sum(
            1 for event in self.ledger.events()
            if event["event_type"] == "POSITION_OPENED"
            and str(event["occurred_at"])[:10] == utc_day
        )

    @staticmethod
    def _durable_risk_fields(state: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            state.get("current_equity"),
            state.get("peak_equity"),
            state.get("daily_start_equity"),
            state.get("utc_day"),
            state.get("last_update_at"),
            state.get("emergency_stop_latched"),
            state.get("daily_loss_paused"),
        )

    def _refresh_risk_state_from_ledger(self) -> None:
        """Synchronize this engine with the latest shared risk snapshot before updates."""
        persisted = self.ledger.latest_risk_state()
        if persisted is None:
            return
        self.risk.restore_state(persisted)
        self._last_persisted_risk = self._durable_risk_fields(persisted)

    def _persist_risk_state_if_changed(self, *, operator_approved: bool = False) -> None:
        state = self.risk.state_dict()
        durable = self._durable_risk_fields(state)
        if durable == self._last_persisted_risk:
            return
        self.ledger.record_risk_state(
            event_id=f"risk-state:{uuid.uuid4().hex}",
            state=state,
            operator_approved=operator_approved,
        )
        self._last_persisted_risk = durable

    @staticmethod
    def _marks_with_book(
        mark_prices: Optional[Mapping[str, Any]],
        book: Optional[OrderBookSnapshot] = None,
    ) -> dict[str, Any]:
        marks = {
            str(symbol).upper(): value
            for symbol, value in (mark_prices or {}).items()
        }
        if book is not None and book.symbol not in marks:
            marks[book.symbol] = book.mark_price
        return marks

    @_engine_serialized
    def mark_to_market(
        self,
        mark_prices: Mapping[str, Any],
        *,
        market_data_fresh: bool,
        at=None,
    ) -> dict[str, Any]:
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        snapshot = self.ledger.snapshot(mark_prices)
        snapshot["market_data_fresh"] = market_data_fresh
        if not market_data_fresh or not snapshot["accounting_complete"]:
            snapshot["risk_status"] = None
            return snapshot
        self._refresh_risk_state_from_ledger()
        status = self.risk.update_equity(snapshot["equity"], at=at)
        self._persist_risk_state_if_changed()
        snapshot["risk_status"] = {
            "current_equity": str(status.current_equity),
            "peak_equity": str(status.peak_equity),
            "daily_start_equity": str(status.daily_start_equity),
            "drawdown_pct": str(status.drawdown_pct),
            "daily_loss_pct": str(status.daily_loss_pct),
            "emergency_stop_latched": status.emergency_stop_latched,
            "daily_loss_paused": status.daily_loss_paused,
            "new_entries_allowed": status.new_entries_allowed,
            "utc_day": status.utc_day,
        }
        return snapshot

    @_engine_serialized
    def reset_emergency_stop(self, *, operator_approved: bool = False) -> dict[str, Any]:
        """Reset a recovered latch through the trusted local approval boundary.

        The boolean approval flag is a caller assertion, not identity proof. This method
        is intentionally not exposed through the read-only operator API.
        """
        previous_state = self.risk.state_dict()
        try:
            self.risk.reset_emergency_stop(operator_approved=operator_approved)
            self._persist_risk_state_if_changed(operator_approved=operator_approved)
        except Exception:
            # Never leave this process trading on an unpersisted latch reset.
            self.risk.restore_state(previous_state)
            raise
        return self.risk.state_dict()

    def _open_position_risks(self, snapshot: Mapping[str, Any]) -> list[OpenPositionRisk]:
        risks: list[OpenPositionRisk] = []
        fee_rate = self.execution.config.taker_fee_rate
        for position in snapshot["open_positions"]:
            stop_price = position.get("stop_price")
            stop_risk = position.get("stop_risk_usdt")
            if stop_price is None or stop_risk is None:
                raise LedgerValidationError(
                    f"Open position {position['position_id']} has no protective stop"
                )
            qty = Decimal(str(position["remaining_qty"]))
            mark_price = position.get("mark_price")
            if mark_price is None:
                raise LedgerValidationError(
                    f"Open position {position['position_id']} has no current mark for leverage accounting"
                )
            current_notional = _decimal(mark_price, "open position mark price") * qty
            remaining_entry_fee = Decimal(str(position["remaining_entry_fee"]))
            estimated_exit_fee = Decimal(str(stop_price)) * qty * fee_rate
            total_risk = Decimal(str(stop_risk)) + remaining_entry_fee + estimated_exit_fee
            risks.append(OpenPositionRisk(position["symbol"], total_risk, current_notional))
        return risks

    @_engine_serialized
    @_ledger_atomic_operation
    def open_position(
        self,
        *,
        event_id: str,
        position_id: str,
        book: OrderBookSnapshot,
        side: str,
        stop_price: Any,
        market_data_fresh: bool,
        mark_prices: Optional[Mapping[str, Any]] = None,
        requested_notional: Any | None = None,
        daily_trade_count: Optional[int] = None,
        same_symbol_open_count: Optional[int] = None,
        correlated_open_count: Optional[int] = None,
        at=None,
    ) -> PaperEngineResult:
        side = str(side).upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")
        book_is_fresh, freshness_reason, _ = self.execution.book_freshness(
            book, now=at
        )
        marks = self._marks_with_book(mark_prices)
        if book_is_fresh:
            marks = self._marks_with_book(marks, book)
        existing_event = self.ledger.get_event(event_id)
        if existing_event is not None:
            payload = existing_event["payload"]
            retry_timestamp_matches = at is None or (
                isinstance(at, datetime)
                and existing_event.get("occurred_at") == at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            )
            recorded_notional = payload.get("requested_notional")
            requested_notional_matches = (
                recorded_notional is None and requested_notional is None
            ) or (
                recorded_notional is not None and requested_notional is not None
                and _decimal(recorded_notional, "recorded requested notional")
                == _decimal(requested_notional, "requested notional")
            )
            same_entry = (
                retry_timestamp_matches
                and existing_event["event_type"] == "POSITION_OPENED"
                and payload.get("position_id") == position_id
                and payload.get("symbol") == book.symbol
                and payload.get("side") == side
                and _decimal(payload.get("stop_price"), "recorded stop price")
                == _decimal(stop_price, "stop_price")
                and requested_notional_matches
            )
            recorded_qty = _decimal(payload.get("qty"), "recorded entry quantity") if same_entry else None
            recorded_executable_qty = _decimal(
                payload.get("executable_qty", payload.get("requested_qty", payload.get("qty"))),
                "recorded executable entry quantity",
            ) if same_entry else None
            recorded_chunks = tuple(
                _decimal(value, "recorded entry execution chunk")
                for value in payload.get("execution_chunks", [recorded_executable_qty])
            ) if same_entry else None
            recorded_order_fills = payload.get("execution_order_fills") if same_entry else None
            recorded_execution_context = (
                payload.get("execution_context_fingerprint") if same_entry else None
            )
            recorded_execution_context_data = (
                payload.get("execution_context") if same_entry else None
            )
            retry_side = "BUY" if side == "LONG" else "SELL"
            retry_fill = (
                self.execution.simulate_market_order(
                    book=book, side=retry_side, quantity=recorded_executable_qty, now=at
                )
                if same_entry else None
            )
            same_execution = bool(
                retry_fill and retry_fill.accepted
                and retry_fill.executable_qty == recorded_executable_qty
                and retry_fill.order_quantities == recorded_chunks
                and (
                    recorded_order_fills is None
                    or _serialize_order_fills(retry_fill.order_fills) == recorded_order_fills
                )
                and (
                    recorded_execution_context is None
                    or recorded_execution_context
                    == _execution_context_fingerprint(
                        self.execution,
                        book.symbol,
                        book if isinstance(recorded_execution_context_data, Mapping)
                        and "market_snapshot" in recorded_execution_context_data else None,
                        model_version=(
                            recorded_execution_context_data.get("model_version")
                            if isinstance(recorded_execution_context_data, Mapping)
                            and recorded_execution_context_data.get("model_version") in ("paper-depth-v1", "paper-depth-v2")
                            else None
                        ),
                        include_model_version=(
                            isinstance(recorded_execution_context_data, Mapping)
                            and "model_version" in recorded_execution_context_data
                        ),
                    )
                )
                and retry_fill.filled_qty == recorded_qty
                and retry_fill.average_price == _decimal(payload.get("entry_price"), "recorded entry price")
                and retry_fill.fee_usdt == _decimal(payload.get("entry_fee"), "recorded entry fee")
            )
            if same_entry and same_execution:
                return PaperEngineResult(
                    True, "ALREADY_RECORDED", position_id=position_id,
                    snapshot=self.ledger.snapshot(marks),
                )
            return PaperEngineResult(
                False, "EVENT_ID_CONFLICT", position_id=position_id,
                snapshot=self.ledger.snapshot(marks),
            )
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        if not market_data_fresh:
            return PaperEngineResult(False, "MARKET_DATA_STALE", position_id=position_id)
        if not book_is_fresh:
            return PaperEngineResult(False, freshness_reason, position_id=position_id)
        rules_error = self.execution.symbol_rules_error(book.symbol, now=at)
        if rules_error:
            return PaperEngineResult(False, rules_error, position_id=position_id)
        stop_price_error = self.execution.price_filter_reason(book.symbol, stop_price)
        if stop_price_error:
            return PaperEngineResult(False, stop_price_error, position_id=position_id)
        before = self.ledger.snapshot(marks)
        if not before["accounting_complete"]:
            return PaperEngineResult(
                False, "ACCOUNT_MARKS_INCOMPLETE", position_id=position_id, snapshot=before
            )

        self._refresh_risk_state_from_ledger()
        self.risk.update_equity(before["equity"], at=at)
        self._persist_risk_state_if_changed()
        try:
            open_risks = self._open_position_risks(before)
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"OPEN_POSITION_RISK_UNAVAILABLE: {exc}",
                position_id=position_id, snapshot=before,
            )

        if self.risk.config.max_daily_trades > 0:
            daily_trade_count = self._conservative_count(
                daily_trade_count, self._daily_open_count(at), "daily_trade_count"
            )
        if self.risk.config.max_same_symbol > 0:
            derived_same_symbol_count = sum(
                1 for position in before["open_positions"]
                if position["symbol"] == book.symbol
            )
            same_symbol_open_count = self._conservative_count(
                same_symbol_open_count, derived_same_symbol_count,
                "same_symbol_open_count",
            )
        if self.risk.config.correlation_limit > 0:
            target_group = self.correlation_groups.get(book.symbol)
            unknown_open_symbols = sorted({
                position["symbol"] for position in before["open_positions"]
                if position["symbol"] not in self.correlation_groups
            })
            if target_group is None or unknown_open_symbols:
                return PaperEngineResult(
                    False, "CORRELATION_GROUP_UNAVAILABLE",
                    position_id=position_id, snapshot=before,
                )
            derived_correlated_count = sum(
                1 for position in before["open_positions"]
                if self.correlation_groups[position["symbol"]] == target_group
            )
            correlated_open_count = self._conservative_count(
                correlated_open_count, derived_correlated_count,
                "correlated_open_count",
            )

        reference_entry = book.asks[0].price if side == "LONG" else book.bids[0].price
        fee_rate = self.execution.config.taker_fee_rate
        decision = self.risk.approve_entry(
            symbol=book.symbol,
            side=side,
            entry_price=reference_entry,
            stop_price=stop_price,
            equity=before["equity"],
            open_positions=open_risks,
            requested_notional=requested_notional,
            estimated_entry_fee_rate=fee_rate,
            estimated_exit_fee_rate=fee_rate,
            daily_trade_count=daily_trade_count,
            same_symbol_open_count=same_symbol_open_count,
            correlated_open_count=correlated_open_count,
            at=at,
        )
        self._persist_risk_state_if_changed()
        if not decision.approved:
            return PaperEngineResult(
                False, decision.reason, position_id=position_id,
                risk_decision=decision, snapshot=before,
            )

        fill_side = "BUY" if side == "LONG" else "SELL"
        fill = self.execution.simulate_market_order(
            book=book, side=fill_side, quantity=decision.quantity, now=at
        )
        if not fill.accepted or fill.filled_qty <= 0 or fill.average_price is None:
            return PaperEngineResult(
                False, fill.reason, position_id=position_id,
                risk_decision=decision, fill=fill, snapshot=before,
            )

        entry = fill.average_price
        stop = _decimal(stop_price, "stop_price")
        if side == "LONG":
            actual_stop_loss = max(Decimal("0"), entry - stop) * fill.filled_qty
        else:
            actual_stop_loss = max(Decimal("0"), stop - entry) * fill.filled_qty
        estimated_exit_fee = stop * fill.filled_qty * fee_rate
        actual_total_risk = actual_stop_loss + fill.fee_usdt + estimated_exit_fee
        tolerance = Decimal("0.00000001")
        if (
            actual_total_risk - decision.per_trade_budget_usdt > tolerance
            or actual_total_risk - decision.portfolio_remaining_risk_usdt > tolerance
        ):
            return PaperEngineResult(
                False, "ACTUAL_FILL_RISK_EXCEEDS_APPROVED_BUDGET",
                position_id=position_id, risk_decision=decision,
                fill=fill, snapshot=before,
            )

        existing_notional = sum(
            (item.notional_usdt for item in open_risks), Decimal("0")
        )
        actual_fill_notional = fill.average_price * fill.filled_qty
        maximum_portfolio_notional = (
            self.risk.current_equity * self.risk.config.max_leverage
        )
        if existing_notional + actual_fill_notional - maximum_portfolio_notional > tolerance:
            return PaperEngineResult(
                False, "ACTUAL_FILL_EXCEEDS_PORTFOLIO_LEVERAGE_CAP",
                position_id=position_id, risk_decision=decision,
                fill=fill, snapshot=before,
            )

        risk_decision_evidence = _risk_decision_evidence(
            self.risk, decision, open_positions=open_risks,
            requested_notional=requested_notional,
            estimated_fee_rate=fee_rate,
            daily_trade_count=daily_trade_count,
            same_symbol_open_count=same_symbol_open_count,
            correlated_open_count=correlated_open_count,
            at=at,
        )
        try:
            self.ledger.record_position_open(
                event_id=event_id,
                position_id=position_id,
                symbol=book.symbol,
                side=side,
                qty=fill.filled_qty,
                entry_price=entry,
                entry_fee=fill.fee_usdt,
                stop_price=stop,
                occurred_at=at.isoformat() if at is not None else None,
                requested_qty=decision.quantity,
                executable_qty=fill.executable_qty if fill.executable_qty is not None else decision.quantity,
                execution_chunks=fill.order_quantities or (
                    fill.executable_qty if fill.executable_qty is not None else decision.quantity,
                ),
                execution_order_fills=_serialize_order_fills(fill.order_fills),
                execution_context=_execution_context_snapshot(
                    self.execution, book.symbol, book
                ),
                execution_context_fingerprint=_execution_context_fingerprint(
                    self.execution, book.symbol, book
                ),
                requested_notional=requested_notional,
                risk_decision_context=risk_decision_evidence,
            )
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"LEDGER_REJECTED: {exc}",
                position_id=position_id, risk_decision=decision,
                fill=fill, snapshot=before,
            )

        after = self.ledger.snapshot(marks)
        if after["accounting_complete"]:
            self._refresh_risk_state_from_ledger()
            self.risk.update_equity(after["equity"], at=at)
            self._persist_risk_state_if_changed()
        return PaperEngineResult(
            True, fill.status, position_id=position_id,
            risk_decision=decision, fill=fill, snapshot=after,
        )

    @_engine_serialized
    @_ledger_atomic_operation
    def close_position(
        self,
        *,
        event_id: str,
        position_id: str,
        book: OrderBookSnapshot,
        mark_prices: Optional[Mapping[str, Any]] = None,
        quantity: Any | None = None,
        at=None,
    ) -> PaperEngineResult:
        book_is_fresh, freshness_reason, _ = self.execution.book_freshness(
            book, now=at
        )
        marks = self._marks_with_book(mark_prices)
        if book_is_fresh:
            marks = self._marks_with_book(marks, book)
        existing_event = self.ledger.get_event(event_id)
        if existing_event is not None:
            payload = existing_event["payload"]
            retry_timestamp_matches = at is None or (
                isinstance(at, datetime)
                and existing_event.get("occurred_at") == at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            )
            same_close = (
                retry_timestamp_matches
                and existing_event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
                and payload.get("position_id") == position_id
            )
            recorded_qty = _decimal(payload.get("qty"), "recorded close quantity") if same_close else None
            recorded_requested_qty = _decimal(
                payload.get("requested_qty", payload.get("qty")), "recorded requested close quantity"
            ) if same_close else None
            recorded_executable_qty = _decimal(
                payload.get("executable_qty", payload.get("requested_qty", payload.get("qty"))),
                "recorded executable close quantity",
            ) if same_close else None
            recorded_chunks = tuple(
                _decimal(value, "recorded close execution chunk")
                for value in payload.get("execution_chunks", [recorded_executable_qty])
            ) if same_close else None
            recorded_order_fills = payload.get("execution_order_fills") if same_close else None
            recorded_execution_context = (
                payload.get("execution_context_fingerprint") if same_close else None
            )
            recorded_execution_context_data = (
                payload.get("execution_context") if same_close else None
            )
            same_quantity = (
                payload.get("close_all", False) == (quantity is None)
                and (quantity is None or _decimal(quantity, "close quantity") == recorded_requested_qty)
            )
            opening = next(
                (
                    event["payload"] for event in self.ledger.events()
                    if event["event_type"] == "POSITION_OPENED"
                    and event["payload"].get("position_id") == position_id
                ),
                None,
            ) if same_close else None
            retry_side = (
                "SELL" if opening and opening.get("side") == "LONG" else "BUY"
            )
            retry_fill = (
                self.execution.simulate_market_order(
                    book=book, side=retry_side, quantity=recorded_executable_qty, now=at
                )
                if same_close and opening and opening.get("symbol") == book.symbol
                else None
            )
            same_execution = bool(
                retry_fill and retry_fill.accepted
                and retry_fill.executable_qty == recorded_executable_qty
                and retry_fill.order_quantities == recorded_chunks
                and (
                    recorded_order_fills is None
                    or _serialize_order_fills(retry_fill.order_fills) == recorded_order_fills
                )
                and (
                    recorded_execution_context is None
                    or recorded_execution_context
                    == _execution_context_fingerprint(
                        self.execution,
                        book.symbol,
                        book if isinstance(recorded_execution_context_data, Mapping)
                        and "market_snapshot" in recorded_execution_context_data else None,
                        model_version=(
                            recorded_execution_context_data.get("model_version")
                            if isinstance(recorded_execution_context_data, Mapping)
                            and recorded_execution_context_data.get("model_version") in ("paper-depth-v1", "paper-depth-v2")
                            else None
                        ),
                        include_model_version=(
                            isinstance(recorded_execution_context_data, Mapping)
                            and "model_version" in recorded_execution_context_data
                        ),
                    )
                )
                and retry_fill.filled_qty == recorded_qty
                and retry_fill.average_price == _decimal(payload.get("exit_price"), "recorded exit price")
                and retry_fill.fee_usdt == _decimal(payload.get("exit_fee"), "recorded exit fee")
            )
            if same_close and same_quantity and same_execution:
                return PaperEngineResult(
                    True, "ALREADY_RECORDED", position_id=position_id,
                    snapshot=self.ledger.snapshot(marks),
                )
            return PaperEngineResult(
                False, "EVENT_ID_CONFLICT", position_id=position_id,
                snapshot=self.ledger.snapshot(marks),
            )
        before = self.ledger.snapshot(marks)
        position = next(
            (p for p in before["open_positions"] if p["position_id"] == position_id),
            None,
        )
        if position is None:
            return PaperEngineResult(
                False, "POSITION_NOT_OPEN", position_id=position_id, snapshot=before
            )
        if book.symbol != position["symbol"]:
            return PaperEngineResult(
                False, "ORDER_BOOK_SYMBOL_MISMATCH",
                position_id=position_id, snapshot=before,
            )
        if not book_is_fresh:
            return PaperEngineResult(
                False, freshness_reason, position_id=position_id, snapshot=before
            )
        remaining = _decimal(position["remaining_qty"], "remaining_qty")
        requested = remaining if quantity is None else _decimal(quantity, "close quantity")
        if requested <= 0 or requested > remaining:
            return PaperEngineResult(
                False, "INVALID_CLOSE_QUANTITY", position_id=position_id, snapshot=before
            )

        fill_side = "SELL" if position["side"] == "LONG" else "BUY"
        fill = self.execution.simulate_market_order(
            book=book, side=fill_side, quantity=requested, now=at
        )
        if not fill.accepted or fill.filled_qty <= 0 or fill.average_price is None:
            return PaperEngineResult(
                False,
                fill.reason,
                position_id=position_id,
                fill=fill,
                snapshot=before,
                operator_action_required=fill.reason in {
                    "BELOW_MINIMUM_QUANTITY",
                    "BELOW_MINIMUM_NOTIONAL",
                    "ABOVE_MAXIMUM_QUANTITY",
                    "MARKET_FILTERS_INCOMPATIBLE",
                    "SYMBOL_RULES_UNAVAILABLE",
                    "SYMBOL_RULES_TIMESTAMP_MISSING",
                    "SYMBOL_RULES_TIMESTAMP_IN_FUTURE",
                },
            )
        try:
            self.ledger.record_position_close(
                event_id=event_id,
                position_id=position_id,
                qty=fill.filled_qty,
                exit_price=fill.average_price,
                exit_fee=fill.fee_usdt,
                occurred_at=at.isoformat() if at is not None else None,
                requested_qty=requested,
                executable_qty=fill.executable_qty if fill.executable_qty is not None else requested,
                execution_chunks=fill.order_quantities or (
                    fill.executable_qty if fill.executable_qty is not None else requested,
                ),
                execution_order_fills=_serialize_order_fills(fill.order_fills),
                execution_context=_execution_context_snapshot(
                    self.execution, book.symbol, book
                ),
                execution_context_fingerprint=_execution_context_fingerprint(
                    self.execution, book.symbol, book
                ),
                close_all=quantity is None,
            )
        except LedgerValidationError as exc:
            return PaperEngineResult(
                False, f"LEDGER_REJECTED: {exc}",
                position_id=position_id, fill=fill, snapshot=before,
            )

        after = self.ledger.snapshot(marks)
        if after["accounting_complete"]:
            self._refresh_risk_state_from_ledger()
            self.risk.update_equity(after["equity"], at=at)
            self._persist_risk_state_if_changed()
        return PaperEngineResult(
            True, fill.status, position_id=position_id, fill=fill, snapshot=after
        )

    @_engine_serialized
    def execution_health(
        self,
        mark_prices: Optional[Mapping[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Summarize closeability, chunk plans, and operator blockers for persisted positions."""
        snapshot = self.ledger.snapshot(mark_prices or {})
        positions: list[dict[str, Any]] = []
        manual_blockers = {
            "BELOW_MINIMUM_QUANTITY",
            "BELOW_MINIMUM_NOTIONAL",
            "ABOVE_MAXIMUM_QUANTITY",
            "MARKET_FILTERS_INCOMPATIBLE",
        }
        for position in snapshot["open_positions"]:
            symbol = position["symbol"]
            remaining = _decimal(position["remaining_qty"], "remaining quantity")
            mark_value = position.get("mark_price")
            mark = None if mark_value is None else _decimal(mark_value, "position mark")
            rule_status = self.execution.symbol_rules_status(symbol, now)
            rules = self.execution.symbol_rules.get(symbol)
            closeable: Optional[Decimal] = None
            residual: Optional[Decimal] = None
            suggested_chunks: Optional[list[str]] = None
            block_reason = rule_status["reason"]
            operator_action = False
            notional_check_available = mark is not None

            if rules is not None and rule_status["fresh"]:
                if self.execution.config.allow_order_chunking:
                    closeable, chunks, plan_reason = rules.plan_market_orders(remaining, mark)
                    suggested_chunks = [_fmt(chunk) for chunk in chunks]
                    residual = remaining - closeable
                    if closeable <= 0:
                        block_reason = plan_reason or "NO_VALID_MARKET_ORDER_PLAN"
                        operator_action = block_reason in manual_blockers
                    elif residual > 0:
                        _, _, residual_reason = rules.plan_market_orders(residual, mark)
                        block_reason = f"RESIDUAL_{residual_reason}" if residual_reason else (
                            plan_reason or "RESIDUAL_REMAINS"
                        )
                        operator_action = residual_reason in manual_blockers
                    else:
                        block_reason = (
                            "NOTIONAL_ASSESSMENT_REQUIRES_MARK"
                            if mark is None and rules.min_notional > 0
                            else None
                        )
                else:
                    closeable, quantity_error = rules.executable_market_quantity(
                        remaining, mark
                    )
                    if quantity_error:
                        closeable = Decimal("0")
                        residual = remaining
                        block_reason = quantity_error
                        operator_action = quantity_error in manual_blockers
                    else:
                        residual = remaining - closeable
                        block_reason = None
                        if residual > 0:
                            _, residual_error = rules.executable_market_quantity(residual, mark)
                            if residual_error:
                                block_reason = f"RESIDUAL_{residual_error}"
                                operator_action = residual_error in manual_blockers
                        suggested_chunks = [_fmt(closeable)] if closeable > 0 else []

                if mark is None and rules.min_notional > 0 and block_reason is None:
                    block_reason = "NOTIONAL_ASSESSMENT_REQUIRES_MARK"
            elif self.execution.config.require_symbol_rules:
                operator_action = rule_status["reason"] in {
                    "SYMBOL_RULES_UNAVAILABLE",
                    "SYMBOL_RULES_TIMESTAMP_MISSING",
                    "SYMBOL_RULES_TIMESTAMP_IN_FUTURE",
                }

            positions.append({
                "position_id": position["position_id"],
                "symbol": symbol,
                "remaining_qty": _fmt(remaining),
                "mark_price": None if mark is None else _fmt(mark),
                "stop_reason": position.get("stop_reason"),
                "symbol_rules": rule_status,
                "chunking_enabled": self.execution.config.allow_order_chunking,
                "suggested_close_chunks": suggested_chunks,
                "executable_close_qty": None if closeable is None else _fmt(closeable),
                "residual_qty": None if residual is None else _fmt(residual),
                "notional_check_available": notional_check_available,
                "operator_action_required": operator_action,
                "close_block_reason": block_reason,
            })

        return {
            "open_position_count": len(positions),
            "operator_action_count": sum(
                1 for position in positions if position["operator_action_required"]
            ),
            "allow_order_chunking": self.execution.config.allow_order_chunking,
            "positions": positions,
        }

    @_engine_serialized
    def update_stop(
        self,
        *,
        event_id: str,
        position_id: str,
        new_stop_price: Any,
        reason: str,
        at=None,
    ) -> bool:
        snapshot = self.ledger.snapshot({})
        position = next(
            (item for item in snapshot["open_positions"]
             if item["position_id"] == position_id),
            None,
        )
        if position is not None:
            rules_error = self.execution.symbol_rules_error(position["symbol"], now=at)
            if rules_error:
                raise LedgerValidationError(rules_error)
            price_error = self.execution.price_filter_reason(
                position["symbol"], new_stop_price
            )
            if price_error:
                raise LedgerValidationError(price_error)
        return self.ledger.record_position_stop_update(
            event_id=event_id,
            position_id=position_id,
            new_stop_price=new_stop_price,
            reason=reason,
            occurred_at=at.isoformat() if at is not None else None,
        )

    @_engine_serialized
    def stage_funding_history(
        self,
        *,
        market_data: Any,
        symbol: str,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Stage validated exchange funding observations without booking cash flow.

        Overlapping polling windows are safe: deterministic source event IDs make
        already-staged observations idempotent. If interrupted mid-batch, retrying
        the same window completes the remaining observations without duplication.
        """
        if not isinstance(symbol, str) or not symbol.strip():
            raise LedgerValidationError("funding history symbol must be non-empty")
        normalized_symbol = symbol.strip().upper()
        events = market_data.get_funding_history(
            normalized_symbol,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            limit=limit,
        )
        if not isinstance(events, list):
            raise LedgerValidationError("funding history adapter must return a list")
        staged = 0
        duplicates = 0
        event_ids: list[str] = []
        for event in events:
            if not isinstance(event, Mapping):
                raise LedgerValidationError("funding history event must be a mapping")
            if event.get("symbol") != normalized_symbol:
                raise LedgerValidationError("funding history event symbol does not match request")
            event_id = event.get("event_id")
            if not isinstance(event_id, str) or not event_id.strip():
                raise LedgerValidationError("funding history event_id must be non-empty")
            inserted = self.ledger.record_funding_observation(
                event_id=event_id,
                symbol=normalized_symbol,
                funding_time_ms=event.get("funding_time_ms"),
                funding_rate=event.get("funding_rate"),
                mark_price=event.get("funding_mark_price"),
                rate_type=event.get("rate_type"),
            )
            staged += int(inserted)
            duplicates += int(not inserted)
            event_ids.append(event_id)
        return {
            "symbol": normalized_symbol,
            "observed_count": len(events),
            "staged_count": staged,
            "duplicate_count": duplicates,
            "event_ids": event_ids,
            "accounting_changed": False,
        }

    @_engine_serialized
    def apply_funding_observation(
        self,
        *,
        event_id: str,
        source_event_id: str,
        position_id: str,
        mark_prices: Optional[Mapping[str, Any]] = None,
        at=None,
    ) -> bool:
        """Explicitly apply a staged funding observation to one position."""
        applied = self.ledger.apply_funding_observation(
            event_id=event_id,
            source_event_id=source_event_id,
            position_id=position_id,
        )
        if applied and mark_prices is not None:
            self.mark_to_market(mark_prices, market_data_fresh=True, at=at)
        return applied

    @_engine_serialized
    def apply_funding(
        self,
        *,
        event_id: str,
        amount: Any,
        position_id: Optional[str] = None,
        mark_prices: Optional[Mapping[str, Any]] = None,
        settlement_details: Optional[Mapping[str, Any]] = None,
        at=None,
    ) -> bool:
        applied = self.ledger.record_funding(
            event_id=event_id,
            amount=amount,
            position_id=position_id,
            occurred_at=at.isoformat() if at is not None else None,
            settlement_details=settlement_details,
        )
        if applied and mark_prices is not None:
            self.mark_to_market(mark_prices, market_data_fresh=True, at=at)
        return applied

    @_engine_serialized
    @_ledger_atomic_operation
    def process_protective_stops(
        self,
        *,
        mark_prices: Mapping[str, Any],
        books_by_symbol: Mapping[str, OrderBookSnapshot],
        market_data_fresh: bool,
        at=None,
        symbols: Optional[set[str]] = None,
    ) -> list[PaperEngineResult]:
        if not isinstance(market_data_fresh, bool):
            raise ValueError("market_data_fresh must be a boolean")
        selected_symbols = (
            {str(symbol).upper() for symbol in symbols} if symbols is not None else None
        )
        marks = self._marks_with_book(mark_prices)
        books = {str(symbol).upper(): book for symbol, book in books_by_symbol.items()}
        if market_data_fresh:
            self.mark_to_market(marks, market_data_fresh=True, at=at)
        snapshot = self.ledger.snapshot(marks)
        last_close_sequence: dict[str, int] = {}
        for event in self.ledger.events():
            if event["event_type"] in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED"):
                position_id = event["payload"].get("position_id")
                if isinstance(position_id, str):
                    last_close_sequence[position_id] = event["sequence"]
        positions = sorted(
            snapshot["open_positions"],
            key=lambda position: (
                last_close_sequence.get(position["position_id"], 0),
                position["position_id"],
            ),
        )
        results: list[PaperEngineResult] = []
        used_book_symbols: set[str] = set()
        for position in positions:
            symbol = position["symbol"]
            if selected_symbols is not None and symbol not in selected_symbols:
                continue
            stop_raw = position.get("stop_price")
            mark_raw = marks.get(symbol)
            stop_latched = position.get("stop_reason") == "PROTECTIVE_STOP_TRIGGERED"
            # A previously triggered exit no longer depends on the mark feed:
            # a fresh executable book is sufficient to continue closing it.
            if not market_data_fresh and not stop_latched:
                continue
            if stop_raw is None:
                results.append(PaperEngineResult(
                    False, "MISSING_PROTECTIVE_STOP", position_id=position["position_id"]
                ))
                continue
            if mark_raw is None and not stop_latched:
                results.append(PaperEngineResult(
                    False, "MISSING_MARK_PRICE", position_id=position["position_id"]
                ))
                continue
            stop = _decimal(stop_raw, "stop_price")
            mark = _decimal(mark_raw, "mark_price") if mark_raw is not None else None
            triggered = stop_latched or (
                (position["side"] == "LONG" and mark <= stop)
                or (position["side"] == "SHORT" and mark >= stop)
            )
            if not triggered:
                continue
            if not stop_latched:
                self.ledger.record_position_stop_update(
                    event_id=f"protective-stop-trigger:{position['position_id']}",
                    position_id=position["position_id"],
                    new_stop_price=stop,
                    reason="PROTECTIVE_STOP_TRIGGERED",
                    occurred_at=at.isoformat() if at is not None else None,
                )
            book = books.get(symbol)
            if book is None:
                results.append(PaperEngineResult(
                    False, "MISSING_EXIT_ORDER_BOOK", position_id=position["position_id"]
                ))
                continue
            if book.symbol != symbol:
                results.append(PaperEngineResult(
                    False, "ORDER_BOOK_SYMBOL_MISMATCH", position_id=position["position_id"]
                ))
                continue
            if symbol in used_book_symbols:
                results.append(PaperEngineResult(
                    False, "SHARED_BOOK_DEPTH_ALREADY_ALLOCATED",
                    position_id=position["position_id"],
                ))
                continue
            close_result = self.close_position(
                event_id=(
                    f"protective-stop-close:{position['position_id']}:"
                    f"{_execution_market_snapshot_id(book)}"
                ),
                position_id=position["position_id"],
                book=book,
                mark_prices=mark_prices,
                quantity=None,
                at=at,
            )
            results.append(close_result)
            if close_result.accepted or (
                close_result.reason.startswith("LEDGER_REJECTED:")
                and "execution context was already used" in close_result.reason
            ):
                used_book_symbols.add(symbol)
        return results
