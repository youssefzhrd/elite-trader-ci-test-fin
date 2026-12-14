"""Integration tests for scan-to-candidate decision orchestration."""
import unittest
from datetime import datetime, timezone
from types import MappingProxyType
from decimal import Decimal

from elite_trader_v10.journal import DecisionJournal
from elite_trader_v10.scanner import ScanCycle
from elite_trader_v10.pipeline import DecisionPipeline, DecisionPipelineError, DecisionPipelineJournalError
from tests_v10_intelligence import make_cycle


class DecisionPipelineTests(unittest.TestCase):
    def setUp(self):
        self.journal = DecisionJournal(":memory:")
        self.pipeline = DecisionPipeline(journal=self.journal)

    def tearDown(self):
        self.journal.close()

    def test_run_builds_all_layers_and_journals_every_evaluation(self):
        cycle, _ = make_cycle("BTCUSDT", kind="bull")
        result = self.pipeline.run(cycle)
        self.assertEqual(result.scan_cycle_id, cycle.cycle_id)
        self.assertIn("BTCUSDT", result.contexts)
        self.assertEqual(result.regimes["BTCUSDT"].primary_regime, "BULL_TREND")
        self.assertEqual(len(result.evaluations), 6)
        self.assertEqual(self.journal.event_count, 10)
        events = self.journal.read()
        self.assertEqual(events[0].event_type, "SCAN_CYCLE")
        self.assertEqual(sum(x.event_type == "MARKET_CONTEXT" for x in events), 1)
        self.assertEqual(sum(x.event_type == "REGIME_ASSESSMENT" for x in events), 1)
        self.assertEqual(sum(x.event_type == "STRATEGY_EVALUATION" for x in events), 6)
        self.assertEqual(sum(x.event_type == "CANDIDATE_BATCH" for x in events), 1)
        self.assertTrue(self.journal.verify_integrity())

    def test_multi_symbol_cycle_keeps_contexts_separate_and_applies_correlation_cap(self):
        btc_cycle, btc_item = make_cycle("BTCUSDT", kind="bull")
        eth_cycle, eth_item = make_cycle("ETHUSDT", kind="bear")
        cycle = ScanCycle(
            cycle_id="multi-symbol-cycle",
            created_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
            interval="5m",
            requested_symbols=("BTCUSDT", "ETHUSDT"),
            selected_symbols=("BTCUSDT", "ETHUSDT"),
            results=MappingProxyType({"BTCUSDT": btc_item, "ETHUSDT": eth_item}),
            status="READY",
            universe_fingerprint="b" * 64,
        )
        result = self.pipeline.run(
            cycle,
            correlation_groups={"BTCUSDT": "large_caps", "ETHUSDT": "large_caps"},
            max_per_correlation_group=1,
        )
        self.assertEqual(set(result.contexts), {"BTCUSDT", "ETHUSDT"})
        self.assertNotEqual(result.contexts["BTCUSDT"].context_id, result.contexts["ETHUSDT"].context_id)
        self.assertEqual(result.regimes["BTCUSDT"].primary_regime, "BULL_TREND")
        self.assertEqual(result.regimes["ETHUSDT"].primary_regime, "BEAR_TREND")
        self.assertEqual(len(result.evaluations), 12)
        selected = [x for x in result.candidate_batch.records if x.disposition == "SELECTED"]
        limited = [x for x in result.candidate_batch.records if x.disposition == "CORRELATION_LIMITED"]
        self.assertEqual(len(selected), 1)
        self.assertEqual(len(limited), 1)
        self.assertEqual(self.journal.event_count, 18)
        self.assertTrue(self.journal.verify_integrity())

    def test_all_no_signal_and_rejection_evaluations_are_still_journaled(self):
        cycle, _ = make_cycle("ETHUSDT", ready=False)
        result = self.pipeline.run(cycle)
        self.assertTrue(all(x.action != "PROPOSED" for x in result.evaluations))
        strategy_events = [x for x in self.journal.read() if x.event_type == "STRATEGY_EVALUATION"]
        self.assertEqual(len(strategy_events), 6)
        self.assertTrue(all(x.payload["action"] == "INSUFFICIENT_EVIDENCE" for x in strategy_events))

    def test_exact_cycle_retry_is_idempotent(self):
        cycle, _ = make_cycle("BTCUSDT")
        first = self.pipeline.run(cycle)
        count = self.journal.event_count
        second = self.pipeline.run(cycle)
        self.assertEqual(self.journal.event_count, count)
        self.assertEqual(first.journal_event_ids, second.journal_event_ids)
        self.assertEqual(first.candidate_batch.batch_id, second.candidate_batch.batch_id)

    def test_changed_snapshot_with_reused_cycle_id_is_rejected_by_journal(self):
        cycle, _ = make_cycle("BTCUSDT")
        self.pipeline.run(cycle)
        original_count = self.journal.event_count

        changed = ScanCycle(
            cycle_id=cycle.cycle_id,
            created_at=cycle.created_at,
            interval=cycle.interval,
            requested_symbols=cycle.requested_symbols,
            selected_symbols=cycle.selected_symbols,
            results=cycle.results,
            status=cycle.status,
            universe_fingerprint="c" * 64,
        )
        with self.assertRaises(DecisionPipelineJournalError):
            self.pipeline.run(changed)
        self.assertEqual(self.journal.event_count, original_count)
        self.assertTrue(self.journal.verify_integrity())

    def test_history_provider_is_scoped_to_context_and_regime(self):
        cycle, _ = make_cycle("BTCUSDT")
        seen = []
        def history(context, regime):
            seen.append((context.symbol, regime.primary_regime))
            return {"trend_following": {"evidence_count": 45, "net_expectancy_r": "0.2"}}
        result = self.pipeline.run(cycle, history_provider=history)
        self.assertEqual(seen, [("BTCUSDT", "BULL_TREND")])
        trend = next(x for x in result.evaluations if x.strategy_id == "trend_following")
        self.assertEqual(trend.validation_status, "EVIDENCE_REVIEW_REQUIRED")

    def test_invalid_history_provider_output_is_rejected_and_journaled(self):
        cycle, _ = make_cycle("BTCUSDT")
        with self.assertRaises(DecisionPipelineError):
            self.pipeline.run(cycle, history_provider=lambda context, regime: [])
        self.assertEqual(self.journal.event_count, 1)
        event = self.journal.read()[0]
        self.assertEqual(event.event_type, "SYSTEM_ERROR")
        self.assertEqual(event.payload["stage"], "PIPELINE")

    def test_history_provider_exception_is_journaled_and_no_result_is_returned(self):
        cycle, _ = make_cycle("BTCUSDT")
        def broken(context, regime):
            raise RuntimeError("history store unavailable")
        with self.assertRaises(DecisionPipelineError):
            self.pipeline.run(cycle, history_provider=broken)
        self.assertEqual(self.journal.event_count, 1)
        self.assertIn("history store unavailable", self.journal.read()[0].payload["message"])

    def test_previous_regime_is_passed_through_for_transition_tracking(self):
        earlier, _ = make_cycle("BTCUSDT", as_of=datetime(2026, 12, 4, tzinfo=timezone.utc))
        from elite_trader_v10.intelligence import MarketContextBuilder, RegimeEngine
        old_context = MarketContextBuilder().build_cycle(earlier)["BTCUSDT"]
        old_regime = RegimeEngine().assess(old_context)
        current, _ = make_cycle("BTCUSDT")
        result = self.pipeline.run(current, previous_regimes={"BTCUSDT": old_regime})
        self.assertEqual(result.regimes["BTCUSDT"].previous_regime, old_regime.primary_regime)
        self.assertEqual(result.regimes["BTCUSDT"].transition_state, "STABLE")

    def test_closed_journal_blocks_candidate_handoff(self):
        cycle, _ = make_cycle("BTCUSDT")
        self.journal.close()
        with self.assertRaises(DecisionPipelineJournalError):
            self.pipeline.run(cycle)


if __name__ == "__main__":
    unittest.main()
