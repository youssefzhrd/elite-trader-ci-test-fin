"""Tests for explicit, fail-closed candidate-to-paper-engine handoff."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator
from elite_trader_v10.handoff import PaperCandidateExecutor, PaperHandoffError, PaperHandoffJournalError
from elite_trader_v10.journal import DecisionJournal, JournalAppend
from elite_trader_v10.lifecycle import StrategyLifecycleManager
from elite_trader_v10.strategies import StrategyEvaluator, StrategyRegistry
from elite_trader_v10.validation import StrategyValidationReport, StrategyValidationResult, WalkForwardFold
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.pipeline import DecisionPipeline
from elite_trader_v10.risk import RiskConfig, RiskGovernor
from tests_v10_intelligence import make_cycle


class PaperCandidateExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = DecisionJournal(self.root / "journal.sqlite3")
        self.ledger = AccountingLedger(self.root / "ledger.sqlite3", "handoff-account", "100")
        self.engine = PaperTradingEngine(
            self.ledger,
            RiskGovernor(RiskConfig(
                initial_balance="100",
                risk_per_trade_pct="0.01",
                max_portfolio_stop_risk_pct="0.05",
                max_daily_loss_pct="0.50",
                emergency_drawdown_pct="0.50",
            )),
            PaperExecutionSimulator(ExecutionConfig(
                max_spread_bps="30",
                max_slippage_bps="50",
                max_book_age_ms=1000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
            )),
        )
        cycle, item = make_cycle("BTCUSDT", kind="bull")
        book = OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=(("114.9", "20"),),
            asks=(("115.1", "20"),),
            mark_price="115",
            captured_at=cycle.created_at,
            mark_price_at=cycle.created_at,
        )
        item = replace(item, order_book=book)
        self.cycle = replace(cycle, results=MappingProxyType({"BTCUSDT": item}))
        self.pipeline_result = DecisionPipeline(journal=self.journal).run(self.cycle)
        self.executor = PaperCandidateExecutor(self.journal)
        selected = [
            x for x in self.pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        ]
        self.assertTrue(selected)
        self.candidate_id = selected[0].candidate_id

    def tearDown(self):
        try:
            self.journal.close()
        except Exception:
            pass
        self.ledger.close()
        self.temp.cleanup()

    def test_unvalidated_candidate_requires_explicit_paper_research_opt_in(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="blocked-unvalidated", position_id="blocked-position",
            requested_notional="20",
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STRATEGY_NOT_VALIDATED")
        self.assertIsNone(result.engine_result)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_selected_candidate_passes_through_independent_paper_engine_risk_gate(self):
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="paper-open-1", position_id="paper-position-1",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.journal_status, "COMPLETE")
        self.assertIsNotNone(result.engine_result.risk_decision)
        self.assertTrue(result.engine_result.risk_decision.approved)
        snapshot = self.ledger.snapshot({"BTCUSDT": "115"})
        self.assertEqual(snapshot["open_position_count"], 1)
        self.assertTrue(self.ledger.verify_integrity())
        event_types = [x.event_type for x in self.journal.read()]
        self.assertIn("PAPER_EXECUTION_REQUEST", event_types)
        self.assertIn("RISK_DECISION", event_types)
        self.assertIn("PAPER_EXECUTION_RESULT", event_types)

    def test_retired_strategy_cannot_use_a_stale_selected_candidate(self):
        selected_record = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.candidate_id == self.candidate_id
        )
        evaluation = next(
            x for x in self.pipeline_result.evaluations
            if x.evaluation_id == selected_record.evaluation_id
        )
        manager = StrategyLifecycleManager(self.journal)
        manager.retire(
            evaluation.strategy_id, StrategyRegistry(),
            operator_approval_id="retire-stale-signal",
            reason="Strategy retired after validation review",
            retired_at_ms=int(self.cycle.created_at.timestamp() * 1000) + 1,
        )
        executor = PaperCandidateExecutor(self.journal, lifecycle_manager=manager)
        result = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="stale-retired-candidate", position_id="stale-retired-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "STRATEGY_RETIRED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_operator_paper_approval_allows_default_paper_handoff(self):
        manager = StrategyLifecycleManager(self.journal)
        registry = StrategyRegistry()
        folds = (
            WalkForwardFold(1, 18, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(2, 30, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(3, 42, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
        )
        validation = StrategyValidationResult(
            strategy_id="trend_following", strategy_family="trend",
            symbol="BTCUSDT", timeframe="5m", regime="BULL_TREND",
            sample_count=54, out_of_sample_count=18, folds=folds,
            train_expectancy_r=Decimal("0.5"), validation_expectancy_r=Decimal("0.4"),
            test_expectancy_r=Decimal("0.3"), test_win_rate=Decimal("0.75"),
            test_profit_factor=Decimal("2"), test_max_drawdown_r=Decimal("0.5"),
            raw_p_value=Decimal("0.01"), adjusted_q_value=Decimal("0.02"),
            status="ELIGIBLE_FOR_OPERATOR_REVIEW", rejection_reasons=(),
        )
        report = StrategyValidationReport(
            report_id="approved-validation-report", model_version="test",
            tested_group_count=1, eligible_for_review_count=1, results=(validation,),
            false_discovery_rate=Decimal("0.05"), min_train_count=18,
            min_validation_count=6, min_test_count=6, walk_forward_folds=3,
        )
        manager.promote_for_paper(
            "trend_following", report, validation, registry,
            operator_approval_id="paper-approval-ticket",
            approved_at_ms=int(self.cycle.created_at.timestamp() * 1000) + 1,
        )
        approved_cycle = replace(self.cycle, cycle_id="paper-approved-cycle")
        pipeline_result = DecisionPipeline(
            journal=self.journal,
            strategy_evaluator=StrategyEvaluator(registry=registry, lifecycle_manager=manager),
        ).run(approved_cycle)
        candidate = next(
            x for x in pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        )
        result = PaperCandidateExecutor(
            self.journal, lifecycle_manager=manager
        ).execute_selected(
            pipeline_result, candidate.candidate_id, self.engine,
            event_id="paper-approved-handoff", position_id="paper-approved-position",
            requested_notional="20",
        )
        self.assertTrue(result.accepted, result.reason)
        self.assertEqual(result.journal_status, "COMPLETE")

    def test_paper_approved_label_without_lifecycle_record_is_rejected(self):
        selected = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.candidate_id == self.candidate_id
        )
        evaluations = tuple(
            replace(item, validation_status="PAPER_APPROVED")
            if item.evaluation_id == selected.evaluation_id else item
            for item in self.pipeline_result.evaluations
        )
        forged = replace(self.pipeline_result, evaluations=evaluations)
        result = PaperCandidateExecutor(self.journal).execute_selected(
            forged, self.candidate_id, self.engine,
            event_id="forged-paper-approval", position_id="forged-paper-position",
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PAPER_APPROVAL_NOT_CURRENT")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_candidate_must_be_selected_by_ranker(self):
        result = self.executor.execute_selected(
            self.pipeline_result, "not-a-selected-id", self.engine,
            event_id="not-selected", position_id="not-selected-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "CANDIDATE_NOT_SELECTED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_journal_request_failure_prevents_engine_call(self):
        self.journal.close()
        with self.assertRaises(PaperHandoffJournalError):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="journal-down", position_id="journal-down-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_successful_retry_does_not_duplicate_position(self):
        first = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="idempotent-open", position_id="idempotent-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(first.accepted, first.reason)
        ledger_event_count = len(self.ledger.events())
        second = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="idempotent-open", position_id="idempotent-position",
            requested_notional="20", allow_unvalidated_paper=True,
        )
        self.assertTrue(second.accepted)
        self.assertEqual(second.journal_status, "ALREADY_JOURNALED")
        self.assertEqual(len(self.ledger.events()), ledger_event_count)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

    def test_malformed_request_identity_fails_closed_during_executor_startup(self):
        self.journal.append(JournalAppend(
            "paper-request:wrong-id", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": "different-engine-id", "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "bad-request"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        with self.assertRaisesRegex(PaperHandoffError, "invalid engine event identity"):
            PaperCandidateExecutor(self.journal)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_pending_handoff_cannot_reconcile_against_different_journal_instance(self):
        foreign_journal = DecisionJournal(self.root / "foreign-journal.sqlite3")
        self.addCleanup(foreign_journal.close)
        self.assertNotEqual(foreign_journal.journal_instance_id, self.journal.journal_instance_id)
        event_id = "foreign-journal-instance"
        foreign_journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account",
                "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "foreign-candidate",
                "position_id": "foreign-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
        ))
        executor = PaperCandidateExecutor(foreign_journal)
        with self.assertRaisesRegex(PaperHandoffError, "different decision journal identity"):
            executor.reconcile_pending(self.engine)
        self.assertTrue(executor.reconciliation_required)
        self.assertNotIn(
            f"paper-result:{event_id}",
            [event.event_id for event in foreign_journal.read()],
        )

    def test_completed_result_from_different_journal_instance_blocks_new_execution(self):
        foreign_journal = DecisionJournal(self.root / "foreign-terminal-journal.sqlite3")
        self.addCleanup(foreign_journal.close)
        self.assertNotEqual(foreign_journal.journal_instance_id, self.journal.journal_instance_id)
        event_id = "foreign-terminal-journal-instance"
        foreign_journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account",
                "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "foreign-terminal-candidate",
                "position_id": "foreign-terminal-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
        ))
        foreign_journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": event_id,
                "candidate_id": "foreign-terminal-candidate",
                "position_id": "foreign-terminal-position",
                "accepted": False,
                "reason": "REJECTED",
            },
        ))
        executor = PaperCandidateExecutor(foreign_journal)
        with self.assertRaisesRegex(PaperHandoffJournalError, "different decision journal identity"):
            executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="new-after-foreign-terminal-result",
                position_id="new-after-foreign-terminal-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
    def test_pending_handoff_cannot_reconcile_against_different_account(self):
        event_id = "wrong-account-handoff"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id, "account_id": "another-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "foreign-candidate", "position_id": "foreign-position",
                "symbol": "BTCUSDT", "side": "LONG",
            },
        ))
        self.ledger.record_position_open(
            event_id=event_id, position_id="foreign-position", symbol="BTCUSDT",
            side="LONG", qty="0.1", entry_price="115", entry_fee="0", stop_price="100",
            occurred_at=self.cycle.created_at.isoformat(),
        )
        executor = PaperCandidateExecutor(self.journal)
        with self.assertRaisesRegex(PaperHandoffError, "different accounting account identity"):
            executor.reconcile_pending(self.engine)
        self.assertTrue(executor.reconciliation_required)
        self.assertNotIn(
            f"paper-result:{event_id}",
            [event.event_id for event in self.journal.read()],
        )

    def test_completed_result_from_different_account_blocks_new_execution(self):
        event_id = "wrong-account-completed-result"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id, "account_id": "another-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "foreign-candidate", "position_id": "foreign-position",
                "symbol": "BTCUSDT", "side": "LONG",
            },
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": event_id, "candidate_id": "foreign-candidate",
                "position_id": "foreign-position", "accepted": False, "reason": "REJECTED",
            },
        ))
        executor = PaperCandidateExecutor(self.journal)
        with self.assertRaisesRegex(PaperHandoffJournalError, "different accounting account identity"):
            executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="new-after-account-mismatch", position_id="new-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
    def test_unrelated_accepted_result_without_ledger_blocks_new_execution(self):
        event_id = "unrelated-accepted-without-ledger"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "old-candidate", "position_id": "old-position", "symbol": "BTCUSDT", "side": "LONG"},
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "old-candidate", "position_id": "old-position", "accepted": True, "reason": "OPENED"},
        ))
        executor = PaperCandidateExecutor(self.journal)
        with self.assertRaisesRegex(PaperHandoffJournalError, "accepted journal result has no matching accounting ledger event"):
            executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="new-candidate-after-corruption", position_id="new-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_unrelated_rejected_result_conflicting_with_ledger_blocks_new_execution(self):
        event_id = "unrelated-rejected-with-ledger"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "old-candidate", "position_id": "old-position", "symbol": "BTCUSDT", "side": "LONG"},
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "old-candidate", "position_id": "old-position", "accepted": False, "reason": "REJECTED"},
        ))
        self.ledger.record_position_open(
            event_id=event_id, position_id="old-position", symbol="BTCUSDT",
            side="LONG", qty="0.1", entry_price="115", entry_fee="0", stop_price="100",
            occurred_at=self.cycle.created_at.isoformat(),
        )
        executor = PaperCandidateExecutor(self.journal)
        with self.assertRaisesRegex(PaperHandoffJournalError, "rejected journal result conflicts with an accounting ledger event"):
            executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="new-candidate-after-conflict", position_id="new-position",
                allow_unvalidated_paper=True,
            )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)
    def test_result_with_non_boolean_outcome_fails_closed(self):
        event_id = "non-boolean-result-outcome"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "candidate-a", "position_id": "position-a", "symbol": "BTCUSDT", "side": "LONG"},
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "candidate-a", "position_id": "position-a", "accepted": "true", "reason": "OK"},
        ))
        with self.assertRaisesRegex(PaperHandoffError, "boolean outcome"):
            PaperCandidateExecutor(self.journal)

    def test_result_position_identity_must_match_request(self):
        event_id = "result-position-mismatch"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "candidate-a", "position_id": "position-a", "symbol": "BTCUSDT", "side": "LONG"},
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "candidate-a", "position_id": "position-b", "accepted": False, "reason": "REJECTED"},
        ))
        with self.assertRaisesRegex(PaperHandoffError, "position identity"):
            PaperCandidateExecutor(self.journal)

    def test_request_requires_complete_execution_identity(self):
        event_id = "incomplete-request-identity"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "candidate-a", "position_id": "position-a", "side": "LONG"},
        ))
        with self.assertRaisesRegex(PaperHandoffError, "symbol identity"):
            PaperCandidateExecutor(self.journal)
    def test_mismatched_result_engine_identity_fails_closed(self):
        event_id = "result-identity-mismatch"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "identity-candidate",
                "position_id": "identity-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": "different-engine-event",
                "candidate_id": "identity-candidate",
                "accepted": False,
                "reason": "NO_LEDGER_EVENT",
            },
            int(self.cycle.created_at.timestamp() * 1000) + 1,
        ))
        with self.assertRaisesRegex(PaperHandoffError, "invalid engine event identity"):
            PaperCandidateExecutor(self.journal)

    def test_result_for_different_candidate_fails_closed(self):
        event_id = "result-candidate-mismatch"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "original-candidate",
                "position_id": "identity-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "different-candidate",
                "accepted": False,
                "reason": "NO_LEDGER_EVENT",
            },
            int(self.cycle.created_at.timestamp() * 1000) + 1,
        ))
        with self.assertRaisesRegex(PaperHandoffError, "request candidate identity"):
            PaperCandidateExecutor(self.journal)

    def test_atomic_reservation_blocks_request_added_after_preflight_scan(self):
        other_journal = DecisionJournal(self.root / "journal.sqlite3")
        self.addCleanup(other_journal.close)
        original_append_guarded = self.journal.append_batch_guarded
        injected = []

        def append_after_external_request(items, guard=None):
            if not injected:
                injected.append(True)
                event_id = "raced-external-request"
                other_journal.append(JournalAppend(
                    f"paper-request:{event_id}",
                    "PAPER_EXECUTION_REQUEST",
                    {
                        "engine_event_id": event_id,
                        "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                        "candidate_id": "external-candidate",
                        "position_id": "external-position",
                        "symbol": "BTCUSDT",
                        "side": "LONG",
                    },
                    int(self.cycle.created_at.timestamp() * 1000),
                ))
            return original_append_guarded(items, guard=guard)

        self.journal.append_batch_guarded = append_after_external_request
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="must-not-start", position_id="must-not-start-position",
            allow_unvalidated_paper=True,
        )

        self.assertEqual(injected, [True])
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
        event_ids = [event.event_id for event in self.journal.read()]
        self.assertIn("paper-request:raced-external-request", event_ids)
        self.assertNotIn("paper-request:must-not-start", event_ids)
    def test_existing_executor_refreshes_external_pending_requests(self):
        event_id = "external-pending-event"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": event_id, "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "other-process", "position_id": "other-position", "symbol": "BTCUSDT", "side": "LONG"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))

        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="must-wait", position_id="must-wait-position",
            allow_unvalidated_paper=True,
        )

        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertTrue(self.executor.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_recovered_open_is_reported_as_accepted_on_idempotent_retry(self):
        event_id = "recovered-open-event"
        position_id = "recovered-open-position"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": self.candidate_id,
                "position_id": position_id,
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.ledger.record_position_open(
            event_id=event_id,
            position_id=position_id,
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
        )
        executor = PaperCandidateExecutor(self.journal)
        reconciled = executor.reconcile_pending(self.engine)

        self.assertEqual(reconciled[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertTrue(reconciled[0]["accepted"])
        self.assertFalse(executor.reconciliation_required)

        retry = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id=event_id, position_id=position_id,
            allow_unvalidated_paper=True,
        )
        self.assertTrue(retry.accepted)
        self.assertEqual(retry.journal_status, "ALREADY_JOURNALED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

    def test_retry_with_same_event_and_candidate_but_different_position_is_rejected(self):
        first = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="retry-position-identity", position_id="original-position",
            allow_unvalidated_paper=True,
        )
        self.assertTrue(first.accepted)
        with self.assertRaisesRegex(PaperHandoffJournalError, "different candidate or position identity"):
            self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="retry-position-identity", position_id="different-position",
                allow_unvalidated_paper=True,
            )

    def test_accepted_journal_result_without_ledger_event_is_not_reported_as_success(self):
        first = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="retry-missing-ledger", position_id="retry-missing-ledger-position",
            allow_unvalidated_paper=True,
        )
        self.assertTrue(first.accepted)
        original_get_event = self.ledger.get_event
        self.ledger.get_event = lambda event_id: None
        try:
            with self.assertRaisesRegex(PaperHandoffJournalError, "no matching accounting ledger event"):
                self.executor.execute_selected(
                    self.pipeline_result, self.candidate_id, self.engine,
                    event_id="retry-missing-ledger", position_id="retry-missing-ledger-position",
                    allow_unvalidated_paper=True,
                )
        finally:
            self.ledger.get_event = original_get_event
    def test_ledger_event_id_collision_does_not_clear_handoff(self):
        self.ledger.record_position_open(
            event_id="preexisting-event-collision",
            position_id="different-position",
            symbol="BTCUSDT", side="LONG", qty="0.1",
            entry_price="115", entry_fee="0", stop_price="100",
            occurred_at=self.cycle.created_at.isoformat(),
        )
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="preexisting-event-collision",
            position_id="requested-position", allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PAPER_ENGINE_LEDGER_IDENTITY_CONFLICT")
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(result.journal_status, "RECONCILIATION_REQUIRED")
        event_ids = [event.event_id for event in self.journal.read()]
        self.assertIn("paper-request:preexisting-event-collision", event_ids)
        self.assertNotIn("paper-result:preexisting-event-collision", event_ids)
        self.assertTrue(self.executor.reconciliation_required)
    def test_exception_after_ledger_commit_is_reconciled_as_accepted(self):
        original_open = self.engine.open_position

        def commit_then_raise(**kwargs):
            result = original_open(**kwargs)
            self.assertTrue(result.accepted)
            raise RuntimeError("simulated crash after ledger commit")

        self.engine.open_position = commit_then_raise
        result = self.executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="commit-then-raise", position_id="commit-then-raise-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "PAPER_ENGINE_OUTCOME_INDETERMINATE")
        self.assertTrue(result.reconciliation_required)
        self.assertEqual(result.journal_status, "RECONCILIATION_REQUIRED")
        event_ids = [event.event_id for event in self.journal.read()]
        self.assertIn("paper-request:commit-then-raise", event_ids)
        self.assertNotIn("paper-result:commit-then-raise", event_ids)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)

        self.engine.open_position = original_open
        reconciled = self.executor.reconcile_pending(self.engine)
        self.assertEqual(reconciled[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertTrue(reconciled[0]["accepted"])
        self.assertFalse(self.executor.reconciliation_required)
        results = [event for event in self.journal.read() if event.event_id == "paper-result:commit-then-raise"]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].payload["accepted"])
    def test_reconciliation_status_refreshes_external_pending_request(self):
        self.assertFalse(self.executor.reconciliation_required)
        event_id = "external-status-refresh"
        other_journal = DecisionJournal(self.root / "journal.sqlite3")
        self.addCleanup(other_journal.close)
        other_journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "external-candidate",
                "position_id": "external-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.assertTrue(self.executor.reconciliation_required)
    def test_reconciliation_refreshes_result_written_by_another_executor(self):
        event_id = "externally-resolved-event"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "external-candidate",
                "position_id": "external-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        executor = PaperCandidateExecutor(self.journal)
        self.assertTrue(executor.reconciliation_required)

        other_journal = DecisionJournal(self.root / "journal.sqlite3")
        self.addCleanup(other_journal.close)
        other_journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "external-candidate",
                "position_id": "external-position",
                "accepted": False,
                "reason": "NO_LEDGER_EVENT",
                "status": "NO_LEDGER_EVENT",
            },
        ))

        self.assertEqual(executor.reconcile_pending(self.engine), ())
        self.assertFalse(executor.reconciliation_required)
        self.assertTrue(self.journal.verify_integrity())

    def test_reconciliation_rejects_ledger_event_id_collision(self):
        event_id = "cross-store-event-collision"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "expected-candidate",
                "position_id": "expected-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.ledger.record_position_open(
            event_id=event_id,
            position_id="different-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
        )
        executor = PaperCandidateExecutor(self.journal)
        self.assertTrue(executor.reconciliation_required)

        with self.assertRaisesRegex(PaperHandoffError, "position_id"):
            executor.reconcile_pending(self.engine)

        self.assertTrue(executor.reconciliation_required)
        self.assertNotIn(
            f"paper-result:{event_id}",
            [event.event_id for event in self.journal.read()],
        )
        self.assertTrue(self.journal.verify_integrity())
        self.assertTrue(self.ledger.verify_integrity())

    def test_pending_request_blocks_new_candidates_until_reconciled(self):
        self.journal.append(JournalAppend(
            "paper-request:orphan-engine-event", "PAPER_EXECUTION_REQUEST",
            {"engine_event_id": "orphan-engine-event", "account_id": "handoff-account", "journal_instance_id": self.journal.journal_instance_id, "candidate_id": "old-candidate", "position_id": "old-position", "symbol": "BTCUSDT", "side": "LONG"},
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        executor = PaperCandidateExecutor(self.journal)
        self.assertTrue(executor.reconciliation_required)
        blocked = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="new-event", position_id="new-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(blocked.accepted)
        self.assertEqual(blocked.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        reconciled = executor.reconcile_pending(self.engine)
        self.assertEqual(reconciled[0]["status"], "RECONCILIATION_INDETERMINATE")
        self.assertTrue(reconciled[0]["requires_operator_resolution"])
        self.assertTrue(executor.reconciliation_required)
        event_ids = [event.event_id for event in self.journal.read()]
        self.assertNotIn("paper-result:orphan-engine-event", event_ids)
        blocked_again = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="still-blocked", position_id="still-blocked-position",
            allow_unvalidated_paper=True,
        )
        self.assertEqual(blocked_again.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)
        self.assertTrue(self.journal.verify_integrity())


if __name__ == "__main__":
    unittest.main()
