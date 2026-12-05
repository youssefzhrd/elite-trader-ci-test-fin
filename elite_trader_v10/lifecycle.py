"""Operator-governed strategy paper approval and retirement lifecycle."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Mapping, Optional

from .journal import DecisionJournal, JournalAppend
from .strategies import StrategyRegistry
from .validation import StrategyValidationReport, StrategyValidationResult

LIFECYCLE_MODEL_VERSION = "operator-governed-paper-lifecycle-v1"


class StrategyLifecycleError(RuntimeError):
    pass


@dataclass(frozen=True)
class StrategyLifecycleRecord:
    strategy_id: str
    strategy_version: str
    status: str
    operator_approval_id: str
    evidence_report_id: Optional[str]
    event_id: str
    reason: str


class StrategyLifecycleManager:
    """Append-only operator approval/retirement state; never grants live-trading permission."""

    def __init__(self, journal: DecisionJournal) -> None:
        if not isinstance(journal, DecisionJournal):
            raise TypeError("DecisionJournal is required")
        self.journal = journal
        self._records: dict[str, StrategyLifecycleRecord] = {}
        self._replay()

    def _events(self):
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

    def _replay(self) -> None:
        self.journal.verify_integrity()
        for event in self._events():
            if event.event_type != "STRATEGY_LIFECYCLE":
                continue
            payload = event.payload
            strategy_id = str(payload.get("strategy_id", ""))
            status = str(payload.get("status", ""))
            if not strategy_id or status not in ("PAPER_APPROVED", "RETIRED"):
                raise StrategyLifecycleError("invalid strategy lifecycle event in journal")
            self._records[strategy_id] = StrategyLifecycleRecord(
                strategy_id=strategy_id,
                strategy_version=str(payload.get("strategy_version", "")),
                status=status,
                operator_approval_id=str(payload.get("operator_approval_id", "")),
                evidence_report_id=payload.get("evidence_report_id"),
                event_id=event.event_id,
                reason=str(payload.get("reason", "")),
            )

    def status(self, strategy_id: str) -> str:
        record = self._records.get(strategy_id)
        return "RESEARCH" if record is None else record.status

    def is_retired(self, strategy_id: str) -> bool:
        return self.status(strategy_id) == "RETIRED"

    def is_paper_approved(self, strategy_id: str) -> bool:
        return self.status(strategy_id) == "PAPER_APPROVED"

    def promote_for_paper(
        self,
        strategy_id: str,
        validation_report: StrategyValidationReport,
        validation_result: StrategyValidationResult,
        registry: StrategyRegistry,
        *,
        operator_approval_id: str,
        approved_at_ms: int,
    ) -> StrategyLifecycleRecord:
        if not isinstance(validation_report, StrategyValidationReport):
            raise TypeError("validation_report must be a StrategyValidationReport")
        if not isinstance(validation_result, StrategyValidationResult):
            raise TypeError("validation_result must be a StrategyValidationResult")
        if not isinstance(registry, StrategyRegistry):
            raise TypeError("registry must be a StrategyRegistry")
        if strategy_id != validation_result.strategy_id:
            raise StrategyLifecycleError("validation result does not belong to requested strategy")
        if validation_result not in validation_report.results:
            raise StrategyLifecycleError("validation result is not part of the supplied validation report")
        if validation_result.status != "ELIGIBLE_FOR_OPERATOR_REVIEW":
            raise StrategyLifecycleError("strategy has not passed walk-forward review gates")
        required_samples = (
            validation_report.min_train_count
            + validation_report.walk_forward_folds
            * (validation_report.min_validation_count + validation_report.min_test_count)
        )
        if (
            validation_result.sample_count < required_samples
            or len(validation_result.folds) != validation_report.walk_forward_folds
            or validation_result.train_expectancy_r is None
            or validation_result.validation_expectancy_r is None
            or validation_result.test_expectancy_r is None
            or validation_result.train_expectancy_r <= 0
            or validation_result.validation_expectancy_r <= 0
            or validation_result.test_expectancy_r <= 0
            or validation_result.rejection_reasons
            or any(
                fold.train_expectancy_r <= 0
                or fold.validation_expectancy_r <= 0
                or fold.test_expectancy_r <= 0
                for fold in validation_result.folds
            )
        ):
            raise StrategyLifecycleError("walk-forward evidence is incomplete or contains a non-positive fold")
        if validation_result.adjusted_q_value is None or validation_result.adjusted_q_value > validation_report.false_discovery_rate:
            raise StrategyLifecycleError("strategy does not meet the report's multiple-testing threshold")
        definition = registry.definitions.get(strategy_id)
        if definition is None:
            raise StrategyLifecycleError("strategy implementation must be registered before paper approval")
        if not isinstance(operator_approval_id, str) or not operator_approval_id.strip():
            raise StrategyLifecycleError("explicit operator approval reference is required")
        if isinstance(approved_at_ms, bool) or not isinstance(approved_at_ms, int) or approved_at_ms <= 0:
            raise StrategyLifecycleError("approved_at_ms must be a positive integer")
        event_id = "lifecycle:" + hashlib.sha256(
            f"{strategy_id}|{definition.version}|{validation_report.report_id}|{operator_approval_id}".encode("utf-8")
        ).hexdigest()[:32]
        payload = {
            "strategy_id": strategy_id,
            "strategy_version": definition.version,
            "status": "PAPER_APPROVED",
            "operator_approval_id": operator_approval_id.strip(),
            "evidence_report_id": validation_report.report_id,
            "validation_status": validation_result.status,
            "adjusted_q_value": validation_result.adjusted_q_value,
            "test_expectancy_r": validation_result.test_expectancy_r,
            "approved_at_ms": approved_at_ms,
            "paper_only": True,
            "live_trading_approved": False,
            "model_version": LIFECYCLE_MODEL_VERSION,
        }
        try:
            self.journal.append(JournalAppend(
                event_id=event_id,
                event_type="STRATEGY_LIFECYCLE",
                occurred_at_ms=approved_at_ms,
                payload=payload,
            ))
        except Exception as exc:
            raise StrategyLifecycleError("paper promotion could not be durably journaled") from exc
        record = StrategyLifecycleRecord(
            strategy_id=strategy_id,
            strategy_version=definition.version,
            status="PAPER_APPROVED",
            operator_approval_id=operator_approval_id.strip(),
            evidence_report_id=validation_report.report_id,
            event_id=event_id,
            reason="Walk-forward eligible and explicitly approved by operator for paper use only",
        )
        self._records[strategy_id] = record
        return record

    def retire(
        self,
        strategy_id: str,
        registry: StrategyRegistry,
        *,
        operator_approval_id: str,
        reason: str,
        retired_at_ms: int,
    ) -> StrategyLifecycleRecord:
        if not isinstance(registry, StrategyRegistry) or strategy_id not in registry.definitions:
            raise StrategyLifecycleError("cannot retire an unknown strategy")
        if not isinstance(operator_approval_id, str) or not operator_approval_id.strip():
            raise StrategyLifecycleError("explicit operator approval reference is required")
        if not isinstance(reason, str) or not reason.strip():
            raise StrategyLifecycleError("retirement reason is required")
        if isinstance(retired_at_ms, bool) or not isinstance(retired_at_ms, int) or retired_at_ms <= 0:
            raise StrategyLifecycleError("retired_at_ms must be a positive integer")
        definition = registry.definitions[strategy_id]
        event_id = "lifecycle:" + hashlib.sha256(
            f"{strategy_id}|{definition.version}|RETIRED|{operator_approval_id}|{retired_at_ms}".encode("utf-8")
        ).hexdigest()[:32]
        payload = {
            "strategy_id": strategy_id,
            "strategy_version": definition.version,
            "status": "RETIRED",
            "operator_approval_id": operator_approval_id.strip(),
            "reason": reason.strip(),
            "retired_at_ms": retired_at_ms,
            "paper_only": True,
            "live_trading_approved": False,
            "model_version": LIFECYCLE_MODEL_VERSION,
        }
        try:
            self.journal.append(JournalAppend(
                event_id=event_id,
                event_type="STRATEGY_LIFECYCLE",
                occurred_at_ms=retired_at_ms,
                payload=payload,
            ))
        except Exception as exc:
            raise StrategyLifecycleError("strategy retirement could not be durably journaled") from exc
        record = StrategyLifecycleRecord(
            strategy_id=strategy_id,
            strategy_version=definition.version,
            status="RETIRED",
            operator_approval_id=operator_approval_id.strip(),
            evidence_report_id=None,
            event_id=event_id,
            reason=reason.strip(),
        )
        self._records[strategy_id] = record
        return record
