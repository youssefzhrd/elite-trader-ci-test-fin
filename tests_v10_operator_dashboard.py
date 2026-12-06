"""Tests for the read-only operator dashboard data contract."""
from datetime import datetime, timezone
import tempfile
import unittest
from pathlib import Path

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.journal import DecisionJournal, JournalAppend
from elite_trader_v10.lifecycle import StrategyLifecycleManager
from elite_trader_v10.operator_dashboard import OperatorDashboardBuilder
from elite_trader_v10.pipeline import DecisionPipeline
from elite_trader_v10.strategies import StrategyEvaluator, StrategyRegistry
from tests_v10_intelligence import make_cycle


class OperatorDashboardBuilderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ledger = AccountingLedger(self.root / "ledger.sqlite3", "dashboard-account", "100")
        self.journal = DecisionJournal(self.root / "journal.sqlite3")
        self.cycle, _ = make_cycle("BTCUSDT", kind="bull")
        self.pipeline_result = DecisionPipeline(journal=self.journal).run(self.cycle)

    def tearDown(self):
        self.journal.close()
        self.ledger.close()
        self.temp.cleanup()

    def test_snapshot_contains_account_market_strategy_candidate_and_health_views(self):
        executor = PaperCandidateExecutor(self.journal)
        builder = OperatorDashboardBuilder(
            self.ledger, self.journal, candidate_executor=executor
        )
        snapshot = builder.build(
            pipeline_result=self.pipeline_result,
            market_data_health={"status": "HEALTHY", "source": "public_market_data"},
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000000,
        )
        self.assertEqual(snapshot.account_id, "dashboard-account")
        self.assertEqual(snapshot.equity, "100")
        self.assertEqual(len(snapshot.markets), 1)
        self.assertEqual(snapshot.markets[0].regime, "BULL_TREND")
        self.assertTrue(snapshot.strategies)
        self.assertTrue(snapshot.candidates)
        self.assertTrue(any(x.can_submit_paper for x in snapshot.candidates))
        self.assertTrue(snapshot.health.paper_only)
        self.assertFalse(snapshot.health.live_trading_enabled)
        self.assertTrue(snapshot.health.ledger_integrity)
        self.assertTrue(snapshot.health.journal_integrity)
        self.assertTrue(snapshot.health.accounting_complete)
        self.assertTrue(snapshot.health.paper_execution_enabled)

    def test_unvalidated_candidates_are_not_enabled_without_explicit_dashboard_opt_in(self):
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal,
            candidate_executor=PaperCandidateExecutor(self.journal),
        ).build(
            pipeline_result=self.pipeline_result,
            generated_at_ms=1800000000001,
        )
        self.assertFalse(any(x.can_submit_paper for x in snapshot.candidates))

    def test_missing_open_position_marks_disable_equity_and_paper_handoff(self):
        self.ledger.record_position_open(
            event_id="dashboard-open-event",
            position_id="dashboard-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at="2026-12-05T00:00:00+00:00",
        )
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal,
            candidate_executor=PaperCandidateExecutor(self.journal),
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000002,
        )
        self.assertIsNone(snapshot.equity)
        self.assertFalse(snapshot.health.accounting_complete)
        self.assertEqual(snapshot.health.missing_mark_symbols, ("BTCUSDT",))
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(x.can_submit_paper for x in snapshot.candidates))

    def test_marked_open_positions_are_visible_with_unrealized_and_stop_risk(self):
        self.ledger.record_position_open(
            event_id="dashboard-open-event-2",
            position_id="dashboard-position-2",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0.01",
            stop_price="98",
            occurred_at="2026-12-05T00:00:00+00:00",
        )
        snapshot = OperatorDashboardBuilder(self.ledger, self.journal).build(
            mark_prices={"BTCUSDT": "101"},
            generated_at_ms=1800000000003,
        )
        self.assertEqual(snapshot.open_position_count, 1)
        self.assertEqual(snapshot.positions[0].symbol, "BTCUSDT")
        self.assertEqual(snapshot.positions[0].mark_price, "101")
        self.assertIsNotNone(snapshot.positions[0].unrealized_net_pnl)
        self.assertIsNotNone(snapshot.positions[0].stop_risk_usdt)
        self.assertTrue(snapshot.health.accounting_complete)

    def test_dashboard_snapshot_keeps_ledger_projection_and_head_in_one_read_view(self):
        other_ledger = AccountingLedger(self.root / "ledger.sqlite3", "dashboard-account", "100")
        self.addCleanup(other_ledger.close)
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        original_snapshot = self.ledger.snapshot
        injected = []

        def snapshot_then_commit_writer(mark_prices=None):
            result = original_snapshot(mark_prices)
            if not injected:
                injected.append(True)
                other_ledger.record_position_open(
                    event_id="dashboard-concurrent-open",
                    position_id="dashboard-concurrent-position",
                    symbol="BTCUSDT", side="LONG", qty="0.1",
                    entry_price="100", entry_fee="0", stop_price="98",
                    occurred_at="2026-12-06T00:00:00+00:00",
                )
            return result

        self.ledger.snapshot = snapshot_then_commit_writer
        first = builder.build(
            mark_prices={"BTCUSDT": "101"},
            pipeline_result=self.pipeline_result,
            generated_at_ms=1800000000100,
        )
        self.ledger.snapshot = original_snapshot
        second = builder.build(
            mark_prices={"BTCUSDT": "101"},
            pipeline_result=self.pipeline_result,
            generated_at_ms=1800000000100,
        )
        self.assertEqual(injected, [True])
        self.assertEqual(first.open_position_count, 0)
        self.assertEqual(second.open_position_count, 1)
        self.assertNotEqual(first.snapshot_id, second.snapshot_id)

    def test_terminal_cross_store_conflict_disables_dashboard_paper_controls(self):
        event_id = "dashboard-terminal-cross-store-conflict"
        self.journal.append(JournalAppend(
            f"paper-request:{event_id}", "PAPER_EXECUTION_REQUEST",
            {
                "engine_event_id": event_id,
                "account_id": self.ledger.account_id,
                "journal_instance_id": self.journal.journal_instance_id,
                "candidate_id": "dashboard-conflict-candidate",
                "position_id": "dashboard-conflict-position",
                "symbol": "BTCUSDT",
                "side": "LONG",
            },
        ))
        self.journal.append(JournalAppend(
            f"paper-result:{event_id}", "PAPER_EXECUTION_RESULT",
            {
                "engine_event_id": event_id,
                "candidate_id": "dashboard-conflict-candidate",
                "position_id": "dashboard-conflict-position",
                "accepted": False,
                "reason": "REJECTED",
            },
        ))
        self.ledger.record_position_open(
            event_id=event_id,
            position_id="dashboard-conflict-position",
            symbol="BTCUSDT", side="LONG", qty="0.1",
            entry_price="100", entry_fee="0", stop_price="98",
            occurred_at="2026-12-06T00:00:00+00:00",
        )
        executor = PaperCandidateExecutor(self.journal)
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal, candidate_executor=executor
        ).build(
            mark_prices={"BTCUSDT": "101"},
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000101,
        )
        self.assertTrue(snapshot.health.ledger_integrity)
        self.assertTrue(snapshot.health.journal_integrity)
        self.assertTrue(snapshot.health.reconciliation_required)
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(item.can_submit_paper for item in snapshot.candidates))
    def test_retired_strategy_candidate_is_not_offered_for_paper_submission(self):
        selected = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        )
        evaluation = next(
            x for x in self.pipeline_result.evaluations
            if x.evaluation_id == selected.evaluation_id
        )
        manager = StrategyLifecycleManager(self.journal)
        manager.retire(
            evaluation.strategy_id, StrategyRegistry(),
            operator_approval_id="dashboard-retire-ticket",
            reason="Retired by operator",
            retired_at_ms=int(self.cycle.created_at.timestamp() * 1000) + 1,
        )
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal,
            lifecycle_manager=manager,
            candidate_executor=PaperCandidateExecutor(self.journal, lifecycle_manager=manager),
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000004,
        )
        candidate = next(x for x in snapshot.candidates if x.candidate_id == selected.candidate_id)
        self.assertFalse(candidate.can_submit_paper)
        self.assertEqual(
            next(x for x in snapshot.strategies if x.strategy_id == evaluation.strategy_id).lifecycle_status,
            "RETIRED",
        )

    def test_journal_integrity_failure_disables_paper_controls(self):
        def broken_integrity():
            raise RuntimeError("journal unavailable")
        self.journal.verify_integrity = broken_integrity
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal,
            candidate_executor=PaperCandidateExecutor(self.journal),
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000005,
        )
        self.assertFalse(snapshot.health.journal_integrity)
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(x.can_submit_paper for x in snapshot.candidates))

    def test_ledger_integrity_failure_does_not_mark_dashboard_healthy(self):
        def broken_integrity():
            raise RuntimeError("ledger unavailable")
        self.ledger.verify_integrity = broken_integrity
        executor = PaperCandidateExecutor(self.journal)
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal, candidate_executor=executor
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000102,
        )
        self.assertFalse(snapshot.health.ledger_integrity)
        self.assertTrue(snapshot.health.journal_integrity)
        self.assertFalse(snapshot.health.accounting_complete)
        self.assertTrue(snapshot.health.reconciliation_required)
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(item.can_submit_paper for item in snapshot.candidates))

    def test_reconciliation_status_read_failure_disables_dashboard_paper_controls(self):
        executor = PaperCandidateExecutor(self.journal)
        executor._find_pending_requests = lambda: (_ for _ in ()).throw(RuntimeError("journal read failed"))
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal, candidate_executor=executor
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000103,
        )
        self.assertTrue(snapshot.health.ledger_integrity)
        self.assertTrue(snapshot.health.journal_integrity)
        self.assertTrue(snapshot.health.reconciliation_required)
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(item.can_submit_paper for item in snapshot.candidates))
    def test_snapshot_is_deterministic_for_same_sources_and_timestamp(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        first = builder.build(pipeline_result=self.pipeline_result, generated_at_ms=1800000000006)
        second = builder.build(pipeline_result=self.pipeline_result, generated_at_ms=1800000000006)
        self.assertEqual(first.snapshot_id, second.snapshot_id)

    def test_dashboard_contract_exposes_no_credentials_or_direct_execution_methods(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        snapshot = builder.build(generated_at_ms=1800000000007)
        self.assertFalse(hasattr(snapshot, "api_key"))
        self.assertFalse(hasattr(snapshot, "secret"))
        self.assertFalse(hasattr(builder, "submit_order"))
        self.assertFalse(hasattr(builder, "execute_candidate"))


if __name__ == "__main__":
    unittest.main()
