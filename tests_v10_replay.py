"""Deterministic OHLCV replay safety and accounting tests."""
from decimal import Decimal
import unittest

from elite_trader_v10.strategies import StrategyDefinition, StrategyRegistry
from elite_trader_v10.replay import OHLCVReplayRunner, ReplayInputError, ReplayResearchRunner


INTERVAL_MS = 300_000


def candles(count=65, special=None):
    rows = []
    for i in range(count):
        opening = Decimal("100")
        high = Decimal("101")
        low = Decimal("99")
        close = Decimal("100")
        if special and i in special:
            opening, high, low, close = special[i]
        start = 1_800_000_000_000 + i * INTERVAL_MS
        rows.append({
            "open_time_ms": start,
            "close_time_ms": start + INTERVAL_MS - 1,
            "open": opening, "high": high, "low": low, "close": close,
            "volume": Decimal("100"), "quote_volume": Decimal("10000"),
        })
    return rows


def always_long(context, regime):
    return "LONG", Decimal("0.8"), ("TEST_LONG",)


def runner(**kwargs):
    registry = StrategyRegistry([
        StrategyDefinition(
            strategy_id="test_always_long", version="test-v1",
            rule=always_long, family="test", description="test-only deterministic rule",
        )
    ])
    return OHLCVReplayRunner(registry=registry, **kwargs)


