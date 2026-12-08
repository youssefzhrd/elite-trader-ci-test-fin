"""Independent, immutable risk governor for Elite Trader v10 paper execution."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, date
from decimal import Decimal, InvalidOperation
import threading
from typing import Any, Iterable, Optional


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _now_utc(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class RiskConfig:
    """Immutable operator-approved hard limits; research agents cannot mutate them."""

    initial_balance: Decimal = Decimal("100")
    risk_per_trade_pct: Decimal = Decimal("0.0035")
    max_portfolio_stop_risk_pct: Decimal = Decimal("0.05")
    max_daily_loss_pct: Decimal = Decimal("0.50")
    emergency_drawdown_pct: Decimal = Decimal("0.15")
    max_leverage: Decimal = Decimal("3")
    min_notional: Decimal = Decimal("5")
    max_daily_trades: int = 0
    max_same_symbol: int = 0
    correlation_limit: int = 0

    def __post_init__(self) -> None:
        decimal_fields = (
            "initial_balance",
            "risk_per_trade_pct",
            "max_portfolio_stop_risk_pct",
            "max_daily_loss_pct",
            "emergency_drawdown_pct",
            "max_leverage",
            "min_notional",
        )
        for field in decimal_fields:
            object.__setattr__(self, field, _d(getattr(self, field), field))
        if self.initial_balance <= 0:
            raise ValueError("initial_balance must be positive")
        for field in (
            "risk_per_trade_pct",
            "max_portfolio_stop_risk_pct",
            "max_daily_loss_pct",
            "emergency_drawdown_pct",
        ):
            value = getattr(self, field)
            if value <= 0 or value > 1:
                raise ValueError(f"{field} must be in (0, 1]")
        if self.max_leverage < 1:
            raise ValueError("max_leverage must be at least 1")
        if self.min_notional <= 0:
            raise ValueError("min_notional must be positive")
        for field in ("max_daily_trades", "max_same_symbol", "correlation_limit"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field} must be a non-negative integer")


@dataclass(frozen=True)
class OpenPositionRisk:
    symbol: str
    risk_usdt: Decimal
    notional_usdt: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("open-position symbol must be non-empty")
        object.__setattr__(self, "risk_usdt", _d(self.risk_usdt, "open position risk"))
        object.__setattr__(self, "notional_usdt", _d(self.notional_usdt, "open position notional"))
        if self.risk_usdt < 0:
            raise ValueError("open position risk cannot be negative")
        if self.notional_usdt < 0:
            raise ValueError("open position notional cannot be negative")


@dataclass(frozen=True)
class RiskStatus:
    current_equity: Decimal
    peak_equity: Decimal
    daily_start_equity: Decimal
    drawdown_pct: Decimal
    daily_loss_pct: Decimal
    emergency_stop_latched: bool
    daily_loss_paused: bool
    new_entries_allowed: bool
    utc_day: str


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    reason: str
    symbol: str
    side: str
    notional_usdt: Decimal
    quantity: Decimal
    stop_risk_usdt: Decimal
    estimated_cost_usdt: Decimal
    total_risk_usdt: Decimal
    leverage: Decimal
    per_trade_budget_usdt: Decimal
    portfolio_remaining_risk_usdt: Decimal
    capped: bool


class RiskGovernor:
    """Central risk authority. It may reduce or reject exposure, never bypass limits."""

    def __init__(self, config: Optional[RiskConfig] = None) -> None:
        if config is None:
            config = RiskConfig()
        elif not isinstance(config, RiskConfig):
            raise TypeError("config must be a RiskConfig")
        self.config = config
        self._lock = threading.RLock()
        self.current_equity = self.config.initial_balance
        self.peak_equity = self.config.initial_balance
        self.daily_start_equity = self.config.initial_balance
        self._utc_day: Optional[date] = None
        self._last_update_at: Optional[datetime] = None
        self.emergency_stop_latched = False
        self.daily_loss_paused = False

    @property
    def drawdown_pct(self) -> Decimal:
        with self._lock:
            if self.peak_equity <= 0:
                return Decimal("1")
            return max(
                Decimal("0"),
                (self.peak_equity - self.current_equity) / self.peak_equity,
            )

    @property
    def daily_loss_pct(self) -> Decimal:
        with self._lock:
            if self.daily_start_equity <= 0:
                return Decimal("1")
            return max(
                Decimal("0"),
                (self.daily_start_equity - self.current_equity) / self.daily_start_equity,
            )

    def update_equity(self, equity: Any, at: Optional[datetime] = None) -> RiskStatus:
        value = _d(equity, "equity")
        now = _now_utc(at)
        with self._lock:
            if self._last_update_at is not None and now < self._last_update_at:
                # Delayed market/account snapshots must never overwrite newer risk inputs.
                current = self.current_equity
                drawdown = (
                    max(Decimal("0"), (self.peak_equity - current) / self.peak_equity)
                    if self.peak_equity > 0 else Decimal("1")
                )
                daily_loss = (
                    max(Decimal("0"), (self.daily_start_equity - current) / self.daily_start_equity)
                    if self.daily_start_equity > 0 else Decimal("1")
                )
                return RiskStatus(
                    current_equity=current,
                    peak_equity=self.peak_equity,
                    daily_start_equity=self.daily_start_equity,
                    drawdown_pct=drawdown,
                    daily_loss_pct=daily_loss,
                    emergency_stop_latched=self.emergency_stop_latched,
                    daily_loss_paused=self.daily_loss_paused,
                    new_entries_allowed=(
                        not self.emergency_stop_latched and not self.daily_loss_paused
                    ),
                    utc_day=self._utc_day.isoformat() if self._utc_day else now.date().isoformat(),
                )
            if self._last_update_at is not None and now == self._last_update_at and value > self.current_equity:
                # Same-timestamp snapshots cannot improve the equity reference;
                # retain the more conservative value until a newer timestamp arrives.
                value = self.current_equity
            if self._utc_day is None:
                self._utc_day = now.date()
            elif now.date() > self._utc_day:
                self._utc_day = now.date()
                if value > 0:
                    self.daily_start_equity = value
                    self.daily_loss_paused = False
                else:
                    # Never persist a non-positive daily baseline. Keep the last
                    # valid reference and fail closed until equity recovers.
                    self.daily_loss_paused = True

            self._last_update_at = now
            self.current_equity = value
            if value > self.peak_equity:
                self.peak_equity = value

            drawdown = (
                max(Decimal("0"), (self.peak_equity - value) / self.peak_equity)
                if self.peak_equity > 0 else Decimal("1")
            )
            daily_loss = (
                max(Decimal("0"), (self.daily_start_equity - value) / self.daily_start_equity)
                if self.daily_start_equity > 0 else Decimal("1")
            )
            if drawdown >= self.config.emergency_drawdown_pct:
                self.emergency_stop_latched = True
            if daily_loss >= self.config.max_daily_loss_pct:
                self.daily_loss_paused = True

            return RiskStatus(
                current_equity=value,
                peak_equity=self.peak_equity,
                daily_start_equity=self.daily_start_equity,
                drawdown_pct=drawdown,
                daily_loss_pct=daily_loss,
                emergency_stop_latched=self.emergency_stop_latched,
                daily_loss_paused=self.daily_loss_paused,
                new_entries_allowed=(
                    not self.emergency_stop_latched and not self.daily_loss_paused
                ),
                utc_day=self._utc_day.isoformat(),
            )

    def reset_emergency_stop(self, *, operator_approved: bool = False) -> None:
        """Require a trusted in-process approval assertion and recovery above threshold.

        `operator_approved` is not authentication or proof of operator identity. A future
        remote host must validate an authenticated approval before calling this method.
        """
        with self._lock:
            if operator_approved is not True:
                raise PermissionError("Emergency-stop reset requires explicit operator approval")
            if self.drawdown_pct >= self.config.emergency_drawdown_pct:
                raise RuntimeError("Equity has not recovered above the emergency threshold")
            self.emergency_stop_latched = False

    def state_dict(self) -> dict[str, Any]:
        """Return the risk latch and equity reference points for durable persistence."""
        with self._lock:
            return {
                "current_equity": str(self.current_equity),
                "peak_equity": str(self.peak_equity),
                "daily_start_equity": str(self.daily_start_equity),
                "utc_day": self._utc_day.isoformat() if self._utc_day else None,
                "last_update_at": (
                    self._last_update_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
                    if self._last_update_at else None
                ),
                "emergency_stop_latched": self.emergency_stop_latched,
                "daily_loss_paused": self.daily_loss_paused,
            }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restore persisted risk state without clearing an existing emergency latch."""
        if not isinstance(state, dict):
            raise ValueError("risk state must be an object")
        current = _d(state.get("current_equity"), "current_equity")
        peak = _d(state.get("peak_equity"), "peak_equity")
        daily_start = _d(state.get("daily_start_equity"), "daily_start_equity")
        if peak < current or peak <= 0 or daily_start <= 0 or daily_start > peak:
            raise ValueError("persisted risk equity references are invalid")
        emergency = state.get("emergency_stop_latched")
        daily_paused = state.get("daily_loss_paused")
        if not isinstance(emergency, bool) or not isinstance(daily_paused, bool):
            raise ValueError("persisted risk latch values must be booleans")
        raw_day = state.get("utc_day")
        try:
            restored_day = date.fromisoformat(raw_day) if raw_day else None
        except (TypeError, ValueError) as exc:
            raise ValueError("persisted UTC day is invalid") from exc
        raw_last_update = state.get("last_update_at")
        if raw_last_update is not None:
            if not isinstance(raw_last_update, str):
                raise ValueError("persisted last_update_at must be an ISO timestamp")
            try:
                parsed_last_update = datetime.fromisoformat(
                    raw_last_update.replace("Z", "+00:00")
                )
                restored_last_update = _now_utc(parsed_last_update)
            except (TypeError, ValueError) as exc:
                raise ValueError("persisted last_update_at is invalid") from exc
            if restored_day is None or restored_last_update.date() != restored_day:
                raise ValueError("persisted last_update_at does not match the UTC day")
        else:
            restored_last_update = (
                datetime.combine(restored_day, datetime.min.time(), tzinfo=timezone.utc)
                if restored_day else None
            )

        drawdown = (peak - current) / peak
        daily_loss = (daily_start - current) / daily_start
        with self._lock:
            self.current_equity = current
            self.peak_equity = peak
            self.daily_start_equity = daily_start
            self._utc_day = restored_day
            self._last_update_at = restored_last_update
            self.emergency_stop_latched = self.emergency_stop_latched or emergency or (
                drawdown >= self.config.emergency_drawdown_pct
            )
            self.daily_loss_paused = self.daily_loss_paused or daily_paused or (
                daily_loss >= self.config.max_daily_loss_pct
            )

    @staticmethod
    def _open_risk_total(open_positions: Iterable[Any]) -> Decimal:
        total = Decimal("0")
        for item in open_positions:
            if isinstance(item, OpenPositionRisk):
                value = item.risk_usdt
            elif isinstance(item, dict):
                if "risk_usdt" not in item:
                    raise ValueError("open position risk is missing risk_usdt")
                value = _d(item["risk_usdt"], "open position risk")
            else:
                raise ValueError("open_positions entries must expose risk_usdt")
            if value < 0:
                raise ValueError("open position risk cannot be negative")
            total += value
        return total

    @staticmethod
    def _open_notional_total(open_positions: Iterable[Any]) -> Decimal:
        total = Decimal("0")
        for item in open_positions:
            if isinstance(item, OpenPositionRisk):
                value = item.notional_usdt
            elif isinstance(item, dict):
                if "notional_usdt" not in item:
                    raise ValueError("open position notional is missing notional_usdt")
                value = _d(item["notional_usdt"], "open position notional")
            else:
                raise ValueError("open_positions entries must expose notional_usdt")
            if value < 0:
                raise ValueError("open position notional cannot be negative")
            total += value
        return total

    @staticmethod
    def _denied(
        symbol: str,
        side: str,
        reason: str,
        budget: Decimal = Decimal("0"),
        remaining: Decimal = Decimal("0"),
    ) -> RiskDecision:
        return RiskDecision(
            approved=False,
            reason=reason,
            symbol=symbol,
            side=side,
            notional_usdt=Decimal("0"),
            quantity=Decimal("0"),
            stop_risk_usdt=Decimal("0"),
            estimated_cost_usdt=Decimal("0"),
            total_risk_usdt=Decimal("0"),
            leverage=Decimal("0"),
            per_trade_budget_usdt=budget,
            portfolio_remaining_risk_usdt=remaining,
            capped=False,
        )

    def approve_entry(
        self,
        *,
        symbol: str,
        side: str,
        entry_price: Any,
        stop_price: Any,
        equity: Any,
        open_positions: Iterable[Any] = (),
        requested_notional: Any | None = None,
        estimated_entry_fee_rate: Any = "0",
        estimated_exit_fee_rate: Any = "0",
        daily_trade_count: Optional[int] = None,
        same_symbol_open_count: Optional[int] = None,
        correlated_open_count: Optional[int] = None,
        at: Optional[datetime] = None,
    ) -> RiskDecision:
        """Calculate the maximum safe paper notional and reject stale/invalid requests."""
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be non-empty")
        symbol = symbol.strip().upper()
        side = str(side).upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("side must be LONG or SHORT")

        current_equity = _d(equity, "equity")
        status = self.update_equity(current_equity, at)
        # Sizing must use the effective accepted equity, not a stale rejected input.
        current_equity = status.current_equity
        per_trade_budget = current_equity * self.config.risk_per_trade_pct
        portfolio_budget = current_equity * self.config.max_portfolio_stop_risk_pct
        # The same positions feed both risk and leverage calculations; materialize
        # generators once so the second pass cannot silently see an empty portfolio.
        open_positions = tuple(open_positions)
        open_risk = self._open_risk_total(open_positions)
        open_notional = self._open_notional_total(open_positions)
        remaining_risk = portfolio_budget - open_risk

        if status.emergency_stop_latched:
            return self._denied(symbol, side, "EMERGENCY_STOP_LATCHED", per_trade_budget, remaining_risk)
        if status.daily_loss_paused:
            return self._denied(symbol, side, "DAILY_LOSS_PAUSED", per_trade_budget, remaining_risk)
        count_checks = (
            ("daily_trade_count", daily_trade_count, self.config.max_daily_trades, "DAILY_TRADE_COUNT_LIMIT"),
            ("same_symbol_open_count", same_symbol_open_count, self.config.max_same_symbol, "SAME_SYMBOL_POSITION_LIMIT"),
            ("correlated_open_count", correlated_open_count, self.config.correlation_limit, "CORRELATION_POSITION_LIMIT"),
        )
        for field, value, cap, reason in count_checks:
            if cap <= 0:
                continue
            if value is None:
                return self._denied(symbol, side, "COUNT_DATA_UNAVAILABLE", per_trade_budget, remaining_risk)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field} must be a non-negative integer")
            if value >= cap:
                return self._denied(symbol, side, reason, per_trade_budget, remaining_risk)
        if current_equity <= 0:
            return self._denied(symbol, side, "NON_POSITIVE_EQUITY", per_trade_budget, remaining_risk)

        entry = _d(entry_price, "entry_price")
        stop = _d(stop_price, "stop_price")
        if entry <= 0 or stop <= 0:
            return self._denied(symbol, side, "INVALID_PRICE", per_trade_budget, remaining_risk)
        if (side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry):
            return self._denied(symbol, side, "STOP_ON_WRONG_SIDE", per_trade_budget, remaining_risk)
        if remaining_risk <= 0:
            return self._denied(symbol, side, "PORTFOLIO_STOP_RISK_EXHAUSTED", per_trade_budget, remaining_risk)

        stop_distance = abs(entry - stop)
        entry_fee_rate = _d(estimated_entry_fee_rate, "estimated_entry_fee_rate")
        exit_fee_rate = _d(estimated_exit_fee_rate, "estimated_exit_fee_rate")
        if (entry_fee_rate < 0 or exit_fee_rate < 0
                or entry_fee_rate > Decimal("0.01")
                or exit_fee_rate > Decimal("0.01")):
            raise ValueError("estimated fee rates must be between 0 and 1%")
        risk_per_unit = (
            stop_distance
            + entry * entry_fee_rate
            + stop * exit_fee_rate
        )
        max_by_trade = per_trade_budget * entry / risk_per_unit
        max_by_portfolio = remaining_risk * entry / risk_per_unit
        max_by_leverage = max(
            Decimal("0"),
            current_equity * self.config.max_leverage - open_notional,
        )
        maximum_notional = min(max_by_trade, max_by_portfolio, max_by_leverage)

        if requested_notional is None:
            notional = maximum_notional
            capped = False
        else:
            requested = _d(requested_notional, "requested_notional")
            if requested <= 0:
                return self._denied(symbol, side, "INVALID_REQUESTED_NOTIONAL", per_trade_budget, remaining_risk)
            notional = min(requested, maximum_notional)
            capped = notional < requested

        if notional < self.config.min_notional:
            return self._denied(symbol, side, "BELOW_MINIMUM_NOTIONAL", per_trade_budget, remaining_risk)

        quantity = notional / entry
        stop_risk = quantity * stop_distance
        estimated_cost = quantity * (
            entry * entry_fee_rate + stop * exit_fee_rate
        )
        total_risk = stop_risk + estimated_cost
        leverage = notional / current_equity
        if total_risk > per_trade_budget or open_risk + total_risk > portfolio_budget:
            return self._denied(symbol, side, "RISK_INVARIANT_FAILED", per_trade_budget, remaining_risk)
        if leverage > self.config.max_leverage:
            return self._denied(symbol, side, "LEVERAGE_INVARIANT_FAILED", per_trade_budget, remaining_risk)

        return RiskDecision(
            approved=True,
            reason="APPROVED_CAPPED" if capped else "APPROVED",
            symbol=symbol,
            side=side,
            notional_usdt=notional,
            quantity=quantity,
            stop_risk_usdt=stop_risk,
            estimated_cost_usdt=estimated_cost,
            total_risk_usdt=total_risk,
            leverage=leverage,
            per_trade_budget_usdt=per_trade_budget,
            portfolio_remaining_risk_usdt=remaining_risk,
            capped=capped,
        )
