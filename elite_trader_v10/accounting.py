"""Append-only, hash-chained paper-accounting ledger for Elite Trader v10.

Money is represented with Decimal values. Events are immutable; mutable SQL tables
are projections that are checked against the event stream during integrity audits.
This module is deliberately independent of the v9.1 portfolio implementation.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import json
import sqlite3
import threading
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any, Mapping, Optional
from .risk import OpenPositionRisk, RiskConfig, RiskGovernor


_ZERO_HASH = "0" * 64
_SCHEMA_VERSION = "2"


class LedgerError(RuntimeError):
    """Base exception for accounting-ledger failures."""


class LedgerIntegrityError(LedgerError):
    """Raised when the event chain or a materialized projection is inconsistent."""


class LedgerValidationError(LedgerError):
    """Raised when an event would create invalid accounting state."""


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LedgerValidationError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise LedgerValidationError(f"{field} must be finite")
    return result


def _fmt(value: Decimal) -> str:
    return format(value, "f")

def _validate_risk_state_transition(
    previous: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    error_type: type[Exception],
    operator_approved: bool = False,
    same_timestamp: bool = False,
) -> None:
    """Enforce durable risk monotonicity across independent engine instances."""
    previous_current = _decimal(previous.get("current_equity"), "previous risk current_equity")
    incoming_current = _decimal(incoming.get("current_equity"), "risk current_equity")
    previous_peak = _decimal(previous.get("peak_equity"), "previous risk peak_equity")
    incoming_peak = _decimal(incoming.get("peak_equity"), "risk peak_equity")
    previous_daily = _decimal(previous.get("daily_start_equity"), "previous risk daily_start_equity")
    incoming_daily = _decimal(incoming.get("daily_start_equity"), "risk daily_start_equity")

    if incoming_peak < previous_peak:
        raise error_type("risk-state lifetime peak equity cannot decrease")
    if previous.get("emergency_stop_latched") is True and incoming.get(
        "emergency_stop_latched"
    ) is not True and not operator_approved:
        raise error_type("risk-state emergency stop cannot be cleared without operator approval")

    previous_day_raw = previous.get("utc_day")
    incoming_day_raw = incoming.get("utc_day")
    if previous_day_raw is not None and incoming_day_raw is None:
        raise error_type("risk-state UTC day cannot become unknown after being established")
    if previous_day_raw is not None and incoming_day_raw is not None:
        try:
            previous_day = date.fromisoformat(str(previous_day_raw))
            incoming_day = date.fromisoformat(str(incoming_day_raw))
        except ValueError as exc:
            raise error_type("risk-state UTC day transition is invalid") from exc
        if incoming_day < previous_day:
            raise error_type("risk-state UTC day cannot move backwards")
        if incoming_day == previous_day:
            if incoming_daily != previous_daily:
                raise error_type("risk-state daily baseline cannot change within a UTC day")
            if previous.get("daily_loss_paused") is True and incoming.get(
                "daily_loss_paused"
            ) is not True:
                raise error_type("risk-state daily-loss pause cannot clear within a UTC day")
        elif incoming_current > 0:
            if incoming_daily != incoming_current or incoming.get("daily_loss_paused") is not False:
                raise error_type("new UTC day with positive equity must reset the daily baseline and pause")
        else:
            if incoming_daily != previous_daily or incoming.get("daily_loss_paused") is not True:
                raise error_type("new UTC day with non-positive equity must retain baseline and pause entries")

    if same_timestamp:
        if incoming_current > previous_current:
            raise error_type("same-timestamp risk-state equity cannot improve")
        if incoming_peak != previous_peak:
            raise error_type("same-timestamp risk-state peak equity cannot change")
        if incoming_day_raw != previous_day_raw:
            raise error_type("same-timestamp risk-state UTC day cannot change")

def _normalize_settled_funding_details(
    value: Any,
    *,
    expected_signed_qty: Decimal,
    expected_cash_flow: Decimal,
    error_type: type[Exception] = LedgerValidationError,
) -> dict[str, str]:
    """Validate immutable exchange settlement metadata against ledger exposure."""
    fields = {"funding_rate", "mark_price", "rate_type", "signed_position_qty", "cash_flow"}
    if not isinstance(value, Mapping) or set(value.keys()) != fields:
        raise error_type("settlement_details has unknown or missing fields")
    try:
        rate = _decimal(value.get("funding_rate"), "settled funding rate")
        mark = _decimal(value.get("mark_price"), "funding event mark price")
        signed_qty = _decimal(value.get("signed_position_qty"), "funding signed position quantity")
        cash_flow = _decimal(value.get("cash_flow"), "settled funding cash flow")
    except LedgerValidationError as exc:
        raise error_type("settlement_details contains invalid decimal metadata") from exc
    rate_type = value.get("rate_type")
    if rate_type not in ("Regular", "Special"):
        raise error_type("settlement_details rate_type must be Regular or Special")
    if mark <= 0 or signed_qty == 0:
        raise error_type("settlement_details mark price and signed quantity must be valid")
    if signed_qty != expected_signed_qty:
        raise error_type("settlement_details quantity does not match ledger exposure at settlement")
    calculated = -(signed_qty * mark * rate)
    if cash_flow != calculated or cash_flow != expected_cash_flow:
        raise error_type("settlement_details cash flow does not reconcile with rate, mark, quantity, and amount")
    return {
        "funding_rate": _fmt(rate),
        "mark_price": _fmt(mark),
        "rate_type": rate_type,
        "signed_position_qty": _fmt(signed_qty),
        "cash_flow": _fmt(cash_flow),
    }




def _normalize_execution_chunks(
    value: Any,
    executable_qty: Decimal,
    error_type: type[Exception] = LedgerValidationError,
) -> tuple[Decimal, ...]:
    if value is None:
        raw_chunks = (executable_qty,)
    else:
        if isinstance(value, (str, bytes)):
            raise error_type("execution_chunks must be a non-empty sequence of quantities")
        try:
            raw_chunks = tuple(value)
        except TypeError as exc:
            raise error_type("execution_chunks must be a non-empty sequence of quantities") from exc
    if not raw_chunks:
        raise error_type("execution_chunks must be non-empty")
    try:
        chunks = tuple(_decimal(item, "execution chunk quantity") for item in raw_chunks)
    except LedgerValidationError as exc:
        raise error_type("execution_chunks contains an invalid quantity") from exc
    if any(chunk <= 0 for chunk in chunks) or sum(chunks, Decimal("0")) != executable_qty:
        raise error_type("execution_chunks must be positive and sum to executable_qty")
    return chunks


def _normalize_execution_order_fills(
    value: Any,
    execution_chunks: tuple[Decimal, ...],
    aggregate_qty: Decimal,
    aggregate_price: Decimal,
    aggregate_fee: Decimal,
    error_type: type[Exception] = LedgerValidationError,
) -> Optional[list[dict[str, Any]]]:
    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        raise error_type("execution_order_fills must be a sequence of order-fill records")
    try:
        records = tuple(value)
    except TypeError as exc:
        raise error_type("execution_order_fills must be a sequence of order-fill records") from exc
    if len(records) != len(execution_chunks):
        raise error_type("execution_order_fills count must match execution_chunks")

    normalized: list[dict[str, Any]] = []
    total_filled = Decimal("0")
    total_notional = Decimal("0")
    total_fee = Decimal("0")

    def close_enough(left: Decimal, right: Decimal) -> bool:
        tolerance = max(
            Decimal("1e-18"),
            max(abs(left), abs(right)) * Decimal("1e-18"),
        )
        return abs(left - right) <= tolerance

    allowed_order_fields = {
        "requested_qty", "filled_qty", "unfilled_qty", "average_price",
        "notional_usdt", "fee_usdt", "status", "fills",
    }
    for index, (record, expected_requested) in enumerate(zip(records, execution_chunks)):
        if not isinstance(record, Mapping):
            raise error_type("execution_order_fills entries must be mappings")
        if set(record.keys()) != allowed_order_fields:
            raise error_type("execution_order_fills entries contain unknown or missing fields")
        try:
            requested = _decimal(record.get("requested_qty"), "order requested_qty")
            filled = _decimal(record.get("filled_qty"), "order filled_qty")
            unfilled = _decimal(record.get("unfilled_qty"), "order unfilled_qty")
            notional = _decimal(record.get("notional_usdt"), "order notional_usdt")
            fee = _decimal(record.get("fee_usdt"), "order fee_usdt")
        except LedgerValidationError as exc:
            raise error_type(f"execution_order_fills entry {index} has invalid quantities") from exc

        if requested != expected_requested:
            raise error_type("execution_order_fills requested quantities must match execution_chunks")
        if requested <= 0 or filled < 0 or unfilled < 0 or filled + unfilled != requested:
            raise error_type("execution_order_fills quantities do not reconcile")
        if notional < 0 or fee < 0:
            raise error_type("execution_order_fills notional and fee must be non-negative")

        raw_fills = record.get("fills")
        if isinstance(raw_fills, (str, bytes)) or not isinstance(raw_fills, (list, tuple)):
            raise error_type("execution_order_fills fills must be a sequence")
        fills: list[dict[str, str]] = []
        slice_qty = Decimal("0")
        slice_notional = Decimal("0")
        for fill_slice in raw_fills:
            if not isinstance(fill_slice, Mapping):
                raise error_type("execution_order_fills fill slices must be mappings")
            if set(fill_slice.keys()) != {"price", "quantity"}:
                raise error_type("execution_order_fills fill slices contain unknown or missing fields")
            try:
                slice_price = _decimal(fill_slice.get("price"), "order fill price")
                slice_quantity = _decimal(fill_slice.get("quantity"), "order fill quantity")
            except LedgerValidationError as exc:
                raise error_type(f"execution_order_fills entry {index} has invalid fill slices") from exc
            if slice_price <= 0 or slice_quantity <= 0:
                raise error_type("execution_order_fills fill prices and quantities must be positive")
            fills.append({
                "price": _fmt(slice_price),
                "quantity": _fmt(slice_quantity),
            })
            slice_qty += slice_quantity
            slice_notional += slice_price * slice_quantity

        if slice_qty != filled or not close_enough(slice_notional, notional):
            raise error_type("execution_order_fills slices do not reconcile with order totals")

        raw_average = record.get("average_price")
        if filled > 0:
            try:
                average = _decimal(raw_average, "order average_price")
            except LedgerValidationError as exc:
                raise error_type(f"execution_order_fills entry {index} is missing average_price") from exc
            if average <= 0 or not close_enough(average * filled, notional):
                raise error_type("execution_order_fills average price does not reconcile")
            expected_status = "FILLED" if unfilled == 0 else "PARTIAL"
            average_value: Optional[str] = _fmt(average)
        else:
            if raw_average is not None or notional != 0 or fee != 0 or fills:
                raise error_type("unfilled order chunks cannot contain price, notional, fee, or fills")
            expected_status = "UNFILLED"
            average_value = None

        if record.get("status") != expected_status:
            raise error_type("execution_order_fills status does not match filled quantities")

        normalized.append({
            "requested_qty": _fmt(requested),
            "filled_qty": _fmt(filled),
            "unfilled_qty": _fmt(unfilled),
            "average_price": average_value,
            "notional_usdt": _fmt(notional),
            "fee_usdt": _fmt(fee),
            "status": expected_status,
            "fills": fills,
        })
        total_filled += filled
        total_notional += notional
        total_fee += fee

    if total_filled != aggregate_qty or total_fee != aggregate_fee:
        raise error_type("execution_order_fills do not reconcile with aggregate quantity and fee")
    if not close_enough(total_notional, aggregate_qty * aggregate_price):
        raise error_type("execution_order_fills notional does not reconcile with aggregate price")
    if total_notional > 0:
        effective_fee_rate = aggregate_fee / total_notional
        for order in normalized:
            order_notional = Decimal(order["notional_usdt"])
            order_fee = Decimal(order["fee_usdt"])
            if not close_enough(order_fee, order_notional * effective_fee_rate):
                raise error_type("execution_order_fills fees do not follow a consistent fee rate")
    return normalized


def _normalize_execution_market_snapshot(
    value: Any,
    error_type: type[Exception] = LedgerValidationError,
    expected_symbol: Optional[str] = None,
) -> dict[str, Any]:
    legacy_fields = {"symbol", "captured_at", "mark_price", "bids", "asks"}
    fields_with_mark_time = legacy_fields | {"mark_price_at"}
    if (
        not isinstance(value, Mapping)
        or set(value.keys()) not in (legacy_fields, fields_with_mark_time)
    ):
        raise error_type("execution market snapshot has unknown or missing fields")
    symbol = value.get("symbol")
    if (
        not isinstance(symbol, str) or not symbol.strip()
        or symbol != symbol.strip().upper()
        or (expected_symbol is not None and symbol != expected_symbol.strip().upper())
    ):
        raise error_type("execution market snapshot symbol is invalid or mismatched")
    try:
        captured_at = _utc_iso(value.get("captured_at"))
        mark_price = _decimal(value.get("mark_price"), "execution market mark price")
    except LedgerValidationError as exc:
        raise error_type("execution market snapshot timestamp or mark is invalid") from exc
    if mark_price <= 0:
        raise error_type("execution market snapshot mark price must be positive")
    mark_price_at = None
    if "mark_price_at" in value:
        try:
            mark_price_at = _utc_iso(value.get("mark_price_at"))
            captured_dt = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            mark_dt = datetime.fromisoformat(mark_price_at.replace("Z", "+00:00"))
        except (LedgerValidationError, TypeError, ValueError) as exc:
            raise error_type("execution market snapshot mark timestamp is invalid") from exc
        if abs((mark_dt - captured_dt).total_seconds() * 1000) > 2000:
            raise error_type("execution market snapshot mark/book timestamp skew is too large")
    normalized_levels: dict[str, list[dict[str, str]]] = {}
    for side in ("bids", "asks"):
        raw_levels = value.get(side)
        if not isinstance(raw_levels, (list, tuple)) or not 1 <= len(raw_levels) <= 1000:
            raise error_type(f"execution market snapshot {side} must contain 1 to 1000 levels")
        levels: list[dict[str, str]] = []
        previous_price: Optional[Decimal] = None
        for item in raw_levels:
            if not isinstance(item, Mapping) or set(item.keys()) != {"price", "quantity"}:
                raise error_type("execution market snapshot level schema is invalid")
            try:
                price = _decimal(item.get("price"), "execution market level price")
                quantity = _decimal(item.get("quantity"), "execution market level quantity")
            except LedgerValidationError as exc:
                raise error_type("execution market snapshot contains invalid levels") from exc
            if price <= 0 or quantity <= 0:
                raise error_type("execution market snapshot levels must be positive")
            if previous_price is not None:
                if (side == "bids" and price >= previous_price) or (
                    side == "asks" and price <= previous_price
                ):
                    raise error_type(
                        f"execution market snapshot {side} must be strictly price-sorted"
                    )
            previous_price = price
            levels.append({"price": _fmt(price), "quantity": _fmt(quantity)})
        normalized_levels[side] = levels
    if Decimal(normalized_levels["bids"][0]["price"]) >= Decimal(
        normalized_levels["asks"][0]["price"]
    ):
        raise error_type("execution market snapshot best bid must be below best ask")
    normalized = {
        "symbol": symbol,
        "captured_at": captured_at,
        "mark_price": _fmt(mark_price),
        "bids": normalized_levels["bids"],
        "asks": normalized_levels["asks"],
    }
    if mark_price_at is not None:
        normalized["mark_price_at"] = mark_price_at
    return normalized


def _normalize_execution_context(
    value: Any,
    error_type: type[Exception] = LedgerValidationError,
    expected_symbol: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if value is None:
        return None
    context_fields = set(value.keys()) if isinstance(value, Mapping) else set()
    if context_fields not in (
        {"config", "symbol_rules"},
        {"model_version", "config", "symbol_rules"},
        {"config", "symbol_rules", "market_snapshot"},
        {"model_version", "config", "symbol_rules", "market_snapshot"},
    ):
        raise error_type(
            "execution_context must contain config and symbol_rules and optional model_version"
        )
    if "model_version" in value and (
        not isinstance(value["model_version"], str) or not value["model_version"].strip()
    ):
        raise error_type("execution_context model_version must be a non-empty string")

    config_fields = {
        "taker_fee_rate", "max_spread_bps", "max_slippage_bps",
        "max_book_age_ms", "assumed_latency_ms", "depth_participation_rate",
        "require_symbol_rules", "allow_order_chunking",
        "max_symbol_rules_age_seconds",
    }
    config = value.get("config")
    if not isinstance(config, Mapping) or set(config.keys()) != config_fields:
        raise error_type("execution_context config has unknown or missing fields")

    decimal_config: dict[str, Decimal] = {}
    for field in (
        "taker_fee_rate", "max_spread_bps", "max_slippage_bps",
        "depth_participation_rate", "max_symbol_rules_age_seconds",
    ):
        raw = config.get(field)
        if not isinstance(raw, str):
            raise error_type(f"execution_context config {field} must be a decimal string")
        try:
            decimal_config[field] = _decimal(raw, f"execution_context {field}")
        except LedgerValidationError as exc:
            raise error_type(f"execution_context config {field} is invalid") from exc

    if not (Decimal("0") <= decimal_config["taker_fee_rate"] <= Decimal("0.01")):
        raise error_type("execution_context taker_fee_rate is outside its valid range")
    if decimal_config["max_spread_bps"] <= 0 or decimal_config["max_slippage_bps"] <= 0:
        raise error_type("execution_context spread/slippage limits must be positive")
    if not (Decimal("0") < decimal_config["depth_participation_rate"] <= Decimal("1")):
        raise error_type("execution_context depth_participation_rate is outside its valid range")
    if decimal_config["max_symbol_rules_age_seconds"] <= 0:
        raise error_type("execution_context max_symbol_rules_age_seconds must be positive")

    for field, minimum in (("max_book_age_ms", 1), ("assumed_latency_ms", 0)):
        raw = config.get(field)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
            raise error_type(f"execution_context config {field} has an invalid integer value")
    for field in ("require_symbol_rules", "allow_order_chunking"):
        if not isinstance(config.get(field), bool):
            raise error_type(f"execution_context config {field} must be a boolean")

    rule_fields = {
        "symbol", "status", "price_tick_size", "min_price", "max_price",
        "market_min_qty", "market_max_qty", "market_step_size", "min_notional",
    }
    rules = value.get("symbol_rules")
    if rules is not None:
        if not isinstance(rules, Mapping) or set(rules.keys()) != rule_fields:
            raise error_type("execution_context symbol_rules has unknown or missing fields")
        if not isinstance(rules.get("symbol"), str) or not rules["symbol"].strip():
            raise error_type("execution_context symbol_rules symbol must be non-empty")
        if rules["symbol"] != rules["symbol"].strip().upper():
            raise error_type("execution_context symbol_rules symbol must be uppercase")
        if expected_symbol is not None:
            if not isinstance(expected_symbol, str) or not expected_symbol.strip():
                raise error_type("event symbol must be a non-empty string")
            if rules["symbol"] != expected_symbol.strip().upper():
                raise error_type(
                    "execution_context symbol rules do not match event symbol"
                )
        if rules.get("status") != "TRADING":
            raise error_type("execution_context symbol_rules status must be TRADING")
        rule_decimals: dict[str, Decimal] = {}
        for field in (
            "price_tick_size", "min_price", "max_price", "market_min_qty",
            "market_max_qty", "market_step_size", "min_notional",
        ):
            raw = rules.get(field)
            if not isinstance(raw, str):
                raise error_type(f"execution_context symbol_rules {field} must be a decimal string")
            try:
                rule_decimals[field] = _decimal(
                    raw, f"execution_context symbol_rules {field}"
                )
            except LedgerValidationError as exc:
                raise error_type(f"execution_context symbol_rules {field} is invalid") from exc
        if rule_decimals["price_tick_size"] <= 0 or rule_decimals["market_step_size"] <= 0:
            raise error_type("execution_context symbol tick and market step must be positive")
        if rule_decimals["min_price"] < 0 or rule_decimals["max_price"] < 0:
            raise error_type("execution_context symbol price bounds cannot be negative")
        if (
            rule_decimals["max_price"] > 0
            and rule_decimals["max_price"] < rule_decimals["min_price"]
        ):
            raise error_type("execution_context symbol maximum price is below minimum")
        if rule_decimals["market_min_qty"] < 0 or rule_decimals["market_max_qty"] < 0:
            raise error_type("execution_context market quantity bounds cannot be negative")
        if (
            rule_decimals["market_max_qty"] > 0
            and rule_decimals["market_max_qty"] < rule_decimals["market_min_qty"]
        ):
            raise error_type("execution_context market maximum quantity is below minimum")
        if rule_decimals["min_notional"] <= 0:
            raise error_type("execution_context minimum notional must be positive")
    elif config["require_symbol_rules"]:
        raise error_type("execution_context requires symbol rules but none are recorded")

    normalized = {}
    if "model_version" in value:
        normalized["model_version"] = value["model_version"]
    normalized.update({
        "config": dict(config),
        "symbol_rules": dict(rules) if rules is not None else None,
    })
    if "market_snapshot" in value:
        normalized["market_snapshot"] = _normalize_execution_market_snapshot(
            value["market_snapshot"],
            error_type=error_type,
            expected_symbol=expected_symbol,
        )
    try:
        _canonical(normalized)
    except (TypeError, ValueError) as exc:
        raise error_type("execution_context must be JSON-serializable") from exc
    return normalized

def _normalize_execution_context_fingerprint(
    value: Any,
    context: Optional[Mapping[str, Any]],
    error_type: type[Exception] = LedgerValidationError,
) -> Optional[str]:
    if value is None:
        if context is not None:
            raise error_type("execution_context requires its SHA-256 fingerprint")
        return None
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise error_type("execution_context_fingerprint must be a lowercase SHA-256 hex digest")
    if context is None:
        raise error_type("execution_context_fingerprint requires execution_context")
    expected = hashlib.sha256(_canonical(context).encode("utf-8")).hexdigest()
    if value != expected:
        raise error_type("execution_context_fingerprint does not match execution_context")
    return value


def _validate_execution_fill_against_market_snapshot(
    execution_context: Optional[Mapping[str, Any]],
    order_fills: Optional[list[dict[str, Any]]],
    position_side: str,
    *,
    opening: bool,
    occurred_at: str,
    error_type: type[Exception] = LedgerValidationError,
) -> None:
    """Reconcile a recorded fill to the exact captured book and policy."""
    if execution_context is None:
        return
    model_version = execution_context.get("model_version")
    legacy_model = model_version in (None, "paper-depth-v1")
    if "market_snapshot" not in execution_context:
        if legacy_model:
            return
        raise error_type("versioned execution context requires a captured market snapshot")
    if order_fills is None:
        # v1 ledgers predate mandatory per-order fill slices. Preserve replay
        # compatibility for those immutable historical events; v2 requires them.
        if legacy_model:
            return
        raise error_type("captured market snapshot requires per-order fill slices")
    if position_side not in ("LONG", "SHORT"):
        raise error_type("execution fill position side must be LONG or SHORT")

    config = execution_context["config"]
    snapshot = execution_context["market_snapshot"]
    execution_side = _execution_book_side(position_side, opening=opening)
    bids = snapshot["bids"]
    asks = snapshot["asks"]
    best_bid = _decimal(bids[0]["price"], "captured best bid")
    best_ask = _decimal(asks[0]["price"], "captured best ask")
    midpoint = (best_bid + best_ask) / Decimal("2")
    spread_bps = (best_ask - best_bid) / midpoint * Decimal("10000")
    if spread_bps > Decimal(config["max_spread_bps"]):
        raise error_type("recorded fill used a book wider than the configured spread limit")

    captured_at = datetime.fromisoformat(snapshot["captured_at"].replace("Z", "+00:00"))
    event_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    elapsed = event_at - captured_at
    if elapsed.total_seconds() < 0:
        raise error_type("recorded fill occurred before its captured market snapshot")
    elapsed_us = (
        elapsed.days * 86_400_000_000
        + elapsed.seconds * 1_000_000
        + elapsed.microseconds
    )
    effective_age_ms = (elapsed_us + 999) // 1000 + config["assumed_latency_ms"]
    if effective_age_ms > config["max_book_age_ms"]:
        raise error_type("recorded fill used a market snapshot beyond its freshness limit")

    levels = asks if execution_side == "BUY" else bids
    level_prices = [_decimal(level["price"], "captured book level price") for level in levels]
    level_quantities = [_decimal(level["quantity"], "captured book level quantity") for level in levels]
    price_indices = {price: index for index, price in enumerate(level_prices)}
    participation = Decimal(config["depth_participation_rate"])
    rules = execution_context.get("symbol_rules")
    step = None
    if rules is not None:
        tick = Decimal(rules["price_tick_size"])
        min_price = Decimal(rules["min_price"])
        max_price = Decimal(rules["max_price"])
        min_qty = Decimal(rules["market_min_qty"])
        max_qty = Decimal(rules["market_max_qty"])
        step = Decimal(rules["market_step_size"])
        min_notional = Decimal(rules["min_notional"])
        mark_price = Decimal(snapshot["mark_price"])
        for side_levels in (bids, asks):
            for level in side_levels:
                price = Decimal(level["price"])
                if min_price > 0 and price < min_price:
                    raise error_type("captured book violates the symbol minimum price filter")
                if max_price > 0 and price > max_price:
                    raise error_type("captured book violates the symbol maximum price filter")
                if (price - min_price) % tick != 0:
                    raise error_type("captured book violates the symbol price tick filter")

    aggregate_by_level: dict[int, Decimal] = {}
    total_quantity = Decimal("0")
    total_notional = Decimal("0")
    total_fee = Decimal("0")
    previous_level_index = -1
    prior_chunk_incomplete = False
    if len(order_fills) > 1 and (
        not config["allow_order_chunking"] or rules is None
    ):
        raise error_type("multiple execution chunks require enabled rules-aware chunking")
    for order in order_fills:
        requested = Decimal(order["requested_qty"])
        filled = Decimal(order["filled_qty"])
        total_fee += Decimal(order["fee_usdt"])
        if prior_chunk_incomplete and filled > 0:
            raise error_type("a later execution chunk filled after an earlier chunk was incomplete")
        if filled < requested:
            prior_chunk_incomplete = True
        if rules is not None:
            if requested < min_qty or (max_qty > 0 and requested > max_qty):
                raise error_type("recorded execution chunk violates market quantity bounds")
            if requested % step != 0:
                raise error_type("recorded execution chunk violates market quantity step")
            if requested * mark_price < min_notional:
                raise error_type("recorded execution chunk violates minimum notional")
        for fill_slice in order["fills"]:
            price = Decimal(fill_slice["price"])
            quantity = Decimal(fill_slice["quantity"])
            level_index = price_indices.get(price)
            if level_index is None:
                raise error_type("recorded fill price is absent from the executable book side")
            if level_index < previous_level_index:
                raise error_type("recorded fill slices move backwards through book depth")
            previous_level_index = level_index
            if step is not None and quantity % step != 0:
                raise error_type("recorded fill slice violates market quantity step")
            aggregate_by_level[level_index] = (
                aggregate_by_level.get(level_index, Decimal("0")) + quantity
            )
            total_quantity += quantity
            total_notional += price * quantity

    if total_quantity <= 0:
        raise error_type("captured-book execution record has no filled quantity")

    level_caps: list[Decimal] = []
    for level_quantity in level_quantities:
        cap = level_quantity * participation
        if step is not None:
            cap = (cap / step).to_integral_value(rounding=ROUND_DOWN) * step
        level_caps.append(cap)
    last_used_level = max(aggregate_by_level)
    for index in range(last_used_level + 1):
        used = aggregate_by_level.get(index, Decimal("0"))
        cap = level_caps[index]
        if used > cap:
            raise error_type("recorded fills exceed captured depth participation")
        if index < last_used_level and cap > 0 and used != cap:
            raise error_type("recorded fills skipped available better-priced book depth")

    average_price = total_notional / total_quantity
    if execution_side == "BUY":
        slippage_bps = (average_price - midpoint) / midpoint * Decimal("10000")
    else:
        slippage_bps = (midpoint - average_price) / midpoint * Decimal("10000")
    if slippage_bps > Decimal(config["max_slippage_bps"]):
        raise error_type("recorded fill exceeds the configured slippage limit")

    expected_fee = total_notional * Decimal(config["taker_fee_rate"])
    tolerance = max(
        Decimal("1e-18"),
        max(abs(expected_fee), abs(total_fee)) * Decimal("1e-18"),
    )
    if abs(total_fee - expected_fee) > tolerance:
        raise error_type("recorded fill fees do not match the captured execution policy")


_RISK_POLICY_DECIMAL_FIELDS = {
    "initial_balance",
    "risk_per_trade_pct",
    "max_portfolio_stop_risk_pct",
    "max_daily_loss_pct",
    "emergency_drawdown_pct",
    "max_leverage",
    "min_notional",
}
_RISK_POLICY_INTEGER_FIELDS = {
    "max_daily_trades",
    "max_same_symbol",
    "correlation_limit",
}
_RISK_POLICY_FIELDS = _RISK_POLICY_DECIMAL_FIELDS | _RISK_POLICY_INTEGER_FIELDS


def _normalize_risk_policy_config(
    value: Any,
    error_type: type[Exception] = LedgerValidationError,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _RISK_POLICY_FIELDS:
        raise error_type("risk policy configuration has unknown or missing fields")
    normalized: dict[str, Any] = {}
    try:
        for field in _RISK_POLICY_DECIMAL_FIELDS:
            normalized[field] = _fmt(_decimal(value[field], field))
    except LedgerValidationError as exc:
        raise error_type("risk policy configuration contains invalid decimal values") from exc
    for field in _RISK_POLICY_INTEGER_FIELDS:
        raw = value[field]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise error_type(f"risk policy {field} must be a non-negative integer")
        normalized[field] = raw

    decimals = {
        field: Decimal(normalized[field])
        for field in _RISK_POLICY_DECIMAL_FIELDS
    }
    if decimals["initial_balance"] <= 0 or decimals["min_notional"] <= 0:
        raise error_type("risk policy initial balance and minimum notional must be positive")
    for field in (
        "risk_per_trade_pct",
        "max_portfolio_stop_risk_pct",
        "max_daily_loss_pct",
        "emergency_drawdown_pct",
    ):
        if decimals[field] <= 0 or decimals[field] > 1:
            raise error_type(f"risk policy {field} must be in (0, 1]")
    if decimals["max_leverage"] < 1:
        raise error_type("risk policy max_leverage must be at least 1")
    return normalized


def _validate_risk_state_against_policy(
    state: Mapping[str, Any],
    policy: Mapping[str, Any],
    error_type: type[Exception],
) -> None:
    current = _decimal(state.get("current_equity"), "risk current_equity")
    peak = _decimal(state.get("peak_equity"), "risk peak_equity")
    daily_start = _decimal(state.get("daily_start_equity"), "risk daily_start_equity")
    emergency_latched = state.get("emergency_stop_latched")
    daily_paused = state.get("daily_loss_paused")
    if not isinstance(emergency_latched, bool) or not isinstance(daily_paused, bool):
        raise error_type("risk-state latch values must be booleans")
    if peak <= 0 or daily_start <= 0:
        raise error_type("risk-state equity references must be positive")
    drawdown = max(Decimal("0"), (peak - current) / peak)
    daily_loss = max(Decimal("0"), (daily_start - current) / daily_start)
    emergency_limit = Decimal(str(policy["emergency_drawdown_pct"]))
    daily_loss_limit = Decimal(str(policy["max_daily_loss_pct"]))
    if drawdown >= emergency_limit and not emergency_latched:
        raise error_type("risk-state emergency latch is inconsistent with durable hard policy")
    if daily_loss >= daily_loss_limit and not daily_paused:
        raise error_type("risk-state daily-loss pause is inconsistent with durable hard policy")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _execution_market_snapshot_fingerprint(
    execution_context: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """Identify the captured book independently of mutable execution policy."""
    if not isinstance(execution_context, Mapping):
        return None
    market_snapshot = execution_context.get("market_snapshot")
    if market_snapshot is None:
        return None
    return hashlib.sha256(_canonical(market_snapshot).encode("utf-8")).hexdigest()


def _execution_book_side(position_side: str, *, opening: bool) -> str:
    if opening:
        return "BUY" if position_side == "LONG" else "SELL"
    return "SELL" if position_side == "LONG" else "BUY"


def _utc_iso(value: Optional[str] = None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if not isinstance(value, str) or not value.strip():
        raise LedgerValidationError("occurred_at must be a non-empty timestamp string")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise LedgerValidationError("occurred_at must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise LedgerValidationError("occurred_at must include an explicit timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _normalize_risk_decision_context(
    value: Any,
    *,
    symbol: str,
    side: str,
    stop_price: Optional[Decimal],
    requested_qty: Decimal,
    filled_qty: Decimal,
    requested_notional: Optional[Decimal],
    entry_price: Decimal,
    entry_fee: Decimal,
    execution_context: Optional[Mapping[str, Any]],
    trusted_risk_config: Optional[Mapping[str, Any]] = None,
    trusted_risk_state: Optional[Mapping[str, Any]] = None,
    error_type: type[Exception] = LedgerValidationError,
) -> Optional[dict[str, Any]]:
    """Recompute and verify the exact risk decision that authorized an entry."""
    model_version = execution_context.get("model_version") if isinstance(execution_context, Mapping) else None
    if value is None:
        if model_version == "paper-depth-v3":
            raise error_type("paper-depth-v3 entry requires risk decision evidence")
        return None
    if not isinstance(value, dict) or set(value) != {"version", "config", "state", "inputs", "decision"}:
        raise error_type("risk decision evidence has an invalid shape")
    if value.get("version") != "risk-decision-v1":
        raise error_type("risk decision evidence version is unsupported")
    if model_version == "paper-depth-v3" and execution_context.get("market_snapshot") is None:
        raise error_type("risk decision evidence requires a captured market snapshot")
    if model_version == "paper-depth-v3" and trusted_risk_config is None:
        raise error_type("paper-depth-v3 entry requires the durable risk policy configuration")
    if model_version == "paper-depth-v3" and trusted_risk_state is None:
        raise error_type("paper-depth-v3 entry requires the durable account risk state")
    if stop_price is None:
        raise error_type("risk decision evidence requires an initial protective stop")

    config_data = value.get("config")
    expected_config_keys = {
        "initial_balance", "risk_per_trade_pct", "max_portfolio_stop_risk_pct",
        "max_daily_loss_pct", "emergency_drawdown_pct", "max_leverage",
        "min_notional", "max_daily_trades", "max_same_symbol", "correlation_limit",
    }
    state_data = value.get("state")
    expected_state_keys = {
        "current_equity", "peak_equity", "daily_start_equity", "utc_day",
        "last_update_at", "emergency_stop_latched", "daily_loss_paused",
    }
    inputs = value.get("inputs")
    expected_input_keys = {
        "equity", "open_positions", "requested_notional",
        "estimated_entry_fee_rate", "estimated_exit_fee_rate",
        "daily_trade_count", "same_symbol_open_count", "correlated_open_count", "at",
    }
    stored_decision = value.get("decision")
    expected_decision_keys = {
        "approved", "reason", "symbol", "side", "notional_usdt", "quantity",
        "stop_risk_usdt", "estimated_cost_usdt", "total_risk_usdt", "leverage",
        "per_trade_budget_usdt", "portfolio_remaining_risk_usdt", "capped",
    }
    if not isinstance(config_data, dict) or set(config_data) != expected_config_keys:
        raise error_type("risk decision configuration is incomplete or contains unknown fields")
    if not isinstance(state_data, dict) or set(state_data) != expected_state_keys:
        raise error_type("risk decision state is incomplete or contains unknown fields")
    if not isinstance(inputs, dict) or set(inputs) != expected_input_keys:
        raise error_type("risk decision inputs are incomplete or contain unknown fields")
    if not isinstance(stored_decision, dict) or set(stored_decision) != expected_decision_keys:
        raise error_type("risk decision output is incomplete or contains unknown fields")

    try:
        normalized_config = _normalize_risk_policy_config(config_data, error_type)
        if trusted_risk_state is not None and dict(state_data) != dict(trusted_risk_state):
            raise ValueError("risk decision state differs from the durable account risk state")
        if trusted_risk_config is not None and normalized_config != dict(trusted_risk_config):
            raise ValueError("risk decision configuration differs from the durable risk policy")
        if model_version == "paper-depth-v3" and normalized_config != dict(trusted_risk_config or {}):
            raise ValueError("risk decision configuration is not anchored to the durable policy")
        config = RiskConfig(**normalized_config)
        _validate_risk_state_against_policy(state_data, normalized_config, error_type)
        governor = RiskGovernor(config)
        governor.restore_state(state_data)
        raw_open_positions = inputs["open_positions"]
        if not isinstance(raw_open_positions, list) or len(raw_open_positions) > 10000:
            raise ValueError("open-position risk inputs are invalid")
        open_positions: list[OpenPositionRisk] = []
        for item in raw_open_positions:
            if not isinstance(item, dict) or set(item) != {"symbol", "risk_usdt", "notional_usdt"}:
                raise ValueError("open-position risk input has an invalid shape")
            open_positions.append(OpenPositionRisk(**item))
        raw_at = inputs["at"]
        if not isinstance(raw_at, str):
            raise ValueError("risk decision timestamp is missing")
        decision_at = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
        if decision_at.tzinfo is None or decision_at.utcoffset() is None:
            raise ValueError("risk decision timestamp must be timezone-aware")
        input_equity = _decimal(inputs["equity"], "risk decision equity")
        if input_equity != governor.current_equity:
            raise ValueError("risk decision equity does not match its persisted state")
        input_requested_notional = (
            None if inputs["requested_notional"] is None
            else _decimal(inputs["requested_notional"], "risk requested notional")
        )
        if input_requested_notional != requested_notional:
            raise ValueError("risk requested notional does not match the position event")
        entry_fee_rate = _decimal(inputs["estimated_entry_fee_rate"], "risk entry fee rate")
        exit_fee_rate = _decimal(inputs["estimated_exit_fee_rate"], "risk exit fee rate")
        execution_fee_rate = _decimal(
            execution_context["config"]["taker_fee_rate"] if execution_context is not None else None,
            "execution taker fee rate",
        )
        if entry_fee_rate != execution_fee_rate or exit_fee_rate != execution_fee_rate:
            raise ValueError("risk fee assumptions differ from the execution fee policy")
        if execution_context is None or "market_snapshot" not in execution_context:
            raise ValueError("risk decision is missing its captured market reference")
        snapshot = execution_context["market_snapshot"]
        reference_entry = _decimal(
            snapshot["asks"][0]["price"] if side == "LONG" else snapshot["bids"][0]["price"],
            "risk reference entry price",
        )
        decision = governor.approve_entry(
            symbol=symbol, side=side, entry_price=reference_entry, stop_price=stop_price,
            equity=input_equity, open_positions=open_positions,
            requested_notional=input_requested_notional,
            estimated_entry_fee_rate=entry_fee_rate,
            estimated_exit_fee_rate=exit_fee_rate,
            daily_trade_count=inputs["daily_trade_count"],
            same_symbol_open_count=inputs["same_symbol_open_count"],
            correlated_open_count=inputs["correlated_open_count"],
            at=decision_at,
        )
    except (TypeError, ValueError, KeyError, LedgerValidationError) as exc:
        raise error_type(f"risk decision evidence cannot be reproduced: {exc}") from exc

    if not decision.approved:
        raise error_type("recorded position was not approved by its persisted risk decision")
    if decision.symbol != symbol or decision.side != side:
        raise error_type("recomputed risk decision identity does not match the position")
    if decision.quantity != requested_qty:
        raise error_type("risk-approved quantity does not match requested execution quantity")
    if abs(decision.notional_usdt - requested_qty * reference_entry) > Decimal("1e-18"):
        raise error_type("risk-approved notional does not reconcile to reference price and quantity")

    decimal_decision_fields = (
        "notional_usdt", "quantity", "stop_risk_usdt", "estimated_cost_usdt",
        "total_risk_usdt", "leverage", "per_trade_budget_usdt",
        "portfolio_remaining_risk_usdt",
    )
    if stored_decision.get("approved") is not True or stored_decision.get("capped") is not decision.capped:
        raise error_type("stored risk decision approval flags do not match recomputation")
    if stored_decision.get("reason") != decision.reason:
        raise error_type("stored risk decision reason does not match recomputation")
    if stored_decision.get("symbol") != decision.symbol or stored_decision.get("side") != decision.side:
        raise error_type("stored risk decision identity does not match recomputation")
    for field in decimal_decision_fields:
        if _decimal(stored_decision.get(field), f"risk decision {field}") != getattr(decision, field):
            raise error_type(f"stored risk decision {field} does not match recomputation")

    existing_notional = sum((item.notional_usdt for item in open_positions), Decimal("0"))
    actual_notional = entry_price * filled_qty if filled_qty > 0 else Decimal("0")
    max_portfolio_notional = input_equity * config.max_leverage
    tolerance = Decimal("0.00000001")
    if existing_notional + actual_notional - max_portfolio_notional > tolerance:
        raise error_type("actual entry fill exceeds the risk-approved portfolio leverage cap")
    if side == "LONG":
        actual_stop_loss = max(Decimal("0"), entry_price - stop_price) * filled_qty
    else:
        actual_stop_loss = max(Decimal("0"), stop_price - entry_price) * filled_qty
    estimated_exit_fee = stop_price * filled_qty * exit_fee_rate
    actual_total_risk = actual_stop_loss + entry_fee + estimated_exit_fee
    if (
        actual_total_risk - decision.per_trade_budget_usdt > tolerance
        or actual_total_risk - decision.portfolio_remaining_risk_usdt > tolerance
    ):
        raise error_type("actual entry fill exceeds the persisted risk decision budget")
    return value

class AccountingLedger:
    """A single-account append-only ledger with idempotent events and replay checks.

    The ledger records paper-account cash flows and position lifecycle events.
    It never submits exchange orders and uses no exchange credentials.
    """

    def __init__(
        self,
        db_path: str | Path,
        account_id: str,
        initial_balance: Any | None = None,
    ) -> None:
        if not isinstance(account_id, str) or not account_id.strip():
            raise LedgerValidationError("account_id must be a non-empty string")
        self.account_id = account_id.strip()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._enable_wal()
            self._conn.execute("PRAGMA synchronous = FULL")
            self._create_schema()
            self._ensure_account(initial_balance)
            self.verify_integrity()
        except Exception:
            self._conn.close()
            raise

    def _enable_wal(self) -> None:
        # WAL mode negotiation can report SQLITE_BUSY immediately when multiple
        # processes first open the same database; retry only this transient lock.
        deadline = time.monotonic() + 10.0
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @contextmanager
    def read_transaction(self):
        """Hold one consistent SQLite read view across multiple ledger queries."""
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            if owns_transaction:
                self._conn.execute("BEGIN")
            try:
                yield
                if owns_transaction:
                    self._conn.execute("COMMIT")
            except Exception:
                if owns_transaction and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def atomic_write(self):
        """Hold a cross-process SQLite write reservation across a compound engine operation."""
        with self._lock:
            nested_transaction = self._begin_write_locked("atomic_write_scope")
            try:
                yield
                self._commit_write_locked(nested_transaction, "atomic_write_scope")
            except Exception:
                self._rollback_write_locked(nested_transaction, "atomic_write_scope")
                raise

    def _begin_write_locked(self, savepoint: str) -> bool:
        nested = self._conn.in_transaction
        if nested:
            self._conn.execute(f"SAVEPOINT {savepoint}")
        else:
            self._conn.execute("BEGIN IMMEDIATE")
        return nested

    def _commit_write_locked(self, nested: bool, savepoint: str) -> None:
        self._conn.execute(
            f"RELEASE SAVEPOINT {savepoint}" if nested else "COMMIT"
        )

    def _rollback_write_locked(self, nested: bool, savepoint: str) -> None:
        if nested:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ledger_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS account_state (
                    account_id TEXT PRIMARY KEY,
                    initial_balance TEXT NOT NULL,
                    cash TEXT NOT NULL,
                    realized_net_pnl TEXT NOT NULL,
                    total_fees TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    stop_price TEXT,
                    stop_reason TEXT,
                    entry_price TEXT NOT NULL,
                    original_qty TEXT NOT NULL,
                    remaining_qty TEXT NOT NULL,
                    entry_fee_total TEXT NOT NULL,
                    remaining_entry_fee TEXT NOT NULL,
                    realized_gross_pnl TEXT NOT NULL,
                    exit_fees TEXT NOT NULL,
                    funding_total TEXT NOT NULL,
                    status TEXT NOT NULL,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT
                );

                CREATE TRIGGER IF NOT EXISTS ledger_events_no_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END;

                CREATE TRIGGER IF NOT EXISTS ledger_events_no_delete
                BEFORE DELETE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END;
                """
            )

    def _meta(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _ensure_account(self, initial_balance: Any | None) -> None:
        # Acquire the write reservation before reading account identity. Without
        # this, two first-open connections can both observe an empty database
        # and race to create the same account metadata and initialization event.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                stored_account = self._meta("account_id")
                if stored_account is None:
                    existing_events = self._conn.execute(
                        "SELECT COUNT(*) AS n FROM ledger_events"
                    ).fetchone()["n"]
                    if existing_events:
                        raise LedgerIntegrityError(
                            "Events exist but account metadata is missing"
                        )
                    if initial_balance is None:
                        raise LedgerValidationError(
                            "initial_balance is required when creating a new ledger"
                        )
                    balance = _decimal(initial_balance, "initial_balance")
                    if balance <= 0:
                        raise LedgerValidationError("initial_balance must be positive")
                    self._set_meta("account_id", self.account_id)
                    self._set_meta("initial_balance", _fmt(balance))
                    self._set_meta("schema_version", _SCHEMA_VERSION)
                    self._conn.execute(
                        "INSERT INTO account_state VALUES(?, ?, ?, ?, ?)",
                        (
                            self.account_id,
                            _fmt(balance),
                            _fmt(balance),
                            _fmt(Decimal("0")),
                            _fmt(Decimal("0")),
                        ),
                    )
                    self._insert_event_locked(
                        event_id=f"account-init:{self.account_id}",
                        event_type="ACCOUNT_INITIALIZED",
                        payload={"initial_balance": _fmt(balance)},
                        occurred_at=None,
                    )
                    self._conn.execute("COMMIT")
                    return

                if stored_account != self.account_id:
                    raise LedgerIntegrityError(
                        f"Ledger belongs to account {stored_account!r}, not {self.account_id!r}"
                    )
                stored_version = self._meta("schema_version")
                if stored_version == "1":
                    columns = {
                        str(row["name"])
                        for row in self._conn.execute(
                            "PRAGMA table_info(positions)"
                        ).fetchall()
                    }
                    if "stop_price" not in columns:
                        self._conn.execute(
                            "ALTER TABLE positions ADD COLUMN stop_price TEXT"
                        )
                    if "stop_reason" not in columns:
                        self._conn.execute(
                            "ALTER TABLE positions ADD COLUMN stop_reason TEXT"
                        )
                    self._set_meta("schema_version", _SCHEMA_VERSION)
                elif stored_version != _SCHEMA_VERSION:
                    raise LedgerIntegrityError(
                        "Unsupported accounting-ledger schema version"
                    )

                stored_balance = _decimal(
                    self._meta("initial_balance"), "stored initial_balance"
                )
                if initial_balance is not None:
                    requested = _decimal(initial_balance, "initial_balance")
                    if requested != stored_balance:
                        raise LedgerValidationError(
                            "Configured initial balance differs from the existing ledger; "
                            "use an explicit migration, never silently reset the account"
                        )
                state = self._conn.execute(
                    "SELECT account_id FROM account_state WHERE account_id = ?",
                    (self.account_id,),
                ).fetchone()
                if state is None:
                    raise LedgerIntegrityError("Account projection is missing")
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _event_exists(self, event_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM ledger_events WHERE event_id = ?", (event_id,)
        ).fetchone() is not None

    def _existing_event(self, event_id: str) -> Optional[tuple[str, dict[str, Any]]]:
        row = self._conn.execute(
            "SELECT event_type, payload_json FROM ledger_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            return None
        return str(row["event_type"]), json.loads(row["payload_json"])

    def _existing_event_timestamp(self, event_id: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT occurred_at FROM ledger_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        return str(row["occurred_at"]) if row is not None else None

    def _insert_event_locked(
        self,
        event_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        occurred_at: Optional[str],
    ) -> None:
        if not isinstance(event_id, str) or not event_id.strip():
            raise LedgerValidationError("event_id must be a non-empty string")
        timestamp = _utc_iso(occurred_at)
        previous = self._conn.execute(
            "SELECT event_hash FROM ledger_events ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous_hash = str(previous["event_hash"]) if previous else _ZERO_HASH
        body = {
            "account_id": self.account_id,
            "event_id": event_id,
            "event_type": event_type,
            "occurred_at": timestamp,
            "payload": dict(payload),
        }
        payload_json = _canonical(dict(payload))
        event_hash = hashlib.sha256(
            (previous_hash + _canonical(body)).encode("utf-8")
        ).hexdigest()
        self._conn.execute(
            """
            INSERT INTO ledger_events(
                event_id, account_id, event_type, occurred_at,
                payload_json, prev_hash, event_hash
            ) VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                self.account_id,
                event_type,
                timestamp,
                payload_json,
                previous_hash,
                event_hash,
            ),
        )

    def _assert_execution_book_side_unused_locked(
        self, snapshot_fingerprint: str, execution_side: str
    ) -> None:
        """Reject reusing one captured book side across entries and exits.

        The check runs inside the caller's SQLite write transaction, so separate
        ledger connections cannot both consume the same captured liquidity.
        """
        rows = self._conn.execute(
            "SELECT event_type, payload_json FROM ledger_events "
            "WHERE event_type IN ('POSITION_OPENED', 'POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED') "
            "ORDER BY sequence"
        ).fetchall()
        position_sides: dict[str, str] = {}
        position_symbols: dict[str, str] = {}
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError) as exc:
                raise LedgerIntegrityError("Position event payload is invalid JSON") from exc
            event_type = row["event_type"]
            if event_type == "POSITION_OPENED":
                position_id = payload.get("position_id")
                position_side = payload.get("side")
                position_symbol = payload.get("symbol")
                if (not isinstance(position_id, str) or not position_id
                        or position_side not in ("LONG", "SHORT")
                        or not isinstance(position_symbol, str) or not position_symbol):
                    raise LedgerIntegrityError("Position-open identity is invalid")
                position_sides[position_id] = position_side
                position_symbols[position_id] = position_symbol
                prior_execution_side = _execution_book_side(position_side, opening=True)
                expected_symbol = position_symbol
            else:
                position_id = payload.get("position_id")
                position_side = position_sides.get(position_id)
                expected_symbol = position_symbols.get(position_id)
                if position_side not in ("LONG", "SHORT") or expected_symbol is None:
                    raise LedgerIntegrityError("Position close references an unknown position")
                prior_execution_side = _execution_book_side(position_side, opening=False)
            prior_context = _normalize_execution_context(
                payload.get("execution_context"),
                LedgerIntegrityError,
                expected_symbol=expected_symbol,
            )
            prior_snapshot = _execution_market_snapshot_fingerprint(prior_context)
            if prior_snapshot == snapshot_fingerprint and prior_execution_side == execution_side:
                raise LedgerValidationError(
                    "execution context was already used: captured order-book side was already used by another paper execution"
                )
    def record_position_open(
        self,
        *,
        event_id: str,
        position_id: str,
        symbol: str,
        side: str,
        qty: Any,
        entry_price: Any,
        entry_fee: Any = "0",
        stop_price: Any | None = None,
        occurred_at: Optional[str] = None,
        requested_qty: Any | None = None,
        executable_qty: Any | None = None,
        execution_chunks: Any | None = None,
        execution_order_fills: Any | None = None,
        execution_context: Any | None = None,
        execution_context_fingerprint: Any | None = None,
        requested_notional: Any | None = None,
        risk_decision_context: Any | None = None,
    ) -> bool:
        """Record a new paper position. Returns False for a duplicate event_id."""
        if not isinstance(position_id, str) or not position_id.strip():
            raise LedgerValidationError("position_id must be a non-empty string")
        if not isinstance(symbol, str) or not symbol.strip():
            raise LedgerValidationError("symbol must be a non-empty string")
        side = str(side).upper()
        if side not in ("LONG", "SHORT"):
            raise LedgerValidationError("side must be LONG or SHORT")
        quantity = _decimal(qty, "qty")
        requested = quantity if requested_qty is None else _decimal(requested_qty, "requested_qty")
        executable = requested if executable_qty is None else _decimal(executable_qty, "executable_qty")
        chunks = _normalize_execution_chunks(execution_chunks, executable)
        notional = None if requested_notional is None else _decimal(requested_notional, "requested_notional")
        price = _decimal(entry_price, "entry_price")
        fee = _decimal(entry_fee, "entry_fee")
        order_fills = _normalize_execution_order_fills(
            execution_order_fills, chunks, quantity, price, fee
        )
        execution_context_data = _normalize_execution_context(
            execution_context, expected_symbol=symbol
        )
        execution_context = _normalize_execution_context_fingerprint(
            execution_context_fingerprint, execution_context_data
        )
        if requested < quantity or executable < quantity or executable > requested:
            raise LedgerValidationError("executable_qty must be between qty and requested_qty")
        if notional is not None and notional <= 0:
            raise LedgerValidationError("requested_notional must be positive")
        if quantity <= 0 or price <= 0 or fee < 0:
            raise LedgerValidationError("qty and entry_price must be positive; entry_fee non-negative")
        stop = None if stop_price is None else _decimal(stop_price, "stop_price")
        if stop is not None:
            if stop <= 0:
                raise LedgerValidationError("stop_price must be positive")
            if (side == "LONG" and stop >= price) or (side == "SHORT" and stop <= price):
                raise LedgerValidationError("initial stop must be on the loss side of entry")

        timestamp = _utc_iso(occurred_at)
        with self._lock:
            risk_policy_row = self._conn.execute(
                "SELECT payload_json FROM ledger_events "
                "WHERE event_type = 'RISK_POLICY_CONFIGURED' ORDER BY sequence LIMIT 1"
            ).fetchone()
        risk_policy_payload = (
            json.loads(risk_policy_row["payload_json"]) if risk_policy_row is not None else None
        )
        trusted_risk_config = (
            _normalize_risk_policy_config(risk_policy_payload.get("config"))
            if risk_policy_payload is not None else None
        )
        risk_decision_context_data = _normalize_risk_decision_context(
            risk_decision_context, symbol=symbol.strip().upper(), side=side,
            stop_price=stop, requested_qty=requested, filled_qty=quantity,
            requested_notional=notional, entry_price=price, entry_fee=fee,
            execution_context=execution_context_data,
            trusted_risk_config=trusted_risk_config,
            trusted_risk_state=self.latest_risk_state(),
        )
        _validate_execution_fill_against_market_snapshot(
            execution_context_data, order_fills, side,
            opening=True, occurred_at=timestamp,
        )
        payload = {
            "position_id": position_id.strip(),
            "symbol": symbol.strip().upper(),
            "side": side,
            "qty": _fmt(quantity),
            "requested_qty": _fmt(requested),
            "executable_qty": _fmt(executable),
            "execution_chunks": [_fmt(chunk) for chunk in chunks],
            "execution_order_fills": order_fills,
            "execution_context": execution_context_data,
            "execution_context_fingerprint": execution_context,
            "unfilled_qty": _fmt(requested - quantity),
            "requested_notional": _fmt(notional) if notional is not None else None,
            "risk_decision_context": risk_decision_context_data,
            "entry_price": _fmt(price),
            "entry_fee": _fmt(fee),
            "cash_delta": _fmt(-fee),
            "stop_price": _fmt(stop) if stop is not None else None,
        }
        with self._lock:
            nested_transaction = self._begin_write_locked("position_open_write")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    normalized_existing = dict(existing_payload)
                    normalized_existing.setdefault("requested_qty", existing_payload.get("qty"))
                    normalized_existing.setdefault("executable_qty", normalized_existing.get("requested_qty"))
                    normalized_existing.setdefault(
                        "execution_chunks", [normalized_existing.get("executable_qty")]
                    )
                    normalized_existing.setdefault("execution_order_fills", None)
                    normalized_existing.setdefault("execution_context", None)
                    normalized_existing.setdefault("execution_context_fingerprint", None)
                    normalized_existing.setdefault("unfilled_qty", "0")
                    normalized_existing.setdefault("requested_notional", None)
                    normalized_existing.setdefault("risk_decision_context", None)
                    if existing_type == "POSITION_OPENED" and normalized_existing == payload:
                        if occurred_at is not None and self._existing_event_timestamp(event_id) != timestamp:
                            raise LedgerValidationError(
                                "event_id was reused with a different entry timestamp"
                            )
                        self._rollback_write_locked(nested_transaction, "position_open_write")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                market_snapshot_fingerprint = _execution_market_snapshot_fingerprint(
                    execution_context_data
                )
                if market_snapshot_fingerprint is not None:
                    self._assert_execution_book_side_unused_locked(
                        market_snapshot_fingerprint,
                        _execution_book_side(side, opening=True),
                    )
                exists = self._conn.execute(
                    "SELECT 1 FROM positions WHERE position_id = ?",
                    (position_id.strip(),),
                ).fetchone()
                if exists:
                    raise LedgerValidationError("position_id has already been used")
                self._insert_event_locked(event_id, "POSITION_OPENED", payload, timestamp)
                self._conn.execute(
                    """
                    INSERT INTO positions(
                        position_id, symbol, side, stop_price, stop_reason,
                        entry_price, original_qty, remaining_qty,
                        entry_fee_total, remaining_entry_fee,
                        realized_gross_pnl, exit_fees, funding_total, status,
                        opened_at, closed_at
                    ) VALUES(?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, NULL)
                    """,
                    (
                        payload["position_id"], payload["symbol"], side,
                        _fmt(stop) if stop is not None else None,
                        _fmt(price), _fmt(quantity), _fmt(quantity),
                        _fmt(fee), _fmt(fee), _fmt(Decimal("0")),
                        _fmt(Decimal("0")), _fmt(Decimal("0")), timestamp,
                    ),
                )
                state = self._conn.execute(
                    "SELECT cash, total_fees FROM account_state WHERE account_id = ?",
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") - fee
                if cash < 0:
                    raise LedgerValidationError("Entry fee would make account cash negative")
                fees = _decimal(state["total_fees"], "account fees") + fee
                self._conn.execute(
                    "UPDATE account_state SET cash = ?, total_fees = ? WHERE account_id = ?",
                    (_fmt(cash), _fmt(fees), self.account_id),
                )
                self._commit_write_locked(nested_transaction, "position_open_write")
                return True
            except Exception:
                self._rollback_write_locked(nested_transaction, "position_open_write")
                raise

    def record_position_close(
        self,
        *,
        event_id: str,
        position_id: str,
        qty: Any,
        exit_price: Any,
        exit_fee: Any = "0",
        occurred_at: Optional[str] = None,
        requested_qty: Any | None = None,
        executable_qty: Any | None = None,
        execution_chunks: Any | None = None,
        execution_order_fills: Any | None = None,
        execution_context: Any | None = None,
        execution_context_fingerprint: Any | None = None,
        close_all: bool = False,
    ) -> bool:
        """Record a partial or final close; entry fees are allocated pro-rata."""
        quantity = _decimal(qty, "qty")
        requested = quantity if requested_qty is None else _decimal(requested_qty, "requested_qty")
        executable = requested if executable_qty is None else _decimal(executable_qty, "executable_qty")
        chunks = _normalize_execution_chunks(execution_chunks, executable)
        if not isinstance(close_all, bool):
            raise LedgerValidationError("close_all must be a boolean")
        price = _decimal(exit_price, "exit_price")
        fee = _decimal(exit_fee, "exit_fee")
        order_fills = _normalize_execution_order_fills(
            execution_order_fills, chunks, quantity, price, fee
        )
        if quantity <= 0 or requested < quantity or executable < quantity or executable > requested or price <= 0 or fee < 0:
            raise LedgerValidationError("executable_qty must be between qty and requested_qty; qty and exit_price positive; exit_fee non-negative")
        timestamp = _utc_iso(occurred_at)

        with self._lock:
            nested_transaction = self._begin_write_locked("position_close_write")
            try:
                row = self._conn.execute(
                    "SELECT * FROM positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None:
                    raise LedgerValidationError("position is missing")
                execution_context_data = _normalize_execution_context(
                    execution_context, expected_symbol=row["symbol"]
                )
                execution_context = _normalize_execution_context_fingerprint(
                    execution_context_fingerprint, execution_context_data
                )
                _validate_execution_fill_against_market_snapshot(
                    execution_context_data, order_fills, row["side"],
                    opening=False, occurred_at=timestamp,
                )
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_fields = {
                        "position_id": position_id,
                        "qty": _fmt(quantity),
                        "requested_qty": _fmt(requested),
                        "executable_qty": _fmt(executable),
                        "execution_chunks": [_fmt(chunk) for chunk in chunks],
                        "execution_order_fills": order_fills,
                        "execution_context": execution_context_data,
                        "execution_context_fingerprint": execution_context,
                        "unfilled_qty": _fmt(requested - quantity),
                        "close_all": close_all,
                        "exit_price": _fmt(price),
                        "exit_fee": _fmt(fee),
                    }
                    normalized_existing = dict(existing_payload)
                    normalized_existing.setdefault(
                        "executable_qty",
                        normalized_existing.get("requested_qty", normalized_existing.get("qty")),
                    )
                    normalized_existing.setdefault(
                        "execution_chunks", [normalized_existing.get("executable_qty")]
                    )
                    normalized_existing.setdefault("execution_order_fills", None)
                    normalized_existing.setdefault("execution_context", None)
                    normalized_existing.setdefault("execution_context_fingerprint", None)
                    if (existing_type in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED")
                            and all(normalized_existing.get(k) == v for k, v in duplicate_fields.items())):
                        if occurred_at is not None and self._existing_event_timestamp(event_id) != timestamp:
                            raise LedgerValidationError(
                                "event_id was reused with a different close timestamp"
                            )
                        self._rollback_write_locked(nested_transaction, "position_close_write")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                market_snapshot_fingerprint = _execution_market_snapshot_fingerprint(
                    execution_context_data
                )
                if market_snapshot_fingerprint is not None:
                    if row["side"] not in ("LONG", "SHORT"):
                        raise LedgerIntegrityError("Position side is invalid")
                    self._assert_execution_book_side_unused_locked(
                        market_snapshot_fingerprint,
                        _execution_book_side(row["side"], opening=False),
                    )
                elif execution_context is not None:
                    # Legacy contexts without a captured book retain the old
                    # conservative fingerprint-based duplicate-close guard.
                    prior_close_rows = self._conn.execute(
                        "SELECT payload_json FROM ledger_events "
                        "WHERE event_type IN ('POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED')"
                    ).fetchall()
                    for prior_close in prior_close_rows:
                        prior_payload = json.loads(prior_close["payload_json"])
                        if prior_payload.get("execution_context_fingerprint") == execution_context:
                            raise LedgerValidationError(
                                "execution context was already used for a close on this symbol"
                            )
                if row["status"] != "OPEN":
                    raise LedgerValidationError("position is missing or not open")
                if timestamp < str(row["opened_at"]):
                    raise LedgerValidationError("close timestamp predates position open")
                prior_close_events = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type IN ('POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED')"
                ).fetchall()
                for prior_close in prior_close_events:
                    prior_payload = json.loads(prior_close["payload_json"])
                    if (
                        prior_payload.get("position_id") == position_id
                        and str(prior_close["occurred_at"]) > timestamp
                    ):
                        raise LedgerValidationError(
                            "close timestamp predates a previously recorded close event"
                        )
                prior_funding = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type = 'FUNDING_APPLIED'"
                ).fetchall()
                for funding_event in prior_funding:
                    funding_payload = json.loads(funding_event["payload_json"])
                    if (funding_payload.get("position_id") == position_id
                            and str(funding_event["occurred_at"]) > timestamp):
                        raise LedgerValidationError(
                            "close timestamp predates an already-recorded funding event"
                        )
                prior_close_events = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type IN ('POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED')"
                ).fetchall()
                for prior_close in prior_close_events:
                    prior_payload = json.loads(prior_close["payload_json"])
                    if (
                        prior_payload.get("position_id") == position_id
                        and str(prior_close["occurred_at"]) > timestamp
                    ):
                        raise LedgerValidationError(
                            "stop-update timestamp predates a previously recorded close event"
                        )
                prior_stop_updates = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type = 'POSITION_STOP_UPDATED'"
                ).fetchall()
                for stop_event in prior_stop_updates:
                    stop_payload = json.loads(stop_event["payload_json"])
                    if (stop_payload.get("position_id") == position_id
                            and str(stop_event["occurred_at"]) > timestamp):
                        raise LedgerValidationError(
                            "close timestamp predates an already-recorded stop update"
                        )

                remaining = _decimal(row["remaining_qty"], "remaining_qty")
                if requested > remaining:
                    raise LedgerValidationError(
                        "requested close quantity exceeds remaining position quantity"
                    )
                if close_all and requested != remaining:
                    raise LedgerValidationError(
                        "close_all requested quantity must equal remaining position quantity"
                    )
                entry = _decimal(row["entry_price"], "entry_price")
                remaining_entry_fee = _decimal(
                    row["remaining_entry_fee"], "remaining_entry_fee"
                )
                if quantity > remaining:
                    raise LedgerValidationError("close quantity exceeds remaining position quantity")

                if quantity == remaining:
                    entry_fee_allocated = remaining_entry_fee
                else:
                    entry_fee_allocated = remaining_entry_fee * quantity / remaining

                if row["side"] == "LONG":
                    gross = (price - entry) * quantity
                else:
                    gross = (entry - price) * quantity
                event_net = gross - fee - entry_fee_allocated
                cash_delta = gross - fee
                remaining_after = remaining - quantity
                entry_fee_after = remaining_entry_fee - entry_fee_allocated
                closed = remaining_after == 0
                event_type = "POSITION_CLOSED" if closed else "POSITION_PARTIALLY_CLOSED"
                payload = {
                    "position_id": position_id,
                    "qty": _fmt(quantity),
                    "requested_qty": _fmt(requested),
                    "executable_qty": _fmt(executable),
                    "execution_chunks": [_fmt(chunk) for chunk in chunks],
                    "execution_order_fills": order_fills,
                    "execution_context": execution_context_data,
                    "execution_context_fingerprint": execution_context,
                    "unfilled_qty": _fmt(requested - quantity),
                    "close_all": close_all,
                    "exit_price": _fmt(price),
                    "gross_pnl": _fmt(gross),
                    "exit_fee": _fmt(fee),
                    "entry_fee_allocated": _fmt(entry_fee_allocated),
                    "event_net_pnl": _fmt(event_net),
                    "cash_delta": _fmt(cash_delta),
                    "remaining_qty_after": _fmt(remaining_after),
                    "remaining_entry_fee_after": _fmt(entry_fee_after),
                    "closed": closed,
                }
                self._insert_event_locked(event_id, event_type, payload, timestamp)

                realized_gross = _decimal(row["realized_gross_pnl"], "realized_gross_pnl") + gross
                exit_fees = _decimal(row["exit_fees"], "exit_fees") + fee
                self._conn.execute(
                    """
                    UPDATE positions
                    SET remaining_qty = ?, remaining_entry_fee = ?,
                        realized_gross_pnl = ?, exit_fees = ?,
                        status = ?, closed_at = ?
                    WHERE position_id = ?
                    """,
                    (
                        _fmt(remaining_after), _fmt(entry_fee_after),
                        _fmt(realized_gross), _fmt(exit_fees),
                        "CLOSED" if closed else "OPEN",
                        timestamp if closed else None,
                        position_id,
                    ),
                )
                state = self._conn.execute(
                    """
                    SELECT cash, realized_net_pnl, total_fees
                    FROM account_state WHERE account_id = ?
                    """,
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") + cash_delta
                realized = _decimal(state["realized_net_pnl"], "realized_net_pnl") + event_net
                fees = _decimal(state["total_fees"], "account fees") + fee
                self._conn.execute(
                    """
                    UPDATE account_state
                    SET cash = ?, realized_net_pnl = ?, total_fees = ?
                    WHERE account_id = ?
                    """,
                    (_fmt(cash), _fmt(realized), _fmt(fees), self.account_id),
                )
                self._commit_write_locked(nested_transaction, "position_close_write")
                return True
            except Exception:
                self._rollback_write_locked(nested_transaction, "position_close_write")
                raise

    def record_position_stop_update(
        self,
        *,
        event_id: str,
        position_id: str,
        new_stop_price: Any,
        reason: str,
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Persist a protective-stop change; stops may tighten but never loosen."""
        new_stop = _decimal(new_stop_price, "new_stop_price")
        if new_stop <= 0:
            raise LedgerValidationError("new_stop_price must be positive")
        if not isinstance(reason, str) or not reason.strip():
            raise LedgerValidationError("stop update reason must be non-empty")
        timestamp = _utc_iso(occurred_at)

        with self._lock:
            nested_transaction = self._begin_write_locked("position_stop_update_write")
            try:
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_payload = {
                        "position_id": position_id,
                        "new_stop_price": _fmt(new_stop),
                        "reason": reason.strip(),
                    }
                    if (existing_type == "POSITION_STOP_UPDATED"
                            and all(existing_payload.get(k) == v for k, v in duplicate_payload.items())):
                        if (
                            occurred_at is not None
                            and reason.strip() != "PROTECTIVE_STOP_TRIGGERED"
                            and self._existing_event_timestamp(event_id) != timestamp
                        ):
                            raise LedgerValidationError(
                                "event_id was reused with a different stop-update timestamp"
                            )
                        self._rollback_write_locked(nested_transaction, "position_stop_update_write")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")

                row = self._conn.execute(
                    "SELECT * FROM positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None or row["status"] != "OPEN":
                    raise LedgerValidationError("stop update position is missing or not open")
                if timestamp < str(row["opened_at"]):
                    raise LedgerValidationError("stop-update timestamp predates position open")
                if row["stop_reason"] == "PROTECTIVE_STOP_TRIGGERED":
                    raise LedgerValidationError("protective stop is triggered; position must be closed")
                prior_close_events = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type IN ('POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED')"
                ).fetchall()
                for prior_close_event in prior_close_events:
                    close_payload = json.loads(prior_close_event["payload_json"])
                    if (
                        close_payload.get("position_id") == position_id
                        and str(prior_close_event["occurred_at"]) > timestamp
                    ):
                        raise LedgerValidationError(
                            "stop-update timestamp predates a previously recorded close event"
                        )
                prior_stop_updates = self._conn.execute(
                    "SELECT occurred_at, payload_json FROM ledger_events "
                    "WHERE event_type = 'POSITION_STOP_UPDATED'"
                ).fetchall()
                for prior_stop_event in prior_stop_updates:
                    prior_payload = json.loads(prior_stop_event["payload_json"])
                    if (prior_payload.get("position_id") == position_id
                            and str(prior_stop_event["occurred_at"]) > timestamp):
                        raise LedgerValidationError(
                            "stop-update timestamp predates a previously recorded stop update"
                        )
                entry = _decimal(row["entry_price"], "entry_price")
                old_stop = (
                    _decimal(row["stop_price"], "old_stop_price")
                    if row["stop_price"] is not None else None
                )
                side = str(row["side"])
                if old_stop is None:
                    if ((side == "LONG" and new_stop >= entry)
                            or (side == "SHORT" and new_stop <= entry)):
                        raise LedgerValidationError("initial protective stop is on the wrong side")
                elif reason.strip() == "PROTECTIVE_STOP_TRIGGERED":
                    if new_stop != old_stop:
                        raise LedgerValidationError("trigger latch must preserve the existing stop price")
                elif ((side == "LONG" and new_stop <= old_stop)
                        or (side == "SHORT" and new_stop >= old_stop)):
                    raise LedgerValidationError("protective stop may tighten but cannot loosen")

                payload = {
                    "position_id": position_id,
                    "old_stop_price": _fmt(old_stop) if old_stop is not None else None,
                    "new_stop_price": _fmt(new_stop),
                    "reason": reason.strip(),
                }
                self._insert_event_locked(
                    event_id, "POSITION_STOP_UPDATED", payload, timestamp
                )
                self._conn.execute(
                    "UPDATE positions SET stop_price = ?, stop_reason = ? WHERE position_id = ?",
                    (_fmt(new_stop), reason.strip(), position_id),
                )
                self._commit_write_locked(nested_transaction, "position_stop_update_write")
                return True
            except Exception:
                self._rollback_write_locked(nested_transaction, "position_stop_update_write")
                raise

    def record_risk_policy_config(
        self,
        *,
        event_id: str,
        config: Mapping[str, Any],
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Persist the immutable hard risk configuration for restart validation."""
        normalized = _normalize_risk_policy_config(config)
        payload = {
            "config": normalized,
            "fingerprint": hashlib.sha256(
                _canonical(normalized).encode("utf-8")
            ).hexdigest(),
        }
        timestamp = _utc_iso(occurred_at)
        with self._lock:
            nested_transaction = self._begin_write_locked("risk_policy_write")
            try:
                existing = self._existing_event(event_id)
                if existing is not None:
                    existing_type, existing_payload = existing
                    if existing_type == "RISK_POLICY_CONFIGURED" and existing_payload == payload:
                        if (
                            occurred_at is not None
                            and self._existing_event_timestamp(event_id) != timestamp
                        ):
                            raise LedgerValidationError(
                                "risk policy event ID was reused with a different timestamp"
                            )
                        self._rollback_write_locked(nested_transaction, "risk_policy_write")
                        return False
                    raise LedgerValidationError(
                        "risk policy configuration conflicts with the durable ledger"
                    )
                prior = self._conn.execute(
                    "SELECT event_id FROM ledger_events "
                    "WHERE event_type = 'RISK_POLICY_CONFIGURED' LIMIT 1"
                ).fetchone()
                if prior is not None:
                    raise LedgerValidationError(
                        "a different risk policy is already durable in this ledger"
                    )
                correlation_row = self._conn.execute(
                    "SELECT payload_json FROM ledger_events "
                    "WHERE event_type = 'CORRELATION_POLICY_CONFIGURED' LIMIT 1"
                ).fetchone()
                if normalized["correlation_limit"] > 0:
                    if correlation_row is None:
                        raise LedgerValidationError(
                            "enabled correlation limit requires a durable correlation-group policy"
                        )
                    correlation_payload = json.loads(correlation_row["payload_json"])
                    if correlation_payload.get("correlation_limit") != normalized["correlation_limit"]:
                        raise LedgerValidationError(
                            "risk and correlation policy limits do not match"
                        )
                elif correlation_row is not None:
                    raise LedgerValidationError(
                        "correlation-group policy exists while the risk policy disables correlation limits"
                    )
                stored_initial = self._meta("initial_balance")
                if stored_initial is None or Decimal(normalized["initial_balance"]) != _decimal(
                    stored_initial, "initial_balance"
                ):
                    raise LedgerValidationError(
                        "risk policy initial balance does not match account initialization"
                    )
                prior_risk_states = self._conn.execute(
                    "SELECT payload_json FROM ledger_events "
                    "WHERE event_type = 'RISK_STATE_SNAPSHOT'"
                ).fetchall()
                for risk_row in prior_risk_states:
                    risk_payload = json.loads(risk_row["payload_json"])
                    risk_state = risk_payload.get("state")
                    if not isinstance(risk_state, Mapping):
                        raise LedgerIntegrityError(
                            "existing risk-state snapshot is malformed"
                        )
                    _validate_risk_state_against_policy(
                        risk_state, normalized, LedgerValidationError
                    )
                self._insert_event_locked(
                    event_id, "RISK_POLICY_CONFIGURED", payload, timestamp
                )
                self._commit_write_locked(nested_transaction, "risk_policy_write")
                return True
            except Exception:
                self._rollback_write_locked(nested_transaction, "risk_policy_write")
                raise

    def record_correlation_policy_config(
        self,
        *,
        event_id: str,
        correlation_limit: int,
        groups: Mapping[str, str],
        occurred_at: Optional[str] = None,
    ) -> bool:
        """Persist the immutable operator correlation policy for restart validation."""
        if (
            isinstance(correlation_limit, bool)
            or not isinstance(correlation_limit, int)
            or correlation_limit <= 0
        ):
            raise LedgerValidationError("correlation_limit must be a positive integer")
        if not isinstance(groups, Mapping) or not groups:
            raise LedgerValidationError("correlation groups must be a non-empty mapping")
        normalized: dict[str, str] = {}
        for raw_symbol, raw_group in groups.items():
            if (
                not isinstance(raw_symbol, str) or not raw_symbol.strip()
                or raw_symbol != raw_symbol.strip().upper()
            ):
                raise LedgerValidationError("correlation group symbols must be normalized uppercase")
            if (
                not isinstance(raw_group, str) or not raw_group.strip()
                or raw_group != raw_group.strip().upper()
            ):
                raise LedgerValidationError("correlation group names must be normalized uppercase")
            if raw_symbol in normalized:
                raise LedgerValidationError("duplicate correlation group symbol")
            normalized[raw_symbol] = raw_group
        core = {
            "correlation_limit": correlation_limit,
            "groups": dict(sorted(normalized.items())),
        }
        payload = {
            **core,
            "fingerprint": hashlib.sha256(
                _canonical(core).encode("utf-8")
            ).hexdigest(),
        }
        timestamp = _utc_iso(occurred_at)
        with self._lock:
            nested_transaction = self._begin_write_locked("correlation_policy_write")
            try:
                existing = self._existing_event(event_id)
                if existing is not None:
                    existing_type, existing_payload = existing
                    if existing_type == "CORRELATION_POLICY_CONFIGURED" and existing_payload == payload:
                        if (
                            occurred_at is not None
                            and self._existing_event_timestamp(event_id) != timestamp
                        ):
                            raise LedgerValidationError(
                                "correlation policy event ID was reused with a different timestamp"
                            )
                        self._rollback_write_locked(
                            nested_transaction, "correlation_policy_write"
                        )
                        return False
                    raise LedgerValidationError(
                        "correlation policy configuration conflicts with the durable ledger"
                    )
                prior = self._conn.execute(
                    "SELECT event_id FROM ledger_events "
                    "WHERE event_type = 'CORRELATION_POLICY_CONFIGURED' LIMIT 1"
                ).fetchone()
                if prior is not None:
                    raise LedgerValidationError(
                        "a different correlation policy is already durable in this ledger"
                    )
                self._insert_event_locked(
                    event_id, "CORRELATION_POLICY_CONFIGURED", payload, timestamp
                )
                self._commit_write_locked(
                    nested_transaction, "correlation_policy_write"
                )
                return True
            except Exception:
                self._rollback_write_locked(
                    nested_transaction, "correlation_policy_write"
                )
                raise

    def record_risk_state(
        self,
        *,
        event_id: str,
        state: Mapping[str, Any],
        occurred_at: Optional[str] = None,
        operator_approved: bool = False,
    ) -> bool:
        """Append a durable risk snapshot and record a trusted caller approval assertion.

        The marker supports ledger replay; it is not cryptographic authentication or an
        identity claim. Remote approval must be authenticated before reaching this API.
        """
        if not isinstance(state, Mapping):
            raise LedgerValidationError("risk state must be a mapping")
        if not isinstance(operator_approved, bool):
            raise LedgerValidationError("operator_approved must be a boolean")
        payload = {"state": dict(state)}
        if operator_approved:
            payload["operator_approved"] = True
        state_payload = payload["state"]
        current_equity = _decimal(state_payload.get("current_equity"), "risk current_equity")
        peak_equity = _decimal(state_payload.get("peak_equity"), "risk peak_equity")
        daily_start_equity = _decimal(
            state_payload.get("daily_start_equity"), "risk daily_start_equity"
        )
        if (
            peak_equity < current_equity or peak_equity <= 0
            or daily_start_equity <= 0 or daily_start_equity > peak_equity
        ):
            raise LedgerValidationError("risk-state equity references are invalid")
        if (not isinstance(state_payload.get("emergency_stop_latched"), bool)
                or not isinstance(state_payload.get("daily_loss_paused"), bool)):
            raise LedgerValidationError("risk-state latch values must be booleans")
        raw_day = state_payload.get("utc_day")
        parsed_day = None
        if raw_day is not None:
            if not isinstance(raw_day, str):
                raise LedgerValidationError("risk-state UTC day must be an ISO date")
            try:
                parsed_day = date.fromisoformat(raw_day)
            except ValueError as exc:
                raise LedgerValidationError("risk-state UTC day is invalid") from exc
        raw_update = state_payload.get("last_update_at")
        if raw_update is not None:
            if not isinstance(raw_update, str):
                raise LedgerValidationError("risk-state last_update_at must be an ISO timestamp")
            try:
                parsed_update = datetime.fromisoformat(raw_update.replace("Z", "+00:00"))
                if parsed_update.tzinfo is None or parsed_update.utcoffset() is None:
                    raise ValueError("timezone is required")
                parsed_update = parsed_update.astimezone(timezone.utc)
            except ValueError as exc:
                raise LedgerValidationError("risk-state last_update_at is invalid") from exc
            if parsed_day is None or parsed_update.date() != parsed_day:
                raise LedgerValidationError("risk-state UTC day does not match last_update_at")
        timestamp = _utc_iso(occurred_at)
        with self._lock:
            nested_transaction = self._begin_write_locked("risk_state_write")
            try:
                policy_row = self._conn.execute(
                    "SELECT payload_json FROM ledger_events "
                    "WHERE event_type = 'RISK_POLICY_CONFIGURED' LIMIT 1"
                ).fetchone()
                if policy_row is not None:
                    policy_payload = json.loads(policy_row["payload_json"])
                    policy_config = policy_payload.get("config")
                    if isinstance(policy_config, Mapping):
                        _validate_risk_state_against_policy(
                            state_payload, policy_config, LedgerValidationError
                        )
                    else:
                        raise LedgerIntegrityError(
                            "durable risk policy configuration is malformed"
                        )
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    if existing_type == "RISK_STATE_SNAPSHOT" and existing_payload == payload:
                        if occurred_at is not None and self._existing_event_timestamp(event_id) != timestamp:
                            raise LedgerValidationError(
                                "event_id was reused with a different risk-state timestamp"
                            )
                        self._rollback_write_locked(nested_transaction, "risk_state_write")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")

                latest_row = self._conn.execute(
                    "SELECT payload_json FROM ledger_events "
                    "WHERE event_type = 'RISK_STATE_SNAPSHOT' "
                    "ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                if latest_row is not None:
                    latest_payload = json.loads(latest_row["payload_json"])
                    latest_state = latest_payload.get("state", {})
                    previous_day_raw = (
                        latest_state.get("utc_day") if isinstance(latest_state, dict) else None
                    )
                    incoming_day_raw = payload["state"].get("utc_day")
                    previous_raw = (
                        latest_state.get("last_update_at")
                        if isinstance(latest_state, dict) else None
                    )
                    incoming_raw = payload["state"].get("last_update_at")
                    if previous_raw is not None and incoming_raw is None:
                        raise LedgerValidationError(
                            "risk-state update timestamp cannot become unknown after being established"
                        )
                    incoming_time: Optional[datetime] = None
                    previous_time: Optional[datetime] = None
                    if incoming_raw is not None:
                        if not isinstance(incoming_raw, str):
                            raise LedgerValidationError(
                                "risk-state last_update_at must be an ISO timestamp"
                            )
                        try:
                            incoming_time = datetime.fromisoformat(
                                incoming_raw.replace("Z", "+00:00")
                            )
                            if incoming_time.tzinfo is None or incoming_time.utcoffset() is None:
                                raise ValueError("timezone is required")
                            incoming_time = incoming_time.astimezone(timezone.utc)
                            incoming_day = payload["state"].get("utc_day")
                            if (incoming_day is None
                                    or incoming_time.date().isoformat() != str(incoming_day)):
                                raise ValueError("UTC day does not match risk-state timestamp")
                        except ValueError as exc:
                            raise LedgerValidationError(
                                f"risk-state last_update_at is invalid: {exc}"
                            ) from exc
                        if previous_raw is not None:
                            try:
                                previous_time = datetime.fromisoformat(
                                    str(previous_raw).replace("Z", "+00:00")
                                )
                                if previous_time.tzinfo is None or previous_time.utcoffset() is None:
                                    raise ValueError("timezone is required")
                                previous_time = previous_time.astimezone(timezone.utc)
                            except ValueError as exc:
                                raise LedgerIntegrityError(
                                    "persisted risk-state last_update_at is invalid"
                                ) from exc
                            if incoming_time < previous_time:
                                raise LedgerValidationError(
                                    "risk-state last_update_at cannot move backwards"
                                )
                    _validate_risk_state_transition(
                        latest_state, payload["state"],
                        error_type=LedgerValidationError,
                        operator_approved=operator_approved,
                        same_timestamp=(
                            (previous_time is None and incoming_time is None)
                            or (previous_time is not None and incoming_time is not None
                                and incoming_time == previous_time)
                        ),
                    )

                self._insert_event_locked(
                    event_id, "RISK_STATE_SNAPSHOT", payload, timestamp
                )
                self._commit_write_locked(nested_transaction, "risk_state_write")
                return True
            except Exception:
                self._rollback_write_locked(nested_transaction, "risk_state_write")
                raise

    def latest_risk_state(self) -> Optional[dict[str, Any]]:
        """Return the most recently persisted risk state, if one exists."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT payload_json FROM ledger_events
                WHERE event_type = 'RISK_STATE_SNAPSHOT'
                ORDER BY sequence DESC LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        state = payload.get("state")
        return dict(state) if isinstance(state, dict) else None

    def record_funding_observation(
        self,
        *,
        event_id: str,
        symbol: str,
        funding_time_ms: int,
        funding_rate: Any,
        mark_price: Any,
        rate_type: str,
    ) -> bool:
        """Persist a validated exchange funding observation without changing accounting."""
        if not isinstance(event_id, str) or not event_id.strip():
            raise LedgerValidationError("funding observation event_id must be non-empty")
        if not isinstance(symbol, str) or not symbol.strip():
            raise LedgerValidationError("funding observation symbol must be non-empty")
        normalized_symbol = symbol.strip().upper()
        if isinstance(funding_time_ms, bool) or not isinstance(funding_time_ms, int) or funding_time_ms <= 0:
            raise LedgerValidationError("funding_time_ms must be a positive integer")
        rate = _decimal(funding_rate, "funding_rate")
        mark = _decimal(mark_price, "funding mark_price")
        if mark <= 0:
            raise LedgerValidationError("funding mark_price must be positive")
        if rate_type not in ("Regular", "Special"):
            raise LedgerValidationError("funding rate_type must be Regular or Special")
        expected_event_id = f"{normalized_symbol}:{funding_time_ms}"
        if event_id != expected_event_id:
            raise LedgerValidationError(
                "funding observation event_id must match SYMBOL:fundingTime"
            )
        try:
            timestamp = datetime.fromtimestamp(
                funding_time_ms / 1000, tz=timezone.utc
            ).isoformat(timespec="milliseconds")
        except (OverflowError, OSError, ValueError) as exc:
            raise LedgerValidationError(
                "funding_time_ms is outside the supported timestamp range"
            ) from exc
        timestamp = _utc_iso(timestamp)
        payload = {
            "symbol": normalized_symbol,
            "funding_time_ms": funding_time_ms,
            "funding_rate": _fmt(rate),
            "mark_price": _fmt(mark),
            "rate_type": rate_type,
        }
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._existing_event(event_id)
                if existing is not None:
                    existing_type, existing_payload = existing
                    if existing_type == "FUNDING_EVENT_OBSERVED" and existing_payload == payload:
                        if self._existing_event_timestamp(event_id) != timestamp:
                            raise LedgerValidationError(
                                "funding observation event_id was reused with a different timestamp"
                            )
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError(
                        "funding observation event_id was reused with different event content"
                    )
                self._insert_event_locked(
                    event_id, "FUNDING_EVENT_OBSERVED", payload, timestamp
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def audit_funding_observation_applications(self, event_id: str) -> dict[str, Any]:
        """Compare expected eligible position allocations with recorded applications."""
        reconciliation = self.reconcile_funding_observation(event_id)
        source_timestamp = self._existing_event_timestamp(event_id)
        expected_by_position = {
            item["position_id"]: Decimal(item["expected_cash_flow"])
            for item in reconciliation["eligible_positions"]
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, occurred_at, payload_json FROM ledger_events "
                "WHERE event_type = 'FUNDING_APPLIED' ORDER BY sequence"
            ).fetchall()
        linked: dict[str, list[dict[str, Any]]] = {}
        unlinked: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            position_id = payload.get("position_id")
            if payload.get("source_event_id") == event_id:
                linked.setdefault(str(position_id), []).append({
                    "event_id": str(row["event_id"]),
                    "occurred_at": str(row["occurred_at"]),
                    "payload": payload,
                })
            elif (
                payload.get("source_event_id") is None
                and str(row["occurred_at"]) == source_timestamp
                and position_id in expected_by_position
            ):
                unlinked.setdefault(str(position_id), []).append({
                    "event_id": str(row["event_id"]),
                    "payload": payload,
                })

        applied: list[dict[str, str]] = []
        unapplied: list[dict[str, str]] = []
        unlinked_applications: list[dict[str, str]] = []
        conflicts: list[dict[str, str]] = []
        applied_total = Decimal("0")
        unapplied_total = Decimal("0")
        for position_id, expected_amount in expected_by_position.items():
            applications = linked.get(position_id, [])
            if len(applications) > 1:
                conflicts.append({
                    "position_id": position_id,
                    "reason": "MULTIPLE_APPLICATIONS",
                })
                continue
            if not applications:
                if unlinked.get(position_id):
                    unlinked_applications.append({
                        "position_id": position_id,
                        "event_id": unlinked[position_id][0]["event_id"],
                        "reason": "APPLICATION_MISSING_SOURCE_LINK",
                    })
                else:
                    unapplied.append({
                        "position_id": position_id,
                        "expected_cash_flow": _fmt(expected_amount),
                    })
                    unapplied_total += expected_amount
                continue
            application = applications[0]
            payload = application["payload"]
            amount = _decimal(payload.get("amount"), "applied funding amount")
            details = payload.get("settlement_details")
            if (
                amount != expected_amount
                or not isinstance(details, Mapping)
                or details.get("cash_flow") != _fmt(expected_amount)
            ):
                conflicts.append({
                    "position_id": position_id,
                    "event_id": application["event_id"],
                    "reason": "APPLICATION_AMOUNT_OR_METADATA_MISMATCH",
                })
                continue
            applied.append({
                "position_id": position_id,
                "event_id": application["event_id"],
                "cash_flow": _fmt(amount),
            })
            applied_total += amount

        unexpected = sorted(set(linked) - set(expected_by_position))
        for position_id in unexpected:
            conflicts.append({
                "position_id": position_id,
                "reason": "APPLICATION_FOR_INELIGIBLE_POSITION",
            })
        return {
            "event_id": event_id,
            "symbol": reconciliation["symbol"],
            "funding_time_ms": reconciliation["funding_time_ms"],
            "eligible_position_count": len(expected_by_position),
            "applied_position_count": len(applied),
            "unapplied_position_count": len(unapplied),
            "applied_cash_flow_total": _fmt(applied_total),
            "unapplied_expected_cash_flow_total": _fmt(unapplied_total),
            "applied": applied,
            "unapplied": unapplied,
            "unlinked_applications": unlinked_applications,
            "conflicts": conflicts,
            "ambiguous_position_boundaries": reconciliation["excluded_positions"],
            "accounting_changed": False,
        }

    def reconcile_funding_observations(
        self,
        *,
        symbol: str,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        expected_event_times_ms: Optional[list[int]] = None,
    ) -> dict[str, Any]:
        """Reconcile staged funding events in a window without applying cash flows.

        Missing-event detection is only definitive when the caller supplies an
        independently sourced expected timestamp list; funding intervals vary.
        """
        if not isinstance(symbol, str) or not symbol.strip():
            raise LedgerValidationError("funding reconciliation symbol must be non-empty")
        normalized_symbol = symbol.strip().upper()
        for field, value in (("start_time_ms", start_time_ms), ("end_time_ms", end_time_ms)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise LedgerValidationError(f"{field} must be a non-negative integer")
        if start_time_ms is not None and end_time_ms is not None and start_time_ms > end_time_ms:
            raise LedgerValidationError("start_time_ms cannot exceed end_time_ms")
        expected: Optional[list[int]] = None
        if expected_event_times_ms is not None:
            if not isinstance(expected_event_times_ms, list):
                raise LedgerValidationError("expected_event_times_ms must be a list")
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in expected_event_times_ms
            ):
                raise LedgerValidationError("expected event timestamps must be non-negative integers")
            if expected_event_times_ms != sorted(set(expected_event_times_ms)):
                raise LedgerValidationError("expected event timestamps must be unique and ascending")
            expected = list(expected_event_times_ms)
            if any(
                (start_time_ms is not None and value < start_time_ms)
                or (end_time_ms is not None and value > end_time_ms)
                for value in expected
            ):
                raise LedgerValidationError("expected event timestamp is outside the requested window")
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, payload_json FROM ledger_events "
                "WHERE event_type = 'FUNDING_EVENT_OBSERVED' ORDER BY occurred_at, sequence"
            ).fetchall()
        selected: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("symbol") != normalized_symbol:
                continue
            event_time = payload.get("funding_time_ms")
            if (
                (start_time_ms is not None and event_time < start_time_ms)
                or (end_time_ms is not None and event_time > end_time_ms)
            ):
                continue
            selected.append((str(row["event_id"]), payload))
        timestamp_counts: dict[int, int] = {}
        for _, payload in selected:
            event_time = int(payload["funding_time_ms"])
            timestamp_counts[event_time] = timestamp_counts.get(event_time, 0) + 1
        duplicates = sorted(
            event_time for event_time, count in timestamp_counts.items() if count > 1
        )
        reports = [
            self.reconcile_funding_observation(event_id)
            for event_id, _ in selected
        ]
        missing = (
            [value for value in expected if value not in timestamp_counts]
            if expected is not None else None
        )
        ambiguous_count = sum(
            1 for report in reports
            for item in report["excluded_positions"]
            if item["reason"] == "AMBIGUOUS_EVENT_TIMESTAMP"
        )
        eligible_count = sum(
            len(report["eligible_positions"]) for report in reports
        )
        return {
            "symbol": normalized_symbol,
            "start_time_ms": start_time_ms,
            "end_time_ms": end_time_ms,
            "observed_event_count": len(reports),
            "duplicate_source_timestamps_ms": duplicates,
            "missing_expected_timestamps_ms": missing,
            "gap_detection_supported": expected is not None,
            "coverage_complete": (
                not missing and not duplicates if expected is not None else None
            ),
            "eligible_position_allocations": eligible_count,
            "ambiguous_position_boundaries": ambiguous_count,
            "events": reports,
            "accounting_changed": False,
        }

    def reconcile_funding_observation(self, event_id: str) -> dict[str, Any]:
        """Return a read-only per-position funding allocation report for one observation."""
        if not isinstance(event_id, str) or not event_id.strip():
            raise LedgerValidationError("funding observation event_id must be non-empty")
        event = self.get_event(event_id)
        if event is None or event["event_type"] != "FUNDING_EVENT_OBSERVED":
            raise LedgerValidationError("funding observation event does not exist")
        payload = event["payload"]
        symbol = str(payload["symbol"])
        funding_at = str(event["occurred_at"])
        rate = _decimal(payload["funding_rate"], "observed funding rate")
        mark = _decimal(payload["mark_price"], "observed funding mark price")
        eligible: list[dict[str, str]] = []
        excluded: list[dict[str, str]] = []
        with self._lock:
            positions = self._conn.execute(
                "SELECT position_id, side FROM positions WHERE symbol = ? ORDER BY opened_at, position_id",
                (symbol,),
            ).fetchall()
        for row in positions:
            position_id = str(row["position_id"])
            try:
                signed_qty = self.signed_position_quantity_at(
                    position_id=position_id, at=funding_at
                )
            except LedgerValidationError as exc:
                message = str(exc)
                if "predates position open" in message:
                    reason = "NOT_OPEN_YET"
                elif "ties position open" in message or "ties a position close" in message:
                    reason = "AMBIGUOUS_EVENT_TIMESTAMP"
                elif "not open at the funding timestamp" in message:
                    reason = "NOT_OPEN_AT_EVENT"
                else:
                    reason = "INVALID_POSITION_HISTORY"
                excluded.append({"position_id": position_id, "reason": reason})
                continue
            cash_flow = -(signed_qty * mark * rate)
            eligible.append({
                "position_id": position_id,
                "side": str(row["side"]),
                "signed_position_qty": _fmt(signed_qty),
                "expected_cash_flow": _fmt(cash_flow),
            })
        return {
            "event_id": event_id,
            "symbol": symbol,
            "funding_time_ms": int(payload["funding_time_ms"]),
            "funding_rate": _fmt(rate),
            "mark_price": _fmt(mark),
            "rate_type": str(payload["rate_type"]),
            "eligible_positions": eligible,
            "excluded_positions": excluded,
            "accounting_changed": False,
        }

    def record_funding(
        self,
        *,
        event_id: str,
        amount: Any,
        position_id: Optional[str] = None,
        occurred_at: Optional[str] = None,
        settlement_details: Optional[Mapping[str, Any]] = None,
        source_event_id: Optional[str] = None,
    ) -> bool:
        """Record signed funding cash flow; optionally link it to a staged source event."""
        funding = _decimal(amount, "funding amount")
        timestamp = _utc_iso(occurred_at)
        if settlement_details is not None and position_id is None:
            raise LedgerValidationError("settled funding metadata requires a position_id")
        if source_event_id is not None and (
            not isinstance(source_event_id, str) or not source_event_id.strip()
            or settlement_details is None or position_id is None
        ):
            raise LedgerValidationError(
                "source_event_id requires a position_id and settlement_details"
            )
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                normalized_settlement = None
                if settlement_details is not None:
                    signed_qty = self.signed_position_quantity_at(
                        position_id=position_id, at=timestamp
                    )
                    normalized_settlement = _normalize_settled_funding_details(
                        settlement_details,
                        expected_signed_qty=signed_qty,
                        expected_cash_flow=funding,
                    )
                source_payload = None
                if source_event_id is not None:
                    source_row = self._conn.execute(
                        "SELECT event_type, occurred_at, payload_json FROM ledger_events WHERE event_id = ?",
                        (source_event_id,),
                    ).fetchone()
                    if source_row is None or source_row["event_type"] != "FUNDING_EVENT_OBSERVED":
                        raise LedgerValidationError("source funding observation does not exist")
                    source_payload = json.loads(source_row["payload_json"])
                    position_symbol_row = self._conn.execute(
                        "SELECT symbol FROM positions WHERE position_id = ?",
                        (position_id,),
                    ).fetchone()
                    if position_symbol_row is None:
                        raise LedgerValidationError("funding position does not exist")
                    if (
                        str(source_row["occurred_at"]) != timestamp
                        or source_payload.get("symbol") != str(position_symbol_row["symbol"])
                        or normalized_settlement["funding_rate"] != source_payload.get("funding_rate")
                        or normalized_settlement["mark_price"] != source_payload.get("mark_price")
                        or normalized_settlement["rate_type"] != source_payload.get("rate_type")
                    ):
                        raise LedgerValidationError(
                            "settlement details do not match the staged source event"
                        )
                existing_event = self._existing_event(event_id)
                if existing_event is not None:
                    existing_type, existing_payload = existing_event
                    duplicate_payload = {
                        "position_id": position_id,
                        "amount": _fmt(funding),
                        "cash_delta": _fmt(funding),
                    }
                    if normalized_settlement is not None:
                        duplicate_payload["settlement_details"] = normalized_settlement
                    if source_event_id is not None:
                        duplicate_payload["source_event_id"] = source_event_id
                    if existing_type == "FUNDING_APPLIED" and existing_payload == duplicate_payload:
                        existing_timestamp = self._conn.execute(
                            "SELECT occurred_at FROM ledger_events WHERE event_id = ?",
                            (event_id,),
                        ).fetchone()["occurred_at"]
                        if occurred_at is not None and str(existing_timestamp) != timestamp:
                            raise LedgerValidationError(
                                "event_id was reused with a different funding timestamp"
                            )
                        self._conn.execute("ROLLBACK")
                        return False
                    raise LedgerValidationError("event_id was reused with different event content")
                if source_event_id is not None:
                    existing_applications = self._conn.execute(
                        "SELECT payload_json FROM ledger_events WHERE event_type = 'FUNDING_APPLIED'"
                    ).fetchall()
                    for application in existing_applications:
                        prior_payload = json.loads(application["payload_json"])
                        if (
                            prior_payload.get("source_event_id") == source_event_id
                            and prior_payload.get("position_id") == position_id
                        ):
                            raise LedgerValidationError(
                                "staged funding event was already applied to this position"
                            )
                if position_id is not None:
                    row = self._conn.execute(
                        "SELECT funding_total, status, opened_at, closed_at "
                        "FROM positions WHERE position_id = ?",
                        (position_id,),
                    ).fetchone()
                    if row is None:
                        raise LedgerValidationError("funding position does not exist")
                    if timestamp < str(row["opened_at"]):
                        raise LedgerValidationError("funding timestamp predates position open")
                    closed_at = row["closed_at"]
                    if closed_at is not None and timestamp > str(closed_at):
                        raise LedgerValidationError("funding timestamp follows position close")
                    if row["status"] not in ("OPEN", "CLOSED"):
                        raise LedgerValidationError("funding position has an invalid status")
                    new_funding = _decimal(row["funding_total"], "funding_total") + funding
                    self._conn.execute(
                        "UPDATE positions SET funding_total = ? WHERE position_id = ?",
                        (_fmt(new_funding), position_id),
                    )
                payload = {
                    "position_id": position_id,
                    "amount": _fmt(funding),
                    "cash_delta": _fmt(funding),
                }
                if settlement_details is not None:
                    payload["settlement_details"] = normalized_settlement
                if source_event_id is not None:
                    payload["source_event_id"] = source_event_id
                self._insert_event_locked(event_id, "FUNDING_APPLIED", payload, timestamp)
                state = self._conn.execute(
                    """
                    SELECT cash, realized_net_pnl
                    FROM account_state WHERE account_id = ?
                    """,
                    (self.account_id,),
                ).fetchone()
                cash = _decimal(state["cash"], "account cash") + funding
                realized = _decimal(state["realized_net_pnl"], "realized_net_pnl") + funding
                self._conn.execute(
                    """
                    UPDATE account_state
                    SET cash = ?, realized_net_pnl = ?
                    WHERE account_id = ?
                    """,
                    (_fmt(cash), _fmt(realized), self.account_id),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def apply_funding_observation(
        self,
        *,
        event_id: str,
        source_event_id: str,
        position_id: str,
    ) -> bool:
        """Explicitly apply one staged exchange event to one eligible position."""
        source = self.get_event(source_event_id)
        if source is None or source["event_type"] != "FUNDING_EVENT_OBSERVED":
            raise LedgerValidationError("source funding observation does not exist")
        source_payload = source["payload"]
        signed_qty = self.signed_position_quantity_at(
            position_id=position_id, at=source["occurred_at"]
        )
        rate = _decimal(source_payload["funding_rate"], "observed funding rate")
        mark = _decimal(source_payload["mark_price"], "observed funding mark price")
        cash_flow = -(signed_qty * mark * rate)
        settlement_details = {
            "funding_rate": _fmt(rate),
            "mark_price": _fmt(mark),
            "rate_type": source_payload["rate_type"],
            "signed_position_qty": _fmt(signed_qty),
            "cash_flow": _fmt(cash_flow),
        }
        return self.record_funding(
            event_id=event_id,
            amount=cash_flow,
            position_id=position_id,
            occurred_at=source["occurred_at"],
            settlement_details=settlement_details,
            source_event_id=source_event_id,
        )

    def snapshot(self, mark_prices: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        """Return an account projection; equity is None if any open mark is missing."""
        marks = {
            str(symbol).upper(): _decimal(value, f"mark price for {symbol}")
            for symbol, value in (mark_prices or {}).items()
        }
        for symbol, price in marks.items():
            if price <= 0:
                raise LedgerValidationError(f"mark price for {symbol} must be positive")

        with self._lock:
            # The account summary and open-position projection must come from
            # one SQLite read snapshot. In autocommit mode, a second process
            # could commit between these SELECTs and produce a mixed-time view.
            owns_transaction = not self._conn.in_transaction
            if owns_transaction:
                self._conn.execute("BEGIN")
            try:
                state = self._conn.execute(
                    "SELECT * FROM account_state WHERE account_id = ?",
                    (self.account_id,),
                ).fetchone()
                rows = self._conn.execute(
                    "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at, position_id"
                ).fetchall()
                if owns_transaction:
                    self._conn.execute("COMMIT")
            except Exception:
                if owns_transaction and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        initial = _decimal(state["initial_balance"], "initial_balance")
        cash = _decimal(state["cash"], "cash")
        realized = _decimal(state["realized_net_pnl"], "realized_net_pnl")
        total_fees = _decimal(state["total_fees"], "total_fees")
        gross_unrealized = Decimal("0")
        net_unrealized = Decimal("0")
        missing: list[str] = []
        open_positions: list[dict[str, Any]] = []

        for row in rows:
            symbol = str(row["symbol"])
            entry = _decimal(row["entry_price"], "entry_price")
            qty = _decimal(row["remaining_qty"], "remaining_qty")
            remaining_entry_fee = _decimal(
                row["remaining_entry_fee"], "remaining_entry_fee"
            )
            stop = (
                _decimal(row["stop_price"], "stop_price")
                if row["stop_price"] is not None else None
            )
            if stop is None:
                stop_risk = None
            elif row["side"] == "LONG":
                stop_risk = max(Decimal("0"), entry - stop) * qty
            else:
                stop_risk = max(Decimal("0"), stop - entry) * qty
            mark = marks.get(symbol)
            if mark is None:
                missing.append(symbol)
                gross_pnl = None
                net_pnl = None
            else:
                if row["side"] == "LONG":
                    gross_pnl = (mark - entry) * qty
                else:
                    gross_pnl = (entry - mark) * qty
                net_pnl = gross_pnl - remaining_entry_fee
                gross_unrealized += gross_pnl
                net_unrealized += net_pnl
            position_realized_net = (
                _decimal(row["realized_gross_pnl"], "realized_gross_pnl")
                - _decimal(row["entry_fee_total"], "entry_fee_total")
                - _decimal(row["exit_fees"], "exit_fees")
                + _decimal(row["funding_total"], "funding_total")
            )
            position_lifetime_net = (
                position_realized_net + gross_pnl
                if gross_pnl is not None else None
            )
            open_positions.append(
                {
                    "position_id": str(row["position_id"]),
                    "symbol": symbol,
                    "side": str(row["side"]),
                    "entry_price": _fmt(entry),
                    "remaining_qty": _fmt(qty),
                    "stop_price": _fmt(stop) if stop is not None else None,
                    "stop_reason": row["stop_reason"],
                    "stop_risk_usdt": _fmt(stop_risk) if stop_risk is not None else None,
                    "mark_price": _fmt(mark) if mark is not None else None,
                    "gross_unrealized_pnl": _fmt(gross_pnl) if gross_pnl is not None else None,
                    "unrealized_net_pnl": _fmt(net_pnl) if net_pnl is not None else None,
                    "realized_net_pnl": _fmt(position_realized_net),
                    "lifetime_net_pnl": _fmt(position_lifetime_net) if position_lifetime_net is not None else None,
                    "remaining_entry_fee": _fmt(remaining_entry_fee),
                    "funding_total": str(row["funding_total"]),
                }
            )

        complete_marks = not missing
        equity = cash + gross_unrealized if complete_marks else None
        total_pnl = equity - initial if equity is not None else None
        return {
            "account_id": self.account_id,
            "initial_balance": _fmt(initial),
            "cash": _fmt(cash),
            "realized_net_pnl": _fmt(realized),
            "unrealized_net_pnl": _fmt(net_unrealized) if complete_marks else None,
            "unrealized_gross_pnl": _fmt(gross_unrealized) if complete_marks else None,
            "equity": _fmt(equity) if equity is not None else None,
            "total_pnl": _fmt(total_pnl) if total_pnl is not None else None,
            "total_fees": _fmt(total_fees),
            "open_position_count": len(rows),
            "open_positions": open_positions,
            "missing_mark_symbols": sorted(set(missing)),
            "accounting_complete": complete_marks,
        }

    def reconcile_cash(
        self,
        external_cash: Any,
        tolerance: Any = "0.00000001",
    ) -> dict[str, str | bool]:
        """Compare a legacy/external cash value with the ledger projection."""
        external = _decimal(external_cash, "external_cash")
        allowed = _decimal(tolerance, "tolerance")
        if allowed < 0:
            raise LedgerValidationError("tolerance cannot be negative")
        with self._lock:
            row = self._conn.execute(
                "SELECT cash FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
        ledger_cash = _decimal(row["cash"], "ledger cash")
        difference = external - ledger_cash
        return {
            "matches": abs(difference) <= allowed,
            "ledger_cash": _fmt(ledger_cash),
            "external_cash": _fmt(external),
            "difference": _fmt(difference),
            "tolerance": _fmt(allowed),
        }

    def get_event(self, event_id: str) -> Optional[dict[str, Any]]:
        """Read one immutable ledger event by its idempotency key."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT sequence, event_id, event_type, occurred_at,
                       payload_json, prev_hash AS previous_hash, event_hash
                FROM ledger_events WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "sequence": int(row["sequence"]),
            "event_id": str(row["event_id"]),
            "event_type": str(row["event_type"]),
            "occurred_at": str(row["occurred_at"]),
            "payload": json.loads(row["payload_json"]),
            "previous_hash": str(row["previous_hash"]),
            "event_hash": str(row["event_hash"]),
        }

    @property
    def event_head_hash(self) -> str:
        """Return the latest event hash from the caller's current read snapshot."""
        with self._lock:
            row = self._conn.execute(
                "SELECT event_hash FROM ledger_events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            return str(row["event_hash"]) if row is not None else _ZERO_HASH

    def events(self) -> list[dict[str, Any]]:
        """Return a read-only copy of the ordered event stream."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ledger_events ORDER BY sequence"
            ).fetchall()
        return [
            {
                "sequence": int(row["sequence"]),
                "event_id": str(row["event_id"]),
                "account_id": str(row["account_id"]),
                "event_type": str(row["event_type"]),
                "occurred_at": str(row["occurred_at"]),
                "payload": json.loads(row["payload_json"]),
                "prev_hash": str(row["prev_hash"]),
                "event_hash": str(row["event_hash"]),
            }
            for row in rows
        ]

    def signed_position_quantity_at(
        self,
        *,
        position_id: str,
        at: str,
    ) -> Decimal:
        """Return signed position quantity held at an unambiguous event timestamp.

        The calculation replays the position's opening and close quantities by
        event time, not current remaining quantity. Exact timestamp ties with
        an open/close event are rejected because event ordering at settlement
        precision is ambiguous.
        """
        if not isinstance(position_id, str) or not position_id.strip():
            raise LedgerValidationError("position_id must be a non-empty string")
        timestamp = _utc_iso(at)
        with self._lock:
            rows = self._conn.execute(
                "SELECT sequence, event_type, occurred_at, payload_json "
                "FROM ledger_events WHERE event_type IN "
                "('POSITION_OPENED', 'POSITION_PARTIALLY_CLOSED', 'POSITION_CLOSED') "
                "ORDER BY occurred_at, sequence"
            ).fetchall()
        opening = None
        closes = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("position_id") != position_id:
                continue
            if row["event_type"] == "POSITION_OPENED":
                if opening is not None:
                    raise LedgerIntegrityError("Position has multiple opening events")
                opening = (str(row["occurred_at"]), payload)
            else:
                closes.append((str(row["occurred_at"]), int(row["sequence"]), payload))
        if opening is None:
            raise LedgerValidationError("position does not exist in the ledger")
        opened_at, open_payload = opening
        if timestamp < opened_at:
            raise LedgerValidationError("funding timestamp predates position open")
        if timestamp == opened_at:
            raise LedgerValidationError("funding timestamp ties position open; quantity is ambiguous")
        side = open_payload.get("side")
        if side not in ("LONG", "SHORT"):
            raise LedgerIntegrityError("Position opening side is invalid")
        remaining = _decimal(open_payload.get("qty"), "opening quantity")
        if remaining <= 0:
            raise LedgerIntegrityError("Position opening quantity is invalid")
        for close_at, _, payload in closes:
            if close_at < opened_at:
                raise LedgerIntegrityError("Position close predates position open")
            if close_at == timestamp:
                raise LedgerValidationError("funding timestamp ties a position close; quantity is ambiguous")
            if close_at > timestamp:
                break
            close_qty = _decimal(payload.get("qty"), "historical close quantity")
            if close_qty <= 0 or close_qty > remaining:
                raise LedgerIntegrityError("Historical close quantity is inconsistent")
            remaining -= close_qty
        if remaining <= 0:
            raise LedgerValidationError("position was not open at the funding timestamp")
        return remaining if side == "LONG" else -remaining

    def verify_integrity(self) -> bool:
        """Verify events and projections against one consistent SQLite read view."""
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            if owns_transaction:
                self._conn.execute("BEGIN")
            try:
                result = self._verify_integrity_locked()
                if owns_transaction:
                    self._conn.execute("COMMIT")
                return result
            except Exception:
                if owns_transaction and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _verify_integrity_locked(self) -> bool:
        """Replay the event chain and compare every projection within the caller's read view."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ledger_events ORDER BY sequence"
            ).fetchall()
            meta_balance = self._meta("initial_balance")
            if meta_balance is None:
                raise LedgerIntegrityError("Initial balance metadata is missing")
            initial = _decimal(meta_balance, "initial_balance")
            if not rows:
                raise LedgerIntegrityError("Ledger has no initialization event")

            if rows[0]["event_type"] != "ACCOUNT_INITIALIZED":
                raise LedgerIntegrityError("Account initialization must be the first ledger event")
            previous_hash = _ZERO_HASH
            replayed_positions: dict[str, dict[str, Any]] = {}
            cash = initial
            realized = Decimal("0")
            total_fees = Decimal("0")
            init_count = 0
            previous_risk_state_update_at: Optional[datetime] = None
            previous_risk_state: Optional[dict[str, Any]] = None
            applied_funding_sources: set[tuple[str, str]] = set()
            used_close_execution_contexts: set[str] = set()
            used_execution_book_sides: set[tuple[str, str]] = set()
            correlation_policy_config: Optional[dict[str, Any]] = None
            risk_policy_config: Optional[dict[str, Any]] = None
            risk_states_for_policy: list[dict[str, Any]] = []

            for row in rows:
                if row["account_id"] != self.account_id:
                    raise LedgerIntegrityError("Event belongs to a different account")
                if row["prev_hash"] != previous_hash:
                    raise LedgerIntegrityError("Ledger hash-chain predecessor mismatch")
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError) as exc:
                    raise LedgerIntegrityError("Event payload is not valid JSON") from exc
                body = {
                    "account_id": self.account_id,
                    "event_id": row["event_id"],
                    "event_type": row["event_type"],
                    "occurred_at": row["occurred_at"],
                    "payload": payload,
                }
                expected_hash = hashlib.sha256(
                    (previous_hash + _canonical(body)).encode("utf-8")
                ).hexdigest()
                if expected_hash != row["event_hash"]:
                    raise LedgerIntegrityError("Ledger event hash mismatch")
                previous_hash = str(row["event_hash"])

                event_type = str(row["event_type"])
                if event_type == "ACCOUNT_INITIALIZED":
                    init_count += 1
                    if init_count != 1 or row["sequence"] != rows[0]["sequence"]:
                        raise LedgerIntegrityError("Account initialization event is out of order")
                    event_balance = _decimal(payload.get("initial_balance"), "event initial_balance")
                    if event_balance != initial:
                        raise LedgerIntegrityError("Initial balance event does not match metadata")
                    continue

                if event_type == "POSITION_OPENED":
                    position_id = str(payload["position_id"])
                    if position_id in replayed_positions:
                        raise LedgerIntegrityError("Duplicate position-open event")
                    position_side = payload.get("side")
                    if position_side not in ("LONG", "SHORT"):
                        raise LedgerIntegrityError("Position-open side must be LONG or SHORT")
                    fee = _decimal(payload["entry_fee"], "entry_fee")
                    quantity = _decimal(payload["qty"], "qty")
                    requested_quantity = _decimal(
                        payload.get("requested_qty", payload["qty"]), "requested entry qty"
                    )
                    executable_quantity = _decimal(
                        payload.get("executable_qty", requested_quantity),
                        "executable entry qty",
                    )
                    unfilled_quantity = _decimal(
                        payload.get("unfilled_qty", requested_quantity - quantity),
                        "unfilled entry qty",
                    )
                    chunks = _normalize_execution_chunks(
                        payload.get("execution_chunks"), executable_quantity, LedgerIntegrityError
                    )
                    if (
                        requested_quantity < quantity
                        or executable_quantity < quantity
                        or executable_quantity > requested_quantity
                        or unfilled_quantity != requested_quantity - quantity
                    ):
                        raise LedgerIntegrityError("Entry-event requested, executable, and filled quantities do not reconcile")
                    raw_requested_notional = payload.get("requested_notional")
                    if raw_requested_notional is not None and _decimal(raw_requested_notional, "requested_notional") <= 0:
                        raise LedgerIntegrityError("Entry-event requested notional is invalid")
                    entry_price = _decimal(payload["entry_price"], "entry_price")
                    normalized_order_fills = _normalize_execution_order_fills(
                        payload.get("execution_order_fills"),
                        chunks,
                        quantity,
                        entry_price,
                        fee,
                        LedgerIntegrityError,
                    )
                    execution_context = _normalize_execution_context(
                        payload.get("execution_context"),
                        LedgerIntegrityError,
                        expected_symbol=payload["symbol"],
                    )
                    _normalize_execution_context_fingerprint(
                        payload.get("execution_context_fingerprint"),
                        execution_context,
                        LedgerIntegrityError,
                    )
                    _validate_execution_fill_against_market_snapshot(
                        execution_context, normalized_order_fills, position_side,
                        opening=True, occurred_at=str(row["occurred_at"]),
                        error_type=LedgerIntegrityError,
                    )
                    open_snapshot_fingerprint = _execution_market_snapshot_fingerprint(
                        execution_context
                    )
                    if open_snapshot_fingerprint is not None:
                        book_side_key = (
                            open_snapshot_fingerprint,
                            _execution_book_side(position_side, opening=True),
                        )
                        if book_side_key in used_execution_book_sides:
                            raise LedgerIntegrityError(
                                "Captured order-book side was reused across paper executions"
                            )
                        used_execution_book_sides.add(book_side_key)
                    raw_stop = payload.get("stop_price")
                    stop_price = _decimal(raw_stop, "stop_price") if raw_stop is not None else None
                    _normalize_risk_decision_context(
                        payload.get("risk_decision_context"),
                        symbol=str(payload["symbol"]), side=position_side,
                        stop_price=stop_price, requested_qty=requested_quantity,
                        filled_qty=quantity,
                        requested_notional=(
                            _decimal(raw_requested_notional, "requested_notional")
                            if raw_requested_notional is not None else None
                        ),
                        entry_price=entry_price, entry_fee=fee,
                        execution_context=execution_context,
                        trusted_risk_config=risk_policy_config,
                        trusted_risk_state=previous_risk_state,
                        error_type=LedgerIntegrityError,
                    )
                    if _decimal(payload["cash_delta"], "open cash_delta") != -fee:
                        raise LedgerIntegrityError("Position-open cash delta does not reconcile")
                    if quantity <= 0 or entry_price <= 0 or fee < 0:
                        raise LedgerIntegrityError("Position-open quantity, price, or fee is invalid")
                    if stop_price is not None and (
                        stop_price <= 0
                        or (payload["side"] == "LONG" and stop_price >= entry_price)
                        or (payload["side"] == "SHORT" and stop_price <= entry_price)
                    ):
                        raise LedgerIntegrityError("Initial protective stop is invalid")
                    replayed_positions[position_id] = {
                        "position_id": position_id,
                        "symbol": str(payload["symbol"]),
                        "side": str(payload["side"]),
                        "stop_price": stop_price,
                        "stop_reason": None,
                        "entry_price": entry_price,
                        "original_qty": quantity,
                        "remaining_qty": quantity,
                        "entry_fee_total": fee,
                        "remaining_entry_fee": fee,
                        "realized_gross_pnl": Decimal("0"),
                        "exit_fees": Decimal("0"),
                        "funding_total": Decimal("0"),
                        "status": "OPEN",
                        "opened_at": str(row["occurred_at"]),
                        "closed_at": None,
                        "last_funding_at": None,
                        "last_stop_update_at": None,
                        "last_close_at": None,
                    }
                    cash -= fee
                    total_fees += fee
                    continue

                if event_type in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED"):
                    position_id = str(payload["position_id"])
                    position = replayed_positions.get(position_id)
                    if position is None or position["status"] != "OPEN":
                        raise LedgerIntegrityError("Close event references a non-open position")
                    close_at = str(row["occurred_at"])
                    if close_at < position["opened_at"]:
                        raise LedgerIntegrityError("Close event predates position open")
                    if (
                        position["last_close_at"] is not None
                        and close_at < position["last_close_at"]
                    ):
                        raise LedgerIntegrityError("Close-event timestamps moved backwards")
                    last_funding_at = position["last_funding_at"]
                    if last_funding_at is not None and close_at < last_funding_at:
                        raise LedgerIntegrityError("Close event predates an applied funding event")
                    last_stop_update_at = position["last_stop_update_at"]
                    if last_stop_update_at is not None and close_at < last_stop_update_at:
                        raise LedgerIntegrityError("Close event predates an applied stop update")
                    quantity = _decimal(payload["qty"], "close qty")
                    requested_quantity = _decimal(
                        payload.get("requested_qty", payload["qty"]), "requested close qty"
                    )
                    executable_quantity = _decimal(
                        payload.get("executable_qty", requested_quantity),
                        "executable close qty",
                    )
                    unfilled_quantity = _decimal(
                        payload.get("unfilled_qty", requested_quantity - quantity),
                        "unfilled close qty",
                    )
                    close_all = payload.get("close_all", False)
                    if not isinstance(close_all, bool):
                        raise LedgerIntegrityError("Close-event close_all flag is invalid")
                    chunks = _normalize_execution_chunks(
                        payload.get("execution_chunks"), executable_quantity, LedgerIntegrityError
                    )
                    if (
                        requested_quantity < quantity
                        or executable_quantity < quantity
                        or executable_quantity > requested_quantity
                        or unfilled_quantity != requested_quantity - quantity
                    ):
                        raise LedgerIntegrityError("Close-event requested, executable, and filled quantities do not reconcile")
                    exit_price = _decimal(payload["exit_price"], "exit_price")
                    exit_fee = _decimal(payload["exit_fee"], "exit_fee")
                    normalized_order_fills = _normalize_execution_order_fills(
                        payload.get("execution_order_fills"),
                        chunks,
                        quantity,
                        exit_price,
                        exit_fee,
                        LedgerIntegrityError,
                    )
                    execution_context = _normalize_execution_context(
                        payload.get("execution_context"),
                        LedgerIntegrityError,
                        expected_symbol=position["symbol"],
                    )
                    close_execution_fingerprint = _normalize_execution_context_fingerprint(
                        payload.get("execution_context_fingerprint"),
                        execution_context,
                        LedgerIntegrityError,
                    )
                    _validate_execution_fill_against_market_snapshot(
                        execution_context, normalized_order_fills, position["side"],
                        opening=False, occurred_at=close_at,
                        error_type=LedgerIntegrityError,
                    )
                    close_snapshot_fingerprint = _execution_market_snapshot_fingerprint(
                        execution_context
                    )
                    if close_snapshot_fingerprint is not None:
                        book_side_key = (
                            close_snapshot_fingerprint,
                            _execution_book_side(position["side"], opening=False),
                        )
                        if book_side_key in used_execution_book_sides:
                            raise LedgerIntegrityError(
                                "Captured order-book side was reused across paper executions"
                            )
                        used_execution_book_sides.add(book_side_key)
                    elif close_execution_fingerprint is not None:
                        if close_execution_fingerprint in used_close_execution_contexts:
                            raise LedgerIntegrityError(
                                "Captured execution context was reused for multiple closes on one symbol"
                            )
                        used_close_execution_contexts.add(close_execution_fingerprint)
                    entry_fee_allocated = _decimal(
                        payload["entry_fee_allocated"], "entry_fee_allocated"
                    )
                    remaining = position["remaining_qty"]
                    if requested_quantity > remaining:
                        raise LedgerIntegrityError(
                            "Close-event requested quantity exceeds remaining position quantity"
                        )
                    if close_all and requested_quantity != remaining:
                        raise LedgerIntegrityError(
                            "Close-event close_all quantity does not match remaining position quantity"
                        )
                    if quantity <= 0 or quantity > remaining:
                        raise LedgerIntegrityError("Close event quantity is invalid")
                    expected_entry_fee = (
                        position["remaining_entry_fee"]
                        if quantity == remaining
                        else position["remaining_entry_fee"] * quantity / remaining
                    )
                    if entry_fee_allocated != expected_entry_fee:
                        raise LedgerIntegrityError("Entry-fee allocation does not reconcile")
                    if position["side"] == "LONG":
                        gross = (exit_price - position["entry_price"]) * quantity
                    else:
                        gross = (position["entry_price"] - exit_price) * quantity
                    event_net = gross - exit_fee - entry_fee_allocated
                    if _decimal(payload["gross_pnl"], "gross_pnl") != gross:
                        raise LedgerIntegrityError("Close-event gross PnL does not reconcile")
                    if _decimal(payload["event_net_pnl"], "event_net_pnl") != event_net:
                        raise LedgerIntegrityError("Close-event net PnL does not reconcile")
                    if _decimal(payload["cash_delta"], "close cash_delta") != gross - exit_fee:
                        raise LedgerIntegrityError("Close-event cash delta does not reconcile")

                    position["remaining_qty"] -= quantity
                    position["remaining_entry_fee"] -= entry_fee_allocated
                    position["realized_gross_pnl"] += gross
                    position["exit_fees"] += exit_fee
                    cash += gross - exit_fee
                    realized += event_net
                    total_fees += exit_fee
                    closed = position["remaining_qty"] == 0
                    position["last_close_at"] = close_at
                    if bool(payload["closed"]) != closed:
                        raise LedgerIntegrityError("Close-event status does not reconcile")
                    expected_type = "POSITION_CLOSED" if closed else "POSITION_PARTIALLY_CLOSED"
                    if event_type != expected_type:
                        raise LedgerIntegrityError("Close-event type does not match remaining quantity")
                    if _decimal(payload["remaining_qty_after"], "remaining_qty_after") != position["remaining_qty"]:
                        raise LedgerIntegrityError("Remaining position quantity does not reconcile")
                    if _decimal(payload["remaining_entry_fee_after"], "remaining_entry_fee_after") != position["remaining_entry_fee"]:
                        raise LedgerIntegrityError("Remaining entry fee does not reconcile")
                    if closed:
                        position["status"] = "CLOSED"
                        position["closed_at"] = str(row["occurred_at"])
                    continue

                if event_type == "POSITION_STOP_UPDATED":
                    position_id = str(payload["position_id"])
                    position = replayed_positions.get(position_id)
                    if position is None or position["status"] != "OPEN":
                        raise LedgerIntegrityError("Stop update references a non-open position")
                    if position["stop_reason"] == "PROTECTIVE_STOP_TRIGGERED":
                        raise LedgerIntegrityError("Stop update follows a latched protective-stop trigger")
                    stop_update_at = str(row["occurred_at"])
                    if stop_update_at < position["opened_at"]:
                        raise LedgerIntegrityError("Stop update predates position open")
                    if (
                        position["last_close_at"] is not None
                        and stop_update_at < position["last_close_at"]
                    ):
                        raise LedgerIntegrityError("Stop-update timestamp predates a close event")
                    old_raw = payload.get("old_stop_price")
                    old_stop = _decimal(old_raw, "old stop") if old_raw is not None else None
                    new_stop = _decimal(payload["new_stop_price"], "new stop")
                    reason = str(payload.get("reason", "")).strip()
                    if new_stop <= 0 or not reason:
                        raise LedgerIntegrityError("Stop update value or reason is invalid")
                    if old_stop != position["stop_price"]:
                        raise LedgerIntegrityError("Stop update old value does not match prior state")
                    if old_stop is None:
                        if ((position["side"] == "LONG" and new_stop >= position["entry_price"])
                                or (position["side"] == "SHORT" and new_stop <= position["entry_price"])):
                            raise LedgerIntegrityError("Initial protective stop is on the wrong side")
                    elif reason == "PROTECTIVE_STOP_TRIGGERED":
                        if new_stop != old_stop:
                            raise LedgerIntegrityError("Protective stop trigger latch changed stop price")
                    elif ((position["side"] == "LONG" and new_stop <= old_stop)
                            or (position["side"] == "SHORT" and new_stop >= old_stop)):
                        raise LedgerIntegrityError("Protective stop update loosens risk")
                    position["stop_price"] = new_stop
                    position["stop_reason"] = reason
                    previous_stop_update_at = position["last_stop_update_at"]
                    if (previous_stop_update_at is not None
                            and stop_update_at < previous_stop_update_at):
                        raise LedgerIntegrityError("Stop-update timestamps moved backwards")
                    if (previous_stop_update_at is None
                            or stop_update_at > previous_stop_update_at):
                        position["last_stop_update_at"] = stop_update_at
                    continue

                if event_type == "RISK_POLICY_CONFIGURED":
                    if risk_policy_config is not None:
                        raise LedgerIntegrityError("Duplicate risk policy configuration event")
                    if set(payload) != {"config", "fingerprint"}:
                        raise LedgerIntegrityError("Risk policy configuration schema is invalid")
                    config = _normalize_risk_policy_config(
                        payload.get("config"), LedgerIntegrityError
                    )
                    fingerprint = payload.get("fingerprint")
                    expected_fingerprint = hashlib.sha256(
                        _canonical(config).encode("utf-8")
                    ).hexdigest()
                    if fingerprint != expected_fingerprint:
                        raise LedgerIntegrityError("Risk policy fingerprint mismatch")
                    if Decimal(config["initial_balance"]) != initial:
                        raise LedgerIntegrityError(
                            "Risk policy initial balance does not match account initialization"
                        )
                    risk_policy_config = config
                    continue

                if event_type == "CORRELATION_POLICY_CONFIGURED":
                    if correlation_policy_config is not None:
                        raise LedgerIntegrityError("Duplicate correlation policy configuration event")
                    if set(payload) != {"correlation_limit", "groups", "fingerprint"}:
                        raise LedgerIntegrityError("Correlation policy configuration schema is invalid")
                    correlation_limit = payload.get("correlation_limit")
                    groups = payload.get("groups")
                    fingerprint = payload.get("fingerprint")
                    if (
                        isinstance(correlation_limit, bool)
                        or not isinstance(correlation_limit, int)
                        or correlation_limit <= 0
                        or not isinstance(groups, dict)
                        or not groups
                    ):
                        raise LedgerIntegrityError("Correlation policy configuration values are invalid")
                    normalized_groups: dict[str, str] = {}
                    for symbol, group in groups.items():
                        if (
                            not isinstance(symbol, str) or not symbol
                            or symbol != symbol.strip().upper()
                            or not isinstance(group, str) or not group
                            or group != group.strip().upper()
                        ):
                            raise LedgerIntegrityError("Correlation policy group mapping is invalid")
                        normalized_groups[symbol] = group
                    core = {
                        "correlation_limit": correlation_limit,
                        "groups": dict(sorted(normalized_groups.items())),
                    }
                    expected_fingerprint = hashlib.sha256(
                        _canonical(core).encode("utf-8")
                    ).hexdigest()
                    if fingerprint != expected_fingerprint:
                        raise LedgerIntegrityError("Correlation policy fingerprint mismatch")
                    correlation_policy_config = core
                    continue

                if event_type == "RISK_STATE_SNAPSHOT":
                    state = payload.get("state")
                    if not isinstance(state, dict):
                        raise LedgerIntegrityError("Risk-state event payload is invalid")
                    operator_approved = payload.get("operator_approved", False)
                    if not isinstance(operator_approved, bool):
                        raise LedgerIntegrityError("Risk-state operator approval flag is invalid")
                    current_equity = _decimal(state.get("current_equity"), "risk state current_equity")
                    peak_equity = _decimal(state.get("peak_equity"), "risk state peak_equity")
                    daily_start_equity = _decimal(
                        state.get("daily_start_equity"), "risk state daily_start_equity"
                    )
                    if (
                        peak_equity < current_equity or peak_equity <= 0
                        or daily_start_equity <= 0 or daily_start_equity > peak_equity
                    ):
                        raise LedgerIntegrityError("Risk-state equity references are invalid")
                    if (not isinstance(state.get("emergency_stop_latched"), bool)
                            or not isinstance(state.get("daily_loss_paused"), bool)):
                        raise LedgerIntegrityError("Risk-state latch values are invalid")
                    risk_states_for_policy.append(dict(state))
                    if risk_policy_config is not None:
                        _validate_risk_state_against_policy(
                            state, risk_policy_config, LedgerIntegrityError
                        )
                    raw_day = state.get("utc_day")

                    if raw_day is not None:
                        try:
                            date.fromisoformat(str(raw_day))
                        except ValueError as exc:
                            raise LedgerIntegrityError("Risk-state UTC day is invalid") from exc
                    raw_last_update = state.get("last_update_at")
                    parsed_last_update: Optional[datetime] = None
                    if raw_last_update is not None:
                        try:
                            parsed_last_update = datetime.fromisoformat(
                                str(raw_last_update).replace("Z", "+00:00")
                            )
                            if parsed_last_update.tzinfo is None or parsed_last_update.utcoffset() is None:
                                raise ValueError("timezone is required")
                            parsed_last_update = parsed_last_update.astimezone(timezone.utc)
                            if raw_day is None or parsed_last_update.date().isoformat() != str(raw_day):
                                raise ValueError("UTC day does not match timestamp")
                        except ValueError as exc:
                            raise LedgerIntegrityError("Risk-state last_update_at is invalid") from exc
                    if (previous_risk_state_update_at is not None
                            and parsed_last_update is None):
                        raise LedgerIntegrityError(
                            "Risk-state update timestamp became unknown during replay"
                        )
                    if (parsed_last_update is not None
                            and previous_risk_state_update_at is not None
                            and parsed_last_update < previous_risk_state_update_at):
                        raise LedgerIntegrityError(
                            "Risk-state timestamps moved backwards during replay"
                        )
                    if previous_risk_state is not None:
                        _validate_risk_state_transition(
                            previous_risk_state, state,
                            error_type=LedgerIntegrityError,
                            operator_approved=operator_approved,
                            same_timestamp=(
                                (previous_risk_state_update_at is None and parsed_last_update is None)
                                or (previous_risk_state_update_at is not None
                                    and parsed_last_update is not None
                                    and parsed_last_update == previous_risk_state_update_at)
                            ),
                        )
                    if parsed_last_update is not None:
                        previous_risk_state_update_at = parsed_last_update
                    previous_risk_state = dict(state)
                    continue

                if event_type == "FUNDING_EVENT_OBSERVED":
                    expected_fields = {
                        "symbol", "funding_time_ms", "funding_rate",
                        "mark_price", "rate_type",
                    }
                    if not isinstance(payload, Mapping) or set(payload.keys()) != expected_fields:
                        raise LedgerIntegrityError(
                            "Funding observation has unknown or missing fields"
                        )
                    symbol = payload.get("symbol")
                    if not isinstance(symbol, str) or not symbol or symbol != symbol.upper():
                        raise LedgerIntegrityError("Funding observation symbol is invalid")
                    event_time_ms = payload.get("funding_time_ms")
                    if isinstance(event_time_ms, bool) or not isinstance(event_time_ms, int) or event_time_ms < 0:
                        raise LedgerIntegrityError("Funding observation timestamp is invalid")
                    if str(row["event_id"]) != f"{symbol}:{event_time_ms}":
                        raise LedgerIntegrityError(
                            "Funding observation event_id does not match its source timestamp"
                        )
                    rate = _decimal(payload.get("funding_rate"), "observed funding rate")
                    mark = _decimal(payload.get("mark_price"), "observed funding mark price")
                    if mark <= 0 or payload.get("rate_type") not in ("Regular", "Special"):
                        raise LedgerIntegrityError("Funding observation metadata is invalid")
                    expected_time = _utc_iso(datetime.fromtimestamp(
                        event_time_ms / 1000, tz=timezone.utc
                    ).isoformat(timespec="milliseconds"))
                    if str(row["occurred_at"]) != expected_time:
                        raise LedgerIntegrityError(
                            "Funding observation event timestamp does not match funding_time_ms"
                        )
                    continue

                if event_type == "FUNDING_APPLIED":
                    amount = _decimal(payload["amount"], "funding amount")
                    if _decimal(payload["cash_delta"], "funding cash_delta") != amount:
                        raise LedgerIntegrityError("Funding cash delta does not reconcile")
                    position_id = payload.get("position_id")
                    settlement_details = payload.get("settlement_details")
                    source_event_id = payload.get("source_event_id")
                    if source_event_id is not None and (
                        position_id is None or settlement_details is None
                    ):
                        raise LedgerIntegrityError(
                            "Funding application source link requires position and settlement metadata"
                        )
                    if settlement_details is not None:
                        if position_id is None:
                            raise LedgerIntegrityError("Settled funding metadata requires a position")
                        try:
                            historical_qty = self.signed_position_quantity_at(
                                position_id=str(position_id), at=str(row["occurred_at"])
                            )
                        except LedgerValidationError as exc:
                            raise LedgerIntegrityError(
                                "Settled funding timestamp has no unambiguous open position"
                            ) from exc
                        _normalize_settled_funding_details(
                            settlement_details,
                            expected_signed_qty=historical_qty,
                            expected_cash_flow=amount,
                            error_type=LedgerIntegrityError,
                        )
                    if position_id is not None:
                        position = replayed_positions.get(str(position_id))
                        if position is None:
                            raise LedgerIntegrityError("Funding event references a missing position")
                        if source_event_id is not None:
                            source_row = self._conn.execute(
                                "SELECT sequence, event_type, occurred_at, payload_json "
                                "FROM ledger_events WHERE event_id = ?",
                                (source_event_id,),
                            ).fetchone()
                            if (
                                source_row is None
                                or source_row["event_type"] != "FUNDING_EVENT_OBSERVED"
                                or int(source_row["sequence"]) >= int(row["sequence"])
                                or settlement_details is None
                            ):
                                raise LedgerIntegrityError(
                                    "Funding application source observation is missing or out of order"
                                )
                            source_payload = json.loads(source_row["payload_json"])
                            if (
                                str(source_row["occurred_at"]) != str(row["occurred_at"])
                                or source_payload.get("symbol") != position["symbol"]
                                or source_payload.get("funding_rate") != settlement_details["funding_rate"]
                                or source_payload.get("mark_price") != settlement_details["mark_price"]
                                or source_payload.get("rate_type") != settlement_details["rate_type"]
                            ):
                                raise LedgerIntegrityError(
                                    "Funding application does not match its staged source observation"
                                )
                            source_key = (str(source_event_id), str(position_id))
                            if source_key in applied_funding_sources:
                                raise LedgerIntegrityError(
                                    "Staged funding event was applied more than once to a position"
                                )
                            applied_funding_sources.add(source_key)
                        funding_at = str(row["occurred_at"])
                        if funding_at < position["opened_at"]:
                            raise LedgerIntegrityError("Funding event predates position open")
                        closed_at = position["closed_at"]
                        if closed_at is not None and funding_at > closed_at:
                            raise LedgerIntegrityError("Funding event follows position close")
                        position["funding_total"] += amount
                        previous_funding_at = position["last_funding_at"]
                        if (previous_funding_at is None
                                or funding_at > previous_funding_at):
                            position["last_funding_at"] = funding_at
                    cash += amount
                    realized += amount
                    continue

                raise LedgerIntegrityError(f"Unknown event type: {event_type}")

            if init_count != 1:
                raise LedgerIntegrityError("Ledger must contain exactly one account initialization event")
            if risk_policy_config is not None:
                configured_correlation_limit = risk_policy_config["correlation_limit"]
                if configured_correlation_limit > 0:
                    if (
                        correlation_policy_config is None
                        or correlation_policy_config["correlation_limit"] != configured_correlation_limit
                    ):
                        raise LedgerIntegrityError(
                            "Risk and correlation policy configuration do not reconcile"
                        )
                elif correlation_policy_config is not None:
                    raise LedgerIntegrityError(
                        "Correlation policy exists while durable risk policy disables it"
                    )
            if risk_policy_config is not None:
                for risk_state in risk_states_for_policy:
                    _validate_risk_state_against_policy(
                        risk_state, risk_policy_config, LedgerIntegrityError
                    )

            state = self._conn.execute(
                "SELECT * FROM account_state WHERE account_id = ?",
                (self.account_id,),
            ).fetchone()
            if state is None:
                raise LedgerIntegrityError("Account projection is missing")
            if _decimal(state["initial_balance"], "projection initial balance") != initial:
                raise LedgerIntegrityError("Account initial balance projection mismatch")
            if _decimal(state["cash"], "projection cash") != cash:
                raise LedgerIntegrityError("Account cash projection mismatch")
            if _decimal(state["realized_net_pnl"], "projection realized PnL") != realized:
                raise LedgerIntegrityError("Account realized PnL projection mismatch")
            if _decimal(state["total_fees"], "projection total fees") != total_fees:
                raise LedgerIntegrityError("Account fee projection mismatch")

            projection_rows = self._conn.execute(
                "SELECT * FROM positions ORDER BY position_id"
            ).fetchall()
            if len(projection_rows) != len(replayed_positions):
                raise LedgerIntegrityError("Position projection count mismatch")
            for row in projection_rows:
                expected = replayed_positions.get(str(row["position_id"]))
                if expected is None:
                    raise LedgerIntegrityError("Unexpected position projection")
                text_fields = (
                    "symbol", "side", "status", "opened_at", "closed_at", "stop_reason",
                )
                for field in text_fields:
                    if row[field] != expected[field]:
                        raise LedgerIntegrityError(f"Position projection mismatch: {field}")
                decimal_fields = (
                    "entry_price", "original_qty", "remaining_qty",
                    "entry_fee_total", "remaining_entry_fee",
                    "realized_gross_pnl", "exit_fees", "funding_total",
                )
                for field in decimal_fields:
                    if _decimal(row[field], f"projection {field}") != expected[field]:
                        raise LedgerIntegrityError(f"Position projection mismatch: {field}")
                projected_stop = (
                    _decimal(row["stop_price"], "projection stop_price")
                    if row["stop_price"] is not None else None
                )
                if projected_stop != expected["stop_price"]:
                    raise LedgerIntegrityError("Position projection mismatch: stop_price")

            return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "AccountingLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()