class OHLCVReplayRunnerTests(unittest.TestCase):
    def test_entry_is_next_bar_open_and_fees_slippage_are_charged(self):
        rows = candles(special={50: (
            Decimal("102"), Decimal("102.5"), Decimal("101.5"), Decimal("102")
        )})
        result = runner().run(rows, symbol="BTCUSDT", timeframe="5m")
        self.assertGreaterEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.entry_time_ms, rows[50]["open_time_ms"])
        self.assertGreater(trade.entry_price, rows[50]["open"])
        self.assertGreater(trade.fees, Decimal("0"))
        self.assertGreater(trade.slippage_cost, Decimal("0"))
        self.assertEqual(trade.evidence.symbol, "BTCUSDT")
        self.assertEqual(trade.evidence.timeframe, "5m")
        self.assertGreater(trade.evidence.risk_amount, Decimal("0"))

    def test_intrabar_stop_and_target_collision_resolves_to_stop(self):
        rows = candles(special={
            50: (Decimal("100"), Decimal("110"), Decimal("90"), Decimal("100"))
        })
        result = runner(slippage_bps="0").run(rows, symbol="ETHUSDT", timeframe="5m")
        self.assertGreaterEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "STOP_LOSS")
        self.assertLess(result.trades[0].evidence.net_pnl, Decimal("0"))

    def test_end_of_data_closes_open_trade_explicitly(self):
        result = runner().run(candles(), symbol="BTCUSDT", timeframe="5m")
        self.assertTrue(result.trades)
        self.assertEqual(result.trades[-1].exit_reason, "DATA_END")
        self.assertEqual(result.trades[-1].exit_time_ms, candles()[-1]["close_time_ms"])
        self.assertEqual(result.open_at_end_count, 0)

    def test_fees_reduce_net_pnl_and_net_r(self):
        rows = candles(special={
            50: (Decimal("100"), Decimal("108"), Decimal("100"), Decimal("107"))
        })
        no_cost = runner(taker_fee_rate="0", slippage_bps="0").run(
            rows, symbol="BTCUSDT", timeframe="5m"
        )
        with_cost = runner(taker_fee_rate="0.001", slippage_bps="5").run(
            rows, symbol="BTCUSDT", timeframe="5m"
        )
        self.assertTrue(no_cost.trades)
        self.assertTrue(with_cost.trades)
        self.assertLess(
            with_cost.trades[0].evidence.net_pnl,
            no_cost.trades[0].evidence.net_pnl,
        )
        self.assertLess(
            with_cost.trades[0].evidence.net_r,
            no_cost.trades[0].evidence.net_r,
        )

    def test_stop_gap_fills_at_worse_bar_open(self):
        rows = candles(special={
            51: (Decimal("90"), Decimal("92"), Decimal("88"), Decimal("90"))
        })
        result = runner(slippage_bps="0").run(
            rows, symbol="BTCUSDT", timeframe="5m"
        )
        self.assertTrue(result.trades)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "STOP_LOSS")
        self.assertEqual(trade.exit_price, Decimal("90"))

    def test_independent_symbol_replays_feed_one_multiple_testing_report(self):
        research = ReplayResearchRunner(
            replay_runner=runner(),
        )
        report = research.run_many(
            {"BTCUSDT": candles(), "ETHUSDT": candles()},
            timeframe="5m",
        )
        self.assertEqual(len(report.replay_results), 2)
        self.assertEqual(report.combined_trade_count, 2)
        self.assertFalse(report.portfolio_simulated)
        self.assertEqual(len(report.validation_report.results), 2)
        self.assertEqual(
            {item.symbol for item in report.validation_report.results},
            {"BTCUSDT", "ETHUSDT"},
        )
        self.assertTrue(all(x.status == "INSUFFICIENT_SAMPLE" for x in report.validation_report.results))

    def test_multi_symbol_position_ids_are_distinct(self):
        report = ReplayResearchRunner(replay_runner=runner()).run_many(
            {"BTCUSDT": candles(), "ETHUSDT": candles()},
            timeframe="5m",
        )
        ids = [
            trade.evidence.position_id
            for result in report.replay_results
            for trade in result.trades
        ]
        self.assertEqual(len(ids), len(set(ids)))

    def test_positive_funding_is_charged_to_long_positions(self):
        rows = candles()
        funding = [{
            "funding_time_ms": rows[51]["open_time_ms"],
            "funding_rate": Decimal("0.001"),
            "mark_price": Decimal("100"),
        }]
        no_funding = runner(taker_fee_rate="0", slippage_bps="0").run(
            rows, symbol="BTCUSDT", timeframe="5m"
        )
        with_funding = runner(taker_fee_rate="0", slippage_bps="0").run(
            rows, symbol="BTCUSDT", timeframe="5m", funding_events=funding
        )
        self.assertEqual(with_funding.trades[0].funding, Decimal("-0.1"))
        self.assertEqual(
            with_funding.trades[0].evidence.net_pnl,
            no_funding.trades[0].evidence.net_pnl - Decimal("0.1"),
        )

    def test_positive_funding_is_credited_to_short_positions(self):
        def always_short(context, regime):
            return "SHORT", Decimal("0.8"), ("TEST_SHORT",)
        registry = StrategyRegistry([
            StrategyDefinition("test_always_short", "1", always_short, family="test")
        ])
        rows = candles()
        funding = [{
            "funding_time_ms": rows[51]["open_time_ms"],
            "funding_rate": Decimal("0.001"),
            "mark_price": Decimal("100"),
        }]
        result = OHLCVReplayRunner(
            registry=registry, taker_fee_rate="0", slippage_bps="0"
        ).run(rows, symbol="BTCUSDT", timeframe="5m", funding_events=funding)
        self.assertEqual(result.trades[0].funding, Decimal("0.1"))
        self.assertEqual(result.trades[0].evidence.funding, Decimal("0.1"))

    def test_funding_at_entry_open_is_not_applied_to_a_new_position(self):
        rows = candles()
        funding = [{
            "funding_time_ms": rows[50]["open_time_ms"],
            "funding_rate": Decimal("0.001"),
            "mark_price": Decimal("100"),
        }]
        result = runner(taker_fee_rate="0", slippage_bps="0").run(
            rows, symbol="BTCUSDT", timeframe="5m", funding_events=funding
        )
        self.assertEqual(result.trades[0].funding, Decimal("0"))

    def test_funding_events_must_align_to_candle_open_and_be_ordered(self):
        rows = candles()
        bad = [{
            "funding_time_ms": rows[51]["open_time_ms"] + 1,
            "funding_rate": Decimal("0.001"),
            "mark_price": Decimal("100"),
        }]
        with self.assertRaises(ReplayInputError):
            runner().run(rows, symbol="BTCUSDT", timeframe="5m", funding_events=bad)
        duplicate = [
            {"funding_time_ms": rows[51]["open_time_ms"], "funding_rate": Decimal("0"), "mark_price": Decimal("100")},
            {"funding_time_ms": rows[51]["open_time_ms"], "funding_rate": Decimal("0"), "mark_price": Decimal("100")},
        ]
        with self.assertRaises(ReplayInputError):
            runner().run(rows, symbol="BTCUSDT", timeframe="5m", funding_events=duplicate)

    def test_candle_gap_is_rejected(self):
        rows = candles()
        rows[55]["open_time_ms"] += INTERVAL_MS
        rows[55]["close_time_ms"] += INTERVAL_MS
        with self.assertRaises(ReplayInputError):
            runner().run(rows, symbol="BTCUSDT", timeframe="5m")

    def test_inconsistent_ohlc_is_rejected(self):
        rows = candles()
        rows[52]["high"] = Decimal("98")
        with self.assertRaises(ReplayInputError):
            runner().run(rows, symbol="BTCUSDT", timeframe="5m")

    def test_future_lookahead_is_not_used_for_signal_bar(self):
        observed_lengths = []
        def count_only_past(context, regime):
            observed_lengths.append(len(context.candles))
            return "LONG", Decimal("0.5"), ("PAST_WINDOW_ONLY",)
        registry = StrategyRegistry([
            StrategyDefinition("past_only_rule", "1", count_only_past, family="test")
        ])
        OHLCVReplayRunner(registry=registry).run(
            candles(), symbol="BTCUSDT", timeframe="5m"
        )
        self.assertTrue(observed_lengths)
        self.assertEqual(observed_lengths[0], 50)
        self.assertTrue(all(a < b for a, b in zip(observed_lengths, observed_lengths[1:])))

    def test_replay_is_deterministic_and_identifies_assumptions(self):
        rows = candles()
        first = runner().run(rows, symbol="BTCUSDT", timeframe="5m")
        second = runner().run(rows, symbol="BTCUSDT", timeframe="5m")
        self.assertEqual(first.report_id, second.report_id)
        self.assertEqual(first.data_fingerprint, second.data_fingerprint)
        self.assertIn("stop loss wins", first.assumptions["intrabar_collision"])
        self.assertIn("omitted when no events supplied", first.assumptions["funding"])

    def test_invalid_cost_and_candle_bounds_are_rejected(self):
        with self.assertRaises(ReplayInputError):
            runner(slippage_bps="501")
        with self.assertRaises(ReplayInputError):
            runner(notional_usdt="0")
        with self.assertRaises(ReplayInputError):
            runner().run(candles(49), symbol="BTCUSDT", timeframe="5m")


if __name__ == "__main__":
    unittest.main()
