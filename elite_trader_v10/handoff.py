"""Explicit candidate-to-paper-engine handoff with journal-before-execution safeguards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping, Optional

from .accounting import AccountingLedger
from .execution import OrderBookSnapshot
from .journal import DecisionJournal, JournalAppend
from .lifecycle import StrategyLifecycleManager
from .paper_engine import PaperEngineResult, PaperTradingEngine
from .pipeline import DecisionPipelineResult


class PaperHandoffError(RuntimeError):
    pass


class PaperHandoffJournalError(PaperHandoffError):
    pass


class _PendingHandoffConflict(PaperHandoffError):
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

    @staticmethod
    def _pending_requests_from_events(events) -> set[str]:
        requests: dict[str, Mapping[str, Any]] = {}
        results: set[str] = set()
        events = tuple(events)
        for event in events:
            if event.event_type != "PAPER_EXECUTION_REQUEST":
                continue
            payload = event.payload
            engine_event_id = payload.get("engine_event_id")
            if (
                not isinstance(engine_event_id, str)
                or not engine_event_id.strip()
                or event.event_id != f"paper-request:{engine_event_id}"
            ):
                raise PaperHandoffError("durable handoff request has an invalid engine event identity")
            if engine_event_id in requests:
                raise PaperHandoffError("multiple durable handoff requests reuse one engine event ID")
            for field in ("account_id", "journal_instance_id", "candidate_id", "position_id", "symbol", "side"):
                value = payload.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise PaperHandoffError(
                        f"durable handoff request has an invalid {field} identity"
                    )
            if payload["side"] not in ("LONG", "SHORT"):
                raise PaperHandoffError("durable handoff request has an invalid side identity")
            requests[engine_event_id] = payload

        for event in events:
            if event.event_type != "PAPER_EXECUTION_RESULT" or not event.event_id.startswith("paper-result:"):
                continue
            engine_event_id = event.event_id[len("paper-result:"): ]
            payload = event.payload
            request = requests.get(engine_event_id)
            if not engine_event_id or request is None:
                raise PaperHandoffError("durable handoff result has no matching request identity")
            if payload.get("engine_event_id") != engine_event_id:
                raise PaperHandoffError("durable handoff result has an invalid engine event identity")
            if payload.get("candidate_id") != request.get("candidate_id"):
                raise PaperHandoffError("durable handoff result does not match its request candidate identity")
            if payload.get("position_id") != request.get("position_id"):
                raise PaperHandoffError("durable handoff result does not match its request position identity")
            if not isinstance(payload.get("accepted"), bool):
                raise PaperHandoffError("durable handoff result has an invalid boolean outcome")
            if not isinstance(payload.get("reason"), str) or not payload.get("reason", "").strip():
                raise PaperHandoffError("durable handoff result has an invalid reason")
            results.add(engine_event_id)
        return {value for value in requests if value not in results}

    def _find_pending_requests(self) -> set[str]:
        return self._pending_requests_from_events(self._all_events())

    def _validate_request_journal_identity(self, request: Mapping[str, Any]) -> None:
        if request.get("journal_instance_id") != self.journal.journal_instance_id:
            raise PaperHandoffError(
                "handoff request belongs to a different decision journal identity"
            )
    @staticmethod
    def _validate_request_account_identity(request: Mapping[str, Any], ledger: AccountingLedger) -> None:
        if request.get("account_id") != ledger.account_id:
            raise PaperHandoffError(
                "handoff request belongs to a different accounting account identity"
            )
    def _verify_completed_results_against_ledger(self, ledger: AccountingLedger) -> None:
        events = self._all_events()
        self._pending_requests_from_events(events)
        requests = {
            event.payload["engine_event_id"]: event.payload
            for event in events
            if event.event_type == "PAPER_EXECUTION_REQUEST"
        }
        for event in events:
            if event.event_type != "PAPER_EXECUTION_RESULT" or not event.event_id.startswith("paper-result:"):
                continue
            engine_event_id = event.event_id[len("paper-result:"): ]
            request = requests[engine_event_id]
            self._validate_request_account_identity(request, ledger)
            self._validate_request_journal_identity(request)
            ledger_event = ledger.get_event(engine_event_id)
            if event.payload["accepted"]:
                if ledger_event is None:
                    raise PaperHandoffError(
                        "accepted journal result has no matching accounting ledger event"
                    )
                self._validate_reconciled_open(request, ledger_event)
            elif ledger_event is not None:
                raise PaperHandoffError(
                    "rejected journal result conflicts with an accounting ledger event"
                )


    def verify_cross_store_integrity(self, ledger: AccountingLedger) -> None:
        """Validate terminal handoff results against the supplied ledger read view."""
        if not isinstance(ledger, AccountingLedger):
            raise TypeError("AccountingLedger is required")
        self._verify_completed_results_against_ledger(ledger)

    @classmethod
    def _guard_no_pending_requests(cls, events) -> None:
        pending = cls._pending_requests_from_events(events)
        if pending:
            raise _PendingHandoffConflict("another paper execution request is pending reconciliation")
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

    def _existing_result(
        self, event_id: str, candidate_id: str, position_id: str,
        engine: PaperTradingEngine,
    ) -> Optional[PaperCandidateHandoffResult]:
        result_event_id = f"paper-result:{event_id}"
        for event in self._all_events():
            if event.event_id != result_event_id:
                continue
            payload = event.payload
            request = self._request_payload_for(event_id)
            if (
                request.get("candidate_id") != candidate_id
                or request.get("position_id") != position_id
            ):
                raise PaperHandoffError(
                    "engine event ID already belongs to a different candidate or position identity"
                )
            if not isinstance(payload.get("accepted"), bool):
                raise PaperHandoffError("journaled handoff result has an invalid boolean outcome")
            if payload.get("position_id") != request.get("position_id"):
                raise PaperHandoffError("journaled handoff result position identity conflicts with its request")
            accepted = payload["accepted"]
            ledger_event = engine.ledger.get_event(event_id)
            if accepted:
                if ledger_event is None:
                    raise PaperHandoffError(
                        "accepted journal result has no matching accounting ledger event"
                    )
                self._validate_reconciled_open(request, ledger_event)
            elif ledger_event is not None:
                raise PaperHandoffError(
                    "rejected journal result conflicts with an existing accounting ledger event"
                )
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
        # Another process may have appended or resolved a request since this
        # executor was constructed. Never rely on the startup-only cache.
        try:
            self.journal.verify_integrity()
            engine.ledger.verify_integrity()
            self._pending_engine_event_ids = self._find_pending_requests()
            if not self._pending_engine_event_ids:
                self._verify_completed_results_against_ledger(engine.ledger)
        except PaperHandoffError as exc:
            raise PaperHandoffJournalError(str(exc)) from exc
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
            existing_result = self._existing_result(event_id, candidate_id, position_id, engine)
        except PaperHandoffError as exc:
            raise PaperHandoffJournalError(str(exc)) from exc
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
                "account_id": engine.ledger.account_id,
                "journal_instance_id": self.journal.journal_instance_id,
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
            self.journal.append_batch_guarded((request,), guard=self._guard_no_pending_requests)
        except _PendingHandoffConflict:
            self._pending_engine_event_ids = self._find_pending_requests()
            return self._result(
                candidate_id, False, "JOURNAL_RECONCILIATION_REQUIRED", None,
                "PENDING_RECONCILIATION", (), True,
            )
        except Exception as exc:
            raise PaperHandoffJournalError(
                "paper-engine handoff request was not durably journaled; engine was not called"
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
        except Exception:
            # An exception at this boundary does not prove that the engine
            # failed before committing. Keep the durable request unresolved;
            # reconciliation must inspect the accounting ledger before any
            # terminal result is recorded.
            self._pending_engine_event_ids.add(event_id)
            return self._result(
                candidate_id, False, "PAPER_ENGINE_OUTCOME_INDETERMINATE", None,
                "RECONCILIATION_REQUIRED", (request_id,), True,
            )

        try:
            ledger_event = engine.ledger.get_event(event_id)
        except Exception:
            self._pending_engine_event_ids.add(event_id)
            return self._result(
                candidate_id, False, "PAPER_ENGINE_OUTCOME_INDETERMINATE", None,
                "RECONCILIATION_REQUIRED", (request_id,), True,
            )
        if ledger_event is not None:
            try:
                self._validate_reconciled_open(
                    {"position_id": position_id, "symbol": book.symbol, "side": evaluation.direction},
                    ledger_event,
                )
            except Exception:
                # An event-ID collision or unexpected ledger event must never
                # be turned into an ordinary rejected result that clears the gate.
                self._pending_engine_event_ids.add(event_id)
                return self._result(
                    candidate_id, False, "PAPER_ENGINE_LEDGER_IDENTITY_CONFLICT", None,
                    "RECONCILIATION_REQUIRED", (request_id,), True,
                )
        elif engine_result.accepted:
            # A successful engine response without durable ledger evidence is
            # not sufficient to release the handoff reservation.
            self._pending_engine_event_ids.add(event_id)
            return self._result(
                candidate_id, False, "PAPER_ENGINE_OUTCOME_INDETERMINATE", None,
                "RECONCILIATION_REQUIRED", (request_id,), True,
            )
        ledger_accepted = ledger_event is not None
        result_reason = (
            "RECOVERED_FROM_ACCOUNTING_LEDGER" if ledger_accepted
            else engine_result.reason
        )
        result_payload = {
            "engine_event_id": event_id,
            "candidate_id": candidate_id,
            "position_id": position_id,
            "accepted": ledger_accepted,
            "reason": result_reason,
            "ledger_event": ledger_event,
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

    def _request_payload_for(self, engine_event_id: str) -> Mapping[str, Any]:
        matches = [
            event for event in self._all_events()
            if event.event_type == "PAPER_EXECUTION_REQUEST"
            and event.payload.get("engine_event_id") == engine_event_id
        ]
        if len(matches) != 1:
            raise PaperHandoffError(
                "pending engine event must have exactly one durable handoff request"
            )
        return matches[0].payload

    @staticmethod
    def _validate_reconciled_open(request: Mapping[str, Any], ledger_event: Mapping[str, Any]) -> None:
        if ledger_event.get("event_type") != "POSITION_OPENED":
            raise PaperHandoffError(
                "ledger event ID collision: pending handoff does not resolve to POSITION_OPENED"
            )
        ledger_payload = ledger_event.get("payload")
        if not isinstance(ledger_payload, Mapping):
            raise PaperHandoffError("ledger open event payload is unavailable")
        for field in ("position_id", "symbol", "side"):
            expected = request.get(field)
            actual = ledger_payload.get(field)
            if not isinstance(expected, str) or not expected.strip() or actual != expected:
                raise PaperHandoffError(
                    f"ledger open event does not match handoff request field: {field}"
                )

    def reconcile_pending(self, engine: PaperTradingEngine) -> tuple[Mapping[str, Any], ...]:
        if not isinstance(engine, PaperTradingEngine):
            raise TypeError("engine must be the independent PaperTradingEngine")
        self.journal.verify_integrity()
        engine.ledger.verify_integrity()
        self._verify_completed_results_against_ledger(engine.ledger)
        # Refresh the durable request/result view in case another executor
        # reconciled a request while this instance remained alive.
        self._pending_engine_event_ids = self._find_pending_requests()
        reconciled = []
        for engine_event_id in sorted(self._pending_engine_event_ids):
            request = self._request_payload_for(engine_event_id)
            self._validate_request_account_identity(request, engine.ledger)
            self._validate_request_journal_identity(request)
            ledger_event = engine.ledger.get_event(engine_event_id)
            if ledger_event is not None:
                self._validate_reconciled_open(request, ledger_event)
            if ledger_event is None:
                # Absence is not proof that an engine call never started or is
                # no longer in flight. Keep the request pending until a
                # positive ledger event or explicit operator resolution exists.
                reconciled.append({
                    "engine_event_id": engine_event_id,
                    "candidate_id": request.get("candidate_id"),
                    "position_id": request.get("position_id"),
                    "accepted": False,
                    "reason": "NO_LEDGER_EVENT_YET",
                    "status": "RECONCILIATION_INDETERMINATE",
                    "requires_operator_resolution": True,
                    "reconciled_from": "verified_accounting_ledger",
                })
                continue
            payload = {
                "engine_event_id": engine_event_id,
                "candidate_id": request.get("candidate_id"),
                "position_id": request.get("position_id"),
                "accepted": True,
                "reason": "RECOVERED_FROM_ACCOUNTING_LEDGER",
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
        self._pending_engine_event_ids.difference_update(
            item["engine_event_id"] for item in reconciled
            if item.get("status") == "LEDGER_EVENT_FOUND"
        )
        return tuple(reconciled)

    @property
    def reconciliation_required(self) -> bool:
        # This is an operator-facing status too: do not expose a stale startup
        # cache when another process has appended or resolved a handoff.
        try:
            self._pending_engine_event_ids = self._find_pending_requests()
        except Exception:
            return True
        return bool(self._pending_engine_event_ids)
