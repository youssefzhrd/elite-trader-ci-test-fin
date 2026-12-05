"""Audited scan-to-candidate orchestration; never performs risk approval or execution."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from .candidates import CandidateBatch, CandidateRanker
from .intelligence import MarketContext, MarketContextBuilder, RegimeAssessment, RegimeEngine
from .journal import DecisionJournal, JournalAppend
from .scanner import ScanCycle
from .strategies import StrategyEvaluation, StrategyEvaluator

HISTORY_PROVIDER = Callable[[MarketContext, RegimeAssessment], Mapping[str, Any]]


class DecisionPipelineError(RuntimeError):
    pass


class DecisionPipelineJournalError(DecisionPipelineError):
    pass


@dataclass(frozen=True)
class DecisionPipelineResult:
    scan_cycle_id: str
    scan_cycle: ScanCycle
    contexts: Mapping[str, MarketContext]
    regimes: Mapping[str, RegimeAssessment]
    evaluations: tuple[StrategyEvaluation, ...]
    candidate_batch: CandidateBatch
    journal_event_ids: tuple[str, ...]
    journal_sequence_start: int
    journal_sequence_end: int


class DecisionPipeline:
    """Build contexts, classify regimes, evaluate the full registry, rank, then journal."""

    def __init__(
        self,
        *,
        context_builder: Optional[MarketContextBuilder] = None,
        regime_engine: Optional[RegimeEngine] = None,
        strategy_evaluator: Optional[StrategyEvaluator] = None,
        candidate_ranker: Optional[CandidateRanker] = None,
        journal: DecisionJournal,
    ) -> None:
        if not isinstance(journal, DecisionJournal):
            raise TypeError("a DecisionJournal is required; pipeline fails closed without it")
        self.context_builder = context_builder or MarketContextBuilder()
        self.regime_engine = regime_engine or RegimeEngine()
        self.strategy_evaluator = strategy_evaluator or StrategyEvaluator()
        self.candidate_ranker = candidate_ranker or CandidateRanker()
        self.journal = journal

    def _record_pipeline_error(self, cycle: ScanCycle, error: Exception) -> None:
        created_at_ms = int(cycle.created_at.timestamp() * 1000)
        message = str(error)[:1000]
        error_fingerprint = hashlib.sha256(
            f"{cycle.cycle_id}|{type(error).__name__}|{message}".encode("utf-8")
        ).hexdigest()[:20]
        event = JournalAppend(
            event_id=f"pipeline-error:{cycle.cycle_id}:{error_fingerprint}",
            event_type="SYSTEM_ERROR",
            occurred_at_ms=created_at_ms,
            payload={
                "cycle_id": cycle.cycle_id,
                "stage": "PIPELINE",
                "error_type": type(error).__name__,
                "message": message,
                "candidate_handoff_blocked": True,
            },
        )
        try:
            self.journal.append(event)
        except Exception as journal_error:
            raise DecisionPipelineJournalError(
                "pipeline failed and its error could not be durably journaled; candidate handoff is blocked"
            ) from journal_error
        raise DecisionPipelineError(
            f"pipeline failed at cycle {cycle.cycle_id}; error was durably journaled"
        ) from error

    def run(
        self,
        cycle: ScanCycle,
        *,
        previous_regimes: Optional[Mapping[str, RegimeAssessment]] = None,
        history_provider: Optional[HISTORY_PROVIDER] = None,
        correlation_groups: Optional[Mapping[str, str]] = None,
        max_candidates: int = 10,
        max_per_correlation_group: int = 2,
    ) -> DecisionPipelineResult:
        if not isinstance(cycle, ScanCycle):
            raise TypeError("cycle must be a ScanCycle")
        if previous_regimes is not None and not isinstance(previous_regimes, Mapping):
            raise TypeError("previous_regimes must be a mapping by symbol")
        if history_provider is not None and not callable(history_provider):
            raise TypeError("history_provider must be callable")
        try:
            contexts = self.context_builder.build_cycle(cycle)
            regimes: dict[str, RegimeAssessment] = {}
            evaluations: list[StrategyEvaluation] = []
            for symbol, context in contexts.items():
                previous = (previous_regimes or {}).get(symbol)
                regime = self.regime_engine.assess(context, previous=previous)
                regimes[symbol] = regime
                history = None if history_provider is None else history_provider(context, regime)
                if history is not None and not isinstance(history, Mapping):
                    raise DecisionPipelineError("history provider must return a mapping keyed by strategy ID")
                evaluations.extend(self.strategy_evaluator.evaluate_all(context, regime, history))
            candidate_batch = self.candidate_ranker.rank(
                tuple(evaluations),
                scan_cycle_id=cycle.cycle_id,
                correlation_groups=correlation_groups,
                max_candidates=max_candidates,
                max_per_correlation_group=max_per_correlation_group,
            )
        except Exception as exc:
            self._record_pipeline_error(cycle, exc)
        created_at_ms = int(cycle.created_at.timestamp() * 1000)
        events: list[JournalAppend] = [
            JournalAppend(
                event_id=f"scan:{cycle.cycle_id}",
                event_type="SCAN_CYCLE",
                occurred_at_ms=created_at_ms,
                payload={
                    "cycle_id": cycle.cycle_id,
                    "created_at_ms": created_at_ms,
                    "interval": cycle.interval,
                    "requested_symbols": cycle.requested_symbols,
                    "selected_symbols": cycle.selected_symbols,
                    "status": cycle.status,
                    "universe_fingerprint": cycle.universe_fingerprint,
                    "symbol_statuses": {
                        symbol: {
                            "entry_data_ready": item.entry_data_ready,
                            "rejection_reasons": item.rejection_reasons,
                        }
                        for symbol, item in cycle.results.items()
                    },
                },
            )
        ]
        for symbol, context in contexts.items():
            events.append(JournalAppend(
                event_id=f"context:{cycle.cycle_id}:{symbol}",
                event_type="MARKET_CONTEXT",
                occurred_at_ms=created_at_ms,
                payload=context,
            ))
            events.append(JournalAppend(
                event_id=f"regime:{cycle.cycle_id}:{symbol}",
                event_type="REGIME_ASSESSMENT",
                occurred_at_ms=created_at_ms,
                payload=regimes[symbol],
            ))
        for evaluation in evaluations:
            events.append(JournalAppend(
                event_id=f"strategy:{cycle.cycle_id}:{evaluation.evaluation_id}",
                event_type="STRATEGY_EVALUATION",
                occurred_at_ms=created_at_ms,
                payload=evaluation,
            ))
        events.append(JournalAppend(
            event_id=f"candidates:{cycle.cycle_id}:{candidate_batch.batch_id}",
            event_type="CANDIDATE_BATCH",
            occurred_at_ms=created_at_ms,
            payload=candidate_batch,
        ))
        try:
            journal_events = self.journal.append_batch(events)
        except Exception as exc:
            raise DecisionPipelineJournalError(
                f"decision journal append failed; candidate handoff is blocked: {type(exc).__name__}"
            ) from exc
        if not journal_events:
            raise DecisionPipelineJournalError("decision journal returned no durable events")
        return DecisionPipelineResult(
            scan_cycle_id=cycle.cycle_id,
            scan_cycle=cycle,
            contexts=contexts,
            regimes=regimes,
            evaluations=tuple(evaluations),
            candidate_batch=candidate_batch,
            journal_event_ids=tuple(event.event_id for event in journal_events),
            journal_sequence_start=journal_events[0].sequence,
            journal_sequence_end=journal_events[-1].sequence,
        )
