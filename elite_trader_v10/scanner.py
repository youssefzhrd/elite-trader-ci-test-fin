"""Observation-only multi-symbol market scanning for the v10 paper core.

This layer ranks eligible symbols and captures isolated market contexts. It
never creates trade signals, approves risk, mutates the ledger, or submits orders.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import hashlib
import json
import math
from types import MappingProxyType
from typing import Any, Mapping, Optional


class ScanCycleError(RuntimeError):
    """A required universe-wide market-data snapshot failed validation."""


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result




def _fingerprint_value(value: Any) -> Any:
    """Convert validated snapshot values into deterministic JSON primitives."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("snapshot fingerprint cannot include non-finite decimals")
        return format(value, "f")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("snapshot fingerprint cannot include non-finite floats")
        return repr(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("snapshot fingerprint cannot include naive datetimes")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if isinstance(value, Enum):
        return _fingerprint_value(value.value)
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("snapshot fingerprint mapping keys must be strings")
        return {key: _fingerprint_value(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_fingerprint_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _fingerprint_value(getattr(value, item.name)) for item in fields(value)}
    raise TypeError(f"unsupported snapshot fingerprint value: {type(value).__name__}")

def _freeze_value(value: Any) -> Any:
    """Recursively freeze nested snapshot containers before publishing a cycle."""
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("snapshot mapping keys must be strings")
        return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _utc(value: Optional[datetime]) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scan timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class SymbolScan:
    symbol: str
    quote_volume_24h: Decimal
    bulk_mark_price: Decimal
    mark_price: Decimal
    trading_rules: Any
    order_book: Any = None
    candles: tuple[Mapping[str, Any], ...] = ()
    market_health: Mapping[str, Any] | None = None
    entry_data_ready: bool = False
    rejection_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanCycle:
    cycle_id: str
    created_at: datetime
    interval: str
    requested_symbols: tuple[str, ...]
    selected_symbols: tuple[str, ...]
    results: Mapping[str, SymbolScan]
    status: str
    universe_fingerprint: str


class PaperMarketScanner:
    """Collect a complete bulk universe snapshot, then isolate symbol failures."""

    def __init__(self, market_data: Any) -> None:
        required = (
            "get_all_symbol_rules", "get_mark_prices", "get_24h_ticker",
            "get_order_book", "get_klines", "health",
        )
        missing = [name for name in required if not hasattr(market_data, name)]
        if missing:
            raise TypeError("market_data is missing required scanner interfaces: " + ", ".join(missing))
        if not callable(getattr(market_data.health, "snapshot", None)):
            raise TypeError("market_data.health must expose snapshot(symbol, now)")
        self.market_data = market_data

    def scan(
        self,
        symbols: list[str] | tuple[str, ...],
        *,
        interval: str = "5m",
        kline_limit: int = 320,
        min_quote_volume: Any = "5000000",
        max_symbols: Optional[int] = None,
        now: Optional[datetime] = None,
        cycle_id: Optional[str] = None,
    ) -> ScanCycle:
        timestamp = _utc(now)
        if not isinstance(symbols, (list, tuple)) or not symbols:
            raise ValueError("scan symbols must be a non-empty list or tuple")
        normalized = tuple(str(symbol).strip().upper() for symbol in symbols)
        if any(not symbol for symbol in normalized) or len(set(normalized)) != len(normalized):
            raise ValueError("scan symbols must be non-empty and unique")
        if not isinstance(interval, str) or not interval.strip():
            raise ValueError("interval must be a non-empty string")
        if isinstance(kline_limit, bool) or not isinstance(kline_limit, int) or not 1 <= kline_limit <= 1500:
            raise ValueError("kline_limit must be between 1 and 1500")
        threshold = _decimal(min_quote_volume, "min_quote_volume")
        if threshold < 0:
            raise ValueError("min_quote_volume cannot be negative")
        if max_symbols is not None and (
            isinstance(max_symbols, bool) or not isinstance(max_symbols, int) or max_symbols <= 0
        ):
            raise ValueError("max_symbols must be a positive integer")
        if cycle_id is not None and (not isinstance(cycle_id, str) or not cycle_id.strip()):
            raise ValueError("cycle_id must be a non-empty string when supplied")

        # No ranking begins until all universe-wide datasets validate complete coverage.
        try:
            rules = self.market_data.get_all_symbol_rules(expected_symbols=normalized)
            marks = self.market_data.get_mark_prices(expected_symbols=normalized)
            raw_tickers = self.market_data.get_24h_ticker(expected_symbols=normalized)
            if not isinstance(rules, Mapping) or not isinstance(marks, Mapping):
                raise ValueError("bulk rules and marks must be mappings")
            if not isinstance(raw_tickers, (list, tuple)):
                raise ValueError("bulk 24h ticker result must be a sequence")
            ticker_by_symbol: dict[str, Mapping[str, Any]] = {}
            for item in raw_tickers:
                if not isinstance(item, Mapping):
                    raise ValueError("bulk 24h ticker item must be a mapping")
                symbol = str(item.get("symbol", "")).strip().upper()
                if not symbol or symbol in ticker_by_symbol:
                    raise ValueError("bulk 24h ticker symbols must be non-empty and unique")
                ticker_by_symbol[symbol] = item
            datasets = (("rules", rules), ("mark prices", marks), ("24h tickers", ticker_by_symbol))
            for label, dataset in datasets:
                missing = set(normalized) - set(dataset)
                if missing:
                    raise ValueError(f"bulk {label} missing expected symbols: {', '.join(sorted(missing))}")
            volumes = {
                symbol: _decimal(ticker_by_symbol[symbol].get("quoteVolume"), f"{symbol} quoteVolume")
                for symbol in normalized
            }
            parsed_marks = {
                symbol: _decimal(marks[symbol], f"{symbol} bulk mark price")
                for symbol in normalized
            }
            if any(value < 0 for value in volumes.values()):
                raise ValueError("24h quote volume cannot be negative")
            if any(value <= 0 for value in parsed_marks.values()):
                raise ValueError("bulk mark prices must be positive")
        except Exception as exc:
            raise ScanCycleError(f"universe snapshot rejected: {exc}") from exc

        ranked = [(symbol, volumes[symbol]) for symbol in normalized if volumes[symbol] >= threshold]
        ranked.sort(key=lambda item: (-item[1], item[0]))
        if max_symbols is not None:
            ranked = ranked[:max_symbols]
        selected = tuple(symbol for symbol, _ in ranked)

        results: dict[str, SymbolScan] = {}
        for symbol in selected:
            book = None
            candles: tuple[Mapping[str, Any], ...] = ()
            reasons: list[str] = []
            try:
                book = self.market_data.get_order_book(symbol)
                if getattr(book, "symbol", None) != symbol:
                    raise ValueError("order-book symbol does not match requested symbol")
                book_mark = _decimal(getattr(book, "mark_price", None), f"{symbol} book mark price")
                if book_mark <= 0:
                    raise ValueError("order-book mark price must be positive")
                # Keep the mark aligned to the same exchange snapshot as execution depth.
                execution_mark = book_mark
            except Exception as exc:
                book = None
                execution_mark = parsed_marks[symbol]
                reasons.append(f"ORDER_BOOK_UNAVAILABLE: {exc}")
            try:
                fetched = self.market_data.get_klines(
                    symbol, interval=interval, limit=kline_limit,
                    closed_only=True, now=timestamp,
                )
                if not isinstance(fetched, (list, tuple)) or not fetched:
                    raise ValueError("closed kline history is empty")
                if any(not isinstance(row, Mapping) for row in fetched):
                    raise ValueError("kline rows must be mappings")
                if any(row.get("is_closed") is not True for row in fetched):
                    raise ValueError("scanner received an unfinished candle")
                candles = tuple(_freeze_value(dict(row)) for row in fetched)
            except Exception as exc:
                reasons.append(f"KLINES_UNAVAILABLE: {exc}")

            try:
                health = self.market_data.health.snapshot(symbol, timestamp)
                if not isinstance(health, Mapping):
                    raise ValueError("market health snapshot must be a mapping")
                channels = health.get("channels", {})
                if not isinstance(channels, Mapping):
                    raise ValueError("market health channels must be a mapping")
                required_fresh = all(
                    isinstance(channels.get(channel), Mapping)
                    and channels[channel].get("fresh") is True
                    for channel in ("symbol_rules", "ticker_24h")
                )
                ready = bool(
                    not reasons
                    and health.get("can_open_new_entries") is True
                    and health.get("status") == "OK"
                    and required_fresh
                )
                if not required_fresh:
                    reasons.append("REQUIRED_UNIVERSE_CHANNEL_STALE")
                health_view: Mapping[str, Any] = _freeze_value(health)
            except Exception as exc:
                ready = False
                health_view = MappingProxyType({"status": "UNKNOWN", "error": str(exc)})
                reasons.append(f"HEALTH_UNAVAILABLE: {exc}")

            results[symbol] = SymbolScan(
                symbol=symbol,
                quote_volume_24h=volumes[symbol],
                bulk_mark_price=parsed_marks[symbol],
                mark_price=execution_mark,
                trading_rules=rules[symbol],
                order_book=book,
                candles=candles,
                market_health=health_view,
                entry_data_ready=ready,
                rejection_reasons=tuple(reasons),
            )

        # Fingerprint the actual validated market snapshot, not merely the scan
        # request. Reusing a cycle ID with changed market data must be detectable
        # by the journal's immutable-event conflict checks.
        payload = {
            "requested_symbols": list(normalized),
            "selected_symbols": list(selected),
            "interval": interval,
            "kline_limit": kline_limit,
            "min_quote_volume": format(threshold, "f"),
            "max_symbols": max_symbols,
            "created_at": timestamp,
            "universe_rules": rules,
            "universe_mark_prices": parsed_marks,
            "universe_tickers": ticker_by_symbol,
            "symbol_results": results,
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                _fingerprint_value(payload), sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        identity = cycle_id.strip() if cycle_id is not None else fingerprint[:32]
        status = "READY" if results and all(x.entry_data_ready for x in results.values()) else (
            "PARTIAL" if results else "EMPTY"
        )
        return ScanCycle(
            cycle_id=identity,
            created_at=timestamp,
            interval=interval,
            requested_symbols=normalized,
            selected_symbols=selected,
            results=MappingProxyType(results),
            status=status,
            universe_fingerprint=fingerprint,
        )
