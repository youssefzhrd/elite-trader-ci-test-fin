"""Public Binance USD-M Futures market data and per-channel freshness tracking.

This adapter uses public market-data endpoints only. It has no order-placement methods
and accepts an injected client for deterministic tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import threading
import math
import re
from typing import Any, Iterable, Mapping, Optional

from .execution import MAX_MARK_BOOK_SKEW_MS, OrderBookSnapshot, SymbolTradingRules

MAX_PUBLIC_RESPONSE_BYTES = 16 * 1024 * 1024
PUBLIC_CONNECT_TIMEOUT_SECONDS = 5
PUBLIC_READ_TIMEOUT_SECONDS = 10


def _bounded_public_response(response: Any, *args: Any, **kwargs: Any) -> Any:
    """Bound decoded response bytes before python-binance parses JSON."""
    status = getattr(response, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int):
        response.close()
        raise ValueError("public market-data response has an invalid status")
    if 300 <= status < 400:
        response.close()
        raise ValueError("public market-data redirects are not permitted")
    headers = getattr(response, "headers", {})
    raw_length = headers.get("Content-Length") if hasattr(headers, "get") else None
    if raw_length is not None:
        try:
            declared_length = int(raw_length)
        except (TypeError, ValueError, OverflowError) as exc:
            response.close()
            raise ValueError("public market-data response length is invalid") from exc
        if declared_length < 0 or declared_length > MAX_PUBLIC_RESPONSE_BYTES:
            response.close()
            raise ValueError("public market-data response exceeds the size limit")
    raw = getattr(response, "raw", None)
    if raw is None or not callable(getattr(raw, "read", None)):
        response.close()
        raise ValueError("public market-data response stream is unavailable")
    try:
        body = raw.read(MAX_PUBLIC_RESPONSE_BYTES + 1, decode_content=True)
    except Exception:
        response.close()
        raise
    if not isinstance(body, bytes) or len(body) > MAX_PUBLIC_RESPONSE_BYTES:
        response.close()
        raise ValueError("public market-data response exceeds the size limit")
    response._content = body
    response._content_consumed = True
    response.close()
    return response


def _public_requests_params() -> dict[str, Any]:
    """Transport policy for the default unauthenticated public-data client."""
    return {
        "timeout": (PUBLIC_CONNECT_TIMEOUT_SECONDS, PUBLIC_READ_TIMEOUT_SECONDS),
        "allow_redirects": False,
        "verify": True,
        "stream": True,
        "hooks": {"response": _bounded_public_response},
    }


def _decimal(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result

MAX_EXPECTED_SYMBOLS = 2000
MAX_SYMBOL_LENGTH = 32


_SENSITIVE_ERROR_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|(?:access|refresh)?[_-]?token|authorization)\b\s*[:=]\s*[^\s,;]+"
)
_SENSITIVE_ERROR_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")


def _positive_finite_seconds(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{field} must be a finite positive number")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a finite positive number") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{field} must be a finite positive number")
    return result


def _safe_error_summary(error: Any) -> str:
    try:
        summary = str(error)
    except Exception:
        return "market-data request failed"
    summary = "".join(
        character if character.isprintable() else " "
        for character in summary
    )
    summary = _SENSITIVE_ERROR_ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}=[REDACTED]", summary
    )
    summary = _SENSITIVE_ERROR_BEARER.sub("Bearer [REDACTED]", summary)
    summary = summary[:240].strip()
    return summary or "market-data request failed"

def _normalize_symbol(value: Any) -> str:
    """Validate and normalize a single ASCII USD-M symbol argument."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("symbol must be a non-empty string")
    raw_symbol = value.strip()
    if not raw_symbol.isascii():
        raise ValueError("symbol must contain only ASCII letters and digits and be at most 32 characters")
    symbol = raw_symbol.upper()
    if len(symbol) > MAX_SYMBOL_LENGTH or not symbol.isalnum():
        raise ValueError("symbol must contain only ASCII letters and digits and be at most 32 characters")
    return symbol


def _normalize_response_symbol(value: Any, field: str) -> str:
    try:
        return _normalize_symbol(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a non-empty symbol string") from exc


def _utc(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _integer_value(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, Decimal) and (
        not value.is_finite() or value != value.to_integral_value()
    ):
        raise ValueError(f"{field} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be an integer") from exc


def _exchange_timestamp(value: Any, field: str) -> datetime:
    milliseconds = _integer_value(value, field)
    if milliseconds <= 0:
        raise ValueError(f"{field} must be positive")
    try:
        return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"{field} is outside the supported timestamp range") from exc


def _expected_symbol_set(values: Optional[Iterable[str]]) -> Optional[set[str]]:
    """Normalize a bounded caller-supplied symbol universe used for bulk coverage."""
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise ValueError("expected_symbols must be an iterable of symbol strings")
    try:
        iterator = iter(values)
    except TypeError as exc:
        raise ValueError("expected_symbols must be an iterable of symbol strings") from exc
    normalized: set[str] = set()
    for index, value in enumerate(iterator):
        if index >= MAX_EXPECTED_SYMBOLS:
            raise ValueError(f"expected_symbols cannot exceed {MAX_EXPECTED_SYMBOLS} entries")
        try:
            symbol = _normalize_symbol(value)
        except ValueError as exc:
            raise ValueError("expected_symbols must contain valid non-empty USD-M symbols") from exc
        if symbol in normalized:
            raise ValueError(f"duplicate expected symbol: {symbol}")
        normalized.add(symbol)
    if not normalized:
        raise ValueError("expected_symbols must not be empty")
    return normalized

_SUPPORTED_KLINE_INTERVALS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
    "8h": 28800, "12h": 43200, "1d": 86400, "3d": 259200,
    "1w": 604800, "1M": 2592000,
}


