"""Deterministic, next-bar OHLCV replay for paper research only.

Signals are evaluated on completed bars. Entries occur no earlier than the
following bar open. Intrabar stop/target collisions resolve against the trader.
This module does not call the live market-data adapter, ledger, risk engine,
or any order endpoint.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from types import MappingProxyType
from typing import Any, Mapping, Optional

from .execution import BookLevel, OrderBookSnapshot
from .intelligence import MarketContextBuilder, RegimeAssessment, RegimeEngine
from .performance import StrategyTradeEvidence
from .scanner import ScanCycle, SymbolScan
from .strategies import StrategyEvaluator, StrategyRegistry
from .validation import StrategyValidationReport, WalkForwardValidator

REPLAY_MODEL_VERSION = "ohlcv-next-bar-conservative-v1"
INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
    "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
    "4h": 14_400_000, "1d": 86_400_000,
}


class ReplayInputError(ValueError):
    """Historical data or replay configuration is invalid."""


@dataclass(frozen=True)
class ReplayTrade:
    evidence: StrategyTradeEvidence
    entry_time_ms: int
    exit_time_ms: int
    entry_price: Decimal
    exit_price: Decimal
    quantity: Decimal
    exit_reason: str
    gross_pnl: Decimal
    fees: Decimal
    funding: Decimal
    slippage_cost: Decimal


@dataclass(frozen=True)
class ReplayResult:
    report_id: str
    model_version: str
    symbol: str
    timeframe: str
    candle_count: int
    funding_event_count: int
    evaluated_bar_count: int
    strategy_ids: tuple[str, ...]
    trades: tuple[ReplayTrade, ...]
    skipped_signals: int
    open_at_end_count: int
    assumptions: Mapping[str, str]
    data_fingerprint: str


@dataclass
class _OpenTrade:
    strategy_id: str
    family: str
    direction: str
    signal_regime: str
    signal_time_ms: int
    entry_time_ms: int
    entry: Decimal
    stop: Decimal
    target: Decimal
    quantity: Decimal
    risk_amount: Decimal
    entry_fee: Decimal
    entry_slippage_cost: Decimal
    funding_cash_flow: Decimal = Decimal("0")


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ReplayInputError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ReplayInputError(f"{field} must be finite")
    return result


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


class OHLCVReplayRunner:
    """Replay registered strategy proposals over a single chronological candle series."""

    def __init__(
        self,
        *,
        registry: Optional[StrategyRegistry] = None,
        taker_fee_rate: Any = "0.0005",
        slippage_bps: Any = "2",
        notional_usdt: Any = "100",
        stop_atr_multiple: Any = "1.5",
        max_candles: int = 100_000,
        min_warmup_candles: int = 50,
    ) -> None:
        self.registry = registry or StrategyRegistry()
        self.taker_fee_rate = _d(taker_fee_rate, "taker_fee_rate")
        self.slippage_bps = _d(slippage_bps, "slippage_bps")
        self.notional_usdt = _d(notional_usdt, "notional_usdt")
        if not Decimal("0") <= self.taker_fee_rate <= Decimal("0.01"):
            raise ReplayInputError("taker_fee_rate must be between 0 and 1%")
        if not Decimal("0") <= self.slippage_bps <= Decimal("500"):
            raise ReplayInputError("slippage_bps must be between 0 and 500")
        if self.notional_usdt <= 0:
            raise ReplayInputError("notional_usdt must be positive")
        if isinstance(max_candles, bool) or not isinstance(max_candles, int) or max_candles < 100:
            raise ReplayInputError("max_candles must be an integer of at least 100")
        if isinstance(min_warmup_candles, bool) or not isinstance(min_warmup_candles, int) or min_warmup_candles < 50:
            raise ReplayInputError("min_warmup_candles must be an integer of at least 50")
        self.max_candles = max_candles
        self.min_warmup_candles = min_warmup_candles
        self.context_builder = MarketContextBuilder(min_candles=30)
        self.regime_engine = RegimeEngine()
        self.evaluator = StrategyEvaluator(
            registry=self.registry,
            taker_fee_rate=self.taker_fee_rate,
            stop_atr_multiple=stop_atr_multiple,
        )

    def _normalize_candles(self, candles: Any, interval: str) -> tuple[dict[str, Any], ...]:
        if interval not in INTERVAL_MS:
            raise ReplayInputError("unsupported interval; provide a supported fixed-duration timeframe")
        if not isinstance(candles, (list, tuple)) or len(candles) < self.min_warmup_candles:
            raise ReplayInputError(f"at least {self.min_warmup_candles} candles are required")
        if len(candles) > self.max_candles:
            raise ReplayInputError("candle count exceeds configured replay bound")
        expected_ms = INTERVAL_MS[interval]
        result = []
        previous_open = None
        for index, raw in enumerate(candles):
            if not isinstance(raw, Mapping):
                raise ReplayInputError(f"candle {index} must be a mapping")
            try:
                open_ms = raw["open_time_ms"]
                close_ms = raw["close_time_ms"]
                if isinstance(open_ms, bool) or not isinstance(open_ms, int):
                    raise ValueError("open_time_ms must be an integer")
                if isinstance(close_ms, bool) or not isinstance(close_ms, int):
                    raise ValueError("close_time_ms must be an integer")
                if close_ms != open_ms + expected_ms - 1:
                    raise ValueError("candle duration does not match timeframe")
                if previous_open is not None and open_ms != previous_open + expected_ms:
                    raise ValueError("candles must be strictly chronological and contiguous")
                row = {
                    "open_time_ms": open_ms, "close_time_ms": close_ms,
                    "open": _d(raw["open"], f"candle {index} open"),
                    "high": _d(raw["high"], f"candle {index} high"),
                    "low": _d(raw["low"], f"candle {index} low"),
                    "close": _d(raw["close"], f"candle {index} close"),
                    "volume": _d(raw["volume"], f"candle {index} volume"),
                    "quote_volume": _d(raw.get("quote_volume", "0"), f"candle {index} quote volume"),
                    "is_closed": True,
                }
            except (KeyError, TypeError, ValueError) as exc:
                raise ReplayInputError(f"invalid candle {index}: {exc}") from exc
            if min(row["open"], row["high"], row["low"], row["close"]) <= 0:
                raise ReplayInputError(f"candle {index} prices must be positive")
            if row["high"] < max(row["open"], row["close"], row["low"]):
                raise ReplayInputError(f"candle {index} high is inconsistent")
            if row["low"] > min(row["open"], row["close"], row["high"]):
                raise ReplayInputError(f"candle {index} low is inconsistent")
            if row["volume"] < 0 or row["quote_volume"] < 0:
                raise ReplayInputError(f"candle {index} volume cannot be negative")
            result.append(row)
            previous_open = open_ms
        return tuple(result)

    def _context(self, symbol: str, timeframe: str, candles: tuple[dict, ...], bar_index: int):
        history = candles[:bar_index + 1]
        close = history[-1]["close"]
        close_ms = history[-1]["close_time_ms"]
        as_of = datetime.fromtimestamp((close_ms + 1) / 1000, tz=timezone.utc)
        book = OrderBookSnapshot(
            symbol=symbol,
            bids=(BookLevel(close * Decimal("0.9999"), Decimal("1000000")),),
            asks=(BookLevel(close * Decimal("1.0001"), Decimal("1000000")),),
            mark_price=close,
            captured_at=as_of,
            mark_price_at=as_of,
        )
        item = SymbolScan(
            symbol=symbol,
            quote_volume_24h=Decimal("100000000"),
            bulk_mark_price=close,
            mark_price=close,
            trading_rules=None,
            order_book=book,
            candles=tuple(MappingProxyType(dict(row)) for row in history),
            market_health=MappingProxyType({"status": "REPLAY", "paper_only": True}),
            entry_data_ready=True,
            rejection_reasons=(),
        )
        payload = {
            "symbol": symbol, "timeframe": timeframe, "bar_close_ms": close_ms,
            "candles": [
                [row["open_time_ms"], *(format(row[k], "f") for k in ("open", "high", "low", "close", "volume"))]
                for row in history
            ],
        }
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        cycle = ScanCycle(
            cycle_id=fingerprint[:32], created_at=as_of, interval=timeframe,
            requested_symbols=(symbol,), selected_symbols=(symbol,),
            results=MappingProxyType({symbol: item}), status="READY",
            universe_fingerprint=fingerprint,
        )
        return self.context_builder.build(cycle, item)

    def run(
        self,
        candles: Any,
        *,
        symbol: str,
        timeframe: str,
        initial_regime: Optional[RegimeAssessment] = None,
        funding_events: Optional[Any] = None,
    ) -> ReplayResult:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ReplayInputError("symbol must be non-empty")
        symbol = symbol.strip().upper()
        normalized = self._normalize_candles(candles, timeframe)
        funding = self._normalize_funding_events(funding_events, normalized)
        funding_index = 0
        self._active_symbol = symbol
        self._active_timeframe = timeframe
        open_trades: dict[str, _OpenTrade] = {}
        completed: list[ReplayTrade] = []
        previous_regime = initial_regime
        evaluated = 0
        skipped = 0

        for index in range(self.min_warmup_candles - 1, len(normalized)):
            candle = normalized[index]

            # Funding settles at candle open. Only positions carried into that
            # timestamp are charged/credited; same-open entries are excluded.
            while funding_index < len(funding) and funding[funding_index]["funding_time_ms"] <= candle["open_time_ms"]:
                event = funding[funding_index]
                for position in open_trades.values():
                    if position.entry_time_ms < event["funding_time_ms"]:
                        signed_qty = position.quantity if position.direction == "LONG" else -position.quantity
                        position.funding_cash_flow += -(
                            signed_qty * event["mark_price"] * event["funding_rate"]
                        )
                funding_index += 1

            # Positions are evaluated against the current completed bar before new signals.
            for strategy_id, position in tuple(open_trades.items()):
                high, low = candle["high"], candle["low"]
                if position.direction == "LONG":
                    stop_hit, target_hit = low <= position.stop, high >= position.target
                    if stop_hit or target_hit:
                        reason = "STOP_LOSS" if stop_hit else "TAKE_PROFIT_2"
                        raw_exit = (
                            min(position.stop, candle["open"])
                            if stop_hit and position.direction == "LONG"
                            else max(position.stop, candle["open"])
                            if stop_hit
                            else position.target
                        )
                        self._close(position, raw_exit, candle["close_time_ms"], reason, completed)
                        del open_trades[strategy_id]
                else:
                    stop_hit, target_hit = high >= position.stop, low <= position.target
                    if stop_hit or target_hit:
                        reason = "STOP_LOSS" if stop_hit else "TAKE_PROFIT_2"
                        raw_exit = (
                            min(position.stop, candle["open"])
                            if stop_hit and position.direction == "LONG"
                            else max(position.stop, candle["open"])
                            if stop_hit
                            else position.target
                        )
                        self._close(position, raw_exit, candle["close_time_ms"], reason, completed)
                        del open_trades[strategy_id]

            # The final candle can close an existing trade but cannot generate
            # a new signal because there is no subsequent bar for a valid entry.
            if index >= len(normalized) - 1:
                continue
            next_bar = normalized[index + 1]
            context = self._context(symbol, timeframe, normalized, index)
            regime = self.regime_engine.assess(context, previous_regime)
            previous_regime = regime
            evaluated += 1
            evaluations = self.evaluator.evaluate_all(context, regime)
            by_id = {item.strategy_id: item for item in evaluations}
            for strategy_id, evaluation in by_id.items():
                if strategy_id in open_trades or evaluation.action != "PROPOSED":
                    continue
                # Entry is deliberately next-bar open, never the signal candle close.
                direction = evaluation.direction
                raw_entry = next_bar["open"]
                adverse = self.slippage_bps / Decimal("10000")
                entry = raw_entry * (Decimal("1") + adverse if direction == "LONG" else Decimal("1") - adverse)
                signal_entry = evaluation.entry_price
                stop_distance = abs(signal_entry - evaluation.stop_price)
                if (
                    stop_distance <= 0
                    or entry <= stop_distance
                    or (direction == "SHORT" and entry <= stop_distance * 2)
                ):
                    skipped += 1
                    continue
                stop = entry - stop_distance if direction == "LONG" else entry + stop_distance
                target = entry + stop_distance * 2 if direction == "LONG" else entry - stop_distance * 2
                quantity = self.notional_usdt / entry
                gross_entry_notional = quantity * entry
                entry_fee = gross_entry_notional * self.taker_fee_rate
                entry_slippage = abs(entry - raw_entry) * quantity
                estimated_exit_fee = quantity * stop * self.taker_fee_rate
                risk_amount = quantity * stop_distance + entry_fee + estimated_exit_fee
                if risk_amount <= 0:
                    skipped += 1
                    continue
                open_trades[strategy_id] = _OpenTrade(
                    strategy_id=strategy_id,
                    family=evaluation.strategy_family,
                    direction=direction,
                    signal_regime=regime.primary_regime,
                    signal_time_ms=candle["close_time_ms"],
                    entry_time_ms=next_bar["open_time_ms"],
                    entry=entry,
                    stop=stop,
                    target=target,
                    quantity=quantity,
                    risk_amount=risk_amount,
                    entry_fee=entry_fee,
                    entry_slippage_cost=entry_slippage,
                )

        # No silent mark-to-market of unfinished trades: close remaining positions at
        # the final candle close with adverse slippage and label the forced data-end exit.
        final = normalized[-1]
        for position in tuple(open_trades.values()):
            self._close(position, final["close"], final["close_time_ms"], "DATA_END", completed)
        completed.sort(key=lambda item: (item.exit_time_ms, item.evidence.position_id))
        assumptions = MappingProxyType({
            "entry": "next candle open after completed signal candle",
            "intrabar_collision": "stop loss wins if stop and target are both touched; stop gaps fill at worse bar open",
            "target": "full exit at 2R; no partial take-profit",
            "fees": format(self.taker_fee_rate, "f"),
            "slippage_bps_per_side": format(self.slippage_bps, "f"),
            "notional_usdt": format(self.notional_usdt, "f"),
            "funding": "historical settlement events applied at candle opens when aligned; omitted when no events supplied",
            "liquidation": "not modeled; leverage/liquidation is outside this replay",
            "portfolio": "each strategy has at most one concurrent position; no shared portfolio sizing",
        })
        data_fingerprint = hashlib.sha256(json.dumps([
            [row["open_time_ms"], *(format(row[k], "f") for k in ("open", "high", "low", "close", "volume"))]
            for row in normalized
        ], separators=(",", ":")).encode()).hexdigest()
        report_payload = {
            "model": REPLAY_MODEL_VERSION, "symbol": symbol, "timeframe": timeframe,
            "data": data_fingerprint,
            "funding": [
                (item["funding_time_ms"], format(item["funding_rate"], "f"), format(item["mark_price"], "f"))
                for item in funding
            ],
            "strategies": tuple(self.registry.definitions),
            "assumptions": dict(assumptions),
            "trades": [(x.evidence.position_id, format(x.evidence.net_pnl, "f")) for x in completed],
        }
        report_id = hashlib.sha256(
            json.dumps(report_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32]
        return ReplayResult(
            report_id=report_id, model_version=REPLAY_MODEL_VERSION,
            symbol=symbol, timeframe=timeframe, candle_count=len(normalized),
            funding_event_count=len(funding),
            evaluated_bar_count=evaluated, strategy_ids=tuple(self.registry.definitions),
            trades=tuple(completed), skipped_signals=skipped,
            open_at_end_count=0, assumptions=assumptions,
            data_fingerprint=data_fingerprint,
        )

    @staticmethod
    def _normalize_funding_events(events: Any, candles: tuple[dict, ...]) -> tuple[dict[str, Any], ...]:
        if events is None:
            return ()
        if not isinstance(events, (list, tuple)):
            raise ReplayInputError("funding_events must be a list or tuple")
        candle_opens = {item["open_time_ms"] for item in candles}
        parsed = []
        previous = None
        for index, event in enumerate(events):
            if not isinstance(event, Mapping) or set(event) != {"funding_time_ms", "funding_rate", "mark_price"}:
                raise ReplayInputError(f"funding event {index} must contain funding_time_ms, funding_rate, and mark_price")
            timestamp = event["funding_time_ms"]
            if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp not in candle_opens:
                raise ReplayInputError("funding timestamps must align exactly to a candle open in the replay window")
            if previous is not None and timestamp <= previous:
                raise ReplayInputError("funding events must be strictly chronological and unique")
            rate = _d(event["funding_rate"], "funding rate")
            mark = _d(event["mark_price"], "funding mark price")
            if abs(rate) > Decimal("0.05") or mark <= 0:
                raise ReplayInputError("funding rate or mark price is outside accepted bounds")
            parsed.append({
                "funding_time_ms": timestamp,
                "funding_rate": rate,
                "mark_price": mark,
            })
            previous = timestamp
        return tuple(parsed)

    def _close(self, position: _OpenTrade, raw_exit: Decimal, exit_time_ms: int,
               reason: str, output: list[ReplayTrade]) -> None:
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
        exit_fee = exit_price * position.quantity * self.taker_fee_rate
        fees = position.entry_fee + exit_fee
        slippage = position.entry_slippage_cost + abs(exit_price - raw_exit) * position.quantity
        net = gross - fees + position.funding_cash_flow
        position_id = hashlib.sha256(
            f"{self._active_symbol}|{self._active_timeframe}|{position.strategy_id}|{position.entry_time_ms}|{exit_time_ms}|{position.entry}".encode()
        ).hexdigest()[:32]
        evidence = StrategyTradeEvidence(
            position_id=position_id, strategy_id=position.strategy_id,
            strategy_family=position.family, symbol="", timeframe="", regime="",
            closed_at=_iso(exit_time_ms), net_pnl=net, gross_pnl=gross,
            fees=fees, funding=position.funding_cash_flow, risk_amount=position.risk_amount,
            net_r=net / position.risk_amount,
        )
        # Replace the blank grouping keys with the replay's exact market identity.
        from dataclasses import replace
        evidence = replace(evidence, symbol=self._active_symbol, timeframe=self._active_timeframe,
                           regime=position.signal_regime)
        output.append(ReplayTrade(
            evidence=evidence, entry_time_ms=position.entry_time_ms,
            exit_time_ms=exit_time_ms, entry_price=position.entry,
            exit_price=exit_price, quantity=position.quantity,
            exit_reason=reason, gross_pnl=gross, fees=fees,
            funding=position.funding_cash_flow, slippage_cost=slippage,
        ))



@dataclass(frozen=True)
class ReplayResearchReport:
    report_id: str
    model_version: str
    replay_results: tuple[ReplayResult, ...]
    validation_report: StrategyValidationReport
    combined_trade_count: int
    portfolio_simulated: bool
    limitations: tuple[str, ...]


class ReplayResearchRunner:
    """Run independent symbol replays and validate all groups in one BH family."""

    def __init__(
        self,
        replay_runner: Optional[OHLCVReplayRunner] = None,
        *,
        validator: Optional[WalkForwardValidator] = None,
    ) -> None:
        self.replay_runner = replay_runner or OHLCVReplayRunner()
        self.validator = validator or WalkForwardValidator()
        if not isinstance(self.replay_runner, OHLCVReplayRunner):
            raise TypeError("replay_runner must be an OHLCVReplayRunner")
        if not isinstance(self.validator, WalkForwardValidator):
            raise TypeError("validator must be a WalkForwardValidator")

    def run_many(
        self,
        datasets: Mapping[str, Any],
        *,
        timeframe: str,
        funding_by_symbol: Optional[Mapping[str, Any]] = None,
    ) -> ReplayResearchReport:
        if not isinstance(datasets, Mapping) or not datasets:
            raise ReplayInputError("datasets must be a non-empty symbol-to-candles mapping")
        normalized_symbols = [str(symbol).strip().upper() for symbol in datasets]
        if any(not symbol for symbol in normalized_symbols) or len(set(normalized_symbols)) != len(normalized_symbols):
            raise ReplayInputError("dataset symbols must be non-empty and unique after normalization")
        funding_map: dict[str, Any] = {}
        if funding_by_symbol is not None:
            if not isinstance(funding_by_symbol, Mapping):
                raise ReplayInputError("funding_by_symbol must be a symbol-to-events mapping")
            for raw_symbol, events in funding_by_symbol.items():
                normalized_symbol = str(raw_symbol).strip().upper()
                if normalized_symbol not in normalized_symbols or normalized_symbol in funding_map:
                    raise ReplayInputError("funding_by_symbol contains an unknown or duplicate symbol")
                funding_map[normalized_symbol] = events
        results = tuple(
            self.replay_runner.run(
                datasets[raw_symbol],
                symbol=str(raw_symbol).strip().upper(),
                timeframe=timeframe,
                funding_events=funding_map.get(str(raw_symbol).strip().upper()),
            )
            for raw_symbol in sorted(datasets, key=lambda item: str(item).strip().upper())
        )
        evidence = tuple(
            trade.evidence for result in results for trade in result.trades
        )
        validation = self.validator.validate(evidence)
        payload = {
            "model": REPLAY_MODEL_VERSION,
            "timeframe": timeframe,
            "replay_ids": [item.report_id for item in results],
            "validation_report_id": validation.report_id,
            "trade_count": len(evidence),
        }
        report_id = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32]
        return ReplayResearchReport(
            report_id=report_id,
            model_version=REPLAY_MODEL_VERSION,
            replay_results=results,
            validation_report=validation,
            combined_trade_count=len(evidence),
            portfolio_simulated=False,
            limitations=(
                "symbols are replayed independently; no shared portfolio capital or correlation constraints",
                "multiple-testing correction covers all groups included in this report only",
                "historical funding, liquidation, queue priority, partial fills, and market impact are not modeled",
                "validation eligibility means operator review only; it never auto-promotes a strategy",
            ),
        )
