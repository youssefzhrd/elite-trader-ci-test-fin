"""Tests for chronological walk-forward validation and BH correction."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from elite_trader_v10.performance import StrategyTradeEvidence
from elite_trader_v10.validation import WalkForwardValidator, ValidationInputError


def trade(strategy_id, symbol, index, net_r, *, gross_r=None, closed_at=None):
    risk = Decimal("100")
    net = Decimal(str(net_r))
    gross = net if gross_r is None else Decimal(str(gross_r))
    stamp = closed_at or (
        datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)
    ).isoformat()
    return StrategyTradeEvidence(
        position_id=f"{strategy_id}-{symbol}-{index}",
        strategy_id=strategy_id,
        strategy_family="trend",
        symbol=symbol,
        timeframe="5m",
        regime="BULL_TREND",
        closed_at=stamp,
        net_pnl=net * risk,
        gross_pnl=gross * risk,
        fees=(gross - net) * risk,
        funding=Decimal("0"),
        risk_amount=risk,
        net_r=net,
    )


def good_series(strategy_id="good_strategy", symbol="BTCUSDT"):
    values = []
    for i in range(54):
        # Each six-trade validation/test block has five wins and one loss.
        net_r = "1" if i % 6 != 5 else "-0.5"
        values.append(trade(strategy_id, symbol, i, net_r))
    return values


def bad_series(strategy_id="bad_strategy", symbol="ETHUSDT"):
    values = []
    for i in range(54):
        net_r = "0.5" if i % 6 == 0 else "-1"
        values.append(trade(strategy_id, symbol, i, net_r))
    return values


class WalkForwardValidatorTests(unittest.TestCase):
    def test_walk_forward_splits_are_chronological_and_expand_training_window(self):
        validator = WalkForwardValidator()
        report = validator.validate(good_series())
        result = report.results[0]
        self.assertEqual(result.sample_count, 54)
        self.assertEqual(result.out_of_sample_count, 18)
        self.assertEqual(len(result.folds), 3)
        self.assertEqual(
            [(f.train_count, f.validation_count, f.test_count) for f in result.folds],
            [(18, 6, 6), (30, 6, 6), (42, 6, 6)],
        )
        self.assertTrue(all(f.train_expectancy_r > 0 for f in result.folds))
        self.assertTrue(all(f.validation_expectancy_r > 0 for f in result.folds))
        self.assertTrue(all(f.test_expectancy_r > 0 for f in result.folds))

    def test_positive_oos_strategy_is_only_eligible_for_operator_review(self):
        result = WalkForwardValidator().validate(good_series()).results[0]
        self.assertEqual(result.status, "ELIGIBLE_FOR_OPERATOR_REVIEW")
        self.assertNotEqual(result.status, "VALIDATED")
        self.assertGreater(result.test_expectancy_r, 0)
        self.assertLessEqual(result.adjusted_q_value, Decimal("0.05"))

    def test_negative_oos_strategy_is_rejected_even_if_other_strategy_passes(self):
        report = WalkForwardValidator().validate(good_series() + bad_series())
        by_id = {x.strategy_id: x for x in report.results}
        self.assertEqual(by_id["bad_strategy"].status, "REJECTED")
        self.assertIn("NON_POSITIVE_WALK_FORWARD_TEST_EXPECTANCY", by_id["bad_strategy"].rejection_reasons)
        self.assertEqual(by_id["good_strategy"].status, "ELIGIBLE_FOR_OPERATOR_REVIEW")

    def test_benjamini_hochberg_adjusts_for_multiple_strategy_tests(self):
        report = WalkForwardValidator().validate(good_series() + bad_series())
        by_id = {x.strategy_id: x for x in report.results}
        good = by_id["good_strategy"]
        self.assertEqual(report.tested_group_count, 2)
        self.assertGreaterEqual(good.adjusted_q_value, good.raw_p_value)
        self.assertLessEqual(good.adjusted_q_value, Decimal("0.05"))

    def test_small_samples_are_not_given_a_validation_p_value(self):
        short = good_series()[:30]
        result = WalkForwardValidator().validate(short).results[0]
        self.assertEqual(result.status, "INSUFFICIENT_SAMPLE")
        self.assertIsNone(result.raw_p_value)
        self.assertIsNone(result.adjusted_q_value)
        self.assertEqual(result.folds, ())

    def test_realized_net_returns_not_gross_returns_drive_validation(self):
        values = [
            trade("fee_drag", "BTCUSDT", i, "-0.2", gross_r="1.0")
            for i in range(54)
        ]
        result = WalkForwardValidator().validate(values).results[0]
        self.assertEqual(result.status, "REJECTED")
        self.assertIn("NON_POSITIVE_VALIDATION_EXPECTANCY", result.rejection_reasons)
        self.assertLess(result.test_expectancy_r, 0)

    def test_duplicate_position_ids_are_rejected(self):
        values = good_series()[:2]
        duplicate = trade("other", "ETHUSDT", 1, "1")
        duplicate = StrategyTradeEvidence(
            position_id=values[0].position_id,
            strategy_id=duplicate.strategy_id,
            strategy_family=duplicate.strategy_family,
            symbol=duplicate.symbol,
            timeframe=duplicate.timeframe,
            regime=duplicate.regime,
            closed_at=duplicate.closed_at,
            net_pnl=duplicate.net_pnl,
            gross_pnl=duplicate.gross_pnl,
            fees=duplicate.fees,
            funding=duplicate.funding,
            risk_amount=duplicate.risk_amount,
            net_r=duplicate.net_r,
        )
        with self.assertRaises(ValidationInputError):
            WalkForwardValidator().validate(values + [duplicate])

    def test_naive_timestamps_are_rejected(self):
        values = good_series()
        first = values[0]
        values[0] = StrategyTradeEvidence(
            position_id=first.position_id, strategy_id=first.strategy_id,
            strategy_family=first.strategy_family, symbol=first.symbol,
            timeframe=first.timeframe, regime=first.regime,
            closed_at="2026-01-01T00:00:00", net_pnl=first.net_pnl,
            gross_pnl=first.gross_pnl, fees=first.fees, funding=first.funding,
            risk_amount=first.risk_amount, net_r=first.net_r,
        )
        with self.assertRaises(ValidationInputError):
            WalkForwardValidator().validate(values)

    def test_report_is_deterministic(self):
        values = good_series()
        validator = WalkForwardValidator()
        first = validator.validate(values)
        second = validator.validate(list(reversed(values)))
        self.assertEqual(first.report_id, second.report_id)
        self.assertEqual(first.results, second.results)


if __name__ == "__main__":
    unittest.main()