def _interval_seconds(interval: str) -> int:
    """Return the duration for a supported USD-M kline interval."""
    if not isinstance(interval, str) or interval not in _SUPPORTED_KLINE_INTERVALS:
        raise ValueError("unsupported USD-M kline interval")
    return _SUPPORTED_KLINE_INTERVALS[interval]


def _valid_kline_open_time(interval: str, open_time_ms: int) -> bool:
    """Check that a candle opens on the exchange's UTC interval boundary."""
    _interval_seconds(interval)
    if interval.endswith(("m", "h", "d")):
        return open_time_ms % (_SUPPORTED_KLINE_INTERVALS[interval] * 1000) == 0
    try:
        opened_at = datetime.fromtimestamp(open_time_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return False
    if interval == "1w":
        return (
            opened_at.weekday() == 0
            and opened_at.hour == opened_at.minute == opened_at.second == 0
            and opened_at.microsecond == 0
        )
    if interval == "1M":
        return (
            opened_at.day == 1
            and opened_at.hour == opened_at.minute == opened_at.second == 0
            and opened_at.microsecond == 0
        )
    return False

def _expected_kline_close_time_ms(interval: str, open_time_ms: int) -> int:
    """Return the inclusive close timestamp for the requested Binance interval."""
    seconds = _interval_seconds(interval)
    if interval[-1] != "M":
        return open_time_ms + seconds * 1000 - 1

    try:
        opened_at = datetime.fromtimestamp(open_time_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("monthly kline open time is outside the supported range") from exc
    if (
        opened_at.day != 1
        or opened_at.hour != 0
        or opened_at.minute != 0
        or opened_at.second != 0
        or opened_at.microsecond != 0
    ):
        raise ValueError("monthly kline must open at 00:00 UTC on the first day")
    months = int(interval[:-1])
    month_index = opened_at.year * 12 + opened_at.month - 1 + months
    next_year, next_month_index = divmod(month_index, 12)
    next_month = next_month_index + 1
    try:
        next_open = datetime(next_year, next_month, 1, tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError("monthly kline interval is outside the supported range") from exc
    return int(next_open.timestamp() * 1000) - 1


class MarketDataHealth:
    DEFAULT_MAX_AGE_SECONDS = {
        "mark_price": 10.0,
        "order_book": 2.0,
        "klines": 60.0,
        "funding": 8 * 3600.0 + 300.0,
        "funding_info": 86400.0,
        "premium_index": 10.0,
        "open_interest": 30.0,
        "ticker_24h": 300.0,
        "symbol_rules": 86400.0,
    }
    ENTRY_REQUIRED = ("mark_price", "order_book", "klines")
    POSITION_REQUIRED = ("mark_price", "order_book")

    def __init__(self, max_age_seconds: Optional[Mapping[str, float]] = None) -> None:
        self._max_age = dict(self.DEFAULT_MAX_AGE_SECONDS)
        if max_age_seconds is not None:
            if not isinstance(max_age_seconds, Mapping):
                raise ValueError("max_age_seconds must be a channel-to-number mapping")
            for channel, seconds in max_age_seconds.items():
                if not isinstance(channel, str) or channel not in self._max_age:
                    raise ValueError(f"invalid freshness channel: {channel}")
                self._max_age[channel] = _positive_finite_seconds(
                    seconds, f"freshness limit for {channel}"
                )
        self._states: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _key(channel: str, symbol: Optional[str]) -> tuple[str, str]:
        if not isinstance(channel, str) or channel not in MarketDataHealth.DEFAULT_MAX_AGE_SECONDS:
            raise ValueError(f"unsupported market-data channel: {channel}")
        return channel, "*" if symbol is None else _normalize_symbol(symbol)

    def record_success(
        self,
        channel: str,
        symbol: Optional[str] = None,
        at: Optional[datetime] = None,
        data_at: Optional[datetime] = None,
        max_age_seconds: Optional[float] = None,
    ) -> bool:
        return self.record_success_batch(
            channel,
            {symbol: data_at},
            at=at,
            max_age_seconds=max_age_seconds,
        )

    def record_success_batch(
        self,
        channel: str,
        data_timestamps: Mapping[Optional[str], Optional[datetime]],
        at: Optional[datetime] = None,
        max_age_seconds: Optional[float] = None,
    ) -> bool:
        """Atomically accept a batch only if none of its timestamps regress."""
        self._key(channel, None)
        if not isinstance(data_timestamps, Mapping) or not data_timestamps:
            raise ValueError("data_timestamps must be a non-empty mapping")
        now = _utc(at)
        freshness_limit = (
            self._max_age[channel]
            if max_age_seconds is None
            else _positive_finite_seconds(max_age_seconds, "max_age_seconds")
        )
        normalized: dict[tuple[str, str], Optional[datetime]] = {}
        for symbol, raw_data_at in data_timestamps.items():
            key = self._key(channel, symbol)
            if key in normalized:
                raise ValueError("duplicate health symbol in success batch")
            data_timestamp = _utc(raw_data_at) if raw_data_at is not None else None
            if data_timestamp is not None and data_timestamp > now:
                raise ValueError("exchange data timestamp cannot be in the future")
            normalized[key] = data_timestamp
        with self._lock:
            for key, data_timestamp in normalized.items():
                state = self._states.get(key)
                if state is None:
                    continue
                previous_success = state.get("last_success")
                previous_data = state.get("last_data_at")
                if previous_success is not None and now < previous_success:
                    return False
                if (
                    data_timestamp is not None and previous_data is not None
                    and data_timestamp < previous_data
                ):
                    return False
            for key, data_timestamp in normalized.items():
                state = self._states.setdefault(
                    key,
                    {
                        "last_success": None, "last_data_at": None,
                        "freshness_limit": None, "failures": 0,
                        "consecutive_failures": 0, "last_error": None,
                    },
                )
                previous_data = state.get("last_data_at")
                if data_timestamp is None and previous_data is not None:
                    data_timestamp = previous_data
                state["last_success"] = now
                state["last_data_at"] = data_timestamp
                state["freshness_limit"] = freshness_limit
                state["consecutive_failures"] = 0
                state["last_error"] = None
        return True

    def record_failure(
        self,
        channel: str,
        error: Any,
        symbol: Optional[str] = None,
    ) -> None:
        key = self._key(channel, symbol)
        with self._lock:
            state = self._states.setdefault(
                key,
                {"last_success": None, "failures": 0, "consecutive_failures": 0, "last_error": None},
            )
            state["failures"] += 1
            state["consecutive_failures"] += 1
            state["last_error"] = _safe_error_summary(error)

    def _freshness_state_locked(
        self, channel: str, symbol: Optional[str]
    ) -> Optional[dict[str, Any]]:
        key = (channel, str(symbol).upper() if symbol else "*")
        exact = self._states.get(key)
        if exact is not None and exact.get("last_success") is not None:
            return exact
        fallback = self._states.get((channel, "*"))
        return fallback if fallback is not None else exact

    def _is_fresh_locked(
        self, channel: str, symbol: Optional[str], current: datetime
    ) -> bool:
        state = self._freshness_state_locked(channel, symbol)
        last = (state.get("last_data_at") or state.get("last_success")) if state else None
        if last is None:
            return False
        freshness_limit = (
            state.get("freshness_limit")
            if state and state.get("freshness_limit") is not None
            else self._max_age[channel]
        )
        age = (current - last).total_seconds()
        return 0 <= age <= freshness_limit

    def is_fresh(
        self,
        channel: str,
        symbol: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        current = _utc(now)
        key = self._key(channel, symbol)
        with self._lock:
            return self._is_fresh_locked(channel, key[1] if key[1] != "*" else None, current)

    def can_open_new_entries(self, symbol: str, now: Optional[datetime] = None) -> bool:
        current = _utc(now)
        normalized = _normalize_symbol(symbol)
        with self._lock:
            return all(
                self._is_fresh_locked(channel, normalized, current)
                for channel in self.ENTRY_REQUIRED
            )

    def can_manage_position(self, symbol: str, now: Optional[datetime] = None) -> bool:
        current = _utc(now)
        normalized = _normalize_symbol(symbol)
        with self._lock:
            return all(
                self._is_fresh_locked(channel, normalized, current)
                for channel in self.POSITION_REQUIRED
            )

    def _recent_failure_locked(self, channel: str, symbol: str) -> bool:
        exact = self._states.get((channel, symbol))
        selected = exact if exact is not None else self._states.get((channel, "*"))
        return bool(selected and selected.get("consecutive_failures", 0) > 0)

    def status(self, symbol: str, now: Optional[datetime] = None) -> str:
        current = _utc(now)
        normalized = _normalize_symbol(symbol)
        with self._lock:
            states = [
                self._is_fresh_locked(channel, normalized, current)
                for channel in self.ENTRY_REQUIRED
            ]
            recent_failures = any(
                self._recent_failure_locked(channel, normalized)
                for channel in self.ENTRY_REQUIRED
            )
            if all(states) and not recent_failures:
                return "OK"
            if any(states):
                return "DEGRADED"
            return "DISCONNECTED"

    def snapshot(self, symbol: str, now: Optional[datetime] = None) -> dict[str, Any]:
        current = _utc(now)
        normalized = _normalize_symbol(symbol)
        with self._lock:
            channel_freshness = {
                channel: self._is_fresh_locked(channel, normalized, current)
                for channel in self.DEFAULT_MAX_AGE_SECONDS
            }
            recent_failures = any(
                self._recent_failure_locked(channel, normalized)
                for channel in self.ENTRY_REQUIRED
            )
            entry_states = [channel_freshness[channel] for channel in self.ENTRY_REQUIRED]
            if all(entry_states) and not recent_failures:
                status = "OK"
            elif any(entry_states):
                status = "DEGRADED"
            else:
                status = "DISCONNECTED"

            channels: dict[str, Any] = {}
            for channel in self.DEFAULT_MAX_AGE_SECONDS:
                exact = self._states.get((channel, normalized))
                fallback = self._states.get((channel, "*"))
                if exact is not None and exact.get("last_success") is not None:
                    selected = exact
                elif exact is not None and fallback is not None:
                    selected = dict(fallback)
                    selected["failures"] = (
                        fallback.get("failures", 0) + exact.get("failures", 0)
                    )
                    selected["consecutive_failures"] = exact.get("consecutive_failures", 0)
                    selected["last_error"] = exact.get("last_error") or fallback.get("last_error")
                else:
                    selected = exact if exact is not None else fallback
                state = dict(selected or {})
                last = state.get("last_success")
                data_at = state.get("last_data_at")
                freshness_timestamp = data_at or last
                age = (current - freshness_timestamp).total_seconds() if freshness_timestamp else None
                channels[channel] = {
                    "last_success": last.isoformat() if last else None,
                    "last_data_at": data_at.isoformat() if data_at else None,
                    "age_seconds": age,
                    "freshness_limit_seconds": state.get("freshness_limit", self._max_age[channel]),
                    "fresh": channel_freshness[channel],
                    "failures": state.get("failures", 0),
                    "consecutive_failures": state.get("consecutive_failures", 0),
                    "last_error": state.get("last_error"),
                }

            return {
                "symbol": normalized,
                "status": status,
                "can_open_new_entries": all(entry_states),
                "can_manage_position": all(
                    channel_freshness[channel] for channel in self.POSITION_REQUIRED
                ),
                "channels": channels,
            }

class BinanceUsdMMarketData:
    """Thin public-data adapter around python-binance's USD-M Futures client."""

    def __init__(
        self,
        client: Any = None,
        health: Optional[MarketDataHealth] = None,
    ) -> None:
        if client is None:
            try:
                from binance.client import Client
            except ImportError as exc:
                raise RuntimeError("python-binance is required for Binance market data") from exc
            client = Client(
                api_key=None,
                api_secret=None,
                requests_params=_public_requests_params(),
            )
        self.client = client
        self.health = health or MarketDataHealth()
        self._funding_info_cache: dict[str, dict[str, Any]] = {}
        self._funding_info_loaded_at: Optional[datetime] = None
        self._funding_info_lock = threading.RLock()
        self._funding_info_refresh_lock = threading.Lock()
        self._funding_info_cache_ttl_seconds = 900.0

    def get_all_symbol_rules(
        self,
        expected_symbols: Optional[Iterable[str]] = None,
    ) -> dict[str, SymbolTradingRules]:
        """Fetch active USD-M filters and optionally require caller-owned universe coverage."""
        expected = _expected_symbol_set(expected_symbols)
        try:
            response = self.client.futures_exchange_info()
            received_at = datetime.now(timezone.utc)
            if not isinstance(response, Mapping):
                raise ValueError("exchange-info response must be an object")
            exchange_time = _exchange_timestamp(
                response.get("serverTime"), "exchange-info server time"
            )
            if exchange_time > received_at:
                raise ValueError("exchange-info server time cannot be in the future")
            raw_symbols = response.get("symbols")
            if not isinstance(raw_symbols, list) or not raw_symbols:
                raise ValueError("exchange-info symbols must be a non-empty list")
            if len(raw_symbols) > MAX_EXPECTED_SYMBOLS:
                raise ValueError("exchange-info symbol count exceeds the supported maximum")

            rules: dict[str, SymbolTradingRules] = {}
            seen_symbols: set[str] = set()
            required_filters = {"PRICE_FILTER", "MARKET_LOT_SIZE", "MIN_NOTIONAL"}
            for item in raw_symbols:
                if not isinstance(item, Mapping):
                    raise ValueError("exchange-info symbol entry must be an object")
                symbol = _normalize_response_symbol(
                    item.get("symbol"), "exchange-info symbol entry symbol"
                )
                if symbol in seen_symbols:
                    raise ValueError(f"duplicate exchange-info symbol: {symbol}")
                seen_symbols.add(symbol)
                status = str(item.get("status", "")).upper()
                if not status:
                    raise ValueError(f"exchange-info symbol {symbol} has no status")
                if status != "TRADING":
                    continue
                raw_filters = item.get("filters")
                if not isinstance(raw_filters, list):
                    raise ValueError(f"exchange-info filters for {symbol} must be a list")
                filters: dict[str, Mapping[str, Any]] = {}
                for raw_filter in raw_filters:
                    if not isinstance(raw_filter, Mapping):
                        raise ValueError(f"exchange-info filter for {symbol} must be an object")
                    filter_type = str(raw_filter.get("filterType", "")).upper()
                    if filter_type not in required_filters:
                        continue
                    if filter_type in filters:
                        raise ValueError(f"duplicate {filter_type} for {symbol}")
                    filters[filter_type] = raw_filter
                missing = required_filters - filters.keys()
                if missing:
                    raise ValueError(
                        f"exchange-info filters for {symbol} missing: {', '.join(sorted(missing))}"
                    )
                price_filter = filters["PRICE_FILTER"]
                market_filter = filters["MARKET_LOT_SIZE"]
                notional_filter = filters["MIN_NOTIONAL"]
                rules[symbol] = SymbolTradingRules(
                    symbol=symbol,
                    status=status,
                    price_tick_size=_decimal(price_filter.get("tickSize"), "tickSize"),
                    min_price=_decimal(price_filter.get("minPrice"), "minPrice"),
                    max_price=_decimal(price_filter.get("maxPrice"), "maxPrice"),
                    market_min_qty=_decimal(market_filter.get("minQty"), "market minQty"),
                    market_max_qty=_decimal(market_filter.get("maxQty"), "market maxQty"),
                    market_step_size=_decimal(market_filter.get("stepSize"), "market stepSize"),
                    min_notional=_decimal(notional_filter.get("notional"), "minimum notional"),
                    fetched_at=exchange_time,
                )
            if not rules:
                raise ValueError("exchange-info returned no active USD-M trading symbols")
            missing = (expected or set()) - set(rules)
            if missing:
                raise ValueError(
                    "exchange-info response missing expected active symbols: "
                    + ", ".join(sorted(missing))
                )
            # Publish freshness only after every active symbol, filter, and coverage check passes.
            if not self.health.record_success_batch(
                "symbol_rules",
                {symbol: exchange_time for symbol in rules},
                at=received_at,
            ):
                raise ValueError("out-of-order exchange-info server timestamp")
            return rules
        except Exception as exc:
            self.health.record_failure("symbol_rules", exc)
            raise

    def get_symbol_rules(self, symbol: str) -> SymbolTradingRules:
        """Return one active symbol's rules; prefer get_all_symbol_rules for scans."""
        normalized = _normalize_symbol(symbol)
        rules = self.get_all_symbol_rules()
        if normalized not in rules:
            error = ValueError(f"no active USD-M trading rules for {normalized}")
            self.health.record_failure("symbol_rules", error, normalized)
            raise error
        return rules[normalized]

    def get_mark_price_snapshot(self, symbol: str) -> dict[str, Any]:
        """Fetch a mark price together with its exchange timestamp."""
        symbol = _normalize_symbol(symbol)
        try:
            response = self.client.futures_mark_price(symbol=symbol)
            received_at = datetime.now(timezone.utc)
            if not isinstance(response, Mapping):
                raise ValueError("mark-price response must be an object")
            response_symbol = _normalize_response_symbol(
                response.get("symbol"), "mark-price response symbol"
            )
            if response_symbol != symbol:
                raise ValueError("mark-price response symbol does not match request")
            price = _decimal(response["markPrice"], "markPrice")
            if price <= 0:
                raise ValueError("markPrice must be positive")
            data_at = _exchange_timestamp(response.get("time"), "mark-price time")
            if data_at > received_at:
                raise ValueError("mark-price time cannot be in the future")
            if not self.health.record_success(
                "mark_price", symbol, at=received_at, data_at=data_at
            ):
                raise ValueError("out-of-order mark-price timestamp")
            return {"symbol": symbol, "mark_price": price, "time": data_at}
        except Exception as exc:
            self.health.record_failure("mark_price", exc, symbol)
            raise

    def get_mark_price(self, symbol: str) -> Decimal:
        return self.get_mark_price_snapshot(symbol)["mark_price"]

    def get_mark_prices(
        self,
        expected_symbols: Optional[Iterable[str]] = None,
    ) -> dict[str, Decimal]:
        """Fetch bulk marks and optionally require coverage of a caller-owned universe.

        Binance's bulk endpoint does not echo the caller's scan universe. Callers
        that already know the active symbols (for example, from exchange info)
        should pass them here so a truncated response cannot masquerade as complete.
        Additional symbols in Binance's response are retained.
        """
        expected = _expected_symbol_set(expected_symbols)
        try:
            response = self.client.futures_mark_price()
            received_at = datetime.now(timezone.utc)
            if isinstance(response, Mapping):
                response = [response]
            if not isinstance(response, (list, tuple)):
                raise ValueError("bulk mark-price response must be a list of objects")
            if len(response) > MAX_EXPECTED_SYMBOLS:
                raise ValueError("bulk mark-price response exceeds the supported symbol count")
            result: dict[str, Decimal] = {}
            seen_symbols: set[str] = set()
            parsed_timestamps: dict[str, datetime] = {}
            for item in response:
                if not isinstance(item, Mapping):
                    raise ValueError("bulk mark-price item must be an object")
                symbol = _normalize_response_symbol(
                    item.get("symbol"), "bulk mark-price item symbol"
                )
                if symbol in seen_symbols:
                    raise ValueError(f"duplicate bulk mark-price symbol: {symbol}")
                seen_symbols.add(symbol)
                price = _decimal(item["markPrice"], "markPrice")
                if price <= 0:
                    raise ValueError(f"bulk mark-price value must be positive for {symbol}")
                data_at = _exchange_timestamp(item.get("time"), "mark-price time")
                if data_at > received_at:
                    raise ValueError("exchange data timestamp cannot be in the future")
                result[symbol] = price
                parsed_timestamps[symbol] = data_at
            if not result:
                raise RuntimeError("Binance returned no usable mark prices")
            missing = (expected or set()) - seen_symbols
            if missing:
                raise ValueError(
                    "bulk mark-price response missing expected symbols: "
                    + ", ".join(sorted(missing))
                )
            # Treat a bulk snapshot atomically: no symbol is marked fresh until
            # every returned item and the caller's required coverage have passed.
            if not self.health.record_success_batch(
                "mark_price", parsed_timestamps, at=received_at
            ):
                raise ValueError("bulk mark-price batch contains out-of-order symbol data")
            return result
        except Exception as exc:
            self.health.record_failure("mark_price", exc)
            raise

    def get_order_book(
        self,
        symbol: str,
        *,
        limit: int = 20,
    ) -> OrderBookSnapshot:
        symbol = _normalize_symbol(symbol)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit not in (5, 10, 20, 50, 100, 500, 1000):
            raise ValueError("unsupported USD-M order-book depth limit")
        try:
            raw = self.client.futures_order_book(symbol=symbol, limit=limit)
            received_at = datetime.now(timezone.utc)
            if not isinstance(raw, Mapping):
                raise ValueError("order-book response must be an object")
            if "symbol" in raw:
                raw_symbol = _normalize_response_symbol(
                    raw.get("symbol"), "order-book response symbol"
                )
                if raw_symbol != symbol:
                    raise ValueError("order-book response symbol does not match request")
            update_id = _integer_value(raw.get("lastUpdateId"), "order-book lastUpdateId")
            if update_id <= 0:
                raise ValueError("order-book lastUpdateId must be positive")
            for side_name in ("bids", "asks"):
                levels = raw.get(side_name)
                if isinstance(levels, (list, tuple)) and len(levels) > limit:
                    raise ValueError(f"order-book {side_name} exceed requested depth limit")
            transaction_at = _exchange_timestamp(
                raw.get("T"), "order-book transaction time"
            )
            if transaction_at > received_at:
                raise ValueError("order-book transaction time cannot be in the future")
            if raw.get("E") is not None:
                event_at = _exchange_timestamp(raw.get("E"), "order-book event time")
                if event_at > received_at:
                    raise ValueError("order-book event time cannot be in the future")
                if event_at < transaction_at:
                    raise ValueError("order-book event time cannot precede transaction time")
            mark_snapshot = self.get_mark_price_snapshot(symbol)
            mark_at = mark_snapshot["time"]
            mark_book_skew_ms = abs((mark_at - transaction_at).total_seconds() * 1000)
            if mark_book_skew_ms > MAX_MARK_BOOK_SKEW_MS:
                raise ValueError(
                    "mark-price and order-book timestamps exceed allowed skew"
                )
            book = OrderBookSnapshot.from_raw(
                symbol,
                raw,
                mark_price=mark_snapshot["mark_price"],
                captured_at=transaction_at,
                mark_price_at=mark_at,
            )
            if not self.health.record_success(
                "order_book", symbol, at=received_at, data_at=transaction_at
            ):
                raise ValueError("out-of-order order-book transaction timestamp")
            return book
        except Exception as exc:
            self.health.record_failure("order_book", exc, symbol)
            raise

    def get_klines(
        self,
        symbol: str,
        *,
        interval: str = "5m",
        limit: int = 320,
        closed_only: bool = True,
        now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        symbol = _normalize_symbol(symbol)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1500:
            raise ValueError("kline limit must be between 1 and 1500")
        try:
            _interval_seconds(interval)
            raw = self.client.futures_klines(
                symbol=symbol, interval=interval, limit=limit
            )
            if not isinstance(raw, (list, tuple)):
                raise ValueError("kline response must be a list of rows")
            if len(raw) > limit:
                raise ValueError("kline response exceeds requested limit")
            current_at = _utc(now)
            current_ms = int(current_at.timestamp() * 1000)
            rows: list[dict[str, Any]] = []
            for row in raw:
                if not isinstance(row, (list, tuple)) or len(row) != 12:
                    raise ValueError("each kline row must contain exactly 12 fields")
                open_time = _integer_value(row[0], "kline open time")
                close_time = _integer_value(row[6], "kline close time")
                if open_time <= 0 or close_time <= open_time:
                    raise ValueError("kline timestamps are invalid")
                if open_time > current_ms:
                    raise ValueError("kline open time cannot be in the future")
                if not _valid_kline_open_time(interval, open_time):
                    raise ValueError("kline open time is not aligned to the requested interval")
                expected_close_time = _expected_kline_close_time_ms(
                    interval, open_time
                )
                if close_time != expected_close_time:
                    raise ValueError(
                        "kline close time does not match requested interval"
                    )
                if closed_only and close_time >= current_ms:
                    continue
                candle = {
                    "open_time_ms": open_time,
                    "open": _decimal(row[1], "kline open"),
                    "high": _decimal(row[2], "kline high"),
                    "low": _decimal(row[3], "kline low"),
                    "close": _decimal(row[4], "kline close"),
                    "volume": _decimal(row[5], "kline volume"),
                    "close_time_ms": close_time,
                    "quote_volume": _decimal(row[7], "kline quote volume"),
                    "trades": _integer_value(row[8], "kline trade count"),
                    "taker_buy_base": _decimal(row[9], "taker buy base"),
                    "taker_buy_quote": _decimal(row[10], "taker buy quote"),
                    "is_closed": close_time < current_ms,
                }
                if any(candle[field] <= 0 for field in ("open", "high", "low", "close")):
                    raise ValueError("kline OHLC prices must be positive")
                if (candle["high"] < max(candle["open"], candle["close"], candle["low"])
                        or candle["low"] > min(candle["open"], candle["close"], candle["high"])):
                    raise ValueError("kline high/low values are inconsistent")
                if (candle["volume"] < 0 or candle["quote_volume"] < 0
                        or candle["trades"] < 0 or candle["taker_buy_base"] < 0
                        or candle["taker_buy_quote"] < 0):
                    raise ValueError("kline volume and trade counts cannot be negative")
                if (candle["taker_buy_base"] > candle["volume"]
                        or candle["taker_buy_quote"] > candle["quote_volume"]):
                    raise ValueError("kline taker-buy volume exceeds total volume")
                if rows and (
                    open_time <= rows[-1]["open_time_ms"]
                    or close_time <= rows[-1]["close_time_ms"]
                ):
                    raise ValueError("klines must be strictly chronological without duplicates")
                if rows and open_time != rows[-1]["close_time_ms"] + 1:
                    raise ValueError("klines contain a missing interval between candles")
                rows.append(candle)
            if not rows:
                raise RuntimeError(f"Binance returned no closed klines for {symbol}")
            latest_row = rows[-1]
            interval_seconds = (
                latest_row["close_time_ms"] - latest_row["open_time_ms"] + 1
            ) / 1000.0
            if latest_row["is_closed"]:
                latest_data_at = datetime.fromtimestamp(
                    latest_row["close_time_ms"] / 1000, tz=timezone.utc
                )
            else:
                # An in-progress candle is a live snapshot, not future-dated data.
                latest_data_at = current_at
            if not self.health.record_success(
                "klines",
                symbol,
                at=current_at,
                data_at=latest_data_at,
                max_age_seconds=interval_seconds + 60.0,
            ):
                raise ValueError("out-of-order kline data timestamp")
            return rows
        except Exception as exc:
            self.health.record_failure("klines", exc, symbol)
            raise

    def get_premium_index(self, symbol: str) -> dict[str, Any]:
        """Return the current mark/index and latest funding snapshot from premiumIndex."""
        symbol = _normalize_symbol(symbol)
        try:
            response = self.client.futures_mark_price(symbol=symbol)
            if not isinstance(response, Mapping):
                raise ValueError("premium-index response must be an object")
            response_symbol = _normalize_response_symbol(
                response.get("symbol"), "premium-index response symbol"
            )
            if response_symbol != symbol:
                raise ValueError("premium-index response symbol does not match request")
            mark_price = _decimal(response["markPrice"], "premium-index markPrice")
            index_price = _decimal(response["indexPrice"], "premium-index indexPrice")
            last_funding_rate = _decimal(
                response["lastFundingRate"], "premium-index lastFundingRate"
            )
            if mark_price <= 0 or index_price <= 0:
                raise ValueError("premium-index prices must be positive")
            snapshot_at = _exchange_timestamp(response.get("time"), "premium-index time")
            next_funding_time = _integer_value(
                response.get("nextFundingTime"), "next funding time"
            )
            if next_funding_time <= 0:
                raise ValueError("next funding time must be positive")
            if next_funding_time <= int(snapshot_at.timestamp() * 1000):
                raise ValueError("next funding time must be after the premium-index snapshot")
            result = {
                "symbol": symbol,
                "mark_price": mark_price,
                "index_price": index_price,
                "last_funding_rate": last_funding_rate,
                "next_funding_time_ms": next_funding_time,
                "time_ms": int(response["time"]),
            }
            if not self.health.record_success(
                "premium_index", symbol, data_at=snapshot_at
            ):
                raise ValueError("out-of-order premium-index timestamp")
            return result
        except Exception as exc:
            self.health.record_failure("premium_index", exc, symbol)
            raise

    def get_funding_info(self) -> dict[str, dict[str, Any]]:
        """Fetch funding interval/cap adjustments under one serialized refresh."""
        with self._funding_info_refresh_lock:
            try:
                funding_info_method = getattr(
                    self.client, "futures_v1_get_funding_info", None
                )
                if not callable(funding_info_method):
                    funding_info_method = getattr(
                        self.client, "futures_funding_info", None
                    )
                if not callable(funding_info_method):
                    raise RuntimeError(
                        "python-binance client lacks the public USD-M funding-info method"
                    )
                response = funding_info_method()
                if not isinstance(response, list):
                    raise ValueError("funding-info response must be a list")
                if len(response) > MAX_EXPECTED_SYMBOLS:
                    raise ValueError("funding-info response exceeds the supported symbol count")
                parsed: dict[str, dict[str, Any]] = {}
                for item in response:
                    if not isinstance(item, Mapping):
                        raise ValueError("funding-info item must be an object")
                    symbol = _normalize_response_symbol(
                        item.get("symbol"), "funding-info response symbol"
                    )
                    if symbol in parsed:
                        raise ValueError("funding-info response contains duplicate symbols")
                    interval_hours = _integer_value(
                        item.get("fundingIntervalHours"), "funding interval hours"
                    )
                    if not 1 <= interval_hours <= 24:
                        raise ValueError("funding interval hours must be from 1 to 24")
                    cap = _decimal(
                        item.get("adjustedFundingRateCap"), "adjusted funding rate cap"
                    )
                    floor = _decimal(
                        item.get("adjustedFundingRateFloor"), "adjusted funding rate floor"
                    )
                    if cap <= 0 or floor >= 0 or floor >= cap:
                        raise ValueError("funding-info cap/floor bounds are invalid")
                    if "disclaimer" in item and not isinstance(item["disclaimer"], bool):
                        raise ValueError("funding-info disclaimer must be boolean")
                    parsed[symbol] = {
                        "symbol": symbol,
                        "funding_interval_hours": interval_hours,
                        "adjusted_funding_rate_cap": cap,
                        "adjusted_funding_rate_floor": floor,
                        "disclaimer": item.get("disclaimer", False),
                    }
                received_at = datetime.now(timezone.utc)
                with self._funding_info_lock:
                    if not self.health.record_success(
                        "funding_info", at=received_at, data_at=received_at
                    ):
                        raise ValueError("out-of-order funding-info receive timestamp")
                    self._funding_info_cache = parsed
                    self._funding_info_loaded_at = received_at
                return {symbol: dict(value) for symbol, value in parsed.items()}
            except Exception as exc:
                # Record the failure before releasing the refresh lock. A later
                # successful refresh then resets consecutive failures in order.
                self.health.record_failure("funding_info", exc)
                raise

    def _funding_interval_hours_for(self, symbol: str) -> int:
        now = datetime.now(timezone.utc)
        with self._funding_info_lock:
            loaded_at = self._funding_info_loaded_at
            cache_age = (
                (now - loaded_at).total_seconds() if loaded_at is not None else None
            )
            cache_is_fresh = (
                cache_age is not None
                and 0 <= cache_age <= self._funding_info_cache_ttl_seconds
            )
        if not cache_is_fresh:
            self.get_funding_info()
        with self._funding_info_lock:
            return self._funding_info_cache.get(
                symbol, {"funding_interval_hours": 8}
            )["funding_interval_hours"]

    def get_funding_rate(self, symbol: str) -> dict[str, Any]:
        """Return the most recent settled funding event from funding-rate history."""
        symbol = _normalize_symbol(symbol)
        try:
            funding_interval_hours = self._funding_interval_hours_for(symbol)
            response = self.client.futures_funding_rate(symbol=symbol, limit=1)
            if not isinstance(response, list) or len(response) != 1:
                raise ValueError("funding-rate response must contain exactly one record")
            item = response[0]
            if not isinstance(item, Mapping):
                raise ValueError("funding-rate response must contain an object")
            response_symbol = _normalize_response_symbol(
                item.get("symbol"), "funding-rate response symbol"
            )
            if response_symbol != symbol:
                raise ValueError("funding-rate response symbol does not match request")
            funding_time = _exchange_timestamp(item.get("fundingTime"), "funding time")
            funding_rate = _decimal(item["fundingRate"], "fundingRate")
            funding_mark_price = _decimal(item["markPrice"], "funding markPrice")
            if funding_mark_price <= 0:
                raise ValueError("funding markPrice must be positive")
            rate_type = item.get("rateType")
            if rate_type not in ("Regular", "Special"):
                raise ValueError("funding rateType must be Regular or Special")
            result = {
                "symbol": symbol,
                "funding_rate": funding_rate,
                "funding_mark_price": funding_mark_price,
                "rate_type": rate_type,
                "funding_time_ms": int(item["fundingTime"]),
            }
            if not self.health.record_success(
                "funding", symbol, data_at=funding_time,
                max_age_seconds=funding_interval_hours * 3600.0 + 300.0,
            ):
                raise ValueError("out-of-order settled funding timestamp")
            return result
        except Exception as exc:
            self.health.record_failure("funding", exc, symbol)
            raise

    def get_funding_history(
        self,
        symbol: str,
        *,
        start_time_ms: Optional[int] = None,
        end_time_ms: Optional[int] = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return validated, time-ordered settled funding events for staging/reconciliation.

        This method only retrieves public exchange history. It does not book cash flow.
        """
        symbol = _normalize_symbol(symbol)
        for field, value in (("start_time_ms", start_time_ms), ("end_time_ms", end_time_ms)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(f"{field} must be a non-negative integer")
        if start_time_ms is not None and end_time_ms is not None and start_time_ms > end_time_ms:
            raise ValueError("start_time_ms cannot exceed end_time_ms")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer from 1 to 1000")
        try:
            funding_interval_hours = self._funding_interval_hours_for(symbol)
            params: dict[str, Any] = {"symbol": symbol, "limit": limit}
            if start_time_ms is not None:
                params["startTime"] = start_time_ms
            if end_time_ms is not None:
                params["endTime"] = end_time_ms
            response = self.client.futures_funding_rate(**params)
            if not isinstance(response, list):
                raise ValueError("funding-history response must be a list")
            if len(response) > limit:
                raise ValueError("funding-history response exceeds requested limit")
            events: list[dict[str, Any]] = []
            previous_time = None
            for item in response:
                if not isinstance(item, Mapping):
                    raise ValueError("funding-history item must be an object")
                response_symbol = _normalize_response_symbol(
                    item.get("symbol"), "funding-history response symbol"
                )
                if response_symbol != symbol:
                    raise ValueError("funding-history response symbol does not match request")
                funding_time = _exchange_timestamp(item.get("fundingTime"), "funding time")
                funding_time_ms = int(item["fundingTime"])
                if previous_time is not None and funding_time_ms <= previous_time:
                    raise ValueError("funding-history events must have unique ascending timestamps")
                previous_time = funding_time_ms
                rate = _decimal(item.get("fundingRate"), "fundingRate")
                mark = _decimal(item.get("markPrice"), "funding markPrice")
                if mark <= 0:
                    raise ValueError("funding markPrice must be positive")
                rate_type = item.get("rateType")
                if rate_type not in ("Regular", "Special"):
                    raise ValueError("funding rateType must be Regular or Special")
                events.append({
                    "event_id": f"{symbol}:{funding_time_ms}",
                    "symbol": symbol,
                    "funding_rate": rate,
                    "funding_mark_price": mark,
                    "rate_type": rate_type,
                    "funding_time_ms": funding_time_ms,
                    "funding_time": funding_time.isoformat(),
                })
            if events:
                if not self.health.record_success(
                    "funding", symbol,
                    data_at=datetime.fromtimestamp(
                        events[-1]["funding_time_ms"] / 1000, tz=timezone.utc
                    ),
                    max_age_seconds=funding_interval_hours * 3600.0 + 300.0,
                ):
                    raise ValueError("out-of-order funding history timestamp")
            return events
        except Exception as exc:
            self.health.record_failure("funding", exc, symbol)
            raise

    def get_open_interest(self, symbol: str) -> dict[str, Any]:
        symbol = _normalize_symbol(symbol)
        try:
            response = self.client.futures_open_interest(symbol=symbol)
            if not isinstance(response, Mapping):
                raise ValueError("open-interest response must be an object")
            response_symbol = _normalize_response_symbol(
                response.get("symbol"), "open-interest response symbol"
            )
            if response_symbol != symbol:
                raise ValueError("open-interest response symbol does not match request")
            open_interest = _decimal(response["openInterest"], "openInterest")
            if open_interest <= 0:
                raise ValueError("openInterest must be positive")
            data_at = _exchange_timestamp(response.get("time"), "open-interest time")
            result = {
                "symbol": symbol,
                "open_interest": open_interest,
                "time_ms": int(response["time"]),
            }
            if not self.health.record_success("open_interest", symbol, data_at=data_at):
                raise ValueError("out-of-order open-interest timestamp")
            return result
        except Exception as exc:
            self.health.record_failure("open_interest", exc, symbol)
            raise

    def get_24h_ticker(
        self,
        symbol: Optional[str] = None,
        *,
        expected_symbols: Optional[Iterable[str]] = None,
    ) -> Any:
        normalized = _normalize_symbol(symbol) if symbol is not None else None
        expected = _expected_symbol_set(expected_symbols)
        if normalized and expected is not None:
            raise ValueError("expected_symbols is only valid for a bulk 24h ticker request")
        try:
            response = (
                self.client.futures_ticker(symbol=normalized)
                if normalized else self.client.futures_ticker()
            )
            received_at = datetime.now(timezone.utc)
            if normalized:
                if not isinstance(response, Mapping):
                    raise ValueError("24h ticker response must be an object")
                items = [response]
            else:
                if not isinstance(response, (list, tuple)) or not response:
                    raise RuntimeError("Binance returned no 24h ticker data")
                if len(response) > MAX_EXPECTED_SYMBOLS:
                    raise ValueError("bulk 24h ticker response exceeds the supported symbol count")
                items = response

            validated: list[tuple[str, datetime]] = []
            seen_symbols: set[str] = set()
            for item in items:
                if not isinstance(item, Mapping):
                    raise ValueError("24h ticker item must be an object")
                item_symbol = _normalize_response_symbol(
                    item.get("symbol"), "24h ticker item symbol"
                )
                if normalized and item_symbol != normalized:
                    raise ValueError("24h ticker response symbol does not match request")
                if item_symbol in seen_symbols:
                    raise ValueError(f"duplicate 24h ticker symbol: {item_symbol}")
                seen_symbols.add(item_symbol)

                last_price = _decimal(item.get("lastPrice"), "24h ticker lastPrice")
                quote_volume = _decimal(item.get("quoteVolume"), "24h ticker quoteVolume")
                _decimal(item.get("priceChangePercent"), "24h ticker priceChangePercent")
                if last_price <= 0:
                    raise ValueError("24h ticker lastPrice must be positive")
                if quote_volume < 0:
                    raise ValueError("24h ticker quoteVolume cannot be negative")
                data_at = _exchange_timestamp(item.get("closeTime"), "24h ticker close time")
                if data_at > received_at:
                    raise ValueError("exchange data timestamp cannot be in the future")
                validated.append((item_symbol, data_at))

            missing = (expected or set()) - seen_symbols
            if missing:
                raise ValueError(
                    "bulk 24h ticker response missing expected symbols: "
                    + ", ".join(sorted(missing))
                )
            # Only mark the batch healthy after every item and required coverage pass.
            if not self.health.record_success_batch(
                "ticker_24h", dict(validated), at=received_at
            ):
                raise ValueError("bulk 24h ticker batch contains out-of-order symbol data")
            return response
        except Exception as exc:
            self.health.record_failure("ticker_24h", exc, normalized)
            raise

    def close(self) -> None:
        close = getattr(self.client, "close_connection", None)
        if callable(close):
            close()
