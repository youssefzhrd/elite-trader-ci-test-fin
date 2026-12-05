"""Explicit candidate-to-paper-engine handoff with journal-before-execution safeguards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping, Optional

from .execution import OrderBookSnapshot
from .journal import DecisionJournal, JournalAppend, JournalConflictError
from .lifecycle import StrategyLifecycleManager
from .paper_engine import PaperEngineResult, PaperTradingEngine
from .pipeline import DecisionPipelineResult


class PaperHandoffError(RuntimeError):
    pass


class PaperHandoffJournalError(PaperHandoffError):
    pass


@dataclass(frozen=True)
class PaperCandidateHandoffResult:
    candidate_id: str
    accepted: bool
    reason: str
    engine_result: Optional[PaperEngineResult]
    journal_status: str
    journal_event_ids: tuple[str, ...]
    reconciliation_required: bool = False


class PaperCandidateExecutor:
    """Explicit paper-only handoff. It delegates all sizing and approval to PaperTradingEngine."""

    def __init__(
        self, journal: DecisionJournal, lifecycle_manager: Optional[StrategyLifecycleManager] = None
    ) -> None:
        if not isinstance(journal, DecisionJournal):
            raise TypeError("DecisionJournal is required")
        if lifecycle_manager is not None and not isinstance(lifecycle_manager, StrategyLifecycleManager):
            raise TypeError("lifecycle_manager must be a StrategyLifecycleManager")
        self.journal = journal
        self.lifecycle_manager = lifecycle_manager
        self._pending_engine_event_ids = self._find_pending_requests()

    def _all_events(self):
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

    def _find_pending_requests(self) -> set[str]:
        return {
            str(event.payload["engine_event_id"])
            for event in self.journal.unresolved_paper_execution_requests()
            if event.payload.get("engine_event_id")
        }

    @staticmethod
    def _result(
        candidate_id: str,
        accepted: bool,
        reason: str,
        engine_result: Optional[PaperEngineResult],
        journal_status: str,
        event_ids: tuple[str, ...],
        reconciliation_required: bool = False,
    ) -> PaperCandidateHandoffResult:
        return PaperCandidateHandoffResult(
            candidate_id=candidate_id,
            accepted=accepted,
            reason=reason,
            engine_result=engine_result,
            journal_status=journal_status,
            journal_event_ids=event_ids,
            reconciliation_required=reconciliation_required,
        )

    def _existing_result(self, event_id: str, candidate_id: str) -> Optional[PaperCandidateHandoffResult]:
        result_event_id = f"paper-result:{event_id}"
        for event in self._all_events():
            if event.event_id != result_event_id:
                continue
            payload = event.payload
            if payload.get("candidate_id") not in (None, candidate_id):
                raise PaperHandoffError("engine event ID already belongs to a different candidate")
            accepted = payload.get("accepted") is True
            reason = str(payload.get("reason") or payload.get("status") or "ALREADY_JOURNALED")
            return self._result(
                candidate_id, accepted, "ALREADY_JOURNALED", None,
                "ALREADY_JOURNALED", (event.event_id,),
            )
        return None

    def execute_selected(
        self,
        pipeline_result: DecisionPipelineResult,
        candidate_id: str,
        engine: PaperTradingEngine,
        *,
        event_id: str,
        position_id: str,
        requested_notional: Any | None = None,
        mark_prices: Optional[Mapping[str, Any]] = None,
        at=None,
        allow_unvalidated_paper: bool = False,
    ) -> PaperCandidateHandoffResult:
        if not isinstance(pipeline_result, DecisionPipelineResult):
            raise TypeError("pipeline_result must be a DecisionPipelineResult")
        if not isinstance(engine, PaperTradingEngine):
            raise TypeError("engine must be the independent PaperTradingEngine")
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("candidate_id must be non-empty")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be non-empty")
        if not isinstance(position_id, str) or not position_id.strip():
            raise ValueError("position_id must be non-empty")
        if not isinstance(allow_unvalidated_paper, bool):
            raise ValueError("allow_unvalidated_paper must be boolean")
        try:
            self._pending_engine_event_ids = self._find_pending_requests()
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable; paper engine was not called"
            ) from exc
        if self._pending_engine_event_ids:
            return self._result(
                candidate_id, False, "JOURNAL_RECONCILIATION_REQUIRED", None,
                "PENDING_RECONCILIATION", (), True,
            )
        try:
            existing_result = self._existing_result(event_id, candidate_id)
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable; paper engine was not called"
            ) from exc
        if existing_result is not None:
            return existing_result

        record = next(
            (item for item in pipeline_result.candidate_batch.records
             if item.candidate_id == candidate_id and item.disposition == "SELECTED"),
            None,
        )
        if record is None or candidate_id not in pipeline_result.candidate_batch.selected_candidate_ids:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "CANDIDATE_NOT_SELECTED"
            )
        evaluation = next(
            (item for item in pipeline_result.evaluations if item.evaluation_id == record.evaluation_id),
            None,
        )
        if evaluation is None or evaluation.action != "PROPOSED":
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "SOURCE_EVALUATION_UNAVAILABLE"
            )
        if self.lifecycle_manager is not None and self.lifecycle_manager.is_retired(evaluation.strategy_id):
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "STRATEGY_RETIRED"
            )
        if evaluation.validation_status == "PAPER_APPROVED":
            if self.lifecycle_manager is None or not self.lifecycle_manager.is_paper_approved(evaluation.strategy_id):
                return self._record_preflight_block(
                    pipeline_result, candidate_id, event_id, "PAPER_APPROVAL_NOT_CURRENT"
                )
        if evaluation.validation_status == "PAPER_APPROVED":
            if self.lifecycle_manager is None or not self.lifecycle_manager.is_paper_approved(evaluation.strategy_id):
                return self._record_preflight_block(
                    pipeline_result, candidate_id, event_id, "PAPER_APPROVAL_NOT_CURRENT"
                )
        elif evaluation.validation_status != "VALIDATED" and not allow_unvalidated_paper:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "STRATEGY_NOT_VALIDATED"
            )
        context = pipeline_result.contexts.get(record.symbol)
        scan = pipeline_result.scan_cycle.results.get(record.symbol)
        if context is None or scan is None or not context.entry_eligible or not scan.entry_data_ready:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "MARKET_CONTEXT_NOT_ENTRY_ELIGIBLE"
            )
        book = scan.order_book
        if not isinstance(book, OrderBookSnapshot):
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "EXECUTION_BOOK_UNAVAILABLE"
            )
        if evaluation.stop_price is None or evaluation.direction not in ("LONG", "SHORT"):
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "PROTECTIVE_STOP_UNAVAILABLE"
            )
        timestamp = at or pipeline_result.scan_cycle.created_at
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise ValueError("paper handoff timestamp must be timezone-aware")
        prices = dict(mark_prices or {})
        for symbol, market_context in pipeline_result.contexts.items():
            if market_context.mark_price is not None:
                prices.setdefault(symbol, market_context.mark_price)
        request_id = f"paper-request:{event_id}"
        request = JournalAppend(
            event_id=request_id,
            event_type="PAPER_EXECUTION_REQUEST",
            occurred_at_ms=int(timestamp.timestamp() * 1000),
            payload={
                "engine_event_id": event_id,
                "position_id": position_id,
                "candidate_id": candidate_id,
                "evaluation_id": evaluation.evaluation_id,
                "strategy_id": evaluation.strategy_id,
                "strategy_family": evaluation.strategy_family,
                "strategy_version": evaluation.strategy_version,
                "regime_assessment_id": evaluation.regime_assessment_id,
                "primary_regime": pipeline_result.regimes[record.symbol].primary_regime,
                "validation_status": evaluation.validation_status,
                "candidate_score": evaluation.score,
                "scan_cycle_id": pipeline_result.scan_cycle_id,
                "symbol": record.symbol,
                "timeframe": record.timeframe,
                "side": evaluation.direction,
                "entry_price_reference": evaluation.entry_price,
                "stop_price": evaluation.stop_price,
                "requested_notional": requested_notional,
                "unvalidated_paper_opt_in": allow_unvalidated_paper,
            },
        )
        try:
            self.journal.reserve_paper_execution_request(request)
        except JournalConflictError:
            try:
                self._pending_engine_event_ids = self._find_pending_requests()
                existing_result = self._existing_result(event_id, candidate_id)
            except Exception as exc:
                raise PaperHandoffJournalError(
                    "paper-engine request reservation could not be reconciled; engine was not called"
                ) from exc
            if existing_result is not None:
                return existing_result
            return self._result(
                candidate_id, False, "JOURNAL_RECONCILIATION_REQUIRED", None,
                "PENDING_RECONCILIATION", (), True,
            )
        except Exception as exc:
            raise PaperHandoffJournalError(
                "paper-engine handoff request was not durably reserved; engine was not called"
            ) from exc
        self._pending_engine_event_ids.add(event_id)

        try:
            engine_result = engine.open_position(
                event_id=event_id,
                position_id=position_id,
                book=book,
                side=evaluation.direction,
                stop_price=evaluation.stop_price,
                market_data_fresh=context.entry_eligible,
                mark_prices=prices,
                requested_notional=requested_notional,
                at=timestamp,
            )
        except Exception as exc:
            result_payload = {
                "engine_event_id": event_id,
                "candidate_id": candidate_id,
                "status": "ENGINE_EXCEPTION",
                "error_type": type(exc).__name__,
                "message": str(exc)[:1000],
            }
            self._append_result_or_latch(event_id, candidate_id, result_payload)
            self._pending_engine_event_ids.discard(event_id)
            return self._result(candidate_id, False, "PAPER_ENGINE_EXCEPTION", None, "COMPLETE", (request_id, f"paper-result:{event_id}"))

        result_payload = {
            "engine_event_id": event_id,
            "candidate_id": candidate_id,
            "position_id": position_id,
            "accepted": engine_result.accepted,
            "reason": engine_result.reason,
            "operator_action_required": engine_result.operator_action_required,
            "risk_decision": engine_result.risk_decision,
            "fill": engine_result.fill,
            "snapshot": engine_result.snapshot,
        }
        try:
            journal_records = []
            if engine_result.risk_decision is not None:
                journal_records.append(JournalAppend(
                    event_id=f"paper-risk:{event_id}",
                    event_type="RISK_DECISION",
                    occurred_at_ms=int(timestamp.timestamp() * 1000),
                    payload={
                        "engine_event_id": event_id,
                        "candidate_id": candidate_id,
                        "risk_decision": engine_result.risk_decision,
                    },
                ))
            journal_records.append(JournalAppend(
                event_id=f"paper-result:{event_id}",
                event_type="PAPER_EXECUTION_RESULT",
                occurred_at_ms=int(timestamp.timestamp() * 1000),
                payload=result_payload,
            ))
            self.journal.append_batch(journal_records)
        except Exception:
            self._pending_engine_event_ids.add(event_id)
            return self._result(
                candidate_id, engine_result.accepted, "JOURNAL_RECONCILIATION_REQUIRED",
                engine_result, "RECONCILIATION_REQUIRED", (request_id,), True,
            )
        self._pending_engine_event_ids.discard(event_id)
        result_id = f"paper-result:{event_id}"
        event_ids = (request_id,) + (
            (f"paper-risk:{event_id}",) if engine_result.risk_decision is not None else ()
        ) + (result_id,)
        return self._result(
            candidate_id, engine_result.accepted, engine_result.reason,
            engine_result, "COMPLETE", event_ids,
        )

    def _append_result_or_latch(self, event_id: str, candidate_id: str, payload: Mapping[str, Any]) -> None:
        try:
            self.journal.append(JournalAppend(
                event_id=f"paper-result:{event_id}",
                event_type="PAPER_EXECUTION_RESULT",
                payload=payload,
            ))
        except Exception:
            self._pending_engine_event_ids.add(event_id)
            raise PaperHandoffJournalError("engine exception could not be durably journaled")

    def _record_preflight_block(
        self,
        pipeline_result: DecisionPipelineResult,
        candidate_id: str,
        event_id: str,
        reason: str,
    ) -> PaperCandidateHandoffResult:
        journal_id = f"paper-preflight:{event_id}"
        try:
            self.journal.append(JournalAppend(
                event_id=journal_id,
                event_type="PAPER_EXECUTION_RESULT",
                occurred_at_ms=int(pipeline_result.scan_cycle.created_at.timestamp() * 1000),
                payload={
                    "engine_event_id": event_id,
                    "candidate_id": candidate_id,
                    "status": "BLOCKED_BEFORE_ENGINE",
                    "reason": reason,
                },
            ))
        except Exception as exc:
            raise PaperHandoffJournalError(
                "preflight rejection could not be durably journaled"
            ) from exc
        return self._result(candidate_id, False, reason, None, "COMPLETE", (journal_id,))

    @staticmethod
    def _request_matches_ledger_event(request: Mapping[str, Any], ledger_event: Mapping[str, Any]) -> bool:
        if ledger_event.get("event_type") != "POSITION_OPENED":
            return False
        payload = ledger_event.get("payload")
        if not isinstance(payload, Mapping):
            return False
        for field in ("position_id", "symbol", "side"):
            expected = request.get(field)
            actual = payload.get(field)
            if field == "symbol":
                expected = str(expected or "").upper()
                actual = str(actual or "").upper()
            elif field == "side":
                expected = str(expected or "").upper()
                actual = str(actual or "").upper()
            if expected != actual:
                return False
        for field in ("stop_price", "requested_notional"):
            expected = request.get(field)
            actual = payload.get(field)
            if expected is None or actual is None:
                if expected is not actual:
                    return False
                continue
            try:
                if Decimal(str(expected)) != Decimal(str(actual)):
                    return False
            except Exception:
                return False
        return True

    def reconcile_pending(self, engine: PaperTradingEngine) -> tuple[Mapping[str, Any], ...]:
        if not isinstance(engine, PaperTradingEngine):
            raise TypeError("engine must be the independent PaperTradingEngine")
        self.journal.verify_integrity()
        engine.ledger.verify_integrity()
        pending_requests = self.journal.unresolved_paper_execution_requests()
        self._pending_engine_event_ids = {
            str(event.payload["engine_event_id"])
            for event in pending_requests
            if event.payload.get("engine_event_id")
        }
        reconciled = []
        for request_event in pending_requests:
            request_payload = dict(request_event.payload)
            engine_event_id = str(request_payload["engine_event_id"])
            ledger_event = engine.ledger.get_event(engine_event_id)
            if ledger_event is None:
                # Absence is not proof that the engine never ran: another process
                # may still be between the durable request and its ledger commit.
                reconciled.append({
                    "engine_event_id": engine_event_id,
                    "status": "OPERATOR_DECISION_REQUIRED",
                    "ledger_event_type": None,
                    "reconciled_from": "verified_accounting_ledger",
                })
                continue
            if not self._request_matches_ledger_event(request_payload, ledger_event):
                raise PaperHandoffError(
                    "ledger event does not match its durable paper execution request"
                )
            payload = {
                "engine_event_id": engine_event_id,
                "candidate_id": request_payload.get("candidate_id"),
                "position_id": request_payload.get("position_id"),
                "accepted": True,
                "reason": "RECOVERED_FROM_LEDGER",
                "status": "LEDGER_EVENT_FOUND",
                "ledger_event_type": ledger_event.get("event_type"),
                "ledger_event": ledger_event,
                "reconciled_from": "verified_accounting_ledger",
            }
            self.journal.append(JournalAppend(
                event_id=f"paper-result:{engine_event_id}",
                event_type="PAPER_EXECUTION_RESULT",
                payload=payload,
            ))
            reconciled.append(payload)
        self._pending_engine_event_ids = self._find_pending_requests()
        return tuple(reconciled)

    @property
    def reconciliation_required(self) -> bool:
        try:
            self._pending_engine_event_ids = self._find_pending_requests()
        except Exception:
            return True
        return bool(self._pending_engine_event_ids)
