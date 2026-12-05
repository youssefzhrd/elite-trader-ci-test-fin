"""Audited strategy outcomes reconstructed from decision journal and paper ledger."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Mapping, Optional

from .accounting import AccountingLedger
from .journal import DecisionJournal

PERFORMANCE_MODEL_VERSION = "ledger-audited-strategy-performance-v1"


class PerformanceIntegrityError(RuntimeError):
    pass


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PerformanceIntegrityError(f"{field} is not a valid decimal") from exc
    if not result.is_finite():
        raise PerformanceIntegrityError(f"{field} must be finite")
    return result


def _fingerprint(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class StrategyTradeEvidence:
    position_id: str
    strategy_id: str
    strategy_family: str
    symbol: str
    timeframe: str
    regime: str
    closed_at: str
    net_pnl: Decimal
    gross_pnl: Decimal
    fees: Decimal
    funding: Decimal
    risk_amount: Decimal
    net_r: Decimal


@dataclass(frozen=True)
class StrategyPerformanceGroup:
    strategy_id: str
    strategy_family: str
    symbol: str
    timeframe: str
    regime: str
    evidence_count: int
    wins: int
    losses: int
    breakeven: int
    win_rate: Decimal
    total_net_pnl: Decimal
    average_net_pnl: Decimal
    net_expectancy_r: Decimal
    profit_factor: Optional[Decimal]
    max_drawdown_r: Decimal
    validation_status: str


@dataclass(frozen=True)
class StrategyPerformanceReport:
    report_id: str
    model_version: str
    ledger_event_count: int
    journal_event_count: int
    closed_position_count: int
    attributed_closed_count: int
    unattributed_closed_count: int
    unscored_closed_count: int
    incomplete_position_count: int
    groups: tuple[StrategyPerformanceGroup, ...]
    trades: tuple[StrategyTradeEvidence, ...]
    ledger_head_hash: str
    journal_head_hash: str


class StrategyPerformanceAnalyzer:
    """Only completed, ledger-verified, strategy-attributed paper trades count as evidence."""

    def __init__(
        self,
        ledger: AccountingLedger,
        journal: DecisionJournal,
        *,
        min_sample_count: int = 30,
    ) -> None:
        if not isinstance(ledger, AccountingLedger):
            raise TypeError("ledger must be an AccountingLedger")
        if not isinstance(journal, DecisionJournal):
            raise TypeError("journal must be a DecisionJournal")
        if isinstance(min_sample_count, bool) or not isinstance(min_sample_count, int) or min_sample_count < 1:
            raise ValueError("min_sample_count must be a positive integer")
        self.ledger = ledger
        self.journal = journal
        self.min_sample_count = min_sample_count

    def _journal_events(self):
        result = []
        after = 0
        while True:
            page = self.journal.read(after_sequence=after, limit=10000)
            if not page:
                break
            result.extend(page)
            after = page[-1].sequence
            if len(page) < 10000:
                break
        return tuple(result)

    def analyze(self) -> StrategyPerformanceReport:
        self.ledger.verify_integrity()
        self.journal.verify_integrity()
        ledger_events = self.ledger.events()
        journal_events = self._journal_events()

        evaluations: dict[str, Mapping[str, Any]] = {}
        regimes: dict[str, Mapping[str, Any]] = {}
        requests_by_position: dict[str, Mapping[str, Any]] = {}
        risk_by_engine_event: dict[str, Mapping[str, Any]] = {}
        for event in journal_events:
            payload = event.payload
            if event.event_type == "STRATEGY_EVALUATION":
                evaluation_id = str(payload.get("evaluation_id", ""))
                if evaluation_id:
                    if evaluation_id in evaluations and dict(evaluations[evaluation_id]) != dict(payload):
                        raise PerformanceIntegrityError("conflicting strategy evaluation IDs in journal")
                    evaluations[evaluation_id] = payload
            elif event.event_type == "REGIME_ASSESSMENT":
                assessment_id = str(payload.get("assessment_id", ""))
                if assessment_id:
                    regimes[assessment_id] = payload
            elif event.event_type == "PAPER_EXECUTION_REQUEST":
                position_id = str(payload.get("position_id", ""))
                if position_id:
                    if position_id in requests_by_position and dict(requests_by_position[position_id]) != dict(payload):
                        raise PerformanceIntegrityError("conflicting strategy attribution for one position")
                    requests_by_position[position_id] = payload
            elif event.event_type == "RISK_DECISION":
                engine_event_id = str(payload.get("engine_event_id", ""))
                risk_decision = payload.get("risk_decision")
                if engine_event_id and isinstance(risk_decision, Mapping):
                    risk_by_engine_event[engine_event_id] = risk_decision

        positions: dict[str, dict[str, Any]] = {}
        for event in ledger_events:
            payload = event["payload"]
            event_type = event["event_type"]
            position_id = payload.get("position_id")
            if not isinstance(position_id, str) or not position_id:
                continue
            if event_type == "POSITION_OPENED":
                positions[position_id] = {
                    "symbol": payload["symbol"],
                    "side": payload["side"],
                    "opened_at": event["occurred_at"],
                    "closed": False,
                    "net_pnl": Decimal("0"),
                    "gross_pnl": Decimal("0"),
                    "fees": Decimal("0"),
                    "funding": Decimal("0"),
                    "closed_at": None,
                }
            elif event_type in ("POSITION_PARTIALLY_CLOSED", "POSITION_CLOSED"):
                position = positions.get(position_id)
                if position is None:
                    raise PerformanceIntegrityError("close event has no preceding position-open event")
                position["net_pnl"] += _d(payload.get("event_net_pnl"), "close event net PnL")
                position["gross_pnl"] += _d(payload.get("gross_pnl"), "close event gross PnL")
                position["fees"] += (
                    _d(payload.get("exit_fee"), "close exit fee")
                    + _d(payload.get("entry_fee_allocated"), "allocated entry fee")
                )
                if event_type == "POSITION_CLOSED":
                    position["closed"] = True
                    position["closed_at"] = event["occurred_at"]
            elif event_type == "FUNDING_APPLIED":
                position = positions.get(position_id)
                if position is not None:
                    amount = _d(payload.get("amount"), "funding amount")
                    position["funding"] += amount
                    position["net_pnl"] += amount

        closed_positions = [p for p in positions.values() if p["closed"]]
        incomplete_count = sum(1 for p in positions.values() if not p["closed"])
        attributed = []
        unattributed_count = 0
        unscored_count = 0
        for position_id, position in positions.items():
            if not position["closed"]:
                continue
            request = requests_by_position.get(position_id)
            if request is None:
                unattributed_count += 1
                continue
            evaluation = evaluations.get(str(request.get("evaluation_id", "")))
            if evaluation is None:
                unattributed_count += 1
                continue
            assessment_id = str(evaluation.get("regime_assessment_id", request.get("regime_assessment_id", "")))
            regime_record = regimes.get(assessment_id, {})
            regime = str(request.get("primary_regime") or regime_record.get("primary_regime") or "UNKNOWN")
            strategy_id = str(request.get("strategy_id") or evaluation.get("strategy_id") or "")
            strategy_family = str(request.get("strategy_family") or evaluation.get("strategy_family") or "UNKNOWN")
            symbol = str(evaluation.get("symbol") or request.get("symbol") or position["symbol"])
            timeframe = str(evaluation.get("timeframe") or request.get("timeframe") or "UNKNOWN")
            engine_event_id = str(request.get("engine_event_id", ""))
            risk = risk_by_engine_event.get(engine_event_id, {})
            risk_amount = _d(risk.get("total_risk_usdt", "0"), "approved total risk")
            if not strategy_id or risk_amount <= 0:
                unscored_count += 1
                continue
            net_pnl = position["net_pnl"]
            attributed.append({
                "position_id": position_id,
                "strategy_id": strategy_id,
                "strategy_family": strategy_family,
                "symbol": symbol,
                "timeframe": timeframe,
                "regime": regime,
                "net_pnl": net_pnl,
                "gross_pnl": position["gross_pnl"],
                "fees": position["fees"],
                "funding": position["funding"],
                "risk_amount": risk_amount,
                "net_r": net_pnl / risk_amount,
                "closed_at": position["closed_at"],
            })

        grouped: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
        for trade in attributed:
            key = (
                trade["strategy_id"], trade["strategy_family"], trade["symbol"],
                trade["timeframe"], trade["regime"],
            )
            grouped.setdefault(key, []).append(trade)

        groups = []
        for key in sorted(grouped):
            trades = sorted(grouped[key], key=lambda x: x["closed_at"] or "")
            count = len(trades)
            wins = sum(1 for trade in trades if trade["net_pnl"] > 0)
            losses = sum(1 for trade in trades if trade["net_pnl"] < 0)
            flat = count - wins - losses
            total_net = sum((trade["net_pnl"] for trade in trades), Decimal("0"))
            total_r = sum((trade["net_r"] for trade in trades), Decimal("0"))
            gross_wins = sum((trade["net_pnl"] for trade in trades if trade["net_pnl"] > 0), Decimal("0"))
            gross_losses = abs(sum((trade["net_pnl"] for trade in trades if trade["net_pnl"] < 0), Decimal("0")))
            profit_factor = gross_wins / gross_losses if gross_losses > 0 else None
            cumulative_r = Decimal("0")
            peak_r = Decimal("0")
            max_drawdown_r = Decimal("0")
            for trade in trades:
                cumulative_r += trade["net_r"]
                peak_r = max(peak_r, cumulative_r)
                max_drawdown_r = max(max_drawdown_r, peak_r - cumulative_r)
            expectancy = total_r / Decimal(count)
            validation_status = (
                "INSUFFICIENT_SAMPLE" if count < self.min_sample_count
                else "NEGATIVE_HISTORICAL_EXPECTANCY" if expectancy <= 0
                else "EVIDENCE_REVIEW_REQUIRED"
            )
            groups.append(StrategyPerformanceGroup(
                strategy_id=key[0],
                strategy_family=key[1],
                symbol=key[2],
                timeframe=key[3],
                regime=key[4],
                evidence_count=count,
                wins=wins,
                losses=losses,
                breakeven=flat,
                win_rate=Decimal(wins) / Decimal(count),
                total_net_pnl=total_net,
                average_net_pnl=total_net / Decimal(count),
                net_expectancy_r=expectancy,
                profit_factor=profit_factor,
                max_drawdown_r=max_drawdown_r,
                validation_status=validation_status,
            ))

        trade_evidence = tuple(
            StrategyTradeEvidence(
                position_id=trade["position_id"],
                strategy_id=trade["strategy_id"],
                strategy_family=trade["strategy_family"],
                symbol=trade["symbol"],
                timeframe=trade["timeframe"],
                regime=trade["regime"],
                closed_at=trade["closed_at"],
                net_pnl=trade["net_pnl"],
                gross_pnl=trade["gross_pnl"],
                fees=trade["fees"],
                funding=trade["funding"],
                risk_amount=trade["risk_amount"],
                net_r=trade["net_r"],
            )
            for trade in sorted(attributed, key=lambda x: (x["closed_at"] or "", x["position_id"]))
        )
        ledger_head = ledger_events[-1]["event_hash"] if ledger_events else "0" * 64
        journal_head = journal_events[-1].event_hash if journal_events else "0" * 64
        report_data = {
            "model_version": PERFORMANCE_MODEL_VERSION,
            "ledger_head_hash": ledger_head,
            "journal_head_hash": journal_head,
            "min_sample_count": self.min_sample_count,
            "trade_evidence": [
                {
                    "position_id": trade.position_id,
                    "strategy_id": trade.strategy_id,
                    "symbol": trade.symbol,
                    "timeframe": trade.timeframe,
                    "regime": trade.regime,
                    "closed_at": trade.closed_at,
                    "net_pnl": format(trade.net_pnl, "f"),
                    "net_r": format(trade.net_r, "f"),
                }
                for trade in trade_evidence
            ],
            "groups": [
                {
                    "key": (g.strategy_id, g.strategy_family, g.symbol, g.timeframe, g.regime),
                    "evidence_count": g.evidence_count,
                    "wins": g.wins,
                    "losses": g.losses,
                    "total_net_pnl": format(g.total_net_pnl, "f"),
                    "net_expectancy_r": format(g.net_expectancy_r, "f"),
                    "validation_status": g.validation_status,
                }
                for g in groups
            ],
        }
        return StrategyPerformanceReport(
            report_id=_fingerprint(report_data)[:32],
            model_version=PERFORMANCE_MODEL_VERSION,
            ledger_event_count=len(ledger_events),
            journal_event_count=len(journal_events),
            closed_position_count=len(closed_positions),
            attributed_closed_count=len(attributed),
            unattributed_closed_count=unattributed_count,
            unscored_closed_count=unscored_count,
            incomplete_position_count=incomplete_count,
            groups=tuple(groups),
            trades=trade_evidence,
            ledger_head_hash=ledger_head,
            journal_head_hash=journal_head,
        )

    def history_for(
        self,
        *,
        symbol: str,
        timeframe: str,
        regime: str,
        report: Optional[StrategyPerformanceReport] = None,
    ) -> Mapping[str, Mapping[str, Any]]:
        current = report or self.analyze()
        result: dict[str, Mapping[str, Any]] = {}
        for group in current.groups:
            if (group.symbol, group.timeframe, group.regime) == (symbol, timeframe, regime):
                result[group.strategy_id] = {
                    "evidence_count": group.evidence_count,
                    "net_expectancy_r": format(group.net_expectancy_r, "f"),
                }
        return result
