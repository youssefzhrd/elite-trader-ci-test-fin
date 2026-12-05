"""Synchronized multi-symbol paper portfolio replay using the central RiskGovernor."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from types import MappingProxyType
from typing import Any, Mapping, Optional

from .performance import StrategyTradeEvidence
from .replay import (
    OHLCVReplayRunner, ReplayInputError, ReplayTrade,
    _OpenTrade, _iso,
)
from .risk import OpenPositionRisk, RiskConfig, RiskGovernor
from .strategies import StrategyRegistry, StrategyEvaluator
from .intelligence import RegimeEngine, RegimeAssessment


PORTFOLIO_REPLAY_VERSION = "synchronized-risk-governed-portfolio-replay-v1"


@dataclass(frozen=True)
class PortfolioReplayResult:
    report_id: str
    model_version: str
    timeframe: str
    symbols: tuple[str, ...]
    initial_equity: Decimal
    ending_equity: Decimal
    peak_equity: Decimal
    max_drawdown_pct: Decimal
    trade_count: int
    rejected_entry_count: int
    max_open_positions_observed: int
    trades: tuple[ReplayTrade, ...]
    rejection_reasons: tuple[str, ...]
    assumptions: Mapping[str, str]
    data_fingerprint: str


class PortfolioReplayRunner:
    """Replay synchronized symbols with one shared equity/risk budget.

    Signals are ranked across the universe, but every entry is independently
    approved by RiskGovernor. At most one position per symbol is held.
    """

    def __init__(
        self,
        *,
        registry: Optional[StrategyRegistry] = None,
        risk_config: Optional[RiskConfig] = None,
        max_open_positions: int = 5,
        taker_fee_rate: Any = "0.0005",
        slippage_bps: Any = "2",
        correlation_groups: Optional[Mapping[str, str]] = None,
    ) -> None:
        if isinstance(max_open_positions, bool) or not isinstance(max_open_positions, int) or max_open_positions < 1:
            raise ValueError("max_open_positions must be a positive integer")
        self.registry = registry or StrategyRegistry()
        self.risk_config = risk_config or RiskConfig()
        if not isinstance(self.risk_config, RiskConfig):
            raise TypeError("risk_config must be a RiskConfig")
        self.max_open_positions = max_open_positions
        self.fee = Decimal(str(taker_fee_rate))
        self.slippage_bps = Decimal(str(slippage_bps))
        if not self.fee.is_finite() or not Decimal("0") <= self.fee <= Decimal("0.01"):
            raise ValueError("taker_fee_rate must be between 0 and 1%")
        if not self.slippage_bps.is_finite() or not Decimal("0") <= self.slippage_bps <= Decimal("500"):
            raise ValueError("slippage_bps must be between 0 and 500")
        self.correlation_groups = dict(correlation_groups or {})
        self.context_runner = OHLCVReplayRunner(
            registry=self.registry,
            taker_fee_rate=self.fee,
            slippage_bps=self.slippage_bps,
            notional_usdt=self.risk_config.initial_balance,
        )
        self.evaluator = StrategyEvaluator(
            registry=self.registry,
            taker_fee_rate=self.fee,
        )
        self.regime_engine = RegimeEngine()
        self.risk = RiskGovernor(self.risk_config)

    def run(
        self,
        datasets: Mapping[str, Any],
        *,
        timeframe: str,
        funding_by_symbol: Optional[Mapping[str, Any]] = None,
    ) -> PortfolioReplayResult:
        if not isinstance(datasets, Mapping) or not datasets:
            raise ReplayInputError("portfolio datasets must be a non-empty symbol-to-candles mapping")
        normalized_symbols = [str(item).strip().upper() for item in datasets]
        if any(not item for item in normalized_symbols) or len(set(normalized_symbols)) != len(normalized_symbols):
            raise ReplayInputError("portfolio symbols must be unique after normalization")
        symbols = tuple(sorted(normalized_symbols))
        if self.risk_config.correlation_limit > 0 and any(
            symbol not in self.correlation_groups for symbol in symbols
        ):
            raise ReplayInputError("correlation_groups must cover every symbol when correlation_limit is enabled")

        raw_by_symbol = {
            str(key).strip().upper(): self.context_runner._normalize_candles(value, timeframe)
            for key, value in datasets.items()
        }
        first = raw_by_symbol[symbols[0]]
        if any(
            len(rows) != len(first)
            or tuple(x["open_time_ms"] for x in rows) != tuple(x["open_time_ms"] for x in first)
            or tuple(x["close_time_ms"] for x in rows) != tuple(x["close_time_ms"] for x in first)
            for rows in raw_by_symbol.values()
        ):
            raise ReplayInputError("portfolio symbols must have identical synchronized candle timestamps")

        funding_map: dict[str, tuple[dict[str, Any], ...]] = {}
        if funding_by_symbol is not None:
            if not isinstance(funding_by_symbol, Mapping):
                raise ReplayInputError("funding_by_symbol must be a mapping")
            for raw_symbol, events in funding_by_symbol.items():
                symbol = str(raw_symbol).strip().upper()
                if symbol not in symbols or symbol in funding_map:
                    raise ReplayInputError("funding map contains an unknown or duplicate symbol")
                funding_map[symbol] = self.context_runner._normalize_funding_events(
                    events, raw_by_symbol[symbol]
                )

        funding_indexes = {symbol: 0 for symbol in symbols}
        self.risk = RiskGovernor(self.risk_config)
        self._active_timeframe = timeframe
        cash = self.risk_config.initial_balance
        positions: dict[str, _OpenTrade] = {}
        pending: dict[str, Any] = {}
        previous_regimes: dict[str, Optional[RegimeAssessment]] = {symbol: None for symbol in symbols}
        completed: list[ReplayTrade] = []
        rejections: list[str] = []
        rejected_count = 0
        max_open = 0
        daily_trade_count = 0
        active_day = None
        peak_equity = self.risk_config.initial_balance
        max_drawdown = Decimal("0")

        for index in range(self.context_runner.min_warmup_candles - 1, len(first)):
            bar_by_symbol = {symbol: raw_by_symbol[symbol][index] for symbol in symbols}
            timestamp_ms = bar_by_symbol[symbols[0]]["open_time_ms"]
            at_open = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)

            # Funding is settled before new positions are entered at the same open.
            for symbol in symbols:
                events = funding_map.get(symbol, ())
                event_index = funding_indexes[symbol]
                while event_index < len(events) and events[event_index]["funding_time_ms"] <= timestamp_ms:
                    event = events[event_index]
                    position = positions.get(symbol)
                    if position is not None and position.entry_time_ms < event["funding_time_ms"]:
                        signed_qty = position.quantity if position.direction == "LONG" else -position.quantity
                        position.funding_cash_flow += -signed_qty * event["mark_price"] * event["funding_rate"]
                    event_index += 1
                funding_indexes[symbol] = event_index

            # Mark the existing portfolio at the new bar open before risk approval.
            equity_open = self._equity(cash, positions, bar_by_symbol, "open")
            self.risk.update_equity(equity_open, at_open)

            # Rank pending signals globally. RiskGovernor decides the actual quantity.
            ranked_pending = sorted(
                pending.items(),
                key=lambda item: (-item[1].score, item[0], item[1].strategy_id),
            )
            pending = {}
            for symbol, evaluation in ranked_pending:
                if symbol in positions or len(positions) >= self.max_open_positions:
                    rejected_count += 1
                    rejections.append(f"{symbol}:{evaluation.strategy_id}:PORTFOLIO_SLOT_UNAVAILABLE")
                    continue
                candle = bar_by_symbol[symbol]
                adverse = self.slippage_bps / Decimal("10000")
                raw_entry = candle["open"]
                entry = raw_entry * (
                    Decimal("1") + adverse if evaluation.direction == "LONG"
                    else Decimal("1") - adverse
                )
                distance = abs(evaluation.entry_price - evaluation.stop_price)
                if distance <= 0 or entry <= distance or (
                    evaluation.direction == "SHORT" and entry <= distance * 2
                ):
                    rejected_count += 1
                    rejections.append(f"{symbol}:{evaluation.strategy_id}:INVALID_ENTRY_GEOMETRY")
                    continue
                stop = entry - distance if evaluation.direction == "LONG" else entry + distance
                target = entry + distance * 2 if evaluation.direction == "LONG" else entry - distance * 2
                equity_open = self._equity(cash, positions, bar_by_symbol, "open")
                self.risk.update_equity(equity_open, at_open)
                open_risk = []
                for open_symbol, position in positions.items():
                    mark = bar_by_symbol[open_symbol]["open"]
                    remaining_risk = (
                        position.quantity * abs(mark - position.stop)
                        + position.quantity * position.stop * self.fee
                    )
                    open_risk.append(OpenPositionRisk(
                        symbol=open_symbol,
                        risk_usdt=max(Decimal("0"), remaining_risk + position.entry_fee),
                        notional_usdt=position.quantity * mark,
                    ))
                group = self.correlation_groups.get(symbol, symbol)
                correlated_count = sum(
                    1 for open_symbol in positions
                    if self.correlation_groups.get(open_symbol, open_symbol) == group
                )
                utc_day = at_open.date()
                if active_day != utc_day:
                    active_day = utc_day
                    daily_trade_count = 0
                open_risk_total = sum((item.risk_usdt for item in open_risk), Decimal("0"))
                open_notional_total = sum((item.notional_usdt for item in open_risk), Decimal("0"))
                risk_per_unit = (
                    abs(entry - stop) + entry * self.fee + stop * self.fee
                )
                remaining_portfolio_budget = (
                    equity_open * self.risk_config.max_portfolio_stop_risk_pct
                    - open_risk_total
                )
                requested_notional = min(
                    equity_open * self.risk_config.risk_per_trade_pct * entry / risk_per_unit,
                    max(Decimal("0"), remaining_portfolio_budget) * entry / risk_per_unit,
                    max(Decimal("0"), equity_open * self.risk_config.max_leverage - open_notional_total),
                ) * Decimal("0.999999")
                # A tiny downward rounding cushion avoids Decimal repeating-division
                # artifacts; RiskGovernor remains the final approval authority.
                decision = self.risk.approve_entry(
                    symbol=symbol,
                    side=evaluation.direction,
                    entry_price=entry,
                    stop_price=stop,
                    equity=equity_open,
                    open_positions=open_risk,
                    requested_notional=requested_notional,
                    estimated_entry_fee_rate=self.fee,
                    estimated_exit_fee_rate=self.fee,
                    daily_trade_count=daily_trade_count,
                    same_symbol_open_count=0,
                    correlated_open_count=correlated_count,
                    at=at_open,
                )
                if not decision.approved:
                    rejected_count += 1
                    rejections.append(f"{symbol}:{evaluation.strategy_id}:{decision.reason}")
                    continue
                quantity = decision.quantity
                entry_fee = quantity * entry * self.fee
                entry_slippage = abs(entry - raw_entry) * quantity
                cash -= entry_fee
                positions[symbol] = _OpenTrade(
                    strategy_id=evaluation.strategy_id,
                    family=evaluation.strategy_family,
                    direction=evaluation.direction,
                    signal_regime=previous_regimes[symbol].primary_regime
                    if previous_regimes[symbol] is not None else "UNCERTAIN",
                    signal_time_ms=bar_by_symbol[symbol]["open_time_ms"] - 1,
                    entry_time_ms=timestamp_ms,
                    entry=entry,
                    stop=stop,
                    target=target,
                    quantity=quantity,
                    risk_amount=decision.total_risk_usdt,
                    entry_fee=entry_fee,
                    entry_slippage_cost=entry_slippage,
                )
                daily_trade_count += 1
                max_open = max(max_open, len(positions))

            # Apply conservative intrabar stop/target rules across all open symbols.
            for symbol, position in tuple(positions.items()):
                candle = bar_by_symbol[symbol]
                if position.direction == "LONG":
                    stop_hit, target_hit = candle["low"] <= position.stop, candle["high"] >= position.target
                    if stop_hit or target_hit:
                        reason = "STOP_LOSS" if stop_hit else "TAKE_PROFIT_2"
                        raw_exit = min(position.stop, candle["open"]) if stop_hit else position.target
                else:
                    stop_hit, target_hit = candle["high"] >= position.stop, candle["low"] <= position.target
                    if stop_hit or target_hit:
                        reason = "STOP_LOSS" if stop_hit else "TAKE_PROFIT_2"
                        raw_exit = max(position.stop, candle["open"]) if stop_hit else position.target
                if (position.direction == "LONG" and (stop_hit or target_hit)) or (
                    position.direction == "SHORT" and (stop_hit or target_hit)
                ):
                    completed.append(self._close(symbol, position, raw_exit, candle["close_time_ms"], reason))
                    cash += completed[-1].evidence.net_pnl + position.entry_fee
                    del positions[symbol]

            close_time_ms = bar_by_symbol[symbols[0]]["close_time_ms"]
            at_close = datetime.fromtimestamp(close_time_ms / 1000, tz=timezone.utc)
            equity_close = self._equity(cash, positions, bar_by_symbol, "close")
            status = self.risk.update_equity(equity_close, at_close)
            peak_equity = max(peak_equity, status.peak_equity)
            if peak_equity > 0:
                max_drawdown = max(max_drawdown, (peak_equity - equity_close) / peak_equity)

            # Build signals from completed candles only; entries wait until next open.
            if index < len(first) - 1 and status.new_entries_allowed:
                proposals = []
                for symbol in symbols:
                    if symbol in positions:
                        continue
                    context = self.context_runner._context(
                        symbol, timeframe, raw_by_symbol[symbol], index
                    )
                    regime = self.regime_engine.assess(context, previous_regimes[symbol])
                    previous_regimes[symbol] = regime
                    evaluations = self.evaluator.evaluate_all(context, regime)
                    proposals.extend(
                        item for item in evaluations if item.action == "PROPOSED"
                    )
                proposals.sort(key=lambda item: (-item.score, item.symbol, item.strategy_id))
                selected_symbols = set()
                for evaluation in proposals:
                    if evaluation.symbol in selected_symbols:
                        continue
                    selected_symbols.add(evaluation.symbol)
                    pending[evaluation.symbol] = evaluation

        # Liquidate any positions still open at the final close; no position is left
        # unmarked in the report.
        final_bars = {symbol: raw_by_symbol[symbol][-1] for symbol in symbols}
        for symbol, position in tuple(positions.items()):
            completed.append(self._close(
                symbol, position, final_bars[symbol]["close"],
                final_bars[symbol]["close_time_ms"], "DATA_END",
            ))
            cash += completed[-1].evidence.net_pnl + position.entry_fee
            del positions[symbol]

        ending_equity = cash
        completed.sort(key=lambda item: (item.exit_time_ms, item.evidence.position_id))
        data_fingerprint = hashlib.sha256(json.dumps({
            symbol: [
                [row["open_time_ms"], *(format(row[key], "f") for key in ("open", "high", "low", "close", "volume"))]
                for row in raw_by_symbol[symbol]
            ] for symbol in symbols
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        report_payload = {
            "model_version": PORTFOLIO_REPLAY_VERSION,
            "timeframe": timeframe,
            "symbols": symbols,
            "data_fingerprint": data_fingerprint,
            "funding": {
                symbol: [
                    (item["funding_time_ms"], format(item["funding_rate"], "f"), format(item["mark_price"], "f"))
                    for item in funding_map.get(symbol, ())
                ] for symbol in symbols
            },
            "risk_config": {
                key: str(value) for key, value in self.risk_config.__dict__.items()
            },
            "initial_equity": format(self.risk_config.initial_balance, "f"),
            "ending_equity": format(ending_equity, "f"),
            "trades": [(item.evidence.position_id, format(item.evidence.net_pnl, "f")) for item in completed],
        }
        report_id = hashlib.sha256(
            json.dumps(report_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32]
        return PortfolioReplayResult(
            report_id=report_id,
            model_version=PORTFOLIO_REPLAY_VERSION,
            timeframe=timeframe,
            symbols=symbols,
            initial_equity=self.risk_config.initial_balance,
            ending_equity=ending_equity,
            peak_equity=peak_equity,
            max_drawdown_pct=max_drawdown,
            trade_count=len(completed),
            rejected_entry_count=rejected_count,
            max_open_positions_observed=max_open,
            trades=tuple(completed),
            rejection_reasons=tuple(rejections),
            assumptions=MappingProxyType({
                "portfolio": "shared equity and central RiskGovernor approval across synchronized symbols",
                "entry": "next candle open after completed signal candle",
                "candidate_ranking": "descending strategy score; symbol and strategy ID break ties",
                "same_symbol": "at most one open position per symbol",
                "intrabar_collision": "stop wins when stop and target are both touched; stop gaps fill at worse open",
                "target": "full exit at 2R; no partial take-profit",
                "funding": "settlements applied at aligned candle opens before new entries",
                "fees": format(self.fee, "f"),
                "slippage_bps_per_side": format(self.slippage_bps, "f"),
                "max_open_positions": str(self.max_open_positions),
                "limitation": "no depth/queue/market impact/partial fills; funding must be supplied",
            }),
            data_fingerprint=data_fingerprint,
        )

    def _equity(self, cash: Decimal, positions: Mapping[str, _OpenTrade],
                bars: Mapping[str, Mapping[str, Any]], price_field: str) -> Decimal:
        if price_field not in ("open", "close"):
            raise ValueError("price_field must be open or close")
        equity = cash
        for symbol, position in positions.items():
            mark = bars[symbol][price_field]
            unrealized = (
                (mark - position.entry) * position.quantity
                if position.direction == "LONG"
                else (position.entry - mark) * position.quantity
            )
            exit_fee = mark * position.quantity * self.fee
            equity += unrealized - exit_fee + position.funding_cash_flow
        return equity

    def _close(self, symbol: str, position: _OpenTrade, raw_exit: Decimal,
               exit_time_ms: int, reason: str) -> ReplayTrade:
        adverse = self.slippage_bps / Decimal("10000")
        exit_price = raw_exit * (
            Decimal("1") - adverse if position.direction == "LONG"
            else Decimal("1") + adverse
        )
        gross = (
            (exit_price - position.entry) * position.quantity
            if position.direction == "LONG"
            else (position.entry - exit_price) * position.quantity
        )
        exit_fee = exit_price * position.quantity * self.fee
        fees = position.entry_fee + exit_fee
        slippage = position.entry_slippage_cost + abs(exit_price - raw_exit) * position.quantity
        net = gross - fees + position.funding_cash_flow
        position_id = hashlib.sha256(
            f"{symbol}|{self._active_timeframe}|{position.strategy_id}|{position.entry_time_ms}|{exit_time_ms}|{position.entry}".encode()
        ).hexdigest()[:32]
        evidence = StrategyTradeEvidence(
            position_id=position_id, strategy_id=position.strategy_id,
            strategy_family=position.family, symbol=symbol, timeframe=self._active_timeframe,
            regime=position.signal_regime, closed_at=_iso(exit_time_ms),
            net_pnl=net, gross_pnl=gross, fees=fees, funding=position.funding_cash_flow,
            risk_amount=position.risk_amount, net_r=net / position.risk_amount,
        )
        return ReplayTrade(
            evidence=evidence, entry_time_ms=position.entry_time_ms,
            exit_time_ms=exit_time_ms, entry_price=position.entry,
            exit_price=exit_price, quantity=position.quantity, exit_reason=reason,
            gross_pnl=gross, fees=fees, funding=position.funding_cash_flow,
            slippage_cost=slippage,
        )
