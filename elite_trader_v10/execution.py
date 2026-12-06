"""Deterministic paper-only execution simulation using visible order-book depth."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN
import math
from typing import Any, Mapping, Optional


# Bump when depth walking, chunk allocation, fees, or other fill semantics change.
PAPER_EXECUTION_MODEL_VERSION = "paper-depth-v3"


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _utc(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class BookLevel:
    price: Decimal
    quantity: Decimal

    def __post_init__(self) -> None:
        price = _d(self.price, "book level price")
        quantity = _d(self.quantity, "book level quantity")
        if price <= 0 or quantity <= 0:
            raise ValueError("book level price and quantity must be positive")
        object.__setattr__(self, "price", price)
        object.__setattr__(self, "quantity", quantity)


MAX_MARK_BOOK_SKEW_MS = 2000


@dataclass(frozen=True)
class OrderBookSnapshot:
    symbol: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    mark_price: Decimal
    captured_at: datetime
    mark_price_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("order-book symbol must be non-empty")
        bids = tuple(
            level if isinstance(level, BookLevel) else BookLevel(*level)
            for level in self.bids
        )
        asks = tuple(
            level if isinstance(level, BookLevel) else BookLevel(*level)
            for level in self.asks
        )
        if not bids or not asks:
            raise ValueError("both bid and ask depth are required")
        if any(bids[i].price < bids[i + 1].price for i in range(len(bids) - 1)):
            raise ValueError("bids must be sorted from highest to lowest")
        if any(asks[i].price > asks[i + 1].price for i in range(len(asks) - 1)):
            raise ValueError("asks must be sorted from lowest to highest")
        if any(bids[i].price == bids[i + 1].price for i in range(len(bids) - 1)):
            raise ValueError("bid price levels must be unique")
        if any(asks[i].price == asks[i + 1].price for i in range(len(asks) - 1)):
            raise ValueError("ask price levels must be unique")
        if bids[0].price >= asks[0].price:
            raise ValueError("best bid must be below best ask")
        mark = _d(self.mark_price, "mark_price")
        if mark <= 0:
            raise ValueError("mark_price must be positive")
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "bids", bids)
        object.__setattr__(self, "asks", asks)
        captured_at = _utc(self.captured_at)
        mark_price_at = (
            _utc(self.mark_price_at) if self.mark_price_at is not None else captured_at
        )
        if abs((mark_price_at - captured_at).total_seconds() * 1000) > MAX_MARK_BOOK_SKEW_MS:
            raise ValueError("mark-price and order-book timestamps exceed allowed skew")
        object.__setattr__(self, "mark_price", mark)
        object.__setattr__(self, "captured_at", captured_at)
        object.__setattr__(self, "mark_price_at", mark_price_at)

    @classmethod
    def from_raw(
        cls,
        symbol: str,
        payload: Mapping[str, Any],
        mark_price: Any,
        captured_at: Optional[datetime] = None,
        mark_price_at: Optional[datetime] = None,
    ) -> "OrderBookSnapshot":
        if not isinstance(payload, Mapping):
            raise ValueError("order-book payload must be an object")

        def parse_levels(name: str) -> tuple[BookLevel, ...]:
            raw_levels = payload.get(name)
            if not isinstance(raw_levels, (list, tuple)) or not raw_levels:
                raise ValueError(f"order-book {name} must be a non-empty list")
            parsed: list[BookLevel] = []
            for index, level in enumerate(raw_levels):
                if not isinstance(level, (list, tuple)) or len(level) != 2:
                    raise ValueError(
                        f"order-book {name} level {index} must contain price and quantity"
                    )
                parsed.append(BookLevel(level[0], level[1]))
            return tuple(parsed)

        return cls(
            symbol=symbol,
            bids=parse_levels("bids"),
            asks=parse_levels("asks"),
            mark_price=_d(mark_price, "mark_price"),
            captured_at=_utc(captured_at),
            mark_price_at=mark_price_at,
        )


@dataclass(frozen=True)
class SymbolTradingRules:
    """Validated Binance USD-M trading filters for one currently trading symbol."""

    symbol: str
    status: str
    price_tick_size: Decimal
    min_price: Decimal
    max_price: Decimal
    market_min_qty: Decimal
    market_max_qty: Decimal
    market_step_size: Decimal
    min_notional: Decimal
    fetched_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("trading-rules symbol must be non-empty")
        status = str(self.status).upper()
        if status != "TRADING":
            raise ValueError("symbol trading rules require TRADING status")
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "status", status)
        for field in (
            "price_tick_size", "min_price", "max_price",
            "market_min_qty", "market_max_qty", "market_step_size",
            "min_notional",
        ):
            object.__setattr__(self, field, _d(getattr(self, field), field))
        if self.price_tick_size <= 0 or self.market_step_size <= 0:
            raise ValueError("price tick size and market step size must be positive")
        if self.min_price < 0 or self.max_price < 0:
            raise ValueError("price bounds cannot be negative")
        if self.max_price > 0 and self.max_price < self.min_price:
            raise ValueError("maximum price cannot be below minimum price")
        if self.market_min_qty < 0 or self.market_max_qty < 0:
            raise ValueError("market quantity bounds cannot be negative")
        if self.market_max_qty > 0 and self.market_max_qty < self.market_min_qty:
            raise ValueError("maximum market quantity cannot be below minimum quantity")
        if self.min_notional <= 0:
            raise ValueError("minimum notional must be positive")
        if self.fetched_at is not None:
            object.__setattr__(self, "fetched_at", _utc(self.fetched_at))

    def executable_market_quantity(
        self, requested: Any, mark_price: Optional[Any] = None
    ) -> tuple[Decimal, str]:
        requested_qty = _d(requested, "requested quantity")
        mark = None if mark_price is None else _d(mark_price, "mark price")
        executable = (
            requested_qty / self.market_step_size
        ).to_integral_value(rounding=ROUND_DOWN) * self.market_step_size
        if executable <= 0 or executable < self.market_min_qty:
            return Decimal("0"), "BELOW_MINIMUM_QUANTITY"
        if self.market_max_qty > 0 and executable > self.market_max_qty:
            return Decimal("0"), "ABOVE_MAXIMUM_QUANTITY"
        if mark is not None and executable * mark < self.min_notional:
            return Decimal("0"), "BELOW_MINIMUM_NOTIONAL"
        return executable, ""

    def plan_market_orders(
        self, requested: Any, mark_price: Optional[Any] = None
    ) -> tuple[Decimal, tuple[Decimal, ...], str]:
        """Plan valid order chunks; total visible depth is still consumed only once."""
        requested_qty = _d(requested, "requested quantity")
        mark = None if mark_price is None else _d(mark_price, "mark price")
        rounded_total = (
            requested_qty / self.market_step_size
        ).to_integral_value(rounding=ROUND_DOWN) * self.market_step_size
        if rounded_total <= 0 or rounded_total < self.market_min_qty:
            return Decimal("0"), (), "BELOW_MINIMUM_QUANTITY"
        if mark is not None and rounded_total * mark < self.min_notional:
            return Decimal("0"), (), "BELOW_MINIMUM_NOTIONAL"

        minimum_order_qty = self.market_min_qty
        if mark is not None:
            minimum_order_qty = max(minimum_order_qty, self.min_notional / mark)
        min_units = int(
            (minimum_order_qty / self.market_step_size).to_integral_value(
                rounding=ROUND_CEILING
            )
        )
        if self.market_max_qty > 0:
            max_units = int(
                (self.market_max_qty / self.market_step_size).to_integral_value(
                    rounding=ROUND_DOWN
                )
            )
        else:
            max_units = int(
                (rounded_total / self.market_step_size).to_integral_value(
                    rounding=ROUND_DOWN
                )
            )
        if max_units <= 0 or max_units < min_units:
            return Decimal("0"), (), "MARKET_FILTERS_INCOMPATIBLE"

        total_units = int(
            (rounded_total / self.market_step_size).to_integral_value(
                rounding=ROUND_DOWN
            )
        )
        chunk_count = (total_units + max_units - 1) // max_units
        if total_units >= chunk_count * min_units:
            base_units, extra_units = divmod(total_units, chunk_count)
            chunks = tuple(
                Decimal(base_units + (1 if index < extra_units else 0))
                * self.market_step_size
                for index in range(chunk_count)
            )
            return rounded_total, chunks, (
                "QUANTITY_STEP_ROUNDED" if rounded_total < requested_qty else ""
            )

        # If the final remainder cannot meet the per-order minimum, execute only
        # the largest valid set of full-size chunks and expose the residual.
        valid_chunk_count = chunk_count - 1
        if valid_chunk_count <= 0:
            return Decimal("0"), (), "MARKET_FILTERS_INCOMPATIBLE"
        executable = Decimal(valid_chunk_count * max_units) * self.market_step_size
        chunks = tuple(self.market_step_size * max_units for _ in range(valid_chunk_count))
        return executable, chunks, "MAXIMUM_ORDER_QTY_PARTIAL"

    def price_filter_reason(self, price: Any) -> Optional[str]:
        value = _d(price, "order-book price")
        if self.min_price > 0 and value < self.min_price:
            return "PRICE_BELOW_MINIMUM"
        if self.max_price > 0 and value > self.max_price:
            return "PRICE_ABOVE_MAXIMUM"
        if (value - self.min_price) % self.price_tick_size != 0:
            return "PRICE_TICK_SIZE_VIOLATION"
        return None


@dataclass(frozen=True)
class ExecutionConfig:
    taker_fee_rate: Decimal = Decimal("0.0005")
    max_spread_bps: Decimal = Decimal("25")
    max_slippage_bps: Decimal = Decimal("50")
    max_book_age_ms: int = 2000
    assumed_latency_ms: int = 150
    depth_participation_rate: Decimal = Decimal("0.25")
    require_symbol_rules: bool = False
    allow_order_chunking: bool = False
    max_symbol_rules_age_seconds: float = 86400.0

    def __post_init__(self) -> None:
        for field in (
            "taker_fee_rate",
            "max_spread_bps",
            "max_slippage_bps",
            "depth_participation_rate",
        ):
            object.__setattr__(self, field, _d(getattr(self, field), field))
        if self.taker_fee_rate < 0 or self.taker_fee_rate > Decimal("0.01"):
            raise ValueError("taker_fee_rate must be between 0 and 1%")
        if self.max_spread_bps <= 0 or self.max_slippage_bps <= 0:
            raise ValueError("spread and slippage limits must be positive")
        if (isinstance(self.max_book_age_ms, bool)
                or not isinstance(self.max_book_age_ms, int)
                or self.max_book_age_ms <= 0):
            raise ValueError("max_book_age_ms must be a positive integer")
        if (isinstance(self.assumed_latency_ms, bool)
                or not isinstance(self.assumed_latency_ms, int)
                or self.assumed_latency_ms < 0):
            raise ValueError("assumed_latency_ms must be a non-negative integer")
        if not (Decimal("0") < self.depth_participation_rate <= Decimal("1")):
            raise ValueError("depth_participation_rate must be in (0, 1]")
        if not isinstance(self.require_symbol_rules, bool):
            raise ValueError("require_symbol_rules must be a boolean")
        if not isinstance(self.allow_order_chunking, bool):
            raise ValueError("allow_order_chunking must be a boolean")
        if isinstance(self.max_symbol_rules_age_seconds, bool):
            raise ValueError("max_symbol_rules_age_seconds must be finite and positive")
        try:
            rules_age = float(self.max_symbol_rules_age_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "max_symbol_rules_age_seconds must be finite and positive"
            ) from exc
        if not math.isfinite(rules_age) or rules_age <= 0:
            raise ValueError("max_symbol_rules_age_seconds must be finite and positive")
        object.__setattr__(self, "max_symbol_rules_age_seconds", rules_age)


@dataclass(frozen=True)
class FillSlice:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class PaperOrderFill:
    requested_qty: Decimal
    filled_qty: Decimal
    unfilled_qty: Decimal
    average_price: Optional[Decimal]
    notional_usdt: Decimal
    fee_usdt: Decimal
    status: str
    fills: tuple[FillSlice, ...]


@dataclass(frozen=True)
class PaperFill:
    accepted: bool
    status: str
    reason: str
    symbol: str
    side: str
    requested_qty: Decimal
    filled_qty: Decimal
    unfilled_qty: Decimal
    average_price: Optional[Decimal]
    notional_usdt: Decimal
    fee_usdt: Decimal
    reference_mid: Decimal
    spread_bps: Decimal
    slippage_bps: Optional[Decimal]
    effective_book_age_ms: int
    fills: tuple[FillSlice, ...]
    executable_qty: Optional[Decimal] = None
    order_quantities: tuple[Decimal, ...] = ()
    order_fills: tuple[PaperOrderFill, ...] = ()


class PaperExecutionSimulator:
    """Simulate marketable orders against a captured book; contains no exchange client."""

    def __init__(
        self,
        config: Optional[ExecutionConfig] = None,
        symbol_rules: Optional[Mapping[str, SymbolTradingRules]] = None,
    ) -> None:
        if config is None:
            config = ExecutionConfig()
        elif not isinstance(config, ExecutionConfig):
            raise TypeError("config must be an ExecutionConfig")
        self.config = config
        if symbol_rules is None:
            symbol_rules = {}
        elif not isinstance(symbol_rules, Mapping):
            raise TypeError("symbol_rules must be a mapping")
        self.symbol_rules: dict[str, SymbolTradingRules] = {}
        for symbol, rules in symbol_rules.items():
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("symbol_rules keys must be non-empty strings")
            if not isinstance(rules, SymbolTradingRules):
                raise ValueError("symbol_rules values must be SymbolTradingRules")
            normalized = symbol.strip().upper()
            if normalized != rules.symbol:
                raise ValueError("symbol_rules key must match the rules symbol")
            if normalized in self.symbol_rules:
                raise ValueError(f"duplicate symbol-rules key: {normalized}")
            self.symbol_rules[normalized] = rules

    @classmethod
    def from_market_data(
        cls,
        market_data: Any,
        config: Optional[ExecutionConfig] = None,
    ) -> "PaperExecutionSimulator":
        if config is None:
            effective_config = ExecutionConfig(require_symbol_rules=True)
        elif not isinstance(config, ExecutionConfig):
            raise TypeError("config must be an ExecutionConfig")
        else:
            effective_config = config
        if not effective_config.require_symbol_rules:
            raise ValueError("from_market_data requires require_symbol_rules=True")
        simulator = cls(effective_config)
        simulator.refresh_symbol_rules(market_data)
        return simulator

    def refresh_symbol_rules(self, market_data: Any) -> dict[str, SymbolTradingRules]:
        """Atomically replace rules from a fresh public exchange-info snapshot."""
        getter = getattr(market_data, "get_all_symbol_rules", None)
        if not callable(getter):
            raise ValueError("market_data must provide get_all_symbol_rules()")
        incoming = getter()
        if not isinstance(incoming, Mapping) or not incoming:
            raise ValueError("exchange-info rules snapshot must be a non-empty mapping")
        now = datetime.now(timezone.utc)
        validated: dict[str, SymbolTradingRules] = {}
        for symbol, rules in incoming.items():
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("exchange-info rules mapping contains an invalid symbol entry")
            normalized = symbol.strip().upper()
            if not isinstance(rules, SymbolTradingRules) or normalized != rules.symbol:
                raise ValueError("exchange-info rules mapping contains an invalid symbol entry")
            if normalized in validated:
                raise ValueError(f"duplicate exchange-info rules key: {normalized}")
            if rules.fetched_at is None:
                raise ValueError(f"symbol rules timestamp missing for {normalized}")
            age = (now - rules.fetched_at).total_seconds()
            if age < 0 or age > self.config.max_symbol_rules_age_seconds:
                raise ValueError(f"symbol rules are not fresh for {normalized}")
            validated[normalized] = rules
        # Replace only after the complete new snapshot has passed validation.
        self.symbol_rules = validated
        return dict(validated)

    def symbol_rules_error(
        self, symbol: str, now: Optional[datetime] = None
    ) -> Optional[str]:
        rules = self.symbol_rules.get(str(symbol).upper())
        if rules is None:
            return "SYMBOL_RULES_UNAVAILABLE" if self.config.require_symbol_rules else None
        if rules.fetched_at is None:
            return "SYMBOL_RULES_TIMESTAMP_MISSING"
        age = (_utc(now) - rules.fetched_at).total_seconds()
        if age < 0:
            return "SYMBOL_RULES_TIMESTAMP_IN_FUTURE"
        if age > self.config.max_symbol_rules_age_seconds:
            return "SYMBOL_RULES_STALE"
        return None

    def symbol_rules_available(self, symbol: str, now: Optional[datetime] = None) -> bool:
        return self.symbol_rules_error(symbol, now) is None

    def symbol_rules_status(
        self, symbol: str, now: Optional[datetime] = None
    ) -> dict[str, Any]:
        normalized = str(symbol).upper()
        rules = self.symbol_rules.get(normalized)
        if rules is None:
            reason = "SYMBOL_RULES_UNAVAILABLE" if self.config.require_symbol_rules else "SYMBOL_RULES_NOT_CONFIGURED"
            return {
                "symbol": normalized,
                "available": False,
                "fresh": False,
                "reason": reason,
                "fetched_at": None,
                "age_seconds": None,
                "max_age_seconds": self.config.max_symbol_rules_age_seconds,
            }
        reason = self.symbol_rules_error(normalized, now)
        age = None
        if rules.fetched_at is not None:
            age = (_utc(now) - rules.fetched_at).total_seconds()
        return {
            "symbol": normalized,
            "available": True,
            "fresh": reason is None,
            "reason": reason,
            "fetched_at": rules.fetched_at.isoformat() if rules.fetched_at else None,
            "age_seconds": age,
            "max_age_seconds": self.config.max_symbol_rules_age_seconds,
            "price_tick_size": str(rules.price_tick_size),
            "market_min_qty": str(rules.market_min_qty),
            "market_max_qty": str(rules.market_max_qty),
            "market_step_size": str(rules.market_step_size),
            "min_notional": str(rules.min_notional),
        }

    def price_filter_reason(self, symbol: str, price: Any) -> Optional[str]:
        rules = self.symbol_rules.get(str(symbol).upper())
        if rules is None:
            return "SYMBOL_RULES_UNAVAILABLE" if self.config.require_symbol_rules else None
        return rules.price_filter_reason(price)

    @staticmethod
    def _rejected(
        book: OrderBookSnapshot,
        side: str,
        quantity: Decimal,
        reason: str,
        mid: Decimal,
        spread_bps: Decimal,
        age_ms: int,
        executable_qty: Optional[Decimal] = None,
    ) -> PaperFill:
        return PaperFill(
            accepted=False,
            status="REJECTED",
            reason=reason,
            symbol=book.symbol,
            side=side,
            requested_qty=quantity,
            filled_qty=Decimal("0"),
            unfilled_qty=quantity,
            average_price=None,
            notional_usdt=Decimal("0"),
            fee_usdt=Decimal("0"),
            reference_mid=mid,
            spread_bps=spread_bps,
            slippage_bps=None,
            effective_book_age_ms=age_ms,
            fills=(),
            executable_qty=executable_qty,
        )

    def book_freshness(
        self,
        book: OrderBookSnapshot,
        now: Optional[datetime] = None,
    ) -> tuple[bool, str, int]:
        """Return freshness, rejection reason, and effective age for a captured book."""
        current = _utc(now)
        age = (current - book.captured_at).total_seconds()
        if age < 0:
            return False, "BOOK_TIMESTAMP_IN_FUTURE", 0
        age_ms = math.ceil(age * 1000) + self.config.assumed_latency_ms
        if age_ms > self.config.max_book_age_ms:
            return False, "STALE_ORDER_BOOK", age_ms
        return True, "", age_ms

    @staticmethod
    def _allocate_order_fills(
        order_quantities: tuple[Decimal, ...],
        aggregate_fills: list[FillSlice],
        fee_rate: Decimal,
    ) -> tuple[PaperOrderFill, ...]:
        """Allocate one shared depth walk to sequential planned order chunks."""
        results: list[PaperOrderFill] = []
        chunk_index = 0
        chunk_fills: list[FillSlice] = []
        chunk_filled = Decimal("0")

        def finish_chunk(index: int, fills: list[FillSlice], filled: Decimal) -> PaperOrderFill:
            requested = order_quantities[index]
            notional = sum(
                (item.price * item.quantity for item in fills), Decimal("0")
            )
            average = notional / filled if filled > 0 else None
            fee = notional * fee_rate
            unfilled = requested - filled
            status = "FILLED" if unfilled == 0 else ("PARTIAL" if filled > 0 else "UNFILLED")
            return PaperOrderFill(
                requested_qty=requested,
                filled_qty=filled,
                unfilled_qty=unfilled,
                average_price=average,
                notional_usdt=notional,
                fee_usdt=fee,
                status=status,
                fills=tuple(fills),
            )

        for aggregate in aggregate_fills:
            slice_remaining = aggregate.quantity
            while slice_remaining > 0 and chunk_index < len(order_quantities):
                chunk_remaining = order_quantities[chunk_index] - chunk_filled
                take = min(slice_remaining, chunk_remaining)
                chunk_fills.append(FillSlice(price=aggregate.price, quantity=take))
                chunk_filled += take
                slice_remaining -= take
                if chunk_filled == order_quantities[chunk_index]:
                    results.append(finish_chunk(chunk_index, chunk_fills, chunk_filled))
                    chunk_index += 1
                    chunk_fills = []
                    chunk_filled = Decimal("0")

        if chunk_index < len(order_quantities) and chunk_filled > 0:
            results.append(finish_chunk(chunk_index, chunk_fills, chunk_filled))
            chunk_index += 1
        while chunk_index < len(order_quantities):
            results.append(finish_chunk(chunk_index, [], Decimal("0")))
            chunk_index += 1
        return tuple(results)

    def simulate_market_order(
        self,
        *,
        book: OrderBookSnapshot,
        side: str,
        quantity: Any,
        now: Optional[datetime] = None,
    ) -> PaperFill:
        side = str(side).upper()
        if side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        requested = _d(quantity, "quantity")
        if requested <= 0:
            raise ValueError("quantity must be positive")

        current = _utc(now)
        book_is_fresh, freshness_reason, age_ms = self.book_freshness(book, current)
        best_bid = book.bids[0].price
        best_ask = book.asks[0].price
        mid = (best_bid + best_ask) / 2
        spread_bps = (best_ask - best_bid) / mid * Decimal("10000")

        if not book_is_fresh:
            return self._rejected(
                book, side, requested, freshness_reason, mid, spread_bps, age_ms
            )
        if spread_bps > self.config.max_spread_bps:
            return self._rejected(
                book, side, requested, "SPREAD_TOO_WIDE", mid, spread_bps, age_ms
            )

        rules_error = self.symbol_rules_error(book.symbol, current)
        if rules_error:
            return self._rejected(
                book, side, requested, rules_error, mid, spread_bps, age_ms
            )
        rules = self.symbol_rules.get(book.symbol)
        executable = requested
        order_quantities: tuple[Decimal, ...] = (requested,)
        plan_reason = ""
        if rules is not None:
            if self.config.allow_order_chunking:
                executable, order_quantities, plan_reason = rules.plan_market_orders(
                    requested, book.mark_price
                )
            else:
                executable, rules_error = rules.executable_market_quantity(
                    requested, book.mark_price
                )
                if not rules_error:
                    order_quantities = (executable,)
                else:
                    return self._rejected(
                        book, side, requested, rules_error, mid, spread_bps, age_ms,
                        executable,
                    )
            if executable <= 0 or not order_quantities:
                return self._rejected(
                    book, side, requested, plan_reason or "MARKET_FILTERS_INCOMPATIBLE",
                    mid, spread_bps, age_ms, executable,
                )
            for level in (*book.bids, *book.asks):
                price_error = rules.price_filter_reason(level.price)
                if price_error:
                    return self._rejected(
                        book, side, requested, price_error, mid, spread_bps, age_ms,
                        executable,
                    )

        levels = book.asks if side == "BUY" else book.bids
        remaining = executable
        filled = Decimal("0")
        notional = Decimal("0")
        slices: list[FillSlice] = []

        for level in levels:
            available = level.quantity * self.config.depth_participation_rate
            if rules is not None:
                available = (
                    available / rules.market_step_size
                ).to_integral_value(rounding=ROUND_DOWN) * rules.market_step_size
            take = min(remaining, available)
            if take <= 0:
                continue
            slices.append(FillSlice(level.price, take))
            filled += take
            notional += level.price * take
            remaining -= take
            if remaining == 0:
                break

        if filled == 0:
            return self._rejected(
                book, side, requested, "NO_EXECUTABLE_DEPTH", mid, spread_bps, age_ms
            )

        average = notional / filled
        if side == "BUY":
            slippage_bps = (average - mid) / mid * Decimal("10000")
        else:
            slippage_bps = (mid - average) / mid * Decimal("10000")

        if slippage_bps > self.config.max_slippage_bps:
            return self._rejected(
                book, side, requested, "SLIPPAGE_LIMIT_EXCEEDED", mid, spread_bps, age_ms,
                executable,
            )

        fee = notional * self.config.taker_fee_rate
        unfilled = requested - filled
        complete = unfilled == 0
        depth_unfilled = executable - filled
        if depth_unfilled > 0 and plan_reason == "MAXIMUM_ORDER_QTY_PARTIAL":
            reason = "MAXIMUM_ORDER_QTY_AND_VISIBLE_DEPTH"
        elif depth_unfilled > 0 and executable < requested:
            reason = "QUANTITY_STEP_AND_VISIBLE_DEPTH"
        elif depth_unfilled > 0:
            reason = "INSUFFICIENT_VISIBLE_DEPTH"
        elif plan_reason == "MAXIMUM_ORDER_QTY_PARTIAL":
            reason = "MAXIMUM_ORDER_QTY_PARTIAL"
        elif executable < requested:
            reason = "QUANTITY_STEP_ROUNDED"
        else:
            reason = "FILLED"
        return PaperFill(
            accepted=True,
            status="FILLED" if complete else "PARTIAL",
            reason=reason,
            symbol=book.symbol,
            side=side,
            requested_qty=requested,
            filled_qty=filled,
            unfilled_qty=unfilled,
            average_price=average,
            notional_usdt=notional,
            fee_usdt=fee,
            reference_mid=mid,
            spread_bps=spread_bps,
            slippage_bps=slippage_bps,
            effective_book_age_ms=age_ms,
            fills=tuple(slices),
            executable_qty=executable,
            order_quantities=order_quantities,
            order_fills=self._allocate_order_fills(
                order_quantities, slices, self.config.taker_fee_rate
            ),
        )
