"""Tests for operator-only strategy promotion and retirement."""
from datetime import datetime, timezone
from decimal import Decimal
import unittest

from elite_trader_v10.intelligence import MarketContextBuilder, RegimeEngine
from elite_trader_v10.journal import DecisionJournal
from elite_trader_v10.lifecycle import StrategyLifecycleError, StrategyLifecycleManager
from elite_trader_v10.strategies import StrategyEvaluator, StrategyRegistry
from elite_trader_v10.validation import (
    StrategyValidationReport, StrategyValidationResult, WalkForwardFold,
)
from tests_v10_intelligence import make_cycle


def eligible_result(strategy_id="trend_following"):
    return StrategyValidationResult(
        strategy_id=strategy_id,
        strategy_family="trend",
        symbol="BTCUSDT",
        timeframe="5m",
        regime="BULL_TREND",
        sample_count=54,
        out_of_sample_count=18,
        folds=(
            WalkForwardFold(1, 18, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(2, 30, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
            WalkForwardFold(3, 42, 6, 6, Decimal("0.5"), Decimal("0.4"), Decimal("0.3"), Decimal("2"), Decimal("0.5")),
        ),
        train_expectancy_r=Decimal("0.5"),
        validation_expectancy_r=Decimal("0.4"),
        test_expectancy_r=Decimal("0.3"),
        test_win_rate=Decimal("0.75"),
        test_profit_factor=Decimal("2"),
        test_max_drawdown_r=Decimal("0.5"),
        raw_p_value=Decimal("0.01"),
        adjusted_q_value=Decimal("0.02"),
        status="ELIGIBLE_FOR_OPERATOR_REVIEW",
        rejection_reasons=(),
    )


def validation_report(result):
    return StrategyValidationReport(
        report_id="validation-report-001",
        model_version="test",
        tested_group_count=1,
        eligible_for_review_count=1,
        results=(result,),
        false_discovery_rate=Decimal("0.05"),
        min_train_count=18,
        min_validation_count=6,
        min_test_count=6,
        walk_forward_folds=3,
    )


class StrategyLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.journal = DecisionJournal(":memory:")
        self.registry = StrategyRegistry()
        self.manager = StrategyLifecycleManager(self.journal)

    def tearDown(self):
        self.journal.close()

    def test_paper_promotion_requires_walk_forward_pass_and_operator_approval(self):
        result = eligible_result()
        record = self.manager.promote_for_paper(
            "trend_following", validation_report(result), result, self.registry,
            operator_approval_id="operator-ticket-123", approved_at_ms=1000,
        )
        self.assertEqual(record.status, "PAPER_APPROVED")
        self.assertTrue(self.manager.is_paper_approved("trend_following"))
        event = next(x for x in self.journal.read() if x.event_type == "STRATEGY_LIFECYCLE")
        self.assertTrue(event.payload["paper_only"])
        self.assertFalse(event.payload["live_trading_approved"])

    def test_promotion_rejects_missing_operator_approval(self):
        result = eligible_result()
        with self.assertRaises(StrategyLifecycleError):
            self.manager.promote_for_paper(
                "trend_following", validation_report(result), result, self.registry,
                operator_approval_id="", approved_at_ms=1000,
            )

    def test_promotion_rejects_failed_validation_result(self):
        result = eligible_result()
        failed = StrategyValidationResult(**{
            **result.__dict__, "status": "REJECTED",
            "rejection_reasons": ("NEGATIVE_OOS",),
        })
        with self.assertRaises(StrategyLifecycleError):
            self.manager.promote_for_paper(
                "trend_following", validation_report(failed), failed, self.registry,
                operator_approval_id="ticket-2", approved_at_ms=1000,
            )

    def test_promotion_rejects_incomplete_walk_forward_evidence(self):
        result = StrategyValidationResult(**{
            **eligible_result().__dict__, "folds": (),
        })
        with self.assertRaises(StrategyLifecycleError):
            self.manager.promote_for_paper(
                "trend_following", validation_report(result), result, self.registry,
                operator_approval_id="ticket-incomplete", approved_at_ms=1000,
            )

    def test_promotion_rejects_q_value_above_fdr_threshold(self):
        result = StrategyValidationResult(**{
            **eligible_result().__dict__, "adjusted_q_value": Decimal("0.2"),
        })
        with self.assertRaises(StrategyLifecycleError):
            self.manager.promote_for_paper(
                "trend_following", validation_report(result), result, self.registry,
                operator_approval_id="ticket-3", approved_at_ms=1000,
            )

    def test_promoted_strategy_is_marked_paper_approved_not_validated(self):
        result = eligible_result()
        self.manager.promote_for_paper(
            "trend_following", validation_report(result), result, self.registry,
            operator_approval_id="ticket-4", approved_at_ms=1000,
        )
        cycle, item = make_cycle("BTCUSDT", kind="bull")
        context = MarketContextBuilder().build(cycle, item)
        regime = RegimeEngine().assess(context)
        evaluations = StrategyEvaluator(
            registry=self.registry, lifecycle_manager=self.manager
        ).evaluate_all(context, regime)
        trend = next(x for x in evaluations if x.strategy_id == "trend_following")
        self.assertEqual(trend.validation_status, "PAPER_APPROVED")

    def test_retired_strategy_is_excluded_and_reason_is_preserved(self):
        self.manager.retire(
            "trend_following", self.registry,
            operator_approval_id="retirement-ticket",
            reason="Out-of-sample edge deteriorated",
            retired_at_ms=2000,
        )
        cycle, item = make_cycle("BTCUSDT", kind="bull")
        context = MarketContextBuilder().build(cycle, item)
        regime = RegimeEngine().assess(context)
        evaluations = StrategyEvaluator(
            registry=self.registry, lifecycle_manager=self.manager
        ).evaluate_all(context, regime)
        trend = next(x for x in evaluations if x.strategy_id == "trend_following")
        self.assertEqual(trend.action, "INSUFFICIENT_EVIDENCE")
        self.assertIn("STRATEGY_RETIRED", trend.rejection_reasons)

    def test_lifecycle_state_replays_after_restart(self):
        self.manager.retire(
            "trend_following", self.registry,
            operator_approval_id="retirement-ticket",
            reason="Retired for test",
            retired_at_ms=2000,
        )
        restarted = StrategyLifecycleManager(self.journal)
        self.assertTrue(restarted.is_retired("trend_following"))
        self.assertEqual(restarted.status("trend_following"), "RETIRED")

    def test_retirement_requires_operator_reference_and_reason(self):
        with self.assertRaises(StrategyLifecycleError):
            self.manager.retire(
                "trend_following", self.registry,
                operator_approval_id="", reason="bad", retired_at_ms=2000,
            )
        with self.assertRaises(StrategyLifecycleError):
            self.manager.retire(
                "trend_following", self.registry,
                operator_approval_id="ticket", reason="", retired_at_ms=2000,
            )

    def test_retirement_of_unknown_strategy_is_rejected(self):
        with self.assertRaises(StrategyLifecycleError):
            self.manager.retire(
                "unknown_strategy", self.registry,
                operator_approval_id="ticket", reason="reason", retired_at_ms=2000,
            )


if __name__ == "__main__":
    unittest.main()
