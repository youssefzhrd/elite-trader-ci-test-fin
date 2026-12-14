"""Tests for strategy performance derived only from completed verified paper trades."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType

from elite_trader_v10.accounting import AccountingLedger
from elite_trader_v10.execution import ExecutionConfig, OrderBookSnapshot, PaperExecutionSimulator
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.journal import DecisionJournal
from elite_trader_v10.paper_engine import PaperTradingEngine
from elite_trader_v10.performance import StrategyPerformanceAnalyzer
from elite_trader_v10.pipeline import DecisionPipeline
from elite_trader_v10.risk import RiskConfig, RiskGovernor
from tests_v10_intelligence import make_cycle


class StrategyPerformanceAnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.journal = DecisionJournal(self.root / "journal.sqlite3")
        self.ledger = AccountingLedger(self.root / "ledger.sqlite3", "performance-account", "100")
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
                max_book_age_ms=10000,
                assumed_latency_ms=0,
                depth_participation_rate="1",
            )),
        )
        cycle, item = make_cycle("BTCUSDT", kind="bull")
        self.entry_book = OrderBookSnapshot(
            "BTCUSDT", (("114.9", "20"),), (("115.1", "20"),),
            "115", cycle.created_at, cycle.created_at,
        )
        self.item = replace(item, order_book=self.entry_book)
        self.cycle = replace(cycle, results=MappingProxyType({"BTCUSDT": self.item}))
        self.pipeline_result = DecisionPipeline(journal=self.journal).run(self.cycle)

    def tearDown(self):
        self.journal.close()
        self.ledger.close()
        self.temp.cleanup()

    def _open_strategy_position(self, event_id="performance-open", position_id="performance-position"):
        executor = PaperCandidateExecutor(self.journal)
        candidate = next(
            x for x in self.pipeline_result.candidate_batch.records
            if x.disposition == "SELECTED"
        )
        result = executor.execute_selected(
            self.pipeline_result, candidate.candidate_id, self.engine,
            event_id=event_id, position_id=position_id,
            requested_notional="20", allow_unvalidated_paper=True,
            at=self.cycle.created_at,
        )
        self.assertTrue(result.accepted, result.reason)
        return result

    def _close_position(self, position_id, quantity, event_id, at):
        book = OrderBookSnapshot(
            "BTCUSDT", (("115.9", "20"),), (("116.1", "20"),),
            "116", at, at,
        )
        return self.engine.close_position(
            event_id=event_id,
            position_id=position_id,
            book=book,
            mark_prices={"BTCUSDT": "116"},
            quantity=quantity,
            at=at,
        )

    def test_closed_trade_is_attributed_to_strategy_regime_and_symbol(self):
        opened = self._open_strategy_position()
        qty = opened.engine_result.fill.filled_qty
        close_at = self.cycle.created_at + timedelta(seconds=1)
        closed = self._close_position("performance-position", qty, "performance-close", close_at)
        self.assertTrue(closed.accepted, closed.reason)

        report = StrategyPerformanceAnalyzer(
            self.ledger, self.journal, min_sample_count=2
        ).analyze()
        self.assertEqual(report.closed_position_count, 1)
        self.assertEqual(report.attributed_closed_count, 1)
        self.assertEqual(report.unattributed_closed_count, 0)
        self.assertEqual(report.incomplete_position_count, 0)
        self.assertEqual(len(report.groups), 1)
        group = report.groups[0]
        self.assertEqual(group.strategy_id, "trend_following")
        self.assertEqual(group.strategy_family, "trend")
        self.assertEqual(group.symbol, "BTCUSDT")
        self.assertEqual(group.timeframe, "5m")
        self.assertEqual(group.regime, "BULL_TREND")
        self.assertEqual(group.evidence_count, 1)
        self.assertEqual(group.validation_status, "INSUFFICIENT_SAMPLE")
        self.assertGreater(group.total_net_pnl, 0)
        self.assertGreater(group.net_expectancy_r, 0)

    def test_partial_closes_are_aggregated_as_one_completed_position(self):
        opened = self._open_strategy_position("partial-open", "partial-position")
        qty = opened.engine_result.fill.filled_qty
        half = qty / Decimal("2")
        close_at = self.cycle.created_at + timedelta(seconds=1)
        first = self._close_position("partial-position", half, "partial-close-1", close_at)
        second = self._close_position(
            "partial-position", qty - half, "partial-close-2",
            close_at + timedelta(seconds=1),
        )
        self.assertTrue(first.accepted, first.reason)
        self.assertTrue(second.accepted, second.reason)
        report = StrategyPerformanceAnalyzer(self.ledger, self.journal, min_sample_count=1).analyze()
        self.assertEqual(report.closed_position_count, 1)
        self.assertEqual(report.attributed_closed_count, 1)
        self.assertEqual(report.groups[0].evidence_count, 1)
        self.assertEqual(report.groups[0].validation_status, "EVIDENCE_REVIEW_REQUIRED")
        self.assertGreater(report.groups[0].total_net_pnl, 0)

    def test_open_positions_do_not_count_as_completed_strategy_evidence(self):
        self._open_strategy_position("still-open-event", "still-open-position")
        report = StrategyPerformanceAnalyzer(self.ledger, self.journal).analyze()
        self.assertEqual(report.closed_position_count, 0)
        self.assertEqual(report.incomplete_position_count, 1)
        self.assertEqual(report.groups, ())

    def test_history_provider_data_is_scoped_to_exact_symbol_timeframe_and_regime(self):
        opened = self._open_strategy_position()
        self._close_position(
            "performance-position", opened.engine_result.fill.filled_qty,
            "performance-close", self.cycle.created_at + timedelta(seconds=1),
        )
        analyzer = StrategyPerformanceAnalyzer(self.ledger, self.journal, min_sample_count=1)
        report = analyzer.analyze()
        history = analyzer.history_for(
            symbol="BTCUSDT", timeframe="5m", regime="BULL_TREND", report=report
        )
        self.assertEqual(history["trend_following"]["evidence_count"], 1)
        self.assertGreater(Decimal(history["trend_following"]["net_expectancy_r"]), 0)
        self.assertEqual(
            analyzer.history_for(
                symbol="ETHUSDT", timeframe="5m", regime="BULL_TREND", report=report
            ),
            {},
        )

    def test_performance_report_never_marks_a_strategy_validated_automatically(self):
        opened = self._open_strategy_position()
        self._close_position(
            "performance-position", opened.engine_result.fill.filled_qty,
            "performance-close", self.cycle.created_at + timedelta(seconds=1),
        )
        report = StrategyPerformanceAnalyzer(self.ledger, self.journal, min_sample_count=1).analyze()
        self.assertEqual(report.groups[0].validation_status, "EVIDENCE_REVIEW_REQUIRED")
        self.assertNotEqual(report.groups[0].validation_status, "VALIDATED")

    def test_integrity_is_verified_before_evidence_is_returned(self):
        opened = self._open_strategy_position()
        self._close_position(
            "performance-position", opened.engine_result.fill.filled_qty,
            "performance-close", self.cycle.created_at + timedelta(seconds=1),
        )
        self.assertTrue(self.ledger.verify_integrity())
        self.assertTrue(self.journal.verify_integrity())


if __name__ == "__main__":
    unittest.main()
