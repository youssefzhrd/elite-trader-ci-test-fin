"""Tests for the six-family proposal-only strategy registry."""
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from elite_trader_v10.intelligence import MarketContextBuilder, RegimeEngine
from elite_trader_v10.strategies import (
    INITIAL_STRATEGY_IDS, StrategyDefinition, StrategyDiscoveryQueue, StrategyEvaluator, StrategyHypothesis, StrategyRegistry,
)
from tests_v10_intelligence import make_candles, make_cycle


class StrategyEvaluatorTests(unittest.TestCase):
    def _evaluate(self, kind="bull", candles=None, symbol="BTCUSDT", ready=True):
        cycle, item = make_cycle(symbol, candles=candles, ready=ready, kind=kind)
        context = MarketContextBuilder().build(cycle, item)
        regime = RegimeEngine().assess(context)
        return context, regime, StrategyEvaluator().evaluate_all(context, regime)

    def test_initial_registry_has_six_starter_examples_not_a_fixed_limit(self):
        registry = StrategyRegistry()
        self.assertEqual(tuple(registry.definitions), INITIAL_STRATEGY_IDS)
        self.assertEqual(len(registry.definitions), 6)

    def test_registry_accepts_additional_strategy_ids_and_families(self):
        registry = StrategyRegistry()
        before = registry.catalog_fingerprint()
        rule = lambda context, regime: ("LONG", Decimal("0.65"), ("EMA_CROSSOVER",))
        registry.register(StrategyDefinition(
            "ema_crossover_variant", "ema-cross-v1", rule,
            "trend", "Independent EMA crossover variant", ("ema_fast", "ema_slow"),
            "research_candidate",
        ))
        self.assertEqual(len(registry.definitions), 7)
        self.assertEqual(len(registry.by_family("trend")), 2)
        self.assertNotEqual(registry.catalog_fingerprint(), before)
        self.assertEqual(registry.definitions["ema_crossover_variant"].family, "trend")

    def test_registry_accepts_a_new_family_not_in_the_starter_taxonomy(self):
        registry = StrategyRegistry()
        registry.register(StrategyDefinition(
            "funding_basis_reversion", "funding-v1",
            lambda context, regime: (None, Decimal("0"), ("NO_FUNDING_EDGE",)),
            "funding_arbitrage", "Research-only funding basis strategy",
            ("funding_rate", "basis"), "research_candidate",
        ))
        self.assertEqual(len(registry.by_family("funding_arbitrage")), 1)

    def test_discovery_queue_records_hypotheses_without_executing_or_registering(self):
        registry = StrategyRegistry()
        queue = StrategyDiscoveryQueue()
        hypothesis = StrategyHypothesis(
            "hyp-001", "donchian_breakout", "breakout",
            "Donchian channel breakout",
            "Test channel breaks with volume expansion and regime confirmation",
            ("donchian_high_20", "volume_ratio_20"), ("BULL_TREND", "BEAR_TREND"),
            "research_agent",
        )
        stored = queue.submit(hypothesis)
        self.assertTrue(stored.fingerprint)
        self.assertEqual(stored.status, "PROPOSED")
        self.assertIn("hyp-001", queue.items)
        self.assertNotIn("donchian_breakout", registry.definitions)

    def test_discovery_queue_rejects_duplicate_hypothesis_ids(self):
        queue = StrategyDiscoveryQueue()
        hypothesis = StrategyHypothesis(
            "hyp-dup", "vwap_reversion", "mean_reversion", "VWAP reversion",
            "Research VWAP deviation reversion", ("vwap_distance",), ("SIDEWAYS",),
            "research_agent",
        )
        queue.submit(hypothesis)
        with self.assertRaises(ValueError):
            queue.submit(hypothesis)

    def test_registry_rejects_invalid_strategy_identifiers(self):
        registry = StrategyRegistry()
        with self.assertRaises(ValueError):
            registry.register(StrategyDefinition(
                "Bad Name", "v1", lambda context, regime: (None, Decimal("0"), ()),
                "custom",
            ))

    def test_bull_trend_produces_trend_following_proposal_only(self):
        context, regime, results = self._evaluate("bull")
        by_id = {x.strategy_id: x for x in results}
        proposal = by_id["trend_following"]
        self.assertEqual(regime.primary_regime, "BULL_TREND")
        self.assertEqual(proposal.action, "PROPOSED")
        self.assertEqual(proposal.direction, "LONG")
        self.assertEqual(proposal.validation_status, "UNVALIDATED")
        self.assertEqual(proposal.entry_price, context.mark_price)
        self.assertLess(proposal.stop_price, proposal.entry_price)
        self.assertGreater(proposal.target_2_price, proposal.target_1_price)
        self.assertEqual(proposal.reward_risk_ratio, Decimal("2"))

    def test_breakout_family_requires_breakout_regime_and_volume(self):
        candles = make_candles("bull")
        candles[-1]["volume"] = Decimal("200")
        _, regime, results = self._evaluate(candles=candles)
        by_id = {x.strategy_id: x for x in results}
        self.assertEqual(regime.primary_regime, "BREAKOUT")
        self.assertEqual(by_id["breakout"].action, "PROPOSED")
        self.assertEqual(by_id["breakout"].direction, "LONG")

    def test_pullback_family_requires_trend_and_fast_ema_retest(self):
        candles = make_candles("bull")
        candles[-1].update({
            "open": Decimal("114.5"), "high": Decimal("114.7"),
            "low": Decimal("112.3"), "close": Decimal("112.8"),
        })
        _, regime, results = self._evaluate(candles=candles)
        by_id = {x.strategy_id: x for x in results}
        self.assertEqual(regime.primary_regime, "BULL_TREND")
        self.assertEqual(by_id["pullback"].action, "PROPOSED")
        self.assertEqual(by_id["pullback"].direction, "LONG")

    def test_exhaustion_reversal_family_proposes_opposite_direction(self):
        candles = make_candles("bull")
        candles[-1].update({
            "open": Decimal("114.5"), "high": Decimal("116"),
            "low": Decimal("112.8"), "close": Decimal("113"),
            "volume": Decimal("300"),
        })
        _, regime, results = self._evaluate(candles=candles)
        by_id = {x.strategy_id: x for x in results}
        self.assertEqual(regime.primary_regime, "EXHAUSTION")
        self.assertEqual(by_id["reversal"].action, "PROPOSED")
        self.assertEqual(by_id["reversal"].direction, "SHORT")

    def test_range_strategy_uses_sideways_regime_and_range_extreme(self):
        candles = make_candles("sideways")
        candles[-1]["close"] = Decimal("99.75")
        candles[-1]["low"] = Decimal("99.7")
        candles[-1]["high"] = Decimal("100.2")
        _, regime, results = self._evaluate("sideways", candles=candles)
        by_id = {x.strategy_id: x for x in results}
        self.assertEqual(regime.primary_regime, "SIDEWAYS")
        self.assertEqual(by_id["range_trading"].action, "PROPOSED")
        self.assertEqual(by_id["range_trading"].direction, "LONG")

    def test_momentum_requires_directional_regime_and_volume_confirmation(self):
        candles = make_candles("bull")
        candles[-1]["volume"] = Decimal("200")
        _, _, results = self._evaluate(candles=candles)
        by_id = {x.strategy_id: x for x in results}
        self.assertEqual(by_id["momentum"].action, "PROPOSED")
        self.assertEqual(by_id["momentum"].direction, "LONG")

    def test_unhealthy_context_cannot_emit_proposals(self):
        _, _, results = self._evaluate("bull", ready=False)
        self.assertTrue(all(x.action != "PROPOSED" for x in results))
        self.assertTrue(any(x.action == "INSUFFICIENT_EVIDENCE" for x in results))

    def test_history_is_audited_and_never_called_validated_automatically(self):
        context, regime, _ = self._evaluate("bull")
        history = {
            "trend_following": {"evidence_count": 40, "net_expectancy_r": "0.25"}
        }
        result = StrategyEvaluator().evaluate_all(context, regime, history)
        proposal = next(x for x in result if x.strategy_id == "trend_following")
        self.assertEqual(proposal.evidence_count, 40)
        self.assertEqual(proposal.validation_status, "EVIDENCE_REVIEW_REQUIRED")

    def test_negative_expectancy_is_explicit(self):
        context, regime, _ = self._evaluate("bull")
        history = {
            "trend_following": {"evidence_count": 40, "net_expectancy_r": "-0.1"}
        }
        result = StrategyEvaluator().evaluate_all(context, regime, history)
        proposal = next(x for x in result if x.strategy_id == "trend_following")
        self.assertEqual(proposal.validation_status, "NEGATIVE_HISTORICAL_EXPECTANCY")

    def test_mismatched_regime_context_is_rejected(self):
        context, regime, _ = self._evaluate("bull")
        wrong = type(regime)(
            assessment_id=regime.assessment_id, context_id="wrong",
            symbol=regime.symbol, timeframe=regime.timeframe, as_of_ms=regime.as_of_ms,
            primary_regime=regime.primary_regime, secondary_conditions=regime.secondary_conditions,
            confidence=regime.confidence, transition_state=regime.transition_state,
            previous_regime=regime.previous_regime, evidence=regime.evidence,
            model_version=regime.model_version, input_fingerprint=regime.input_fingerprint,
        )
        with self.assertRaises(ValueError):
            StrategyEvaluator().evaluate_all(context, wrong)

    def test_bad_history_count_is_rejected_per_evaluation_as_insufficient(self):
        context, regime, _ = self._evaluate("bull")
        history = {"trend_following": {"evidence_count": -1}}
        result = StrategyEvaluator().evaluate_all(context, regime, history)
        proposal = next(x for x in result if x.strategy_id == "trend_following")
        self.assertEqual(proposal.action, "INSUFFICIENT_EVIDENCE")
        self.assertTrue(any("evidence_count" in x for x in proposal.rejection_reasons))

    def test_evaluations_have_no_order_or_portfolio_action(self):
        _, _, results = self._evaluate("bull")
        self.assertFalse(any(hasattr(x, "submit_order") for x in results))
        self.assertFalse(any(hasattr(x, "position_id") for x in results))
        self.assertTrue(all(x.action in ("NO_SIGNAL", "INSUFFICIENT_EVIDENCE", "PROPOSED") for x in results))


if __name__ == "__main__":
    unittest.main()
