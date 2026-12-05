"""Tests for bounded deterministic strategy parameter-search planning."""
from decimal import Decimal
import unittest

from elite_trader_v10.journal import DecisionJournal

from elite_trader_v10.research import (
    ParameterSearchPlanner, ResearchDataWindow, ResearchPlanError,
)
from elite_trader_v10.strategies import StrategyHypothesis


def hypothesis():
    return StrategyHypothesis(
        "hyp-grid-1", "ema_atr_variant", "trend",
        "EMA/ATR trend variation",
        "Research EMA and ATR settings with regime filters",
        ("ema_fast", "ema_slow", "atr_multiple"),
        ("BULL_TREND", "BEAR_TREND"),
        "research_agent",
    )


def window():
    return ResearchDataWindow(
        train_start_ms=1000, train_end_ms=2000,
        validation_start_ms=2000, validation_end_ms=3000,
        test_start_ms=3000, test_end_ms=4000,
    )


class ParameterSearchPlannerTests(unittest.TestCase):
    def test_creates_deterministic_bounded_grid(self):
        planner = ParameterSearchPlanner(max_search_trials=20)
        params = {
            "ema_fast": (5, 10),
            "ema_slow": (20, 30, 40),
            "atr_multiple": (Decimal("1.5"), Decimal("2.0")),
        }
        first = planner.plan(hypothesis(), params, window(), max_trials=12)
        second = planner.plan(hypothesis(), params, window(), max_trials=12)
        self.assertEqual(len(first.trials), 12)
        self.assertEqual(first.plan_id, second.plan_id)
        self.assertEqual(
            [x.parameter_fingerprint for x in first.trials],
            [x.parameter_fingerprint for x in second.trials],
        )
        self.assertTrue(first.test_window_sealed)
        self.assertEqual(first.taker_fee_rate, Decimal("0.0005"))
        self.assertEqual(first.slippage_bps, Decimal("2"))

    def test_rejects_cartesian_explosion_before_any_trial_is_created(self):
        planner = ParameterSearchPlanner(max_search_trials=20)
        with self.assertRaises(ResearchPlanError):
            planner.plan(
                hypothesis(),
                {"alpha": tuple(range(5)), "beta": tuple(range(5))},
                window(), max_trials=20,
            )

    def test_rejects_float_parameters_to_avoid_binary_precision_ambiguity(self):
        with self.assertRaises(ResearchPlanError):
            ParameterSearchPlanner().plan(
                hypothesis(), {"threshold": (0.1, 0.2)},
                window(), max_trials=2,
            )

    def test_rejects_duplicate_parameter_values(self):
        with self.assertRaises(ResearchPlanError):
            ParameterSearchPlanner().plan(
                hypothesis(), {"period": (10, 10)},
                window(), max_trials=2,
            )

    def test_rejects_non_chronological_or_overlapping_data_windows(self):
        with self.assertRaises(ResearchPlanError):
            ResearchDataWindow(1000, 3000, 2000, 4000, 4000, 5000)

    def test_rejects_trial_budget_above_global_cap(self):
        with self.assertRaises(ResearchPlanError):
            ParameterSearchPlanner(max_search_trials=10).plan(
                hypothesis(), {"period": tuple(range(11))},
                window(), max_trials=11,
            )

    def test_rejects_missing_or_invalid_cost_assumptions(self):
        with self.assertRaises(ResearchPlanError):
            ParameterSearchPlanner().plan(
                hypothesis(), {"period": (10,)},
                window(), max_trials=1, taker_fee_rate=Decimal("0.02"),
            )

    def test_research_plan_is_durably_journaled_when_journal_is_configured(self):
        journal = DecisionJournal(":memory:")
        try:
            plan = ParameterSearchPlanner(journal=journal).plan(
                hypothesis(), {"period": (10, 20)},
                window(), max_trials=2,
            )
            event = journal.read()[0]
            self.assertEqual(event.event_type, "STRATEGY_RESEARCH_PLAN")
            self.assertEqual(event.payload["plan_id"], plan.plan_id)
            self.assertTrue(event.payload["test_window_sealed"])
        finally:
            journal.close()

    def test_trial_parameter_mappings_are_immutable(self):
        plan = ParameterSearchPlanner().plan(
            hypothesis(), {"period": (10, 20)},
            window(), max_trials=2,
        )
        with self.assertRaises(TypeError):
            plan.trials[0].parameters["period"] = 99


if __name__ == "__main__":
    unittest.main()
