"""Read-only operator dashboard projection contract for future desktop/mobile clients."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping, Optional
from types import MappingProxyType

from .accounting import AccountingLedger
from .execution import OrderBookSnapshot
from .handoff import PaperCandidateExecutor
from .journal import DecisionJournal
from .lifecycle import StrategyLifecycleManager
from .performance import StrategyPerformanceReport
from .pipeline import DecisionPipelineResult

DASHBOARD_MODEL_VERSION = "operator-dashboard-contract-v1"


@dataclass(frozen=True)
class DashboardPosition:
    position_id: str
    symbol: str
    side: str
    entry_price: str
    mark_price: Optional[str]
    remaining_qty: str
    stop_price: Optional[str]
    stop_risk_usdt: Optional[str]
    unrealized_net_pnl: Optional[str]
    realized_net_pnl: str
    lifetime_net_pnl: Optional[str]


@dataclass(frozen=True)
class DashboardMarket:
    symbol: str
    timeframe: str
    context_status: str
    entry_eligible: bool
    mark_price: Optional[str]
    spread_bps: Optional[str]
    regime: str
    regime_confidence: str
    transition_state: str
    secondary_conditions: tuple[str, ...]
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class DashboardStrategy:
    strategy_id: str
    strategy_family: str
    lifecycle_status: str
    evidence_count: int
    win_rate: Optional[str]
    net_expectancy_r: Optional[str]
    total_net_pnl: Optional[str]
    validation_status: str


@dataclass(frozen=True)
class DashboardCandidate:
    candidate_id: Optional[str]
    evaluation_id: str
    symbol: str
    timeframe: str
    strategy_id: str
    strategy_family: str
    direction: Optional[str]
    disposition: str
    ranking_score: Optional[str]
    rank: Optional[int]
    reason: str
    # Preflight eligibility only; the paper engine's freshness, symbol-rule, risk,
    # slippage, and actual-fill checks remain authoritative after operator approval.
    can_submit_paper: bool


@dataclass(frozen=True)
class DashboardEvent:
    sequence: int
    event_id: str
    event_type: str
    occurred_at_ms: int
    event_hash: str


@dataclass(frozen=True)
class DashboardHealth:
    paper_only: bool
    live_trading_enabled: bool
    ledger_integrity: bool
    journal_integrity: bool
    accounting_complete: bool
    missing_mark_symbols: tuple[str, ...]
    reconciliation_required: bool
    market_data_health: Mapping[str, Any]
    paper_execution_enabled: bool
    operator_approval_required: bool


@dataclass(frozen=True)
class OperatorDashboardSnapshot:
    snapshot_id: str
    model_version: str
    generated_at_ms: int
    account_id: str
    initial_balance: str
    cash: str
    equity: Optional[str]
    realized_net_pnl: str
    unrealized_net_pnl: Optional[str]
    total_pnl: Optional[str]
    total_fees: str
    open_position_count: int
    positions: tuple[DashboardPosition, ...]
    markets: tuple[DashboardMarket, ...]
    strategies: tuple[DashboardStrategy, ...]
    candidates: tuple[DashboardCandidate, ...]
    recent_events: tuple[DashboardEvent, ...]
    health: DashboardHealth


class OperatorDashboardBuilder:
    """Builds a read-only, privacy-safe view model; it exposes no direct execution action."""

    def __init__(
        self,
        ledger: AccountingLedger,
        journal: DecisionJournal,
        *,
        lifecycle_manager: Optional[StrategyLifecycleManager] = None,
        candidate_executor: Optional[PaperCandidateExecutor] = None,
    ) -> None:
        if not isinstance(ledger, AccountingLedger) or not isinstance(journal, DecisionJournal):
            raise TypeError("AccountingLedger and DecisionJournal are required")
        if lifecycle_manager is not None and not isinstance(lifecycle_manager, StrategyLifecycleManager):
            raise TypeError("lifecycle_manager must be a StrategyLifecycleManager")
        if candidate_executor is not None and not isinstance(candidate_executor, PaperCandidateExecutor):
            raise TypeError("candidate_executor must be a PaperCandidateExecutor")
        self.ledger = ledger
        self.journal = journal
        self.lifecycle_manager = lifecycle_manager
        self.candidate_executor = candidate_executor

    def build(
        self,
        *,
        mark_prices: Optional[Mapping[str, Any]] = None,
        pipeline_result: Optional[DecisionPipelineResult] = None,
        performance_report: Optional[StrategyPerformanceReport] = None,
        market_data_health: Optional[Mapping[str, Any]] = None,
        allow_unvalidated_paper: bool = False,
        generated_at_ms: int,
    ) -> OperatorDashboardSnapshot:
        if isinstance(generated_at_ms, bool) or not isinstance(generated_at_ms, int) or generated_at_ms <= 0:
            raise ValueError("generated_at_ms must be a positive integer")
        if pipeline_result is not None and not isinstance(pipeline_result, DecisionPipelineResult):
            raise TypeError("pipeline_result must be a DecisionPipelineResult")
        if performance_report is not None and not isinstance(performance_report, StrategyPerformanceReport):
            raise TypeError("performance_report must be a StrategyPerformanceReport")
        if not isinstance(allow_unvalidated_paper, bool):
            raise ValueError("allow_unvalidated_paper must be boolean")

        ledger_integrity = False
        journal_integrity = False
        accounting = {
            "account_id": self.ledger.account_id,
            "initial_balance": "0", "cash": "0", "equity": None,
            "realized_net_pnl": "0", "unrealized_net_pnl": None,
            "total_pnl": None, "total_fees": "0", "open_position_count": 0,
            "open_positions": [], "missing_mark_symbols": [], "accounting_complete": False,
        }
        try:
            with self.ledger.read_transaction():
                ledger_integrity = bool(self.ledger.verify_integrity())
                accounting = self.ledger.snapshot(mark_prices or {})
        except Exception:
            ledger_integrity = False
        try:
            events = self.journal.verified_tail(limit=10)
            journal_integrity = True
        except Exception:
            journal_integrity = False
            events = ()

        positions = tuple(
            DashboardPosition(
                position_id=item["position_id"],
                symbol=item["symbol"],
                side=item["side"],
                entry_price=item["entry_price"],
                mark_price=item["mark_price"],
                remaining_qty=item["remaining_qty"],
                stop_price=item["stop_price"],
                stop_risk_usdt=item["stop_risk_usdt"],
                unrealized_net_pnl=item["unrealized_net_pnl"],
                realized_net_pnl=item["realized_net_pnl"],
                lifetime_net_pnl=item["lifetime_net_pnl"],
            )
            for item in accounting["open_positions"]
        )

        lifecycle_manager = self.lifecycle_manager
        if lifecycle_manager is None and self.candidate_executor is not None:
            lifecycle_manager = self.candidate_executor.lifecycle_manager
        executor_lifecycle_consistent = (
            self.candidate_executor is None
            or self.candidate_executor.lifecycle_manager is None
            or self.candidate_executor.lifecycle_manager is lifecycle_manager
        )

        markets: list[DashboardMarket] = []
        evaluation_by_id = {}
        if pipeline_result is not None:
            for evaluation in pipeline_result.evaluations:
                evaluation_by_id[evaluation.evaluation_id] = evaluation
            for symbol, context in pipeline_result.contexts.items():
                regime = pipeline_result.regimes[symbol]
                markets.append(DashboardMarket(
                    symbol=symbol,
                    timeframe=context.timeframe,
                    context_status=context.context_status,
                    entry_eligible=context.entry_eligible,
                    mark_price=None if context.mark_price is None else format(context.mark_price, "f"),
                    spread_bps=None if context.spread_bps is None else format(context.spread_bps, "f"),
                    regime=regime.primary_regime,
                    regime_confidence=format(regime.confidence, "f"),
                    transition_state=regime.transition_state,
                    secondary_conditions=regime.secondary_conditions,
                    rejection_reasons=context.rejection_reasons,
                ))

        performance = {}
        if performance_report is not None:
            for group in performance_report.groups:
                performance[(group.strategy_id, group.symbol, group.timeframe, group.regime)] = group
        strategies: list[DashboardStrategy] = []
        seen_strategies = set()
        if pipeline_result is not None:
            for evaluation in pipeline_result.evaluations:
                key = (evaluation.strategy_id, evaluation.symbol, evaluation.timeframe,
                       pipeline_result.regimes[evaluation.symbol].primary_regime)
                if key in seen_strategies:
                    continue
                seen_strategies.add(key)
                group = performance.get(key)
                lifecycle_status = (
                    lifecycle_manager.status(evaluation.strategy_id)
                    if self.lifecycle_manager is not None else "RESEARCH"
                )
                strategies.append(DashboardStrategy(
                    strategy_id=evaluation.strategy_id,
                    strategy_family=evaluation.strategy_family,
                    lifecycle_status=lifecycle_status,
                    evidence_count=0 if group is None else group.evidence_count,
                    win_rate=None if group is None else format(group.win_rate, "f"),
                    net_expectancy_r=None if group is None else format(group.net_expectancy_r, "f"),
                    total_net_pnl=None if group is None else format(group.total_net_pnl, "f"),
                    validation_status=evaluation.validation_status,
                ))

        reconciliation_required = (
            self.candidate_executor.reconciliation_required
            if self.candidate_executor is not None else False
        )
        market_map = {item.symbol: item for item in markets}
        candidates: list[DashboardCandidate] = []
        if pipeline_result is not None:
            for record in pipeline_result.candidate_batch.records:
                evaluation = evaluation_by_id.get(record.evaluation_id)
                lifecycle_ok = True
                if lifecycle_manager is not None:
                    lifecycle_ok = not lifecycle_manager.is_retired(record.strategy_id)
                    if evaluation is not None and evaluation.validation_status == "PAPER_APPROVED":
                        lifecycle_ok = (
                            lifecycle_ok
                            and lifecycle_manager.is_paper_approved(record.strategy_id)
                            and self.candidate_executor is not None
                            and self.candidate_executor.lifecycle_manager is lifecycle_manager
                            and self.candidate_executor.lifecycle_manager.is_paper_approved(record.strategy_id)
                        )
                elif evaluation is not None and evaluation.validation_status == "PAPER_APPROVED":
                    lifecycle_ok = False
                lifecycle_ok = lifecycle_ok and executor_lifecycle_consistent
                validation_ok = evaluation is not None and (
                    evaluation.validation_status in ("VALIDATED", "PAPER_APPROVED")
                    or (
                        allow_unvalidated_paper
                        and evaluation.validation_status != "NEGATIVE_HISTORICAL_EXPECTANCY"
                    )
                )
                source_evaluation_ok = (
                    evaluation is not None
                    and evaluation.action == "PROPOSED"
                    and evaluation.stop_price is not None
                    and evaluation.direction in ("LONG", "SHORT")
                )
                scan = pipeline_result.scan_cycle.results.get(record.symbol)
                execution_data_ok = (
                    scan is not None
                    and scan.entry_data_ready
                    and isinstance(scan.order_book, OrderBookSnapshot)
                )
                can_submit = (
                    record.disposition == "SELECTED"
                    and record.candidate_id in pipeline_result.candidate_batch.selected_candidate_ids
                    and market_map.get(record.symbol) is not None
                    and market_map[record.symbol].entry_eligible
                    and source_evaluation_ok
                    and execution_data_ok
                    and validation_ok
                    and lifecycle_ok
                    and ledger_integrity
                    and journal_integrity
                    and accounting["accounting_complete"]
                    and not reconciliation_required
                    and self.candidate_executor is not None
                )
                candidates.append(DashboardCandidate(
                    candidate_id=record.candidate_id,
                    evaluation_id=record.evaluation_id,
                    symbol=record.symbol,
                    timeframe=record.timeframe,
                    strategy_id=record.strategy_id,
                    strategy_family=record.strategy_family,
                    direction=record.direction,
                    disposition=record.disposition,
                    ranking_score=None if record.ranking_score is None else format(record.ranking_score, "f"),
                    rank=record.rank,
                    reason=record.reason,
                    can_submit_paper=can_submit,
                ))

        recent_events = tuple(
            DashboardEvent(
                sequence=event.sequence,
                event_id=event.event_id,
                event_type=event.event_type,
                occurred_at_ms=event.occurred_at_ms,
                event_hash=event.event_hash,
            )
            for event in events
        )
        market_health_view = MappingProxyType(dict(market_data_health or {}))
        health = DashboardHealth(
            paper_only=True,
            live_trading_enabled=False,
            ledger_integrity=ledger_integrity,
            journal_integrity=journal_integrity,
            accounting_complete=bool(accounting["accounting_complete"]),
            missing_mark_symbols=tuple(accounting["missing_mark_symbols"]),
            reconciliation_required=reconciliation_required,
            market_data_health=market_health_view,
            paper_execution_enabled=(
                self.candidate_executor is not None
                and ledger_integrity and journal_integrity
                and bool(accounting["accounting_complete"])
                and not reconciliation_required
            ),
            operator_approval_required=True,
        )
        snapshot_source = {
            "generated_at_ms": generated_at_ms,
            # Fingerprint the exact ledger projection already read above. A
            # later writer commit must not change the ID of this older view.
            "ledger_projection": {
                "account_id": accounting["account_id"],
                "initial_balance": accounting["initial_balance"],
                "cash": accounting["cash"],
                "equity": accounting["equity"],
                "realized_net_pnl": accounting["realized_net_pnl"],
                "unrealized_net_pnl": accounting["unrealized_net_pnl"],
                "total_pnl": accounting["total_pnl"],
                "total_fees": accounting["total_fees"],
                "open_position_count": accounting["open_position_count"],
                "open_positions": accounting["open_positions"],
                "missing_mark_symbols": accounting["missing_mark_symbols"],
                "accounting_complete": accounting["accounting_complete"],
            },
            "ledger_integrity": ledger_integrity,
            "journal_integrity": journal_integrity,
            "reconciliation_required": reconciliation_required,
            "journal_head": events[-1].event_hash if events else "0" * 64,
            "pipeline_cycle_id": None if pipeline_result is None else pipeline_result.scan_cycle_id,
            "performance_report_id": None if performance_report is None else performance_report.report_id,
        }
        snapshot_id = hashlib.sha256(
            json.dumps(snapshot_source, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        return OperatorDashboardSnapshot(
            snapshot_id=snapshot_id,
            model_version=DASHBOARD_MODEL_VERSION,
            generated_at_ms=generated_at_ms,
            account_id=accounting["account_id"],
            initial_balance=accounting["initial_balance"],
            cash=accounting["cash"],
            equity=accounting["equity"],
            realized_net_pnl=accounting["realized_net_pnl"],
            unrealized_net_pnl=accounting["unrealized_net_pnl"],
            total_pnl=accounting["total_pnl"],
            total_fees=accounting["total_fees"],
            open_position_count=accounting["open_position_count"],
            positions=positions,
            markets=tuple(markets),
            strategies=tuple(strategies),
            candidates=tuple(candidates),
            recent_events=recent_events,
            health=health,
        )
