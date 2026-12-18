"""Tests for versioned, credential-safe dashboard JSON serialization."""
import json
import unittest
from dataclasses import replace
from types import MappingProxyType
from datetime import datetime, timezone

from elite_trader_v10.operator_api import (
    DASHBOARD_API_SCHEMA_VERSION,
    DashboardSerializationError,
    snapshot_to_dict,
    snapshot_to_json,
)
from elite_trader_v10.operator_dashboard import OperatorDashboardBuilder
from elite_trader_v10.handoff import PaperCandidateExecutor
from elite_trader_v10.execution import OrderBookSnapshot
from elite_trader_v10.lifecycle import StrategyLifecycleManager
from elite_trader_v10.strategies import StrategyRegistry


class OperatorDashboardSerializationTests(unittest.TestCase):
    def setUp(self):
        self.base = OperatorDashboardBuilderTestsFixture()

    def tearDown(self):
        self.base.close()

    def test_json_contract_contains_expected_sections_and_schema_version(self):
        snapshot = self.base.builder.build(
            pipeline_result=self.base.pipeline_result,
            market_data_health={"status": "HEALTHY", "source": "public"},
            generated_at_ms=1800000000100,
        )
        data = snapshot_to_dict(snapshot)
        self.assertEqual(data["api_schema_version"], DASHBOARD_API_SCHEMA_VERSION)
        self.assertIn("account", data)
        self.assertIn("positions", data)
        self.assertIn("markets", data)
        self.assertIn("strategies", data)
        self.assertIn("candidates", data)
        self.assertIn("recent_events", data)
        self.assertIn("health", data)
        self.assertFalse(data["health"]["live_trading_enabled"])
        self.assertEqual(json.loads(snapshot_to_json(snapshot)), data)

    def test_schema_v1_field_allowlists_are_stable(self):
        self.base.ledger.record_position_open(
            event_id="schema-position-open",
            position_id="schema-position",
            symbol="BTCUSDT",
            side="LONG",
            qty="0.1",
            entry_price="100",
            entry_fee="0",
            stop_price="98",
            occurred_at="2026-12-14T00:00:00+00:00",
        )
        snapshot = self.base.builder.build(
            mark_prices={"BTCUSDT": "100"},
            pipeline_result=self.base.pipeline_result,
            market_data_health={"status": "HEALTHY"},
            generated_at_ms=1800000000103,
        )
        data = snapshot_to_dict(snapshot)
        self.assertEqual(
            set(data),
            {
                "api_schema_version", "snapshot", "account", "positions",
                "markets", "strategies", "candidates", "recent_events", "health",
            },
        )
        self.assertEqual(
            set(data["snapshot"]),
            {"snapshot_id", "model_version", "generated_at_ms"},
        )
        self.assertEqual(
            set(data["account"]),
            {
                "account_id", "initial_balance", "cash", "equity",
                "realized_net_pnl", "unrealized_net_pnl", "total_pnl",
                "total_fees", "open_position_count",
            },
        )
        expected_fields = {
            "positions": {
                "position_id", "symbol", "side", "entry_price", "mark_price",
                "remaining_qty", "stop_price", "stop_risk_usdt",
                "unrealized_net_pnl", "realized_net_pnl", "lifetime_net_pnl",
            },
            "markets": {
                "symbol", "timeframe", "context_status", "entry_eligible",
                "mark_price", "spread_bps", "regime", "regime_confidence",
                "transition_state", "secondary_conditions", "rejection_reasons",
            },
            "strategies": {
                "strategy_id", "strategy_family", "lifecycle_status",
                "evidence_count", "win_rate", "net_expectancy_r",
                "total_net_pnl", "validation_status",
            },
            "candidates": {
                "candidate_id", "evaluation_id", "symbol", "timeframe",
                "strategy_id", "strategy_family", "direction", "disposition",
                "ranking_score", "rank", "reason", "can_submit_paper",
            },
            "recent_events": {
                "sequence", "event_id", "event_type", "occurred_at_ms", "event_hash",
            },
        }
        for section, fields in expected_fields.items():
            for item in data[section]:
                self.assertEqual(set(item), fields, section)
        self.assertEqual(
            set(data["health"]),
            {
                "paper_only", "live_trading_enabled", "ledger_integrity",
                "journal_integrity", "accounting_complete", "missing_mark_symbols",
                "reconciliation_required", "market_data_health",
                "paper_execution_enabled", "operator_approval_required",
            },
        )

    def test_unknown_health_fields_and_credentials_are_never_serialized(self):
        snapshot = self.base.builder.build(
            market_data_health={
                "status": "UNAVAILABLE",
                "source": "public_market_data",
                "last_success_at": datetime(2026, 12, 14, tzinfo=timezone.utc),
                "age_seconds": 120.5,
                "consecutive_failures": 3,
                "error_count": 4,
                "stale": True,
                "freshness": "STALE",
                "api_key": "DO_NOT_LEAK_API_KEY",
                "secret": "DO_NOT_LEAK_SECRET",
                "password": "DO_NOT_LEAK_PASSWORD",
                "token": "DO_NOT_LEAK_TOKEN",
            },
            generated_at_ms=1800000000101,
        )
        serialized = snapshot_to_json(snapshot)
        self.assertNotIn("DO_NOT_LEAK", serialized)
        self.assertNotIn("api_key", serialized)
        self.assertNotIn("secret", serialized)
        self.assertEqual(
            snapshot_to_dict(snapshot)["health"]["market_data_health"],
            {
                "status": "UNAVAILABLE",
                "source": "public_market_data",
                "last_success_at": "2026-12-14T00:00:00+00:00",
                "age_seconds": 120.5,
                "consecutive_failures": 3,
                "error_count": 4,
                "stale": True,
                "freshness": "STALE",
            },
        )

    def test_non_finite_safe_health_values_are_rejected(self):
        snapshot = self.base.builder.build(
            market_data_health={"status": "HEALTHY", "age_seconds": float("nan")},
            generated_at_ms=1800000000102,
        )
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_json(snapshot)

    def test_health_timestamps_must_be_timezone_aware(self):
        aware = self.base.builder.build(
            market_data_health={
                "status": "HEALTHY",
                "last_success_at": datetime(2026, 12, 14, tzinfo=timezone.utc),
                "last_data_at": datetime(2026, 12, 14, 0, 0, 1, tzinfo=timezone.utc),
            },
            generated_at_ms=1800000000104,
        )
        aware_data = snapshot_to_dict(aware)
        self.assertEqual(aware_data["snapshot"]["generated_at_ms"], 1800000000104)
        self.assertEqual(
            aware_data["health"]["market_data_health"]["last_success_at"],
            "2026-12-14T00:00:00+00:00",
        )
        self.assertEqual(
            aware_data["health"]["market_data_health"]["last_data_at"],
            "2026-12-14T00:00:01+00:00",
        )
        naive = self.base.builder.build(
            market_data_health={
                "status": "HEALTHY",
                "last_success_at": datetime(2026, 12, 14),
            },
            generated_at_ms=1800000000105,
        )
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_json(naive)

    def test_dashboard_uses_executor_lifecycle_manager_when_builder_manager_is_omitted(self):
        selected_ids = set(self.base.pipeline_result.candidate_batch.selected_candidate_ids)
        selected = next(
            item for item in self.base.pipeline_result.candidate_batch.records
            if item.candidate_id in selected_ids
        )
        evaluation = next(
            item for item in self.base.pipeline_result.evaluations
            if item.evaluation_id == selected.evaluation_id
        )
        manager = StrategyLifecycleManager(self.base.journal)
        manager.retire(
            evaluation.strategy_id, StrategyRegistry(),
            operator_approval_id="dashboard-retire-ticket",
            reason="Retired in dashboard lifecycle parity regression",
            retired_at_ms=int(self.base.cycle.created_at.timestamp() * 1000) + 1,
        )
        executor = PaperCandidateExecutor(self.base.journal, lifecycle_manager=manager)
        builder = OperatorDashboardBuilder(
            self.base.ledger, self.base.journal, candidate_executor=executor
        )
        snapshot = builder.build(
            pipeline_result=self.base.pipeline_result,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000110,
        )
        candidate = next(
            item for item in snapshot.candidates
            if item.candidate_id == selected.candidate_id
        )
        self.assertFalse(candidate.can_submit_paper)
    def test_dashboard_blocks_non_proposed_source_evaluation(self):
        selected_ids = set(self.base.pipeline_result.candidate_batch.selected_candidate_ids)
        selected = next(
            item for item in self.base.pipeline_result.candidate_batch.records
            if item.candidate_id in selected_ids
        )
        evaluations = tuple(
            replace(item, action="REJECTED")
            if item.evaluation_id == selected.evaluation_id else item
            for item in self.base.pipeline_result.evaluations
        )
        pipeline = replace(self.base.pipeline_result, evaluations=evaluations)
        builder = OperatorDashboardBuilder(
            self.base.ledger, self.base.journal,
            candidate_executor=PaperCandidateExecutor(self.base.journal),
        )
        snapshot = builder.build(
            pipeline_result=pipeline,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000108,
        )
        candidate = next(item for item in snapshot.candidates if item.candidate_id == selected.candidate_id)
        self.assertFalse(candidate.can_submit_paper)

    def test_dashboard_blocks_missing_execution_book_even_if_context_was_stale_true(self):
        selected_ids = set(self.base.pipeline_result.candidate_batch.selected_candidate_ids)
        selected = next(
            item for item in self.base.pipeline_result.candidate_batch.records
            if item.candidate_id in selected_ids
        )
        scan_results = dict(self.base.pipeline_result.scan_cycle.results)
        scan_results[selected.symbol] = replace(
            scan_results[selected.symbol], entry_data_ready=False, order_book=None
        )
        scan_cycle = replace(
            self.base.pipeline_result.scan_cycle,
            results=MappingProxyType(scan_results),
        )
        pipeline = replace(self.base.pipeline_result, scan_cycle=scan_cycle)
        # The previously built context remains entry_eligible=True; the dashboard
        # must still honor the handoff's current scan/execution-data preflight.
        self.assertTrue(pipeline.contexts[selected.symbol].entry_eligible)
        builder = OperatorDashboardBuilder(
            self.base.ledger, self.base.journal,
            candidate_executor=PaperCandidateExecutor(self.base.journal),
        )
        snapshot = builder.build(
            pipeline_result=pipeline,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000109,
        )
        candidate = next(item for item in snapshot.candidates if item.candidate_id == selected.candidate_id)
        self.assertFalse(candidate.can_submit_paper)

    def test_dashboard_rejects_negative_expectancy_even_with_research_opt_in(self):
        selected_ids = set(self.base.pipeline_result.candidate_batch.selected_candidate_ids)
        self.assertTrue(selected_ids)
        selected_records = [
            item for item in self.base.pipeline_result.candidate_batch.records
            if item.candidate_id in selected_ids
        ]
        evaluation_ids = {item.evaluation_id for item in selected_records}
        evaluations = tuple(
            replace(item, validation_status="NEGATIVE_HISTORICAL_EXPECTANCY")
            if item.evaluation_id in evaluation_ids else item
            for item in self.base.pipeline_result.evaluations
        )
        pipeline = replace(self.base.pipeline_result, evaluations=evaluations)
        builder = OperatorDashboardBuilder(
            self.base.ledger,
            self.base.journal,
            candidate_executor=PaperCandidateExecutor(self.base.journal),
        )
        snapshot = builder.build(
            pipeline_result=pipeline,
            allow_unvalidated_paper=True,
            generated_at_ms=1800000000107,
        )
        eligible = [
            item for item in snapshot.candidates
            if item.candidate_id in selected_ids
        ]
        self.assertEqual(len(eligible), len(selected_ids))
        self.assertTrue(all(not item.can_submit_paper for item in eligible))
        self.assertTrue(snapshot.health.operator_approval_required)

    def test_non_finite_or_unsupported_values_are_rejected_in_every_section(self):
        snapshot = self.base.builder.build(generated_at_ms=1800000000106)
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_dict(replace(snapshot, equity=float("nan")))
        with self.assertRaises(DashboardSerializationError):
            snapshot_to_dict(replace(snapshot, account_id=object()))

    def test_wrong_snapshot_type_is_rejected(self):
        with self.assertRaises(TypeError):
            snapshot_to_dict({"snapshot_id": "not-a-snapshot"})


class OperatorDashboardBuilderTestsFixture:
    def __init__(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from elite_trader_v10.accounting import AccountingLedger
        from elite_trader_v10.journal import DecisionJournal
        from elite_trader_v10.pipeline import DecisionPipeline
        from tests_v10_intelligence import make_cycle

        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.ledger = AccountingLedger(root / "ledger.sqlite3", "api-account", "100")
        self.journal = DecisionJournal(root / "journal.sqlite3")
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
        self.builder = OperatorDashboardBuilder(self.ledger, self.journal)

    def close(self):
        self.journal.close()
        self.ledger.close()
        self.temp.cleanup()


if __name__ == "__main__":
    unittest.main()
