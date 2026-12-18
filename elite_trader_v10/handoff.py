"""Explicit candidate-to-paper-engine handoff with journal-before-execution safeguards."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional
import uuid

from .execution import OrderBookSnapshot
from .journal import DecisionJournal, JournalAppend
from .lifecycle import StrategyLifecycleManager
from .paper_engine import PaperEngineResult, PaperTradingEngine
from .pipeline import DecisionPipelineResult
from .operator_approval import OperatorApprovalAuthority, OperatorApprovalError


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
        self,
        journal: DecisionJournal,
        lifecycle_manager: Optional[StrategyLifecycleManager] = None,
        *,
        approval_authority: Optional[OperatorApprovalAuthority] = None,
        principal_id: Optional[str] = None,
        session_id: Optional[str] = None,
        approval_session_validator: Optional[Callable[..., bool]] = None,
        approval_session_guard: Optional[Callable[..., Any]] = None,
        approval_snapshot_validator: Optional[Callable[..., bool]] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        if not isinstance(journal, DecisionJournal):
            raise TypeError("DecisionJournal is required")
        if lifecycle_manager is not None and not isinstance(lifecycle_manager, StrategyLifecycleManager):
            raise TypeError("lifecycle_manager must be a StrategyLifecycleManager")
        if approval_authority is not None and not isinstance(approval_authority, OperatorApprovalAuthority):
            raise TypeError("approval_authority must be an OperatorApprovalAuthority")
        if approval_authority is None and (principal_id is not None or session_id is not None):
            raise ValueError("principal_id and session_id require an approval authority")
        if approval_authority is not None and (
            not isinstance(principal_id, str) or not principal_id.strip()
            or not isinstance(session_id, str) or not session_id.strip()
            or not (callable(approval_session_validator) or callable(approval_session_guard))
            or not callable(approval_snapshot_validator)
        ):
            raise ValueError("authenticated principal, session, and live session guard or validator are required with approval authority")
        if approval_authority is None and (
            approval_session_validator is not None or approval_session_guard is not None
            or approval_snapshot_validator is not None
        ):
            raise ValueError("approval validators require an approval authority")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self.journal = journal
        self.lifecycle_manager = lifecycle_manager
        self.approval_authority = approval_authority
        self.principal_id = principal_id
        self.session_id = session_id
        self.approval_session_validator = approval_session_validator
        self.approval_session_guard = approval_session_guard
        self.approval_snapshot_validator = approval_snapshot_validator
        self._clock = clock or (lambda: datetime.now(timezone.utc))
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
        requests: set[str] = set()
        results: set[str] = set()
        for event in self._all_events():
            payload = event.payload
            if event.event_type == "PAPER_EXECUTION_REQUEST":
                requests.add(str(payload.get("engine_event_id", "")))
            elif event.event_type == "PAPER_EXECUTION_RESULT":
                engine_event_id = str(payload.get("engine_event_id", ""))
                if event.event_id == f"paper-result:{engine_event_id}":
                    results.add(engine_event_id)
        return {value for value in requests - results if value}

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
        result_event_ids = {
            f"paper-result:{event_id}",
            f"paper-preflight:{event_id}",
        }
        for event in self._all_events():
            if event.event_id not in result_event_ids:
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

    @staticmethod
    def build_approval_claims(
        pipeline_result: DecisionPipelineResult,
        candidate_id: str,
        *,
        snapshot_id: str,
        event_id: str,
        position_id: str,
        requested_notional: Any | None = None,
    ) -> dict[str, Any]:
        """Return the exact signed claims required for a selected paper handoff."""
        if not isinstance(pipeline_result, DecisionPipelineResult):
            raise TypeError("pipeline_result must be a DecisionPipelineResult")
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            raise ValueError("snapshot_id must be a non-empty caller-supplied identifier")
        record = next(
            (item for item in pipeline_result.candidate_batch.records
             if item.candidate_id == candidate_id and item.disposition == "SELECTED"),
            None,
        )
        if record is None:
            raise ValueError("candidate is not selected in this pipeline result")
        evaluation = next(
            (item for item in pipeline_result.evaluations
             if item.evaluation_id == record.evaluation_id),
            None,
        )
        if evaluation is None or evaluation.stop_price is None:
            raise ValueError("selected candidate has no approvable source evaluation")
        return {
            "snapshot_id": snapshot_id.strip(),
            "scan_cycle_id": pipeline_result.scan_cycle_id,
            "candidate_id": candidate_id,
            "evaluation_id": evaluation.evaluation_id,
            "engine_event_id": event_id,
            "position_id": position_id,
            "strategy_id": evaluation.strategy_id,
            "strategy_version": str(evaluation.strategy_version),
            "symbol": record.symbol,
            "timeframe": record.timeframe,
            "side": evaluation.direction,
            "stop_price": str(evaluation.stop_price),
            "requested_notional": None if requested_notional is None else str(requested_notional),
        }

    def execute_selected(
        self,
        pipeline_result: DecisionPipelineResult,
        candidate_id: str,
        engine: PaperTradingEngine,
        *,
        event_id: str,
        position_id: str,
        requested_notional: Any | None = None,
        approval_assertion: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        mark_prices: Optional[Mapping[str, Any]] = None,
        at=None,
        allow_unvalidated_paper: bool = False,
    ) -> PaperCandidateHandoffResult:
        """Serialize handoffs across processes sharing the durable journal database."""
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("candidate_id must be non-empty")
        owner = uuid.uuid4().hex
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        try:
            acquired = self.journal.acquire_lease(
                "paper-handoff", owner, now_ms=now_ms, ttl_ms=300000
            )
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable; paper handoff is blocked"
            ) from exc
        if not acquired:
            return self._result(
                candidate_id, False, "PAPER_HANDOFF_BUSY", None, "BUSY", ()
            )
        try:
            return self._execute_selected(
                pipeline_result, candidate_id, engine,
                event_id=event_id, position_id=position_id,
                requested_notional=requested_notional,
                approval_assertion=approval_assertion, snapshot_id=snapshot_id,
                mark_prices=mark_prices, at=at,
                allow_unvalidated_paper=allow_unvalidated_paper,
                lease_owner=owner,
            )
        finally:
            try:
                self.journal.release_lease("paper-handoff", owner)
            except Exception:
                # The bounded lease expires if release cannot be persisted.
                pass

    def _execute_selected(
        self,
        pipeline_result: DecisionPipelineResult,
        candidate_id: str,
        engine: PaperTradingEngine,
        *,
        event_id: str,
        position_id: str,
        requested_notional: Any | None = None,
        approval_assertion: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        mark_prices: Optional[Mapping[str, Any]] = None,
        at=None,
        allow_unvalidated_paper: bool = False,
        lease_owner: str,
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
        # Refresh durable state on every handoff; another executor instance may
        # have journaled an unresolved request since this instance was created.
        try:
            self.journal.verify_integrity()
            self._pending_engine_event_ids = self._find_pending_requests()
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable or invalid; candidate handoff is blocked"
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
        try:
            engine.ledger.verify_integrity()
            ledger_identity = engine.ledger.ledger_identity
            ledger_head_hash = engine.ledger.latest_event_hash
            if engine.ledger.get_event(event_id) is not None:
                return self._record_preflight_block(
                    pipeline_result, candidate_id, event_id,
                    "LEDGER_EVENT_EXISTS_WITHOUT_PENDING_JOURNAL_REQUEST",
                )
        except Exception:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "LEDGER_INTEGRITY_FAILED"
            )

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
        if evaluation.validation_status == "NEGATIVE_HISTORICAL_EXPECTANCY":
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "NEGATIVE_HISTORICAL_EXPECTANCY"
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
        # Approval/session expiry and production execution freshness must use the
        # host clock, never a caller-controlled simulation timestamp. The `at`
        # override remains available only to paper-core tests without an operator
        # approval authority.
        timestamp = (
            self._clock()
            if self.approval_authority is not None
            else (at or datetime.now(timezone.utc))
        )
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
                "ledger_identity": ledger_identity,
                "ledger_head_hash": ledger_head_hash,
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
        if self.approval_authority is None or not self.principal_id or not self.session_id:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_APPROVAL_AUTHORITY_UNAVAILABLE"
            )
        if not isinstance(approval_assertion, str) or not approval_assertion:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_APPROVAL_REQUIRED"
            )
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_APPROVAL_SNAPSHOT_REQUIRED"
            )
        try:
            snapshot_is_current = self.approval_snapshot_validator(
                snapshot_id.strip(), pipeline_result, candidate_id,
                now_ms=int(timestamp.timestamp() * 1000),
            )
        except Exception:
            snapshot_is_current = False
        if not snapshot_is_current:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_APPROVAL_SNAPSHOT_STALE_OR_CHANGED"
            )
        try:
            approval_claims = self.build_approval_claims(
                pipeline_result, candidate_id, snapshot_id=snapshot_id,
                event_id=event_id, position_id=position_id,
                requested_notional=requested_notional,
            )
            approval_consumption = self.approval_authority.consumption_record(
                approval_assertion, approval_claims, self.principal_id, self.session_id,
                now_ms=int(timestamp.timestamp() * 1000),
            )
        except (OperatorApprovalError, ValueError, TypeError):
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_APPROVAL_INVALID"
            )
        request = JournalAppend(
            event_id=request.event_id,
            event_type=request.event_type,
            occurred_at_ms=request.occurred_at_ms,
            payload={**dict(request.payload),
                     "snapshot_id": snapshot_id.strip(),
                     "approval_consumption_event_id": approval_consumption.event_id},
        )
        def commit_approval_and_request():
            self.journal.append_batch((approval_consumption, request))

        try:
            if self.approval_session_guard is not None:
                session_is_active, _ = self.approval_session_guard(
                    self.principal_id, self.session_id,
                    now_ms=int(timestamp.timestamp() * 1000),
                    action=commit_approval_and_request,
                )
            else:
                try:
                    session_is_active = self.approval_session_validator(
                        self.principal_id, self.session_id,
                        now_ms=int(timestamp.timestamp() * 1000),
                    )
                except Exception:
                    session_is_active = False
                if session_is_active:
                    commit_approval_and_request()
        except Exception as exc:
            raise PaperHandoffJournalError(
                "approval consumption and paper request were not atomically journaled; engine was not called"
            ) from exc
        if not session_is_active:
            return self._record_preflight_block(
                pipeline_result, candidate_id, event_id, "OPERATOR_SESSION_EXPIRED_OR_REVOKED"
            )
        self._pending_engine_event_ids.add(event_id)

        fence_state: dict[str, Any] = {}

        def validate_handoff_fence() -> bool:
            try:
                if not self.journal.owns_lease(
                    "paper-handoff", lease_owner,
                    now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                ):
                    fence_state["reason"] = "PAPER_HANDOFF_LEASE_LOST"
                    return False
                existing = self._existing_result(event_id, candidate_id)
                if existing is not None:
                    fence_state["existing_result"] = existing
                    return False
                if engine.ledger.latest_event_hash != ledger_head_hash:
                    fence_state["reason"] = "LEDGER_CHANGED_BEFORE_ENGINE"
                    return False
                return True
            except Exception as exc:
                fence_state["error"] = exc
                fence_state["reason"] = "HANDOFF_FENCE_UNAVAILABLE"
                return False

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
                pre_execution_guard=validate_handoff_fence,
            )
        except Exception as exc:
            if fence_state:
                return self._result(
                    candidate_id, False, "JOURNAL_RECONCILIATION_REQUIRED",
                    None, "RECONCILIATION_REQUIRED", (request_id,), True,
                )
            try:
                lease_still_owned = self.journal.owns_lease(
                    "paper-handoff", lease_owner,
                    now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                )
                ledger_unchanged = engine.ledger.latest_event_hash == ledger_head_hash
            except Exception:
                lease_still_owned = False
                ledger_unchanged = False
            if not lease_still_owned or not ledger_unchanged:
                return self._result(
                    candidate_id, False, "JOURNAL_RECONCILIATION_REQUIRED",
                    None, "RECONCILIATION_REQUIRED", (request_id,), True,
                )
            result_payload = {
                "engine_event_id": event_id,
                "candidate_id": candidate_id,
                "status": "ENGINE_EXCEPTION",
                "error_type": type(exc).__name__,
                "message": str(exc)[:1000],
            }
            self._append_result_or_latch(event_id, candidate_id, result_payload)
            self._pending_engine_event_ids.discard(event_id)
            return self._result(
                candidate_id, False, "PAPER_ENGINE_EXCEPTION", None,
                "COMPLETE", (request_id, f"paper-result:{event_id}"),
            )

        if fence_state.get("existing_result") is not None:
            self._pending_engine_event_ids.discard(event_id)
            return fence_state["existing_result"]
        if fence_state:
            return self._result(
                candidate_id, False,
                str(fence_state.get("reason", "JOURNAL_RECONCILIATION_REQUIRED")),
                None, "RECONCILIATION_REQUIRED", (request_id,), True,
            )
        try:
            lease_still_owned = self.journal.owns_lease(
                "paper-handoff", lease_owner,
                now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
            )
        except Exception:
            lease_still_owned = False
        if not lease_still_owned:
            return self._result(
                candidate_id, False, "PAPER_HANDOFF_LEASE_LOST",
                engine_result, "RECONCILIATION_REQUIRED", (request_id,), True,
            )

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

    def reconcile_pending(self, engine: PaperTradingEngine) -> tuple[Mapping[str, Any], ...]:
        """Serialize startup recovery with every paper handoff using the same DB lease."""
        if not isinstance(engine, PaperTradingEngine):
            raise TypeError("engine must be the independent PaperTradingEngine")
        owner = uuid.uuid4().hex
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        try:
            acquired = self.journal.acquire_lease(
                "paper-handoff", owner, now_ms=now_ms, ttl_ms=300000,
            )
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable; pending handoffs cannot be reconciled"
            ) from exc
        if not acquired:
            raise PaperHandoffJournalError(
                "another paper handoff or reconciliation is active; recovery is blocked"
            )
        try:
            return self._reconcile_pending_locked(engine, owner)
        finally:
            try:
                self.journal.release_lease("paper-handoff", owner)
            except Exception:
                # The lease expires if release cannot be persisted.
                pass

    def _reconcile_pending_locked(
        self, engine: PaperTradingEngine, lease_owner: str
    ) -> tuple[Mapping[str, Any], ...]:
        if not isinstance(engine, PaperTradingEngine):
            raise TypeError("engine must be the independent PaperTradingEngine")
        try:
            self._pending_engine_event_ids = self._find_pending_requests()
        except Exception as exc:
            raise PaperHandoffJournalError(
                "decision journal is unavailable; pending handoffs cannot be reconciled"
            ) from exc
        self.journal.verify_integrity()
        # A write reservation is intentional: WAL readers could otherwise see
        # the pre-commit ledger snapshot while an expired lease owner is still
        # executing its paper transaction.
        with engine.ledger.atomic_write():
            self._renew_reconciliation_lease(lease_owner)
            # Refresh after obtaining the ledger reservation: a reconciler may
            # have waited behind an engine transaction long enough to lose its lease.
            self._pending_engine_event_ids = self._find_pending_requests()
            self.journal.verify_integrity()
            return self._reconcile_pending_under_ledger_lock(engine, lease_owner)

    def _renew_reconciliation_lease(self, lease_owner: str) -> None:
        try:
            renewed = self.journal.renew_lease(
                "paper-handoff", lease_owner,
                now_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                ttl_ms=300000,
            )
        except Exception as exc:
            raise PaperHandoffJournalError(
                "reconciliation lease could not be verified or renewed"
            ) from exc
        if not renewed:
            raise PaperHandoffJournalError(
                "reconciliation lease expired or was replaced; recovery is blocked"
            )

    def _reconcile_pending_under_ledger_lock(
        self, engine: PaperTradingEngine, lease_owner: str
    ) -> tuple[Mapping[str, Any], ...]:
        engine.ledger.verify_integrity()

        requests_by_engine_event: dict[str, list[Any]] = {}
        for event in self._all_events():
            if event.event_type != "PAPER_EXECUTION_REQUEST":
                continue
            engine_event_id = str(event.payload.get("engine_event_id", ""))
            if engine_event_id:
                requests_by_engine_event.setdefault(engine_event_id, []).append(event)

        reconciled: list[Mapping[str, Any]] = []
        journal_records: list[JournalAppend] = []
        for engine_event_id in sorted(self._pending_engine_event_ids):
            requests = requests_by_engine_event.get(engine_event_id, [])
            if len(requests) != 1:
                raise PaperHandoffJournalError(
                    "pending engine event must have exactly one durable execution request"
                )
            request = requests[0]
            if request.event_id != f"paper-request:{engine_event_id}":
                raise PaperHandoffJournalError(
                    "pending execution request has a non-canonical event identity"
                )
            request_ledger_identity = request.payload.get("ledger_identity")
            request_ledger_head = request.payload.get("ledger_head_hash")
            if request_ledger_identity != engine.ledger.ledger_identity:
                raise PaperHandoffJournalError(
                    "pending request belongs to a different or unbound accounting ledger"
                )
            if (
                not isinstance(request_ledger_head, str)
                or len(request_ledger_head) != 64
                or any(character not in "0123456789abcdef" for character in request_ledger_head)
            ):
                raise PaperHandoffJournalError(
                    "pending request has an invalid ledger-head binding"
                )

            ledger_event = engine.ledger.get_event(engine_event_id)
            if ledger_event is None and engine.ledger.latest_event_hash != request_ledger_head:
                raise PaperHandoffJournalError(
                    "ledger changed after the pending request without its matching engine event"
                )
            if ledger_event is not None:
                ordered_events = engine.ledger.events()
                event_index = next(
                    (index for index, item in enumerate(ordered_events)
                     if item["event_id"] == engine_event_id),
                    None,
                )
                preceding_hashes = {
                    item["event_hash"] for item in ordered_events[:event_index]
                } if event_index is not None else set()
                zero_hash = "0" * 64
                if request_ledger_head != zero_hash and request_ledger_head not in preceding_hashes:
                    raise PaperHandoffJournalError(
                        "ledger event is not descended from the ledger head recorded by the pending request"
                    )
            if ledger_event is not None:
                ledger_payload = ledger_event.get("payload", {})
                expected_identity = {
                    "position_id": request.payload.get("position_id"),
                    "symbol": request.payload.get("symbol"),
                    "side": request.payload.get("side"),
                }
                if (
                    ledger_event.get("event_type") != "POSITION_OPENED"
                    or any(value is None for value in expected_identity.values())
                    or any(ledger_payload.get(key) != value
                           for key, value in expected_identity.items())
                ):
                    raise PaperHandoffJournalError(
                        "ledger event does not match the pending paper execution request"
                    )

            payload = {
                "engine_event_id": engine_event_id,
                "status": "LEDGER_EVENT_FOUND" if ledger_event is not None else "NO_LEDGER_EVENT",
                "ledger_event_type": None if ledger_event is None else ledger_event.get("event_type"),
                "ledger_event": None if ledger_event is None else ledger_event,
                "reconciled_from": "verified_accounting_ledger",
            }
            journal_records.append(JournalAppend(
                event_id=f"paper-result:{engine_event_id}",
                event_type="PAPER_EXECUTION_RESULT",
                payload=payload,
            ))
            reconciled.append(payload)

        if journal_records:
            self._renew_reconciliation_lease(lease_owner)
            try:
                self.journal.append_batch(tuple(journal_records))
            except Exception as exc:
                raise PaperHandoffJournalError(
                    "pending handoff reconciliation could not be durably journaled"
                ) from exc
        self._pending_engine_event_ids.clear()
        return tuple(reconciled)

    @property
    def reconciliation_required(self) -> bool:
        return bool(self._pending_engine_event_ids)
