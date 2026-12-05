"""Tests for immutable market contexts and deterministic regime assessment."""
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import MappingProxyType, SimpleNamespace

from elite_trader_v10.scanner import ScanCycle, SymbolScan
from elite_trader_v10.intelligence import MarketContextBuilder, RegimeEngine


def make_candles(kind="bull", count=60):
    rows = []
    start = 1_700_000_000_000
    previous_close = Decimal("100")
    for i in range(count):
        if kind == "bull":
            close = Decimal("100") + Decimal(i) * Decimal("0.25")
        elif kind == "bear":
            close = Decimal("115") - Decimal(i) * Decimal("0.25")
        elif kind == "sideways":
            close = Decimal("100") + (Decimal("0.1") if i % 2 else Decimal("-0.1"))
        else:
            close = Decimal("100") + Decimal(i) * Decimal("0.03")
        open_price = previous_close
        high = max(open_price, close) + Decimal("0.2")
        low = min(open_price, close) - Decimal("0.2")
        rows.append({
            "open_time_ms": start + i * 300000,
            "close_time_ms": start + (i + 1) * 300000 - 1,
            "open": open_price, "high": high, "low": low, "close": close,
            "volume": Decimal("100") if i < count - 1 else Decimal("110"),
            "quote_volume": Decimal("10000"), "is_closed": True,
        })
        previous_close = close
    return rows


def make_cycle(symbol="BTCUSDT", candles=None, ready=True, as_of=None, kind="bull"):
    candles = candles if candles is not None else make_candles(kind)
    book = SimpleNamespace(
        symbol=symbol, mark_price=Decimal("115"),
        bids=(SimpleNamespace(price=Decimal("114.9"), quantity=Decimal("5")),),
        asks=(SimpleNamespace(price=Decimal("115.1"), quantity=Decimal("5")),),
        captured_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
        mark_price_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
    )
    item = SymbolScan(
        symbol=symbol, quote_volume_24h=Decimal("9000000"),
        bulk_mark_price=Decimal("115"), mark_price=Decimal("115"),
        trading_rules={"symbol": symbol}, order_book=book,
        candles=tuple(candles),
        market_health={"status": "OK", "can_open_new_entries": True},
        entry_data_ready=ready, rejection_reasons=(),
    )
    created = as_of or datetime(2026, 12, 5, tzinfo=timezone.utc)
    return ScanCycle(
        cycle_id="cycle-" + symbol, created_at=created, interval="5m",
        requested_symbols=(symbol,), selected_symbols=(symbol,),
        results=MappingProxyType({symbol: item}),
        status="READY" if ready else "PARTIAL", universe_fingerprint="a" * 64,
    ), item


class MarketContextBuilderTests(unittest.TestCase):
    def test_builds_immutable_context_with_versioned_features(self):
        cycle, item = make_cycle()
        context = MarketContextBuilder().build(cycle, item)
        self.assertEqual(context.context_status, "HEALTHY")
        self.assertTrue(context.entry_eligible)
        self.assertEqual(context.feature_version, "ohlcv-features-v1")
        self.assertGreater(context.features["ema_fast"], context.features["ema_slow"])
        with self.assertRaises(TypeError):
            context.features["new"] = Decimal("1")
        with self.assertRaises(TypeError):
            context.candles[-1]["close"] = Decimal("0")

    def test_build_cycle_returns_symbol_isolated_contexts(self):
        cycle, _ = make_cycle()
        contexts = MarketContextBuilder().build_cycle(cycle)
        self.assertEqual(tuple(contexts), ("BTCUSDT",))
        with self.assertRaises(TypeError):
            contexts["ETHUSDT"] = contexts["BTCUSDT"]

    def test_symbol_contexts_do_not_share_data(self):
        builder = MarketContextBuilder()
        cycle_a, item_a = make_cycle("BTCUSDT", kind="bull")
        cycle_b, item_b = make_cycle("ETHUSDT", kind="bear")
        a = builder.build(cycle_a, item_a)
        b = builder.build(cycle_b, item_b)
        self.assertNotEqual(a.context_id, b.context_id)
        self.assertNotEqual(a.features["return_20_pct"], b.features["return_20_pct"])

    def test_insufficient_candles_are_degraded_and_not_entry_eligible(self):
        cycle, item = make_cycle(candles=make_candles(count=10))
        context = MarketContextBuilder().build(cycle, item)
        self.assertEqual(context.context_status, "DEGRADED")
        self.assertFalse(context.entry_eligible)
        self.assertIn("INSUFFICIENT_CLOSED_CANDLES:10<30", context.rejection_reasons)

    def test_bad_candle_data_is_invalid(self):
        candles = make_candles()
        candles[4]["high"] = Decimal("1")
        cycle, item = make_cycle(candles=candles)
        context = MarketContextBuilder().build(cycle, item)
        self.assertEqual(context.context_status, "INVALID")
        self.assertFalse(context.entry_eligible)

    def test_scanner_degraded_status_cannot_become_entry_eligible(self):
        cycle, item = make_cycle(ready=False)
        context = MarketContextBuilder().build(cycle, item)
        self.assertEqual(context.context_status, "DEGRADED")
        self.assertFalse(context.entry_eligible)


