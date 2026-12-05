"""Tests for explicit, fail-closed candidate-to-paper-engine handoff."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import threading
import tempfile
import unittest
from unittest.mock import patch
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

    def test_pending_request_blocks_new_candidates_until_operator_resolves_unknown_outcome(self):
        self.journal.append(JournalAppend(
            "paper-request:orphan-engine-event", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": "orphan-engine-event",
                "candidate_id": "old-candidate",
                "position_id": "orphan-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "stop_price": "100",
                "requested_notional": "20",
            },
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
        self.assertEqual(reconciled[0]["status"], "OPERATOR_DECISION_REQUIRED")
        self.assertTrue(executor.reconciliation_required)
        self.assertEqual(
            len(self.journal.unresolved_paper_execution_requests()), 1
        )
        self.assertTrue(self.journal.verify_integrity())

    def test_executor_refreshes_pending_requests_created_after_initialization(self):
        executor = PaperCandidateExecutor(self.journal)
        self.journal.append(JournalAppend(
            "paper-request:external-request", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": "external-request",
                "candidate_id": "external-candidate",
                "position_id": "external-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "stop_price": "100",
                "requested_notional": "20",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        blocked = executor.execute_selected(
            self.pipeline_result, self.candidate_id, self.engine,
            event_id="must-not-run", position_id="must-not-run-position",
            allow_unvalidated_paper=True,
        )
        self.assertFalse(blocked.accepted)
        self.assertEqual(blocked.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertTrue(executor.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 0)

    def test_concurrent_executors_reserve_one_request_and_reconciler_never_finalizes_inflight_work(self):
        executors = (self.executor, PaperCandidateExecutor(self.journal))
        reserve_barrier = threading.Barrier(2)
        engine_entered = threading.Event()
        release_engine = threading.Event()
        original_reserve = self.journal.reserve_paper_execution_request
        original_open = self.engine.open_position

        def synchronized_reserve(item):
            reserve_barrier.wait(timeout=5)
            return original_reserve(item)

        def paused_open(**kwargs):
            engine_entered.set()
            if not release_engine.wait(timeout=5):
                raise TimeoutError("test did not release the in-flight paper engine")
            return original_open(**kwargs)

        args = (
            dict(event_id="parallel-handoff-a", position_id="parallel-position-a"),
            dict(event_id="parallel-handoff-b", position_id="parallel-position-b"),
        )
        try:
            with patch.object(self.journal, "reserve_paper_execution_request", side_effect=synchronized_reserve), \
                 patch.object(self.engine, "open_position", side_effect=paused_open):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [
                        pool.submit(
                            executors[index].execute_selected,
                            self.pipeline_result, self.candidate_id, self.engine,
                            **args[index], allow_unvalidated_paper=True,
                        )
                        for index in range(2)
                    ]
                    self.assertTrue(engine_entered.wait(timeout=5))
                    done, pending = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                    self.assertEqual(len(done), 1)
                    in_flight = executors[0] if not futures[0].done() else executors[1]
                    unresolved = in_flight.reconcile_pending(self.engine)
                    self.assertEqual(unresolved[0]["status"], "OPERATOR_DECISION_REQUIRED")
                    self.assertTrue(in_flight.reconciliation_required)
                    release_engine.set()
                    results = [future.result(timeout=5) for future in futures]
        finally:
            release_engine.set()
        self.assertEqual(sum(result.accepted for result in results), 1)
        self.assertEqual(
            sum(result.reason == "JOURNAL_RECONCILIATION_REQUIRED" for result in results), 1
        )
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)
        self.assertFalse(self.executor.reconciliation_required)
        self.assertTrue(self.journal.verify_integrity())

    def test_reconcile_recovers_ledger_open_after_result_journal_failure(self):
        original_append_batch = self.journal.append_batch

        def fail_result_batch(items):
            entries = tuple(items)
            if any(item.event_type == "PAPER_EXECUTION_RESULT" for item in entries):
                raise RuntimeError("simulated result journal outage")
            return original_append_batch(entries)

        with patch.object(self.journal, "append_batch", side_effect=fail_result_batch):
            first = self.executor.execute_selected(
                self.pipeline_result, self.candidate_id, self.engine,
                event_id="result-write-failure", position_id="result-write-position",
                requested_notional="20", allow_unvalidated_paper=True,
            )
        self.assertTrue(first.accepted)
        self.assertEqual(first.reason, "JOURNAL_RECONCILIATION_REQUIRED")
        self.assertTrue(self.executor.reconciliation_required)
        recovered = self.executor.reconcile_pending(self.engine)
        self.assertEqual(recovered[0]["status"], "LEDGER_EVENT_FOUND")
        self.assertEqual(recovered[0]["reason"], "RECOVERED_FROM_LEDGER")
        self.assertFalse(self.executor.reconciliation_required)
        self.assertEqual(self.ledger.snapshot({"BTCUSDT": "115"})["open_position_count"], 1)
        self.assertTrue(self.journal.verify_integrity())

    def test_reconcile_rejects_ledger_event_that_does_not_match_request(self):
        self.journal.append(JournalAppend(
            "paper-request:mismatched-event", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": "mismatched-event",
                "candidate_id": "candidate-x",
                "position_id": "requested-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "stop_price": "100",
                "requested_notional": "20",
            },
            int(self.cycle.created_at.timestamp() * 1000),
        ))
        self.ledger.record_position_open(
            event_id="mismatched-event",
            position_id="different-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="115",
            entry_fee="0",
            stop_price="100",
            occurred_at=self.cycle.created_at.isoformat(),
            requested_notional="20",
        )
        executor = PaperCandidateExecutor(self.journal)
        with self.assertRaises(PaperHandoffError):
            executor.reconcile_pending(self.engine)
        self.assertTrue(executor.reconciliation_required)
        self.assertTrue(self.journal.verify_integrity())


if __name__ == "__main__":
    unittest.main()
