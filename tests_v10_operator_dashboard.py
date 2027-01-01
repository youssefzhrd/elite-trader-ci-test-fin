"""Tests for the read-only operator dashboard data contract."""
from datetime import datetime, timezone
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import MappingProxyType

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.execution import OrderBookSnapshot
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
        self.cycle, item = make_cycle("BTCUSDT", kind="bull")
        book = OrderBookSnapshot(
            symbol="BTCUSDT",
            bids=(("114.9", "20"),),
            asks=(("115.1", "20"),),
            mark_price="115",
            captured_at=self.cycle.created_at,
            mark_price_at=self.cycle.created_at,
        )
        item = replace(item, order_book=book)
        self.cycle = replace(
            self.cycle, results=MappingProxyType({"BTCUSDT": item})
        )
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

    def test_ledger_integrity_failure_disables_accounting_and_paper_controls(self):
        def broken_integrity():
            raise RuntimeError("ledger unavailable")
        self.ledger.verify_integrity = broken_integrity
        snapshot = OperatorDashboardBuilder(
            self.ledger, self.journal,
            candidate_executor=PaperCandidateExecutor(self.journal),
        ).build(
            pipeline_result=self.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000008,
        )
        self.assertFalse(snapshot.health.ledger_integrity)
        self.assertFalse(snapshot.health.accounting_complete)
        self.assertIsNone(snapshot.equity)
        self.assertFalse(snapshot.health.paper_execution_enabled)
        self.assertFalse(any(x.can_submit_paper for x in snapshot.candidates))

    def test_journal_integrity_failure_disables_paper_controls(self):
        def broken_integrity():
            raise RuntimeError("journal unavailable")
        self.journal.verified_tail = broken_integrity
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

    def test_snapshot_recent_events_are_latest_ten_in_sequence_order(self):
        starting_count = self.journal.event_count
        for index in range(12):
            self.journal.append(JournalAppend(
                f"dashboard-tail-{index + 1}",
                "SYSTEM_ERROR",
                {"index": index + 1},
                1800000001000 + index,
            ))
        snapshot = OperatorDashboardBuilder(self.ledger, self.journal).build(
            pipeline_result=self.pipeline_result,
            generated_at_ms=1800000001000,
        )
        self.assertEqual(
            [event.sequence for event in snapshot.recent_events],
            list(range(starting_count + 3, starting_count + 13)),
        )
        self.assertEqual(
            [event.event_id for event in snapshot.recent_events],
            [f"dashboard-tail-{index}" for index in range(3, 13)],
        )

    def test_snapshot_is_deterministic_for_same_sources_and_timestamp(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        first = builder.build(pipeline_result=self.pipeline_result, generated_at_ms=1800000000006)
        second = builder.build(pipeline_result=self.pipeline_result, generated_at_ms=1800000000006)
        self.assertEqual(first.snapshot_id, second.snapshot_id)

    def test_snapshot_id_fingerprints_the_projection_not_a_later_ledger_head(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        generated_at_ms = 1800000000011
        baseline = builder.build(
            pipeline_result=self.pipeline_result,
            generated_at_ms=generated_at_ms,
        )
        original_snapshot = self.ledger.snapshot

        def snapshot_then_append(mark_prices=None):
            projection = original_snapshot(mark_prices)
            self.ledger.record_position_open(
                event_id="dashboard-racing-ledger-write",
                position_id="dashboard-racing-position",
                symbol="BTCUSDT",
                side="LONG",
                qty="0.1",
                entry_price="100",
                entry_fee="0.1",
                stop_price="98",
                occurred_at="2026-12-14T00:00:00+00:00",
            )
            return projection

        self.ledger.snapshot = snapshot_then_append
        try:
            raced = builder.build(
                pipeline_result=self.pipeline_result,
                generated_at_ms=generated_at_ms,
            )
        finally:
            self.ledger.snapshot = original_snapshot

        self.assertEqual(raced.open_position_count, 0)
        self.assertEqual(raced.snapshot_id, baseline.snapshot_id)
        self.assertEqual(
            original_snapshot({"BTCUSDT": "100"})["open_position_count"], 1
        )

    def test_dashboard_integrity_and_projection_share_one_ledger_read_view(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        paused = threading.Event()
        release = threading.Event()
        account_select_count = 0

        def pause_second_account_read(statement):
            nonlocal account_select_count
            if statement.startswith("SELECT * FROM account_state WHERE account_id"):
                account_select_count += 1
                if account_select_count == 2:
                    paused.set()
                    if not release.wait(timeout=5):
                        raise RuntimeError("timed out waiting to release dashboard read")

        writer = sqlite3.connect(
            str(self.root / "ledger.sqlite3"),
            timeout=5.0,
            isolation_level=None,
        )
        self.ledger._conn.set_trace_callback(pause_second_account_read)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    builder.build,
                    pipeline_result=self.pipeline_result,
                    generated_at_ms=1800000000012,
                )
                self.assertTrue(paused.wait(timeout=5))
                writer.execute("BEGIN IMMEDIATE")
                writer.execute(
                    "UPDATE account_state SET cash = ? WHERE account_id = ?",
                    ("999", "dashboard-account"),
                )
                writer.execute("COMMIT")
                release.set()
                snapshot = future.result(timeout=5)
        finally:
            release.set()
            self.ledger._conn.set_trace_callback(None)
            writer.execute("UPDATE account_state SET cash = ? WHERE account_id = ?", ("100", "dashboard-account"))
            writer.close()

        self.assertTrue(snapshot.health.ledger_integrity)
        self.assertEqual(snapshot.cash, "100")
        self.assertEqual(snapshot.equity, "100")
        self.assertTrue(self.ledger.verify_integrity())

    def test_dashboard_contract_exposes_no_credentials_or_direct_execution_methods(self):
        builder = OperatorDashboardBuilder(self.ledger, self.journal)
        snapshot = builder.build(generated_at_ms=1800000000007)
        self.assertFalse(hasattr(snapshot, "api_key"))
        self.assertFalse(hasattr(snapshot, "secret"))
        self.assertFalse(hasattr(builder, "submit_order"))
        self.assertFalse(hasattr(builder, "execute_candidate"))


if __name__ == "__main__":
    unittest.main()