class RegimeEngineTests(unittest.TestCase):
    def test_bull_and_bear_trends_are_classified(self):
        builder, engine = MarketContextBuilder(), RegimeEngine()
        cycle, item = make_cycle(kind="bull")
        self.assertEqual(engine.assess(builder.build(cycle, item)).primary_regime, "BULL_TREND")
        cycle, item = make_cycle("ETHUSDT", kind="bear")
        self.assertEqual(engine.assess(builder.build(cycle, item)).primary_regime, "BEAR_TREND")

    def test_sideways_regime_is_classified(self):
        cycle, item = make_cycle(kind="sideways")
        assessment = RegimeEngine().assess(MarketContextBuilder().build(cycle, item))
        self.assertEqual(assessment.primary_regime, "SIDEWAYS")

    def test_breakout_requires_price_escape_and_volume_expansion(self):
        candles = make_candles("bull")
        candles[-1]["volume"] = Decimal("200")
        cycle, item = make_cycle(candles=candles)
        assessment = RegimeEngine().assess(MarketContextBuilder().build(cycle, item))
        self.assertEqual(assessment.primary_regime, "BREAKOUT")
        self.assertIn("BREAKOUT_UP", assessment.evidence)
        self.assertIn("VOLUME_EXPANSION", assessment.evidence)

    def test_exhaustion_requires_volume_and_rejection_evidence(self):
        candles = make_candles("bull")
        candles[-1].update({
            "open": Decimal("114.5"),
            "high": Decimal("116"),
            "low": Decimal("112.8"),
            "close": Decimal("113"),
            "volume": Decimal("300"),
        })
        cycle, item = make_cycle(candles=candles)
        assessment = RegimeEngine().assess(MarketContextBuilder().build(cycle, item))
        self.assertEqual(assessment.primary_regime, "EXHAUSTION")
        self.assertIn("LONG_WICK_REJECTION", assessment.evidence)

    def test_confident_regime_change_is_marked_transitioning(self):
        builder, engine = MarketContextBuilder(), RegimeEngine()
        first_cycle, first_item = make_cycle(kind="bull")
        first = engine.assess(builder.build(first_cycle, first_item))
        next_cycle, next_item = make_cycle(
            kind="bear", as_of=datetime(2026, 12, 5, 0, 5, tzinfo=timezone.utc)
        )
        changed = engine.assess(builder.build(next_cycle, next_item), previous=first)
        self.assertEqual(changed.primary_regime, "BEAR_TREND")
        self.assertEqual(changed.transition_state, "TRANSITIONING")
        self.assertEqual(changed.previous_regime, "BULL_TREND")

    def test_unhealthy_context_is_uncertain(self):
        cycle, item = make_cycle(ready=False)
        assessment = RegimeEngine().assess(MarketContextBuilder().build(cycle, item))
        self.assertEqual(assessment.primary_regime, "UNCERTAIN")
        self.assertEqual(assessment.confidence, Decimal("0"))

    def test_transition_requires_same_symbol_and_forward_time(self):
        builder, engine = MarketContextBuilder(), RegimeEngine()
        cycle, item = make_cycle(kind="bull")
        first = engine.assess(builder.build(cycle, item))
        next_cycle, next_item = make_cycle(
            kind="bull", as_of=datetime(2026, 12, 5, 0, 5, tzinfo=timezone.utc)
        )
        second = engine.assess(builder.build(next_cycle, next_item), previous=first)
        self.assertEqual(second.transition_state, "STABLE")
        other_cycle, other_item = make_cycle(
            "ETHUSDT", kind="bull",
            as_of=datetime(2026, 12, 5, 0, 10, tzinfo=timezone.utc)
        )
        with self.assertRaises(ValueError):
            engine.assess(builder.build(other_cycle, other_item), previous=second)

    def test_assessment_is_deterministic_and_confidence_is_bounded(self):
        cycle, item = make_cycle()
        context = MarketContextBuilder().build(cycle, item)
        engine = RegimeEngine()
        first, second = engine.assess(context), engine.assess(context)
        self.assertEqual(first, second)
        self.assertGreaterEqual(first.confidence, Decimal("0"))
        self.assertLessEqual(first.confidence, Decimal("1"))


if __name__ == "__main__":
    unittest.main()
