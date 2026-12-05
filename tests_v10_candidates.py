"""Tests for deterministic, correlation-aware proposal aggregation."""
import unittest
from decimal import Decimal

from elite_trader_v10.strategies import StrategyEvaluation
from elite_trader_v10.candidates import CandidateRanker


def evaluation(
    evaluation_id, symbol="BTCUSDT", strategy_id="trend_following",
    action="PROPOSED", direction="LONG", score="80",
    validation="VALIDATED", family="trend", timeframe="5m",
    fee="10", spread="2", reasons=(),
):
    return StrategyEvaluation(
        evaluation_id=evaluation_id,
        context_id=f"context-{symbol}",
        regime_assessment_id=f"regime-{symbol}",
        symbol=symbol,
        timeframe=timeframe,
        strategy_id=strategy_id,
        strategy_family=family,
        strategy_version="v1",
        action=action,
        direction=direction,
        score=Decimal(score),
        confidence=Decimal("0.8"),
        evidence_count=100,
        validation_status=validation,
        entry_price=Decimal("100") if action == "PROPOSED" else None,
        stop_price=Decimal("98") if action == "PROPOSED" else None,
        target_1_price=Decimal("102") if action == "PROPOSED" else None,
        target_2_price=Decimal("104") if action == "PROPOSED" else None,
        reward_risk_ratio=Decimal("2") if action == "PROPOSED" else None,
        estimated_round_trip_fee_bps=Decimal(fee),
        spread_bps=Decimal(spread),
        evidence=("test_evidence",),
        rejection_reasons=tuple(reasons),
        model_version="test-model",
    )


class CandidateRankerTests(unittest.TestCase):
    def test_preserves_no_signal_insufficient_and_negative_expectancy_records(self):
        items = [
            evaluation("e1", action="NO_SIGNAL", direction=None, score="0"),
            evaluation("e2", action="INSUFFICIENT_EVIDENCE", direction=None, score="0", reasons=("ATR_MISSING",)),
            evaluation("e3", validation="NEGATIVE_HISTORICAL_EXPECTANCY"),
        ]
        batch = CandidateRanker().rank(items, scan_cycle_id="cycle-1")
        by_id = {x.evaluation_id: x for x in batch.records}
        self.assertEqual(by_id["e1"].disposition, "NO_SIGNAL")
        self.assertEqual(by_id["e2"].disposition, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(by_id["e2"].reason, "ATR_MISSING")
        self.assertEqual(by_id["e3"].disposition, "VALIDATION_BLOCKED")
        self.assertEqual(batch.input_count, 3)
        self.assertEqual(batch.selected_candidate_ids, ())

    def test_duplicate_symbol_timeframe_direction_keeps_best_and_records_loser(self):
        items = [
            evaluation("weak", strategy_id="ema_pullback", score="70"),
            evaluation("strong", strategy_id="ema_crossover", score="90"),
        ]
        batch = CandidateRanker().rank(items, scan_cycle_id="cycle-2")
        by_id = {x.evaluation_id: x for x in batch.records}
        self.assertEqual(by_id["strong"].disposition, "SELECTED")
        self.assertEqual(by_id["weak"].disposition, "DUPLICATE_SIGNAL")
        self.assertIn("strong", by_id["weak"].reason)

    def test_deduplication_does_not_merge_opposite_directions(self):
        items = [
            evaluation("long", direction="LONG"),
            evaluation("short", strategy_id="countertrend", direction="SHORT", score="75"),
        ]
        batch = CandidateRanker().rank(items, scan_cycle_id="cycle-3")
        self.assertEqual(sum(x.disposition == "SELECTED" for x in batch.records), 2)

    def test_correlation_group_cap_limits_concentrated_candidates(self):
        items = [
            evaluation("a", symbol="BTCUSDT", score="95"),
            evaluation("b", symbol="ETHUSDT", score="90"),
            evaluation("c", symbol="SOLUSDT", score="85"),
        ]
        batch = CandidateRanker().rank(
            items, scan_cycle_id="cycle-4",
            correlation_groups={"BTCUSDT": "majors", "ETHUSDT": "majors", "SOLUSDT": "majors"},
            max_per_correlation_group=2,
        )
        by_id = {x.evaluation_id: x for x in batch.records}
        self.assertEqual(by_id["a"].disposition, "SELECTED")
        self.assertEqual(by_id["b"].disposition, "SELECTED")
        self.assertEqual(by_id["c"].disposition, "CORRELATION_LIMITED")
        self.assertEqual(by_id["c"].ranking_score, Decimal("63"))

    def test_operator_paper_approved_strategy_remains_rankable_without_research_opt_in(self):
        item = evaluation("paper-approved", validation="PAPER_APPROVED")
        batch = CandidateRanker().rank([item], scan_cycle_id="cycle-approved")
        record = batch.records[0]
        self.assertEqual(record.disposition, "SELECTED")
        self.assertEqual(record.ranking_score, Decimal("94"))

    def test_unvalidated_strategy_is_penalized_but_not_misrepresented_as_validated(self):
        items = [
            evaluation("validated", score="80", validation="VALIDATED"),
            evaluation("unvalidated", symbol="ETHUSDT", score="90", validation="UNVALIDATED"),
        ]
        batch = CandidateRanker().rank(items, scan_cycle_id="cycle-5")
        by_id = {x.evaluation_id: x for x in batch.records}
        self.assertGreater(by_id["validated"].ranking_score, by_id["unvalidated"].ranking_score)

    def test_candidate_limit_retains_ranked_out_record(self):
        items = [
            evaluation("a", symbol="BTCUSDT", score="90"),
            evaluation("b", symbol="ETHUSDT", score="80"),
        ]
        batch = CandidateRanker().rank(items, scan_cycle_id="cycle-6", max_candidates=1)
        by_id = {x.evaluation_id: x for x in batch.records}
        self.assertEqual(by_id["a"].disposition, "SELECTED")
        self.assertEqual(by_id["b"].disposition, "RANKED_OUT")

    def test_batch_is_deterministic_for_input_order(self):
        items = [
            evaluation("a", symbol="BTCUSDT", score="90"),
            evaluation("b", symbol="ETHUSDT", score="80"),
        ]
        ranker = CandidateRanker()
        first = ranker.rank(items, scan_cycle_id="cycle-7")
        second = ranker.rank(list(reversed(items)), scan_cycle_id="cycle-7")
        self.assertEqual(first.batch_id, second.batch_id)
        self.assertEqual(first.selected_candidate_ids, second.selected_candidate_ids)
        self.assertEqual(first.records, second.records)

    def test_duplicate_evaluation_ids_are_rejected(self):
        item = evaluation("same")
        with self.assertRaises(ValueError):
            CandidateRanker().rank([item, item], scan_cycle_id="cycle-8")

    def test_candidate_ranker_rejects_invalid_group_mapping(self):
        with self.assertRaises(ValueError):
            CandidateRanker().rank(
                [evaluation("a")], scan_cycle_id="cycle-9",
                correlation_groups={"BTCUSDT": ""},
            )

    def test_ranker_does_not_expose_risk_approval_or_execution_actions(self):
        batch = CandidateRanker().rank([evaluation("a")], scan_cycle_id="cycle-10")
        self.assertFalse(hasattr(batch, "approve"))
        self.assertFalse(hasattr(batch, "submit_order"))
        self.assertFalse(hasattr(batch.records[0], "position_id"))
        self.assertEqual(batch.records[0].disposition, "SELECTED")


if __name__ == "__main__":
    unittest.main()
